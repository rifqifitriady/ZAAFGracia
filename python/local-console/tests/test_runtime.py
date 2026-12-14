from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fake_admin import FakeAdmin, FakeGateway, Reply, cleanup, short_socket_dir

from zaaf_console.admin_client import AdminClient
from zaaf_console.apply_file import Applied, LiveFile, serialise, sha256_hex, write_applied
from zaaf_console.runtime import CACHE_SECONDS, RuntimeView, apply_capability

BASE = {"spec": {"listeners": [], "routes": []}}


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def env(tmp_path: Path):
    sock = short_socket_dir()
    live = tmp_path / "gateway.json"
    live.write_bytes(serialise(BASE))
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    yield sock, live, state
    cleanup(sock)


def run(env, body):
    sock, live, state = env

    async def main():
        async with FakeAdmin(sock / "admin.sock") as fake:
            gateway = FakeGateway(fake, live)
            clock = Clock()
            view = RuntimeView(AdminClient(sock / "admin.sock"), LiveFile(live), state, clock=clock)
            return await body(view, gateway, clock, fake)

    return asyncio.run(main())


def status_calls(fake: FakeAdmin) -> int:
    return sum(1 for method, target, _ in fake.requests if target == "/v1/status")


def test_snapshot_is_cached_for_two_seconds(env) -> None:
    async def body(view, gateway, clock, fake):
        await view.snapshot()
        await view.snapshot()
        cached = status_calls(fake)
        clock.now += CACHE_SECONDS
        await view.snapshot()
        return cached, status_calls(fake)

    assert run(env, body) == (1, 2)


def test_concurrent_callers_share_one_fetch(env) -> None:
    async def body(view, gateway, clock, fake):
        await asyncio.gather(*(view.snapshot() for _ in range(5)))
        return status_calls(fake)

    assert run(env, body) == 1


def test_invalidate_forces_a_fresh_fetch(env) -> None:
    async def body(view, gateway, clock, fake):
        await view.snapshot()
        view.invalidate()
        await view.snapshot()
        return status_calls(fake)

    assert run(env, body) == 2


def test_a_lower_generation_is_reported_as_a_restart(env) -> None:
    async def body(view, gateway, clock, fake):
        gateway.generation = 4
        first = await view.snapshot()
        view.invalidate()
        gateway.generation = 1  # gatewayd restarted: generations are process-local
        second = await view.snapshot()
        view.invalidate()
        third = await view.snapshot()
        return first["restarted"], second["restarted"], third["restarted"]

    assert run(env, body) == (False, True, False)


def test_same_generation_with_a_new_activation_time_is_a_restart(env) -> None:
    async def body(view, gateway, clock, fake):
        original = gateway.status

        def status(activated: int):
            return lambda: Reply(200, {**original(), "activated_at_ms": activated})

        fake.routes[("GET", "/v1/status")] = status(1000)
        await view.snapshot()
        view.invalidate()
        fake.routes[("GET", "/v1/status")] = status(2000)
        restarted = (await view.snapshot())["restarted"]
        return restarted

    assert run(env, body) is True


def test_unreachable_gateway(env) -> None:
    sock, live, state = env

    async def main():
        view = RuntimeView(AdminClient(sock / "absent.sock"), LiveFile(live), state)
        return await view.snapshot()

    snapshot = asyncio.run(main())
    assert (snapshot["reachable"], snapshot["reason"], snapshot["status"]) == (False, "gateway_unreachable", None)
    assert snapshot["live_sha256"] == sha256_hex(live.read_bytes())
    assert apply_capability(snapshot) == {"enabled": False, "reason": "gateway_unreachable"}


def test_flags_follow_applied_state(env) -> None:
    sock, live, state = env
    sha = sha256_hex(live.read_bytes())

    async def body(view, gateway, clock, fake):
        snapshots = []
        for status in ("ok", "inconsistent"):
            write_applied(state, Applied(3, sha, None, 1, 0, status))
            view.invalidate()
            snapshots.append(await view.snapshot())
        write_applied(state, Applied(3, "a" * 64, None, 1, 0, "ok"))
        view.invalidate()
        snapshots.append(await view.snapshot())
        return snapshots

    ok, inconsistent, drift = run(env, body)
    assert ok["flags"]["in_sync"] and apply_capability(ok) == {"enabled": True, "reason": None}
    assert ok["applied"] == {"seq": 3, "sha256": sha, "status": "ok", "applied_at_ms": 0, "history_id": None}
    assert inconsistent["flags"]["inconsistent"] and apply_capability(inconsistent)["reason"] == "inconsistent"
    assert drift["flags"]["drift"] and apply_capability(drift)["reason"] == "live_config_drift"


def test_an_unreadable_applied_state_counts_as_drift(env) -> None:
    sock, live, state = env
    (state / "applied.json").write_text("not json")

    async def body(view, gateway, clock, fake):
        return await view.snapshot()

    snapshot = run(env, body)
    assert snapshot["flags"]["drift"] is True and snapshot["applied"] is None
    assert apply_capability(snapshot)["reason"] == "live_config_drift"


def test_capability_without_apply_mode() -> None:
    assert apply_capability(None) == {"enabled": False, "reason": "not_configured"}


def test_status_fields_are_limited_to_the_v6_list(env) -> None:
    async def body(view, gateway, clock, fake):
        original = gateway.status
        fake.routes[("GET", "/v1/status")] = lambda: Reply(200, {**original(), "secret_extra": "x"})
        return await view.snapshot()

    snapshot = run(env, body)
    assert "secret_extra" not in json.dumps(snapshot)


def test_no_drift_is_shown_while_an_operation_runs(env) -> None:
    """Task 5 review I2: between the live write and the outcome, applied.json still names the old sha."""
    sock, live, state = env
    write_applied(state, Applied(3, "a" * 64, None, 1, 0, "ok"))  # what drift looks like mid-apply
    busy = [True]

    async def main():
        async with FakeAdmin(sock / "admin.sock") as fake:
            FakeGateway(fake, live)
            view = RuntimeView(AdminClient(sock / "admin.sock"), LiveFile(live), state, clock=Clock(),
                               busy=lambda: busy[0])
            during = await view.snapshot()
            busy[0] = False
            view.invalidate()
            return during, await view.snapshot()

    during, after = asyncio.run(main())
    assert during["flags"]["drift"] is False and during["flags"]["file_ahead_of_runtime"] is False
    assert during["flags"]["apply_in_progress"] is True
    assert apply_capability(during) == {"enabled": False, "reason": "apply_in_progress"}
    assert after["flags"]["drift"] is True and after["flags"]["apply_in_progress"] is False
    assert apply_capability(after)["reason"] == "live_config_drift"


def test_the_applied_state_comes_from_the_given_reader(env) -> None:
    """Task 4 review I1: an applied state the applier holds in memory (applied.json not saved) is used."""
    sock, live, state = env
    sha = sha256_hex(live.read_bytes())

    async def main():
        async with FakeAdmin(sock / "admin.sock") as fake:
            FakeGateway(fake, live)
            view = RuntimeView(AdminClient(sock / "admin.sock"), LiveFile(live), state, clock=Clock(),
                               applied=lambda: Applied(7, sha, None, 1, 0, "ok"))
            return await view.snapshot()

    snapshot = asyncio.run(main())
    assert snapshot["applied"]["seq"] == 7 and snapshot["flags"]["in_sync"] is True
