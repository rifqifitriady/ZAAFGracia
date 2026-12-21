"""Starts the managed-console fake stack (playwright.managed-fake.config.ts): the real console server
(`zaaf-console-managed`) on port 8094 serving the built console, a fake OIDC identity provider, and a
scripted fake control plane on port 8194. A third, stack-control server on 8196 lets a test change what
the fake control plane answers and what the identity provider does, so every state that is hard to produce
(canary soak, halted with NACK codes, stale nodes, control plane down, session expiry) is deterministic.

    POST /state   {"<key>": value, ...}  replaces those keys of the control plane's data
    POST /reset                           back to the default data, identity provider and control plane up
    POST /idp     {"login_as": "vera", "deny": null, "available": true, "fail_refresh": false}
    POST /cp      {"up": false}           stops (or starts) the control plane's listener

The control server only answers a program on this host: a request carrying an Origin header is refused (403), and
an unknown path, an unknown key or a body that is not an object is a 400. `path_faults` makes one path under a set
(for example `nodes`) answer with a status while the rest of the control plane works.

The fake control plane decodes the `sub` of the Bearer token (the identity provider signs it; nothing is
verified here, the real control plane does that in the real-stack suite) and answers per user: `users`
maps a subject to `{"global": role|null, "sets": {set name: role}}`.

Runs until SIGTERM or SIGINT, then stops the console server and removes its temporary directory.
"""

from __future__ import annotations

import base64
import copy
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

WEB = Path(__file__).resolve().parent.parent
REPO = WEB.parent.parent
sys.path.insert(0, str(REPO / "python" / "managed-console" / "tests"))

from fake_idp import FakeIdp, SigningKey  # noqa: E402
from pki import TestCa  # noqa: E402

CONSOLE_PORT = 8094
CP_PORT = 8194
CONTROL_PORT = 8196
ROLES = ["viewer", "editor", "publisher", "admin"]

PAYMENTS = "11111111-1111-4111-8111-111111111111"
SEARCH = "22222222-2222-4222-8222-222222222222"
ROLLOUT = "33333333-3333-4333-8333-333333333333"
SHA = "ab" * 32
# The content hashes the nodes and the rollout name for generations 5 (desired) and 4 (baseline): the revisions carry the same ones.
HASHES = {5: SHA, 4: "cd" * 32}


# The real command line of the console server (`python -m zaaf_console_managed`), with one change: the sign-in
# rate limit (a burst of 20, then one every 2 s per client address, which the server's own tests cover) is lifted.
# The suite starts about 150 sign-ins from one address within minutes and would otherwise be refused with 429.
LAUNCH = """
import sys
import zaaf_console_managed.app as app
from zaaf_console_managed.cli import main

limit = app.ClientRateLimit
app.ClientRateLimit = lambda **options: limit(**{**options, "burst": 100_000, "per_second": 1_000.0})
sys.exit(main(sys.argv[1:]))
"""


def default_state() -> dict:
    node = lambda name, **over: {  # noqa: E731
        "node_id": name, "description": None, "canary": False, "cohort": False, "connected": True,
        "connected_at": "2026-12-16T10:00:00Z", "last_seen_at": "2026-12-16T11:59:30Z", "runtime_version": "1.0.0",
        "capabilities": ["managed_staleness"], "compatibility": "compatible", "missing_capabilities": [],
        "certificate": {"serial": "01", "not_after": "2099-12-16T00:00:00Z"},
        "active": {"epoch": 1, "generation": 5, "content_sha256": SHA}, "desired": {"epoch": 1, "generation": 5, "content_sha256": SHA},
        "converged": True, "stale_after": None,
        "last_result": {"status": "ack", "epoch": 1, "generation": 5, "at": "2026-12-16T11:00:00Z", "errors": []}, **over,
    }
    document = lambda routes: {  # noqa: E731
        "apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "metadata": {"name": "payments"},
        "spec": {"listeners": [{"id": "http"}], "routes": [{"id": f"r{i}"} for i in range(routes)],
                 "backends": [{"id": "api", "token": "do-not-show"}], "policies": [], "plugins": []},
    }
    revision = lambda g, **over: {  # noqa: E731
        "set_id": PAYMENTS, "generation": g, "content_sha256": HASHES.get(g, f"{g:02d}" * 32), "draft_version": g, "published_by": "pat-publisher",
        "published_at": f"2026-12-{10 + g}T10:00:00Z", "kind": "publish", "rollback_of": None, "max_stale_seconds": None, **over,
    }
    return {
        "users": {
            "vera": {"global": None, "sets": {"payments": "viewer", "search": "viewer"}},
            "ed": {"global": None, "sets": {"payments": "editor", "search": "viewer"}},
            "pub": {"global": None, "sets": {"payments": "publisher", "search": "viewer"}},
            "adm": {"global": "admin", "sets": {}},
            "nobody": {"global": None, "sets": {}},
        },
        "sets": [
            {"id": PAYMENTS, "name": "payments", "created_at": "2026-12-01T09:00:00Z", "generation": 5, "draft_version": 3},
            {"id": SEARCH, "name": "search", "created_at": "2026-12-02T09:00:00Z", "generation": 0, "draft_version": 0},
        ],
        "revisions": {PAYMENTS: [{**revision(5), "document": document(3)}, {**revision(4), "document": document(2)}, {**revision(3), "document": document(1)}], SEARCH: []},
        "rollouts": {
            PAYMENTS: [{"id": ROLLOUT, "state": "promoted", "mode": "canary", "target_generation": 5, "baseline_generation": 4, "cohort_size": 1,
                        "created_by": "pat-publisher", "created_at": "2026-12-16T09:00:00Z", "promoted_at": "2026-12-16T09:30:00Z", "ended_at": None}],
            SEARCH: [],
        },
        "rollout_detail": {
            ROLLOUT: {
                "id": ROLLOUT, "set_id": PAYMENTS, "state": "promoted", "mode": "canary", "version": 4,
                "target": {"generation": 5, "content_sha256": SHA, "kind": "publish", "rollback_of": None},
                "baseline": {"generation": 4, "content_sha256": "cd" * 32}, "soak_seconds": 600, "gate_since": "2026-12-16T09:10:00Z",
                "promote_after": "2026-12-16T09:20:00Z", "created_by": "pat-publisher", "created_at": "2026-12-16T09:00:00Z",
                "promoted_by": "system:distributor", "promoted_at": "2026-12-16T09:30:00Z", "halted_by": None, "ended_at": None,
                "halt_reason": [], "cohort": [], "counts": {"on_target": 2, "on_baseline": 0, "other": 0, "none": 0},
            }
        },
        "policy": {
            PAYMENTS: {"set_id": PAYMENTS, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 2, "updated_by": "ada-admin", "updated_at": "2026-12-10T08:00:00Z"},
            SEARCH: {"set_id": SEARCH, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 1, "updated_by": None, "updated_at": None},
        },
        "nodes": {
            PAYMENTS: {
                "desired": {"set_id": PAYMENTS, "epoch": 1, "generation": 5, "content_sha256": SHA}, "rollout": None,
                "summary": {"registered": 2, "connected": 2, "converged": 2, "nacked": 0, "cohort": 0,
                            "generations": [{"epoch": 1, "generation": 5, "nodes": 2}]}, "items": [node("node-a"), node("node-b")], "next_after": None,
            },
            SEARCH: {"desired": {"set_id": SEARCH, "epoch": 1, "generation": 0, "content_sha256": None}, "rollout": None,
                     "summary": {"registered": 0, "connected": 0, "converged": 0, "nacked": 0, "cohort": 0, "generations": []},
                     "items": [], "next_after": None},
        },
        "audit": [
            {"id": 3, "ts": "2026-12-16T09:30:00Z", "actor": "system:distributor", "role": None, "action": "rollout.promote", "set_id": PAYMENTS, "result": "ok",
             "request_id": "44444444-4444-4444-8444-444444444443", "details": {"rollout_id": ROLLOUT, "automatic": True, "generation": 5}},
            {"id": 2, "ts": "2026-12-16T09:00:00Z", "actor": "pat-publisher", "role": "publisher", "action": "revision.publish", "set_id": PAYMENTS, "result": "ok",
             "request_id": "44444444-4444-4444-8444-444444444442", "details": {"generation": 5}},
            {"id": 1, "ts": "2026-12-15T09:00:00Z", "actor": "ed-editor", "role": "editor", "action": "draft.update", "set_id": PAYMENTS, "result": "conflict",
             "request_id": "44444444-4444-4444-8444-444444444441", "details": {}},
        ],
        "fault": None,
        # Faults of single paths under a deployment set, by path ("nodes", "rollouts"): {"status": 500, "body": {...}}.
        "path_faults": {},
    }


LOCK = threading.Lock()
STATE = default_state()
IDP: FakeIdp | None = None


def subject_of(token: str) -> str:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]


class ControlPlane(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def send_json(self, status: int, body: object, headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/problem+json" if status >= 400 else "application/json")
        self.send_header("content-length", str(len(raw)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def problem(self, status: int, code: str, **extra: object) -> None:
        self.send_json(status, {"type": "about:blank", "title": code, "status": status, "code": code, "request_id": "00000000-0000-4000-8000-000000000000", **extra})

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health/live":
            return self.send_json(200, {"status": "live"})
        with LOCK:
            state = copy.deepcopy(STATE)
        if state["fault"]:
            return self.send_json(state["fault"]["status"], state["fault"].get("body", {"code": "internal"}))
        auth = self.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return self.problem(401, "authentication_required")
        user = state["users"].get(subject_of(auth[7:]), {"global": None, "sets": {}})
        parts = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        path = parts.path.removeprefix("/api/v1")

        def role_on(s: dict) -> str | None:
            names = [r for r in (user["global"], user["sets"].get(s["name"])) if r]
            return max(names, key=ROLES.index) if names else None

        visible = [s for s in state["sets"] if role_on(s)]
        if path == "/me":
            return self.send_json(200, {"issuer": IDP.issuer if IDP else "", "subject": subject_of(auth[7:]), "global_role": user["global"],
                                        "set_roles": [{"set_id": s["id"], "name": s["name"], "role": role_on(s)} for s in state["sets"]]})
        if path == "/deployment-sets":
            return self.send_json(200, {"items": visible})
        if path == "/audit":
            if not visible:
                return self.problem(403, "forbidden", required_role="viewer")
            ids = {s["id"] for s in visible}
            rows = [r for r in state["audit"] if r["set_id"] in ids or r["set_id"] is None]
            if query.get("set_id"):
                rows = [r for r in rows if r["set_id"] == query["set_id"]]
            for key in ("action", "actor", "result"):
                if query.get(key):
                    rows = [r for r in rows if r[key] == query[key]]
            return self.page(rows, "id", query)
        parts_ = path.strip("/").split("/")
        if len(parts_) >= 2 and parts_[0] == "deployment-sets":
            target = next((s for s in state["sets"] if s["id"] == parts_[1]), None)
            if target is None:
                return self.problem(404, "deployment_set_not_found")
            if not role_on(target):
                return self.problem(403, "forbidden", required_role="viewer")
            rest = parts_[2:]
            fault = state["path_faults"].get("/".join(rest))
            if fault:
                return self.send_json(fault["status"], fault.get("body", {"code": "internal"}))
            if not rest:
                return self.send_json(200, target)
            if rest == ["revisions"]:
                return self.page(state["revisions"].get(target["id"], []), "generation", query, headers={"ETag": f'"{target["generation"]}"'})
            if len(rest) == 2 and rest[0] == "revisions":
                found = next((r for r in state["revisions"].get(target["id"], []) if str(r["generation"]) == rest[1]), None)
                return self.send_json(200, found) if found else self.problem(404, "revision_not_found")
            if rest == ["rollouts"]:
                return self.page(state["rollouts"].get(target["id"], []), None, query)
            if len(rest) == 2 and rest[0] == "rollouts":
                found = state["rollout_detail"].get(rest[1])
                if not found or found["set_id"] != target["id"]:
                    return self.problem(404, "rollout_not_found")
                return self.send_json(200, found, {"ETag": f'"{found["version"]}"'})
            if rest == ["policy"]:
                return self.send_json(200, state["policy"].get(target["id"], default_state()["policy"][SEARCH] | {"set_id": target["id"]}))
            if rest == ["nodes"]:
                return self.send_json(200, state["nodes"].get(target["id"], default_state()["nodes"][SEARCH]))
        self.problem(404, "not_found")

    def page(self, rows: list, key: str | None, query: dict, headers: dict[str, str] | None = None) -> None:
        limit = int(query.get("limit", "50"))
        if query.get("before") and key:
            rows = [r for r in rows if r[key] < int(query["before"])]
        out = rows[:limit]
        more = len(rows) > limit
        self.send_json(200, {"items": out, "next_before": out[-1][key] if (more and key) else None}, headers)


IDP_KEYS = {"login_as", "deny", "available", "fail_refresh", "delay"}


class Control(BaseHTTPRequestHandler):
    """The stack-control server. Only a program on this host posts to it: any request that carries an Origin header
    (a web page, from any site) is refused, an unknown path or key is a 400, and nothing but the keys listed above is set."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def reply(self, status: int) -> None:
        self.send_response(status)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        global STATE
        if self.headers.get("origin") is not None:
            return self.reply(403)
        try:
            raw = self.rfile.read(int(self.headers.get("content-length", "0")) or 0) or b"{}"
            body = json.loads(raw)
        except (ValueError, TypeError):
            return self.reply(400)
        if not isinstance(body, dict):
            return self.reply(400)
        if self.path == "/state":
            if not set(body) <= set(default_state()):
                return self.reply(400)
            with LOCK:
                STATE.update(body)
        elif self.path == "/reset":
            if body:
                return self.reply(400)
            with LOCK:
                STATE = default_state()
            reset_idp()
            set_cp(True)
        elif self.path == "/idp":
            assert IDP is not None
            if not set(body) <= IDP_KEYS:
                return self.reply(400)
            for key, value in body.items():
                setattr(IDP, key, value)
        elif self.path == "/cp":
            if set(body) != {"up"} or not isinstance(body["up"], bool):
                return self.reply(400)
            set_cp(body["up"])
        else:
            return self.reply(404)
        self.reply(204)


class Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


CP: Server | None = None


def set_cp(up: bool) -> None:
    global CP
    if up and CP is None:
        CP = Server(("127.0.0.1", CP_PORT), ControlPlane)
        threading.Thread(target=CP.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    elif not up and CP is not None:
        CP.shutdown()
        CP.server_close()
        CP = None


def reset_idp() -> None:
    assert IDP is not None
    IDP.login_as, IDP.deny, IDP.available, IDP.fail_refresh, IDP.delay = None, None, True, False, 0.0


def main() -> int:
    global IDP
    work = Path(tempfile.mkdtemp(prefix="zaaf-managed-fake-"))
    os.chmod(work, 0o700)
    ca = TestCa(work)
    IDP = FakeIdp(ca, SigningKey("e2e-key"))
    set_cp(True)
    control = Server(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    config = work / "console.json"
    config.write_text(json.dumps({
        "listen": {"address": f"127.0.0.1:{CONSOLE_PORT}"},
        "public_origin": f"http://127.0.0.1:{CONSOLE_PORT}",
        "control_plane": {"url": f"http://127.0.0.1:{CP_PORT}"},
        "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
        "static_dir": str(WEB / "dist"),
    }))
    # The console server logs one JSON line per request to stderr: silent unless ZAAF_E2E_STACK_LOG=1.
    quiet = None if os.environ.get("ZAAF_E2E_STACK_LOG") == "1" else subprocess.DEVNULL
    console = subprocess.Popen([sys.executable, "-c", LAUNCH, "serve", "--config", str(config)], stdout=quiet, stderr=quiet)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    status = 0
    try:
        while not stop.is_set() and console.poll() is None:
            time.sleep(0.2)
        # The console server ending on its own is a failure of the stack, whatever code it gave.
        if not stop.is_set() and console.returncode is not None:
            status = console.returncode or 1
    finally:
        console.terminate()
        try:
            console.wait(timeout=8)
        except subprocess.TimeoutExpired:
            console.kill()
        control.shutdown()
        set_cp(False)
        IDP.stop()
        import shutil

        shutil.rmtree(work, ignore_errors=True)
    return status


if __name__ == "__main__":
    sys.exit(main())
