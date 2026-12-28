"""An upstream for the response cache tests: it counts and records every
request it receives, and answers each path as a test scripted. The body of an
answer ends with the number of requests the path has had, so a test can tell a
stored answer from a fresh one."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from upstreams import free_port


@dataclass
class Rule:
    status: int = 200
    headers: list[tuple[str, str]] = field(default_factory=lambda: [("Cache-Control", "max-age=60")])
    body: bytes | None = None  # None: "<path>#<n>"
    delay: float = 0.0  # before the head
    chunked: bool = False  # send the body as chunks of `chunk_bytes`, no Content-Length
    chunk_bytes: int = 1024
    chunk_delay: float = 0.0
    total_bytes: int | None = None  # a generated body of this size instead of `body`
    etag: str | None = None  # answers 304 to a matching If-None-Match
    not_modified_headers: list[tuple[str, str]] | None = None  # the 304's headers (default: `headers`)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # silence
        pass

    def _head(self, status: int, headers: list[tuple[str, str]]) -> None:
        """The status line and headers, with one `Server` and one `Date`
        (the rule's own `Date`, when it sets one, replaces the current time)."""
        self.send_response_only(status)
        self.send_header("Server", "cache-upstream")
        names = {name.lower() for name, _ in headers}
        for name, value in headers:
            self.send_header(name, value)
        if "date" not in names:
            self.send_header("Date", formatdate(usegmt=True))

    def _serve(self) -> None:
        server: CacheUpstream = self.server.owner  # type: ignore[attr-defined]
        path = self.path
        with server.lock:
            n = server.counts.get(path, 0) + 1
            server.counts[path] = n
            server.requests.append((self.command, path, [(k.lower(), v) for k, v in self.headers.items()]))
            rule = server.rules.get(path.split("?")[0], server.default)
        if rule.delay:
            time.sleep(rule.delay)
        headers = list(rule.headers)
        if rule.etag:
            headers.append(("ETag", rule.etag))
            if self.headers.get("If-None-Match") == rule.etag:
                sent = headers if rule.not_modified_headers is None else [*rule.not_modified_headers, ("ETag", rule.etag)]
                self._head(304, sent)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        body = rule.body if rule.body is not None else f"{path.split('?')[0]}#{n}".encode()
        if rule.total_bytes is not None:
            body = b"x" * rule.total_bytes
        self._head(rule.status, headers)
        try:
            if rule.chunked:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                if self.command == "HEAD":
                    return
                for start in range(0, len(body), rule.chunk_bytes):
                    chunk = body[start : start + rule.chunk_bytes]
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                    if rule.chunk_delay:
                        time.sleep(rule.chunk_delay)
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
        except ConnectionError:
            pass  # the gateway gave up on this fill

    do_GET = do_HEAD = do_POST = do_PUT = _serve


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


class CacheUpstream:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, list[tuple[str, str]]]] = []
        self.counts: dict[str, int] = {}
        self.rules: dict[str, Rule] = {}
        self.default = Rule()
        port = free_port()
        self.address = f"127.0.0.1:{port}"
        self.server = _Server(("127.0.0.1", port), _Handler)
        self.server.owner = self  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def rule(self, path: str, **kwargs) -> Rule:
        rule = Rule(**kwargs)
        with self.lock:
            self.rules[path] = rule
        return rule

    def count(self, path: str | None = None, method: str | None = None) -> int:
        """Requests received, optionally for one path (query included) or method."""
        with self.lock:
            return sum(
                1 for m, p, _ in self.requests
                if (path is None or p == path) and (method is None or m == method)
            )

    def headers_of(self, index: int = -1) -> dict[str, list[str]]:
        with self.lock:
            _, _, pairs = self.requests[index]
        out: dict[str, list[str]] = {}
        for name, value in pairs:
            out.setdefault(name, []).append(value)
        return out

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
