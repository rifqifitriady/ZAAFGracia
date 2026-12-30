"""Conditions and the status writer (K1 design 12)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube

from gateway_controller.adapter import Adapted, Problem
from gateway_controller.distribution import Nack, SetReport
from gateway_controller.kube import Conflict, Forbidden, KubeClient, NotFound, TokenSource
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.status import (
    ACCEPTED,
    LIMIT_EXCEEDED,
    NOT_MAPPED,
    PROGRAMMED,
    Cond,
    StatusWriter,
    accepted_class,
    accepted_gateway,
    merged,
    programmed,
)

GATEWAYS = "/apis/gateway.networking.k8s.io/v1/gateways"
CLASSES = "/apis/gateway.networking.k8s.io/v1/gatewayclasses"
GW_PATH = "/apis/gateway.networking.k8s.io/v1/namespaces/gateway-system/gateways/public/status"
NOW = "2026-12-28T10:00:00Z"
LATER = "2026-12-28T10:05:00Z"


def report(*, connected: int = 0, current: int = 0, missing: tuple[str, ...] = (), nack: Nack | None = None) -> SetReport:
    return SetReport(connected, current, missing, nack)


def decide(**changes: Any) -> Cond | None:
    base: dict[str, Any] = {
        "accepted": True, "check_failure": None, "report": report(connected=1, current=1), "generation": 3,
        "healthy": True, "in_grace": False, "was_programmed": False,
    }  # fmt: skip
    base.update(changes)
    return programmed(**base)


def test_programmed_is_true_only_when_a_node_runs_the_current_generation() -> None:
    cond = decide()
    assert cond is not None and (cond.status, cond.reason) == ("True", "Programmed")
    assert decide(report=report(connected=2, current=0)) == Cond("False", "Pending", "waiting for a connected node to apply this generation")
    assert decide(report=None, was_programmed=False) == Cond("False", "Pending", "waiting for the first node")


def test_a_set_that_was_programmed_and_lost_every_node_is_unknown_not_pending() -> None:
    cond = decide(report=report(), was_programmed=True)
    assert cond is not None and (cond.status, cond.reason) == ("Unknown", "Pending") and cond.message.startswith("no ready node")


def test_the_grace_after_a_leader_change_leaves_the_condition_alone_unless_a_node_has_reported() -> None:
    assert decide(report=report(), was_programmed=True, in_grace=True) is None
    assert decide(report=report(connected=1), in_grace=True) is None
    cond = decide(in_grace=True)  # a node reported the current generation: no need to wait
    assert cond is not None and cond.status == "True"


def test_a_permanent_nack_is_invalid_with_its_codes_and_a_restart_is_pending() -> None:
    cond = decide(report=report(connected=1, nack=Nack(1, 3, ("TLS_INVALID",))))
    assert cond == Cond("False", "Invalid", "a node refused this generation (TLS_INVALID)")
    restart = decide(report=report(connected=1, nack=Nack(1, 3, ("RESTART_REQUIRED",))))
    assert restart is not None and (restart.status, restart.reason) == ("False", "Pending") and "RESTART_REQUIRED" in restart.message
    temporary = decide(report=report(connected=1, nack=Nack(1, 3, ("RELOAD_BUSY",))))
    assert temporary is not None and temporary.reason == "Pending"


def test_a_missing_capability_is_named_in_the_message() -> None:
    cond = decide(report=report(connected=1, missing=("secret_bundle",)))
    assert cond == Cond("False", "Pending", "a connected node lacks the capability secret_bundle")


def test_an_unhealthy_source_and_a_refused_document_win_over_the_nodes() -> None:
    assert decide(healthy=False) == Cond("Unknown", "Pending", "source unhealthy: the source is not healthy, so nothing is sent")
    refused = decide(check_failure="SCHEMA_VIOLATION at /spec/limits")
    assert refused is not None and refused.reason == "Invalid" and "SCHEMA_VIOLATION at /spec/limits" in refused.message
    assert decide(accepted=False) == Cond("False", "Invalid", "the Gateway is not accepted; the previous configuration stays in place")


def test_the_accepted_conditions_follow_the_adapter_and_the_class_parameters() -> None:
    ok = Adapted({}, b"{}", "x", (), (), None, ())
    assert accepted_gateway(ok) == Cond("True", "Accepted", "every listener is supported")
    bad = Adapted(None, b"", "", (), (), "ListenersNotValid", (Problem("https", "certificate_invalid"),))
    assert accepted_gateway(bad) == Cond("False", "ListenersNotValid", "listener https: certificate_invalid")
    assert accepted_class(False).status == "True" and accepted_class(True).reason == "InvalidParameters"
    assert (NOT_MAPPED.reason, LIMIT_EXCEEDED.reason) == ("Pending", "Pending")
    assert NOT_MAPPED.message.startswith("not mapped") and LIMIT_EXCEEDED.message.startswith("limit exceeded")


def test_merged_keeps_other_condition_types_and_the_transition_time_of_an_unchanged_status() -> None:
    existing = [
        {"type": "Other", "status": "True", "reason": "X", "message": "", "observedGeneration": 1, "lastTransitionTime": "t0"},
        {"type": ACCEPTED, "status": "True", "reason": "Accepted", "message": "every listener is supported", "observedGeneration": 2, "lastTransitionTime": NOW},
    ]
    wanted = {ACCEPTED: Cond("True", "Accepted", "every listener is supported"), PROGRAMMED: Cond("False", "Pending", "waiting for the first node")}
    updated = merged(existing, wanted, 3, LATER)
    assert updated is not None and [c["type"] for c in updated] == ["Other", ACCEPTED, PROGRAMMED]
    accepted = updated[1]
    assert accepted["observedGeneration"] == 3 and accepted["lastTransitionTime"] == NOW  # same status: the time stays
    assert updated[2]["lastTransitionTime"] == LATER and updated[0] == existing[0]
    assert merged(updated, wanted, 3, LATER) is None  # nothing to change
    flipped = merged(updated, {ACCEPTED: Cond("False", "ListenersNotValid", "m")}, 3, LATER)
    assert flipped is not None and flipped[1]["lastTransitionTime"] == LATER
    assert merged(updated, {PROGRAMMED: None}, 4, LATER) is None  # None leaves a condition as it is


def test_a_long_message_is_cut() -> None:
    updated = merged([], {ACCEPTED: Cond("False", "X", "m" * 5000)}, 1, NOW)
    assert updated is not None and len(updated[0]["message"]) == 1024


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.fake = FakeKube()
        self.tmp_path = tmp_path
        self.metrics = ControllerMetrics("test")
        self.stamp = NOW

    async def __aenter__(self) -> Rig:
        await self.fake.start()
        token = self.tmp_path / "token"
        token.write_text("t")
        self.client = KubeClient(self.fake.url, TokenSource(token))
        self.writer = StatusWriter(self.client, self.metrics, now=lambda: self.stamp)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.client.aclose()
        await self.fake.stop()

    def gateway(self, conditions: list[dict[str, Any]] | None = None, generation: int = 3) -> None:
        obj: dict[str, Any] = {
            "apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway",
            "metadata": {"namespace": "gateway-system", "name": "public", "generation": generation},
            "spec": {"gatewayClassName": "zaaf", "listeners": []},
        }  # fmt: skip
        if conditions is not None:
            obj["status"] = {"conditions": conditions}
        self.fake.apply(GATEWAYS, obj)

    def conditions(self) -> list[dict[str, Any]]:
        return self.fake.get_object(GATEWAYS, "gateway-system", "public")["status"]["conditions"]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_the_writer_patches_with_the_resource_version_and_keeps_conditions_it_does_not_own(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.gateway([{"type": "ResolvedRefs", "status": "True", "reason": "Ok", "message": "", "observedGeneration": 3, "lastTransitionTime": "t0"}])
            wanted = {ACCEPTED: Cond("True", "Accepted", "m"), PROGRAMMED: Cond("False", "Pending", "p")}
            assert await rig.writer.gateway("gateway-system", "public", 3, wanted) == "written"
            kinds = [c["type"] for c in rig.conditions()]
            assert kinds == ["ResolvedRefs", ACCEPTED, PROGRAMMED]
            patch = [r for r in rig.fake.seen("PATCH") if r.path == GW_PATH]
            assert len(patch) == 1 and b"resourceVersion" in patch[0].body
            assert await rig.writer.gateway("gateway-system", "public", 3, wanted) == "unchanged"
            assert len([r for r in rig.fake.seen("PATCH") if r.path == GW_PATH]) == 1  # a quiet cluster writes nothing
            text = rig.metrics.render()
            assert 'gateway_controller_status_writes_total{kind="Gateway",result="written"} 1' in text
            assert 'gateway_controller_status_writes_total{kind="Gateway",result="unchanged"} 1' in text

    run(scenario())


def test_a_patch_that_was_written_logs_status_written_and_an_unchanged_one_does_not(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.gateway()
            wanted = {ACCEPTED: Cond("True", "Accepted", "m")}
            assert await rig.writer.gateway("gateway-system", "public", 3, wanted) == "written"
            assert await rig.writer.gateway("gateway-system", "public", 3, wanted) == "unchanged"
            rig.fake.apply(CLASSES, {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": "zaaf", "generation": 2}, "spec": {}})
            assert await rig.writer.gateway_class("zaaf", 2, Cond("True", "Accepted", "m")) == "written"

    run(scenario())
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    written = [{k: v for k, v in line.items() if k != "ts"} for line in lines if line["event"] == "status_written"]
    assert written == [
        {"level": "info", "event": "status_written", "namespace": "gateway-system", "name": "public", "kind": "Gateway", "generation": 3},
        {"level": "info", "event": "status_written", "name": "zaaf", "kind": "GatewayClass", "generation": 2},
    ]


def test_a_conflict_re_reads_once_and_a_second_conflict_is_raised_for_the_queue(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.gateway([])
            rig.fake.fail("PATCH", GW_PATH, 409, "Conflict", count=1)
            assert await rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")}) == "written"
            rig.fake.fail("PATCH", GW_PATH, 409, "Conflict", count=2)
            with pytest.raises(Conflict):
                await rig.writer.gateway("gateway-system", "public", 3, {PROGRAMMED: Cond("True", "Programmed", "m")})
            assert 'result="conflict"} 1' in rig.metrics.render()

    run(scenario())


def test_another_writers_change_between_read_and_patch_is_not_overwritten(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.gateway([])
            original = rig.client.get
            raced = {"done": False}

            async def get_then_race(resource: Any, name: str) -> dict[str, Any]:
                found = await original(resource, name)
                if not raced["done"]:
                    raced["done"] = True
                    other = rig.fake.get_object(GATEWAYS, "gateway-system", "public")
                    other["status"] = {"conditions": [{"type": "Foreign", "status": "True", "reason": "R", "message": "", "observedGeneration": 3, "lastTransitionTime": "t"}]}
                    rig.fake.apply(GATEWAYS, other)  # a write between our read and our patch
                return found

            rig.client.get = get_then_race  # type: ignore[method-assign]
            await rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")})
            assert [c["type"] for c in rig.conditions()] == ["Foreign", ACCEPTED]  # the first patch lost, the second read it

    run(scenario())


def test_a_gateway_class_gets_only_its_accepted_condition(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.fake.apply(CLASSES, {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": "zaaf", "generation": 2}, "spec": {"controllerName": "c"}})
            assert await rig.writer.gateway_class("zaaf", 2, accepted_class(False)) == "written"
            conditions = rig.fake.get_object(CLASSES, "", "zaaf")["status"]["conditions"]
            assert [(c["type"], c["status"], c["observedGeneration"]) for c in conditions] == [(ACCEPTED, "True", 2)]
            assert await rig.writer.gateway_class("zaaf", 2, accepted_class(False)) == "unchanged"

    run(scenario())


def test_every_reason_the_controller_writes_is_one_the_gateway_api_defines() -> None:
    standard = {"Accepted", "Programmed", "Pending", "Invalid", "InvalidParameters", "ListenersNotValid", "UnsupportedAddress"}
    written = {item.reason for item in (NOT_MAPPED, LIMIT_EXCEEDED)}
    written |= {cond.reason for cond in (decide(), decide(healthy=False), decide(accepted=False), decide(report=report(), was_programmed=True), decide(report=None))}
    assert written <= standard


# -- additions: untrusted text, the leader gate, error accounting ------------------------------------------------------------


def test_text_that_a_node_or_a_document_supplies_is_reduced_to_safe_characters_in_a_message() -> None:
    hostile = Nack(1, 3, ("TLS_INVALID", "bad\ncode<script>", "X" * 500))
    cond = decide(report=report(connected=1, nack=hostile))
    assert cond is not None and cond.message == "a node refused this generation (TLS_INVALID, UNKNOWN)"
    many = Nack(1, 3, tuple(f"CODE_{n}" for n in range(50)))
    capped = decide(report=report(connected=1, nack=many))
    assert capped is not None and len(capped.message) < 400
    caps = decide(report=report(connected=1, missing=("ok_name", "bad name\x00<b>", "n" * 500)))
    assert caps is not None and "\x00" not in caps.message and "<" not in caps.message and len(caps.message) < 400
    failure = decide(check_failure="CODE at /spec/a\nb\"{x}\" SECRET-VALUE-" + "z" * 5000)
    assert failure is not None and "\n" not in failure.message and '"' not in failure.message and "{" not in failure.message and len(failure.message) < 400


def test_a_message_never_carries_a_control_character_even_if_a_caller_passes_one() -> None:
    updated = merged([], {ACCEPTED: Cond("False", "X", "line one\nline\x00two\u202e")}, 1, NOW)
    assert updated is not None and updated[0]["message"] == "line onelinetwo"


class Gate:
    def __init__(self, leading: bool = True) -> None:
        self.leading = leading

    def __call__(self) -> bool:
        return self.leading


def test_a_replica_that_does_not_lead_writes_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            gate = Gate(False)
            rig.writer = StatusWriter(rig.client, rig.metrics, now=lambda: rig.stamp, leading=gate)
            rig.gateway([])
            rig.fake.apply(CLASSES, {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass", "metadata": {"name": "zaaf", "generation": 2}, "spec": {"controllerName": "c"}})
            assert await rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")}) == "skipped"
            assert await rig.writer.gateway_class("zaaf", 2, accepted_class(False)) == "skipped"
            assert not rig.fake.seen("PATCH") and not rig.fake.seen("GET")  # not even a read
            gate.leading = True
            assert await rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")}) == "written"
            text = rig.metrics.render()
            assert 'kind="Gateway",result="skipped"} 1' in text and 'kind="GatewayClass",result="skipped"} 1' in text

    run(scenario())


def test_a_write_in_flight_when_the_lease_is_lost_is_not_sent(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            gate = Gate(True)
            rig.writer = StatusWriter(rig.client, rig.metrics, now=lambda: rig.stamp, leading=gate)
            rig.gateway([])
            rig.fake.hold("/apis/gateway.networking.k8s.io/v1/namespaces/gateway-system/gateways/public")
            task = asyncio.ensure_future(rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")}))
            for _ in range(500):  # the read has reached the server and waits there
                if rig.fake.seen("GET"):
                    break
                await asyncio.sleep(0.01)
            assert rig.fake.seen("GET") and not task.done()
            gate.leading = False  # the Lease is lost while the read is in flight
            rig.fake.release()
            assert await task == "skipped"
            assert not rig.fake.seen("PATCH")
            assert rig.conditions() == []

    run(scenario())


def test_the_lease_lost_between_the_two_attempts_stops_the_retry(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            gate = Gate(True)
            rig.writer = StatusWriter(rig.client, rig.metrics, now=lambda: rig.stamp, leading=gate)
            rig.gateway([])
            original = rig.client.patch_status

            async def lose_the_lease_then_conflict(resource: Any, name: str, patch: dict[str, Any]) -> dict[str, Any]:
                gate.leading = False
                raise Conflict(409, "Conflict")

            rig.client.patch_status = lose_the_lease_then_conflict  # type: ignore[method-assign]
            assert await rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")}) == "skipped"
            assert original is not None and len(rig.fake.seen("GET")) == 1  # no second read, no second patch

    run(scenario())


def test_a_failed_request_is_counted_as_an_error_and_raised(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.gateway([])
            rig.fake.fail("PATCH", GW_PATH, 403, "Forbidden", count=1)
            with pytest.raises(Forbidden):
                await rig.writer.gateway("gateway-system", "public", 3, {ACCEPTED: Cond("True", "Accepted", "m")})
            assert 'gateway_controller_status_writes_total{kind="Gateway",result="error"} 1' in rig.metrics.render()
            with pytest.raises(NotFound):
                await rig.writer.gateway("gateway-system", "gone", 3, {ACCEPTED: Cond("True", "Accepted", "m")})

    run(scenario())


def test_without_a_generation_the_live_one_is_recorded(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with Rig(tmp_path) as rig:
            rig.gateway([], generation=7)
            assert await rig.writer.gateway("gateway-system", "public", None, {ACCEPTED: Cond("True", "Accepted", "m")}) == "written"
            assert rig.conditions()[0]["observedGeneration"] == 7

    run(scenario())
