"""`zaaf-console-managed serve --config FILE`.

Exit codes mirror `gateway-control`: 0 ok, 2 invalid config or arguments, 3 an unusable file,
certificate or static directory.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from zaaf_console_managed.logs import library_logs_as_json
from zaaf_console_managed.settings import ConfigError, FileUnusable, Settings, load_settings

EXIT_OK, EXIT_USAGE, EXIT_UNUSABLE = 0, 2, 3


def _error(message: str) -> None:
    print(f"zaaf-console-managed: error: {message}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zaaf-console-managed", description="ZAAF Gracia managed console server")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="serve the managed console")
    serve.add_argument("--config", required=True, type=Path)
    return parser


def run_serve(settings: Settings) -> int:
    import uvicorn

    from zaaf_console_managed.app import create_app

    try:
        app = create_app(settings)  # reads the client secret file once more: it may have changed since the check
    except FileUnusable as error:
        _error(str(error))
        return EXIT_UNUSABLE
    # log_config=None: uvicorn installs no plain-text handlers, so its records go through
    # library_logs_as_json(). access_log=False: the app's `request` event is the only request log.
    with library_logs_as_json():
        uvicorn.run(
            app,
            host=settings.host,
            port=settings.port,
            ssl_certfile=str(settings.tls_cert_file) if settings.tls_cert_file else None,
            ssl_keyfile=str(settings.tls_key_file) if settings.tls_key_file else None,
            log_config=None,
            access_log=False,
            server_header=False,
            proxy_headers=False,
            http="h11",
            ws="none",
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
    except FileUnusable as error:
        _error(str(error))
        return EXIT_UNUSABLE
    return run_serve(settings)
