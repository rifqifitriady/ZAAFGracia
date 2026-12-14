"""`zaaf-console` command line: serve the local console, or reset the administrator password.

Exit codes follow gatewayd: 0 success, 1 unusable --config file, 2 invalid arguments, 3 I/O failure
(including another console holding the state directory in apply mode: `state_dir_in_use`).

With --admin-socket the console runs in apply mode: Apply writes --config (the file gatewayd serves) and
reloads gatewayd through its admin socket. Neither path is ever taken from an HTTP request.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

from zaaf_console.apply_file import ApplyFileError
from zaaf_console.drafts import BaseConfigError, DraftFileError, load_base
from zaaf_console.files import ensure_private_dir

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_PORT = 8090
EXIT_OK, EXIT_CONFIG, EXIT_USAGE, EXIT_IO = 0, 1, 2, 3


def default_state_dir() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "zaaf-console"


def default_static_dir() -> Path:
    # src/zaaf_console/cli.py -> repository root -> apps/web-console/dist (editable install from the repo)
    return Path(__file__).resolve().parents[4] / "apps" / "web-console" / "dist"


def _serve_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zaaf-console",
        description="Serve the ZAAF Gracia web console on 127.0.0.1 and validate drafts with gatewayd.",
        epilog="Other command: zaaf-console reset-password [--state-dir DIR]",
    )
    parser.add_argument(
        "--config",
        required=True,
        type=Path,
        help="native JSON configuration used as the base (never written without --admin-socket)",
    )
    parser.add_argument("--gatewayd", type=Path, help="path to the gatewayd binary (default: gatewayd on PATH)")
    parser.add_argument("--state-dir", type=Path, default=default_state_dir(), help="directory for auth.json and draft.json")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port on {LOOPBACK_HOST} (default {DEFAULT_PORT})")
    parser.add_argument("--host", default=LOOPBACK_HOST, help=f"only {LOOPBACK_HOST} is accepted; remote access needs TLS (not available)")
    parser.add_argument("--static-dir", type=Path, default=default_static_dir(), help="built web console (apps/web-console/dist)")
    parser.add_argument(
        "--admin-socket",
        type=Path,
        help="gatewayd admin socket; enables Apply, which then writes --config (the file gatewayd serves)",
    )
    return parser


def _reset_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zaaf-console reset-password",
        description="Reset the admin password to the default; it must be changed at the next sign-in.",
    )
    parser.add_argument("--state-dir", type=Path, default=default_state_dir())
    return parser


def _error(message: str) -> None:
    print(f"zaaf-console: error: {message}", file=sys.stderr)


def _resolve_gatewayd(path: Path | None) -> Path | None:
    if path is None:
        found = shutil.which("gatewayd")
        return Path(found) if found else None
    return path if path.is_file() and os.access(path, os.X_OK) else None


def _failure_code(error: Exception) -> int:
    """load_base and DraftStore wrap file errors. A read failure is I/O (3); bad content is unusable input (1)."""
    return EXIT_IO if isinstance(error.__cause__, OSError) else EXIT_CONFIG


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["reset-password"]:
        return reset_password(args[1:])
    return serve(args)


def reset_password(argv: list[str]) -> int:
    from zaaf_console.auth_store import AuthStore

    args = _reset_parser().parse_args(argv)
    try:
        ensure_private_dir(args.state_dir)
        AuthStore(args.state_dir / "auth.json").reset()
    except OSError as error:
        _error(f"cannot write {args.state_dir}: {error.strerror}")
        return EXIT_IO
    print("The admin password is reset to the default. It must be changed at the next sign-in.")
    return EXIT_OK


def serve(argv: list[str]) -> int:
    args = _serve_parser().parse_args(argv)
    if args.host != LOOPBACK_HOST:
        _error(f"--host must be {LOOPBACK_HOST}; remote access needs TLS, which this console does not provide")
        return EXIT_USAGE
    if not 1 <= args.port <= 65535:
        _error("--port must be between 1 and 65535")
        return EXIT_USAGE
    gatewayd = _resolve_gatewayd(args.gatewayd)
    if gatewayd is None:
        _error("gatewayd not found or not executable; pass --gatewayd PATH")
        return EXIT_USAGE
    if args.admin_socket is not None and not args.config.resolve().is_file():
        # Checked before reading: a FIFO or device would block or never be a file gatewayd can serve.
        _error("--config must be a regular file when --admin-socket is given")
        return EXIT_USAGE
    try:
        base = load_base(args.config)
    except BaseConfigError as error:
        _error(str(error))
        return _failure_code(error)

    import uvicorn

    from zaaf_console.app import Settings, create_app

    settings = Settings(
        config_path=args.config,
        base=base,
        gatewayd=gatewayd.resolve(),
        state_dir=args.state_dir,
        port=args.port,
        static_dir=args.static_dir,
        admin_socket=args.admin_socket,
    )
    try:
        app = create_app(settings)
    except DraftFileError as error:
        _error(str(error))
        return _failure_code(error)
    except ApplyFileError as error:  # state_dir_in_use, an unreadable live file or applied.json
        _error(str(error))
        return EXIT_IO
    except OSError as error:
        _error(f"cannot use state directory {args.state_dir}: {error.strerror}")
        return EXIT_IO
    except ValueError:  # a backstop: a damaged state file must never end in a traceback (U3a final review I1)
        _error(f"a file in the state directory could not be read: check the files in {args.state_dir}")
        return EXIT_IO
    mode = f", apply via {args.admin_socket}" if args.admin_socket else ""
    print(f"ZAAF Gracia local console on http://{LOOPBACK_HOST}:{args.port}/ (source: {args.config}{mode})", flush=True)
    uvicorn.run(app, host=LOOPBACK_HOST, port=args.port, server_header=False, proxy_headers=False, log_level="info")
    return EXIT_OK
