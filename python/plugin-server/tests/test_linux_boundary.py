"""The credential boundary of C4 spec section 15, item 11 (Linux, root only).

The server runs as an unprivileged user that is in none of the groups of the files below, the way
`gateway-plugin` is not in group `gateway`. A plugin that tries to read a gateway-owned canary file,
connect to a gateway-owned socket or find a gateway variable in its environment must fail. This is a
check of the process boundary, not of systemd hardening (that is checked on a lab host, see the runbook).
Set ZAAF_REQUIRE_LINUX_BOUNDARY=1 (CI does) to turn a skip into a failure.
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

import grpc
import pytest

from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc

SRC = str(Path(__file__).resolve().parents[1] / "src")
UNPRIVILEGED = 65534  # nobody / nogroup
MANIFEST = {
    "id": "probe",
    "version": "0.1.0",
    "sdk_version": "gateway.python/v1",
    "entrypoint": "plugin.py",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "config_schema": {"type": "object"},
}
PROBE = '''
import os
import socket
from gateway_plugin_sdk import Continue, Mutation, before_upstream

def can_read(path):
    try:
        open(path, "rb").close()
        return "readable"
    except PermissionError:
        return "denied"
    except OSError as error:
        return "error-" + type(error).__name__

def can_connect(path):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(path)
        return "connected"
    except PermissionError:
        return "denied"
    except OSError as error:
        return "error-" + type(error).__name__
    finally:
        sock.close()

@before_upstream
async def handle(request):
    config = request.config
    answer = [can_read(config["canary_file"]), can_connect(config["admin_socket"])]
    leaked = sorted(k for k in os.environ if k.startswith(("GATEWAY", "ZAAF")))
    answer.append("env-clean" if not leaked else "env-leak:" + "+".join(leaked))
    answer.append("uid-%d" % os.geteuid())
    return Continue([Mutation.set("x-probe", ",".join(answer))])
'''


def require(reason: str) -> None:
    if os.environ.get("ZAAF_REQUIRE_LINUX_BOUNDARY") == "1":
        pytest.fail(reason)
    pytest.skip(reason)


# Gateway-looking variables in the TEST process: the server must not inherit them (it gets an explicit environment).
POLLUTION = ("ZAAF_BOUNDARY_PROBE_ENV", "GATEWAY_BOUNDARY_PROBE_ENV")


@pytest.fixture
def boundary(monkeypatch):
    if sys.platform != "linux" or os.geteuid() != 0:
        require("needs Linux and root")
    for name in POLLUTION:
        monkeypatch.setenv(name, "1")
    base = tempfile.mkdtemp(prefix="zp-b-", dir="/tmp")
    os.chmod(base, 0o755)
    try:
        # Gateway-owned things: root-only canary file and a root-only socket.
        canary = Path(base) / "canary"
        canary.write_text("not for plugins")
        os.chmod(canary, 0o640)
        admin = os.path.join(base, "admin.sock")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(admin)
            os.chmod(admin, 0o660)
            listener.listen()
            # The plugin side, readable by the unprivileged user.
            plugins = Path(base) / "plugins" / "probe"
            plugins.mkdir(parents=True)
            (plugins / "manifest.json").write_text(json.dumps(MANIFEST))
            (plugins / "plugin.py").write_text(PROBE)
            for path in [plugins.parent, plugins, *plugins.iterdir()]:
                os.chmod(path, 0o755 if path.is_dir() else 0o644)
            runtime = Path(base) / "run"
            runtime.mkdir()
            os.chown(runtime, UNPRIVILEGED, UNPRIVILEGED)
            os.chmod(runtime, 0o750)
            config = Path(base) / "server.json"
            config.write_text(json.dumps({"socket_path": f"{runtime}/p.sock", "plugin_dir": str(plugins.parent)}))
            os.chmod(config, 0o644)
            # The interpreter and the sources must be usable by the unprivileged user.
            try:
                subprocess.run(
                    [sys.executable, "-c", "import grpc, gateway_plugin_server"],
                    user=UNPRIVILEGED,
                    group=UNPRIVILEGED,
                    extra_groups=[],
                    check=True,
                    env={"PYTHONPATH": SRC},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                )
            except subprocess.CalledProcessError as error:
                detail = error.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["no output"]
                require(f"the unprivileged user cannot run this interpreter or read the sources ({detail[0]})")
            # A minimal environment: nothing of the gateway's (or of this test's) is inherited.
            environment = {"PATH": "/usr/bin:/bin", "PYTHONPATH": SRC, "HOME": "/nonexistent"}
            log_path = Path(base) / "server.log"  # opened by root: the unprivileged user needs no write access to base
            with open(log_path, "wb") as log:
                process = subprocess.Popen(
                    [sys.executable, "-m", "gateway_plugin_server.main", "--config", str(config)],
                    user=UNPRIVILEGED,
                    group=UNPRIVILEGED,
                    extra_groups=[],
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                )
            try:
                end = time.monotonic() + 15
                while True:
                    assert process.poll() is None, log_path.read_text()
                    assert time.monotonic() < end, "the server did not start"
                    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try:
                        probe.connect(f"{runtime}/p.sock")  # root may connect to the 0660 socket
                        break
                    except OSError:  # not bound yet, or not listening yet
                        time.sleep(0.05)
                    finally:
                        probe.close()
                yield {"socket": f"{runtime}/p.sock", "canary": str(canary), "admin": admin, "pid": process.pid}
            finally:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        finally:
            listener.close()
    finally:
        shutil.rmtree(base, ignore_errors=True)


def test_a_plugin_cannot_read_the_gateways_canary_or_reach_its_admin_socket(boundary) -> None:
    config = json.dumps({"canary_file": boundary["canary"], "admin_socket": boundary["admin"]}).encode()
    request = pb.ExecuteRequest(
        sdk_version="gateway.python/v1",
        plugin_id="probe",
        phase=pb.PHASE_BEFORE_UPSTREAM,
        plugin_config_json=config,
        remaining_timeout_ms=500,
    )
    with grpc.insecure_channel("unix:" + boundary["socket"]) as channel:
        # root may connect to the 0660 socket: the test client is the gateway side of the boundary.
        reply = rpc.PluginServiceStub(channel).Execute(request, timeout=5)
    [mutation] = reply.continue_action.request_header_mutations
    assert mutation.values[0].decode() == f"denied,denied,env-clean,uid-{UNPRIVILEGED}"


def test_the_server_environment_holds_no_gateway_variable(boundary) -> None:
    # The test process carries gateway-looking variables (see POLLUTION); the server was given an explicit environment.
    assert all(name in os.environ for name in POLLUTION)
    names = [n.split(b"=", 1)[0] for n in Path(f"/proc/{boundary['pid']}/environ").read_bytes().split(b"\0") if n]
    assert not [n for n in names if n.startswith((b"GATEWAY", b"ZAAF"))]
