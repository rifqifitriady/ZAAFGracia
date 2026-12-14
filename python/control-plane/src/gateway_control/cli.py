"""`gateway-control serve --config FILE` and `gateway-control migrate --config FILE [--check]`.

Exit codes mirror gatewayd: 0 ok, 1 `--check` found pending migrations, 2 invalid config or
arguments, 3 database unreachable within 10 s, any other database error, a changed or unknown
migration, or (serve) a schema that is not at the latest migration. `serve` never migrates by
itself.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import psycopg

from gateway_control.logs import library_logs_as_json
from gateway_control.settings import ConfigError, Settings, load_settings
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


def run_serve(settings: Settings) -> int:
    import uvicorn

    from gateway_control.app import create_app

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
    if args.command == "migrate":
        return run_migrate(settings, check=args.check)
    return run_serve(settings)


if __name__ == "__main__":
    sys.exit(main())
