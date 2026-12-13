"""gRPC and WebSocket upstreams for the streaming end-to-end tests.

Both bind 127.0.0.1 on a free port and run on daemon threads. The gRPC
service uses raw bytes as messages, so no protobuf code is generated.
"""

from __future__ import annotations

import threading
import time
from concurrent import futures
from pathlib import Path

import grpc
from websockets.sync.server import ServerConnection, serve

GRPC_SERVICE = "zaaf.test.Echo"


class GrpcUpstream:
    """`/zaaf.test.Echo/{Unary,ClientStream,ServerStream,StreamThenFail,Bidi,Hang}`.

    - Unary echoes the request; `fail` aborts with NOT_FOUND; `sleep:<ms>`
      waits first. The deadline the server saw is appended to `deadlines`.
    - ClientStream joins every request message.
    - ServerStream sends `msg-0..msg-<n-1>` for request `<n>`, `gap` seconds
      apart, with trailing metadata `x-stream-trailer: done`.
    - StreamThenFail sends `before-failure`, then ends with RESOURCE_EXHAUSTED
      "quota used up" and trailing metadata `x-stream-trailer: after-data`
      (status in trailers after DATA, not Trailers-Only).
    - Bidi echoes each message as it arrives.
    - Hang sets `hang_started`, waits until the call is cancelled, then sets
      `cancelled`.
    Plaintext (h2c) unless `tls=(cert_file, key_file)`.
    """

    def __init__(self, tls: tuple[Path, Path] | None = None, gap: float = 1.2):
        self.gap = gap
        self.deadlines: list[float | None] = []
        self.hang_started = threading.Event()
        self.cancelled = threading.Event()
        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=16))
        handlers = {
            "Unary": grpc.unary_unary_rpc_method_handler(self._unary),
            "ClientStream": grpc.stream_unary_rpc_method_handler(self._client_stream),
            "ServerStream": grpc.unary_stream_rpc_method_handler(self._server_stream),
            "StreamThenFail": grpc.unary_stream_rpc_method_handler(self._stream_then_fail),
            "Bidi": grpc.stream_stream_rpc_method_handler(self._bidi),
            "Hang": grpc.unary_unary_rpc_method_handler(self._hang),
        }
        self.server.add_generic_rpc_handlers(
            (grpc.method_handlers_generic_handler(GRPC_SERVICE, handlers),)
        )
        if tls:
            cert, key = (p.read_bytes() for p in tls)
            credentials = grpc.ssl_server_credentials([(key, cert)])
            self.port = self.server.add_secure_port("127.0.0.1:0", credentials)
        else:
            self.port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _unary(self, request: bytes, context: grpc.ServicerContext) -> bytes:
        self.deadlines.append(context.time_remaining())
        if request == b"fail":
            context.abort(grpc.StatusCode.NOT_FOUND, "no such item")
        if request.startswith(b"sleep:"):
            time.sleep(int(request[6:]) / 1000)
        return request

    def _client_stream(self, requests, context) -> bytes:
        return b"".join(requests)

    def _server_stream(self, request: bytes, context):
        context.set_trailing_metadata((("x-stream-trailer", "done"),))
        for i in range(int(request)):
            if i:
                time.sleep(self.gap)
            yield f"msg-{i}".encode()

    def _stream_then_fail(self, request: bytes, context: grpc.ServicerContext):
        context.set_trailing_metadata((("x-stream-trailer", "after-data"),))
        context.set_code(grpc.StatusCode.RESOURCE_EXHAUSTED)
        context.set_details("quota used up")
        yield b"before-failure"

    def _bidi(self, requests, context):
        for message in requests:
            yield message

    def _hang(self, request: bytes, context: grpc.ServicerContext) -> bytes:
        self.hang_started.set()
        while context.is_active():
            time.sleep(0.02)
        self.cancelled.set()
        return b""

    def close(self) -> None:
        self.server.stop(grace=None)


class WebSocketUpstream:
    """Echoes every WebSocket message. `closed` is set when a session ends."""

    def __init__(self):
        self.closed = threading.Event()
        self.server = serve(self._echo, "127.0.0.1", 0, ping_interval=None)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _echo(self, connection: ServerConnection) -> None:
        try:
            for message in connection:
                connection.send(message)
        finally:
            self.closed.set()

    def close(self) -> None:
        self.server.shutdown()
