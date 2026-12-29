"""`gateway-controller run --config FILE` and `gateway-controller check --config FILE` (K1 design 4.6).

Exit codes mirror gatewayd and the control plane: 0 ok (`run`: after SIGTERM or SIGINT), 1 an
internal task died (an informer, the elector, a worker or the resync: the process shuts down in
order, releases the Lease and exits so the kubelet restarts it), 2 invalid config or arguments, 3 the
health address cannot be bound. `fence` and `takeover` arrive with the ledger and the class claim in K1c.

At start the process turns core dumps off (`RLIMIT_CORE` 0) and, on Linux, clears the dumpable flag,
so a crash cannot write the service account token or a TLS key to disk (design 10.6).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import resource
import signal
import ssl
import sys
from pathlib import Path

from gateway_controller import __version__
from gateway_controller.controller import Controller, ListenUnavailable, TaskDied
from gateway_controller.kube import KubeClient, TokenSource, in_cluster_url
from gateway_controller.logs import log
from gateway_controller.settings import ConfigError, Settings, check_files, load_ca, load_settings

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_UNAVAILABLE = 0, 1, 2, 3
PR_SET_DUMPABLE = 4


def _error(message: str) -> None:
    print(f"gateway-controller: error: {message}", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gateway-controller", description="ZAAF Gracia Kubernetes controller")
    parser.add_argument("--version", action="version", version=f"gateway-controller {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("run", "run the controller"), ("check", "validate the config file; no network")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--config", required=True, type=Path)
    return parser


def harden_process() -> None:
    """No core file and, where the kernel has the flag, no ptrace or dump of this process."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        import ctypes

        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)


def build_client(settings: Settings) -> KubeClient:
    """The API server's certificate is verified against the pod's CA file (or the system store when the
    config names none), through an `SSLContext` as the repository's other services do. One watch
    connection per informer, plus the list pages and the Lease on pools of their own."""
    base = settings.kube.api_server or in_cluster_url(os.environ)
    verify: ssl.SSLContext | bool = True
    if base.startswith("https://") and settings.kube.ca_file is not None:
        verify = load_ca(settings.kube.ca_file)
    return KubeClient(base, TokenSource(settings.kube.token_file), verify=verify, max_streams=1 + len(settings.watch_namespaces))


async def _serve(settings: Settings) -> None:
    controller = Controller(settings, build_client(settings))
    await controller.start_health()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    await controller.run(stop)


def run(settings: Settings) -> int:
    try:
        check_files(settings, in_cluster=settings.kube.api_server is None, serving=True)
        if settings.kube.api_server is None:
            in_cluster_url(os.environ)
    except (ConfigError, ValueError) as error:
        _error(str(error))
        return EXIT_USAGE
    harden_process()
    log("config_loaded", installation=settings.installation, count=len(settings.watch_namespaces))
    try:
        asyncio.run(_serve(settings))
    except ListenUnavailable as error:
        _error(f"listen_unavailable: cannot bind {error}")
        return EXIT_UNAVAILABLE
    except ConfigError as error:  # a CA file that changed or broke between the check and the client
        _error(str(error))
        return EXIT_USAGE
    except TaskDied as error:
        _error(f"task_died: {error}")
        return EXIT_FAILED
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exit_:
        return EXIT_OK if exit_.code == 0 else EXIT_USAGE
    try:
        settings = load_settings(args.config)
        if args.command == "check":
            check_files(settings, in_cluster=False)
            print("config ok")
            return EXIT_OK
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    return run(settings)


if __name__ == "__main__":
    sys.exit(main())
