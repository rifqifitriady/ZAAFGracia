"""The listeners of the core over a real mTLS gRPC connection on loopback: binding, the client
certificate as the node's identity, the health endpoint, the server options and shutdown."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import grpc
import pytest
from certs import Pki
from support import SET_A, apply_result, eventually, hello

from gateway_distributor import server as core_server
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc
from gateway_distributor.server import DistributorCore, ListenConfig, ListenUnavailable
from gateway_distributor.testing import MemoryRegistry, MemorySource, MemoryView, RecordingStatus, snapshot_of


def listening(
    tmp_path: Path,
    pki: Pki,
    *,
    port: int = 0,
    health_port: int = 0,
    ready_reasons: Callable[[], Awaitable[list[str]]] | None = None,
) -> tuple[DistributorCore, RecordingStatus]:
    cert, key = pki.issue("server", ip="127.0.0.1")
    status = RecordingStatus()
    core = DistributorCore(
        ListenConfig("127.0.0.1", port, "127.0.0.1", health_port, cert, key, pki.ca_file),
        source=MemorySource(MemoryView(SET_A, default=snapshot_of(SET_A, 1))),
        registry=MemoryRegistry({"edge-1": SET_A}),
        status=status,
        ready_reasons=ready_reasons,
    )
    return core, status


async def http_get(port: int, path: str) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"GET {path} HTTP/1.1\r\nhost: x\r\n\r\n".encode())
    await writer.drain()
    raw = await reader.read()
    writer.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), body


def channel_for(pki: Pki, port: int, node_id: str) -> grpc.aio.Channel:
    cert, key = pki.issue(f"node-{node_id}", uri=f"zaaf://node/{node_id}")
    credentials = grpc.ssl_channel_credentials(
        root_certificates=pki.ca_file.read_bytes(), private_key=key.read_bytes(), certificate_chain=cert.read_bytes()
    )
    return grpc.aio.secure_channel(f"127.0.0.1:{port}", credentials)


async def stream(channel: grpc.aio.Channel, outgoing: asyncio.Queue[pb.NodeMessage]) -> grpc.aio.StreamStreamCall:
    async def requests() -> AsyncIterator[pb.NodeMessage]:
        while True:
            yield await outgoing.get()

    return rpc.ConfigurationServiceStub(channel).Connect(requests())


def test_a_node_connects_with_its_certificate_and_stop_ends_its_stream(tmp_path: Path) -> None:
    async def scenario() -> None:
        pki = Pki(tmp_path)
        core, status = listening(tmp_path, pki)
        await core.start()
        try:
            assert core.port and core.health_port and core.listening
            assert await http_get(core.health_port, "/health/live") == (200, b'{"status":"live"}')
            assert await http_get(core.health_port, "/health/ready") == (200, b'{"status":"ready"}')
            async with channel_for(pki, core.port, "edge-1") as channel:
                outgoing: asyncio.Queue[pb.NodeMessage] = asyncio.Queue()
                call = await stream(channel, outgoing)
                outgoing.put_nowait(hello("edge-1"))
                message = await asyncio.wait_for(call.read(), 5)
                assert message.snapshot.revision.snapshot_id == f"{SET_A}/1/1"
                outgoing.put_nowait(apply_result(message.snapshot))
                await eventually(lambda: "result" in status.names())
                await core.stop()
                assert await asyncio.wait_for(call.code(), 5) == grpc.StatusCode.UNAVAILABLE
                assert await asyncio.wait_for(call.details(), 5) == "shutting_down"
        finally:
            await core.stop()
        assert not core.listening
        await eventually(lambda: status.names()[-1] == "closed")

    asyncio.run(scenario())


def test_a_node_whose_certificate_names_another_node_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        pki = Pki(tmp_path)
        core, status = listening(tmp_path, pki)
        await core.start()
        try:
            assert core.port
            async with channel_for(pki, core.port, "edge-1") as channel:
                outgoing: asyncio.Queue[pb.NodeMessage] = asyncio.Queue()
                call = await stream(channel, outgoing)
                outgoing.put_nowait(hello("edge-2"))
                assert await asyncio.wait_for(call.code(), 5) == grpc.StatusCode.PERMISSION_DENIED
                assert await asyncio.wait_for(call.details(), 5) == "node_id_mismatch"
            assert status.events == []
        finally:
            await core.stop()

    asyncio.run(scenario())


def test_a_host_adds_its_own_reasons_to_readiness(tmp_path: Path) -> None:
    async def scenario() -> None:
        pki = Pki(tmp_path)
        down = True

        async def reasons() -> list[str]:
            return ["database_unavailable"] if down else []

        core, _ = listening(tmp_path, pki, ready_reasons=reasons)
        await core.start()
        try:
            assert core.health_port
            status, body = await http_get(core.health_port, "/health/ready")
            assert (status, body) == (503, b'{"status":"not_ready","reasons":["database_unavailable"]}')
            down = False
            assert (await http_get(core.health_port, "/health/ready"))[0] == 200
        finally:
            await core.stop()
        assert await core.ready_reasons() == ["listen_unavailable"]

    asyncio.run(scenario())


def test_the_reasons_of_a_host_are_not_changed_by_the_core(tmp_path: Path) -> None:
    async def scenario() -> None:
        shared: list[str] = ["database_unavailable"]

        async def reasons() -> list[str]:
            return shared

        core, _ = listening(tmp_path, Pki(tmp_path), ready_reasons=reasons)  # never started: not listening
        assert await core.ready_reasons() == ["database_unavailable", "listen_unavailable"]
        assert await core.ready_reasons() == ["database_unavailable", "listen_unavailable"]
        assert shared == ["database_unavailable"]

    asyncio.run(scenario())


def test_an_address_in_use_is_reported_for_the_grpc_port_and_for_the_health_port(tmp_path: Path) -> None:
    async def scenario() -> None:
        pki = Pki(tmp_path)
        first, _ = listening(tmp_path, pki)
        await first.start()
        try:
            assert first.port and first.health_port
            second, _ = listening(tmp_path, pki, port=first.port)
            with pytest.raises(ListenUnavailable, match="distributor.listen.address"):
                await second.start()
            await second.stop()
            third, _ = listening(tmp_path, pki, health_port=first.health_port)
            with pytest.raises(ListenUnavailable, match="distributor.health_address"):
                await third.start()
            await third.stop()
        finally:
            await first.stop()

    asyncio.run(scenario())


def test_the_server_options_are_the_documented_limits() -> None:
    assert dict(core_server.server_options()) == {
        "grpc.max_receive_message_length": 256 * 1024,
        "grpc.max_send_message_length": 8 * 1024 * 1024,
        "grpc.so_reuseport": 0,
        "grpc.keepalive_time_ms": 20_000,
        "grpc.keepalive_timeout_ms": 10_000,
        "grpc.http2.ping_timeout_ms": 10_000,
        "grpc.http2.max_pings_without_data": 0,
        "grpc.server_handshake_timeout_ms": 5_000,
        "grpc.max_connection_idle_ms": 30_000,
        "grpc.max_connection_age_ms": 3_600_000,
        "grpc.max_connection_age_grace_ms": 300_000,
    }
    assert core_server.grpc_address("::1", 8471) == "[::1]:8471"
    assert core_server.grpc_address("127.0.0.1", 8471) == "127.0.0.1:8471"
