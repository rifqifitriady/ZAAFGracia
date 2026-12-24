"""systemd readiness and the event-loop watchdog (C4 spec sections 5.3 and 14).

`notify` speaks the `sd_notify` datagram protocol with the standard library only.
`LoopWatchdog` pings systemd from a task on the event loop, on purpose: a handler that
blocks the loop stops the pings by itself and systemd restarts the server after
`WatchdogSec`. (A ping from a separate thread would keep going while the loop is stuck,
which is exactly what the watchdog must not do.) It also notices a stall that ended
before systemd reacted (the loop was away for more than half the watchdog time) and then
stops pinging for good, so a server that has shown it can stall is restarted rather
than trusted.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

log = logging.getLogger("gateway_plugin_server.watchdog")

_SEND_TIMEOUT_SECONDS = 0.5  # a datagram to a full queue must not hold the event loop


def _deliver(message: str, environ: Mapping[str, str]) -> str | None:
    """Sends the datagram; None on success, else a short reason (an exception class name)."""
    address = environ.get("NOTIFY_SOCKET", "")
    if address.startswith("@"):
        address = "\0" + address[1:]  # a Linux abstract socket
    elif not address.startswith("/"):
        return "no_usable_socket"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | getattr(socket, "SOCK_CLOEXEC", 0)) as sock:
            sock.settimeout(_SEND_TIMEOUT_SECONDS)
            sock.connect(address)
            sock.sendall(message.encode())
    except (OSError, ValueError) as error:  # ValueError: an embedded NUL in the address
        return type(error).__name__
    return None


def notify(message: str, environ: Mapping[str, str] = os.environ) -> bool:
    """Sends `message` (for example `READY=1`) to `$NOTIFY_SOCKET`. False when there is no
    usable socket (the server was not started by systemd) or the send failed; a development
    run has no socket, so every call is then a no-op."""
    return _deliver(message, environ) is None


class Notifier:
    """`notify` for a running server: when `NOTIFY_SOCKET` is set but a send fails, one
    warning says so (the message kind and the exception class, never the path or a repeat
    per ping), because a lost `READY=1` or `WATCHDOG=1` otherwise ends in a systemd timeout
    with nothing in the log to explain it."""

    def __init__(self, environ: Mapping[str, str] = os.environ) -> None:
        self._environ = environ
        self._warned = False

    def __call__(self, message: str) -> bool:
        reason = _deliver(message, self._environ)
        if reason is not None and not self._warned and self._environ.get("NOTIFY_SOCKET"):
            self._warned = True
            log.warning("notify_failed message=%s reason=%s", message.split("=", 1)[0], reason)
        return reason is None


@dataclass(frozen=True, slots=True)
class Timings:
    interval: float  # seconds between pings
    stall_after: float  # a loop that was away longer than this is stalled
    tick: float  # how often the loop checks itself

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] = os.environ) -> Timings | None:
        """Timings for `WATCHDOG_USEC`; None when systemd asked for no watchdog, or asked
        another process. With `WatchdogSec=10`: ping every 3 s, stalled after 5 s."""
        raw = environ.get("WATCHDOG_USEC", "")
        pid = environ.get("WATCHDOG_PID")
        if pid is not None and pid != str(os.getpid()):
            return None
        if not (raw.isascii() and raw.isdigit()):
            return None
        try:
            microseconds = int(raw)
        except ValueError:  # more digits than int() will read
            return None
        if microseconds <= 0:
            return None
        interval = microseconds * 3 / 10_000_000
        return cls(interval=interval, stall_after=microseconds / 2_000_000, tick=min(0.25, interval / 4))


class LoopWatchdog:
    def __init__(
        self,
        ping: Callable[[], object],
        timings: Timings,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._ping = ping
        self._timings = timings
        self._clock = clock
        self._sleep = sleep
        self.stalled = False
        self.pings = 0

    async def run(self) -> None:
        """Pings until the loop is seen to stall; then only watches (and logs once)."""
        last_tick = last_ping = self._clock()
        self._send()
        while True:
            await self._sleep(self._timings.tick)
            now = self._clock()
            gap, last_tick = now - last_tick, now
            if not self.stalled and gap > self._timings.stall_after:
                self.stalled = True
                log.error("loop_stalled seconds=%.1f: pings stop, systemd will restart the server", gap)
            if not self.stalled and now - last_ping >= self._timings.interval:
                last_ping = now
                self._send()

    def _send(self) -> None:
        self.pings += 1
        self._ping()
