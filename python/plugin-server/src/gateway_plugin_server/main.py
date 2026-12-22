"""Entry point: `python -m gateway_plugin_server.main --config /etc/gateway-plugin/server.json`.

Exit codes: 0 after a clean stop (or a good `--check`), 1 when the socket cannot be made
safely or the server fails to start (systemd restarts on it: a socket still held by the
previous run is usually gone a second later), 78 (`EX_CONFIG`) for a bad configuration or
plugin and for a socket directory that is unusable (`RestartPreventExitStatus=78`: waiting
will not fix it).

Whatever fails, the log gets one short line and no traceback: the text of a configuration,
manifest, plugin-load or socket error is bounded by design, and anything unforeseen is
logged as its class name only (a plugin can put a header or config value in an exception
message, and a traceback would carry file contents).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence
from dataclasses import replace

from . import uds
from .config import ConfigError, ServerConfig, load_config
from .loader import LoadedPlugin, PluginLoadError, load_plugins
from .manifest import ManifestError
from .server import check_describe_fits, serve
from .watchdog import LoopWatchdog, Notifier, Timings

log = logging.getLogger("gateway_plugin_server")

DEFAULT_CONFIG = "/etc/gateway-plugin/server.json"
EXIT_FAILURE = 1
EXIT_CONFIG = 78  # EX_CONFIG: waiting will not fix it, so the unit does not restart on it
EXIT_INTERRUPTED = 130
_MAX_LINE = 400


def _line(value: object) -> str:
    """A log text on one line: printable ASCII only, at most `_MAX_LINE` characters."""
    try:
        text = str(value)
    except Exception:  # noqa: BLE001  an exception that cannot print itself
        text = "<unprintable>"
    shown = "".join(c if " " <= c <= "~" else "?" for c in text[:_MAX_LINE])
    return shown + "..." if len(text) > _MAX_LINE else shown


def _load(config_path: str, plugin_dir: str | None) -> tuple[ServerConfig, dict[str, LoadedPlugin]]:
    config = load_config(config_path)
    if plugin_dir is not None:
        config = replace(config, plugin_dir=plugin_dir)
    plugins = load_plugins(config.plugin_dir)
    try:
        check_describe_fits(plugins)
    except ValueError as error:
        raise PluginLoadError("-", str(error)) from None
    return config, plugins


async def amain(config_path: str, check_only: bool, plugin_dir: str | None = None) -> int:
    try:
        config, plugins = _load(config_path, plugin_dir)
    except ConfigError as error:
        log.error("configuration_error %s", _line(error))
        return EXIT_CONFIG
    except (PluginLoadError, ManifestError) as error:
        log.error("plugin_error %s", _line(error))
        return EXIT_CONFIG
    except (Exception, asyncio.CancelledError) as error:
        # Not an error this server raises: plugin code at import time (or a bug here). Loading
        # has no await, so a CancelledError can only be raised by that code, never delivered.
        log.error("startup_error %s: configuration or plugin loading failed", type(error).__name__)
        return EXIT_CONFIG
    if check_only:
        print(f"ok: {len(plugins)} plugin(s): {_line(', '.join(sorted(plugins)) or '-')}")
        return 0

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    notify = Notifier()

    def request_stop() -> None:
        if not stop.is_set():
            notify("STOPPING=1")
            stop.set()

    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, request_stop)

    watchdog_task: asyncio.Task[None] | None = None

    def ready() -> None:
        # Called by `serve` only after the socket is bound and verified and the server has
        # started: READY=1 never precedes a working socket. The watchdog starts with it.
        nonlocal watchdog_task
        if stop.is_set():  # a stop signal came first: STOPPING=1 was sent, READY=1 must not follow
            return
        notify("READY=1")
        timings = Timings.from_environ()
        if timings is not None:
            watchdog_task = asyncio.create_task(LoopWatchdog(lambda: notify("WATCHDOG=1"), timings).run())

    try:
        # `serve` binds the socket under `umask 0117` (uds.bind). The umask belongs to the whole
        # process, so the bind happens here, at start: before the watchdog task or any gRPC call
        # exists, and with nothing else in this process creating files.
        await serve(config, plugins, stop, ready)
    except uds.SocketDirectoryError as error:  # the directory will not get better by a restart
        log.error("socket_error %s", _line(error))
        return EXIT_CONFIG
    except uds.SocketError as error:  # a live socket or a failed probe or bind can pass on a retry
        log.error("socket_error %s", _line(error))
        return EXIT_FAILURE
    except Exception as error:  # noqa: BLE001  the server could not start or stopped abnormally
        log.error("server_error %s", type(error).__name__)
        return EXIT_FAILURE
    finally:
        if watchdog_task is not None:
            watchdog_task.cancel()
    return 0


def run(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="gateway-plugin-server", description="ZAAF Gracia Python plugin server")
    parser.add_argument("--config", default=DEFAULT_CONFIG, help=f"server configuration file (default {DEFAULT_CONFIG})")
    parser.add_argument("--check", action="store_true", help="load the configuration and the plugins, print the result and exit")
    parser.add_argument(
        "--plugin-dir",
        help="use this plugin_dir instead of the configured one (install.sh checks a release before it becomes current)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        code = asyncio.run(amain(args.config, args.check, args.plugin_dir))
    except KeyboardInterrupt:  # an interrupt before the stop handlers exist, for example while plugins load
        code = EXIT_INTERRUPTED
    sys.exit(code)


if __name__ == "__main__":
    run()
