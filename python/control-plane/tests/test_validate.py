"""The gatewayd runner copied from U2 (same timeout, output-cap and temp-dir tests) and the
four-slot validator."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import EXAMPLE_CONFIG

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
