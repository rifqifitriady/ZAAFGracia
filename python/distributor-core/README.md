# gateway-distributor: the distributor core

The `ConfigurationService.Connect` stream server. The control plane (`python/control-plane`) runs on
it, and the Kubernetes controller (`python/controller`) runs on it too. Import name: `gateway_distributor`.
It has no database and no knowledge of rollouts or Kubernetes: a host gives it four small
interfaces and it does the rest.

| Module | What it owns |
|---|---|
| `server` | `DistributorCore`: the mTLS gRPC server and health endpoint, the stream handler (Hello checks, one snapshot in flight, temporary-NACK retry, heartbeats, idle and write deadlines, supersede, the stream cap), the gRPC server options |
| `sessions` | `Session`, `SessionRegistry`, the timing constants, `missing_for`, `revision_of` |
| `snapshot` | `SetSnapshot` (one revision as a node is sent it, with its secret pins), `SetView`, `SecretOpenError` |
| `interfaces` | `SnapshotSource`, `NodeRegistry`, `StatusSink`, `SourceGate`, `SecretProvider` |
| `identity` | `PeerIdentity`, `peer_identity`, `node_id_of`: the node id from the `zaaf://node/<id>` SAN |
| `codes`, `digest`, `errors`, `logs`, `health` | the temporary NACK codes, the secret-bundle digest, `SourceError`, the log line writer, the health endpoint |
| `testing` | in-memory doubles of every interface (for tests of the core and of a host) |
| `proto/` | the generated code of `contracts/proto/gateway/control/v1/control.proto`; the only copy in the repository |

The core reads the host's `SourceGate` when a stream is accepted, at every heartbeat tick and before every
snapshot is offered, sent or sent again. A host that counts refusals passes `on_refused`, which is called
with the code of every stream refused before it opened.

## Install

A host installs its own third-party packages from its hash-checked lock file first, then this package
without dependencies:

```sh
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e ../distributor-core
```

`pyproject.toml` pins the same versions as the control plane (`tests/test_pins.py` keeps them equal).

## Tests

The tests need no database and no gatewayd. From this directory, with the control plane's environment:

```sh
../control-plane/.venv/bin/python -m pytest -q
```

## Regenerating the protobuf code

After a change to `contracts/proto`, run `scripts/gen_proto.sh` (needs `grpcio-tools`, which the
control plane's lock file provides; CI fails when the checked-in code drifts):

```sh
scripts/gen_proto.sh ../control-plane/.venv/bin/python
```
