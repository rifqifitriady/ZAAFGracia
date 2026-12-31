"""A node's side of `ConfigurationService.Connect` for distributor tests (C2 spec §11): the sync
grpc API, mutual TLS with a certificate from the test CA, and queues so tests stay synchronous.
`tests/integration/test_distribution.py` uses it too, as a node that lacks a capability."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from pathlib import Path

import grpc

from gateway_distributor.proto.gateway.control.v1 import control_pb2 as pb
from gateway_distributor.proto.gateway.control.v1 import control_pb2_grpc as rpc

PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
# The names a managed gatewayd sends in Hello: apps/gatewayd/src/serve.rs CAPABILITIES plus MANAGED_ONLY_CAPABILITIES.
GATEWAYD_CAPABILITIES = (
    "routing", "https_listeners", "upstream_tls", "streams", "jwt", "local_rate_limit",
    "lua_plugins", "reload", "metrics", "log_level", "total_deadline", "upstream_health", "managed",
    "client_ip", "ip_access", "cors", "route_filters", "managed_staleness", "python_plugins",
    "response_cache",
    "secret_bundle",
    "jwt_identity", "authorization",
    "credential_sets", "api_key",
    "client_auth", "client_cert", "client_cert_sets", "kubernetes_source",
    "jwt_profile", "introspection",
)


def hello(node_id: str, *, capabilities: tuple[str, ...] = GATEWAYD_CAPABILITIES, deployment_set_id: str = "",
          active: pb.Revision | None = None, formats: tuple[str, ...] = (PAYLOAD_FORMAT,)) -> pb.NodeMessage:
    message = pb.Hello(
        node_id=node_id,
        deployment_set_id=deployment_set_id,
        runtime_version="0.2.0",
        supported_payload_formats=list(formats),
        capabilities=list(capabilities),
    )
    if active is not None:
        message.active_revision.CopyFrom(active)
    return pb.NodeMessage(hello=message)


def heartbeat(sequence: int) -> pb.NodeMessage:
    return pb.NodeMessage(heartbeat=pb.Heartbeat(sequence=sequence))


def apply_result(node_id: str, snapshot: pb.Snapshot, *, ack: bool = True,
                 errors: tuple[pb.ApplyError, ...] = ()) -> pb.NodeMessage:
    result = pb.ApplyResult(
        node_id=node_id,
        attempted_snapshot_id=snapshot.revision.snapshot_id,
        status=pb.APPLY_STATUS_ACK if ack else pb.APPLY_STATUS_NACK,
        errors=list(errors),
    )
    if ack:
        result.active_revision.CopyFrom(snapshot.revision)
    return pb.NodeMessage(apply_result=result)


class FakeNode:
    """Opens `Connect` at once and sends `first` (a Hello unless the test says otherwise)."""

    def __init__(
        self, port: int, ca_file: Path, cert_file: Path, key_file: Path, first: pb.NodeMessage | None, *, host: str = "127.0.0.1"
    ) -> None:
        """`host` as gRPC targets want it: an IPv6 literal in brackets."""
        credentials = grpc.ssl_channel_credentials(ca_file.read_bytes(), key_file.read_bytes(), cert_file.read_bytes())
        self.channel = grpc.secure_channel(f"{host}:{port}", credentials)
        self._outbound: queue.Queue[pb.NodeMessage | None] = queue.Queue()
        self.inbox: queue.Queue[pb.ControlMessage | None] = queue.Queue()
        if first is not None:
            self._outbound.put(first)
        self.call = rpc.ConfigurationServiceStub(self.channel).Connect(iter(self._outbound.get, None))
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        try:
            for message in self.call:
                self.inbox.put(message)
        except grpc.RpcError:
            pass
        finally:
            self.inbox.put(None)

    def send(self, message: pb.NodeMessage) -> None:
        self._outbound.put(message)

    def recv(self, timeout: float = 10) -> pb.ControlMessage | None:
        """The next control message; None when the stream ended."""
        return self.inbox.get(timeout=timeout)

    def snapshot(self, timeout: float = 10) -> pb.Snapshot:
        """The next snapshot, skipping heartbeats; fails when the stream ends first."""
        while True:
            message = self.recv(timeout)
            assert message is not None, f"stream ended: {self.ended()}"
            if message.HasField("snapshot"):
                return message.snapshot

    def no_snapshot(self, seconds: float) -> None:
        """Asserts that no snapshot arrives for `seconds` (heartbeats are fine)."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            try:
                message = self.inbox.get(timeout=left)
            except queue.Empty:
                return
            if message is None:
                self.inbox.put(None)  # keep the end-of-stream marker for recv()
                return
            assert not message.HasField("snapshot"), f"unexpected snapshot {message.snapshot.revision.snapshot_id}"

    def ended(self, timeout: float = 10) -> tuple[grpc.StatusCode, str]:
        """Waits for the RPC to end and returns (status code, details)."""
        self._reader.join(timeout)
        assert not self._reader.is_alive(), "the stream is still open"
        return self.call.code(), self.call.details()

    def close(self) -> None:
        self._outbound.put(None)
        self.call.cancel()
        self._reader.join(5)
        self.channel.close()


def main(port: str, ca_file: str, cert_file: str, key_file: str, node_id: str) -> None:
    """A node in a process of its own, so a test can stop it (SIGSTOP) and stall its reads: nothing
    then reads the socket, and gRPC flow control stops the distributor's writes. It ACKs every
    snapshot, prints `started` once Connect is open and, when the stream ends, its status."""
    node = FakeNode(int(port), Path(ca_file), Path(cert_file), Path(key_file), hello(node_id))
    print("started", flush=True)
    while (message := node.recv(timeout=600)) is not None:
        if message.HasField("snapshot"):
            node.send(apply_result(node_id, message.snapshot))
    code, details = node.ended()
    print(json.dumps({"code": code.name, "details": details}), flush=True)
    node.close()


if __name__ == "__main__":
    main(*sys.argv[1:6])
