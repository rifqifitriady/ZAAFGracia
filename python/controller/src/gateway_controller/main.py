"""`gateway-controller run --config FILE` and `gateway-controller check --config FILE` (K1 design 4.6).

Exit codes mirror gatewayd and the control plane: 0 ok (`run`: after SIGTERM or SIGINT), 1 an
internal task died (an informer, the elector, a worker or the resync: the process shuts down in
order, releases the Lease and exits so the kubelet restarts it), 2 invalid config or arguments, 3 the
health or distributor address cannot be bound.

`fence` and `takeover` are the two operator actions (design 7.4 and 8.3). They read the same config file,
reach the API server through its `kube` section (inside the controller pod that is the service account;
elsewhere an `api_server` and a `token_file`), and need the rights design 14 lists: `update` on the ledger
ConfigMap, `patch` on the named GatewayClass. The API server's audit log is the record of who ran them.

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
import time
from pathlib import Path

from gateway_distributor.server import ListenUnavailable as CoreListenUnavailable

from gateway_controller import __version__
from gateway_controller.controller import Controller, ListenUnavailable, PodWatch, TaskDied
from gateway_controller.kube import ApiError, ApiUnavailable, KubeClient, NotFound, TokenSource, in_cluster_url
from gateway_controller.ledger import MAX_EPOCH, Ledger, LedgerUnavailable
from gateway_controller.logs import log
from gateway_controller.ownership import set_id_for, takeover_class
from gateway_controller.service import build
from gateway_controller.settings import ConfigError, Settings, SetConfig, check_files, load_ca, load_settings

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
    fence = commands.add_parser("fence", help="set the epoch of a set in the ledger (a clock that stepped back by more than a day)")
    fence.add_argument("--config", required=True, type=Path)
    fence.add_argument("--set", required=True, dest="target", help="the Gateway of the set: NAME, or NAMESPACE/NAME when the name is not unique")
    fence.add_argument("--epoch", required=True, type=int)
    takeover = commands.add_parser("takeover", help="claim a GatewayClass that another installation holds")
    takeover.add_argument("--config", required=True, type=Path)
    takeover.add_argument("--class", required=True, dest="class_name")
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
    api = build_client(settings)
    watches = [PodWatch(namespace, selector) for namespace, selector in settings.pod_watches()]
    controller = Controller(settings, api, pod_watches=watches, max_pods=settings.limits.max_pods)
    build(controller, settings, api)  # None without a `distributor`: the controller then only observes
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
    except CoreListenUnavailable as error:
        _error(f"listen_unavailable: cannot bind {error}")
        return EXIT_UNAVAILABLE
    except ConfigError as error:  # a CA file that changed or broke between the check and the client
        _error(str(error))
        return EXIT_USAGE
    except TaskDied as error:
        _error(f"task_died: {error}")
        return EXIT_FAILED
    return EXIT_OK


def _operator_ready(settings: Settings) -> None:
    """The files the operator commands read, and the in-cluster address when the config names no API server."""
    check_files(settings, in_cluster=settings.kube.api_server is None)
    if settings.kube.api_server is None:
        try:
            in_cluster_url(os.environ)
        except ValueError as error:
            raise ConfigError(str(error)) from error


def _find_set(settings: Settings, target: str) -> SetConfig:
    namespace, slash, name = target.rpartition("/")
    found = [entry for entry in settings.sets if entry.gateway_name == name and (not slash or entry.gateway_namespace == namespace)]
    if not found:
        raise ConfigError(f"--set: no set maps the Gateway {target!r}")
    if len(found) > 1:
        raise ConfigError(f"--set: {target!r} names more than one set; give NAMESPACE/NAME")
    return found[0]


async def _fence(settings: Settings, entry: SetConfig, epoch: int) -> int:
    api = build_client(settings)
    try:
        ledger = Ledger(
            api, namespace=settings.namespace, config_map=settings.ledger.config_map, installation=settings.installation, cluster_id=settings.cluster_id,
            may_write=lambda: True, retention_seconds=settings.ledger.retention_seconds, wall=time.time,
        )  # fmt: skip
        set_id = set_id_for(settings.cluster_id, entry.gateway_namespace, entry.gateway_name)
        await ledger.load()
        written = await ledger.fence(set_id, epoch, entry.gateway)
    except ValueError as error:
        _error(str(error))
        return EXIT_USAGE
    except (LedgerUnavailable, ApiError, ApiUnavailable) as error:
        _error(f"the ledger could not be changed: {error}")
        return EXIT_FAILED
    finally:
        await api.aclose()
    log("operator_action", kind="fence", set_id=set_id, epoch=written.epoch, generation=written.generation)
    print(f"fenced set {set_id} ({entry.gateway_namespace}/{entry.gateway_name}) at epoch {written.epoch}")
    return EXIT_OK


async def _takeover(settings: Settings, class_name: str) -> int:
    api = build_client(settings)
    try:
        previous = await takeover_class(api, settings.installation, class_name)
    except NotFound:
        _error(f"the GatewayClass {class_name!r} does not exist")
        return EXIT_FAILED
    except (ApiError, ApiUnavailable) as error:
        _error(f"the class could not be changed: {error}")
        return EXIT_FAILED
    finally:
        await api.aclose()
    log("operator_action", kind="takeover", name=class_name, installation=settings.installation)
    print(f"class {class_name} is now claimed by {settings.installation} (previous claim: {previous or 'none'})")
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
        if args.command == "fence":
            entry = _find_set(settings, args.target)
            if not 1 <= args.epoch <= MAX_EPOCH:
                raise ConfigError(f"--epoch: must be between 1 and {MAX_EPOCH}")
            _operator_ready(settings)
            return asyncio.run(_fence(settings, entry, args.epoch))
        if args.command == "takeover":
            _operator_ready(settings)
            return asyncio.run(_takeover(settings, args.class_name))
    except ConfigError as error:
        _error(str(error))
        return EXIT_USAGE
    return run(settings)


if __name__ == "__main__":
    sys.exit(main())
