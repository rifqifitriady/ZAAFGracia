"""WebSocket upstream for the streaming end-to-end tests (gRPC is added
with the gRPC tests). Binds 127.0.0.1 on a free port and runs on a daemon
thread.
"""

from __future__ import annotations

import threading

from websockets.sync.server import ServerConnection, serve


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
