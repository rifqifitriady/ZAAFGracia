"""A fake control plane for node-side tests (C2 spec §11): a grpc.aio
`ConfigurationService` with mutual TLS from the test CA that sends crafted
snapshots the real distributor never produces, and records every Hello and
ApplyResult a node sends.

It runs on its own event loop in a background thread, so tests stay
synchronous: `send(snapshot(...))`, then `result()`.
"""

from __future__ import annotations

import asyncio
import hashlib
import queue
import threading
from collections.abc import Iterable

import grpc
from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc

from pki import Issued, TestCa

PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
SET_ID = "6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21"
HEARTBEAT_SECONDS = 10.0


def material(secret_id: str, value: bytes, *, version: str = "1", media_type: str = "application/x-pem-file") -> pb.SecretMaterial:
    """A secret as the distributor sends it: with the SHA-256 of its value."""
    return pb.SecretMaterial(
        secret_id=secret_id, version=version, media_type=media_type, value=value, sha256=hashlib.sha256(value).digest()
    )


def bundle_digest(secrets: Iterable[pb.SecretMaterial]) -> bytes:
    """`Snapshot.secrets_sha256`: SHA-256 over the sorted lines `<id> <version> <sha256 hex>`, empty for no secrets."""
    ordered = sorted(secrets, key=lambda s: s.secret_id)
    if not ordered:
        return b""
    text = "".join(f"{s.secret_id} {s.version} {bytes(s.sha256).hex()}\n" for s in ordered)
    return hashlib.sha256(text.encode()).digest()


def snapshot(
    document: bytes,
    *,
    epoch: int = 1,
    generation: int = 1,
    set_id: str = SET_ID,
    source_id: str | None = None,
    sha256: bytes | None = None,
    required: tuple[str, ...] = ("routing", "managed"),
    secrets: tuple[pb.SecretMaterial, ...] = (),
    secrets_sha256: bytes | None = None,
    max_stale_seconds: int = 0,
) -> pb.Snapshot:
    """A snapshot of `document` that passes every envelope check unless an
    argument says otherwise. A staleness limit also requires
    `managed_staleness`, as the C3 distributor sends it. `secrets` come with the
    digest of the bundle unless `secrets_sha256` says otherwise."""
    if max_stale_seconds and "managed_staleness" not in required:
        required = (*required, "managed_staleness")
    revision = pb.Revision(
        source_id=source_id or f"control-plane:{set_id}",
        epoch=str(epoch),
        generation=generation,
        snapshot_id=f"{set_id}/{epoch}/{generation}",
        payload_sha256=sha256 if sha256 is not None else hashlib.sha256(document).digest(),
    )
    return pb.Snapshot(
        deployment_set_id=set_id,
        revision=revision,
        payload_format=PAYLOAD_FORMAT,
        runtime_config_json=document,
        required_capabilities=list(required),
        secrets=list(secrets),
        secrets_sha256=secrets_sha256 if secrets_sha256 is not None else bundle_digest(secrets),
        max_stale_seconds=max_stale_seconds,
    )


class _Servicer(rpc.ConfigurationServiceServicer):
    def __init__(self, fake: FakeControlPlane) -> None:
        self.fake = fake

    async def Connect(self, request_iterator, context):  # noqa: N802 (gRPC method name)
        first = await anext(request_iterator)
        self.fake.hellos.put(first.hello)
        await context.send_initial_metadata(())
        outbound: asyncio.Queue[pb.ControlMessage] = asyncio.Queue()
        self.fake._outbound = outbound
        self.fake._connected.set()

        async def read() -> None:
            async for message in request_iterator:
                if message.HasField("apply_result"):
                    self.fake.results.put(message.apply_result)

        reader = asyncio.create_task(read())
        sequence = 0
        try:
            while not reader.done():
                try:
                    message = await asyncio.wait_for(outbound.get(), HEARTBEAT_SECONDS)
                except TimeoutError:
                    sequence += 1
                    message = pb.ControlMessage(heartbeat=pb.Heartbeat(sequence=sequence))
                await context.write(message)
        finally:
            self.fake._connected.clear()
            reader.cancel()


class FakeControlPlane:
    """Listens on 127.0.0.1:`port` (a free one when 0, so a stopped fake can be
    started again on the port its nodes know); trusts client certificates
    from `ca`."""

    def __init__(self, ca: TestCa, server: Issued, port: int = 0) -> None:
        self._port = port
        self.hellos: queue.Queue[pb.Hello] = queue.Queue()
        self.results: queue.Queue[pb.ApplyResult] = queue.Queue()
        self._outbound: asyncio.Queue | None = None
        self._connected = threading.Event()
        self._loop = asyncio.new_event_loop()
        started = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ca, server, started), daemon=True)
        self._thread.start()
        if not started.wait(10):
            raise RuntimeError("the fake control plane did not start within 10 s")

    def _run(self, ca: TestCa, server: Issued, started: threading.Event) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._start(ca, server))
        started.set()
        self._loop.run_forever()

    async def _start(self, ca: TestCa, server: Issued) -> None:
        self._server = grpc.aio.server(options=[("grpc.max_send_message_length", 16 * 1024 * 1024)])
        rpc.add_ConfigurationServiceServicer_to_server(_Servicer(self), self._server)
        credentials = grpc.ssl_server_credentials(
            [(server.key_file.read_bytes(), server.cert_file.read_bytes())],
            root_certificates=ca.ca_file.read_bytes(),
            require_client_auth=True,
        )
        self.port = self._server.add_secure_port(f"127.0.0.1:{self._port}", credentials)
        await self._server.start()

    def _call(self, coroutine, timeout: float = 10):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    def send(self, message: pb.Snapshot, timeout: float = 30) -> None:
        """Writes `message` on the node's open stream (waits for one)."""
        assert self._connected.wait(timeout), "no node is connected"
        outbound = self._outbound
        self._call(outbound.put(pb.ControlMessage(snapshot=message)))

    def hello(self, timeout: float = 30) -> pb.Hello:
        return self.hellos.get(timeout=timeout)

    def result(self, timeout: float = 90) -> pb.ApplyResult:
        return self.results.get(timeout=timeout)

    def stop(self) -> None:
        self._call(self._server.stop(0))
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        if not self._thread.is_alive():
            self._loop.close()
