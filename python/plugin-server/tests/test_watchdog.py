"""systemd notification and the loop watchdog (C4 spec sections 5.3 and 14)."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time

import pytest

from gateway_plugin_server import watchdog as watchdog_module
from gateway_plugin_server.watchdog import LoopWatchdog, Notifier, Timings, notify

from helpers import run, socket_dir


def test_notify_sends_the_datagram_to_the_notify_socket() -> None:
    directory = socket_dir()
    path = os.path.join(directory, "notify")
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        receiver.bind(path)
        receiver.settimeout(5)
        assert notify("READY=1", {"NOTIFY_SOCKET": path})
        assert receiver.recv(64) == b"READY=1"
    finally:
        receiver.close()
        os.unlink(path)
        os.rmdir(directory)


def test_notify_without_a_usable_socket_does_nothing() -> None:
    assert notify("READY=1", {}) is False
    assert notify("READY=1", {"NOTIFY_SOCKET": ""}) is False
    assert notify("READY=1", {"NOTIFY_SOCKET": "relative"}) is False
    assert notify("READY=1", {"NOTIFY_SOCKET": "/nonexistent/notify"}) is False
    assert notify("READY=1", {"NOTIFY_SOCKET": "/tmp/a\0b"}) is False


def test_notify_does_not_hang_on_a_receiver_that_never_reads() -> None:
    directory = socket_dir()
    path = os.path.join(directory, "notify")
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        receiver.bind(path)
        started = time.monotonic()
        sent = 0
        while sent < 100_000 and notify("WATCHDOG=1", {"NOTIFY_SOCKET": path}):
            sent += 1
        # Either the queue filled and the next send gave up (False) after its short
        # timeout, or the kernel queue is huge; a hang would be minutes, not seconds.
        assert sent >= 1
        assert time.monotonic() - started < 30
    finally:
        receiver.close()
        os.unlink(path)
        os.rmdir(directory)


def test_an_abstract_notify_address_is_connected_with_a_leading_nul(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    class FakeSocket:
        def __init__(self, *args: object) -> None:
            pass

        def __enter__(self) -> FakeSocket:
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def settimeout(self, value: float) -> None:
            pass

        def connect(self, address: object) -> None:
            seen.append(address)

        def sendall(self, data: bytes) -> None:
            seen.append(data)

    monkeypatch.setattr(watchdog_module.socket, "socket", FakeSocket)
    assert notify("READY=1", {"NOTIFY_SOCKET": "@abstract-name"})
    assert seen == ["\0abstract-name", b"READY=1"]


def test_a_notifier_logs_the_first_failure_once_with_the_class_name_only(caplog: pytest.LogCaptureFixture) -> None:
    directory = socket_dir()
    path = os.path.join(directory, "gone")
    try:
        notifier = Notifier({"NOTIFY_SOCKET": path})
        with caplog.at_level(logging.WARNING, logger="gateway_plugin_server.watchdog"):
            assert [notifier("READY=1"), notifier("WATCHDOG=1"), notifier("WATCHDOG=1")] == [False, False, False]
        assert [r.getMessage() for r in caplog.records] == ["notify_failed message=READY reason=FileNotFoundError"]
        assert path not in caplog.text
    finally:
        os.rmdir(directory)


def test_a_notifier_without_a_notify_socket_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="gateway_plugin_server.watchdog"):
        assert Notifier({})("READY=1") is False
    assert caplog.records == []


def test_a_notifier_that_delivers_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    directory = socket_dir()
    path = os.path.join(directory, "notify")
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        receiver.bind(path)
        receiver.settimeout(5)
        with caplog.at_level(logging.WARNING, logger="gateway_plugin_server.watchdog"):
            assert Notifier({"NOTIFY_SOCKET": path})("READY=1") is True
        assert receiver.recv(64) == b"READY=1" and caplog.records == []
    finally:
        receiver.close()
        os.unlink(path)
        os.rmdir(directory)


def test_timings_follow_the_watchdog_time_systemd_gave() -> None:
    assert Timings.from_environ({"WATCHDOG_USEC": "10000000"}) == Timings(interval=3.0, stall_after=5.0, tick=0.25)
    assert Timings.from_environ({}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "0"}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "x"}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "\u00b2"}) is None  # a digit that int() refuses
    assert Timings.from_environ({"WATCHDOG_USEC": "9" * 5000}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "10000000", "WATCHDOG_PID": "1"}) is None
    assert Timings.from_environ({"WATCHDOG_USEC": "10000000", "WATCHDOG_PID": str(os.getpid())}) is not None
    assert Timings.from_environ({"WATCHDOG_USEC": "600000"}) == Timings(interval=0.18, stall_after=0.3, tick=0.045)


class Clock:
    """A clock and a sleep that move together, so a test decides how long the loop was away."""

    def __init__(self, *, stalls: dict[int, float] | None = None, ticks: int) -> None:
        self.now = 1000.0
        self.calls = 0
        self.ticks = ticks
        self.stalls = stalls or {}

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if self.calls >= self.ticks:
            raise asyncio.CancelledError
        self.calls += 1
        self.now += seconds + self.stalls.get(self.calls, 0.0)
        await asyncio.sleep(0)


def watch(clock: Clock, timings: Timings) -> tuple[LoopWatchdog, list[float]]:
    pings: list[float] = []
    return LoopWatchdog(lambda: pings.append(clock.now), timings, clock, clock.sleep), pings


def drive(watchdog: LoopWatchdog) -> None:
    async def scenario() -> None:
        try:
            await watchdog.run()
        except asyncio.CancelledError:
            pass

    run(scenario())


def test_a_healthy_loop_pings_at_the_interval() -> None:
    clock = Clock(ticks=24)  # 6 seconds of 0.25 s ticks
    watchdog, pings = watch(clock, Timings(interval=3.0, stall_after=5.0, tick=0.25))
    drive(watchdog)
    assert pings == [1000.0, 1003.0, 1006.0]
    assert watchdog.pings == 3 and not watchdog.stalled


def test_a_stall_stops_the_pings_for_good_and_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    clock = Clock(ticks=80, stalls={4: 6.0})  # the loop was away for 6 s, then ran normally for 19 s
    watchdog, pings = watch(clock, Timings(interval=3.0, stall_after=5.0, tick=0.25))
    with caplog.at_level(logging.ERROR, logger="gateway_plugin_server.watchdog"):
        drive(watchdog)
    assert watchdog.stalled
    assert pings == [1000.0]  # the first ping; none after the stall although many intervals passed
    assert [r.getMessage().split()[0] for r in caplog.records] == ["loop_stalled"]


def test_a_gap_of_exactly_the_stall_time_is_not_a_stall() -> None:
    clock = Clock(ticks=16, stalls={4: 4.75})  # tick 0.25 plus 4.75 is 5.0 s
    watchdog, pings = watch(clock, Timings(interval=3.0, stall_after=5.0, tick=0.25))
    drive(watchdog)
    assert not watchdog.stalled and len(pings) >= 2


def test_a_healthy_loop_keeps_pinging_on_a_real_loop() -> None:
    async def scenario() -> None:
        reached = asyncio.Event()
        pings: list[float] = []

        def ping() -> None:
            pings.append(time.monotonic())
            if len(pings) >= 4:
                reached.set()

        # Four pings need about 0.06 s; a stall would need the loop to be away for 5 s.
        watchdog = LoopWatchdog(ping, Timings(interval=0.02, stall_after=5.0, tick=0.005))
        task = asyncio.create_task(watchdog.run())
        await asyncio.wait_for(reached.wait(), timeout=30)
        task.cancel()
        assert not watchdog.stalled

    run(scenario())


def test_a_blocked_loop_stops_the_pings_for_good_on_a_real_loop() -> None:
    async def scenario() -> None:
        first = asyncio.Event()
        watchdog = LoopWatchdog(first.set, Timings(interval=0.05, stall_after=0.5, tick=0.01))
        task = asyncio.create_task(watchdog.run())
        await asyncio.wait_for(first.wait(), timeout=30)
        assert not watchdog.stalled
        before = watchdog.pings
        time.sleep(1.0)  # a handler that blocks the event loop for twice the stall time
        await asyncio.sleep(0.5)  # the loop runs again: the watchdog must have seen the gap
        assert watchdog.stalled
        assert watchdog.pings == before  # none after the stall
        task.cancel()

    run(scenario())
