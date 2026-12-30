"""An in-process fake Kubernetes API server for the controller's tests (K1 design 18.1, level 2).

It implements only the verbs the client uses, with `resourceVersion` semantics, list pagination,
watch with bookmarks and timeouts, injected 410, disconnects and stalls, update and patch
preconditions (409), the status subresource, 403 and 404 injection, group discovery, an optional TLS
listener, a redirect, and a line that never ends. It is a
test double for our own client, not a Kubernetes implementation: its semantics are checked against a
real API server by the `kind` suite (K1d). It runs anywhere Python runs, with no Docker.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import ssl
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlsplit

Collection = str  # e.g. "/apis/gateway.networking.k8s.io/v1/gateways" (without a namespace)


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    accept: str
    authorization: str
    body: bytes = b""


@dataclass
class Injection:
    method: str
    prefix: str
    status: int
    reason: str
    count: int


@dataclass
class Watcher:
    collection: Collection
    namespace: str | None
    selector: dict[str, str]
    queue: asyncio.Queue[dict[str, Any] | None] = field(default_factory=asyncio.Queue)


def _selector(text: str | None) -> dict[str, str]:
    if not text:
        return {}
    return dict(term.split("=", 1) for term in text.split(","))


def _merge(target: dict[str, Any], patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


class FakeKube:
    def __init__(self) -> None:
        self.rv = 100
        self.objects: dict[Collection, dict[tuple[str, str], dict[str, Any]]] = {}
        self.history: dict[Collection, list[tuple[int, str, dict[str, Any]]]] = {}
        self.floor: dict[Collection, int] = {}
        self.watchers: list[Watcher] = []
        self.requests: list[Request] = []
        self.injections: list[Injection] = []
        self.uninstalled: set[str] = set()  # plural names whose CRD is gone: 404 on every verb
        self.groups: dict[str, list[str] | None] = {}
        self.stall = False
        self.block_watches = False  # a new watch request waits until this is cleared
        self.gone_as_http = False  # a too-old watch answers HTTP 410 instead of an ERROR event
        self.page_limit: int | None = None  # server-side cap on `limit`
        self.watch_cap = 0.5  # seconds: a watch ends cleanly after min(timeoutSeconds, this)
        self.bookmark_at_end = True
        self.expired_continues: set[str] = set()
        self.token_seen: set[str] = set()
        self.message = "SENTINEL-SERVER-MESSAGE"  # the free text of every error Status; tests make it hostile
        self.redirect_to: str | None = None  # every request answers 307 with this Location
        self.endless_line = False  # a watch that sends bytes forever and never a newline
        self.sent_endless = 0
        self.held: set[str] = set()  # a GET whose path starts with one of these waits until `release()`
        self._release: asyncio.Event | None = None
        self.scheme = "http"
        self._server: asyncio.Server | None = None
        self.port = 0

    # -- test controls ---------------------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.port}"

    async def start(self, tls: ssl.SSLContext | None = None) -> None:
        self.scheme = "https" if tls is not None else "http"
        self._release = asyncio.Event()
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=tls, backlog=256)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.drop_watchers()
        assert self._server is not None
        self._server.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 2)

    def apply(self, collection: Collection, obj: dict[str, Any]) -> dict[str, Any]:
        """Creates or replaces an object as a test fixture and emits ADDED or MODIFIED."""
        meta = obj.setdefault("metadata", {})
        key = (meta.get("namespace", ""), meta["name"])
        store = self.objects.setdefault(collection, {})
        kind = "MODIFIED" if key in store else "ADDED"
        self.rv += 1
        stored = copy.deepcopy(obj)
        stored["metadata"]["resourceVersion"] = str(self.rv)
        store[key] = stored
        self._emit(collection, kind, stored)
        return copy.deepcopy(stored)

    def remove(self, collection: Collection, namespace: str, name: str) -> None:
        stored = self.objects.get(collection, {}).pop((namespace, name))
        self.rv += 1
        stored["metadata"]["resourceVersion"] = str(self.rv)
        self._emit(collection, "DELETED", stored)

    def get_object(self, collection: Collection, namespace: str, name: str) -> dict[str, Any]:
        return copy.deepcopy(self.objects[collection][(namespace, name)])

    def compact(self, collection: Collection) -> None:
        """Forgets the event history: a watch from an older resourceVersion is now too old (410)."""
        self.floor[collection] = self.rv
        self.history[collection] = []

    def drop_watchers(self) -> None:
        for watcher in list(self.watchers):
            watcher.queue.put_nowait(None)

    def inject_error_event(self, code: int, reason: str) -> None:
        status = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": code, "reason": reason}
        for watcher in self.watchers:
            watcher.queue.put_nowait({"type": "ERROR", "object": status})

    def fail(self, method: str, prefix: str, status: int, reason: str = "InternalError", count: int = 1) -> None:
        self.injections.append(Injection(method, prefix, status, reason, count))

    def hold(self, prefix: str) -> None:
        """Makes every GET under `prefix` wait (after it is counted in `requests`) until `release()`."""
        self.held.add(prefix)

    def release(self) -> None:
        self.held.clear()
        if self._release is not None:
            self._release.set()

    def uninstall(self, plural: str) -> None:
        self.uninstalled.add(plural)

    def install(self, plural: str) -> None:
        self.uninstalled.discard(plural)

    def seen(self, method: str) -> list[Request]:
        return [r for r in self.requests if r.method == method]

    # -- events ----------------------------------------------------------------------------------

    def _emit(self, collection: Collection, kind: str, obj: dict[str, Any]) -> None:
        self.history.setdefault(collection, []).append((self.rv, kind, copy.deepcopy(obj)))
        for watcher in self.watchers:
            if self._visible(watcher, collection, obj):
                watcher.queue.put_nowait({"type": kind, "object": copy.deepcopy(obj)})

    @staticmethod
    def _visible(watcher: Watcher, collection: Collection, obj: dict[str, Any]) -> bool:
        meta = obj["metadata"]
        if watcher.collection != collection:
            return False
        if watcher.namespace is not None and meta.get("namespace", "") != watcher.namespace:
            return False
        labels = meta.get("labels", {})
        return all(labels.get(k) == v for k, v in watcher.selector.items())

    # -- HTTP ------------------------------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines[1:] if ": " in line)}
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            split = urlsplit(target)
            query = {k: v[0] for k, v in parse_qs(split.query).items()}
            self.requests.append(Request(method, split.path, query, headers.get("accept", ""), headers.get("authorization", ""), body))
            self.token_seen.add(headers.get("authorization", ""))
            await self._route(writer, method, split.path, query, headers, body)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    @staticmethod
    def _send(writer: asyncio.StreamWriter, status: int, document: dict[str, Any]) -> None:
        payload = json.dumps(document).encode()
        writer.write(f"HTTP/1.1 {status} X\r\ncontent-type: application/json\r\ncontent-length: {len(payload)}\r\nconnection: close\r\n\r\n".encode() + payload)

    def _status(self, writer: asyncio.StreamWriter, code: int, reason: str) -> None:
        self._send(writer, code, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": code, "reason": reason, "message": self.message})

    def _parse(self, path: str) -> tuple[Collection, str | None, str | None, bool, str] | None:
        """(collection without namespace, namespace, name, status subresource, plural)."""
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "api":
            base, rest = f"/api/{parts[1]}", parts[2:]
        elif len(parts) >= 3 and parts[0] == "apis":
            base, rest = f"/apis/{parts[1]}/{parts[2]}", parts[3:]
        else:
            return None
        namespace = None
        if len(rest) >= 2 and rest[0] == "namespaces":
            namespace, rest = rest[1], rest[2:]
        if not rest:
            return None
        plural, name = rest[0], rest[1] if len(rest) > 1 else None
        sub = len(rest) > 2 and rest[2] == "status"
        return f"{base}/{plural}", namespace, name, sub, plural

    async def _route(self, writer: asyncio.StreamWriter, method: str, path: str, query: dict[str, str], headers: dict[str, str], body: bytes) -> None:
        if self.redirect_to is not None:
            writer.write(f"HTTP/1.1 307 Temporary Redirect\r\nlocation: {self.redirect_to}{path}\r\ncontent-length: 0\r\nconnection: close\r\n\r\n".encode())
            return
        if method == "GET" and self._release is not None and any(path.startswith(prefix) for prefix in self.held):
            await self._release.wait()
        for injection in self.injections:
            if injection.method == method and path.startswith(injection.prefix) and injection.count > 0:
                injection.count -= 1
                self._status(writer, injection.status, injection.reason)
                return
        parts = [p for p in path.split("/") if p]
        if len(parts) == 2 and parts[0] == "apis":
            versions = self.groups.get(parts[1])
            if versions is None:
                self._status(writer, 404, "NotFound")
            else:
                self._send(writer, 200, {"kind": "APIGroup", "name": parts[1], "versions": [{"groupVersion": f"{parts[1]}/{v}", "version": v} for v in versions]})
            return
        parsed = self._parse(path)
        if parsed is None:
            self._status(writer, 404, "NotFound")
            return
        collection, namespace, name, sub, plural = parsed
        if plural in self.uninstalled:
            self._status(writer, 404, "NotFound")
            return
        if method == "GET" and name is None:
            if query.get("watch") == "true":
                await self._watch(writer, collection, namespace, query, headers)
            else:
                self._list(writer, collection, namespace, query, headers)
        elif method == "GET":
            found = self.objects.get(collection, {}).get((namespace or "", name or ""))
            self._send(writer, 200, copy.deepcopy(found)) if found else self._status(writer, 404, "NotFound")
        elif method in ("PUT", "PATCH") and name is not None:
            self._write(writer, method, collection, namespace or "", name, sub, json.loads(body or b"{}"))
        else:
            self._status(writer, 405, "MethodNotAllowed")

    def _list(self, writer: asyncio.StreamWriter, collection: Collection, namespace: str | None, query: dict[str, str], headers: dict[str, str]) -> None:
        selector = _selector(query.get("labelSelector"))
        keys = sorted(k for k, v in self.objects.get(collection, {}).items() if (namespace is None or k[0] == namespace) and all(v["metadata"].get("labels", {}).get(a) == b for a, b in selector.items()))
        token = query.get("continue")
        if token in self.expired_continues:
            self._status(writer, 410, "Expired")
            return
        start = int(token.split(":")[1]) if token else 0
        limit = int(query["limit"]) if "limit" in query else len(keys) or 1
        if self.page_limit is not None:
            limit = min(limit, self.page_limit)
        page = keys[start : start + limit]
        partial = "as=PartialObjectMetadata" in headers.get("accept", "")
        items = []
        for key in page:
            obj = copy.deepcopy(self.objects[collection][key])
            items.append({"apiVersion": "meta.k8s.io/v1", "kind": "PartialObjectMetadata", "metadata": obj["metadata"]} if partial else obj)
        more = start + limit < len(keys)
        metadata = {"resourceVersion": str(self.rv), "continue": f"t:{start + limit}" if more else ""}
        self._send(writer, 200, {"kind": "List", "apiVersion": "v1", "metadata": metadata, "items": items})

    def _write(self, writer: asyncio.StreamWriter, method: str, collection: Collection, namespace: str, name: str, sub: bool, payload: dict[str, Any]) -> None:
        current = self.objects.get(collection, {}).get((namespace, name))
        if current is None:
            self._status(writer, 404, "NotFound")
            return
        sent_rv = payload.get("metadata", {}).get("resourceVersion")
        if sent_rv is not None and sent_rv != current["metadata"]["resourceVersion"]:
            self._status(writer, 409, "Conflict")
            return
        updated = copy.deepcopy(current)
        if method == "PUT":
            updated = copy.deepcopy(payload)
        elif sub:
            _merge(updated, {"status": payload.get("status")} if "status" in payload else {})
        else:
            patch = copy.deepcopy(payload)
            patch.get("metadata", {}).pop("resourceVersion", None)
            _merge(updated, patch)
        updated["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
        self.rv += 1
        updated["metadata"]["resourceVersion"] = str(self.rv)
        self.objects[collection][(namespace, name)] = updated
        self._emit(collection, "MODIFIED", updated)
        self._send(writer, 200, copy.deepcopy(updated))

    async def _watch(self, writer: asyncio.StreamWriter, collection: Collection, namespace: str | None, query: dict[str, str], headers: dict[str, str]) -> None:
        while self.block_watches:
            await asyncio.sleep(0.01)
        start = int(query.get("resourceVersion", "0") or 0)
        if start < self.floor.get(collection, 0):
            if self.gone_as_http:
                self._status(writer, 410, "Expired")
                return
        watcher = Watcher(collection, namespace, _selector(query.get("labelSelector")))
        partial = "as=PartialObjectMetadata" in headers.get("accept", "")

        def trim(event: dict[str, Any]) -> dict[str, Any]:
            if partial and event["type"] != "ERROR":
                obj = event["object"]
                event = {"type": event["type"], "object": {"apiVersion": "meta.k8s.io/v1", "kind": "PartialObjectMetadata", "metadata": obj["metadata"]}}
            return event

        def chunk(event: dict[str, Any]) -> bytes:
            data = (json.dumps(event) + "\n").encode()
            return f"{len(data):x}\r\n".encode() + data + b"\r\n"

        writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ntransfer-encoding: chunked\r\n\r\n")
        if self.endless_line:
            piece = b"x" * 65536
            while True:  # the client must stop reading; a closed connection ends this with an error
                writer.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
                self.sent_endless += len(piece)
                await writer.drain()
        if start < self.floor.get(collection, 0):
            status = {"kind": "Status", "apiVersion": "v1", "status": "Failure", "code": 410, "reason": "Expired", "message": self.message}
            writer.write(chunk({"type": "ERROR", "object": status}) + b"0\r\n\r\n")
            await writer.drain()
            return
        for rv, kind, obj in list(self.history.get(collection, [])):
            if rv > start and self._visible(watcher, collection, obj):
                writer.write(chunk(trim({"type": kind, "object": obj})))
        await writer.drain()
        self.watchers.append(watcher)
        deadline = min(float(query.get("timeoutSeconds", "60")), self.watch_cap)
        loop = asyncio.get_running_loop()
        end = loop.time() + deadline
        try:
            while True:
                if self.stall:
                    await asyncio.sleep(0.05)
                    if loop.time() > end + 5:
                        return
                    continue
                remaining = end - loop.time()
                if remaining <= 0:
                    # A bookmark says "everything up to this version was delivered". Events that are still
                    # queued when the deadline passes are written first, in the same step as the bookmark,
                    # or the client would resume after them and never see them.
                    while not watcher.queue.empty():
                        queued = watcher.queue.get_nowait()
                        if queued is None:
                            return
                        writer.write(chunk(trim(queued)))
                    if query.get("allowWatchBookmarks") == "true" and self.bookmark_at_end:
                        bookmark = {"type": "BOOKMARK", "object": {"kind": "PartialObjectMetadata", "apiVersion": "meta.k8s.io/v1", "metadata": {"resourceVersion": str(self.rv)}}}
                        writer.write(chunk(bookmark))
                    writer.write(b"0\r\n\r\n")
                    await writer.drain()
                    return
                try:
                    event = await asyncio.wait_for(watcher.queue.get(), remaining)
                except TimeoutError:
                    continue
                if event is None:
                    return  # the connection is cut without the closing chunk
                writer.write(chunk(trim(event)))
                await writer.drain()
        finally:
            self.watchers.remove(watcher)
