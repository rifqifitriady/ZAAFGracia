"""The real plugin server (python/plugin-server) as a subprocess, for the end-to-end tests.

`RealPlugin` is to the real server what `FakePlugin` (plugin_servers.py) is to the fake:
`socket`, `kill()`, `restart()`, `stop()`, `wait_event()` and `drain()`. The scripted
behaviour comes from the test-only `chaos` plugin, steered through a control file (`control`).
The reference plugins `add-header` and `tier` are installed beside it.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / "python" / "plugin-server" / "src"
PLUGIN_SOURCES = [
    REPO / "plugins" / "python" / "add-header",
    REPO / "plugins" / "python" / "tier",
    Path(__file__).parent / "python_plugins" / "chaos",
]

# The tests build requests with the server's generated stubs.
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))


def _install_plugin(source: Path, target: Path) -> None:
    shutil.copytree(source, target)
    for path in [target, *target.rglob("*")]:
        os.chmod(path, 0o755 if path.is_dir() else 0o644)  # the loader refuses group- or world-writable files


class RealPlugin:
    def __init__(self, max_in_flight: int | None = None, env: dict[str, str] | None = None) -> None:
        # Short, private directory: Unix socket paths are limited to about 100 bytes.
        self.directory = tempfile.mkdtemp(prefix="zaaf-rp-", dir="/tmp")
        root = Path(self.directory)
        self.socket = str(root / "enrich.sock")
        plugins = root / "plugins"
        plugins.mkdir()
        os.chmod(plugins, 0o755)
        for source in PLUGIN_SOURCES:
            _install_plugin(source, plugins / source.name)
        self._control = root / "control.json"
        self._events = root / "events.jsonl"
        self._events.touch()
        self.control(mode="ok")
        settings = {"socket_path": self.socket, "plugin_dir": str(plugins)}
        if max_in_flight:
            settings["max_in_flight"] = max_in_flight
        self._config = root / "server.json"
        self._config.write_text(json.dumps(settings))
        self._env = {**os.environ, "PYTHONPATH": str(SOURCE), **(env or {})}
        self._log_path = root / "server.log"
        self._seen = 0
        self.proc: subprocess.Popen | None = None
        try:
            self._spawn()
        except BaseException:
            self.stop()
            raise

    @property
    def binding_config(self) -> dict:
        """The `config` of a `chaos` binding."""
        return {"control": str(self._control), "events": str(self._events)}

    def _spawn(self) -> None:
        log = open(self._log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(self._config)],
            env=self._env,
            stdout=log,
            stderr=log,
        )
        log.close()
        end = time.monotonic() + 15
        while time.monotonic() < end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"plugin server exited {self.proc.returncode}:\n{self._log_path.read_text()}")
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(self.socket)
                return
            except OSError:
                time.sleep(0.05)
            finally:
                probe.close()
        raise RuntimeError(f"plugin server did not listen within 15 s:\n{self._log_path.read_text()}")

    def control(self, **state: object) -> None:
        """Replaces the chaos plugin's control file (atomically): the next call follows it."""
        tmp = self._control.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self._control)

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self._events.read_text().splitlines() if line]

    def wait_event(self, kind: str, timeout: float = 5.0) -> dict:
        """The next event of `kind` not returned before."""
        end = time.monotonic() + timeout
        while True:
            events = self.events()
            for index in range(self._seen, len(events)):
                if events[index]["event"] == kind:
                    self._seen = index + 1
                    return events[index]
            if time.monotonic() >= end:
                raise AssertionError(f"no {kind} event within {timeout}s; got {events[self._seen:]}")
            time.sleep(0.02)

    def drain(self) -> list[dict]:
        events = self.events()[self._seen :]
        self._seen += len(events)
        return events

    def log(self) -> str:
        return self._log_path.read_text()

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def kill(self) -> None:
        """Ends the server without a goodbye (a crash)."""
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()

    def restart(self) -> None:
        """A new server process on the same socket path (the stale socket is removed by the server)."""
        self.kill()
        self._spawn()

    def stop(self) -> None:
        if self.alive():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        shutil.rmtree(self.directory, ignore_errors=True)

    def __enter__(self) -> RealPlugin:
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


def linux_root() -> bool:
    return sys.platform == "linux" and os.geteuid() == 0
