"""gatewayd must not change its environment once it has threads.

Pingora sets SSL_CERT_FILE and SSL_CERT_DIR (through `openssl-probe`) when the first TLS connector is
created. That is a `setenv`, and OpenSSL reads the same variables with `getenv` on any thread: glibc's
`setenv` may free the array another thread is walking, which killed gatewayd with SIGSEGV at start-up,
before its `starting` line, about once in a few hundred starts of the end-to-end suite. `gatewayd`
therefore sets the variables first thing in `main`, before it has a second thread.

These tests load a library that reads the environment on a thread in a tight loop (`getenv_hammer.c`),
which turns that rare crash into a frequent one for a gatewayd that still changes its environment late.
"""

from __future__ import annotations

import json
import signal
import subprocess
import time

import pytest

import env_hammer
from conftest import backend, gatewayd_bin, make_config
from upstreams import free_port

pytestmark = pytest.mark.skipif(not env_hammer.available(), reason="needs Linux and a C compiler")

STARTS = 60


def start_and_stop(config: dict, tmp_path, library, padding: int) -> str:
    """Starts gatewayd with the reader thread, waits for the ready line, stops it. Returns how it ended."""
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    log = tmp_path / "stderr"
    with open(log, "wb") as stderr:
        proc = subprocess.Popen(
            [str(gatewayd_bin()), "serve", "--config", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=stderr,
            # glibc's setenv frees the old environment array only when the grown array no longer fits its
            # allocation, which depends on how many variables there are: vary the count.
            env={"LD_PRELOAD": str(library), "PATH": "/usr/bin:/bin", **{f"ZAAF_PAD_{i}": "x" for i in range(padding)}},
        )
        deadline = time.monotonic() + 30
        ready = False
        while time.monotonic() < deadline and proc.poll() is None:
            if b'"event":"ready"' in log.read_bytes():
                ready = True
                break
            time.sleep(0.01)
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    if not ready:
        code = proc.returncode
        name = signal.Signals(-code).name if code is not None and code < 0 else f"exit code {code}"
        return f"not ready: {name}\n{log.read_text()}"
    return "ready"


def test_gatewayd_starts_every_time_while_another_thread_reads_the_environment(tmp_path_factory):
    library = env_hammer.build(tmp_path_factory.mktemp("hammer"))
    failures = []
    for index in range(STARTS):
        directory = tmp_path_factory.mktemp("start")
        config = make_config(free_port(), [backend("up", "127.0.0.1:9")])
        outcome = start_and_stop(config, directory, library, index % 4)
        if outcome != "ready":
            failures.append(f"start {index}: {outcome}")
    assert not failures, f"{len(failures)} of {STARTS} starts failed:\n" + "\n".join(failures[:5])
