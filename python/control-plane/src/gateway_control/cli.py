"""`gateway-control serve --config FILE`, `gateway-control migrate --config FILE [--check]` and
`gateway-control distributor --config FILE` (C2), and `gateway-control rewrap-secrets --config FILE [--dry-run]` (E2a).

Exit codes mirror gatewayd: 0 ok, 1 `--check` found pending migrations, 2 invalid config or
arguments, 3 database unreachable within 10 s, any other database error, a changed or unknown
migration, a schema that is not at the latest migration (serve, distributor) or an address that
cannot be bound (distributor). `serve` and `distributor` never migrate by themselves.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import psycopg

from gateway_control import harden
from gateway_control.logs import library_logs_as_json, log
from gateway_control.secret_keys import FileKeyWrap
from gateway_control.secret_rewrap import rewrap_all
from gateway_control.settings import ConfigError, Settings, check_distributor_files, load_keks, load_settings
from gateway_control.store.migrate import MigrationError, load_migrations, migrate, pending

EXIT_OK, EXIT_PENDING, EXIT_USAGE, EXIT_UNAVAILABLE = 0, 1, 2, 3
CONNECT_TIMEOUT_SECONDS = 10


def _error(message: str) -> None:
    print(f"gateway-control: error: {message}", file=sys.stderr)


def _database_error(error: psycopg.Error) -> None:
    """Any other database error (a failed statement, missing privileges): the class name and
    SQLSTATE only. The server's message text is never printed, so no part of the DSN can leak."""
    sqlstate = f" (SQLSTATE {error.sqlstate})" if error.sqlstate else ""
    _error(f"database_error: {type(error).__name__}{sqlstate}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gateway-control", description="ZAAF Gracia control plane")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="serve the admin API")
    serve.add_argument("--config", required=True, type=Path)
    migrate_cmd = commands.add_parser("migrate", help="apply pending database migrations")
    migrate_cmd.add_argument("--config", required=True, type=Path)
    migrate_cmd.add_argument("--check", action="store_true", help="exit 1 if migrations are pending; change nothing")
    distributor = commands.add_parser("distributor", help="distribute snapshots to managed nodes over mTLS gRPC")
    distributor.add_argument("--config", required=True, type=Path)
    rewrap = commands.add_parser("rewrap-secrets", help="wrap the data keys of stored secrets and verifier keys again under the active key-encryption key")
    rewrap.add_argument("--config", required=True, type=Path)
    rewrap.add_argument("--dry-run", action="store_true", help="count what would change; change nothing")
    return parser


def _connect(settings: Settings) -> psycopg.Connection:
    return psycopg.connect(settings.dsn, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS)


def run_migrate(settings: Settings, *, check: bool) -> int:
    try:
        migrations = load_migrations()
        with _connect(settings) as conn:
            if check:
                waiting = pending(conn, migrations)
                if waiting:
                    print(f"pending migrations: {', '.join(f'{m.version:04d}' for m in waiting)}")
                    return EXIT_PENDING
                print("schema is up to date")
                return EXIT_OK
            applied = migrate(conn, migrations)
    except MigrationError as error:
        _error(f"{error.code}: {error}")
        return EXIT_UNAVAILABLE
    except psycopg.OperationalError:
        _error("database_unavailable: cannot connect to the database")
        return EXIT_UNAVAILABLE
    except psycopg.Error as error:
        _database_error(error)
        return EXIT_UNAVAILABLE
    print(f"applied migrations: {', '.join(f'{v:04d}' for v in applied)}" if applied else "schema is up to date")
    return EXIT_OK


def check_schema(settings: Settings) -> int:
    try:
        with _connect(settings) as conn:
            waiting = pending(conn, load_migrations())
    except MigrationError as error:
        _error(f"{error.code}: {error}")
        return EXIT_UNAVAILABLE
    except psycopg.OperationalError:
        _error("database_unavailable: cannot connect to the database")
        return EXIT_UNAVAILABLE
    except psycopg.Error as error:
        _database_error(error)
        return EXIT_UNAVAILABLE
    if waiting:
        _error("schema_outdated: run `gateway-control migrate` first")
        return EXIT_UNAVAILABLE
    return EXIT_OK


def check_secrets(settings: Settings) -> int:
    """Exit 2 when the `secrets` section names an unusable key file (checked by `serve` and `distributor`
    only: `migrate` never reads a key)."""
    if settings.secrets is None:
        return EXIT_OK
    try:
        load_keks(settings.secrets)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    return EXIT_OK


def run_serve(settings: Settings) -> int:
    import uvicorn

    from gateway_control.app import create_app

    if (status := check_secrets(settings)) != EXIT_OK:
        return status
    status = check_schema(settings)
    if status != EXIT_OK:
        return status
    # log_config=None: uvicorn installs no plain-text handlers, so its records go through
    # library_logs_as_json() like every library's. access_log=False: the app's `request` event is
    # the only request log (spec §9).
    with library_logs_as_json():
        uvicorn.run(
            create_app(settings),
            host=settings.host,
            port=settings.port,
            ssl_certfile=str(settings.tls_cert_file) if settings.tls_cert_file else None,
            ssl_keyfile=str(settings.tls_key_file) if settings.tls_key_file else None,
            log_config=None,
            access_log=False,
            server_header=False,
            proxy_headers=False,
            lifespan="on",
        )
    return EXIT_OK


def run_distributor(settings: Settings) -> int:
    """Exit 2 without a `distributor` section or when its files are unusable (checked here only:
    `serve` and `migrate` ignore the section's files), 3 when the database is unreachable, the schema is
    behind or the listen or health address cannot be bound; 0 after SIGTERM or SIGINT.

    stderr carries JSON lines only: library `logging` records go through `log()`, and gRPC's own
    C-core log (plain text, e.g. every failed client handshake) is off unless GRPC_VERBOSITY is set.
    """
    if settings.distributor is None:
        _error("distributor: the config file has no distributor section")
        return EXIT_USAGE
    try:
        check_distributor_files(settings.distributor)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    if (status := check_secrets(settings)) != EXIT_OK:
        return status
    status = check_schema(settings)
    if status != EXIT_OK:
        return status
    os.environ.setdefault("GRPC_VERBOSITY", "NONE")  # read when grpc is first imported, just below
    from gateway_control.distributor.server import ListenUnavailable, serve
    from gateway_control.problems import Problem
    from gateway_control.store.pool import DatabaseUnavailable

    try:
        with library_logs_as_json():
            asyncio.run(serve(settings))
    except DatabaseUnavailable:
        _error("database_unavailable: cannot connect to the database")
        return EXIT_UNAVAILABLE
    except Problem as problem:  # database_unavailable or database_timeout after connecting
        _error(f"{problem.code}: the database failed during startup")
        return EXIT_UNAVAILABLE
    except ListenUnavailable as error:
        _error(f"listen_unavailable: cannot bind {error}")
        return EXIT_UNAVAILABLE
    return EXIT_OK


def run_rewrap(settings: Settings, *, dry_run: bool) -> int:
    """Exit 2 without a `secrets` section or with an unusable key file, the database exit codes of the
    other commands, and 1 when some version could not be moved (a key it names is not configured).

    A running `serve` or `distributor` keeps the keys it started with and its cached ciphertext, so it
    needs no change while the old key is still listed; both are restarted after the old key is removed
    from the config (the output says so), because a process that has no old key cannot open a cached
    value that is still wrapped under it."""
    if settings.secrets is None:
        _error("secrets: the config file has no secrets section")
        return EXIT_USAGE
    try:
        keks = load_keks(settings.secrets)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    status = check_schema(settings)
    if status != EXIT_OK:
        return status
    try:
        with _connect(settings) as conn:
            result = rewrap_all(conn, FileKeyWrap(keks, settings.secrets.active), dry_run=dry_run)
    except psycopg.OperationalError:
        _error("database_unavailable: cannot connect to the database")
        return EXIT_UNAVAILABLE
    except psycopg.Error as error:
        _database_error(error)
        return EXIT_UNAVAILABLE
    print(f"already under the active key: {result.current}")
    print(f"{'would rewrap' if dry_run else 'rewrapped'}: {result.rewrapped}")
    print(f"failed: {result.failed}")
    if result.failed_keys:
        print(f"key ids that failed: {', '.join(sorted(result.failed_keys))}")
    if result.rewrapped and not dry_run:
        print("restart gateway-control serve and gateway-control distributor after the old key is removed from the config")
    return EXIT_OK if result.failed == 0 else EXIT_PENDING


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exit_:
        return EXIT_OK if exit_.code == 0 else EXIT_USAGE
    try:
        settings = load_settings(args.config)
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    if args.command in ("serve", "distributor", "rewrap-secrets") and not harden.clear_dumpable():
        log("dumpable_not_cleared", level="warn")
    if args.command == "migrate":
        return run_migrate(settings, check=args.check)
    if args.command == "distributor":
        return run_distributor(settings)
    if args.command == "rewrap-secrets":
        return run_rewrap(settings, dry_run=args.dry_run)
    return run_serve(settings)


if __name__ == "__main__":
    sys.exit(main())
