"""The gatewayd runner copied from U2 (same timeout, output-cap and temp-dir tests) and the
four-slot validator."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import EXAMPLE_CONFIG

from gateway_control import validate as validate_module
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
