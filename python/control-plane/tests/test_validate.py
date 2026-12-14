"""Validation (spec §6): the copied runner (same timeout, output-cap and temp-dir tests as U2) and the
validate endpoint against the real gatewayd."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import EXAMPLE_CONFIG, create_set, example_document, put_draft, rows, run_app, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway_control import validate as validate_module
from gateway_control.store.drafts import canonical_bytes, sha256_hex
from gateway_control.validate import GatewaydError, GatewaydRunner, Validator, ValidatorBusy


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- the runner ----------------------------------------------------------------------------------


def test_version_is_read_from_gatewayd(gatewayd_bin: Path) -> None:
    assert run(GatewaydRunner(gatewayd_bin).version()).startswith("gatewayd ")


def test_check_valid_and_invalid_bytes(gatewayd_bin: Path) -> None:
    runner = GatewaydRunner(gatewayd_bin)
    valid = run(runner.check_bytes(EXAMPLE_CONFIG.read_bytes()))
    assert valid.exit_code == 0 and valid.payload["valid"] is True
    invalid = run(runner.check_bytes(b'{"apiVersion": 1}'))
    assert invalid.exit_code == 1 and invalid.payload["errors"]


def test_argv_file_modes_and_cleanup(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    record = tmp_path / "record.json"
    fake = fake_gatewayd(
        f"""
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
json.dump({{
    "argv": sys.argv[1:],
    "config": config,
    "bytes": open(config, "rb").read().decode(),
    "file_mode": oct(os.stat(config).st_mode & 0o777),
    "dir_mode": oct(os.stat(os.path.dirname(config)).st_mode & 0o777),
    "env": sorted(os.environ),
    "stdin": sys.stdin.read(),
}}, open({str(record)!r}, "w"))
print(json.dumps({{"valid": True}}))
"""
    )
    result = run(GatewaydRunner(fake).check_bytes(b'{"a":1}'))
    assert result.exit_code == 0
    seen = json.loads(record.read_text())
    assert seen["argv"] == ["check", f"--config={seen['config']}", "--output=json"]
    assert seen["bytes"] == '{"a":1}'
    assert (seen["file_mode"], seen["dir_mode"]) == ("0o600", "0o700")
    assert set(seen["env"]) <= {"PATH", "LC_ALL", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert seen["stdin"] == ""
    assert not Path(seen["config"]).parent.exists()


def test_timeout_kills_the_process(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    fake = fake_gatewayd(f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)")
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake, timeout=2.0).check_bytes(b"{}"))
    assert error.value.kind == "timeout"
    pid = pid_file.read_text() if pid_file.exists() else ""
    if pid:  # under load the child can be killed before its first line ran
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_oversized_output_is_refused(fake_gatewayd: Callable[[str], Path], stream: str) -> None:
    fake = fake_gatewayd(f"sys.{stream}.write('x' * (2 * 1024 * 1024))\nprint('{{}}')")
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake).check_bytes(b"{}"))
    assert error.value.kind == "output_too_large"


@pytest.mark.parametrize(
    ("body", "exit_status"),
    [
        ("os.kill(os.getpid(), 9)", -9),
        ("print(json.dumps({'valid': False, 'errors': []}))\nsys.exit(2)", 2),
        ("print(json.dumps({'valid': False, 'errors': []}))\nsys.exit(3)", 3),
        ("print('not json')", 0),
        ("print('[1]')", 0),
    ],
)
def test_failures_are_reported_without_details(fake_gatewayd: Callable[[str], Path], body: str, exit_status: int) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake_gatewayd(body)).check_bytes(b"{}"))
    assert (error.value.kind, error.value.exit_status) == ("failed", exit_status)


def test_missing_binary_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(tmp_path / "missing").check_bytes(b"{}"))
    assert error.value.kind == "unavailable"


def concurrency_probe(directory: Path, seconds: float) -> str:
    """A fake gatewayd body that records how many copies run at once, then passes after `seconds`."""
    return f"""
mine = os.path.join({str(directory)!r}, str(os.getpid()))
open(mine, "w").close()
running = len([n for n in os.listdir({str(directory)!r}) if n.isdigit()])
open(os.path.join({str(directory)!r}, "max-" + str(os.getpid())), "w").write(str(running))
time.sleep({seconds})
os.remove(mine)
print(json.dumps({{"valid": True, "validation_scope": "static"}}))
"""


def test_the_validator_runs_at_most_four_checks_at_once(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    validator = Validator(GatewaydRunner(fake_gatewayd(concurrency_probe(tmp_path, 1.0))), slot_wait=0.3)

    async def five() -> list[Any]:
        return await asyncio.gather(*(validator.check(b"{}") for _ in range(5)), return_exceptions=True)

    results = run(five())
    assert sum(isinstance(r, ValidatorBusy) for r in results) == 1
    assert sum(getattr(r, "exit_code", None) == 0 for r in results) == 4
    assert max(int(p.read_text()) for p in tmp_path.glob("max-*")) <= 4


# --- the temp dir is removed in every outcome (spec §6, M6) --------------------------------------


@pytest.fixture
def workdirs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Every temp dir the runner creates, so a test can check it is gone."""
    created: list[Path] = []
    real = tempfile.mkdtemp

    def recording(*args: Any, **kwargs: Any) -> str:
        path = real(*args, **kwargs)
        created.append(Path(path))
        return path

    monkeypatch.setattr(validate_module.tempfile, "mkdtemp", recording)
    return created


def _assert_removed(workdirs: list[Path]) -> None:
    assert len(workdirs) == 1
    assert not workdirs[0].exists()


def test_the_temp_dir_is_removed_after_a_pass_and_a_fail(workdirs: list[Path], gatewayd_bin: Path) -> None:
    runner = GatewaydRunner(gatewayd_bin)
    run(runner.check_bytes(EXAMPLE_CONFIG.read_bytes()))
    run(runner.check_bytes(b"{}"))
    assert len(workdirs) == 2 and not any(d.exists() for d in workdirs)


def test_the_temp_dir_is_removed_after_a_timeout(workdirs: list[Path], fake_gatewayd: Callable[[str], Path]) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake_gatewayd("time.sleep(30)"), timeout=1.0).check_bytes(b"{}"))
    assert error.value.kind == "timeout"
    _assert_removed(workdirs)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_the_temp_dir_is_removed_after_too_much_output(workdirs: list[Path], fake_gatewayd: Callable[[str], Path], stream: str) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake_gatewayd(f"sys.{stream}.write('x' * (2 * 1024 * 1024))")).check_bytes(b"{}"))
    assert error.value.kind == "output_too_large"
    _assert_removed(workdirs)


@pytest.mark.parametrize("body", ["sys.exit(3)", "print('not json')", "os.kill(os.getpid(), 9)"])
def test_the_temp_dir_is_removed_after_a_failed_run(workdirs: list[Path], fake_gatewayd: Callable[[str], Path], body: str) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake_gatewayd(body)).check_bytes(b"{}"))
    assert error.value.kind == "failed"
    _assert_removed(workdirs)


def test_the_temp_dir_is_removed_when_gatewayd_cannot_start(workdirs: list[Path], tmp_path: Path) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(tmp_path / "missing").check_bytes(b"{}"))
    assert error.value.kind == "unavailable"
    _assert_removed(workdirs)


def test_the_temp_dir_is_removed_when_the_request_is_cancelled(workdirs: list[Path], fake_gatewayd: Callable[[str], Path]) -> None:
    async def cancelled() -> None:
        task = asyncio.ensure_future(GatewaydRunner(fake_gatewayd("time.sleep(30)")).check_bytes(b"{}"))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancelled())
    _assert_removed(workdirs)


def test_the_temp_dir_is_removed_through_the_validator(workdirs: list[Path], fake_gatewayd: Callable[[str], Path]) -> None:
    validator = Validator(GatewaydRunner(fake_gatewayd("sys.exit(2)")))
    with pytest.raises(GatewaydError):
        run(validator.check(b"{}"))
    _assert_removed(workdirs)


# --- the endpoint --------------------------------------------------------------------------------


@pytest.fixture
def private_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Routes tempfile.mkdtemp into a directory the test can inspect."""
    directory = tmp_path / "tmp"
    directory.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


@pytest.fixture
def setup(client: TestClient, token_for: Callable[..., dict[str, str]]) -> tuple[TestClient, str, dict[str, str]]:
    set_id = create_set(client, token_for("root", "gc-admins"))
    return client, set_id, token_for("ed", "gc-editors")


def broken_document() -> dict[str, Any]:
    document = example_document()
    document["spec"]["routes"][0]["matches"][0]["path"]["value"] = "/api?x"
    return document


def test_a_valid_draft_passes(setup: tuple[TestClient, str, dict[str, str]], database: str, gatewayd_bin: Path, private_tmp: Path) -> None:
    client, set_id, editor = setup
    put_draft(client, editor, set_id, example_document(), 0)
    response = validate(client, editor, set_id)
    assert response.status_code == 200
    body = response.json()
    sha = sha256_hex(canonical_bytes(example_document()))
    assert {k: body[k] for k in ("draft_version", "content_sha256", "valid", "validation_scope", "errors")} == {
        "draft_version": 1, "content_sha256": sha, "valid": True, "validation_scope": "static", "errors": [],
    }
    draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=editor).json()
    assert draft["validation"] == {"valid": True, "validation_scope": "static", "errors": [], "checked_at": body["checked_at"]}
    version = run(GatewaydRunner(gatewayd_bin).version())
    assert rows(database, "SELECT gatewayd_version, valid FROM validations") == [(version, True)]
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'draft.validate'") == [
        ("ok", {"draft_version": 1, "content_sha256": sha, "valid": True, "error_count": 0, "error_codes": []})
    ]
    assert list(private_tmp.iterdir()) == []


def test_an_invalid_draft_reports_pointers(setup: tuple[TestClient, str, dict[str, str]], database: str, private_tmp: Path) -> None:
    client, set_id, editor = setup
    put_draft(client, editor, set_id, broken_document(), 0)
    response = validate(client, editor, set_id)
    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert {"code": "INVALID_MATCH", "pointer": "/spec/routes/0/matches/0/path/value"}.items() <= body["errors"][0].items()
    [(result, details)] = rows(database, "SELECT result, details FROM audit_log WHERE action = 'draft.validate'")
    assert result == "invalid" and details["error_codes"] == ["INVALID_MATCH"] and details["error_count"] == 1
    assert list(private_tmp.iterdir()) == []


def test_validation_follows_the_content_not_the_version(setup: tuple[TestClient, str, dict[str, str]]) -> None:
    client, set_id, editor = setup
    put_draft(client, editor, set_id, example_document(), 0)
    validate(client, editor, set_id)
    put_draft(client, editor, set_id, broken_document(), 1)
    draft_url = f"/api/v1/deployment-sets/{set_id}/draft"
    assert client.get(draft_url, headers=editor).json()["validation"] is None
    put_draft(client, editor, set_id, example_document(), 2)
    restored = client.get(draft_url, headers=editor).json()
    assert restored["version"] == 3 and restored["validation"]["valid"] is True


def test_validate_preconditions(setup: tuple[TestClient, str, dict[str, str]], database: str, token_for: Callable[..., dict[str, str]]) -> None:
    client, set_id, editor = setup
    url = f"/api/v1/deployment-sets/{set_id}/draft/validate"
    empty = client.post(url, headers=editor)
    assert (empty.status_code, empty.json()["code"]) == (409, "draft_empty")
    put_draft(client, editor, set_id, example_document(), 0)
    stale = client.post(url, headers={**editor, "If-Match": '"0"'})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", '"1"')
    assert client.post(url, headers={**editor, "If-Match": '"1"'}).status_code == 200
    assert client.post(url, headers={**editor, "If-Match": "*"}).status_code == 400
    assert client.post(url, headers=token_for("vic", "gc-viewers")).status_code == 403
    assert [r[0] for r in rows(database, "SELECT result FROM audit_log WHERE action = 'draft.validate' ORDER BY id")] == [
        "conflict", "conflict", "ok", "denied",
    ]


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ("time.sleep(30)", 504, "gatewayd_timeout"),
        ("sys.stdout.write('x' * (2 * 1024 * 1024))", 502, "gatewayd_output_too_large"),
        ("sys.stderr.write('stderr-marker')\nsys.exit(3)", 502, "gatewayd_failed"),
        ("print('not json')", 502, "gatewayd_failed"),
        ("print(json.dumps({'valid': False}))\nsys.exit(1)", 502, "gatewayd_failed"),
    ],
)
def test_runner_failures(
    make_client: Callable[..., TestClient],
    fake_gatewayd: Callable[[str], Path],
    token_for: Callable[..., dict[str, str]],
    database: str,
    private_tmp: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    status: int,
    code: str,
) -> None:
    client = make_client(runner=GatewaydRunner(fake_gatewayd(body), timeout=1.0))
    set_id = create_set(client, token_for("root", "gc-admins"))
    editor = token_for("ed", "gc-editors")
    put_draft(client, editor, set_id, example_document(), 0)
    response = validate(client, editor, set_id)
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert rows(database, "SELECT count(*) FROM validations") == [(0,)]
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'draft.validate'") == [("error", code)]
    assert list(private_tmp.iterdir()) == []
    err = capsys.readouterr().err
    assert '"event":"gatewayd_failed"' in err and "stderr-marker" not in err and "not json" not in err


def test_at_most_four_checks_run_and_the_fifth_is_busy(
    make_app: Callable[..., FastAPI], make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    token_for: Callable[..., dict[str, str]], tmp_path: Path,
) -> None:
    probe = tmp_path / "probe"
    probe.mkdir()
    runner = GatewaydRunner(fake_gatewayd(concurrency_probe(probe, 3.0)))
    admin, editor = token_for("root", "gc-admins"), token_for("ed", "gc-editors")
    setup_client = make_client(runner=runner)
    set_id = create_set(setup_client, admin)
    put_draft(setup_client, editor, set_id, example_document(), 0)

    async def five_at_once(http: httpx2.AsyncClient) -> list[httpx2.Response]:
        url = f"/api/v1/deployment-sets/{set_id}/draft/validate"
        return await asyncio.gather(*(http.post(url, headers=editor) for _ in range(5)))

    responses = run(run_app(make_app(runner=runner), five_at_once))
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 200, 200, 200, 503]
    busy = next(r for r in responses if r.status_code == 503)
    assert busy.json()["code"] == "validator_busy" and busy.headers["Retry-After"] == "2"
    assert max(int(p.read_text()) for p in probe.glob("max-*")) <= 4
