"""`zaaf-console-managed serve --config FILE`.

Exit codes mirror `gateway-control`: 0 ok, 2 invalid config or arguments, 3 an unusable file,
certificate or static directory.

What this process does and does not defend against (uvicorn 0.55, one process, h11):

- One worker, no reload. The sessions live in this process; a second worker would sign half the
  users out, and a reload would sign everyone out. `server_options` states both explicitly.
- Header size: SOFT. `H11_MAX_INCOMPLETE_EVENT_SIZE` bounds a request line plus headers that is
  still incomplete after a read; over it, uvicorn answers a plain-text 400 and closes the
  connection. A block that arrives whole in one read is parsed whatever its size, so blocks of
  roughly 60 KB and more were served (the transport reads up to 256 KiB at a time; a block that
  spans several reads is refused once the unfinished part passes the limit). A hard header limit
  belongs to the reverse proxy. The body is capped at 4 MiB (`security.py`) and must arrive
  within 30 s (`forward.py`, 408).
- Idle connections: `TIMEOUT_KEEP_ALIVE` closes a connection that is idle between requests.
- NOT defended: slowloris. uvicorn has no timer for reading the request line and headers, and
  `limit_concurrency` counts open connections, so connections that send a few bytes and then wait
  can fill the limit; the server then answers everyone else with a plain-text 503. Only a reverse
  proxy or a firewall in front of the server can time such a client out (the README says so and
  gives the settings to ask for). Do not rely on this process for it.
- Shutdown: on SIGTERM it stops listening, closes idle connections and gives requests in flight
  `TIMEOUT_GRACEFUL_SHUTDOWN` seconds, then cancels them and closes the control-plane client. The
  service manager must allow more than that (`STOP_TIMEOUT_SECONDS`, the README's unit says 30).
- TLS (only when `listen.tls_cert_file` is set): TLS 1.2 or newer, the cipher list of the Python
  `ssl` module's default server context; no client certificates.
"""

from __future__ import annotations

import argparse
import ssl
import sys
from pathlib import Path
from typing import Any

from zaaf_console_managed.logs import library_logs_as_json
from zaaf_console_managed.settings import ConfigError, FileUnusable, Settings, load_settings

EXIT_OK, EXIT_USAGE, EXIT_UNUSABLE = 0, 2, 3

# uvicorn limits (see the module docstring for what each does and does not buy).
TIMEOUT_KEEP_ALIVE = 5  # seconds an idle connection is kept; single digits, a 408 or 400 leaves its connection open this long
LIMIT_CONCURRENCY = 256  # open connections plus requests; above 64 forwarder calls, health, static and idle connections, below 1024 descriptors
H11_MAX_INCOMPLETE_EVENT_SIZE = 16_384  # bytes of request line plus headers; h11's own default, stated so it cannot drift
STOP_TIMEOUT_SECONDS = 30  # what the README asks the service manager to allow (systemd TimeoutStopSec, Kubernetes grace period)
TIMEOUT_GRACEFUL_SHUTDOWN = 25  # past the 20 s of the slowest forwarded call, under STOP_TIMEOUT_SECONDS
BACKLOG = 128  # pending connections; the default 2048 would only queue a flood that cannot be served


def _error(message: str) -> None:
    print(f"zaaf-console-managed: error: {message}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zaaf-console-managed", description="ZAAF Gracia managed console server")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="serve the managed console")
    serve.add_argument("--config", required=True, type=Path)
    return parser


def server_options(settings: Settings) -> dict[str, Any]:
    """Everything `uvicorn.run` gets besides the application. Kept apart so the tests can start the real
    server with exactly these options."""
    return {
        "host": settings.host,
        "port": settings.port,
        "ssl_certfile": str(settings.tls_cert_file) if settings.tls_cert_file else None,
        "ssl_keyfile": str(settings.tls_key_file) if settings.tls_key_file else None,
        "ssl_version": ssl.PROTOCOL_TLS_SERVER,  # the TLS 1.2 floor is set in server_config(), not left to the platform
        # log_config=None: uvicorn installs no plain-text handlers, so its records go through
        # library_logs_as_json(). access_log=False: the app's `request` event is the only request log.
        "log_config": None,
        "access_log": False,
        "server_header": False,
        "proxy_headers": False,  # X-Forwarded-* is never trusted; the peer address is the TCP peer
        "http": "h11",
        "ws": "none",
        "lifespan": "on",
        "workers": 1,
        "reload": False,
        "timeout_keep_alive": TIMEOUT_KEEP_ALIVE,
        "limit_concurrency": LIMIT_CONCURRENCY,
        "h11_max_incomplete_event_size": H11_MAX_INCOMPLETE_EVENT_SIZE,
        "timeout_graceful_shutdown": TIMEOUT_GRACEFUL_SHUTDOWN,
        "backlog": BACKLOG,
    }


def server_config(app: Any, settings: Settings) -> Any:
    """The uvicorn configuration, loaded, with the TLS 1.2 floor set on the context. Python does not give
    every build that floor (a distribution's `ssl` can report MINIMUM_SUPPORTED and lean on the system
    OpenSSL policy), so it is set here and a test pins it."""
    import uvicorn

    config = uvicorn.Config(app, **server_options(settings))
    config.load()
    if config.ssl is not None:
        config.ssl.minimum_version = ssl.TLSVersion.TLSv1_2
    return config


def run_serve(settings: Settings) -> int:
    import uvicorn

    from zaaf_console_managed.app import create_app

    try:
        app = create_app(settings)  # reads the client secret file once more: it may have changed since the check
    except FileUnusable as error:
        _error(str(error))
        return EXIT_UNUSABLE
    with library_logs_as_json():
        uvicorn.Server(server_config(app, settings)).run()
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
