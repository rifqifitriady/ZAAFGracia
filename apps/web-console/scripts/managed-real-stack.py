"""Starts the managed-console real stack (playwright.managed.config.ts): PostgreSQL 17 (a throwaway cluster),
the real control plane (`gateway_control`, C1/C2 code, with `payments` created and two generations published
through its API and the real `gatewayd` validator), a fake OIDC identity provider and the real console server
(`zaaf-console-managed`) on port 8095 serving the built console.

The stack also runs the distributor (`gateway-control distributor`, mutual TLS on a port of its own), so a node can connect.

A small stack-control server on 8197 changes who the browser signs in as, and sets up what the browser tests need:

    POST /idp    {"login_as": "vera"}                       (also "auth_time_offset": seconds)
    POST /fleet  {"action": "fresh_set"}                    -> {"name", "id"}: the next scratch set
                 {"action": "canary", "set": name}          -> {"rollout_id", "generation"}: registers a canary node that never
                                                               connects and publishes, so the rollout stays open
                 {"action": "nack", "set": name}            -> as canary, then a scripted node refuses the revision and the
                                                               script waits until the rollout is halted
                 {"action": "real_node", "set": name, "soak": 0}
                                                            -> sets the soak, registers a canary node, starts a real gatewayd
                                                               node and publishes a revision it can apply
                 {"action": "publish_twice", "set": name}   -> {"generation": 2}: two immediate revisions
                 {"action": "reset_nodes"}                  -> {}: stops scripted and real nodes

Needs PostgreSQL 17 (PG_BIN, the bin directory of a local install, for a throwaway cluster; or GATEWAY_CONTROL_TEST_DSN, a
server to create databases on, as in CI) and ZAAF_GATEWAYD (or target/release/gatewayd). Runs until
SIGTERM or SIGINT. Needs the control plane with C3a (rollouts, policy, nodes) and C2 (the distributor).
"""

from __future__ import annotations

import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
sys.path.insert(0, str(REPO / "python" / "managed-console" / "tests"))

from fake_idp import FakeIdp, SigningKey  # noqa: E402
from pki import TestCa  # noqa: E402
from real_fleet import RealNode, node_document, nack, register_node, rollout_of, scripted_node, wait_for  # noqa: E402
from real_stack import real_stack, variant  # noqa: E402

CONSOLE_PORT = 8095
CONTROL_PORT = 8197
IDP: FakeIdp | None = None
STACK: object | None = None
NODES: list = []
# The control server runs a thread per request: two /fleet calls at once must not both change the list of nodes.
NODES_LOCK = threading.Lock()
# The two generations of `payments` and the scratch sets use variants 1 and 2; these start well above.
VARIANTS = itertools.count(50)


class Control(BaseHTTPRequestHandler):
    """Only a program on this host posts here: a request that carries an Origin header (a web page, from any site)
    is refused, and an unknown path, key or body that is not an object is a 400."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def reply(self, status: int, body: dict | None = None) -> None:
        payload = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        if body is not None:
            self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("origin") is not None:
            return self.reply(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        except (ValueError, TypeError):
            return self.reply(400)
        if not isinstance(body, dict):
            return self.reply(400)
        if self.path == "/idp":
            if IDP is None or not set(body) <= {"login_as", "auth_time_offset"} or not body:
                return self.reply(400)
            if "login_as" in body and not (body["login_as"] is None or isinstance(body["login_as"], str)):
                return self.reply(400)
            if "auth_time_offset" in body and (not isinstance(body["auth_time_offset"], int) or isinstance(body["auth_time_offset"], bool)):
                return self.reply(400)
            for key, value in body.items():
                setattr(IDP, key, value)
            return self.reply(204)
        if self.path == "/fleet":
            if STACK is None:
                return self.reply(503, {"error": "the stack is not up yet"})
            try:
                answer = fleet(STACK, body)
            except (KeyError, TypeError, ValueError, AssertionError) as error:
                return self.reply(400, {"error": str(error)})
            except Exception as error:  # noqa: BLE001  a node that did not start, a control plane that refused: say so instead of dropping the connection
                return self.reply(500, {"error": f"{type(error).__name__}: {error}"})
            return self.reply(200, answer)
        self.reply(404)


def set_id_of(stack, name: str) -> str:
    for item in stack.call("GET", "/deployment-sets", "root").json()["items"]:
        if item["name"] == name:
            return item["id"]
    raise ValueError(f"no deployment set named {name}")


def keep_node(node: object) -> None:
    with NODES_LOCK:
        NODES.append(node)


def stop_nodes() -> list[str]:
    """Stops every node, one failing to stop does not leave the others running; answers what went wrong, by node."""
    with NODES_LOCK:
        nodes = list(NODES)
        NODES.clear()
    problems = []
    for node in nodes:
        try:
            node.stop() if isinstance(node, RealNode) else node.close()
        except Exception as error:  # noqa: BLE001
            problems.append(f"{type(node).__name__}: {type(error).__name__}: {error}")
    return problems


def fleet(stack, body: dict) -> dict:
    action = body.get("action")
    if action == "fresh_set":
        name, set_id = stack.fresh_set()
        return {"name": name, "id": set_id}
    if action == "reset_nodes":
        problems = stop_nodes()
        assert not problems, "some nodes did not stop cleanly: " + "; ".join(problems)
        return {}
    name = body["set"]
    if not isinstance(name, str):
        raise TypeError("set must be a name")
    set_id = set_id_of(stack, name)
    n = next(VARIANTS)
    if action == "publish_twice":
        for _ in range(2):
            current = stack.call("GET", f"/deployment-sets/{set_id}", "root").json()
            assert stack.publish(variant(next(VARIANTS)), current["generation"], current["draft_version"], set_id=set_id).status_code == 201
        return {"generation": 2}
    if action == "canary":
        register_node(stack, f"canary-{name}", set_id, canary=True)
        published = stack.publish(variant(n), 0, 0, set_id=set_id)
        assert published.status_code == 201, published.text
        return {"rollout_id": published.json()["rollout"]["id"], "generation": published.json()["generation"]}
    if action == "nack":
        node_id = f"nack-{name}"
        register_node(stack, node_id, set_id, canary=True)
        node = scripted_node(stack, node_id)
        keep_node(node)
        published = stack.publish(variant(n), 0, 0, set_id=set_id)
        assert published.status_code == 201, published.text
        rollout_id = published.json()["rollout"]["id"]
        nack(node, node_id, node.snapshot(), code="ROUTE_BACKEND_MISSING", pointer="/spec/routes/0/backend")
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "halted", 30, "the rollout to halt")
        return {"rollout_id": rollout_id, "generation": published.json()["generation"]}
    if action == "real_node":
        soak = body.get("soak", 0)
        policy = stack.call("GET", f"/deployment-sets/{set_id}/policy", "root")
        changed = stack.call("PUT", f"/deployment-sets/{set_id}/policy", "root", json={"canary_soak_seconds": soak, "max_stale_seconds": None},
                             headers={"If-Match": policy.headers["ETag"]})
        assert changed.status_code == 200, changed.text
        register_node(stack, f"real-{name}", set_id, canary=True)
        # A node that fails while starting stops its own process before the error reaches here (RealNode.__init__), so there is nothing to keep then.
        node = RealNode(stack, f"real-{name}")
        keep_node(node)
        published = stack.publish(node_document(node, n), 0, 0, set_id=set_id)
        assert published.status_code == 201, published.text
        return {"rollout_id": published.json()["rollout"]["id"], "generation": published.json()["generation"]}
    raise ValueError("unknown action")


def main() -> int:
    global IDP, STACK
    work = Path(tempfile.mkdtemp(prefix="zaaf-managed-real-"))
    os.chmod(work, 0o700)
    ca = TestCa(work)
    IDP = FakeIdp(ca, SigningKey("e2e-real-key"))
    control = ThreadingHTTPServer(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    console = None
    status = 0
    try:
        with real_stack(work, IDP, ca=ca) as stack:
            STACK = stack
            config = work / "console.json"
            config.write_text(json.dumps({
                "listen": {"address": f"127.0.0.1:{CONSOLE_PORT}"},
                "public_origin": f"http://127.0.0.1:{CONSOLE_PORT}",
                "control_plane": {"url": stack.url},
                "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
                "static_dir": str(WEB / "dist"),
            }))
            console = subprocess.Popen([sys.executable, "-m", "zaaf_console_managed", "serve", "--config", str(config)])
            while not stop.is_set() and console.poll() is None:
                time.sleep(0.2)
            # The console server ending on its own is a failure of the stack, whatever code it gave.
            if not stop.is_set() and console is not None and console.returncode is not None:
                status = console.returncode or 1
    finally:
        STACK = None
        if console is not None:
            console.terminate()
            try:
                console.wait(timeout=8)
            except subprocess.TimeoutExpired:
                console.kill()
        for problem in stop_nodes():
            print(f"managed-real-stack: {problem}", file=sys.stderr)
        control.shutdown()
        IDP.stop()
        shutil.rmtree(work, ignore_errors=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
