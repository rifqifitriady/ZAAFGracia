"""The process: start-up, readiness, watchdog pings, signals and exit codes (C4 spec sections 5.3 and 14)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import grpc
import pytest

from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc

from gateway_plugin_server import main

from helpers import run, socket_dir

SRC = str(Path(__file__).resolve().parents[1] / "src")
OWNERSHIP_RULE = "must be owned by root or by the server user and must not be writable by its group or by others"
MANIFEST = {
    "id": "demo",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object"},
}
PLUGIN = """
import time
from gateway_plugin_sdk import Continue, Mutation, before_upstream

@before_upstream
async def handle(request):
    if request.config.get("block"):
        with open(request.config["marker"], "w") as marker:
            marker.write("blocking")
        time.sleep(request.config["block"])  # blocks the event loop on purpose
    return Continue([Mutation.set("x-demo", "1")])
"""


@pytest.fixture
def layout():
    base = socket_dir()
    plugin_dir = Path(base) / "plugins" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "manifest.json").write_text(json.dumps(MANIFEST))
    (plugin_dir / "plugin.py").write_text(PLUGIN)
    config = Path(base) / "server.json"
    config.write_text(json.dumps({"socket_path": f"{base}/p.sock", "plugin_dir": f"{base}/plugins"}))
    yield base, config
    shutil.rmtree(base, ignore_errors=True)


def start(config: Path, *args: str, **env: str) -> subprocess.Popen:
    inherited = {k: v for k, v in os.environ.items() if k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID")}
    environment = {**inherited, "PYTHONPATH": SRC, **env}
    return subprocess.Popen(
        [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(config), *args],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def listen_for_notifications(base: str) -> tuple[socket.socket, str]:
    path = f"{base}/notify.sock"
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(path)
    receiver.settimeout(1)
    return receiver, path


def wait_for(receiver: socket.socket, process: subprocess.Popen, done: Callable[[list[str]], bool]) -> list[str]:
    """Reads notifications until `done(seen)`; fails after 30 s or when the process is gone."""
    seen: list[str] = []
    end = time.monotonic() + 30
    while time.monotonic() < end:
        try:
            seen.append(receiver.recv(64).decode())
        except socket.timeout:
            if process.poll() is not None:
                break
            continue
        if done(seen):
            return seen
    raise AssertionError(f"expected notification not received, got {seen}")


def drain(receiver: socket.socket) -> list[str]:
    """What is queued right now (the sender is gone or silent, so this does not wait)."""
    receiver.setblocking(False)
    seen: list[str] = []
    while True:
        try:
            seen.append(receiver.recv(64).decode())
        except BlockingIOError:
            return seen


def test_check_loads_the_configuration_and_the_plugins_and_exits(layout) -> None:
    _, config = layout
    with start(config, "--check") as process:
        out, _ = process.communicate(timeout=60)
        assert process.returncode == 0 and out.strip() == "ok: 1 plugin(s): demo"


def test_check_can_look_at_another_plugin_dir(layout) -> None:
    base, config = layout
    other = Path(base) / "other"
    other.mkdir()
    with start(config, "--check", "--plugin-dir", str(other)) as process:
        out, _ = process.communicate(timeout=60)
        assert process.returncode == 0 and out.strip() == "ok: 0 plugin(s): -"


def test_a_bad_configuration_or_plugin_exits_78_without_binding(layout) -> None:
    base, config = layout
    config.write_text("{")
    process = start(config)
    _, err = process.communicate(timeout=60)
    assert process.returncode == 78 and "configuration_error" in err
    config.write_text(json.dumps({"socket_path": f"{base}/p.sock", "plugin_dir": f"{base}/plugins"}))
    (Path(base) / "plugins" / "demo" / "plugin.py").write_text("x = 1\n")
    process = start(config)
    _, err = process.communicate(timeout=60)
    assert process.returncode == 78 and "exactly one @before_upstream handler" in err
    assert not os.path.exists(f"{base}/p.sock")


def test_a_missing_configuration_file_exits_78(layout) -> None:
    base, _ = layout
    process = start(Path(base) / "absent.json")
    _, err = process.communicate(timeout=60)
    assert process.returncode == 78 and "configuration_error" in err and "Traceback" not in err


@pytest.mark.parametrize(
    "source",
    [
        "raise RuntimeError('boom')\n",
        "import sys\nsys.exit(3)\n",
        "import asyncio\nraise asyncio.CancelledError()\n",
        "raise KeyError('secret-value-' * 100)\n",
    ],
)
def test_a_plugin_that_fails_at_import_exits_78_with_one_short_line_and_no_traceback(layout, source: str) -> None:
    _, config = layout
    (Path(layout[0]) / "plugins" / "demo" / "plugin.py").write_text(source)
    process = start(config)
    out, err = process.communicate(timeout=60)
    assert process.returncode == 78 and out == ""
    assert "Traceback" not in err and "File " not in err
    failures = [line for line in err.splitlines() if "plugin_error" in line]
    assert len(failures) == 1 and len(failures[0]) < 500


def test_what_a_plugin_reads_and_fails_on_at_import_never_reaches_the_log(layout) -> None:
    base, config = layout
    (Path(base) / "plugins" / "demo" / "plugin.py").write_text(
        f"value = open({str(config)!r}).read()\nint(value)\n"
    )
    with start(config, "--check") as process:
        out, err = process.communicate(timeout=60)
        assert process.returncode == 78 and out == ""
        assert "socket_path" not in err and "plugins" not in err.split("plugin_error", 1)[1]
        assert "ValueError at line 2" in err


def test_a_plugin_tree_others_can_write_exits_78_and_says_what_the_ownership_rule_is(layout) -> None:
    base, config = layout
    os.chmod(Path(base) / "plugins" / "demo", 0o775)
    with start(config, "--check") as process:
        out, err = process.communicate(timeout=60)
        assert process.returncode == 78 and out == ""
        assert OWNERSHIP_RULE in err and "Traceback" not in err


def test_a_live_socket_stops_the_start_with_exit_1_and_no_readiness(layout) -> None:
    base, config = layout
    receiver, notify_path = listen_for_notifications(base)
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(f"{base}/p.sock")
    holder.listen()
    try:
        with receiver:
            process = start(config, NOTIFY_SOCKET=notify_path, WATCHDOG_USEC="2000000")
            _, err = process.communicate(timeout=60)
            assert process.returncode == 1 and "another process is listening" in err and "Traceback" not in err
            assert drain(receiver) == []  # no READY=1, no WATCHDOG=1
    finally:
        holder.close()


def test_a_socket_directory_that_will_not_get_better_exits_78_and_a_busy_socket_exits_1(layout) -> None:
    base, config = layout
    os.chmod(base, 0o777)
    process = start(config)
    _, err = process.communicate(timeout=60)
    assert process.returncode == 78 and "socket_error" in err and "writable" in err and "Traceback" not in err
    os.chmod(base, 0o700)
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(f"{base}/p.sock")
    holder.listen()
    try:
        process = start(config)
        _, err = process.communicate(timeout=60)
        assert process.returncode == 1 and "another process is listening" in err
    finally:
        holder.close()


def test_a_stop_signal_before_readiness_sends_stopping_and_never_ready(layout, monkeypatch: pytest.MonkeyPatch) -> None:
    base, config = layout
    receiver, notify_path = listen_for_notifications(base)
    monkeypatch.setenv("NOTIFY_SOCKET", notify_path)
    monkeypatch.setenv("WATCHDOG_USEC", "2000000")

    async def serve_that_is_stopped_first(config, plugins, stop, ready) -> None:  # noqa: ANN001
        os.kill(os.getpid(), signal.SIGTERM)  # arrives after the handlers exist, before the server is ready
        await stop.wait()
        ready()
        await asyncio.sleep(0.5)  # a watchdog task, if one had been started, would ping now

    monkeypatch.setattr(main, "serve", serve_that_is_stopped_first)
    with receiver:
        assert run(main.amain(str(config), False)) == 0
        assert drain(receiver) == ["STOPPING=1"]


def test_a_failing_notification_is_logged_once_by_the_running_server(layout, caplog: pytest.LogCaptureFixture) -> None:
    base, config = layout
    missing = f"{base}/nobody-listens.sock"
    with start(config, NOTIFY_SOCKET=missing, WATCHDOG_USEC="1000000") as process:
        try:
            end = time.monotonic() + 30
            while not os.path.exists(f"{base}/p.sock") and time.monotonic() < end:
                time.sleep(0.01)
            time.sleep(1.5)  # several pings at 0.3 s: each one fails, only the first is logged
            process.send_signal(signal.SIGTERM)
            _, err = process.communicate(timeout=30)
        finally:
            process.kill()
    assert process.returncode == 0
    lines = [line for line in err.splitlines() if "notify_failed" in line]
    assert len(lines) == 1 and "FileNotFoundError" in lines[0] and missing not in err


def test_a_bad_plugin_sends_no_readiness(layout) -> None:
    base, config = layout
    (Path(base) / "plugins" / "demo" / "plugin.py").write_text("x = 1\n")
    receiver, notify_path = listen_for_notifications(base)
    with receiver:
        process = start(config, NOTIFY_SOCKET=notify_path)
        process.communicate(timeout=60)
        assert process.returncode == 78
        assert drain(receiver) == []


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_the_server_reports_ready_serves_and_stops_on_a_signal(layout, stop_signal: int) -> None:
    base, config = layout
    receiver, notify_path = listen_for_notifications(base)
    with receiver, start(config, NOTIFY_SOCKET=notify_path) as process:
        try:
            wait_for(receiver, process, lambda seen: "READY=1" in seen)
            # READY=1 means the socket is bound and serving: the first call must work.
            with grpc.insecure_channel(f"unix:{base}/p.sock") as channel:
                info = rpc.PluginServiceStub(channel).Describe(pb.DescribeRequest(), timeout=10)
            assert [p.name for p in info.plugins] == ["demo"]
            assert stat_mode(f"{base}/p.sock") == 0o660
            process.send_signal(stop_signal)
            wait_for(receiver, process, lambda seen: "STOPPING=1" in seen)
            assert process.wait(timeout=30) == 0
            assert not os.path.exists(f"{base}/p.sock")
            _, err = process.communicate()
            assert "Traceback" not in err
            assert drain(receiver) == []  # no WATCHDOG=1 without WATCHDOG_USEC
        finally:
            process.kill()


def stat_mode(path: str) -> int:
    return os.stat(path).st_mode & 0o777


def test_the_watchdog_pings_until_a_handler_blocks_the_loop(layout) -> None:
    base, config = layout
    marker = f"{base}/marker"
    receiver, notify_path = listen_for_notifications(base)
    # WATCHDOG_USEC 4000000: ping every 1.2 s, a loop away for more than 2 s is stalled (a 2 s margin
    # for a slow CI runner); the handler blocks for 3.5 s and the silence is watched for 3 s.
    with receiver, start(config, NOTIFY_SOCKET=notify_path, WATCHDOG_USEC="4000000") as process:
        try:
            wait_for(receiver, process, lambda seen: seen.count("WATCHDOG=1") >= 2)
            with grpc.insecure_channel(f"unix:{base}/p.sock") as channel:
                call = rpc.PluginServiceStub(channel).Execute.future(
                    pb.ExecuteRequest(
                        sdk_version="gateway.python/v1",
                        plugin_id="demo",
                        phase=pb.PHASE_BEFORE_UPSTREAM,
                        plugin_config_json=json.dumps({"block": 3.5, "marker": marker}).encode(),
                        remaining_timeout_ms=1000,
                    ),
                    timeout=30,
                )
                end = time.monotonic() + 30
                while not os.path.exists(marker) and time.monotonic() < end:
                    time.sleep(0.01)  # the handler has started and is about to block the loop
                try:
                    call.result()  # returns only after the 3.5 s block is over
                except grpc.RpcError:
                    pass
                drain(receiver)  # the pings sent before the block
                receiver.setblocking(True)
                receiver.settimeout(3.0)  # two and a half ping intervals of a healthy loop
                with pytest.raises(socket.timeout):
                    receiver.recv(64)
            assert process.poll() is None  # still running: systemd, not the process, restarts it
        finally:
            process.kill()
