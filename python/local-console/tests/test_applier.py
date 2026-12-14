from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fake_admin import FakeAdmin, FakeGateway, Reply, cleanup, problem, short_socket_dir

from zaaf_console.admin_client import AdminClient, AdminError, AdminResponse
from zaaf_console.applier import Applier, ApplyRefused, CheckResult, Operation
from zaaf_console.apply_file import (
    Applied,
    ApplyFileError,
    History,
    LiveFile,
    read_applied,
    serialise,
    sha256_hex,
    write_applied,
)
from zaaf_console.audit import AuditLog

BASE = {"spec": {"listeners": [{"id": "http", "address": "127.0.0.1:8080", "protocol": "HTTP"}], "routes": []}}


def doc(marker: str, **listener_changes) -> dict:
    d = json.loads(json.dumps(BASE))
    d["spec"]["routes"] = [{"id": marker}]
    d["spec"]["listeners"][0].update(listener_changes)
    return d


def valid(_: bytes) -> asyncio.Future:
    async def ok():
        return CheckResult(True, [])
    return ok()


async def no_sleep(_: float) -> None:
    await asyncio.sleep(0)


@pytest.fixture
def env(tmp_path: Path):
    sock = short_socket_dir()
    managed = tmp_path / "managed"
    managed.mkdir()
    live_path = managed / "gateway.json"
    live_path.write_bytes(serialise(BASE))
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    yield sock, live_path, state
    cleanup(sock)


def make_applier(sock: Path, live_path: Path, state: Path, check=valid, **kw) -> Applier:
    return Applier(
        state_dir=state, live=kw.pop("live", None) or LiveFile(live_path),
        admin=kw.pop("admin", None) or AdminClient(sock / "admin.sock", reload_timeout=0.5),
        check=check, audit=kw.pop("audit", None) or AuditLog(state), history=kw.pop("history", None) or History(state),
        sleep=kw.pop("sleep", no_sleep), retry_delay=kw.pop("retry_delay", 0),
        verify_window=kw.pop("verify_window", 0.3), poll_interval=0.01, **kw,
    )


def op(n: int, document: dict, **kw) -> Operation:
    return Operation(operation_id=f"op-{n}", kind="apply", user="admin", data=serialise(document), draft_version=n, **kw)


def scenario(env, body, **kw):
    sock, live_path, state = env

    async def main():
        async with FakeAdmin(sock / "admin.sock") as fake:
            gateway = FakeGateway(fake, live_path)
            applier = make_applier(sock, live_path, state, **kw)
            try:
                return await body(applier, gateway, live_path, state)
            finally:
                applier.close()

    return asyncio.run(main())


def test_apply_becomes_active_after_status_ack(env) -> None:
    async def body(applier, gw, live_path, state):
        result = await applier.run(op(2, doc("a")))
        return result, gw, live_path.read_bytes(), read_applied(state)

    result, gw, written, applied = scenario(env, body)
    assert result["state"] == "active" and result["generation"] == {"before": 1, "after": 2}
    assert written == serialise(doc("a")) and gw.active_sha == result["sha256"]
    assert applied.seq == 1 and applied.status == "ok" and applied.sha256 == result["sha256"]


def test_rejected_reload_restores_the_previous_file(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(422, {"code": "CONFIG_INVALID", "errors": [{"code": "TLS_UNAVAILABLE", "pointer": "/spec/listeners/0/tls", "message": "m"}]})]
        result = await applier.run(op(2, doc("a")))
        return result, live_path.read_bytes(), gw.generation

    result, written, generation = scenario(env, body)
    assert result["state"] == "rejected" and result["code"] == "CONFIG_INVALID" and result["file_reverted"]
    assert result["problems"][0]["pointer"] == "/spec/listeners/0/tls"
    assert written == serialise(BASE) and generation == 1


def test_busy_is_retried_then_succeeds(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(409, {"code": "reload_in_progress"}), Reply(503, {"code": "busy"})]
        return await applier.run(op(2, doc("a")))

    assert scenario(env, body)["state"] == "active"


def test_busy_four_times_is_rejected_as_busy(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(409, {"code": "reload_in_progress"})] * 4
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert result["state"] == "rejected" and result["code"] == "busy" and written == serialise(BASE)


def test_lost_answer_that_was_applied_is_active(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {}, close_without_answer=True)]
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert result["state"] == "active" and not result["file_reverted"]


def test_lost_answer_that_was_not_applied_is_reverted(env) -> None:
    async def body(applier, gw, live_path, state):
        # The reload ran and failed (admin.rs records `last_reload` before it answers); the answer was lost.
        gw.reload_replies = [lost(problem(500, "internal"))]
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert result["state"] == "rejected" and result["code"] == "reload_not_applied" and written == serialise(BASE)


def test_status_showing_another_sha_is_unverified_never_active(env) -> None:
    async def body(applier, gw, live_path, state):
        original = gw.reload

        def interfering():
            reply = original()
            gw.active_sha = "f" * 64  # another actor reloaded something else
            return reply

        gw.fake.routes[("POST", "/v1/reload")] = interfering
        return await applier.run(op(2, doc("a")))

    assert scenario(env, body)["state"] == "unverified"


def test_failed_revert_is_inconsistent_and_blocks_further_applies(env) -> None:
    async def body(applier, gw, live_path, state):
        def reject_and_edit():
            live_path.write_bytes(b'{"someone":"else"}\n')  # makes the revert's drift check fail
            return Reply(422, {"code": "CONFIG_INVALID", "errors": []})

        gw.fake.routes[("POST", "/v1/reload")] = reject_and_edit
        first = await applier.run(op(2, doc("a")))
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(3, doc("b")))
        return first, error.value.code, read_applied(state).status

    first, code, status = scenario(env, body)
    assert first["state"] == "inconsistent" and first["code"] == "revert_failed"
    assert code == "inconsistent" and status == "inconsistent"


def test_outside_edit_is_refused_without_writing(env) -> None:
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a")))
        live_path.write_bytes(serialise(doc("edited by hand")))
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(3, doc("b")))
        return error.value.code, live_path.read_bytes()

    code, written = scenario(env, body)
    assert code == "live_config_drift" and written == serialise(doc("edited by hand"))


def test_restart_required_is_blocked_unless_acknowledged(env) -> None:
    async def body(applier, gw, live_path, state):
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a", address="127.0.0.1:9090")))
        blocked = (error.value.code, error.value.problems[0]["pointer"], live_path.read_bytes())
        result = await applier.run(op(3, doc("a", address="127.0.0.1:9090"), acknowledge_restart=True))
        with pytest.raises(ApplyRefused) as pending:
            await applier.run(op(4, doc("b")))
        return blocked, result, gw.generation, pending.value.code

    blocked, result, generation, pending = scenario(env, body)
    assert blocked[0] == "RESTART_REQUIRED" and blocked[1] == "/spec/listeners/0/address" and blocked[2] == serialise(BASE)
    assert result["state"] == "restart_pending" and generation == 1  # no reload was sent
    assert pending == "restart_pending"


def test_same_operation_id_replays_and_never_applies_twice(env) -> None:
    async def body(applier, gw, live_path, state):
        first = await applier.run(op(2, doc("a")))
        again = await applier.run(op(2, doc("a")))
        return first, again, gw.generation

    first, again, generation = scenario(env, body)
    assert first is again and generation == 2


def test_concurrent_apply_is_refused(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=0.2)]
        first = asyncio.create_task(applier.run(op(2, doc("a"))))
        await asyncio.sleep(0.05)
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(3, doc("b")))
        return error.value.code, (await first)["state"]

    code, state = scenario(env, body)
    assert code == "apply_in_progress" and state == "active"


def test_unreachable_gateway_refuses_and_writes_nothing(env) -> None:
    sock, live_path, state = env

    async def main():
        applier = make_applier(sock, live_path, state)
        try:
            with pytest.raises(ApplyRefused) as error:
                await applier.run(op(2, doc("a")))
            return error.value.code
        finally:
            applier.close()

    assert asyncio.run(main()) == "gateway_unreachable"
    assert live_path.read_bytes() == serialise(BASE)
    assert not (state / "applied.json").exists()


def test_invalid_draft_is_refused_before_any_socket_call(env) -> None:
    sock, live_path, state = env

    async def invalid(_: bytes):
        return CheckResult(False, [{"code": "X", "pointer": "/spec/routes/0", "message": "m"}])

    async def main():
        applier = make_applier(sock, live_path, state, check=invalid)
        try:
            with pytest.raises(ApplyRefused) as error:
                await applier.run(op(2, doc("a")))
            return error.value
        finally:
            applier.close()

    refused = asyncio.run(main())
    assert refused.code == "CONFIG_INVALID" and refused.problems[0]["pointer"] == "/spec/routes/0"


def test_second_console_on_the_same_state_dir_is_refused(env) -> None:
    sock, live_path, state = env
    first = make_applier(sock, live_path, state)
    try:
        with pytest.raises(ApplyFileError) as error:
            make_applier(sock, live_path, state)
        assert error.value.code == "state_dir_in_use"
    finally:
        first.close()


def test_audit_records_never_hold_config_bodies(env) -> None:
    async def body(applier, gw, live_path, state):
        secret = doc("a")
        secret["spec"]["routes"][0]["canary"] = "CANARY-SECRET-9f2c"
        await applier.run(op(2, secret))
        return (state / "audit.jsonl").read_text()

    log = scenario(env, body)
    assert "CANARY-SECRET-9f2c" not in log and '"phase":"finished"' in log


# --- adaptations to the fixed Task 1-3 code and the real V6 admin server -------------------------


def audit_lines(state: Path) -> list[dict]:
    return [json.loads(line) for line in (state / "audit.jsonl").read_bytes().splitlines()]


class NotDurableLiveFile(LiveFile):
    """The rename happened but the directory fsync failed (apply_file returns False)."""

    def replace(self, data: bytes, *, expected_sha256: str) -> bool:
        super().replace(data, expected_sha256=expected_sha256)
        return False


def test_a_write_that_is_not_durable_is_still_applied_and_says_so(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body, live=NotDurableLiveFile(live_path))
    assert result["state"] == "active" and live_path.read_bytes() == serialise(doc("a"))
    assert [w["code"] for w in result["warnings"]] == ["live_write_not_durable"]
    finished = audit_lines(state)[-1]
    assert finished["phase"] == "finished" and finished["durable"] is False


def test_a_durable_write_is_recorded_as_durable(env) -> None:
    async def body(applier, gw, live_path, state):
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert result["warnings"] == [] and audit_lines(env[2])[-1]["durable"] is True


class FailingHistory(History):
    def __init__(self, state_dir: Path, fail_on: bytes) -> None:
        super().__init__(state_dir)
        self.fail_on = fail_on

    def save(self, data: bytes, now_ms: int, **kw) -> str:
        if data == self.fail_on:
            raise ApplyFileError("file_write_failed", "The history revision could not be written.")
        return super().save(data, now_ms, **kw)


def test_a_history_failure_writes_nothing_and_closes_the_audit_pair(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value, gw.generation

    refused, generation = scenario(env, body, history=FailingHistory(state, serialise(doc("a"))))
    assert (refused.status, refused.code) == (500, "file_write_failed")
    assert live_path.read_bytes() == serialise(BASE) and generation == 1
    started, finished = audit_lines(state)[-2:]
    assert started["phase"] == "started" and finished["phase"] == "finished"
    # A refusal (nothing written) is closed as `refused` with its real status, never a 200 outcome (M5).
    assert finished["state"] == "refused" and finished["code"] == "file_write_failed"
    assert finished["http_status"] == 500
    assert finished["file_reverted"] is False and finished["durable"] is None


def test_a_missing_managed_directory_is_refused_before_anything_is_written(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        live_path.parent.rename(live_path.parent.with_name("gone"))
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value

    refused = scenario(env, body)
    assert (refused.status, refused.code) == (503, "live_dir_unavailable")
    assert not (state / "applied.json").exists() and not (state / "audit.jsonl").exists()


def test_a_too_large_draft_is_refused_before_any_socket_call(env) -> None:
    sock, live_path, state = env

    async def main():
        applier = make_applier(sock, live_path, state)
        try:
            with pytest.raises(ApplyRefused) as error:
                await applier.run(Operation("op-big", "apply", "admin", b" " * (4 * 1024 * 1024 + 1)))
            return error.value
        finally:
            applier.close()

    refused = asyncio.run(main())
    assert (refused.status, refused.code) == (413, "config_too_large")


def test_restart_required_from_the_gateway_is_rejected_and_reverted(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [problem(409, "RESTART_REQUIRED", "these changes need a restart",
                                     [{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/http2", "message": "m"}])]
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert result["state"] == "rejected" and result["code"] == "RESTART_REQUIRED" and result["file_reverted"]
    assert result["problems"][0]["pointer"] == "/spec/listeners/0/http2" and written == serialise(BASE)


@pytest.mark.parametrize(("status", "code"), [(503, "not_ready"), (503, "shutting_down"), (504, "prepare_timeout")])
def test_other_gateway_refusals_are_rejected_and_reverted(env, status: int, code: str) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [problem(status, code)]
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("rejected", code, True)
    assert written == serialise(BASE)


def test_internal_error_that_published_nothing_is_rejected_and_reverted(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [problem(500, "internal", "the reload failed unexpectedly")]
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("rejected", "internal", True)
    assert written == serialise(BASE)


def test_internal_error_after_the_runtime_published_is_never_reverted(env) -> None:
    async def body(applier, gw, live_path, state):
        def published_then_panicked():
            gw._load()  # admin.rs: a panic after publish is still answered 500 `internal`
            return problem(500, "internal", "the reload failed unexpectedly")

        gw.fake.routes[("POST", "/v1/reload")] = published_then_panicked
        return await applier.run(op(2, doc("a"))), live_path.read_bytes(), gw.active_sha

    result, written, active = scenario(env, body)
    assert result["state"] == "unverified" and result["code"] == "internal" and not result["file_reverted"]
    assert written == serialise(doc("a")) and active == sha256_hex(written)


def test_status_with_the_new_sha_but_another_generation_is_unverified(env) -> None:
    async def body(applier, gw, live_path, state):
        original = gw.reload

        def reload_then_sighup():
            reply = original()
            gw._load()  # a SIGHUP reload of the same file right after ours
            return reply

        gw.fake.routes[("POST", "/v1/reload")] = reload_then_sighup
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert result["state"] == "unverified" and result["generation"] == {"before": 1, "after": 3}


def test_unverified_leaves_applied_state_alone(env) -> None:
    async def body(applier, gw, live_path, state):
        original = gw.reload

        def interfering():
            reply = original()
            gw.active_sha = "f" * 64
            return reply

        gw.fake.routes[("POST", "/v1/reload")] = interfering
        result = await applier.run(op(2, doc("a")))
        return result, read_applied(state)

    result, applied = scenario(env, body)
    assert result["state"] == "unverified" and applied.seq == 0 and applied.sha256 == sha256_hex(serialise(BASE))


def test_lost_answer_with_no_decision_in_the_window_is_unknown(env) -> None:
    async def body(applier, gw, live_path, state):
        def lost_and_moved_on():
            gw.generation += 1  # the gateway moved on, but to neither sha
            gw.active_sha = "e" * 64
            return Reply(200, {}, close_without_answer=True)

        gw.fake.routes[("POST", "/v1/reload")] = lost_and_moved_on
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert result["state"] == "unknown" and result["code"] == "socket_error"
    assert not result["file_reverted"] and written == serialise(doc("a"))


def test_inconsistent_names_the_history_revision_to_restore(env) -> None:
    async def body(applier, gw, live_path, state):
        def reject_and_edit():
            live_path.write_bytes(b'{"someone":"else"}\n')
            return problem(422, "CONFIG_INVALID")

        gw.fake.routes[("POST", "/v1/reload")] = reject_and_edit
        first = await applier.run(op(2, doc("a")))
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(3, doc("b")))
        return first, error.value, History(state).load(first["restore_history_id"])

    first, refused, restored = scenario(env, body)
    assert first["state"] == "inconsistent" and restored == serialise(BASE)
    assert first["restore_history_id"] in str(refused)


def test_rollback_runs_the_same_pipeline_and_records_its_source(env) -> None:
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a")))
        source = History(state).list()[-1]  # the oldest: BASE
        result = await applier.run(Operation("rb-1", "rollback", "admin", History(state).load(source.history_id),
                                             history_id=source.history_id))
        return result, source.history_id, live_path.read_bytes(), read_applied(state)

    result, source, written, applied = scenario(env, body)
    assert result["state"] == "active" and result["kind"] == "rollback" and written == serialise(BASE)
    assert result["generation"] == {"before": 2, "after": 3} and applied.seq == 2
    assert audit_lines(env[2])[-1]["history_id"] == source


def test_restart_pending_clears_once_gatewayd_serves_the_file(env) -> None:
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a", address="127.0.0.1:9090"), acknowledge_restart=True))
        gw._load()  # the operator restarted gatewayd
        result = await applier.run(op(3, doc("b", address="127.0.0.1:9090")))
        return result, read_applied(state)

    result, applied = scenario(env, body)
    assert result["state"] == "active" and applied.status == "ok"


def test_an_unusable_status_answer_is_refused(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.fake.routes[("GET", "/v1/status")] = Reply(200, {**gw.status(), "generation": "two"})
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value.code, live_path.read_bytes()

    code, written = scenario(env, body)
    assert code == "gateway_unreachable" and written == serialise(BASE)


def test_a_gateway_that_is_not_ready_is_refused(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.ready = False
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value

    refused = scenario(env, body)
    assert (refused.status, refused.code) == (503, "gateway_not_ready")


def test_a_dangling_started_record_is_closed_as_interrupted(env) -> None:
    sock, live_path, state = env
    base_sha = sha256_hex(serialise(BASE))
    AuditLog(state).append({"kind": "apply", "phase": "started", "operation_id": "op-crashed", "user": "admin",
                            "draft_version": 1, "history_id": None, "sha_before": base_sha,
                            "sha_after": "c" * 64, "generation_before": 1})

    async def body(applier, gw, live_path, state):
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert result["state"] == "active"
    closing = [r for r in audit_lines(state) if r["operation_id"] == "op-crashed"]
    assert [r["phase"] for r in closing] == ["started", "finished"]
    assert (closing[1]["state"], closing[1]["code"]) == ("rejected", "interrupted")


def test_a_dangling_started_record_that_went_live_is_adopted(env) -> None:
    sock, live_path, state = env
    base_sha = sha256_hex(serialise(BASE))
    new = serialise(doc("crashed"))

    async def main():
        async with FakeAdmin(sock / "admin.sock") as fake:
            gw = FakeGateway(fake, live_path)
            audit = AuditLog(state)
            audit.append({"kind": "apply", "phase": "started", "operation_id": "op-crashed", "user": "admin",
                          "draft_version": 1, "history_id": None, "sha_before": base_sha,
                          "sha_after": sha256_hex(new), "generation_before": 1})
            live_path.write_bytes(new)
            gw._load()
            applier = make_applier(sock, live_path, state, audit=audit)
            try:
                result = await applier.run(op(2, doc("a")))
                return result, [r for r in audit_lines(state) if r["operation_id"] == "op-crashed"]
            finally:
                applier.close()

    result, closing = asyncio.run(main())
    assert result["state"] == "active" and result["generation"]["before"] == 2
    assert (closing[1]["state"], closing[1]["code"]) == ("active", "interrupted")


def test_adopt_live_makes_an_outside_edit_the_applied_base(env) -> None:
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a")))
        live_path.write_bytes(serialise(doc("edited by hand")))
        gw._load()  # the operator reloaded gatewayd by hand
        with pytest.raises(ApplyRefused) as stale:
            await applier.adopt_live(operation_id="ad-0", user="admin", expected_seq=0)
        adopted, data = await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=1)
        after = await applier.run(op(3, doc("b")))
        return stale.value.code, adopted, data, after, read_applied(state)

    stale, adopted, data, after, applied = scenario(env, body)
    assert stale == "version_conflict"
    assert data == serialise(doc("edited by hand")) and adopted["sha256"] == sha256_hex(data)
    assert after["state"] == "active" and after["previous_sha256"] == sha256_hex(data) and applied.seq == 3
    assert audit_lines(env[2])[2]["kind"] == "adopt_base"


def test_adopt_live_resolves_an_inconsistent_state(env) -> None:
    async def body(applier, gw, live_path, state):
        def reject_and_edit():
            live_path.write_bytes(serialise(doc("someone else")))
            return problem(422, "CONFIG_INVALID")

        gw.fake.routes[("POST", "/v1/reload")] = reject_and_edit
        await applier.run(op(2, doc("a")))
        await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=0)
        return read_applied(state)

    applied = scenario(env, body)
    assert applied.status == "ok" and applied.sha256 == sha256_hex(serialise(doc("someone else")))


def test_adopt_live_refuses_a_live_file_that_is_not_json(env) -> None:
    async def body(applier, gw, live_path, state):
        live_path.write_bytes(b"not json")
        with pytest.raises(ApplyRefused) as error:
            await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=0)
        return error.value.code

    assert scenario(env, body) == "live_file_invalid"


def test_audit_problems_keep_only_code_and_pointer(env) -> None:
    async def body(applier, gw, live_path, state):
        errors = [{"code": "E", "pointer": f"/spec/routes/{i}", "message": "value 10.0.0.1 is wrong"} for i in range(80)]
        gw.reload_replies = [problem(422, "CONFIG_INVALID", errors=errors)]
        result = await applier.run(op(2, doc("a")))
        return result, (state / "audit.jsonl").read_text()

    result, log = scenario(env, body)
    assert len(result["problems"]) == 80 and "10.0.0.1" not in log
    finished = json.loads(log.splitlines()[-1])
    assert len(finished["problems"]) == 50 and finished["problem_count"] == 80


# --- U3-api-contract §1, §2, §5 -------------------------------------------------------------------


class ReloadNeverSent(AdminClient):
    async def reload(self) -> AdminResponse:
        raise AdminError("unreachable", "The gateway admin socket is not answering.", sent=False)


def test_a_reload_that_never_left_is_rejected_as_socket_error(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        return await applier.run(op(2, doc("a"))), live_path.read_bytes(), gw.generation

    result, written, generation = scenario(env, body, admin=ReloadNeverSent(sock / "admin.sock"))
    assert (result["state"], result["code"], result["file_reverted"]) == ("rejected", "socket_error", True)
    assert written == serialise(BASE) and generation == 1


def test_a_reload_endpoint_the_gateway_does_not_have_is_reload_not_applied(env) -> None:
    async def body(applier, gw, live_path, state):
        del gw.fake.routes[("POST", "/v1/reload")]  # the fake answers 404 not_found like admin.rs
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("rejected", "reload_not_applied", True)
    assert written == serialise(BASE)


def test_result_tells_running_from_unknown(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=0.2)]
        task = asyncio.create_task(applier.run(op(2, doc("a"))))
        await asyncio.sleep(0.05)
        during = (applier.in_flight("op-2"), applier.result("op-2"), applier.in_flight("op-9"))
        with pytest.raises(ApplyRefused) as same_id:
            await applier.run(op(2, doc("a")))
        result = await task
        return during, same_id.value.code, applier.in_flight("op-2"), applier.result("op-2") is result

    during, same_id, after_running, stored = scenario(env, body)
    assert during == (True, None, False) and same_id == "apply_in_progress"
    assert not after_running and stored


def test_a_refused_operation_is_not_stored_and_can_be_retried(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.ready = False
        with pytest.raises(ApplyRefused):
            await applier.run(op(2, doc("a")))
        stored = applier.result("op-2")
        gw.ready = True
        return stored, await applier.run(op(2, doc("a")))

    stored, retried = scenario(env, body)
    assert stored is None and retried["state"] == "active"


def test_adopt_replays_its_stored_outcome(env) -> None:
    async def body(applier, gw, live_path, state):
        first, data = await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=0)
        live_path.write_bytes(serialise(doc("later")))
        again, again_data = await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=0)
        return first, data, again, again_data, applier.result("ad-1"), read_applied(state).seq

    first, data, again, again_data, stored, seq = scenario(env, body)
    assert again is first and stored is first and again_data == data == serialise(BASE) and seq == 1


# --- Task 5: rollback seq under the lock, outcomes after a restart, startup reconcile, shared lock ---


def test_a_rollback_with_a_stale_applied_seq_is_refused_under_the_lock(env) -> None:
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a")))
        rollback = Operation("rb-1", "rollback", "admin", serialise(BASE), history_id=None, expected_seq=0)
        with pytest.raises(ApplyRefused) as error:
            await applier.run(rollback)
        return error.value.code, error.value.status, live_path.read_bytes()

    code, status, written = scenario(env, body)
    assert (code, status) == ("version_conflict", 412) and written == serialise(doc("a"))


def test_stored_outcomes_come_from_the_audit_log_after_a_restart(env) -> None:
    sock, live_path, state = env

    async def first_console(applier, gw, live_path, state):
        applied = await applier.run(op(2, doc("a")))
        live_path.write_bytes(serialise(doc("by hand")))
        gw._load()
        adopted, _ = await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=1)
        return applied, adopted

    applied, adopted = scenario(env, first_console)
    second = make_applier(sock, live_path, state)
    try:
        replayed_apply, replayed_adopt = second.stored_outcome("op-2"), second.stored_outcome("ad-1")
        missing = second.stored_outcome("op-9")
    finally:
        second.close()
    assert missing is None
    same = ("operation_id", "kind", "state", "code", "draft_version", "sha256", "previous_sha256", "generation",
            "file_reverted", "audit_id")
    assert {k: replayed_apply[k] for k in same} == {k: applied[k] for k in same}
    assert replayed_apply["problems"] == [] and replayed_apply["warnings"] == []
    assert {k: replayed_adopt[k] for k in ("operation_id", "kind", "sha256", "audit_id")} == {
        k: adopted[k] for k in ("operation_id", "kind", "sha256", "audit_id")
    }


def test_replayed_problems_keep_code_and_pointer(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        gw.reload_replies = [problem(422, "CONFIG_INVALID", errors=[{"code": "E", "pointer": "/spec", "message": "m"}])]
        return await applier.run(op(2, doc("a")))

    scenario(env, body)
    second = make_applier(sock, live_path, state)
    try:
        replayed = second.stored_outcome("op-2")
    finally:
        second.close()
    assert replayed["state"] == "rejected" and replayed["problems"] == [{"code": "E", "pointer": "/spec", "message": ""}]


def test_reconcile_can_run_before_any_operation(env) -> None:
    sock, live_path, state = env
    base_sha = sha256_hex(serialise(BASE))
    AuditLog(state).append({"kind": "apply", "phase": "started", "operation_id": "op-crashed", "user": "admin",
                            "draft_version": 1, "history_id": None, "sha_before": base_sha,
                            "sha_after": "c" * 64, "generation_before": 1})

    async def body(applier, gw, live_path, state):
        await applier.reconcile()
        await applier.reconcile()  # once only
        return applier.stored_outcome("op-crashed")

    outcome = scenario(env, body)
    assert (outcome["state"], outcome["code"]) == ("rejected", "interrupted")
    assert [r["phase"] for r in audit_lines(state) if r["operation_id"] == "op-crashed"] == ["started", "finished"]


def test_an_applier_can_take_a_lock_acquired_first(env) -> None:
    from zaaf_console.applier import acquire_state_lock

    sock, live_path, state = env
    fd = acquire_state_lock(state)
    with pytest.raises(ApplyFileError) as error:
        acquire_state_lock(state)
    assert error.value.code == "state_dir_in_use"
    applier = make_applier(sock, live_path, state, lock_fd=fd)
    applier.close()
    os.close(acquire_state_lock(state))  # close released it


def test_reconcile_finds_a_dangling_started_record_behind_other_records(env) -> None:
    """Task 4 review I4: a reauth_failed or apply_refused written after the crash must not hide it."""
    sock, live_path, state = env
    base_sha = sha256_hex(serialise(BASE))
    audit = AuditLog(state)
    audit.append({"kind": "apply", "phase": "started", "operation_id": "op-old", "user": "admin",
                  "sha_before": base_sha, "sha_after": "d" * 64})
    audit.append({"kind": "apply", "phase": "finished", "state": "rejected", "operation_id": "op-old"})
    audit.append({"kind": "apply", "phase": "started", "operation_id": "op-crashed", "user": "admin",
                  "draft_version": 1, "history_id": None, "sha_before": base_sha,
                  "sha_after": "c" * 64, "generation_before": 1})
    audit.append({"kind": "reauth_failed", "phase": "single", "user": "admin", "http_status": 403})
    audit.append({"kind": "apply_refused", "phase": "single", "operation_id": "op-x", "code": "busy"})

    async def body(applier, gw, live_path, state):
        await applier.reconcile()
        return applier.stored_outcome("op-crashed")

    outcome = scenario(env, body, audit=audit)
    assert (outcome["state"], outcome["code"]) == ("rejected", "interrupted")
    phases = [(r["operation_id"], r["phase"]) for r in audit_lines(state) if r.get("operation_id") in ("op-old", "op-crashed")]
    assert phases == [("op-old", "started"), ("op-old", "finished"), ("op-crashed", "started"), ("op-crashed", "finished")]


def test_reconcile_leaves_a_closed_log_alone(env) -> None:
    sock, live_path, state = env
    audit = AuditLog(state)
    audit.append({"kind": "apply", "phase": "started", "operation_id": "op-1", "user": "admin"})
    audit.append({"kind": "apply", "phase": "finished", "state": "active", "operation_id": "op-1"})
    audit.append({"kind": "reauth_failed", "phase": "single", "user": "admin"})

    async def body(applier, gw, live_path, state):
        await applier.reconcile()
        return len(audit_lines(state))

    assert scenario(env, body, audit=audit) == 3


def test_outcome_records_carry_http_status_and_duration(env) -> None:
    """Task 4 review M6 / spec §3.5: every outcome record says what HTTP answered and how long it took."""
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a")))
        live_path.write_bytes(serialise(doc("by hand")))
        gw._load()
        await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=1)
        return audit_lines(state)

    lines = scenario(env, body)
    closing = [r for r in lines if r["phase"] in ("finished", "single")]
    assert [(r["kind"], r["http_status"]) for r in closing] == [("apply", 200), ("adopt_base", 200)]
    assert all(type(r["duration_ms"]) is int and r["duration_ms"] >= 0 for r in closing)


def test_a_claimed_operation_is_in_flight_until_released(env) -> None:
    sock, live_path, state = env
    applier = make_applier(sock, live_path, state)
    try:
        assert applier.claim("op-1") and applier.in_flight("op-1")
        assert not applier.claim("op-1")  # the same id twice: already in flight
        assert applier.claim("op-2")
        applier.release("op-1")
        applier.release("op-1")  # idempotent
        assert not applier.in_flight("op-1") and applier.in_flight("op-2")
    finally:
        applier.close()


# --- U3a fix wave: Task 4 review I1, I2, I3, M1-M5, M7 ----------------------------------------------


def _twenty_then_roll_back_to_the_oldest(applier, state):
    """20 applies (history is full), then a rollback to the oldest kept revision (spec §3.4 allows it)."""
    async def go():
        for i in range(1, 21):
            assert (await applier.run(op(i, doc(f"r{i}"))))["state"] == "active"
        oldest = History(state).list()[-1]
        result = await applier.run(Operation("rb-1", "rollback", "admin", History(state).load(oldest.history_id),
                                             history_id=oldest.history_id))
        assert result["state"] == "active" and read_applied(state).history_id == oldest.history_id
        return oldest.history_id
    return go()


def test_the_revision_an_inconsistent_result_names_is_never_pruned(env) -> None:
    """Task 4 review I3 (probe `history`): roll back to the oldest revision, then fail a revert."""
    async def body(applier, gw, live_path, state):
        oldest = await _twenty_then_roll_back_to_the_oldest(applier, state)

        def reject_and_edit():
            live_path.write_bytes(b'{"someone":"else"}\n')
            return problem(422, "CONFIG_INVALID")

        gw.fake.routes[("POST", "/v1/reload")] = reject_and_edit
        result = await applier.run(op(99, doc("new")))
        return oldest, result, read_applied(state)

    oldest, result, applied = scenario(env, body)
    assert result["state"] == "inconsistent" and result["restore_history_id"] == oldest
    assert (env[2] / "history" / f"{oldest}.json").exists() and applied.history_id == oldest


def test_the_applied_revision_survives_an_apply_that_is_rejected(env) -> None:
    """Task 4 review I3: `applied.json.history_id` never dangles, so /history keeps its `current` entry."""
    async def body(applier, gw, live_path, state):
        oldest = await _twenty_then_roll_back_to_the_oldest(applier, state)
        gw.reload_replies = [problem(422, "CONFIG_INVALID")]
        result = await applier.run(op(99, doc("new")))
        return oldest, result, read_applied(state)

    oldest, result, applied = scenario(env, body)
    assert result["state"] == "rejected" and applied.history_id == oldest
    assert History(env[2]).load(oldest) == serialise(doc("r1"))


def _enospc(*_args, **_kwargs):
    raise OSError(28, "No space left on device")


def test_an_applied_state_that_cannot_be_saved_after_the_write_is_a_warning(env, monkeypatch) -> None:
    """Task 4 review I1 (probe `oserror`): ENOSPC in the state dir after a successful reload."""
    import zaaf_console.apply_file as apply_file

    async def body(applier, gw, live_path, state):
        await applier.run(op(1, doc("one")))
        monkeypatch.setattr(apply_file, "write_json_private", _enospc)
        result = await applier.run(op(2, doc("two")))
        on_disk, kept = read_applied(state), applier.applied_state()
        stored = applier.result("op-2")
        monkeypatch.undo()
        after = await applier.run(op(3, doc("three")))  # not refused as live_config_drift: the console wrote it
        return result, stored, on_disk, kept, after, read_applied(state), gw.active_sha

    result, stored, on_disk, kept, after, applied, active = scenario(env, body)
    assert result["state"] == "active" and stored is result
    assert [w["code"] for w in result["warnings"]] == ["applied_state_not_saved"]
    assert on_disk.seq == 1 and kept.seq == 2 and kept.sha256 == result["sha256"]
    assert after["state"] == "active" and applied.seq == 3 and applied.sha256 == active
    phases = [(r["operation_id"], r["phase"]) for r in audit_lines(env[2]) if r["operation_id"] == "op-2"]
    assert phases == [("op-2", "started"), ("op-2", "finished")]


def test_a_pending_applied_state_is_saved_by_the_next_operation(env, monkeypatch) -> None:
    import zaaf_console.apply_file as apply_file

    async def body(applier, gw, live_path, state):
        await applier.run(op(1, doc("one")))
        monkeypatch.setattr(apply_file, "write_json_private", _enospc)
        await applier.run(op(2, doc("two")))
        monkeypatch.undo()
        gw.ready = False  # the next operation is refused, but it saves the pending state first
        with pytest.raises(ApplyRefused):
            await applier.run(op(3, doc("three")))
        return read_applied(state), applier.applied_state()

    on_disk, kept = scenario(env, body)
    assert on_disk == kept and on_disk.seq == 2


def test_an_inconsistent_state_that_cannot_be_saved_still_blocks_applies(env, monkeypatch) -> None:
    import zaaf_console.apply_file as apply_file

    async def body(applier, gw, live_path, state):
        def reject_and_edit():
            live_path.write_bytes(b'{"someone":"else"}\n')
            monkeypatch.setattr(apply_file, "write_json_private", _enospc)
            return problem(422, "CONFIG_INVALID")

        gw.fake.routes[("POST", "/v1/reload")] = reject_and_edit
        first = await applier.run(op(2, doc("a")))
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(3, doc("b")))
        return first, error.value.code, read_applied(state).status

    first, code, on_disk = scenario(env, body)
    assert first["state"] == "inconsistent" and "applied_state_not_saved" in [w["code"] for w in first["warnings"]]
    assert on_disk == "ok" and code == "inconsistent"


class FailingFinishAudit(AuditLog):
    def append(self, record):
        if record.get("phase") == "finished":
            raise OSError(28, "No space left on device")
        return super().append(record)


def test_an_audit_failure_after_the_write_is_a_warning(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        return await applier.run(op(2, doc("a"))), read_applied(state)

    result, applied = scenario(env, body, audit=FailingFinishAudit(state))
    assert result["state"] == "active" and result["audit_id"] is None and applied.seq == 1
    assert [w["code"] for w in result["warnings"]] == ["audit_write_failed"]


class StatusBreaksAfterReload(AdminClient):
    """An unexpected (non-AdminError) failure once the file is written."""

    reloaded = False

    async def reload(self):
        self.reloaded = True
        return await super().reload()

    async def status(self):
        if self.reloaded:
            raise RuntimeError("unexpected")
        return await super().status()


def test_an_unexpected_failure_after_the_write_is_an_unknown_outcome(env) -> None:
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        result = await applier.run(op(2, doc("a")))
        return result, applier.result("op-2"), audit_lines(state)[-1]

    result, stored, finished = scenario(env, body, admin=StatusBreaksAfterReload(sock / "admin.sock", reload_timeout=0.5))
    assert (result["state"], result["code"]) == ("unknown", "internal") and stored is result
    assert finished["phase"] == "finished" and finished["state"] == "unknown"


def test_a_failure_before_the_first_applied_state_closes_as_refused(env, monkeypatch) -> None:
    """No applied.json yet: the init write fails after `started`; the pair closes as `refused`."""
    import zaaf_console.apply_file as apply_file

    async def body(applier, gw, live_path, state):
        monkeypatch.setattr(apply_file, "write_json_private", _enospc)
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value, live_path.read_bytes()

    refused, written = scenario(env, body)
    assert (refused.status, refused.code) == (500, "file_write_failed") and written == serialise(BASE)
    assert (audit_lines(env[2])[-1]["state"], audit_lines(env[2])[-1]["http_status"]) == ("refused", 500)


class FailingOnceLiveFile(LiveFile):
    def __init__(self, path: Path, code: str) -> None:
        super().__init__(path)
        self.code = code

    def replace(self, data: bytes, *, expected_sha256: str) -> bool:
        if self.code:
            code, self.code = self.code, ""
            raise ApplyFileError(code, "The live configuration could not be written.")
        return super().replace(data, expected_sha256=expected_sha256)


@pytest.mark.parametrize(("code", "status"), [("file_write_failed", 500), ("live_file_bind_mounted", 409),
                                              ("live_dir_unavailable", 503)])
def test_a_write_time_refusal_is_never_replayed(env, code: str, status: int) -> None:
    """Task 5 review I1 / contract §1: nothing was written, so a retry with the same id runs again."""
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        between = (applier.result("op-2"), applier.stored_outcome("op-2"))
        return error.value, between

    refused, between = scenario(env, body, live=FailingOnceLiveFile(live_path, code))
    assert (refused.status, refused.code) == (status, code) and between == (None, None)
    finished = audit_lines(state)[-1]
    assert (finished["state"], finished["code"], finished["http_status"]) == ("refused", code, status)

    async def after_restart(applier, gw, live_path, state):
        return applier.stored_outcome("op-2"), await applier.run(op(2, doc("a")))

    replayed, retried = scenario(env, after_restart)
    assert replayed is None and retried["state"] == "active"


def test_a_cancelled_caller_does_not_stop_the_operation(env) -> None:
    """Task 4 review I2 (probe `cancel`): the client went away or the request was cancelled mid-reload."""
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=0.3)]
        caller = asyncio.create_task(applier.run(op(2, doc("a"))))
        await asyncio.sleep(0.1)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        during = (applier.in_flight("op-2"), applier.result("op-2"), applier.busy())
        await applier.wait_idle(5)
        stored, idle = applier.result("op-2"), applier.busy()
        after = await applier.run(op(3, doc("b")))  # never refused as live_config_drift
        return during, stored, idle, after, read_applied(state)

    during, stored, idle, after, applied = scenario(env, body)
    assert during == (True, None, True) and not idle
    assert stored["state"] == "active" and after["state"] == "active" and applied.seq == 2
    phases = [r["phase"] for r in audit_lines(env[2]) if r["operation_id"] == "op-2"]
    assert phases == ["started", "finished"]


def test_a_cancelled_adopt_caller_still_stores_the_adopt(env) -> None:
    async def body(applier, gw, live_path, state):
        real_read = applier._live.read
        gate = asyncio.Event()

        async def slow_reconcile(**_):
            await gate.wait()  # holds the adopt inside its critical section

        applier._reconcile_once = slow_reconcile
        caller = asyncio.create_task(applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=0))
        await asyncio.sleep(0.05)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        gate.set()
        await applier.wait_idle(5)
        assert real_read() == serialise(BASE)
        return applier.result("ad-1"), read_applied(state)

    stored, applied = scenario(env, body)
    assert stored["kind"] == "adopt" and applied.seq == 1


def test_a_pipeline_cancelled_with_its_loop_is_reconciled_from_evidence(env) -> None:
    """Shutdown cancels the operation task itself: the `started` record stays open and the next reconcile
    in this process closes it from what the gateway and the live file show (never a guessed outcome)."""
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=0.3)]
        caller = asyncio.create_task(applier.run(op(2, doc("a"))))
        # Cancel only once the reload request has reached the fake (it pops its scripted reply on arrival
        # and then holds it for 0.3 s), so the file is written and the reload is in flight on any machine.
        for _ in range(500):
            if not gw.reload_replies:
                break
            await asyncio.sleep(0.01)
        assert not gw.reload_replies, "the reload never reached the fake gateway"
        for task in list(applier._tasks):
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        dangling = [r["phase"] for r in audit_lines(state) if r["operation_id"] == "op-2"]
        await applier.reconcile()
        return dangling, applier.stored_outcome("op-2"), read_applied(state), applier.busy()

    dangling, outcome, applied, busy = scenario(env, body)
    assert dangling == ["started"] and not busy
    assert (outcome["state"], outcome["code"]) == ("active", "interrupted") and applied.seq == 1


def lost(reply: Reply) -> Reply:
    reply.close_without_answer = True
    return reply


def test_a_lost_answer_is_never_reverted_before_the_reload_has_run(env) -> None:
    """Task 4 review M1: old sha and old generation, but `last_reload` predates the request: not applied *yet*."""
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(500, {}, close_without_answer=True)]  # nothing recorded: still running
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("unknown", "socket_error", False)
    assert written == serialise(doc("a"))


def test_a_lost_answer_published_late_in_the_window_is_active(env) -> None:
    """Task 4 review M1: the first status reads show the old sha; the publish lands a moment later."""
    async def body(applier, gw, live_path, state):
        def lost_then_published_later():
            asyncio.get_running_loop().call_later(0.1, gw._load)
            return Reply(200, {}, close_without_answer=True)

        gw.fake.routes[("POST", "/v1/reload")] = lost_then_published_later
        return await applier.run(op(2, doc("a"))), live_path.read_bytes(), gw.active_sha

    result, written, active = scenario(env, body)
    assert result["state"] == "active" and not result["file_reverted"]
    assert written == serialise(doc("a")) and active == sha256_hex(written)


def test_a_lost_answer_after_an_older_failed_reload_is_not_reverted(env) -> None:
    """Task 4 review M1: a failed `last_reload` from before this request says nothing about this request."""
    async def body(applier, gw, live_path, state):
        gw._record("invalid")
        gw.last_reload["at_ms"] -= 60_000  # an earlier failed reload
        gw.reload_replies = [Reply(500, {}, close_without_answer=True)]
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert (result["state"], result["file_reverted"]) == ("unknown", False)


def test_busy_while_another_reload_published_the_file_is_unverified(env) -> None:
    """Task 4 review M2: a SIGHUP reload held the lock and loaded the console's new file."""
    async def body(applier, gw, live_path, state):
        replies = [problem(409, "reload_in_progress") for _ in range(4)]

        def busy_while_sighup_loads():
            reply = replies.pop(0)
            if not replies:
                gw._load()  # the SIGHUP reload read the new file
            return reply

        gw.fake.routes[("POST", "/v1/reload")] = busy_while_sighup_loads
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("unverified", "busy", False)
    assert written == serialise(doc("a"))


def test_a_refusal_while_another_reload_published_the_file_is_unverified(env) -> None:
    """Task 4 review M2: the old snapshot is checked, not assumed, before every revert."""
    async def body(applier, gw, live_path, state):
        def invalid_then_sighup():
            gw._load()
            return problem(422, "CONFIG_INVALID")

        gw.fake.routes[("POST", "/v1/reload")] = invalid_then_sighup
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("unverified", "CONFIG_INVALID", False)
    assert written == serialise(doc("a"))


class PermissionDeniedAdmin(AdminClient):
    async def ready(self):
        raise AdminError("permission_denied", "Permission denied on the admin socket.", sent=False)


def test_permission_denied_at_the_probe_is_socket_permission_denied(env) -> None:
    """Task 4 review M7: EACCES on the admin socket."""
    sock, live_path, state = env

    async def body(applier, gw, live_path, state):
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value, live_path.read_bytes()

    refused, written = scenario(env, body, admin=PermissionDeniedAdmin(sock / "admin.sock"))
    assert (refused.status, refused.code) == (503, "socket_permission_denied") and written == serialise(BASE)


def test_busy_is_retried_exactly_three_times_two_seconds_apart(env) -> None:
    """Task 4 review M7: RELOAD_RETRIES = 3 and RETRY_DELAY = 2.0 are pinned."""
    from zaaf_console.applier import RETRY_DELAY

    sleeps: list[float] = []

    async def recording_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)

    async def body(applier, gw, live_path, state):
        gw.reload_replies = [problem(503, "busy") for _ in range(5)]
        result = await applier.run(op(2, doc("a")))
        reloads = sum(1 for m, t, _ in gw.fake.requests if (m, t) == ("POST", "/v1/reload"))
        return result, reloads

    result, reloads = scenario(env, body, sleep=recording_sleep, retry_delay=RETRY_DELAY)
    assert (result["state"], result["code"]) == ("rejected", "busy")
    assert reloads == 4 and sleeps == [2.0, 2.0, 2.0]


def test_a_status_failure_after_a_200_reload_settles_on_the_next_status(env) -> None:
    """Task 4 review M7: the reload answered 200, the status call right after it failed once."""
    async def body(applier, gw, live_path, state):
        status = gw.fake.routes[("GET", "/v1/status")]
        failures = [Reply(close_without_answer=True)]

        def status_after_reload():
            reloaded = any(t == "/v1/reload" for _, t, _ in gw.fake.requests)
            return failures.pop() if reloaded and failures else status()

        gw.fake.routes[("GET", "/v1/status")] = status_after_reload
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert result["state"] == "active" and result["generation"] == {"before": 1, "after": 2}


def test_a_reload_timeout_after_send_settles_by_status(env) -> None:
    """Task 4 review M7: the reload answer arrived after the client's reload timeout (0.5 s here)."""
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=1.0)]
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert result["state"] == "active" and not result["file_reverted"]


def test_internal_error_with_no_status_is_unknown_and_never_reverted(env) -> None:
    """Task 4 review M7: 500 `internal`, then the status route is gone."""
    async def body(applier, gw, live_path, state):
        def internal_and_status_gone():
            gw.fake.routes[("GET", "/v1/status")] = Reply(close_without_answer=True)
            return problem(500, "internal")

        gw.fake.routes[("POST", "/v1/reload")] = internal_and_status_gone
        return await applier.run(op(2, doc("a"))), live_path.read_bytes()

    result, written = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("unknown", "internal", False)
    assert written == serialise(doc("a"))


def test_internal_error_with_a_third_sha_is_unknown(env) -> None:
    async def body(applier, gw, live_path, state):
        def internal_and_moved_on():
            gw.active_sha = "e" * 64
            return problem(500, "internal")

        gw.fake.routes[("POST", "/v1/reload")] = internal_and_moved_on
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body)
    assert (result["state"], result["code"], result["file_reverted"]) == ("unknown", "internal", False)


# --- Task 4 review M3: reconcile closes recoverable cases from evidence, and defers when it cannot tell ---


def _crashed_after_the_write(state: Path, live_path: Path, *, age_s: float = 0.0, acknowledge: bool = False) -> bytes:
    """A console that wrote the live file and stopped before the outcome: history holds the old bytes."""
    import time

    old, new = live_path.read_bytes(), serialise(doc("crashed"))
    now = int(time.time() * 1000) - 1000
    # What the pipeline stored before its live write: the old revision and the applied state.
    write_applied(state, Applied(0, sha256_hex(old), History(state).save(old, now), 1, now, "ok"))
    AuditLog(state, clock=lambda: time.time() - age_s).append({
        "kind": "apply", "phase": "started", "operation_id": "op-crashed", "user": "admin", "draft_version": 1,
        "history_id": None, "sha_before": sha256_hex(old), "sha_after": sha256_hex(new), "generation_before": 1,
        "acknowledge_restart": acknowledge,
    })
    live_path.write_bytes(new)
    return old


def _closing(state: Path) -> list[dict]:
    return [r for r in audit_lines(state) if r.get("operation_id") == "op-crashed" and r["phase"] == "finished"]


def test_reconcile_closes_an_acknowledged_restart_as_restart_pending(env) -> None:
    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path, acknowledge=True)
        await applier.reconcile()
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value.code, read_applied(state), live_path.read_bytes()

    code, applied, written = scenario(env, body)
    closing = _closing(env[2])
    assert [(r["state"], r["code"]) for r in closing] == [("restart_pending", "interrupted")]
    assert applied.status == "restart_pending" and applied.sha256 == sha256_hex(written) and applied.seq == 1
    assert code == "restart_pending"


def test_reconcile_reverts_a_write_whose_reload_ran_and_failed(env) -> None:
    async def body(applier, gw, live_path, state):
        old = _crashed_after_the_write(state, live_path)
        gw._record("invalid")  # the interrupted reload ran after `started` and failed
        await applier.reconcile()
        return old, live_path.read_bytes(), applier.stored_outcome("op-crashed")

    old, written, outcome = scenario(env, body)
    assert written == old
    assert (outcome["state"], outcome["code"], outcome["file_reverted"]) == ("rejected", "interrupted", True)


def test_reconcile_reverts_a_write_whose_reload_can_no_longer_run(env) -> None:
    async def body(applier, gw, live_path, state):
        old = _crashed_after_the_write(state, live_path, age_s=120)  # older than any reload can take
        await applier.reconcile()
        return old, live_path.read_bytes(), applier.stored_outcome("op-crashed")

    old, written, outcome = scenario(env, body)
    assert written == old and (outcome["state"], outcome["file_reverted"]) == ("rejected", True)


def test_reconcile_defers_while_the_interrupted_reload_may_still_land(env) -> None:
    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path)
        await applier.reconcile()
        deferred = (_closing(state), applier.in_flight("op-crashed"), applier.stored_outcome("op-crashed"))
        with pytest.raises(ApplyRefused) as refused:
            await applier.run(op(2, doc("a")))
        gw._load()  # the interrupted reload published after all
        await applier.reconcile()
        return deferred, refused.value.code, applier.stored_outcome("op-crashed"), applier.in_flight("op-crashed")

    deferred, code, outcome, still = scenario(env, body)
    assert deferred == ([], True, None) and code == "apply_in_progress"
    assert (outcome["state"], outcome["code"]) == ("active", "interrupted") and not still


def test_reconcile_defers_while_the_gateway_is_unreachable(env) -> None:
    sock, live_path, state = env
    base_sha = sha256_hex(serialise(BASE))
    AuditLog(state).append({"kind": "apply", "phase": "started", "operation_id": "op-crashed", "user": "admin",
                            "draft_version": 1, "history_id": None, "sha_before": base_sha,
                            "sha_after": "c" * 64, "generation_before": 1})

    async def unreachable():
        applier = make_applier(sock, live_path, state)
        try:
            await applier.reconcile()
            return _closing(state), applier.in_flight("op-crashed")
        finally:
            applier.close()

    assert asyncio.run(unreachable()) == ([], True)

    async def body(applier, gw, live_path, state):
        await applier.reconcile()
        return applier.stored_outcome("op-crashed")

    assert (scenario(env, body)["state"]) == "rejected"


def test_adopt_closes_an_unsettled_operation_as_unknown(env) -> None:
    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path)
        await applier.reconcile()
        adopted, data = await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=0)
        return applier.stored_outcome("op-crashed"), data, live_path.read_bytes(), applier.in_flight("op-crashed")

    outcome, data, written, still = scenario(env, body)
    assert (outcome["state"], outcome["code"]) == ("unknown", "interrupted") and data == written and not still


def test_reconcile_with_a_live_file_holding_neither_sha_is_unknown(env) -> None:
    """Task 4 review M7: the reconcile `unknown` branch."""
    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path)
        live_path.write_bytes(serialise(doc("someone else")))
        await applier.reconcile()
        return applier.stored_outcome("op-crashed"), live_path.read_bytes()

    outcome, written = scenario(env, body)
    assert (outcome["state"], outcome["file_reverted"]) == ("unknown", False)
    assert written == serialise(doc("someone else"))


# --- Task 4 review M4: replay checks the operation kind ---------------------------------------------------


def test_replay_refuses_an_operation_id_of_another_kind(env) -> None:
    """Probe `cross-kind`: an adopt with an apply's id must not return the apply with empty bytes."""
    async def body(applier, gw, live_path, state):
        await applier.run(op(2, doc("a")))
        await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=1)
        codes = []
        for call in (
            lambda: applier.adopt_live(operation_id="op-2", user="admin", expected_seq=1),
            lambda: applier.run(Operation("ad-1", "apply", "admin", serialise(doc("b")), draft_version=3)),
            lambda: applier.run(Operation("op-2", "rollback", "admin", serialise(BASE))),
        ):
            with pytest.raises(ApplyRefused) as error:
                await call()
            codes.append((error.value.status, error.value.code))
        return codes, gw.generation

    codes, generation = scenario(env, body)
    assert codes == [(409, "operation_conflict")] * 3 and generation == 2


# --- U3a final review I2: a deferred reconcile is in flight, retried by polls, and moves the base ------


def test_unsettled_is_true_while_a_reconcile_is_deferred(env) -> None:
    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path)
        before = applier.unsettled()
        await applier.reconcile()
        deferred = applier.unsettled()
        gw._load()
        await applier.reconcile()
        return before, deferred, applier.unsettled()

    assert scenario(env, body) == (False, True, False)


def test_a_poll_retry_is_single_flight_and_rate_limited(env, monkeypatch) -> None:
    import zaaf_console.applier as applier_module

    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path)
        await applier.reconcile()
        status_calls = lambda: sum(1 for _, target, _ in gw.fake.requests if target == "/v1/status")  # noqa: E731
        start = status_calls()
        ran = await asyncio.gather(*(applier.retry_reconcile() for _ in range(5)))
        after_burst = status_calls() - start
        again = await applier.retry_reconcile()  # inside the retry interval: not run
        monkeypatch.setattr(applier_module, "RECONCILE_RETRY_SECONDS", 0.0)
        gw._load()
        settled = await applier.retry_reconcile()
        return ran, after_burst, again, settled, applier.unsettled(), applier.stored_outcome("op-crashed")

    ran, after_burst, again, settled, unsettled, outcome = scenario(env, body)
    assert ran.count(True) == 1 and after_burst == 1 and again is False
    assert settled is True and unsettled is False and (outcome["state"], outcome["code"]) == ("active", "interrupted")


def test_a_poll_retry_never_waits_behind_a_running_operation(env) -> None:
    async def body(applier, gw, live_path, state):
        gw.reload_replies = [Reply(200, {"generation": 2, "previous": 1, "changed": True, "warnings": []}, delay=0.3)]
        running = asyncio.ensure_future(applier.run(op(2, doc("a"))))
        while not applier.busy():
            await asyncio.sleep(0.01)
        ran = await applier.retry_reconcile()
        await running
        return ran

    assert scenario(env, body) is False


def test_on_applied_gets_the_bytes_that_became_the_applied_revision(env) -> None:
    seen: list[bytes] = []

    async def body(applier, gw, live_path, state):
        active = await applier.run(op(2, doc("a")))
        gw.reload_replies = [Reply(422, {"code": "CONFIG_INVALID", "errors": []})]
        rejected = await applier.run(op(3, doc("b")))
        pending = await applier.run(op(4, doc("c", address="127.0.0.1:9090"), acknowledge_restart=True))
        live_path.write_bytes(serialise(doc("by hand")))
        await applier.adopt_live(operation_id="ad-1", user="admin", expected_seq=2)
        return active["state"], rejected["state"], pending["state"]

    states = scenario(env, body, on_applied=seen.append)
    assert states == ("active", "rejected", "restart_pending")
    assert seen == [serialise(doc("a")), serialise(doc("c", address="127.0.0.1:9090")), serialise(doc("by hand"))]


def test_on_applied_gets_the_bytes_a_reconcile_found_live(env) -> None:
    seen: list[bytes] = []

    async def body(applier, gw, live_path, state):
        _crashed_after_the_write(state, live_path)
        gw._load()  # the interrupted reload published
        await applier.reconcile()
        return live_path.read_bytes()

    live = scenario(env, body, on_applied=seen.append)
    assert seen == [live] and live == serialise(doc("crashed"))


def test_a_failing_on_applied_never_changes_the_outcome(env) -> None:
    def broken(_: bytes) -> None:
        raise RuntimeError("listener bug")

    async def body(applier, gw, live_path, state):
        return await applier.run(op(2, doc("a")))

    result = scenario(env, body, on_applied=broken)
    assert result["state"] == "active"


def test_a_runtime_that_does_not_serve_the_live_file_is_live_file_mismatch(env) -> None:
    """Contract §8 (U3a final review m4): the refusal code matches the runtime reason."""
    async def body(applier, gw, live_path, state):
        gw.active_sha = "f" * 64
        with pytest.raises(ApplyRefused) as error:
            await applier.run(op(2, doc("a")))
        return error.value.status, error.value.code, live_path.read_bytes()

    status, code, written = scenario(env, body)
    assert (status, code) == (409, "live_file_mismatch") and written == serialise(BASE)
