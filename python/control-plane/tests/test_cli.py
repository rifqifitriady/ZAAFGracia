"""`gateway-control migrate` and `serve` (spec §2): exit codes 0 to 3, and serve never migrating."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import FakeIssuer, execute, rows, write_config
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from gateway_control import cli
from gateway_control.store.migrate import load_migrations, migrate


@pytest.fixture
def config_for(tmp_path: Path, issuer: FakeIssuer, gatewayd_bin: Path) -> Any:
    def make(dsn: str, **overrides: Any) -> str:
        return str(write_config(tmp_path, dsn=dsn, issuer=issuer, gatewayd=gatewayd_bin, **overrides))

    return make


def test_migrate_then_check(empty_database: str, config_for: Any, capsys: pytest.CaptureFixture[str]) -> None:
    config = config_for(empty_database)
    assert cli.main(["migrate", "--config", config, "--check"]) == 1
    assert "pending migrations: 0001, 0002, 0003, 0004" in capsys.readouterr().out
    assert cli.main(["migrate", "--config", config]) == 0
    assert "applied migrations: 0001, 0002, 0003, 0004" in capsys.readouterr().out
    assert cli.main(["migrate", "--config", config]) == 0
    assert "schema is up to date" in capsys.readouterr().out
    assert cli.main(["migrate", "--config", config, "--check"]) == 0


def test_serve_refuses_a_schema_that_is_behind_and_never_migrates(
    empty_database: str, config_for: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
    assert cli.main(["serve", "--config", config_for(empty_database)]) == 3
    assert "schema_outdated" in capsys.readouterr().err
    assert rows(empty_database, "SELECT to_regclass('schema_migrations')") == [(None,)]


def test_serve_and_the_distributor_need_the_latest_schema(
    empty_database: str, config_for: Any, distributor_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """C3 spec §6: a database migrated to 0002 (C2) is behind until `migrate` applies the rest (0003, 0004)."""
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
    with psycopg.connect(empty_database, autocommit=True) as conn:
        assert migrate(conn, load_migrations()[:2]) == [1, 2]
    assert cli.main(["serve", "--config", config_for(empty_database)]) == 3
    assert cli.main(["distributor", "--config", config_for(empty_database, distributor=distributor_section)]) == 3
    assert capsys.readouterr().err.count("schema_outdated") == 2
    assert cli.main(["migrate", "--config", config_for(empty_database)]) == 0
    assert "applied migrations: 0003, 0004" in capsys.readouterr().out


def test_a_changed_migration_stops_migrate_and_serve(
    database: str, config_for: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
    execute(database, "UPDATE schema_migrations SET sha256 = repeat('0', 64)")
    config = config_for(database)
    assert cli.main(["migrate", "--config", config]) == 3
    assert cli.main(["serve", "--config", config]) == 3
    assert capsys.readouterr().err.count("migration_checksum_mismatch") == 2


def test_an_unreachable_database_is_exit_3(tmp_path: Path, config_for: Any, capsys: pytest.CaptureFixture[str]) -> None:
    dsn = f"host={tmp_path / 'no-server'} port=5432 dbname=x user=x password=dsn-secret-marker"
    config = config_for(dsn)
    assert cli.main(["migrate", "--config", config]) == 3
    assert cli.main(["serve", "--config", config]) == 3
    err = capsys.readouterr().err
    assert "database_unavailable" in err and "dsn-secret-marker" not in err


def test_config_errors_are_exit_2(tmp_path: Path, database: str, config_for: Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["serve", "--config", str(tmp_path / "missing.json")]) == 2
    open_bind = config_for(database, listen={"address": "0.0.0.0:8470"})
    assert cli.main(["serve", "--config", open_bind]) == 2
    assert "non-loopback address needs listen.tls_cert_file" in capsys.readouterr().err
    assert cli.main(["frobnicate"]) == 2
    assert cli.main([]) == 2


@pytest.mark.parametrize("command", [["serve"], ["migrate"], ["migrate", "--check"]])
def test_every_command_exits_2_on_a_bad_config_value_and_names_the_key(
    command: list[str], tmp_path: Path, database: str, config_for: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = {
        "unknown key": ({"surprise": 1}, "unknown key 'surprise'"),
        "bad listen": ({"listen": {"address": "127.0.0.1:99999"}}, "listen.address"),
        "bad algorithm": ({"oidc": {"issuer": "https://idp.example", "audience": "a", "role_claim": ["g"], "algorithms": ["HS256"]}}, "oidc.algorithms"),
    }
    for overrides, expected in bad.values():
        assert cli.main([*command, "--config", config_for(database, **overrides)]) == 2
        assert expected in capsys.readouterr().err
    notjson = tmp_path / "broken.json"
    notjson.write_text("{not json")
    assert cli.main([*command, "--config", str(notjson)]) == 2
    assert "config file is not valid JSON" in capsys.readouterr().err
    assert cli.main([*command]) == 2  # --config is required


def test_a_malformed_dsn_is_a_config_error_not_a_crash(config_for: Any, capsys: pytest.CaptureFixture[str]) -> None:
    config = config_for("this-is-not-a-dsn-secret-marker")
    assert cli.main(["migrate", "--config", config]) == 2
    assert cli.main(["serve", "--config", config]) == 2
    err = capsys.readouterr().err
    assert "database.dsn_file: is not a valid connection string" in err and "secret-marker" not in err


def test_help_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--help"]) == 0
    assert "{serve,migrate,distributor,rewrap-secrets}" in capsys.readouterr().out


def test_serve_starts_uvicorn_with_the_config(database: str, config_for: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **options: seen.update(app=app, **options))
    assert cli.main(["serve", "--config", config_for(database, listen={"address": "127.0.0.1:9471"})]) == 0
    assert (seen["host"], seen["port"], seen["access_log"], seen["ssl_certfile"]) == ("127.0.0.1", 9471, False, None)
    assert seen["log_config"] is None  # no plain-text uvicorn handlers: library_logs_as_json() owns them
    assert seen["app"].title == "ZAAF Gracia control plane"


def test_python_dash_m_runs_the_same_cli(tmp_path: Path) -> None:
    done = subprocess.run(
        [sys.executable, "-m", "gateway_control", "migrate", "--config", str(tmp_path / "missing.json")],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert done.returncode == 2
    assert "config file cannot be read" in done.stderr


# --- database errors that are not connection failures: exit 3, never 1, never a traceback --------


@pytest.fixture
def unprivileged_dsn(pg: Any, database: str) -> Iterator[str]:
    """A login role with no grant on any table of the migrated `database`."""
    role, password = "gc_noperm_" + uuid.uuid4().hex[:12], "role-secret-" + uuid.uuid4().hex[:8]
    with pg.admin() as conn:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
    try:
        yield make_conninfo(database, user=role, password=password)
    finally:
        with pg.admin() as conn:
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def _assert_database_error(err: str, error_class: str, *secrets: str) -> None:
    assert f"gateway-control: error: database_error: {error_class}" in err
    assert "Traceback" not in err
    for secret in secrets:
        assert secret not in err


def test_a_sql_error_during_migrate_is_exit_3_not_1(empty_database: str, config_for: Any, capsys: pytest.CaptureFixture[str]) -> None:
    execute(empty_database, "CREATE TABLE deployment_sets (id int)")
    config = config_for(empty_database)
    assert cli.main(["migrate", "--config", config]) == 3
    _assert_database_error(capsys.readouterr().err, "DuplicateTable", empty_database)
    assert rows(empty_database, "SELECT count(*) FROM schema_migrations") == [(0,)]


@pytest.mark.parametrize("command", [["migrate"], ["migrate", "--check"], ["serve"]])
def test_a_role_without_privileges_is_exit_3_not_1(
    command: list[str], unprivileged_dsn: str, config_for: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
    assert cli.main([*command, "--config", config_for(unprivileged_dsn)]) == 3
    captured = capsys.readouterr()
    parts = conninfo_to_dict(unprivileged_dsn)
    _assert_database_error(captured.err, "InsufficientPrivilege", str(parts["user"]), str(parts["password"]))
    assert "pending" not in captured.out


# --- the real `serve` in a subprocess: every output line is JSON, no DSN part ever appears ------


@pytest.fixture
def serve_role(pg: Any, database: str) -> Iterator[tuple[str, str]]:
    """(role, DSN) for a login role with DML rights on the migrated `database`."""
    role, password = "gc_serve_" + uuid.uuid4().hex[:12], "role-secret-" + uuid.uuid4().hex[:8]
    with pg.admin() as conn:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password)))
    try:
        execute(database, sql.SQL("GRANT ALL ON ALL TABLES IN SCHEMA public TO {0}; GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO {0}")
                .format(sql.Identifier(role)).as_string())
        yield role, make_conninfo(database, user=role, password=password)
    finally:
        with pg.admin() as conn:
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (role,))
        execute(database, sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)).as_string())
        with pg.admin() as conn:
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never an environment proxy


def _get(url: str, headers: dict[str, str] | None = None) -> int:
    try:
        with _DIRECT.open(urllib.request.Request(url, headers=headers or {}), timeout=15) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:
        error.close()
        return int(error.code)


def _wait_for(condition: Any, seconds: float, what: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {what}")


def test_real_serve_writes_only_json_lines_and_no_dsn_part(
    pg: Any, serve_role: tuple[str, str], tmp_path: Path, config_for: Any, token_for: Any
) -> None:
    role, dsn = serve_role
    parts = conninfo_to_dict(dsn)
    port = _free_port()
    config = config_for(dsn, listen={"address": f"127.0.0.1:{port}"})
    out_path, err_path = tmp_path / "serve.out", tmp_path / "serve.err"
    token = token_for("alice", "gc-admins")
    base = f"http://127.0.0.1:{port}"
    with out_path.open("wb") as out, err_path.open("wb") as err:
        server = subprocess.Popen(
            [sys.executable, "-m", "gateway_control", "serve", "--config", config], stdout=out, stderr=err, stdin=subprocess.DEVNULL
        )
    try:

        def live() -> bool:
            assert server.poll() is None, err_path.read_text()
            try:
                return _get(base + "/health/live") == 200
            except OSError:
                return False

        _wait_for(live, 30, "/health/live")
        assert _get(base + "/health/ready") == 200
        assert _get(base + "/api/v1/me", token) == 200
        # Take the database away from the running server: the pool reconnects and fails.
        with pg.admin() as conn:
            conn.execute(sql.SQL("ALTER ROLE {} NOLOGIN").format(sql.Identifier(role)))
            conn.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (role,))
        assert _get(base + "/health/ready") == 503
        assert _get(base + "/api/v1/me", token) == 503
        _wait_for(lambda: '"event":"database_connect_failed"' in err_path.read_text(), 30, "database_connect_failed")
        server.send_signal(signal.SIGTERM)
        # uvicorn shuts down gracefully, then re-raises the signal it captured (`server_stopped` below).
        assert server.wait(timeout=30) in (0, -signal.SIGTERM)
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=10)
    stdout, stderr = out_path.read_text(), err_path.read_text()
    records = [json.loads(line) for line in (stdout + stderr).splitlines()]  # every line is JSON
    assert all(isinstance(r, dict) and {"ts", "level", "event"} <= r.keys() for r in records)
    events = [r["event"] for r in records]
    for expected in ("server_started", "listening", "request", "database_connect_failed", "shutting_down", "server_stopped"):
        assert expected in events, (expected, events)
    statuses = sorted(r["status"] for r in records if r["event"] == "request")
    assert statuses == [200, 200, 200, 503, 503]
    forbidden = [str(parts["host"]), str(parts["user"]), str(parts["password"]), str(parts["dbname"]), f"port {parts['port']}",
                 ".s.PGSQL", token["Authorization"].split()[1], "Uvicorn", "Traceback", f"127.0.0.1:{port}"]
    for secret in forbidden:
        assert secret not in stdout + stderr, secret


# --- C2: distributor -----------------------------------------------------------------------------


def test_distributor_needs_its_section_and_a_current_schema(
    database: str, empty_database: str, config_for: Any, distributor_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
    assert cli.main(["distributor", "--config", config_for(database)]) == 2
    assert "no distributor section" in capsys.readouterr().err
    assert cli.main(["distributor", "--config", config_for(empty_database, distributor=distributor_section)]) == 3
    assert "schema_outdated" in capsys.readouterr().err


def test_serve_and_migrate_ignore_the_distributor_files(
    database: str, config_for: Any, distributor_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Spec §7.1: `serve` ignores the section. A key only the distributor uses, with a bad mode or
    unreadable by the serve account, must not stop the Admin API; the distributor itself exits 2."""
    Path(distributor_section["tls_key_file"]).chmod(0o640)
    config = config_for(database, distributor={**distributor_section, "client_ca_file": "/nonexistent/ca.pem"})
    seen: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **options: seen.update(app=app, **options))
    assert cli.main(["serve", "--config", config]) == 0
    assert seen["app"].title == "ZAAF Gracia control plane"
    assert cli.main(["migrate", "--check", "--config", config]) == 0
    capsys.readouterr()
    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
    assert cli.main(["distributor", "--config", config]) == 2
    assert "distributor.client_ca_file: must be a readable file" in capsys.readouterr().err
    assert cli.main(["distributor", "--config", config_for(database, distributor=distributor_section)]) == 2
    assert "distributor.tls_key_file: mode must be 0600 or 0400" in capsys.readouterr().err


def test_distributor_runs_until_sigterm(database: str, config_for: Any, distributor_section: dict[str, Any]) -> None:
    import signal
    import subprocess
    import sys
    import time

    config = config_for(database, distributor=distributor_section)
    process = subprocess.Popen([sys.executable, "-m", "gateway_control", "distributor", "--config", config], stderr=subprocess.PIPE, text=True)
    assert process.stderr is not None
    deadline = time.monotonic() + 20
    line = ""
    while '"event":"distributor_listening"' not in line:
        assert time.monotonic() < deadline and process.poll() is None
        line = process.stderr.readline()
    process.send_signal(signal.SIGTERM)
    assert process.wait(10) == 0
    process.stderr.close()


def test_distributor_exits_3_when_an_address_is_taken(
    database: str, config_for: Any, distributor_section: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    with socket.socket() as taken:
        taken.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)  # a second binder that also set it could share
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        address = f"127.0.0.1:{taken.getsockname()[1]}"
        grpc_taken = {**distributor_section, "listen": {"address": address}}
        assert cli.main(["distributor", "--config", config_for(database, distributor=grpc_taken)]) == 3
        assert "listen_unavailable: cannot bind distributor.listen.address" in capsys.readouterr().err
        health_taken = {**distributor_section, "health_address": address}
        assert cli.main(["distributor", "--config", config_for(database, distributor=health_taken)]) == 3
        assert "listen_unavailable: cannot bind distributor.health_address" in capsys.readouterr().err


def test_the_distributor_process_writes_json_lines_only(
    database: str, config_for: Any, distributor_section: dict[str, Any], test_ca: Any, tmp_path: Path
) -> None:
    from fake_node import FakeNode, hello
    from pki import TestCa

    config = config_for(database, distributor=distributor_section)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GRPC_")}
    process = subprocess.Popen(
        [sys.executable, "-m", "gateway_control", "distributor", "--config", config], stderr=subprocess.PIPE, text=True, env=env
    )
    assert process.stderr is not None
    try:
        deadline = time.monotonic() + 20
        lines: list[str] = []
        while '"event":"distributor_listening"' not in (lines[-1] if lines else ""):
            assert time.monotonic() < deadline and process.poll() is None
            lines.append(process.stderr.readline())
        port = json.loads(lines[-1])["port"]
        stranger = TestCa(tmp_path, name="untrusted CA").issue_client("stranger", ["zaaf://node/edge-1"])
        nameless = test_ca.issue_client(f"nameless-{os.getpid()}", [])
        for cert in (stranger, nameless):
            node = FakeNode(port, test_ca.ca_file, cert.cert_file, cert.key_file, hello("edge-1"))
            node.ended()
            node.close()
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 0
        lines += process.stderr.read().splitlines()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(10)
        process.stderr.close()
    events = [json.loads(line)["event"] for line in lines if line.strip()]
    assert "stream_refused" in events


@pytest.mark.parametrize(
    ("command", "runner", "clears"),
    [
        (["serve"], "run_serve", True),
        (["distributor"], "run_distributor", True),
        (["rewrap-secrets"], "run_rewrap", True),
        (["migrate"], "run_migrate", False),
    ],
    ids=["serve", "distributor", "rewrap-secrets", "migrate"],
)
def test_the_commands_that_hold_keys_clear_the_dumpable_flag_before_they_run(
    command: list[str], runner: str, clears: bool, database: str, config_for: Any, distributor_section: dict[str, Any],
    secrets_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    events: list[str] = []
    monkeypatch.setattr(cli.harden, "clear_dumpable", lambda: events.append("clear") or True)
    monkeypatch.setattr(cli, runner, lambda *args, **kwargs: events.append("run") or 0)
    config = config_for(database, secrets=secrets_section, distributor=distributor_section)
    assert cli.main([*command, "--config", config]) == 0
    assert events == (["clear", "run"] if clears else ["run"])
    assert "dumpable_not_cleared" not in capsys.readouterr().err


def test_a_refusal_to_clear_the_dumpable_flag_is_logged_and_the_command_still_runs(
    database: str, config_for: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.harden, "clear_dumpable", lambda: False)
    monkeypatch.setattr(cli, "run_serve", lambda *args, **kwargs: 0)
    assert cli.main(["serve", "--config", config_for(database)]) == 0
    events = [json.loads(line)["event"] for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    assert "dumpable_not_cleared" in events


def test_serve_and_the_distributor_exit_2_when_a_key_file_is_unusable(
    database: str, config_for: Any, distributor_section: dict[str, Any], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """E2a: a key-encryption key that cannot be used stops `serve` and `distributor` with exit 2, before any
    port is bound, and the message names the key id, never the path."""
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
    short = tmp_path / "short-kek-name.key"
    short.write_bytes(b"x" * 31)
    short.chmod(0o600)
    config = config_for(database, secrets={"keks": {"kek-a": str(short)}, "active": "kek-a"}, distributor=distributor_section)
    assert cli.main(["serve", "--config", config]) == 2
    assert cli.main(["distributor", "--config", config]) == 2
    err = capsys.readouterr().err
    assert err.count("secrets.keks.kek-a") == 2 and "short-kek-name" not in err
