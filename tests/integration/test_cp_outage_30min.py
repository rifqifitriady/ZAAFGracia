"""C3 nightly (spec §16.2, NFR-13 C3 part): a real 30-minute control-plane outage. Node A (no
limit, a JWT route whose JWKS server stays up) and node B (limit 1800 s) each serve a set of the
real control plane; the distributor and the Admin API stop for 30 min 30 s while every route is
sampled every 5 s. A: no gateway error and ready throughout, the JWT route keeps working. B: no
error until 1790 s after its last contact, 503 `config_stale` from 1800 s + 15 s at the latest.
After the restart both converge. The raw timeline is written to `ZAAF_E2E_TIMELINE` (an artifact).

Runs only in `.github/workflows/nightly.yml` (and by hand): it takes 35 minutes, so it is skipped unless
`ZAAF_RUN_30MIN=1` is set (the nightly sets it; a bare `pytest tests/integration` does not run it)."""

from __future__ import annotations

import copy
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from jwks_server import AUDIENCE, ISSUER, JwksServer, SigningKey
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]

pytestmark = pytest.mark.skipif(
    os.environ.get("ZAAF_RUN_30MIN") != "1", reason="a 35-minute test: set ZAAF_RUN_30MIN=1 to run it (the nightly does)"
)

OUTAGE_SECONDS = 30 * 60 + 30
SAMPLE_SECONDS = 5
LIMIT = 1800


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


def fetch(port: int, path: str, token: str | None = None) -> httpx.Response | None:
    headers = {"host": "api.localhost"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    try:
        return httpx.get(f"http://127.0.0.1:{port}{path}", headers=headers, timeout=4)
    except httpx.HTTPError:
        return None


def sample(port: int, path: str, token: str | None = None) -> int:
    response = fetch(port, path, token)
    return 0 if response is None else response.status_code


def stale_body_ok(port: int) -> bool:
    """The staleness gate's whole answer: 503, `code` and `request_id` only (spec §10.6)."""
    response = fetch(port, "/api/x")
    if response is None or response.status_code != 503:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return (
        set(body) == {"code", "request_id"}
        and body["code"] == "config_stale"
        and bool(body["request_id"])
        and response.headers.get("x-request-id") == body["request_id"]
    )


def test_a_thirty_minute_outage(cp: ControlPlane, ca: TestCa, echo: Any) -> None:
    key = SigningKey("k1")
    issued = ca.issue("jwks", ["localhost"])
    jwks = JwksServer(issued.cert_file, issued.key_file, [key])
    started: list[ManagedNode] = []
    timeline: list[dict[str, Any]] = []
    try:
        run_outage(cp, ca, echo, key, jwks, started, timeline)
    finally:
        try:
            for node in started:
                node.stop()
        finally:
            try:
                # The timeline is the nightly's evidence: written on failure too.
                logs = [node.lines() for node in started] + [[], []]
                out = Path(os.environ.get("ZAAF_E2E_TIMELINE", "outage-timeline.json"))
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(json.dumps({"events_a": logs[0], "events_b": logs[1], "samples": timeline}))
            finally:
                jwks.stop()
    samples = [s for s in timeline if "a_static" in s]
    # Checked first: a host that went to sleep (a laptop on battery) cannot prove the limit, and
    # the failures below would only look like a node bug. Run it under `caffeinate -i` on macOS.
    assert all(s["slept"] < 5 for s in samples), "the host slept during the outage; keep it awake and run again"
    assert all(s["a_static"] == 200 and s["a_jwt"] == 200 and s["a_ready"] == 200 for s in samples)
    before = [s for s in samples if s["b_since_contact"] < LIMIT - 10]
    after = [s for s in samples if s["b_since_contact"] >= LIMIT + 15]
    assert before and all(s["b_static"] == 200 and s["b_ready"] == 200 for s in before)
    assert after and all(s["b_static"] == 503 and s["b_ready"] == 503 for s in after)
    assert all(s["b_body_ok"] for s in after), "a stale answer was not the config_stale body"


def run_outage(
    cp: ControlPlane, ca: TestCa, echo: Any, key: SigningKey, jwks: JwksServer,
    started: list[ManagedNode], timeline: list[dict[str, Any]],
) -> None:
    set_a, set_b = cp.create_set("outage-a"), cp.create_set("outage-b")
    # C3a's set policy (spec §7.1): both fields are required; the limit is stored on the next revision.
    policy_path = f"/deployment-sets/{set_b}/policy"
    got = cp.call("GET", policy_path)
    if got.status_code != 200:
        raise AssertionError(f"GET {policy_path} -> {got.status_code}: {got.text}")
    policy = got.json()
    updated = cp.call(
        "PUT", policy_path,
        json={"canary_soak_seconds": policy["canary_soak_seconds"], "max_stale_seconds": LIMIT},
        headers={"If-Match": f'"{policy["version"]}"'},
    )
    if updated.status_code != 200:
        raise AssertionError(f"PUT {policy_path} -> {updated.status_code}: {updated.text}")
    cp.register("edge-a", set_a)
    cp.register("edge-b", set_b)
    a = ManagedNode(ca, "edge-a", cp.port, env={"SSL_CERT_FILE": str(ca.ca_file)})
    started.append(a)
    b = ManagedNode(ca, "edge-b", cp.port)
    started.append(b)
    port_a, port_b = free_port(), free_port()
    doc_a = document(port_a, a.socket, [backend("echo-a", echo("echo-a").address)])
    doc_a["spec"]["policies"] = [{
        "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": ISSUER, "audience": AUDIENCE,
        "jwks_url": jwks.url, "refresh_seconds": 60, "max_stale_seconds": 300, "clock_skew_seconds": 5,
    }]
    jwt_route = copy.deepcopy(doc_a["spec"]["routes"][0])
    jwt_route.update(id="jwt", policy_ids=["jwt"])
    jwt_route["matches"][0]["path"]["value"] = "/secure"
    doc_a["spec"]["routes"].append(jwt_route)
    cp.publish(set_a, doc_a)
    cp.publish(set_b, document(port_b, b.socket, [backend("echo-b", echo("echo-b").address)]))
    wait_for(lambda: a.ready()[0] == 200 and b.ready()[0] == 200, 60, "both nodes ready")
    # The limit is set by the client thread right after the apply, a moment after the listener
    # serves: wait for it instead of reading it at the first ready.
    wait_for(lambda: b.managed()["staleness"]["max_stale_seconds"] == LIMIT, 10, "the staleness limit")
    token = key.token(exp=int(time.time()) + OUTAGE_SECONDS + 600)
    contact_b = b.managed()["staleness"]["last_contact_at_ms"] / 1000
    cp.halt()
    down_at = time.time()
    down_mono = time.monotonic()
    while time.time() - down_at < OUTAGE_SECONDS:
        now = time.time()
        # The node counts the limit on the monotonic clock, which does not run while the host
        # sleeps; a host that slept makes wall time and node time disagree. `slept` is the
        # difference (about 0 on a host that stayed awake).
        timeline.append({
            "t": round(now - down_at, 1),
            "a_static": sample(port_a, "/api/x"),
            "a_jwt": sample(port_a, "/secure/x", token),
            "a_ready": a.ready()[0],
            "b_static": sample(port_b, "/api/x"),
            "b_ready": b.ready()[0],
            "b_since_contact": round(now - contact_b, 1),
            "slept": round((now - down_at) - (time.monotonic() - down_mono), 1),
            "b_body_ok": stale_body_ok(port_b) if now - contact_b >= LIMIT else None,
        })
        time.sleep(max(0.0, SAMPLE_SECONDS - (time.time() - now)))
    cp.start_api()
    cp.start_distributor()
    wait_for(lambda: a.managed()["control_plane"]["connected"] and b.ready()[0] == 200, 180, "both reconnected")
    timeline.append({"t": round(time.time() - down_at, 1), "event": "converged"})
