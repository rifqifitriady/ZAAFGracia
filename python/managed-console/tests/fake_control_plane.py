"""A scripted ASGI stand-in for gateway_control. It records every call it receives, so a test can
prove what reached the control plane (and what did not).

Its shapes follow the real control plane on `main` (verified against `app.py`, `nodes.py`,
`rollouts.py`, `set_policy.py`, `publish.py` and `problems.py`): problem codes and statuses, the
`ETag` on the revision list (the current generation), the rollout detail and the policy (their
`version`), and the query rules of every GET route. A query the real control plane would refuse is
refused here with its 422 `request_invalid`, so a test fails when the console forwards something the
real control plane rejects.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl
from uuid import UUID

Reply = tuple[int, Any, dict[str, str]]

BIGINT_MAX = 2**63 - 1
NODE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SHA = "ab" * 32


def problem(status: int, code: str, title: str, **extra: Any) -> Reply:
    """A control-plane Problem Details answer (`problems.py`)."""
    return status, {"type": "about:blank", "title": title, "status": status, "code": code, "request_id": "cp-req-1", **extra}, {}


def _clean(value: str, max_len: int) -> bool:
    return len(value) <= max_len and not any(ord(c) < 0x20 or ord(c) == 0x7F or 0xD800 <= ord(c) <= 0xDFFF for c in value)


def _int_in(value: str, low: int, high: int) -> bool:
    try:
        return low <= int(value) <= high
    except ValueError:
        return False


def _uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


# path regex -> {parameter: validator}; the same bounds as the Query(...) declarations on main.
QUERY_RULES: dict[re.Pattern[str], dict[str, Callable[[str], bool]]] = {
    re.compile(r"/api/v1/deployment-sets/[^/]+/revisions"): {
        "before": lambda v: _int_in(v, 1, BIGINT_MAX), "limit": lambda v: _int_in(v, 1, 200)},
    re.compile(r"/api/v1/deployment-sets/[^/]+/rollouts"): {
        "before": lambda v: _int_in(v, 1, BIGINT_MAX), "limit": lambda v: _int_in(v, 1, 200)},
    re.compile(r"/api/v1/deployment-sets/[^/]+/nodes"): {
        "after": lambda v: NODE_ID.fullmatch(v) is not None, "limit": lambda v: _int_in(v, 1, 500)},  # nodes: up to 500
    re.compile(r"/api/v1/audit"): {
        "set_id": _uuid, "action": lambda v: _clean(v, 64), "actor": lambda v: _clean(v, 255), "result": lambda v: _clean(v, 16),
        "before": lambda v: _int_in(v, 1, BIGINT_MAX), "limit": lambda v: _int_in(v, 1, 200)},
}


@dataclass
class Call:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def params(self) -> dict[str, str]:
        return dict(parse_qsl(self.query))

    @property
    def param_list(self) -> list[tuple[str, str]]:
        return parse_qsl(self.query, keep_blank_values=True)


@dataclass
class FakeControlPlane:
    calls: list[Call] = field(default_factory=list)
    scripted: dict[tuple[str, str], Callable[[Call], Reply] | Reply] = field(default_factory=dict)
    # The token the control plane accepts; None accepts any. A different token gets 401 invalid_token.
    accepted_token: str | None = None
    delay: float = 0.0
    # A scripted gate: when set, every call waits for it (no wall-clock sleep) before it is answered.
    gate: asyncio.Event | None = None
    entered: int = 0  # calls that reached the gate
    # False skips the real control plane's query rules (a test of what the console itself refuses).
    strict_query: bool = True

    def on(self, method: str, path: str, status: int = 200, body: Any = None, headers: dict[str, str] | None = None) -> None:
        self.scripted[(method, path)] = (status, {} if body is None else body, headers or {})

    def on_call(self, method: str, path: str, handler: Callable[[Call], Reply]) -> None:
        self.scripted[(method, path)] = handler

    def script_real_shapes(self, set_id: str, rollout_id: str) -> None:
        """The ten GET routes of phase a, answering with what the real control plane answers."""
        sets = f"/api/v1/deployment-sets/{set_id}"
        revision = {"set_id": set_id, "generation": 3, "content_sha256": SHA, "draft_version": 4, "published_by": "alice",
                    "published_at": "2026-12-16T01:02:03.004Z", "kind": "publish", "rollback_of": None, "max_stale_seconds": None}
        node = {
            "node_id": "node-1", "description": "edge", "canary": True, "cohort": True, "connected": True,
            "connected_at": "2026-12-16T01:00:00.000Z", "last_seen_at": "2026-12-16T01:02:00.000Z", "runtime_version": "0.3.0",
            "capabilities": ["http"], "compatibility": "compatible", "missing_capabilities": [],
            "certificate": {"serial": "01", "not_after": "2027-01-01T00:00:00.000Z"},
            "active": {"epoch": 1, "generation": 3, "content_sha256": SHA},
            "desired": {"epoch": 1, "generation": 3, "content_sha256": SHA}, "converged": True, "stale_after": None, "last_result": None,
        }
        self.on("GET", "/api/v1/me", 200, {"issuer": "https://idp", "subject": "alice", "global_role": None,
                                           "set_roles": [{"set_id": set_id, "name": "prod", "role": "viewer"}]})
        self.on("GET", "/api/v1/deployment-sets", 200, {"items": [{"id": set_id, "name": "prod", "created_at": "2026-12-01T00:00:00.000Z",
                                                                    "generation": 3, "draft_version": 4}]})
        self.on("GET", sets, 200, {"id": set_id, "name": "prod", "created_at": "2026-12-01T00:00:00.000Z", "generation": 3, "draft_version": 4})
        self.on("GET", sets + "/revisions", 200, {"items": [revision], "next_before": None}, {"ETag": '"3"'})
        self.on("GET", sets + "/revisions/12", 200, {**revision, "generation": 12, "document": {"listeners": []}})
        self.on("GET", sets + "/rollouts", 200, {"items": [{"id": rollout_id, "state": "promoted", "mode": "canary", "target_generation": 3,
                                                            "baseline_generation": 2, "cohort_size": 1, "created_by": "alice",
                                                            "created_at": "2026-12-16T01:00:00.000Z", "promoted_at": None, "ended_at": None}],
                                                 "next_before": None})
        self.on("GET", sets + f"/rollouts/{rollout_id}", 200,
                {"id": rollout_id, "set_id": set_id, "state": "canary", "mode": "canary", "version": 7,
                 "target": {"generation": 3, "content_sha256": SHA, "kind": "publish", "rollback_of": None},
                 "baseline": None, "soak_seconds": 600, "gate_since": None, "promote_after": None, "created_by": "alice",
                 "created_at": "2026-12-16T01:00:00.000Z", "promoted_by": None, "promoted_at": None, "halted_by": None,
                 "ended_at": None, "halt_reason": [], "cohort": [], "counts": {}}, {"ETag": '"7"'})
        self.on("GET", sets + "/policy", 200, {"set_id": set_id, "canary_soak_seconds": 600, "max_stale_seconds": None, "version": 2,
                                               "updated_by": "alice", "updated_at": "2026-12-16T01:00:00.000Z"}, {"ETag": '"2"'})
        self.on("GET", sets + "/nodes", 200,
                {"desired": {"set_id": set_id, "epoch": 1, "generation": 3, "content_sha256": SHA}, "rollout": None,
                 "summary": {"registered": 1, "connected": 1, "converged": 1, "nacked": 0, "cohort": 0,
                             "generations": [{"epoch": 1, "generation": 3, "nodes": 1}]},
                 "items": [node], "next_after": None})
        self.on("GET", "/api/v1/audit", 200, {"items": [], "next_before": None})

    def _refuse_query(self, call: Call) -> Reply | None:
        for pattern, rules in QUERY_RULES.items():
            if pattern.fullmatch(call.path):
                errors = [
                    {"code": "value_error", "pointer": "", "message": f"{name}: invalid"}
                    for name, value in call.param_list if name in rules and not rules[name](value)
                ]
                if errors:
                    return problem(422, "request_invalid", "The request is not valid.", errors=errors)
        return None

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        assert scope["type"] == "http"
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        call = Call(scope["method"], scope["path"], scope["query_string"].decode(), headers, body)
        self.calls.append(call)
        if self.gate is not None:
            self.entered += 1
            await self.gate.wait()
        if self.delay:
            await asyncio.sleep(self.delay)
        scripted = self.scripted.get((call.method, call.path))
        refused = self._refuse_query(call) if self.strict_query else None
        if self.accepted_token is not None and headers.get("authorization") != f"Bearer {self.accepted_token}":
            status, payload, extra = 401, {"code": "invalid_token", "status": 401, "title": "The access token is not valid."}, {}
        elif refused is not None:
            status, payload, extra = refused
        elif scripted is None:
            status, payload, extra = 404, {"code": "not_found", "status": 404, "title": "Not found."}, {}
        else:
            status, payload, extra = scripted(call) if callable(scripted) else scripted
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        out = {"content-type": "application/problem+json" if status >= 400 else "application/json", "x-request-id": "cp-req-1", **extra}
        await send({"type": "http.response.start", "status": status, "headers": [(k.encode(), v.encode()) for k, v in out.items()]})
        await send({"type": "http.response.body", "body": raw})
