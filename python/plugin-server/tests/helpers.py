"""Shared helpers: a real server on a temporary Unix socket and a client for it."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import grpc

from gateway_plugin_sdk import Request
from gateway_plugin_server.config import ServerConfig
from gateway_plugin_server.loader import LoadedPlugin
from gateway_plugin_server.manifest import Manifest
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2_grpc as rpc
from gateway_plugin_server.server import serve


def make_plugin(handler: Callable[[Request], Awaitable[Any]], name: str = "demo", schema: dict | None = None) -> LoadedPlugin:
    return LoadedPlugin(Manifest(name, "1.0.0", schema if schema is not None else {"type": "object"}), handler)


def socket_dir() -> str:
    """A short private directory: Unix socket paths are limited to about 100 bytes."""
    return tempfile.mkdtemp(prefix="zp-", dir="/tmp")


def execute_request(plugin: str = "demo", **fields: Any) -> pb.ExecuteRequest:
    base = {
        "sdk_version": "gateway.python/v1",
        "request_id": "req-1",
        "route_id": "api",
        "plugin_id": plugin,
        "phase": pb.PHASE_BEFORE_UPSTREAM,
        "method": "GET",
        "path": "/api/x",
        "plugin_config_json": b"{}",
        "remaining_timeout_ms": 500,
    }
    base.update(fields)
    return pb.ExecuteRequest(**base)


@dataclass
class Running:
    stub: rpc.PluginServiceStub
    config: ServerConfig
    socket: str


@contextlib.asynccontextmanager
async def running(plugins: dict[str, LoadedPlugin], **limits: int) -> AsyncIterator[Running]:
    directory = socket_dir()
    config = ServerConfig(socket_path=os.path.join(directory, "p.sock"), plugin_dir="/unused", **limits)
    stop, ready = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(serve(config, plugins, stop, ready.set))
    waiter = asyncio.create_task(ready.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED, timeout=10)
        if task.done():
            task.result()  # a start-up failure surfaces here
        async with grpc.aio.insecure_channel("unix:" + config.socket_path) as channel:
            yield Running(rpc.PluginServiceStub(channel), config, config.socket_path)
    finally:
        waiter.cancel()
        stop.set()
        if not task.done():
            await task
        shutil.rmtree(directory, ignore_errors=True)


def run(coroutine: Awaitable[Any]) -> Any:
    return asyncio.run(coroutine)  # type: ignore[arg-type]
