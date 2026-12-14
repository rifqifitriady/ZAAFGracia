"""Local upstream fixtures for the gatewayd E2E suite.

Every server binds 127.0.0.1 on a free port and runs on daemon threads.
"""

from __future__ import annotations

import hashlib
import json
import socket
import ssl
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import h2.config
import h2.connection
import h2.events


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _EchoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, so connection reuse is observable

    def log_message(self, *args):  # keep test output quiet
        pass

    def _read_body(self) -> bytes:
        if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
            body = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass  # trailers
                    return body
                body += self.rfile.read(size)
                self.rfile.readline()  # CRLF after the chunk
        length = int(self.headers.get("content-length") or 0)
        return self.rfile.read(length) if length else b""

    def _handle(self) -> None:
        # The whole body (chunked or not) is read before replying, so a reply
        # proves the gateway forwarded the complete request.
        body = self._read_body()
        if self.path.startswith("/api/reset"):  # abort the connection with a TCP RST
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.close_connection = True
            self.connection.close()
            return
        if self.path.startswith("/api/events"):
            self._events()
            return
        if self.path.startswith("/api/drip"):
            self._drip()
            return
        if self.path.startswith("/api/big"):
            self._big()
            return
        if self.path.startswith("/api/slow"):
            time.sleep(1.5)
        status = 200
        if self.path.startswith("/api/status/"):
            status = int(self.path.rsplit("/", 1)[1])
        payload = json.dumps(
            {
                "upstream": self.server.name,
                "method": self.command,
                "path": self.path,
                "headers": [[k.lower(), v] for k, v in self.headers.items()],
                "body_len": len(body),
                "body_sha256": hashlib.sha256(body).hexdigest(),
                "client_port": self.client_address[1],
                "alpn": self.connection.selected_alpn_protocol()
                if isinstance(self.connection, ssl.SSLSocket)
                else None,
            }
        ).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("x-upstream", self.server.name)
        self.send_header("x-multi-resp", "one")
        self.send_header("x-multi-resp", "two")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _events(self) -> None:
        """Server-sent events `one`, `two`, `three`, `gap_ms` apart (query
        parameter, default 1200), as a chunked `text/event-stream`."""
        query = parse_qs(urlsplit(self.path).query)
        gap = int(query.get("gap_ms", ["1200"])[0]) / 1000
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        for i, name in enumerate(("one", "two", "three")):
            if i:
                time.sleep(gap)
            event = f"data: {name}\n\n".encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _drip(self) -> None:
        """Headers at once, then `chunks` chunks `gap_ms` apart (query
        parameters, defaults 5 and 400), chunked."""
        query = parse_qs(urlsplit(self.path).query)
        chunks = int(query.get("chunks", ["5"])[0])
        gap = int(query.get("gap_ms", ["400"])[0]) / 1000
        self.send_response(200)
        self.send_header("content-type", "text/plain")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        try:
            for i in range(chunks):
                if i:
                    time.sleep(gap)
                data = f"chunk-{i}\n".encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _big(self) -> None:
        """`bytes` (query parameter) of zeros with a content-length, written in
        64 KiB pieces; a client that stops reading stalls the writes."""
        size = int(parse_qs(urlsplit(self.path).query).get("bytes", ["0"])[0])
        self.send_response(200)
        self.send_header("content-type", "application/octet-stream")
        self.send_header("content-length", str(size))
        self.end_headers()
        piece = b"\0" * 65536
        try:
            for start in range(0, size, len(piece)):
                self.wfile.write(piece[: size - start])
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


class _EchoHTTPServer(ThreadingHTTPServer):
    """socketserver listens with a backlog of 5 before Python 3.15. A burst of
    new gateway connections (the soak's first requests) then overflows the
    accept queue; Linux drops the SYN, the retransmit comes 1 s later, and the
    gateway's 1000 ms connect timeout turns it into a 504. Python 3.15 uses
    SOMAXCONN; this pins the larger backlog on every version."""

    request_queue_size = 128


class _QuietServer(_EchoHTTPServer):
    """Silences socketserver tracebacks for tests where the gateway hangs up on
    the upstream mid-request on purpose (413)."""

    def handle_error(self, request, client_address):
        pass


class EchoServer:
    """HTTP/1.1 keep-alive server that echoes what it received as JSON.

    With `tls=(cert_file, key_file)` it serves HTTPS, offers ALPN `h2` and
    `http/1.1`, and reports the protocol the client chose as `alpn`."""

    def __init__(self, name: str, quiet: bool = False, tls: tuple[Path, Path] | None = None):
        self.port = free_port()
        server_class = _QuietServer if quiet or tls else _EchoHTTPServer
        self.httpd = server_class(("127.0.0.1", self.port), _EchoHandler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            context.set_alpn_protocols(["h2", "http/1.1"])
            # Failed handshakes (the tests that expect the gateway to refuse
            # this certificate) surface in accept() and are ignored there.
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.httpd.daemon_threads = True
        self.httpd.name = name
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class ResetServer:
    """Accepts a connection, reads the request, then resets it (TCP RST)."""

    def __init__(self):
        self.port = free_port()
        self.accepted = 0
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", self.port))
        self.sock.listen()
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            conn.recv(65536)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()

    def close(self) -> None:
        self.sock.close()


class StaleKeepAliveServer:
    """HTTP/1.1 upstream whose kept-alive connections go stale.

    Each connection answers only its first `answer` requests (200,
    keep-alive). The next request on that connection is read completely
    (head and `content-length` body) and recorded, and then the connection is
    ended without a response: `mode="close"` sends a FIN, as when an
    upstream's keep-alive timeout fires just as the gateway reuses the pooled
    connection; `mode="reset"` sends a TCP RST; `mode="partial"` sends the
    start of a response head (`PARTIAL_HEAD`) and then a FIN. With `answer=0`
    even a fresh connection gets no response. `total`, when set, also caps
    the answers across all connections: every request after the first
    `total` is ended unanswered on whatever connection it arrives, pooled or
    new, so a test does not depend on the gateway's pool timing. `delay`
    holds each answer back (seconds), so concurrent requests open separate
    connections.

    `received` lists every request the server read, answered or not, as
    `(method, path, body)`; `answered` counts the ones it answered and
    `connections` the connections it accepted."""

    PARTIAL_HEAD = b"HTTP/1.1 200 OK\r\ncontent-"

    def __init__(self, mode: str = "close", answer: int = 1, delay: float = 0.0, total: int | None = None):
        assert mode in ("close", "reset", "partial")
        self.mode = mode
        self.answer = answer
        self.total = total
        self.delay = delay
        self.port = free_port()
        self.received: list[tuple[str, str, bytes]] = []
        self.answered = 0
        self.connections = 0
        self._lock = threading.Lock()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", self.port))
        self.sock.listen(64)
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        buf = b""
        served = 0
        with conn:
            while True:
                while b"\r\n\r\n" not in buf:
                    data = conn.recv(65536)
                    if not data:
                        return
                    buf += data
                head, buf = buf.split(b"\r\n\r\n", 1)
                lines = head.decode("latin-1").split("\r\n")
                method, path, _ = lines[0].split(" ", 2)
                length = 0
                for line in lines[1:]:
                    name, _, value = line.partition(":")
                    if name.strip().lower() == "content-length":
                        length = int(value.strip())
                while len(buf) < length:
                    data = conn.recv(65536)
                    if not data:
                        return
                    buf += data
                body, buf = buf[:length], buf[length:]
                with self._lock:
                    self.received.append((method, path, body))
                    over_total = self.total is not None and self.answered >= self.total
                    if not over_total and served < self.answer:
                        # Counted before the answer is sent, so concurrent
                        # connections cannot answer more than `total`.
                        self.answered += 1
                if over_total or served >= self.answer:
                    if self.mode == "reset":
                        conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    elif self.mode == "partial":
                        conn.sendall(self.PARTIAL_HEAD)
                    return  # `with conn` closes it, unanswered
                served += 1
                time.sleep(self.delay)
                reply = json.dumps({"path": path, "body": body.decode("latin-1")}).encode()
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                    + f"content-length: {len(reply)}\r\n\r\n".encode()
                    + reply
                )

    def close(self) -> None:
        self.sock.close()


class H2cServer:
    """Prior-knowledge HTTP/2 cleartext server answering every stream with JSON."""

    def __init__(self, name: str):
        self.name = name
        self.port = free_port()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", self.port))
        self.sock.listen()
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        h2conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        h2conn.initiate_connection()
        conn.sendall(h2conn.data_to_send())
        requests: dict[int, dict] = {}
        with conn:
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                for event in h2conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        requests[event.stream_id] = {
                            _text(k): _text(v) for k, v in event.headers
                        }
                    elif isinstance(event, h2.events.DataReceived):
                        h2conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        # Emitted once per request, including bodiless ones.
                        headers = requests.pop(event.stream_id, None)
                        if headers is not None:
                            self._respond(h2conn, event.stream_id, headers)
                conn.sendall(h2conn.data_to_send())

    def _respond(self, h2conn, stream_id: int, headers: dict) -> None:
        body = json.dumps({"upstream": self.name, "protocol": "h2", "path": headers.get(":path")}).encode()
        h2conn.send_headers(
            stream_id,
            [(":status", "200"), ("content-type", "application/json"), ("content-length", str(len(body)))],
        )
        h2conn.send_data(stream_id, body, end_stream=True)

    def close(self) -> None:
        self.sock.close()
