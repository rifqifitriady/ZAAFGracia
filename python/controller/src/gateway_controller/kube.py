"""A thin asynchronous Kubernetes REST client (K1 design section 4.5).

Only the verbs the controller needs exist: list with `limit` and `continue`, watch as a JSON-lines
stream with bookmarks, get, update with a `resourceVersion` precondition, JSON merge patch and the
status-subresource patch. There is no create and no delete, so the controller's RBAC needs neither.
Objects are plain dictionaries.

Errors carry a status code and a short sanitised reason (`NotFound`, `Expired`, ...) and never the
server's message text, which can echo object content.

What the API server sends is bounded while it is read, not after: a watch line is cut off at
`MAX_EVENT_BYTES` and a list page or an object at `MAX_LIST_BYTES` or `MAX_OBJECT_BYTES`, so a
broken or hostile server cannot make the process buffer without limit. Responses are requested
uncompressed and any content encoding is refused, so the cap counts real bytes. Two connection pools
exist: one for list and watch, sized for the informers, and a small separate one for the Lease and
every other write, so a watch can never make a Lease renewal wait.
"""

from __future__ import annotations

import json
import re
import ssl
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx2

TOKEN_MAX_AGE_SECONDS = 60.0
CONNECT_TIMEOUT_SECONDS = 5.0
REQUEST_TIMEOUT_SECONDS = 30.0
CONTROL_TIMEOUT_SECONDS = 10.0
MAX_ERROR_BODY_BYTES = 65536
MAX_EVENT_BYTES = 4 * 1024 * 1024  # one watch line (the node's document cap is the same size)
MAX_LIST_BYTES = 8 * 1024 * 1024  # one list page
MAX_OBJECT_BYTES = 4 * 1024 * 1024  # one object read or written (a Lease is under 1 KiB)
WATCH_POOL_MARGIN = 4  # list pages and API discovery next to the long-lived watches
CONTROL_POOL_SIZE = 4
SECRET_POOL_SIZE = 8  # TLS Secret reads: as many connections as the reader runs in parallel, none shared with the Lease
PARTIAL_LIST = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json"
PARTIAL_OBJECT = "application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1,application/json"
_REASON_RE = re.compile(r"[^A-Za-z]")


@dataclass(frozen=True)
class Resource:
    """A kind of object in one scope. `namespace=None` means cluster scope, or a list across namespaces."""

    group: str
    version: str
    plural: str
    namespace: str | None = None

    @property
    def base(self) -> str:
        return f"/api/{self.version}" if not self.group else f"/apis/{self.group}/{self.version}"

    @property
    def collection(self) -> str:
        scope = f"/namespaces/{self.namespace}" if self.namespace else ""
        return f"{self.base}{scope}/{self.plural}"

    def at(self, namespace: str | None) -> Resource:
        return Resource(self.group, self.version, self.plural, namespace)


GATEWAY_CLASSES = Resource("gateway.networking.k8s.io", "v1", "gatewayclasses")
GATEWAYS = Resource("gateway.networking.k8s.io", "v1", "gateways")
PODS = Resource("", "v1", "pods")
LEASES = Resource("coordination.k8s.io", "v1", "leases")
CONFIG_MAPS = Resource("", "v1", "configmaps")
SECRETS = Resource("", "v1", "secrets")


class ApiError(Exception):
    """The API server answered with an error status."""

    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"{status} {reason}".strip())
        self.status = status
        self.reason = reason


class NotFound(ApiError):
    pass


class Forbidden(ApiError):
    pass


class Conflict(ApiError):
    pass


class Gone(ApiError):
    pass


class ApiUnavailable(Exception):
    """The API server could not be reached or its answer could not be read. `reason` is one of
    `connect`, `timeout`, `stall`, `protocol`, `bad_response`, `event_too_large`, `response_too_large`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ListPage:
    items: list[dict[str, Any]]
    resource_version: str
    continue_token: str | None


@dataclass(frozen=True)
class WatchEvent:
    type: str  # ADDED, MODIFIED, DELETED or BOOKMARK
    object: dict[str, Any]


class KubeApi(Protocol):
    async def list(
        self, resource: Resource, *, limit: int | None = None, continue_token: str | None = None, label_selector: str | None = None, metadata_only: bool = False
    ) -> ListPage: ...

    def watch(
        self, resource: Resource, *, resource_version: str, timeout_seconds: int, label_selector: str | None = None, metadata_only: bool = False, read_deadline: float = 65.0,
    ) -> AsyncIterator[WatchEvent]: ...

    async def get(self, resource: Resource, name: str) -> dict[str, Any]: ...

    async def update(self, resource: Resource, name: str, obj: dict[str, Any]) -> dict[str, Any]: ...

    async def merge_patch(self, resource: Resource, name: str, patch: dict[str, Any]) -> dict[str, Any]: ...

    async def patch_status(self, resource: Resource, name: str, patch: dict[str, Any]) -> dict[str, Any]: ...

    async def group_versions(self, group: str) -> list[str] | None: ...

    async def aclose(self) -> None: ...


class TokenSource:
    """The service account token, re-read at least every 60 s because bound tokens rotate."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = path
        self.clock = clock
        self._token = ""
        self._read_at = float("-inf")

    def get(self) -> str:
        now = self.clock()
        if now - self._read_at >= TOKEN_MAX_AGE_SECONDS or not self._token:
            try:
                self._token = self.path.read_text("utf-8").strip()
            except (OSError, UnicodeDecodeError) as error:
                raise ApiUnavailable("bad_response") from error
            self._read_at = now
        return self._token


def in_cluster_url(environ: Mapping[str, str]) -> str:
    host, port = environ.get("KUBERNETES_SERVICE_HOST", ""), environ.get("KUBERNETES_SERVICE_PORT", "")
    if not host or not port.isdigit():
        raise ValueError("KUBERNETES_SERVICE_HOST and KUBERNETES_SERVICE_PORT are not set")
    return f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"


async def _read_body(response: httpx2.Response, limit: int, *, truncate: bool = False) -> bytes:
    """The body, read in pieces and refused (or, for an error body, cut off) as soon as it passes `limit`."""
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in ("", "identity"):
        raise ApiUnavailable("bad_response")  # the cap counts bytes as sent; a decoder could expand them
    body = bytearray()
    async for piece in response.aiter_raw():
        body += piece
        if len(body) > limit:
            if truncate:
                return bytes(body[:limit])
            raise ApiUnavailable("response_too_large")
    return bytes(body)


def _status_error(status: int, body: bytes) -> ApiError:
    reason = ""
    try:
        document = json.loads(body[:MAX_ERROR_BODY_BYTES])
        if isinstance(document, dict) and isinstance(document.get("reason"), str):
            reason = _REASON_RE.sub("", document["reason"])[:32]
    except ValueError:
        pass
    kinds = {403: Forbidden, 404: NotFound, 409: Conflict, 410: Gone}
    return kinds.get(status, ApiError)(status, reason)


class KubeClient:
    """`verify` is an `ssl.SSLContext` (built from the pod's CA file, as the repository's other
    services do) or `True` for the system store; `False` is refused. `max_streams` is how many list
    and watch requests may be open at once: the controller passes its informer count, and the
    Lease and writes use a pool of their own (`control_client`), and so do the reads of Secrets
    (`secrets_client`): a burst of Secret reads never waits for, or holds up, either of the others."""

    def __init__(
        self,
        base_url: str,
        token: TokenSource,
        *,
        verify: ssl.SSLContext | bool = True,
        max_streams: int = 8,
        client: httpx2.AsyncClient | None = None,
        control_client: httpx2.AsyncClient | None = None,
        secrets_client: httpx2.AsyncClient | None = None,
    ) -> None:
        if verify is False:
            raise ValueError("TLS verification cannot be switched off")
        self.base_url = base_url.rstrip("/")
        self.token = token
        pool = max_streams + WATCH_POOL_MARGIN
        # trust_env=False: no proxy and no CA bundle from the environment; follow_redirects=False: the
        # bearer token is never sent to a place the configured address did not name.
        self.http = client or httpx2.AsyncClient(
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            limits=httpx2.Limits(max_connections=pool, max_keepalive_connections=pool),
        )
        self.control = control_client or httpx2.AsyncClient(
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(CONTROL_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            limits=httpx2.Limits(max_connections=CONTROL_POOL_SIZE, max_keepalive_connections=CONTROL_POOL_SIZE),
        )

        self.secrets = secrets_client or httpx2.AsyncClient(
            verify=verify,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(CONTROL_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            limits=httpx2.Limits(max_connections=SECRET_POOL_SIZE, max_keepalive_connections=SECRET_POOL_SIZE),
        )

    async def aclose(self) -> None:
        await self.http.aclose()
        await self.control.aclose()
        await self.secrets.aclose()

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        return {"authorization": f"Bearer {self.token.get()}", "accept": accept, "accept-encoding": "identity"}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        accept: str = "application/json",
        content_type: str | None = None,
        body: Any = None,
        pool: httpx2.AsyncClient | None = None,
        max_bytes: int = MAX_OBJECT_BYTES,
    ) -> Any:
        headers = self._headers(accept)
        content = None
        if body is not None:
            headers["content-type"] = content_type or "application/json"
            content = json.dumps(body, separators=(",", ":")).encode()
        try:
            async with (pool or self.control).stream(method, self.base_url + path, params=params, headers=headers, content=content) as response:
                if response.status_code >= 400:
                    raise _status_error(response.status_code, await _read_body(response, MAX_ERROR_BODY_BYTES, truncate=True))
                if not 200 <= response.status_code < 300:
                    raise ApiUnavailable("bad_response")  # a redirect is never followed and never a result
                raw = await _read_body(response, max_bytes)
        except httpx2.TimeoutException as error:
            raise ApiUnavailable("timeout") from error
        except httpx2.ConnectError as error:
            raise ApiUnavailable("connect") from error
        except httpx2.HTTPError as error:
            raise ApiUnavailable("protocol") from error
        try:
            document = json.loads(raw)
        except (ValueError, RecursionError) as error:
            raise ApiUnavailable("bad_response") from error
        if not isinstance(document, dict):
            raise ApiUnavailable("bad_response")
        return document

    async def list(
        self, resource: Resource, *, limit: int | None = None, continue_token: str | None = None, label_selector: str | None = None, metadata_only: bool = False
    ) -> ListPage:
        params: dict[str, str] = {}
        if limit is not None:
            params["limit"] = str(limit)
        if continue_token:
            params["continue"] = continue_token
        if label_selector:
            params["labelSelector"] = label_selector
        document = await self._request(
            "GET", resource.collection, params=params, accept=PARTIAL_LIST if metadata_only else "application/json", pool=self.http, max_bytes=MAX_LIST_BYTES
        )
        metadata = document.get("metadata")
        items = document.get("items")
        if not isinstance(metadata, dict) or not isinstance(metadata.get("resourceVersion"), str) or not isinstance(items, list):
            raise ApiUnavailable("bad_response")
        token = metadata.get("continue")
        return ListPage([item for item in items if isinstance(item, dict)], metadata["resourceVersion"], token if isinstance(token, str) and token else None)

    async def watch(
        self, resource: Resource, *, resource_version: str, timeout_seconds: int, label_selector: str | None = None, metadata_only: bool = False, read_deadline: float = 65.0,
    ) -> AsyncIterator[WatchEvent]:
        """Streams events until the server ends the watch. A watch that is accepted (HTTP 200) and
        then quiet yields nothing: acceptance alone says nothing about the store."""
        params = {"watch": "true", "resourceVersion": resource_version, "allowWatchBookmarks": "true", "timeoutSeconds": str(timeout_seconds)}
        if label_selector:
            params["labelSelector"] = label_selector
        timeout = httpx2.Timeout(read_deadline, connect=CONNECT_TIMEOUT_SECONDS)
        try:
            async with self.http.stream(
                "GET", self.base_url + resource.collection, params=params, headers=self._headers(PARTIAL_OBJECT if metadata_only else "application/json"), timeout=timeout
            ) as response:
                if response.status_code >= 400:
                    raise _status_error(response.status_code, await _read_body(response, MAX_ERROR_BODY_BYTES, truncate=True))
                if response.status_code != 200 or response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
                    raise ApiUnavailable("bad_response")  # a redirect or a compressed stream is not a watch
                pending = bytearray()
                async for piece in response.aiter_raw():
                    pending += piece
                    while (end := pending.find(b"\n")) >= 0:
                        line = bytes(pending[:end])
                        del pending[: end + 1]
                        event = self._event(line)
                        if event is not None:
                            yield event
                    if len(pending) > MAX_EVENT_BYTES:  # no newline yet and already too long: stop reading
                        raise ApiUnavailable("event_too_large")
                if pending.strip():
                    event = self._event(bytes(pending))
                    if event is not None:
                        yield event
        except httpx2.ReadTimeout as error:
            raise ApiUnavailable("stall") from error
        except httpx2.TimeoutException as error:
            raise ApiUnavailable("timeout") from error
        except httpx2.ConnectError as error:
            raise ApiUnavailable("connect") from error
        except httpx2.HTTPError as error:
            raise ApiUnavailable("protocol") from error

    @staticmethod
    def _event(line: bytes) -> WatchEvent | None:
        if not line.strip():
            return None
        if len(line) > MAX_EVENT_BYTES:
            raise ApiUnavailable("event_too_large")
        try:
            event = json.loads(line)
        except (ValueError, RecursionError) as error:
            raise ApiUnavailable("bad_response") from error
        kind, obj = event.get("type") if isinstance(event, dict) else None, event.get("object") if isinstance(event, dict) else None
        if not isinstance(kind, str) or not isinstance(obj, dict):
            raise ApiUnavailable("bad_response")
        if kind == "ERROR":
            code = obj.get("code")
            raise _status_error(code if isinstance(code, int) and 400 <= code <= 599 else 500, json.dumps(obj).encode())
        if kind not in ("ADDED", "MODIFIED", "DELETED", "BOOKMARK"):
            raise ApiUnavailable("bad_response")
        return WatchEvent(kind, obj)

    async def get(self, resource: Resource, name: str) -> dict[str, Any]:
        return await self._request("GET", f"{resource.collection}/{name}", pool=self.secrets if resource.plural == "secrets" else None)

    async def update(self, resource: Resource, name: str, obj: dict[str, Any]) -> dict[str, Any]:
        """PUT. The object carries `metadata.resourceVersion`, which makes it a compare-and-swap: a
        409 `Conflict` means another writer changed the object."""
        if not isinstance(obj.get("metadata", {}).get("resourceVersion"), str):
            raise ValueError("update needs metadata.resourceVersion")
        return await self._request("PUT", f"{resource.collection}/{name}", body=obj)

    async def merge_patch(self, resource: Resource, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PATCH", f"{resource.collection}/{name}", content_type="application/merge-patch+json", body=patch)

    async def patch_status(self, resource: Resource, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PATCH", f"{resource.collection}/{name}/status", content_type="application/merge-patch+json", body=patch)

    async def group_versions(self, group: str) -> list[str] | None:
        """The served versions of an API group, or None when the group is not installed."""
        try:
            document = await self._request("GET", f"/apis/{group}", pool=self.http)
        except NotFound:
            return None
        versions = document.get("versions")
        if not isinstance(versions, list):
            raise ApiUnavailable("bad_response")
        return [v["version"] for v in versions if isinstance(v, dict) and isinstance(v.get("version"), str)]
