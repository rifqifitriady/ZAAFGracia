from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import EXAMPLE_CONFIG, FAST_HASHER, NEW_PASSWORD

from zaaf_console.auth_store import AuthStore
from zaaf_console.cli import main


def test_non_loopback_host_is_refused(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    code = main(["--config", str(EXAMPLE_CONFIG), "--gatewayd", str(gatewayd_bin), "--host", "0.0.0.0", "--state-dir", str(tmp_path)])
    assert code == 2
    assert "--host must be 127.0.0.1" in capsys.readouterr().err


def test_missing_gatewayd_is_refused(tmp_path: Path, capsys) -> None:
    code = main(["--config", str(EXAMPLE_CONFIG), "--gatewayd", str(tmp_path / "nope"), "--state-dir", str(tmp_path)])
    assert code == 2
    assert "gatewayd not found" in capsys.readouterr().err


def test_unusable_config_is_exit_1(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    config = tmp_path / "bad.json"
    config.write_text("[]")
    code = main(["--config", str(config), "--gatewayd", str(gatewayd_bin), "--state-dir", str(tmp_path / "s")])
    assert code == 1
    assert "must contain a JSON object" in capsys.readouterr().err


def test_missing_config_is_exit_3(gatewayd_bin: Path, tmp_path: Path) -> None:
    code = main(["--config", str(tmp_path / "missing.json"), "--gatewayd", str(gatewayd_bin), "--state-dir", str(tmp_path)])
    assert code == 3


def test_reset_password_command(tmp_path: Path, capsys) -> None:
    store = AuthStore.open(tmp_path, FAST_HASHER)
    store.change_password("admin123", NEW_PASSWORD)
    assert main(["reset-password", "--state-dir", str(tmp_path)]) == 0
    assert "reset to the default" in capsys.readouterr().out
    assert store.user().must_change_password is True
    assert store.verify("admin", "admin123") is not None
    assert stat.S_IMODE((tmp_path / "auth.json").stat().st_mode) == 0o600


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_serves_on_loopback_with_private_state(gatewayd_bin: Path, tmp_path: Path) -> None:
    port = _free_port()
    state = tmp_path / "state"
    log = (tmp_path / "server.log").open("wb")
    process = subprocess.Popen(
        [sys.executable, "-m", "zaaf_console", "--config", str(EXAMPLE_CONFIG), "--gatewayd", str(gatewayd_bin),
         "--state-dir", str(state), "--port", str(port), "--static-dir", str(tmp_path / "no-dist")],
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/auth/session", timeout=1)
                pytest.fail("expected 401")
            except urllib.error.HTTPError as error:
                with error:
                    assert error.code == 401
                    assert json.loads(error.read())["code"] == "unauthenticated"
                break
            except urllib.error.URLError:
                if time.monotonic() > deadline or process.poll() is not None:
                    pytest.fail("zaaf-console did not start:\n" + (tmp_path / "server.log").read_text())
                time.sleep(0.2)
        assert stat.S_IMODE(state.stat().st_mode) == 0o700
        for name in ("auth.json", "draft.json"):
            assert stat.S_IMODE((state / name).stat().st_mode) == 0o600
        with pytest.raises(urllib.error.URLError):  # bound to 127.0.0.1 only, not ::1
            urllib.request.urlopen(f"http://[::1]:{port}/api/auth/session", timeout=1)
    finally:
        process.terminate()
        process.wait(timeout=10)
        log.close()


def test_corrupt_draft_is_exit_1_with_a_safe_message(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "draft.json").write_text('{"secret-marker": ')
    code = main(["--config", str(EXAMPLE_CONFIG), "--gatewayd", str(gatewayd_bin), "--state-dir", str(state)])
    err = capsys.readouterr().err
    assert code == 1
    assert "draft.json is not valid JSON" in err
    assert "secret-marker" not in err


def test_unreadable_draft_is_exit_3(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "draft.json").mkdir()  # exists, but reading it fails with an OSError
    code = main(["--config", str(EXAMPLE_CONFIG), "--gatewayd", str(gatewayd_bin), "--state-dir", str(state)])
    assert code == 3
    assert "draft.json cannot be read" in capsys.readouterr().err


def test_bad_port_is_refused(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    code = main(["--config", str(EXAMPLE_CONFIG), "--gatewayd", str(gatewayd_bin), "--state-dir", str(tmp_path), "--port", "0"])
    assert code == 2
    assert "--port must be between 1 and 65535" in capsys.readouterr().err


def test_help_lists_the_admin_socket(capsys) -> None:
    with pytest.raises(SystemExit):
        main(["--help"])
    assert "--admin-socket" in capsys.readouterr().out


def test_a_second_console_in_apply_mode_on_the_same_state_dir_is_exit_3(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    from zaaf_console.app import Settings, create_app
    from zaaf_console.drafts import load_base

    live = tmp_path / "gateway.json"
    live.write_bytes(EXAMPLE_CONFIG.read_bytes())
    state = tmp_path / "state"
    socket_path = tmp_path / "absent.sock"
    first = create_app(
        Settings(config_path=live, base=load_base(live), gatewayd=gatewayd_bin, state_dir=state, port=8090,
                 static_dir=None, admin_socket=socket_path),
        hasher=FAST_HASHER,
    )
    try:
        code = main(["--config", str(live), "--gatewayd", str(gatewayd_bin), "--state-dir", str(state),
                     "--admin-socket", str(socket_path)])
    finally:
        first.state.services.apply.applier.close()
    assert code == 3
    assert "Another zaaf-console is using this state directory" in capsys.readouterr().err


def test_apply_mode_needs_a_regular_config_file(gatewayd_bin: Path, tmp_path: Path, capsys) -> None:
    fifo = tmp_path / "config.fifo"
    os.mkfifo(fifo)
    code = main(["--config", str(fifo), "--gatewayd", str(gatewayd_bin), "--state-dir", str(tmp_path / "s"),
                 "--admin-socket", str(tmp_path / "admin.sock")])
    assert code == 2
    assert "--config must be a regular file" in capsys.readouterr().err


def test_an_unexpected_startup_value_error_is_exit_3_with_a_message(gatewayd_bin: Path, tmp_path: Path, capsys,
                                                                    monkeypatch) -> None:
    """U3a final review I1 backstop: a damaged state file never ends in a traceback."""
    import zaaf_console.app as app_module

    def broken(*_args, **_kwargs):
        raise ValueError("Expecting value: line 3 column 1 (char 512)")

    monkeypatch.setattr(app_module, "create_app", broken)
    live = tmp_path / "gateway.json"
    live.write_bytes(EXAMPLE_CONFIG.read_bytes())
    code = main(["--config", str(live), "--gatewayd", str(gatewayd_bin), "--state-dir", str(tmp_path / "state"),
                 "--admin-socket", str(tmp_path / "admin.sock")])
    assert code == 3
    err = capsys.readouterr().err
    assert "a file in the state directory could not be read" in err and "char 512" not in err
