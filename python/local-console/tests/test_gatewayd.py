from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import EXAMPLE_CONFIG

from zaaf_console.gatewayd import ExplainInput, GatewaydError, GatewaydRunner


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def example() -> dict:
    return json.loads(EXAMPLE_CONFIG.read_text())


ECHO_REQUEST = ExplainInput(host="api.localhost", method="GET", path="/api/orders", headers=[])


# --- real gatewayd ---------------------------------------------------------------------------


def test_check_valid_example(gatewayd_bin: Path, example: dict) -> None:
    result = run(GatewaydRunner(gatewayd_bin).check(example))
    assert result.exit_code == 0
    assert result.payload["valid"] is True


def test_check_reports_rust_errors_with_pointers(gatewayd_bin: Path, example: dict) -> None:
    example["spec"]["routes"][0]["matches"][0]["path"]["value"] = "/api?x"
    result = run(GatewaydRunner(gatewayd_bin).check(example))
    assert result.exit_code == 1
    assert result.payload["valid"] is False
    assert {"code": "INVALID_MATCH", "pointer": "/spec/routes/0/matches/0/path/value"}.items() <= result.payload[
        "errors"
    ][0].items()


def test_check_reports_a_protected_filter_header_at_its_pointer(gatewayd_bin: Path, example: dict) -> None:
    """E1b: the Rust pointer into `filters` is what the console shows on the table row."""
    example["spec"]["routes"][0]["filters"] = [
        {"type": "request_header_modifier", "set": [{"name": "host", "value": "evil.example"}]}
    ]
    result = run(GatewaydRunner(gatewayd_bin).check(example))
    assert result.exit_code == 1
    assert result.payload["errors"][0]["pointer"] == "/spec/routes/0/filters/0/set/0/name"
    assert "managed by the gateway" in result.payload["errors"][0]["message"]


def test_explain_matches_the_example_route(gatewayd_bin: Path, example: dict) -> None:
    result = run(GatewaydRunner(gatewayd_bin).explain(example, ECHO_REQUEST))
    assert result.exit_code == 0
    assert result.payload["matched"] is True
    assert result.payload["route_id"] == "echo-route"
    assert result.payload["evaluation_scope"] == "static-routing-only"


def test_explain_values_that_look_like_flags_stay_values(gatewayd_bin: Path, example: dict) -> None:
    request = ExplainInput(host="--config=/etc/passwd", method="GET", path="/api", headers=[("X-A", "--listener=x")])
    result = run(GatewaydRunner(gatewayd_bin).explain(example, request))
    # Read as data: the example config is still the one used, and nothing matches that host.
    assert result.exit_code == 0
    assert result.payload["matched"] is False


def test_explain_unknown_listener_is_exit_2(gatewayd_bin: Path, example: dict) -> None:
    request = ExplainInput(host="api.localhost", method="GET", path="/api", headers=[], listener="nope")
    result = run(GatewaydRunner(gatewayd_bin).explain(example, request))
    assert result.exit_code == 2
    assert result.payload["errors"][0]["code"] == "UNKNOWN_LISTENER"


# --- fake gatewayd: argv, files, limits ----------------------------------------------------------


def test_argv_file_modes_and_cleanup(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    record = tmp_path / "record.json"
    fake = fake_gatewayd(
        f"""
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
json.dump({{
    "argv": sys.argv[1:],
    "config": config,
    "file_mode": oct(os.stat(config).st_mode & 0o777),
    "dir_mode": oct(os.stat(os.path.dirname(config)).st_mode & 0o777),
}}, open({str(record)!r}, "w"))
print(json.dumps({{"valid": True}}))
"""
    )
    request = ExplainInput(host="h", method="GET", path="/p", headers=[("A", "b c")], listener="http")
    result = run(GatewaydRunner(fake).explain({"x": 1}, request))
    assert result.exit_code == 0
    seen = json.loads(record.read_text())
    assert seen["argv"] == [
        "explain",
        f"--config={seen['config']}",
        "--output=json",
        "--host=h",
        "--method=GET",
        "--path=/p",
        "--header=A: b c",
        "--listener=http",
    ]
    assert seen["file_mode"] == "0o600"
    assert seen["dir_mode"] == "0o700"
    assert not Path(seen["config"]).exists()
    assert not Path(seen["config"]).parent.exists()


def test_timeout_kills_the_process(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    fake = fake_gatewayd(f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)")
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake, timeout=2.0).check({}))
    assert error.value.kind == "timeout"
    # Under load the child can be killed before its first line ran (no file, or one created but still empty):
    # then there is nothing left to check.
    pid = pid_file.read_text() if pid_file.exists() else ""
    if pid:
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid), 0)


def test_oversized_output_is_refused(fake_gatewayd: Callable[[str], Path]) -> None:
    fake = fake_gatewayd("sys.stdout.write('x' * (2 * 1024 * 1024))")
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake).check({}))
    assert error.value.kind == "output_too_large"


def test_oversized_stderr_is_refused(fake_gatewayd: Callable[[str], Path]) -> None:
    fake = fake_gatewayd("sys.stderr.write('x' * (2 * 1024 * 1024))\nprint('{}')")
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake).check({}))
    assert error.value.kind == "output_too_large"


@pytest.mark.parametrize(
    "body",
    [
        "os.kill(os.getpid(), 9)",  # crash
        "print(json.dumps({'valid': False, 'errors': []}))\nsys.exit(3)",  # I/O failure
        "print('not json')",  # garbage
        "print('[1]')",  # not an object
    ],
)
def test_failures_are_reported_without_details(fake_gatewayd: Callable[[str], Path], body: str) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(fake_gatewayd(body)).check({}))
    assert error.value.kind == "failed"


def test_missing_binary_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(GatewaydError) as error:
        run(GatewaydRunner(tmp_path / "missing").check({}))
    assert error.value.kind == "unavailable"


def test_config_is_compact_utf8_and_not_escaped(fake_gatewayd: Callable[[str], Path], tmp_path: Path) -> None:
    record = tmp_path / "config.bin"
    fake = fake_gatewayd(
        f"""
config = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--config="))
open({str(record)!r}, "wb").write(open(config, "rb").read())
print(json.dumps({{"valid": True}}))
"""
    )
    run(GatewaydRunner(fake).check({"a": [1, 2], "name": "caf\u00e9 \u2603"}))
    assert record.read_bytes() == '{"a":[1,2],"name":"café ☃"}'.encode()


def test_non_finite_numbers_are_never_written(fake_gatewayd: Callable[[str], Path]) -> None:
    with pytest.raises(ValueError):
        run(GatewaydRunner(fake_gatewayd('print("{}")')).check({"x": float("nan")}))


def test_check_bytes_validates_exactly_the_given_bytes(gatewayd_bin: Path) -> None:
    from zaaf_console.apply_file import serialise

    document = json.loads(EXAMPLE_CONFIG.read_text())
    result = run(GatewaydRunner(gatewayd_bin).check_bytes(serialise(document)))
    assert result.exit_code == 0 and result.payload["valid"] is True
    broken = run(GatewaydRunner(gatewayd_bin).check_bytes(b'{"apiVersion": 1}\n'))
    assert broken.exit_code == 1 and broken.payload["errors"]
