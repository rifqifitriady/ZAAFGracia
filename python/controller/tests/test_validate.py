"""The `gatewayd check` runner (K1 design 4.4): bounded, no shell, the Kubernetes context, and the
real binary for the documents the adapter builds."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_adapter import gateway, http, https, run as adapt_run

from gateway_controller.validate import MAX_DOCUMENT_BYTES, CheckFailure, Validator


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_the_version_is_read_from_the_binary(gatewayd_bin: Path) -> None:
    runner = Validator(str(gatewayd_bin))
    assert run(runner.version()).startswith("gatewayd ") and runner.runnable


def test_a_document_built_by_the_adapter_passes_the_kubernetes_check(gatewayd_bin: Path) -> None:
    runner = Validator(str(gatewayd_bin))
    for listeners in ((http(),), (http(), https())):
        adapted = adapt_run(gateway(*listeners))
        assert adapted.accepted
        verdict = run(runner.check(adapted.content))
        assert verdict.valid and verdict.findings == (), listeners


def test_the_self_check_document_is_valid_in_the_kubernetes_context(gatewayd_bin: Path) -> None:
    from gateway_controller.adapter import SELF_CHECK_DOCUMENT

    assert json.loads(SELF_CHECK_DOCUMENT)["spec"]["routes"] == []
    verdict = run(Validator(str(gatewayd_bin)).check(SELF_CHECK_DOCUMENT))
    assert verdict.valid and verdict.findings == ()


def test_a_document_without_listeners_is_invalid_with_a_code_and_a_pointer(gatewayd_bin: Path) -> None:
    runner = Validator(str(gatewayd_bin))
    bad = json.loads(adapt_run(gateway(http())).content)
    bad["spec"]["listeners"] = []
    verdict = run(runner.check(json.dumps(bad).encode()))
    assert not verdict.valid and verdict.findings
    assert verdict.first() == f"{verdict.findings[0].code} at {verdict.findings[0].pointer}"


def test_an_invalid_document_reports_codes_and_pointers_only(gatewayd_bin: Path) -> None:
    verdict = run(Validator(str(gatewayd_bin)).check(b'{"apiVersion": 1}'))
    assert not verdict.valid
    assert all(item.code.isupper() and item.pointer.startswith("/") or item.pointer == "" for item in verdict.findings)


def test_the_arguments_the_files_and_the_environment(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    record = tmp_path / "record.json"
    fake = fake_gatewayd(
        f"""
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
json.dump({{
    "argv": [a for a in sys.argv[1:] if not a.startswith("--config=")],
    "bytes": open(config, "rb").read().decode(),
    "file_mode": oct(os.stat(config).st_mode & 0o777),
    "dir_mode": oct(os.stat(os.path.dirname(config)).st_mode & 0o777),
    "env": sorted(os.environ),
    "stdin": sys.stdin.read(),
    "config": config,
}}, open({str(record)!r}, "w"))
print(json.dumps({{"valid": True}}))
"""
    )
    verdict = run(Validator(str(fake)).check(b'{"a":1}'))
    seen = json.loads(record.read_text())
    assert verdict.valid
    assert seen["argv"] == ["check", "--context=kubernetes", "--output=json"]
    assert seen["bytes"] == '{"a":1}' and seen["file_mode"] == "0o600" and seen["dir_mode"] == "0o700"
    # macOS adds `__CF_USER_TEXT_ENCODING` to every process it starts; nothing else may be there.
    assert [name for name in seen["env"] if name != "__CF_USER_TEXT_ENCODING"] == ["LC_ALL", "PATH"] and seen["stdin"] == ""
    assert not Path(seen["config"]).parent.exists()


def test_exit_one_with_errors_is_an_invalid_document(fake_gatewayd: Callable[[str], Path]) -> None:
    body = 'print(json.dumps({"valid": False, "errors": [{"code": "SCHEMA_VIOLATION", "pointer": "/spec/x", "message": "m"}]})); sys.exit(1)'
    verdict = run(Validator(str(fake_gatewayd(body))).check(b"{}"))
    assert not verdict.valid and verdict.first() == "SCHEMA_VIOLATION at /spec/x"


def test_odd_codes_and_pointers_are_made_safe(fake_gatewayd: Callable[[str], Path]) -> None:
    body = (
        'print(json.dumps({"valid": False, "errors": [{"code": "bad code\\n", "pointer": "/a\\u0007b/" + "x" * 400, "message": "m"}]})); sys.exit(1)'
    )
    verdict = run(Validator(str(fake_gatewayd(body))).check(b"{}"))
    item = verdict.findings[0]
    assert item.code == "UNKNOWN" and "\x07" not in item.pointer and len(item.pointer) == 256


@pytest.mark.parametrize(
    "body",
    [
        "sys.exit(2)",
        "print('not json')",
        "print(json.dumps([1]))",
        "print(json.dumps({'valid': False})); sys.exit(1)",
        "print(json.dumps({'valid': False, 'errors': [{'code': 1}]})); sys.exit(1)",
        "print(json.dumps({'valid': False, 'errors': []})); sys.exit(1)",
        "print(json.dumps({'valid': True})); sys.exit(1)",
        "print(json.dumps({'valid': False, 'errors': [{'code': 'X', 'pointer': ''}]}))",
    ],
)
def test_an_unusable_answer_is_a_failure_and_makes_the_runner_not_runnable(fake_gatewayd: Callable[[str], Path], body: str) -> None:
    runner = Validator(str(fake_gatewayd(body)))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "failed" and not runner.runnable


def test_a_run_that_does_not_finish_in_time_is_killed(fake_gatewayd: Callable[[str], Path]) -> None:
    runner = Validator(str(fake_gatewayd("time.sleep(30)")), timeout=0.3)
    started = time.monotonic()
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "timeout" and time.monotonic() - started < 25  # not the 30 s the program sleeps


def test_a_program_that_keeps_hanging_stops_being_runnable_and_a_good_run_restores_it(fake_gatewayd: Callable[[str], Path]) -> None:
    body = """
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
if open(config, "rb").read() == b"slow":
    time.sleep(30)
print(json.dumps({"valid": True}))
"""
    runner = Validator(str(fake_gatewayd(body)), timeout=0.3)
    for attempt in (1, 2, 3):
        assert runner.runnable, attempt
        with pytest.raises(CheckFailure) as caught:
            run(runner.check(b"slow"))
        assert caught.value.kind == "timeout"
    assert not runner.runnable, "three timeouts in a row"
    runner._timeout = 20  # the 0.3 s was only to reach the timeouts; a good run on a busy machine needs time to start
    assert run(runner.check(b"{}")).valid and runner.runnable


def test_output_over_the_cap_is_a_failure(fake_gatewayd: Callable[[str], Path]) -> None:
    runner = Validator(str(fake_gatewayd("sys.stdout.write('x' * 5000)")), output_cap=1000)
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "output_too_large"


def test_a_missing_binary_is_unavailable_and_a_later_good_run_recovers(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    runner = Validator(str(tmp_path / "absent"))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "unavailable" and not runner.runnable
    with pytest.raises(CheckFailure):
        run(runner.version())
    good = Validator(str(fake_gatewayd("print(json.dumps({'valid': True}))")))
    good.last_failure = "unavailable"
    assert run(good.check(b"{}")).valid and good.runnable


def test_a_version_line_that_is_not_a_version_fails_the_self_check(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    script = tmp_path / "odd"
    script.write_text("#!/bin/sh\necho 'hello world'\n")
    script.chmod(0o755)
    runner = Validator(str(script))
    with pytest.raises(CheckFailure) as caught:
        run(runner.version())
    assert caught.value.kind == "failed" and not runner.runnable


def test_one_slow_version_answer_does_not_break_the_runner_and_three_in_a_row_do(tmp_path: Path) -> None:
    slow = tmp_path / "slow"
    script = tmp_path / "slow-version"
    script.write_text(
        f"#!{sys.executable}\nimport json, os, sys, time\n"
        f"if sys.argv[1:] == ['--version']:\n    if os.path.exists({str(slow)!r}):\n        time.sleep(30)\n    print('gatewayd fake')\n    sys.exit(0)\n"
        "print(json.dumps({'valid': True}))\n"
    )
    script.chmod(0o755)
    runner = Validator(str(script))

    def version(hang: bool) -> None:
        if hang:
            slow.touch()
            runner._timeout = 0.3
            with pytest.raises(CheckFailure) as caught:
                run(runner.version())
            assert caught.value.kind == "timeout"
            slow.unlink()
        else:
            runner._timeout = 20  # a good answer on a busy machine needs time to start
            assert run(runner.version()) == "gatewayd fake"

    version(hang=True)
    assert runner.runnable, "one slow answer is not a broken program"
    version(hang=True)
    version(hang=False)  # a good answer starts the count again
    version(hang=True)
    version(hang=True)
    assert runner.runnable
    version(hang=True)
    assert not runner.runnable, "three slow answers in a row"
    version(hang=False)
    assert runner.runnable and runner.last_failure is None


def test_at_most_four_checks_run_at_once_and_a_fifth_waits_then_gives_up(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    marks = tmp_path / "marks"
    marks.mkdir()
    body = f"""
open(os.path.join({str(marks)!r}, str(os.getpid())), "w").close()
time.sleep(1.0)
print(json.dumps({{"valid": True}}))
"""
    runner = Validator(str(fake_gatewayd(body)), timeout=30, slot_wait=0.2)

    async def scenario() -> list[Any]:
        tasks = [asyncio.ensure_future(runner.check(b"{}")) for _ in range(5)]
        return await asyncio.gather(*tasks, return_exceptions=True)

    results = run(scenario())
    busy = [r for r in results if isinstance(r, CheckFailure) and r.kind == "busy"]
    done = [r for r in results if not isinstance(r, BaseException)]
    assert len(busy) == 1 and len(done) == 4 and len(list(marks.iterdir())) == 4
    assert runner.runnable  # a busy answer says nothing about the program


def gone(pid: int, wait: float = 15.0) -> bool:
    """True once no process has this pid (a killed child may take a moment to be reaped by init)."""
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


SWITCH = """
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
mode = open(config, "rb").read()
if mode == b"slow":
    time.sleep(30)
if mode == b"garbage":
    print("not json")
    sys.exit(0)
print(json.dumps({"valid": True}))
"""


def test_a_failed_run_followed_by_a_timeout_does_not_make_the_runner_runnable(fake_gatewayd: Callable[[str], Path]) -> None:
    runner = Validator(str(fake_gatewayd(SWITCH)), timeout=20)
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"garbage"))
    assert caught.value.kind == "failed" and not runner.runnable
    runner._timeout = 0.3
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"slow"))
    assert caught.value.kind == "timeout" and not runner.runnable
    runner._timeout = 20
    assert run(runner.check(b"{}")).valid and runner.runnable


def test_an_unavailable_program_followed_by_a_timeout_stays_not_runnable(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    runner = Validator(str(tmp_path / "absent"), timeout=0.3)
    with pytest.raises(CheckFailure):
        run(runner.check(b"{}"))
    assert not runner.runnable
    runner._binary = str(fake_gatewayd(SWITCH))  # the program appears, but hangs
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"slow"))
    assert caught.value.kind == "timeout" and not runner.runnable
    runner._timeout = 20
    assert run(runner.check(b"{}")).valid and runner.runnable


def test_a_good_version_does_not_restore_a_runner_whose_last_check_failed(fake_gatewayd: Callable[[str], Path]) -> None:
    runner = Validator(str(fake_gatewayd(SWITCH)))
    with pytest.raises(CheckFailure):
        run(runner.check(b"garbage"))
    assert run(runner.version()) == "gatewayd fake"
    assert not runner.runnable and runner.last_failure == "failed"
    assert run(runner.check(b"{}")).valid and runner.runnable


def test_a_good_version_restores_a_failure_that_the_version_check_found(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    runner = Validator(str(tmp_path / "absent"))
    with pytest.raises(CheckFailure):
        run(runner.version())
    assert not runner.runnable
    runner._binary = str(fake_gatewayd(SWITCH))
    assert run(runner.version()) == "gatewayd fake" and runner.runnable and runner.last_failure is None


def test_a_temp_dir_that_cannot_be_made_is_unavailable(fake_gatewayd: Callable[[str], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    runner = Validator(str(fake_gatewayd(SWITCH)))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "unavailable" and not runner.runnable


def test_a_file_that_cannot_be_written_is_unavailable_and_the_temp_dir_is_removed(
    fake_gatewayd: Callable[[str], Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "tmp-root"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    real_open = os.open

    def refuse(path: Any, flags: int, mode: int = 0o777, **kw: Any) -> int:
        if str(path).endswith("config.json"):
            raise OSError(28, "no space left")
        return real_open(path, flags, mode, **kw)

    monkeypatch.setattr("gateway_controller.validate.os.open", refuse)
    runner = Validator(str(fake_gatewayd(SWITCH)))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "unavailable" and not runner.runnable and list(root.iterdir()) == []


def test_output_nested_too_deeply_is_a_failure(fake_gatewayd: Callable[[str], Path]) -> None:
    runner = Validator(str(fake_gatewayd("sys.stdout.write('[' * 400000)")))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "failed" and not runner.runnable


def test_a_document_over_the_cap_is_refused_before_anything_runs(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    runner = Validator(str(fake_gatewayd(f"open({str(marker)!r}, 'w').close()\nprint(json.dumps({{'valid': True}}))")))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"x" * (MAX_DOCUMENT_BYTES + 1)))
    assert caught.value.kind == "failed" and not marker.exists() and runner.runnable
    assert run(runner.check(b"x" * MAX_DOCUMENT_BYTES)).valid and marker.exists()


@pytest.mark.parametrize("cap", [None, 1000])
def test_after_a_failure_the_child_is_dead_and_the_temp_dir_is_gone(fake_gatewayd: Callable[[str], Path], tmp_path: Path, cap: int | None) -> None:
    record = tmp_path / "record.json"
    flood = "sys.stdout.write('x' * 5000)\nsys.stdout.flush()\n" if cap else ""
    body = f"""
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
json.dump({{"pid": os.getpid(), "config": config}}, open({str(record)!r}, "w"))
{flood}time.sleep(30)
"""
    # The program must have started (and written its record) before the timeout falls, so the timeout is not short;
    # the flood case ends at once on the cap whatever the timeout is.
    runner = Validator(str(fake_gatewayd(body)), timeout=10 if cap else 4, **({"output_cap": cap} if cap else {}))
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == ("output_too_large" if cap else "timeout")
    seen = json.loads(record.read_text())
    assert gone(seen["pid"]) and not Path(seen["config"]).parent.exists()


def test_a_timeout_kills_what_the_program_started_too(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    record = tmp_path / "grandchild"
    body = f"""
import subprocess
child = subprocess.Popen(["sleep", "30"])
open({str(record)!r}, "w").write(str(child.pid))
time.sleep(30)
"""
    runner = Validator(str(fake_gatewayd(body)), timeout=4)  # long enough for the program to start and record its child
    started = time.monotonic()
    with pytest.raises(CheckFailure) as caught:
        run(runner.check(b"{}"))
    assert caught.value.kind == "timeout" and time.monotonic() - started < 4 + 20  # not the 30 s the child sleeps
    assert gone(int(record.read_text()))
