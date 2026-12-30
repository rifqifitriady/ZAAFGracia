"""Helpers for the core's tests: a stand-in for the gRPC call context and a node-side driver that runs
one stream in-process, with the in-memory doubles of `gateway_distributor.testing` as the host."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import UUID

import grpc
from certs import node_certificate_pem

from gateway_distributor.interfaces import AlwaysServing, LaneHost, SourceGate
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.server import DistributorCore, ListenConfig, _connect
from gateway_distributor.testing import MemoryRegistry, MemorySecrets, MemorySource, RecordingStatus

CAPABILITIES = ("routing", "managed", "secret_bundle")
FORMAT = "gateway.example.org/v1alpha1+json"


def hello(node_id: str, *, capabilities: tuple[str, ...] = CAPABILITIES, formats: tuple[str, ...] = (FORMAT,)) -> pb.NodeMessage:
    return pb.NodeMessage(
        hello=pb.Hello(node_id=node_id, runtime_version="test", capabilities=list(capabilities), supported_payload_formats=list(formats))
    )


def apply_result(snapshot: pb.Snapshot, *, ack: bool = True, codes: tuple[str, ...] = ()) -> pb.NodeMessage:
    return pb.NodeMessage(
        apply_result=pb.ApplyResult(
            attempted_snapshot_id=snapshot.revision.snapshot_id,
            status=pb.APPLY_STATUS_ACK if ack else pb.APPLY_STATUS_NACK,
            errors=[pb.ApplyError(code=code, pointer="", message="") for code in codes],
        )
    )


class FakeContext:
    """What `_connect` needs of a `grpc.aio.ServicerContext`: the auth context, the peer, initial
    metadata, writes and `abort`, which raises `grpc.aio.AbortError` as the real one does."""

    def __init__(self, node_id: str, *, tls_version: bytes = b"TLSv1.3") -> None:
        self._auth = {"x509_pem_cert": [node_certificate_pem(node_id)], "ssl_tls_version": [tls_version]}
        self.written: asyncio.Queue[pb.ControlMessage] = asyncio.Queue()
        self.aborted: tuple[grpc.StatusCode, str] | None = None

    def auth_context(self) -> dict[str, list[bytes]]:
        return self._auth

    def peer(self) -> str:
        return "ipv4:127.0.0.1:1"

    async def send_initial_metadata(self, metadata: Any) -> None:
        return None

    async def write(self, message: pb.ControlMessage) -> None:
        self.written.put_nowait(message)

    async def abort(self, code: grpc.StatusCode, details: str) -> None:
        self.aborted = (code, details)
        raise grpc.aio.AbortError(None, None, details)  # type: ignore[arg-type]


class Node:
    """The node's side of one in-process stream."""

    def __init__(self, core: DistributorCore, node_id: str, *, tls_version: bytes = b"TLSv1.3") -> None:
        self.node_id = node_id
        self.context = FakeContext(node_id, tls_version=tls_version)
        self.inbox: asyncio.Queue[pb.NodeMessage | None] = asyncio.Queue()
        self.task = asyncio.create_task(self._serve(core))

    async def _incoming(self) -> AsyncIterator[pb.NodeMessage]:
        while (message := await self.inbox.get()) is not None:
            yield message

    async def _serve(self, core: DistributorCore) -> None:
        try:
            await _connect(core, self._incoming(), self.context)  # type: ignore[arg-type]
        except grpc.aio.AbortError:
            pass

    def send(self, message: pb.NodeMessage) -> None:
        self.inbox.put_nowait(message)

    async def next(self, timeout: float = 5.0) -> pb.ControlMessage:
        return await asyncio.wait_for(self.context.written.get(), timeout)

    async def next_snapshot(self, timeout: float = 5.0) -> pb.Snapshot:
        while True:
            message = await self.next(timeout)
            if message.WhichOneof("payload") == "snapshot":
                return message.snapshot

    async def silence(self, seconds: float) -> None:
        try:
            message = await asyncio.wait_for(self.context.written.get(), seconds)
        except TimeoutError:
            return
        raise AssertionError(f"unexpected message: {message}")

    async def ended(self, timeout: float = 5.0) -> tuple[grpc.StatusCode, str] | None:
        await asyncio.wait_for(asyncio.shield(self.task), timeout)
        return self.context.aborted

    async def close(self) -> None:
        self.inbox.put_nowait(None)
        await asyncio.gather(self.task, return_exceptions=True)


def make_core(
    *,
    source: MemorySource | None = None,
    registry: MemoryRegistry | None = None,
    status: RecordingStatus | None = None,
    gate: SourceGate | None = None,
    secrets: MemorySecrets | None = None,
    lanes: LaneHost | None = None,
    immediate_heartbeat: bool = False,
    on_refused: Callable[[str], None] | None = None,
) -> tuple[DistributorCore, MemorySource, MemoryRegistry, RecordingStatus]:
    source = source if source is not None else MemorySource()
    registry = registry if registry is not None else MemoryRegistry()
    status = status if status is not None else RecordingStatus()
    nowhere = Path("/nonexistent")
    core = DistributorCore(
        ListenConfig("127.0.0.1", 0, "127.0.0.1", 0, nowhere, nowhere, nowhere),
        source=source,
        registry=registry,
        status=status,
        gate=gate if gate is not None else AlwaysServing(),
        secrets=secrets,
        lanes=lanes,
        immediate_heartbeat=immediate_heartbeat,
        on_refused=on_refused,
    )
    return core, source, registry, status


SET_A = UUID(int=1)


async def eventually(check: Any, timeout: float = 5.0) -> None:
    """Waits until `check()` is true, polling the loop (no sleeps of fixed length in the tests)."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "the condition did not become true"
        await asyncio.sleep(0.01)
