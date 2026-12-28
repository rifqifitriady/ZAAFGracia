"""Starts the managed-console fake stack (playwright.managed-fake.config.ts): the real console server
(`zaaf-console-managed`) on port 8094 serving the built console, a fake OIDC identity provider, and a
scripted fake control plane on port 8194. A second console server on port 8098, with the shortest step-up window (60 s),
serves the one stale step-up scenario; it is started on every run, so port 8098 must be free as well. A third, stack-control server on 8196 lets a test change what
the fake control plane answers and what the identity provider does, so every state that is hard to produce
(canary soak, halted with NACK codes, stale nodes, control plane down, session expiry) is deterministic.

    POST /state   {"<key>": value, ...}  replaces those keys of the control plane's data
    POST /reset                           back to the default data, identity provider and control plane up
    POST /idp     {"login_as": "vera", "deny": null, "available": true, "fail_refresh": false}
    POST /idp     {"auth_time_offset": -300}   shifts the auth_time of the next browser sign-ins (a step-up that looks old)
    POST /cp      {"up": false}           stops (or starts) the control plane's listener
    POST /scenario {"name": "editing" | "advance" | "other_saves" | "other_publishes", "set": "payments"}
    POST /scenario {"name": "open_rollout" | "nack" | "other_halts" | "other_promotes" | "other_policy", "set": "payments"}
    GET  /calls                           the writes the control plane has received, oldest first
    GET  /rollout?set=NAME                the id, version and state of the newest rollout of a set
    GET  /idp/queries                     the prompt and max_age of each sign-in request the identity provider received

The control server only answers a program on this host: a request carrying an Origin header is refused (403), and
an unknown path, an unknown key or a body that is not an object is a 400. `path_faults` makes one path under a set
(for example `nodes`) answer with a status while the rest of the control plane works.

The fake control plane decodes the `sub` of the Bearer token (the identity provider signs it; nothing is
verified here, the real control plane does that in the real-stack suite) and answers per user: `users`
maps a subject to `{"global": role|null, "sets": {set name: role}}`. It keeps a draft per set and accepts the nine writes of
the console (create a set, save the draft, validate, publish, roll back, halt, force promote, edit the policy); `write_faults` makes one of them misbehave
once (reject, with optional headers such as Retry-After; drop the answer after or before applying; answer late). A malformed
fault is a 400 when it is added. It follows the shapes and the order of checks
of gateway_control/publish.py and simplifies on purpose: its validator refuses a route whose id starts with `bad-`
(the real gatewayd is in the real-stack suite), it has no distributor, and a set with no canary node publishes straight
to `promoted`. The four operations check the same things in the order of the control plane's routes (role, If-Match,
body, version, state); what the real routes answer is proved in the control plane's own tests and the real-stack suite.

Runs until SIGTERM or SIGINT, then stops the console server and removes its temporary directory.
"""

from __future__ import annotations

import base64
import copy
import datetime
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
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
STALE_PORT = 8098  # a second console server with the shortest step-up window (60 s), for the one stale step-up scenario
ROLES = ["viewer", "editor", "publisher", "admin"]

PAYMENTS = "11111111-1111-4111-8111-111111111111"
SEARCH = "22222222-2222-4222-8222-222222222222"
ROLLOUT = "33333333-3333-4333-8333-333333333333"
SHA = "ab" * 32
# The content hashes the nodes and the rollout name for generations 5 (desired) and 4 (baseline): the revisions carry the same ones.
HASHES = {5: SHA, 4: "cd" * 32}
EXAMPLE = json.loads((REPO / "examples" / "standalone" / "gateway.json").read_text())
SET_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
ETAG = re.compile(r'"(0|[1-9][0-9]{0,17})"')
MAX_DOCUMENT = 4 * 1024 * 1024
REQUEST_ID = "00000000-0000-4000-8000-000000000000"
OPEN_ROLLOUT = ("canary", "blocked", "halted")


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_of(document: object) -> str:
    """The content hash, by the control plane's rule: SHA-256 of the document as compact JSON with sorted keys."""
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def with_host(document: dict, host: str) -> dict:
    changed = copy.deepcopy(document)
    changed["spec"]["routes"][0]["hostnames"] = [host]
    return changed


def make_node(name: str, sha: str = SHA, generation: int = 5, **over: object) -> dict:
    ref = {"epoch": 1, "generation": generation, "content_sha256": sha}
    return {
        "node_id": name, "description": None, "canary": False, "cohort": False, "connected": True,
        "connected_at": "2026-12-16T10:00:00Z", "last_seen_at": "2026-12-16T11:59:30Z", "runtime_version": "1.0.0",
        "capabilities": ["managed_staleness"], "compatibility": "compatible", "missing_capabilities": [],
        "certificate": {"serial": "01", "not_after": "2099-12-16T00:00:00Z"},
        "active": dict(ref), "desired": dict(ref), "converged": True, "stale_after": None,
        "last_result": {"status": "ack", "epoch": 1, "generation": generation, "at": "2026-12-16T11:00:00Z", "errors": []}, **over,
    }


def summary_of(items: list[dict]) -> dict:
    generations: dict[tuple, dict] = {}
    for item in items:
        active = item["active"]
        key = (active["epoch"], active["generation"]) if active else (None, None)
        entry = generations.setdefault(key, {"epoch": key[0], "generation": key[1], "nodes": 0})
        entry["nodes"] += 1
    return {
        "registered": len(items), "connected": sum(1 for n in items if n["connected"]), "converged": sum(1 for n in items if n["converged"]),
        "nacked": sum(1 for n in items if (n["last_result"] or {}).get("status") == "nack"), "cohort": sum(1 for n in items if n["cohort"]),
        "generations": list(generations.values()),
    }


def role_of(state: dict, subject: str, target: dict) -> str | None:
    user = state["users"].get(subject, {"global": None, "sets": {}})
    names = [r for r in (user["global"], user["sets"].get(target["name"])) if r]
    return max(names, key=ROLES.index) if names else None


def at_least(role: str | None, needed: str) -> bool:
    return role is not None and ROLES.index(role) >= ROLES.index(needed)


def check(document: object) -> list[dict]:
    """The fake validator: a route whose id starts with `bad-` is refused (the real gatewayd is in the real-stack suite)."""
    routes = document.get("spec", {}).get("routes", []) if isinstance(document, dict) else []
    return [
        {"code": "ROUTE_INVALID", "pointer": f"/spec/routes/{i}", "message": "the fake validator refuses a route whose id starts with bad-"}
        for i, route in enumerate(routes)
        if isinstance(route, dict) and str(route.get("id", "")).startswith("bad-")
    ]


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
    node = make_node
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
                "desired": {"set_id": PAYMENTS, "epoch": 1, "generation": 5, "content_sha256": SHA},
                "rollout": {"id": ROLLOUT, "state": "promoted", "mode": "canary", "target_generation": 5, "baseline_generation": 4},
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
        # What the draft routes keep: the draft of each set, the validations by content hash, one-shot faults of writes, and a log of the writes.
        "drafts": {
            PAYMENTS: {"version": 3, "document": copy.deepcopy(EXAMPLE), "updated_by": "ed-editor", "updated_at": "2026-12-16T11:00:00Z"},
            SEARCH: {"version": 0, "document": None, "updated_by": "system:created", "updated_at": "2026-12-02T09:00:00Z"},
        },
        "validations": {},
        "write_faults": [],
        "calls": [],
    }


def editing_state() -> dict:
    """The keys that turn the default data into one a console can edit: three revisions whose documents are real
    configurations (generation 5 is the example), their true hashes, the draft equal to generation 5, and two nodes, one canary."""
    state = default_state()
    documents = {5: EXAMPLE, 4: with_host(EXAMPLE, "older.example"), 3: with_host(EXAMPLE, "oldest.example")}
    revisions = []
    for index, generation in enumerate((5, 4, 3)):
        revisions.append({**state["revisions"][PAYMENTS][index], "content_sha256": sha_of(documents[generation]), "document": copy.deepcopy(documents[generation])})
    sha5, sha4 = sha_of(documents[5]), sha_of(documents[4])
    items = [make_node("node-a", sha5, 5, canary=True), make_node("node-b", sha5, 5)]
    nodes = {**state["nodes"][PAYMENTS], "desired": {"set_id": PAYMENTS, "epoch": 1, "generation": 5, "content_sha256": sha5}, "summary": summary_of(items), "items": items}
    detail = copy.deepcopy(state["rollout_detail"][ROLLOUT])
    detail["target"]["content_sha256"] = sha5
    detail["baseline"]["content_sha256"] = sha4
    return {
        "sets": state["sets"],
        "revisions": {**state["revisions"], PAYMENTS: revisions},
        "rollouts": state["rollouts"],
        "rollout_detail": {ROLLOUT: detail},
        "policy": state["policy"],
        "nodes": {**state["nodes"], PAYMENTS: nodes},
        "audit": state["audit"],
        "drafts": state["drafts"],
        "validations": {},
        "write_faults": [],
        "calls": [],
    }


LOCK = threading.Lock()
STATE = default_state()
IDP: FakeIdp | None = None


def subject_of(token: str) -> str:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]


FAULT_MODES = ("reject", "drop", "drop_uncommitted", "delay")
FAULT_KEYS = {"match", "mode", "status", "body", "headers", "seconds"}


def faults_valid(faults: object) -> bool:
    """True when `write_faults` is a list of well-formed faults, so a mistake is a 400 when the fault is added and not
    a broken write after it was consumed."""
    def one(fault: object) -> bool:
        if not isinstance(fault, dict) or set(fault) - FAULT_KEYS or not isinstance(fault.get("match"), str) or fault.get("mode") not in FAULT_MODES:
            return False
        if fault["mode"] == "reject":
            status, headers = fault.get("status"), fault.get("headers", {})
            return (
                isinstance(status, int) and not isinstance(status, bool) and 400 <= status <= 599 and isinstance(fault.get("body", {}), dict)
                and isinstance(headers, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items())
            )
        if fault["mode"] == "delay":
            seconds = fault.get("seconds")
            return isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and 0 <= seconds <= 60
        return True

    return isinstance(faults, list) and all(one(f) for f in faults)


def refusal(status: int, code: str, headers: dict | None = None, **extra: object) -> tuple[int, dict, dict]:
    return status, {"type": "about:blank", "title": code, "status": status, "code": code, "request_id": REQUEST_ID, **extra}, headers or {}


def publish_options(body: object) -> tuple[int, str] | None:
    """(draft_version, mode) of a publish body, or None when it is not what the control plane accepts: a strict integer
    draft_version of 0 or more, an optional rollout holding only a mode of canary or immediate, and nothing else."""
    if not isinstance(body, dict) or set(body) - {"draft_version", "rollout"}:
        return None
    version = body.get("draft_version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        return None
    rollout = body.get("rollout")
    if rollout is not None and (not isinstance(rollout, dict) or set(rollout) - {"mode"} or rollout.get("mode", "canary") not in ("canary", "immediate")):
        return None
    return version, (rollout or {}).get("mode", "canary")


def cohort_row(node: dict, target: dict) -> dict:
    return {
        "node_id": node["node_id"], "registered": True, "connected": node["connected"], "active": node["active"],
        "on_target": bool(node["active"]) and node["active"]["generation"] == target["generation"], "last_result": node["last_result"],
    }


def create_set(state: dict, subject: str, body: object) -> tuple[int, dict, dict]:
    name = body.get("name") if isinstance(body, dict) and set(body) == {"name"} else None
    if not isinstance(name, str) or not SET_NAME.fullmatch(name):
        return refusal(422, "request_invalid")
    if state["users"].get(subject, {}).get("global") != "admin":
        return refusal(403, "forbidden", required_role="admin")
    if any(s["name"] == name for s in state["sets"]):
        return refusal(409, "deployment_set_exists")
    created = {"id": str(uuid.uuid4()), "name": name, "created_at": now(), "generation": 0, "draft_version": 0}
    sid = created["id"]
    state["sets"].append(created)
    state["revisions"][sid], state["rollouts"][sid] = [], []
    state["drafts"][sid] = {"version": 0, "document": None, "updated_by": "system:created", "updated_at": created["created_at"]}
    state["policy"][sid] = {"set_id": sid, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 1, "updated_by": None, "updated_at": None}
    state["nodes"][sid] = default_state()["nodes"][SEARCH] | {"desired": {"set_id": sid, "epoch": 1, "generation": 0, "content_sha256": None}}
    return 201, created, {"Location": f"/api/v1/deployment-sets/{sid}"}


def apply_write(state: dict, method: str, path: str, subject: str, raw: bytes, if_match: str | None) -> tuple[int, dict, dict]:
    """One write against `state` (the caller holds the lock). Returns (status, body, headers). Follows the order of checks of
    gateway_control/publish.py: the role, the If-Match header, the body, then (for a publish) the generation, the draft version,
    an empty draft, a draft that has not been validated and a draft that changes nothing."""
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        body = ValueError
    parts = path.strip("/").split("/")
    if (method, parts) == ("POST", ["deployment-sets"]):
        return refusal(422, "request_invalid") if body is ValueError else create_set(state, subject, body)
    target = next((s for s in state["sets"] if len(parts) > 1 and s["id"] == parts[1]), None) if parts[0] == "deployment-sets" else None
    if len(parts) < 3 or parts[0] != "deployment-sets":
        return refusal(404, "not_found")
    if target is None:
        return refusal(404, "deployment_set_not_found")
    sid, role, rest = target["id"], role_of(state, subject, target), parts[2:]
    draft = state["drafts"].setdefault(sid, {"version": 0, "document": None, "updated_by": "system:created", "updated_at": target["created_at"]})
    if rest[0] in ("rollback", "policy") or (rest[0] == "rollouts" and len(rest) == 3):
        return operation(state, target, role, subject, method, rest, body, if_match)
    needed = {("PUT", "draft"): "editor", ("POST", "draft/validate"): "editor", ("POST", "publish"): "publisher"}.get((method, "/".join(rest)))
    if needed is None:
        return refusal(404, "not_found")
    if not at_least(role, needed):
        return refusal(403, "forbidden", required_role=needed)

    def expected_of(required: bool) -> int | tuple[int, dict, dict] | None:
        if if_match is None:
            return refusal(428, "precondition_required") if required else None
        found = ETAG.fullmatch(if_match.strip())
        return int(found.group(1)) if found else refusal(400, "if_match_invalid")

    if (method, rest) == ("PUT", ["draft"]):
        expected = expected_of(True)
        if isinstance(expected, tuple):
            return expected
        document = body.get("document") if isinstance(body, dict) and set(body) == {"document"} else None
        if not isinstance(document, dict):
            return refusal(422, "request_invalid")
        if len(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()) > MAX_DOCUMENT:
            return refusal(413, "document_too_large")
        if expected != draft["version"]:
            return refusal(412, "version_conflict", {"ETag": f'"{draft["version"]}"'})
        draft.update(version=draft["version"] + 1, document=document, updated_by=subject, updated_at=now())
        target["draft_version"] = draft["version"]
        return 200, {"version": draft["version"], "content_sha256": sha_of(document), "updated_by": subject, "updated_at": draft["updated_at"]}, {"ETag": f'"{draft["version"]}"'}

    if (method, rest) == ("POST", ["draft", "validate"]):
        expected = expected_of(False)  # optional here, unlike a save and a publish
        if isinstance(expected, tuple):
            return expected
        if expected is not None and expected != draft["version"]:
            return refusal(412, "version_conflict", {"ETag": f'"{draft["version"]}"'})
        if draft["document"] is None:
            return refusal(409, "draft_empty")
        errors = check(draft["document"])
        sha = sha_of(draft["document"])
        state["validations"][sha] = {"valid": not errors, "validation_scope": "static", "errors": errors, "checked_at": now()}
        return 200, {"draft_version": draft["version"], "content_sha256": sha, **state["validations"][sha]}, {}

    expected = expected_of(True)
    if isinstance(expected, tuple):
        return expected
    options = None if body is ValueError else publish_options(body)
    if options is None:
        return refusal(422, "request_invalid")
    reviewed, mode = options
    if mode == "immediate" and not at_least(role, "admin"):
        return refusal(403, "forbidden", required_role="admin")
    generation = target["generation"]
    etag = {"ETag": f'"{generation}"'}
    if expected != generation:
        return refusal(412, "generation_conflict", etag)
    if reviewed != draft["version"]:
        return refusal(412, "version_conflict", etag)
    if draft["document"] is None:
        return refusal(409, "draft_empty")
    sha = sha_of(draft["document"])
    verdict = state["validations"].get(sha)
    if verdict is None or not verdict["valid"]:
        return refusal(409, "not_validated")
    revisions, policy = state["revisions"][sid], state["policy"][sid]
    if revisions and revisions[0]["content_sha256"] == sha and revisions[0]["max_stale_seconds"] == policy["max_stale_seconds"]:
        return refusal(409, "no_changes")
    return create_revision(state, target, role, subject, document=draft["document"], sha=sha, draft_version=draft["version"], mode=mode)


def audit_row(state: dict, subject: str, role: str | None, action: str, set_id: str, details: dict, stamp: str | None = None) -> None:
    state["audit"].insert(0, {
        "id": max([r["id"] for r in state["audit"]] or [0]) + 1, "ts": stamp or now(), "actor": subject, "role": role, "action": action,
        "set_id": set_id, "result": "ok", "request_id": REQUEST_ID, "details": details,
    })


def create_revision(state: dict, target: dict, role: str | None, subject: str, *, document: dict, sha: str, draft_version: int, mode: str,
                    kind: str = "publish", rollback_of: int | None = None) -> tuple[int, dict, dict]:
    """What a publish and a rollback do once every check has passed: the next generation, its rollout and the nodes' desired state."""
    sid, generation = target["id"], target["generation"]
    revisions, policy = state["revisions"][sid], state["policy"][sid]
    newest = generation + 1
    revision = {
        "set_id": sid, "generation": newest, "content_sha256": sha, "draft_version": draft_version, "published_by": subject, "published_at": now(),
        "kind": kind, "rollback_of": rollback_of, "max_stale_seconds": policy["max_stale_seconds"],
    }
    revisions.insert(0, {**revision, "document": copy.deepcopy(document)})
    target["generation"] = newest
    items = state["nodes"][sid]["items"]
    # A canary request takes the set's canary nodes and the cohort of the open rollout it supersedes; no cohort means
    # the rollout is promoted at once, as an immediate one (plan.create).
    inherited = {c["node_id"] for older in state["rollouts"][sid] if older["state"] in OPEN_ROLLOUT for c in state["rollout_detail"][older["id"]]["cohort"]}
    cohort = [] if mode == "immediate" else sorted(n["node_id"] for n in items if n["canary"] or n["node_id"] in inherited)
    promoted_generations = [r["target_generation"] for r in state["rollouts"][sid] if r["state"] == "promoted"]
    baseline = max(promoted_generations) if promoted_generations else None
    baseline_revision = next((r for r in revisions if r["generation"] == baseline), None)
    rollout_id, stamp = str(uuid.uuid4()), now()
    row = {
        "id": rollout_id, "state": "canary" if cohort else "promoted", "mode": "canary" if cohort else "immediate", "target_generation": newest,
        "baseline_generation": baseline, "cohort_size": len(cohort), "created_by": subject, "created_at": stamp,
        "promoted_at": None if cohort else stamp, "ended_at": None if cohort else stamp,
    }
    for older in state["rollouts"][sid]:
        if older["state"] in OPEN_ROLLOUT:
            older.update(state="superseded", ended_at=stamp)
            state["rollout_detail"][older["id"]].update(state="superseded", ended_at=stamp, version=state["rollout_detail"][older["id"]]["version"] + 1)
    state["rollouts"][sid].insert(0, row)
    reference = {"epoch": 1, "generation": newest, "content_sha256": sha}
    state["rollout_detail"][rollout_id] = {
        "id": rollout_id, "set_id": sid, "state": row["state"], "mode": row["mode"], "version": 1,
        "target": {"generation": newest, "content_sha256": sha, "kind": kind, "rollback_of": rollback_of},
        "baseline": {"generation": baseline, "content_sha256": baseline_revision["content_sha256"]} if baseline_revision else None,
        "soak_seconds": policy["canary_soak_seconds"], "gate_since": None, "promote_after": None, "created_by": subject, "created_at": stamp,
        "promoted_by": None if cohort else subject, "promoted_at": row["promoted_at"], "halted_by": None, "halt_reason": [], "ended_at": row["ended_at"],
        "cohort": [cohort_row(n, reference) for n in items if n["node_id"] in cohort],
        "counts": {"on_target": 0, "on_baseline": len(items), "other": 0, "none": 0},
    }
    state["nodes"][sid]["desired"] = {"set_id": sid, **reference}
    # The nodes answer carries the newest rollout, as the control plane builds it in the same read as `desired`.
    state["nodes"][sid]["rollout"] = {"id": rollout_id, "state": row["state"], "mode": row["mode"], "target_generation": newest, "baseline_generation": baseline}
    for item in items:
        item["cohort"] = item["node_id"] in cohort
        if item["cohort"] or not cohort:
            item["desired"], item["converged"] = dict(reference), False
    state["nodes"][sid]["summary"] = summary_of(items)
    details = {"generation": newest, "rollout_id": rollout_id, "rollout_mode": row["mode"], "draft_version": draft_version, "content_sha256": sha}
    audit_row(state, subject, role, f"revision.{kind}", sid, {**details, **({"rollback_of": rollback_of} if kind == "rollback" else {})}, stamp)
    summary = {"id": rollout_id, "mode": row["mode"], "state": row["state"], "cohort_size": len(cohort), "soak_seconds": policy["canary_soak_seconds"]}
    return 201, {**revision, "rollout": summary}, {"ETag": f'"{newest}"', "Location": f"/api/v1/deployment-sets/{sid}/revisions/{newest}"}


def whole(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def operation(state: dict, target: dict, role: str | None, subject: str, method: str, rest: list[str], body: object, if_match: str | None) -> tuple[int, dict, dict]:
    """Rollback, halt, force promote and the policy write, in the order of the control plane's routes: role, If-Match, body, version, state."""
    verb = rest[-1]
    needed = {("POST", "rollback"): "admin", ("PUT", "policy"): "admin", ("POST", "halt"): "publisher", ("POST", "promote"): "admin"}.get((method, verb))
    if needed is None or (verb in ("halt", "promote")) != (rest[0] == "rollouts") or (rest[0] != "rollouts" and len(rest) != 1):
        return refusal(404, "not_found")
    if not at_least(role, needed):
        return refusal(403, "forbidden", required_role=needed)
    if if_match is None:
        return refusal(428, "precondition_required")
    found = ETAG.fullmatch(if_match.strip())
    if not found:
        return refusal(400, "if_match_invalid")
    expected = int(found.group(1))
    if verb == "policy":
        return put_policy(state, target, role, subject, body, expected)
    if verb == "rollback":
        return rollback(state, target, role, subject, body, expected)
    if body not in ({}, None):
        return refusal(422, "request_invalid")
    return rollout_action(state, target, role, subject, rest[1], verb, expected)


def sync_nodes_rollout(state: dict, set_id: str, row: dict) -> None:
    """Keeps the rollout the nodes answer carries in step with the rollout list when the newest rollout changes state."""
    shown = state["nodes"][set_id].get("rollout")
    if shown and shown["id"] == row["id"]:
        shown["state"] = row["state"]


def rollout_action(state: dict, target: dict, role: str | None, subject: str, rollout_id: str, verb: str, expected: int) -> tuple[int, dict, dict]:
    sid = target["id"]
    detail = state["rollout_detail"].get(rollout_id)
    if detail is None or detail["set_id"] != sid:
        return refusal(404, "rollout_not_found")
    if expected != detail["version"]:
        return refusal(412, "version_conflict", {"ETag": f'"{detail["version"]}"'})
    if detail["state"] not in (("canary", "blocked") if verb == "halt" else OPEN_ROLLOUT):
        return refusal(409, "rollout_not_open", state=detail["state"])
    previous, stamp = detail["state"], now()
    row = next(r for r in state["rollouts"][sid] if r["id"] == rollout_id)
    details = {"rollout_id": rollout_id, "previous_state": previous, "generation": detail["target"]["generation"]}
    if verb == "halt":
        detail.update(state="halted", halted_by=subject, halt_reason=[{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}])
        row["state"] = "halted"
    else:
        detail.update(state="promoted", promoted_by=subject, promoted_at=stamp, ended_at=stamp)
        row.update(state="promoted", promoted_at=stamp, ended_at=stamp)
        reference = {"epoch": 1, "generation": detail["target"]["generation"], "content_sha256": detail["target"]["content_sha256"]}
        for node in state["nodes"][sid]["items"]:
            node["desired"], node["converged"] = dict(reference), False
        state["nodes"][sid]["desired"] = {"set_id": sid, **reference}
        details["forced"] = True
    sync_nodes_rollout(state, sid, row)
    detail["version"] += 1
    audit_row(state, subject, role, f"rollout.{verb}", sid, details, stamp)
    return 200, copy.deepcopy(detail), {"ETag": f'"{detail["version"]}"'}


def rollback(state: dict, target: dict, role: str | None, subject: str, body: object, expected: int) -> tuple[int, dict, dict]:
    sid = target["id"]
    if not isinstance(body, dict) or set(body) - {"generation", "reset_draft", "draft_version"} or not {"generation", "reset_draft"} <= set(body):
        return refusal(422, "request_invalid")
    generation, reset, draft_version = body["generation"], body["reset_draft"], body.get("draft_version")
    if not whole(generation, 1, 2**63 - 1) or not isinstance(reset, bool) or not (draft_version is None or whole(draft_version, 0, 2**63 - 1)):
        return refusal(422, "request_invalid")
    if reset != (draft_version is not None):
        return refusal(422, "request_invalid", errors=[{"code": "value_error", "pointer": "/draft_version", "message": "draft_version is required with reset_draft, and only then"}])
    if expected != target["generation"]:
        return refusal(412, "generation_conflict", {"ETag": f'"{target["generation"]}"'})
    old = next((r for r in state["revisions"][sid] if r["generation"] == generation), None)
    if old is None:
        return refusal(404, "revision_not_found")
    errors = check(old["document"])
    if errors:
        return refusal(422, "revision_invalid", errors=errors)
    newest, policy, draft = state["revisions"][sid][0], state["policy"][sid], state["drafts"][sid]
    if newest["content_sha256"] == old["content_sha256"] and newest["max_stale_seconds"] == policy["max_stale_seconds"]:
        return refusal(409, "no_changes")
    if reset and draft_version != draft["version"]:
        return refusal(412, "version_conflict", {"ETag": f'"{draft["version"]}"'})
    status, created, headers = create_revision(
        state, target, role, subject, document=old["document"], sha=old["content_sha256"], draft_version=draft["version"], mode="immediate", kind="rollback", rollback_of=generation,
    )
    if reset:
        draft.update(version=draft["version"] + 1, document=copy.deepcopy(old["document"]), updated_by=subject, updated_at=now())
        target["draft_version"] = draft["version"]
    differs = not reset and draft["document"] is not None and sha_of(draft["document"]) != old["content_sha256"]
    return status, {**created, "draft_differs": differs}, headers


def put_policy(state: dict, target: dict, role: str | None, subject: str, body: object, expected: int) -> tuple[int, dict, dict]:
    sid, policy = target["id"], state["policy"][target["id"]]
    if not isinstance(body, dict) or set(body) != {"canary_soak_seconds", "max_stale_seconds"}:
        return refusal(422, "request_invalid")
    soak, limit = body["canary_soak_seconds"], body["max_stale_seconds"]
    errors = [{"code": "out_of_range", "pointer": f"/{name}", "message": "out of range"} for name, ok in (
        ("canary_soak_seconds", whole(soak, 0, 86_400)), ("max_stale_seconds", limit is None or whole(limit, 1_800, 31_536_000))) if not ok]
    if errors:
        return refusal(422, "request_invalid", errors=errors)
    if expected != policy["version"]:
        return refusal(412, "version_conflict", {"ETag": f'"{policy["version"]}"'})
    stamp = now()
    policy.update(canary_soak_seconds=soak, max_stale_seconds=limit, version=policy["version"] + 1, updated_by=subject, updated_at=stamp)
    audit_row(state, subject, role, "deployment_set.policy_update", sid, {"canary_soak_seconds": soak, "max_stale_seconds": limit}, stamp)
    return 200, dict(policy), {"ETag": f'"{policy["version"]}"'}


def advance(state: dict, set_id: str) -> None:
    """One step of the fleet for the newest rollout: the canary nodes report the new generation; then the rollout is
    promoted; then every other node reports it."""
    if not state["rollouts"][set_id]:
        return
    row = state["rollouts"][set_id][0]
    if row["state"] not in ("canary", "promoted"):
        return
    nodes, detail = state["nodes"][set_id], state["rollout_detail"][row["id"]]
    target = row["target_generation"]
    sha = next(r["content_sha256"] for r in state["revisions"][set_id] if r["generation"] == target)
    reference = {"epoch": 1, "generation": target, "content_sha256": sha}

    def run(node: dict) -> None:
        node.update(active=dict(reference), desired=dict(reference), converged=True,
                    last_result={"status": "ack", "epoch": 1, "generation": target, "at": now(), "errors": []})

    cohort = [n for n in nodes["items"] if n["cohort"]]
    if row["state"] == "canary" and not all(n["active"]["generation"] == target for n in cohort):
        for node in cohort:
            run(node)
        detail["gate_since"] = now()
    elif row["state"] == "canary":
        stamp = now()
        row.update(state="promoted", promoted_at=stamp, ended_at=stamp)
        detail.update(state="promoted", promoted_at=stamp, ended_at=stamp, promoted_by="system:distributor", version=detail["version"] + 1)
        for node in nodes["items"]:
            node["desired"], node["converged"] = dict(reference), node["active"]["generation"] == target
    else:
        for node in nodes["items"]:
            run(node)
    nodes["summary"] = summary_of(nodes["items"])
    if nodes.get("rollout") and nodes["rollout"]["id"] == row["id"]:
        nodes["rollout"]["state"] = row["state"]
    on_target = sum(1 for n in nodes["items"] if n["active"]["generation"] == target)
    detail["counts"] = {"on_target": on_target, "on_baseline": len(nodes["items"]) - on_target, "other": 0, "none": 0}
    detail["cohort"] = [cohort_row(n, reference) for n in nodes["items"] if n["node_id"] in {c["node_id"] for c in detail["cohort"]}]


def other_saves(state: dict, set_id: str) -> None:
    """Somebody else saves the draft: its version moves on and its content changes."""
    draft = state["drafts"][set_id]
    draft.update(version=draft["version"] + 1, document=with_host(draft["document"] or EXAMPLE, "someone-else.example"), updated_by="ed-other", updated_at=now())
    next(s for s in state["sets"] if s["id"] == set_id)["draft_version"] = draft["version"]


def other_publishes(state: dict, set_id: str) -> None:
    """Somebody else publishes: a new generation exists, with no rollout of its own."""
    target = next(s for s in state["sets"] if s["id"] == set_id)
    document = with_host(EXAMPLE, f"elsewhere-{target['generation'] + 1}.example")
    target["generation"] += 1
    state["revisions"][set_id].insert(0, {
        "set_id": set_id, "generation": target["generation"], "content_sha256": sha_of(document), "draft_version": 0, "published_by": "pat-publisher",
        "published_at": now(), "kind": "publish", "rollback_of": None, "max_stale_seconds": None, "document": document,
    })


def open_rollout(state: dict, set_id: str) -> None:
    """A publish by `pat-publisher` that is still in its canary: generation + 1 with one cohort node, rollout version 1."""
    target = next(s for s in state["sets"] if s["id"] == set_id)
    document = with_host(EXAMPLE, f"open-{target['generation'] + 1}.example")
    create_revision(state, target, "publisher", "pat-publisher", document=document, sha=sha_of(document), draft_version=state["drafts"][set_id]["version"], mode="canary")


def newest_open(state: dict, set_id: str) -> tuple[dict, dict]:
    row = next(r for r in state["rollouts"][set_id] if r["state"] in OPEN_ROLLOUT)
    return row, state["rollout_detail"][row["id"]]


def nack(state: dict, set_id: str) -> None:
    """The canary node refuses the new revision and the distributor halts the rollout (rollout version + 1)."""
    row, detail = newest_open(state, set_id)
    node_id = detail["cohort"][0]["node_id"]
    items = state["nodes"][set_id]["items"]
    for item in items:
        if item["node_id"] == node_id:
            item["converged"] = False
            item["last_result"] = {"status": "nack", "epoch": 1, "generation": detail["target"]["generation"], "at": now(),
                                   "errors": [{"code": "ROUTE_BACKEND_MISSING", "pointer": "/spec/routes/0/backend"}]}
    state["nodes"][set_id]["summary"] = summary_of(items)
    row["state"] = "halted"
    sync_nodes_rollout(state, set_id, row)
    detail.update(state="halted", halted_by="system:distributor", version=detail["version"] + 1,
                  halt_reason=[{"node_id": node_id, "code": "ROUTE_BACKEND_MISSING", "pointer": "/spec/routes/0/backend"}])


def other_halts(state: dict, set_id: str) -> None:
    """Somebody else halts the open rollout: its version moves on."""
    row, detail = newest_open(state, set_id)
    row["state"] = "halted"
    sync_nodes_rollout(state, set_id, row)
    detail.update(state="halted", halted_by="pat-publisher", version=detail["version"] + 1, halt_reason=[{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}])


def other_promotes(state: dict, set_id: str) -> None:
    """An administrator promotes the open rollout by force."""
    row, detail = newest_open(state, set_id)
    stamp = now()
    row.update(state="promoted", promoted_at=stamp, ended_at=stamp)
    sync_nodes_rollout(state, set_id, row)
    detail.update(state="promoted", promoted_by="ada-admin", promoted_at=stamp, ended_at=stamp, version=detail["version"] + 1)


def other_policy(state: dict, set_id: str) -> None:
    """Somebody else saves the policy: its version moves on and the soak changes."""
    policy = state["policy"][set_id]
    policy.update(canary_soak_seconds=policy["canary_soak_seconds"] + 60, version=policy["version"] + 1, updated_by="ada-admin", updated_at=now())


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
            if rest == ["draft"]:
                if not at_least(role_on(target), "editor"):
                    return self.problem(403, "forbidden", required_role="editor")
                draft = state["drafts"].get(target["id"], {"version": 0, "document": None, "updated_by": "system:created", "updated_at": target["created_at"]})
                sha = sha_of(draft["document"]) if draft["document"] is not None else None
                return self.send_json(
                    200,
                    {"set_id": target["id"], "version": draft["version"], "document": draft["document"], "content_sha256": sha, "updated_by": draft["updated_by"],
                     "updated_at": draft["updated_at"], "validation": state["validations"].get(sha) if sha else None},
                    {"ETag": f'"{draft["version"]}"'},
                )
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

    def do_PUT(self) -> None:  # noqa: N802
        self.write("PUT")

    def do_POST(self) -> None:  # noqa: N802
        self.write("POST")

    def write(self, method: str) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        # The console server refuses any POST or PUT that is not JSON, an empty body included, before it forwards it.
        if self.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return self.problem(415, "request_invalid", detail="The request body must be application/json.")
        auth = self.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return self.problem(401, "authentication_required")
        try:
            subject = subject_of(auth[7:])
        except (ValueError, KeyError, IndexError):
            return self.problem(401, "authentication_required")
        path = urlsplit(self.path).path.removeprefix("/api/v1")
        kind = f"{method} {path.rstrip('/').rsplit('/', 1)[-1]}"
        with LOCK:
            fault = next((f for f in STATE["write_faults"] if f["match"] == kind), None)
            if fault is not None:
                STATE["write_faults"].remove(fault)
            mode = fault["mode"] if fault else None
            if mode == "reject":
                answer: tuple[int, dict, dict] | None = (fault["status"], fault.get("body", {"code": "internal"}), fault.get("headers", {}))
            elif mode == "drop_uncommitted":
                answer = None
            else:
                answer = apply_write(STATE, method, path, subject, raw, self.headers.get("if-match"))
            try:
                sent = json.loads(raw) if raw else None
            except ValueError:
                sent = None
            STATE["calls"].append({
                "method": method, "path": path, "subject": subject, "if_match": self.headers.get("if-match"),
                "draft_version": sent.get("draft_version") if isinstance(sent, dict) else None,
                "generation": sent.get("generation") if isinstance(sent, dict) else None,
                "reset_draft": sent.get("reset_draft") if isinstance(sent, dict) else None,
                "mode": (sent.get("rollout") or {}).get("mode") if isinstance(sent, dict) and isinstance(sent.get("rollout"), dict) else None,
                "sha": sha_of(sent["document"]) if isinstance(sent, dict) and isinstance(sent.get("document"), dict) else None,
                "status": answer[0] if answer else None,
            })
        if mode == "delay":
            time.sleep(fault["seconds"])
        if answer is None or mode == "drop":
            # No answer at all: the client sees a closed connection, and for "drop" the write has been applied.
            self.close_connection = True
            return
        self.send_json(answer[0], answer[1], answer[2])

    def page(self, rows: list, key: str | None, query: dict, headers: dict[str, str] | None = None) -> None:
        limit = int(query.get("limit", "50"))
        if query.get("before") and key:
            rows = [r for r in rows if r[key] < int(query["before"])]
        out = rows[:limit]
        more = len(rows) > limit
        self.send_json(200, {"items": out, "next_before": out[-1][key] if (more and key) else None}, headers)


IDP_KEYS = {"login_as", "deny", "available", "fail_refresh", "delay", "auth_time_offset"}


class Control(BaseHTTPRequestHandler):
    """The stack-control server. Only a program on this host posts to it: any request that carries an Origin header
    (a web page, from any site) is refused, an unknown path or key is a 400, and nothing but the keys listed above is set."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass

    def reply(self, status: int) -> None:
        self.send_response(status)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("origin") is not None:
            return self.reply(403)
        parts = urlsplit(self.path)
        if parts.path == "/calls":
            with LOCK:
                raw = json.dumps(STATE["calls"]).encode()
        elif parts.path == "/idp/queries" and IDP is not None:
            raw = json.dumps(IDP.queries).encode()
        elif parts.path == "/rollout":
            name = parse_qs(parts.query).get("set", [""])[0]
            with LOCK:
                target = next((s for s in STATE["sets"] if s["name"] == name), None)
                rows = STATE["rollouts"].get(target["id"], []) if target else []
                if target is None or not rows:
                    return self.reply(400)
                detail = STATE["rollout_detail"][rows[0]["id"]]
                raw = json.dumps({"id": detail["id"], "version": detail["version"], "state": detail["state"]}).encode()
        else:
            return self.reply(404)
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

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
            if not faults_valid(body.get("write_faults", [])):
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
            if "auth_time_offset" in body and (not isinstance(body["auth_time_offset"], int) or isinstance(body["auth_time_offset"], bool)):
                return self.reply(400)
            for key, value in body.items():
                setattr(IDP, key, value)
        elif self.path == "/scenario":
            name, set_name = body.get("name"), body.get("set", "payments")
            with LOCK:
                target = next((s for s in STATE["sets"] if s["name"] == set_name), None)
                if set(body) - {"name", "set"} or target is None:
                    return self.reply(400)
                try:
                    if name == "editing":
                        STATE.update(editing_state())
                    elif name == "advance":
                        advance(STATE, target["id"])
                    elif name == "other_saves":
                        other_saves(STATE, target["id"])
                    elif name == "other_publishes":
                        other_publishes(STATE, target["id"])
                    elif name == "open_rollout":
                        open_rollout(STATE, target["id"])
                    elif name == "nack":
                        nack(STATE, target["id"])
                    elif name == "other_halts":
                        other_halts(STATE, target["id"])
                    elif name == "other_promotes":
                        other_promotes(STATE, target["id"])
                    elif name == "other_policy":
                        other_policy(STATE, target["id"])
                    else:
                        return self.reply(400)
                except StopIteration:
                    # A scenario that needs an open rollout and finds none: nothing was changed.
                    return self.reply(409)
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
    IDP.auth_time_offset = 0
    IDP.queries.clear()


def main() -> int:
    global IDP
    work = Path(tempfile.mkdtemp(prefix="zaaf-managed-fake-"))
    os.chmod(work, 0o700)
    ca = TestCa(work)
    IDP = FakeIdp(ca, SigningKey("e2e-key"))
    set_cp(True)
    control = Server(("127.0.0.1", CONTROL_PORT), Control)
    threading.Thread(target=control.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def start_console(port: int, extra: dict) -> subprocess.Popen:
        config = work / f"console-{port}.json"
        config.write_text(json.dumps({
            "listen": {"address": f"127.0.0.1:{port}"},
            "public_origin": f"http://127.0.0.1:{port}",
            "control_plane": {"url": f"http://127.0.0.1:{CP_PORT}"},
            "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
            "static_dir": str(WEB / "dist"),
            **extra,
        }))
        # The console server logs one JSON line per request to stderr: silent unless ZAAF_E2E_STACK_LOG=1.
        quiet = None if os.environ.get("ZAAF_E2E_STACK_LOG") == "1" else subprocess.DEVNULL
        return subprocess.Popen([sys.executable, "-c", LAUNCH, "serve", "--config", str(config)], stdout=quiet, stderr=quiet)

    # The ordinary console keeps the default step-up window (600 s), so no other test is ever asked for a step-up by the
    # clock; the second one, with the shortest window the configuration allows (60 s), is for the one stale step-up scenario.
    consoles = [start_console(CONSOLE_PORT, {}), start_console(STALE_PORT, {"step_up": {"window_seconds": 60}})]
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    status = 0
    try:
        while not stop.is_set() and all(c.poll() is None for c in consoles):
            time.sleep(0.2)
        # A console server ending on its own is a failure of the stack, whatever code it gave.
        if not stop.is_set():
            status = next((c.returncode or 1 for c in consoles if c.returncode is not None), 0)
    finally:
        for console in consoles:
            console.terminate()
        for console in consoles:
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
