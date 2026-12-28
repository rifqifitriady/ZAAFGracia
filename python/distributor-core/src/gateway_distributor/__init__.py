"""The distributor core: the `ConfigurationService.Connect` stream server that the control plane and
the Kubernetes controller share (K1 spec §4.3).

It owns what a node stream is: mTLS identity from the client certificate, the `Hello` checks, one
unacknowledged snapshot at a time, the temporary-NACK retry, heartbeats, idle and write deadlines,
supersede, the stream cap and the gRPC server options. It owns no storage. Its host supplies four
interfaces (`gateway_distributor.interfaces`): `SnapshotSource`, `NodeRegistry`, `StatusSink` and
`SourceGate`, plus an optional `SecretProvider`.
"""

PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
