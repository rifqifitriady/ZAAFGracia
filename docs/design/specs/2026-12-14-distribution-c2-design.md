# ZAAF Gracia — Control plane C2: mTLS snapshot distribution and node enrollment

Date: 2026-12-14. Status: design approved by the owner in conversation (2026-12-14); this document records it. To be reviewed by the controller.
Builds on: the C1 spec (`2026-12-14-control-plane-c1-design.md`: outbox, revisions, canonical bytes, RBAC, audit, problem+json) and the V6 reload pipeline on `main` (`crates/gateway-runtime/src/{reload,generation,restart}.rs`, `apps/gatewayd/src/{serve,admin}.rs`). Sources: `docs/IMPLEMENTATION_PLAN.md` §4 C2, `docs/TECHNICAL_DESIGN.md` §8–§11, §22, ADR-001/002/004/005/006/010, `docs/PRD.md` FR-16, FR-17, FR-18, `contracts/proto/gateway/control/v1/control.proto`.
Scope: C2 connects nodes to the control plane. A node started with `gatewayd serve --managed BOOTSTRAP.json` opens one mTLS gRPC stream to a new distributor process, proves its identity with an operator-issued certificate, receives the newest full snapshot of its deployment set, applies it through the V6 pipeline and reports ACK or NACK. The control plane records per-node convergence. Rollout, rollback, secrets and offline restart are C3.

## 1. Decisions

| Decision | Choice |
|---|---|
| Enrollment | Operator-provisioned certificates. The operator's CA issues node certificates; the distributor trusts that CA from config. Node identity is the certificate URI SAN `zaaf://node/<node-id>`. An admin registers `node-id → deployment set` through the Admin API (audited). Unregistered nodes are refused. No CA in the control plane; no bootstrap tokens in v0.2. |
| Node mode | `gatewayd serve --managed BOOTSTRAP.json`. The bootstrap holds only the control-plane endpoint, identity file paths, admin socket and metrics address. Routes and listeners come only from the control plane (ADR-004, one owner). `check` and `explain` keep working on local files. |
| Payload | The C1 canonical document bytes, unchanged, as `runtime_config_json` with `payload_format = "gateway.example.org/v1alpha1+json"`. The node compiles them with the same Rust compiler as files. `payload_sha256` is C1 `content_sha256`. |
| Restart-required changes | Always NACK `RESTART_REQUIRED` in C2; no policy can override it. The node keeps its active config; the operator restarts the node, which then binds the new listeners from the newest snapshot (§3.5). |
| Distributor | New process `gateway-control distributor --config FILE` (module `gateway_control.distributor`, grpc.aio), beside the Admin API, same config file and database. Exactly one distributor per installation in C2 (HA is E9). |
| Wake-up | `LISTEN gateway_control_outbox` plus a 5 s poll. Bound: snapshot written to every connected, idle, compatible node ≤ 2 s after publish commit with NOTIFY working, ≤ 7 s when a notification is lost (§7.3). |
| Fencing | The node compares `(epoch, generation, sha)` with its active revision (§6). The epoch is stored per set in PostgreSQL and changes only through the admin `fence` endpoint. |
| Heartbeat | Both directions every 10 s; a side that receives nothing for 30 s closes the stream. |
| Reconnect | Exponential backoff with jitter, base 1 s doubling to a 60 s cap. Every new stream gets the newest snapshot. A disconnected node keeps serving its active config with no TTL in C2. |
| Rust gRPC/TLS | `tonic` client channel with no TLS feature, over our own OpenSSL connector (`openssl` + `tokio-openssl`, both already in the tree through Pingora). One TLS backend (ADR-002), enforced by a CI dependency check (§4). |
| Code generation | Generated proto code is checked in (Rust and Python) and checked for drift in CI. No `protoc` at build time. |
| Proto | Comment-only changes; no field, number or type changes (§5.5). |
| Out of scope | Canary rollout and rollback (C3); secret bundles (C3); disk cache and offline restart (C3); route TTL / staleness policy (C3); automatic or bootstrap-token enrollment; certificate revocation lists; distributor HA and leader election (E9); managed console UI (U3-managed); hot listener changes; listener-certificate hot rotation (V6 §6). |

## 2. Layout

**Rust.** New crate `crates/gateway-distribution` (modules `bootstrap`, `identity`, `connector`, `client`, `envelope`, `fence`, `backoff`; generated `src/proto/gateway.control.v1.rs`), with no Pingora dependency. It applies snapshots through an `Apply` trait (`fn apply(&self, envelope: &VerifiedSnapshot) -> ApplyOutcome`) implemented in `apps/gatewayd/src/managed.rs`, so it never depends on `gateway-runtime` internals. `gateway-runtime`: `reload.rs` gains `Reloader::apply_bytes(trigger, bytes)` and `Trigger::Managed` (`"managed"`); `run()` is split so every stage after load is shared, none duplicated. `restart.rs` gains a managed variant that ignores bootstrap-owned fields (§3.5). `apps/gatewayd`: `cli.rs` (`--managed`), `managed.rs` (startup and wiring), `admin.rs` (managed status and readiness), `serve.rs` (`start_telemetry` takes the address and level instead of the config). `tools/proto-gen` is a workspace member with `publish = false` that no shipped crate depends on; it runs tonic's build crate over `protox` (pure Rust, no `protoc`).

**Python** (`python/control-plane`): `src/gateway_control/distributor/{__init__,server,identity,sessions,outbox_consumer,snapshots,capabilities,status,health}.py`, `src/gateway_control/nodes.py` (Admin API routes), `src/gateway_control/store/{node_identities,node_status,epochs}.py`, `src/gateway_control/migrations/0002_distribution.sql`, and generated `src/gateway_control/proto/gateway/control/v1/{control_pb2,control_pb2_grpc}.py`. New runtime dependencies `grpcio` and `protobuf`; `grpcio-tools` only to generate code. All hash-pinned like C1.

**Contracts and tests.** New `contracts/config/managed-bootstrap-v1alpha1.schema.json`; `control.proto` comments (§5.5); `tests/integration/{test_distribution,test_fencing,fake_control_plane}.py`; new files in `python/control-plane/tests/` (§11).

## 3. Node: managed mode

### 3.1 CLI and bootstrap file

`gatewayd serve` takes exactly one of `--config FILE` or `--managed FILE`; both or neither is exit 2. `gatewayd check --managed FILE [--output json]` validates the bootstrap and loads the identity, with no network access. `check --config` and `explain` are unchanged.

`contracts/config/managed-bootstrap-v1alpha1.schema.json` (JSON Schema 2020-12, `additionalProperties: false` everywhere, file cap 64 KiB):

| Pointer | Rule |
|---|---|
| `/apiVersion` | const `gateway.example.org/v1alpha1` |
| `/kind` | const `ManagedBootstrap` |
| `/control_plane/endpoint` | required; `https://<host>:<port>` with an explicit port, no path, query or userinfo; ≤ 255 chars |
| `/control_plane/server_name` | optional; name verified in the distributor certificate and sent as SNI; default the endpoint host |
| `/identity/certificate_file` | required; absolute path; PEM leaf followed by optional intermediates |
| `/identity/private_key_file` | required; absolute path; PEM; file mode must have no world bits (`mode & 0o007 == 0`) |
| `/identity/ca_file` | required; absolute path; PEM bundle trusted for the distributor's server certificate |
| `/admin/socket_path` | required; same rules as native `spec.admin.socket_path` |
| `/telemetry/metrics_address` | required; same rules as native `spec.telemetry.metrics_address` (`METRICS_EXPOSED` warning when not loopback) |

The node id is not in the bootstrap; it comes from the certificate. The canonical bootstrap path is fixed at startup, and relative paths in snapshots (`plugin_root`) resolve against its directory.

Startup exit codes: bootstrap unreadable 3; schema-invalid 1 `BOOTSTRAP_INVALID` with pointers; identity file unreadable 3 `IDENTITY_UNAVAILABLE`; unparseable identity, key/certificate mismatch, world-accessible key file, or not exactly one `zaaf://node/` SAN 1 `IDENTITY_INVALID`; admin socket or metrics bind failure 3, as today. An expired or not-yet-valid certificate at startup is not fatal: the node logs `identity_expired` at `warn` and keeps retrying, because the operator may be rotating it.

### 3.2 Identity and rotation without restart

The node id is the path segment of the single URI SAN `zaaf://node/<node-id>`, matching `^[a-z0-9][a-z0-9-]{0,62}$`. Other SAN types are ignored; zero or several `zaaf://node/` URIs make the identity invalid. Matching, identical on the node and the distributor: every URI SAN whose scheme is `zaaf` in any case is a candidate, and exactly one must exist; it must read `zaaf://node/<node-id>`, with the scheme and the host `node` compared case-insensitively (RFC 3986) and the id compared exactly, with no case folding or percent-decoding. So `ZAAF://NODE/edge-1` is `edge-1`, while `zaaf://node/Edge-1`, `zaaf://nodes/x`, `zaaf://node/x/`, `zaaf://node//x`, or a second `zaaf:` URI of any shape make the identity invalid. The private key file is opened once and its mode is checked on the open descriptor; the certificate and key are re-read when either path is replaced during the read, and an encrypted key is refused (`IDENTITY_INVALID`) without prompting for a passphrase.

**Rotation.** The operator replaces the certificate and key files (writing new files and renaming them into place is recommended). There is no file watch and no new dependency. The identity is re-read (1) at every connection attempt, so every reconnect uses the current files; (2) on SIGHUP, which in managed mode re-reads the identity, closes the current stream and reconnects at once with the backoff reset, reloading no configuration since there is no config file (the managed unit has `ExecReload=/bin/kill -HUP $MAINPID`); (3) at the latest when the old certificate expires: the distributor closes a stream when the peer certificate's `notAfter` passes (`UNAUTHENTICATED certificate_expired`), and the node reconnects with the files on disk.

A re-read must pass every startup identity check, and its node id must equal the id loaded at startup (otherwise `IDENTITY_CHANGED`; changing the id needs a restart). If a re-read fails, the node logs `identity_reload_failed` with the code and keeps the previously loaded pair. `/v1/status` reports `identity.not_after_ms`, `identity.serial` and `identity.loaded_at_ms`.

### 3.3 Startup before the first snapshot

1. Install the SIGHUP handler, parse the bootstrap and load the identity (§3.1).
2. Bind the admin socket and start metrics from the bootstrap. Log level is `info` until a snapshot sets `spec.telemetry.log_level`.
3. Start the distribution client (§4) on its own thread. Send `READY=1` to systemd now: in managed mode "started" means the process and admin socket are up. Traffic readiness is `/health/ready`, because the first snapshot depends on an external service.
4. Until a snapshot is active: no traffic listener is bound; `GET /health/ready` is 503 `{"ready":false,"reasons":["no_snapshot"]}`; `/v1/status` shows `generation: 0`, `config_sha256: null`, `managed.state: "waiting_for_snapshot"`; `POST /v1/reload` is 409 `MANAGED_MODE`; SIGTERM or SIGINT closes the stream and exits 0 within 1 s.
5. **First snapshot**, on the `managed-apply` thread, through the same steps as standalone `serve`, in order: envelope and fencing checks (§6); parse and compile the bytes (4 MiB cap); capability gate, including `required_capabilities`; `listener_tls`; `PluginSet::prepare`; `probe_listeners`; `Snapshot::prepare(config, 1)`. Any failure gives a NACK, drops everything staged, and the node keeps waiting for the next snapshot. It does not exit, because a bad first snapshot must not cause a systemd restart loop.
6. **Success.** The main thread builds the store, tracker, janitor, JWKS refresher and `Reloader`, calls `build_server`, releases the probe sockets and runs Pingora. The ACK is sent only when the readiness thread sees every listener accepting. If that does not happen within the existing 35 s, the node exits 3 with `LISTENER_UNAVAILABLE` and sends no ACK, as standalone does.

### 3.4 Later snapshots: the V6 pipeline

Every later snapshot runs `Reloader::apply_bytes(Trigger::Managed, bytes)` on the `managed-apply` thread, never on a Pingora worker or the client's tokio runtime. The steps are: load from bytes (4 MiB cap, the same compile path as `config_file::load`); capability gate; managed `restart_required`; `prepare_generation` with the 30 s deadline; JWKS prefetch (5 s); `SnapshotStore::publish`; tracker activation; events.

Outcome mapping: `Applied` gives an ACK after publish, with `active_revision` set to the new revision. The others give a NACK: `Invalid(problems)` with those problems; `RestartRequired(problems)` with code `RESTART_REQUIRED` and the problem pointers; `Timeout` as `PREPARE_TIMEOUT`; `Busy` as `RELOAD_BUSY` (only a stuck earlier prepare causes it, since managed mode has no other trigger); `ShuttingDown` as `SHUTTING_DOWN`; `NotReady` as `NOT_READY` ("the gateway is not ready yet"; temporary, so the distributor retries it, §5.2); `Internal` as `INTERNAL`. A panic in the apply is caught and NACKed `INTERNAL`; the panic hook logs it as `managed_apply_panic` (`fatal: false`), not as a request-task panic.

The local V6 generation stays process-local (store, access log, `generation` metric). The control-plane revision is reported separately under `managed.active`, because an epoch change can lower the control-plane generation while the store's generation must keep rising. `config_sha256` in `/v1/status` is the payload SHA-256, so it equals C1 `content_sha256`.

### 3.5 Restart-required changes and bootstrap-owned fields

In managed mode the bootstrap owns `spec.admin.socket_path` and `spec.telemetry.metrics_address`. The snapshot values, still required by the native schema and by C1 validation, are ignored; when one differs from the bootstrap, the node logs one `managed_field_ignored` `warn` event with its pointer per apply. The managed `restart_required` drops these two fields from its diff.

A change to any listener id, address, protocol, `http2` or TLS certificate/key path is NACKed `RESTART_REQUIRED` (one error per changed pointer), and the active config keeps serving. To apply it, the operator restarts the node. It then has no active revision, receives the newest snapshot as its first, and binds its listeners (§3.3). `log_level` and everything else V6 lists as hot stays hot.

### 3.6 Admin socket, status and metrics

**Readiness.** Reasons form a closed set: `no_snapshot`, `listeners_not_accepting`, `shutting_down`. After the first active snapshot, losing the control plane does not change readiness in C2.

**`/v1/status`** adds `managed`: `node_id`, `deployment_set_id`, `state` (`waiting_for_snapshot` | `active`), `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active{source_id, epoch, generation, snapshot_id, payload_sha256 (hex)}` or `null`, `last_apply{at_ms, snapshot_id, status, errors[]}`, and `identity` (§3.2). The capability list gains `managed`, for 17 in total (with E3's `upstream_health`, E1a's `client_ip`, `ip_access` and `cors`, and E1b's `route_filters`). `gatewayd reload --socket` in managed mode exits 1 with `MANAGED_MODE`.

**Metrics.** Gauges `managed_connected` (0/1), `managed_epoch` and `managed_generation`; counters `managed_apply_total{result="ack|nack"}` and `managed_reconnects_total`.

## 4. gRPC client and the single TLS backend

| Option | TLS stack | New crates | Own code and risk | Verdict |
|---|---|---|---|---|
| A. tonic with its TLS features | rustls (ring or aws-lc) | tonic, rustls stack | small | Rejected: second TLS backend (ADR-002, ADR-016). |
| B. tonic client channel with our OpenSSL connector | OpenSSL (`openssl` 0.10, `tokio-openssl` 0.6, already in the tree) | tonic (client and codegen only), prost, tower, hyper 1, hyper-util, http-body | ~100-line connector; gRPC framing, trailers, status and flow control are tonic's | **Chosen.** |
| C. hand-rolled gRPC over `h2` 0.4 (in the tree) | OpenSSL | prost only | ~400 lines of framing, trailers, `grpc-status` and deadlines, with interop risk against grpc.aio | Fallback only if B fails dependency review. |
| D. Pingora's HTTP/2 connector | OpenSSL | none | Built for proxied request/response; no public API for a long-lived client-initiated bidirectional stream with trailers; would rely on internals | Rejected. |
| E. grpcio (C core) | bundled BoringSSL | large C++ build | none | Rejected: second TLS backend. |

**Constraints for B.** tonic and prost are pinned with `=` like Pingora, with `default-features = false`, enabling only the client channel, codegen and prost features and never a feature whose name starts with `tls`. The connector is a `tower::Service<Uri>` that opens TCP (10 s total timeout for TCP plus TLS) and builds an OpenSSL `SslConnector` from the identity loaded for this attempt: certificate chain and private key checked with `check_private_key`, `ca_file` as the only trust store, peer and host-name verification against `server_name`, required ALPN `h2`, minimum TLS 1.2. It returns `TokioIo<SslStream<TcpStream>>`, so tonic only ever sees an established TLS stream. The client runs on the `managed-client` thread with its own current-thread tokio runtime, not Pingora's. Message caps: decode 8 MiB, encode 256 KiB.

**CI guard.** `scripts/check-tls-backend.sh` runs `cargo tree -p <package> -e normal --target all -i <crate>`, with default features and with `--all-features`, for the packages `gatewayd` and `gateway-distribution` (checked on its own until `gatewayd` depends on it) and the crates `rustls`, `ring`, `aws-lc-rs`, `aws-lc-sys`, `native-tls`, `boring`, `boring-sys`, `s2n-tls`, `s2n-tls-sys` and `quiche` (Pingora has `s2n` and `quic` options; `quiche` bundles BoringSSL without `boring-sys`). Each must report no match; any hit, and any other `cargo tree` error, fails `rust.yml`. The list cannot be shortened from the environment; `rust.yml` also runs a self-test that adds a crate present in the tree and expects a failure. The distributor uses grpcio's bundled TLS. That is the control plane, not the gateway build, so ADR-002 does not apply to it.

## 5. Protocol: `ConfigurationService.Connect`

### 5.1 Field use

| Field | C2 use |
|---|---|
| `Hello.node_id` | Id from the node's own certificate; the distributor requires it to equal the peer-certificate id. |
| `Hello.deployment_set_id` | Sent empty. The distributor never reads it; scope comes only from the registry. |
| `Hello.runtime_version` | `gatewayd` version (`CARGO_PKG_VERSION`), ≤ 64 chars. |
| `Hello.supported_payload_formats` | `["gateway.example.org/v1alpha1+json"]`. |
| `Hello.capabilities` | The enforced capability list of `/v1/status` (§3.6). |
| `Hello.active_revision` | Unset before the first apply; otherwise the active revision. Recorded for status only. |
| `Revision.source_id` | `control-plane:<set_id>`. |
| `Revision.epoch` | Decimal string of the set epoch, `1 ≤ epoch ≤ 2^63−1`, no leading zeros. |
| `Revision.generation` | The C1 revision generation. |
| `Revision.snapshot_id` | `<set_id>/<epoch>/<generation>`. |
| `Revision.payload_sha256` | 32 raw bytes, equal to C1 `content_sha256`. |
| `Snapshot.deployment_set_id` | Set UUID; informational to the node (status only). |
| `Snapshot.payload_format` | `gateway.example.org/v1alpha1+json`. |
| `Snapshot.runtime_config_json` | The C1 canonical bytes, byte for byte. |
| `Snapshot.required_capabilities` | Computed by `distributor/capabilities.py` (§7.4). |
| `Snapshot.secrets` | Always empty. A non-empty list is NACKed `SECRETS_UNSUPPORTED`; nothing in it is stored or logged. |
| `Snapshot.max_stale_seconds` | Always 0. The node enforces no TTL in C2. |
| `Snapshot.minimum_runtime_version` | Always empty. The node still checks a non-empty value: it compares numeric `MAJOR.MINOR.PATCH` and NACKs `RUNTIME_TOO_OLD` when it is older, or `ENVELOPE_INVALID` when the value does not parse. |
| `ApplyResult` | `node_id`, `attempted_snapshot_id`, `status` (`ACK`/`NACK`), `active_revision` (after the attempt; unset if none), `errors` (NACK only). |
| `ApplyError` | `code` (≤ 64), `pointer` (RFC 6901, ≤ 512), `message` (≤ 512 chars); at most 200 entries; never values, keys or payload. |
| `Heartbeat.sequence` | Starts at 1 per sender per stream, +1 each time. |
| `SecretMaterial` | Unused in C2. |

### 5.2 Sequence

1. The node connects (§4), opens `Connect` and sends `Hello` as its first message.
2. **Distributor checks**, in order; each refusal ends the RPC with the gRPC status shown and the code as the status message: (a) the client certificate chains to `client_ca_file` and is inside its validity window, otherwise the TLS handshake fails; (b) exactly one `zaaf://node/` SAN with a valid id, otherwise `UNAUTHENTICATED identity_invalid`; (c) the id is registered in `node_identities`, otherwise `PERMISSION_DENIED node_not_registered`; (d) `Hello` is the first message and arrives within 10 s, otherwise `INVALID_ARGUMENT hello_required` or `hello_timeout`; (e) `Hello.node_id` equals the certificate id, otherwise `PERMISSION_DENIED node_id_mismatch`; (f) at most 1000 open streams, otherwise `RESOURCE_EXHAUSTED too_many_streams`; the count is of live stream handlers, so a superseded stream counts until its handler has ended (owner decision OD2). A newer accepted stream for the same node closes the older one with `ABORTED superseded`: the older handler's task is cancelled directly, so one stuck in a write ends too, and the status is sent if the peer still takes it within 1 s.
3. The distributor sends the set's newest snapshot at once, even if the node reports it as active. A set with no revision yet gets heartbeats only.
4. The node applies the snapshot (§3.3, §3.4) and answers with one `ApplyResult` for that `snapshot_id`.
5. **One in flight.** At most one snapshot per stream is unacknowledged; a newer generation published meanwhile is sent after that `ApplyResult`, and only the newest pending one. No `ApplyResult` within 120 s ends the stream with `DEADLINE_EXCEEDED apply_timeout` (worst-case first apply: 30 s prepare + 5 s JWKS + 35 s listener readiness = 70 s). An `ApplyResult` for any other `snapshot_id` is logged as `apply_result_unexpected` and ignored. A second `Hello` gives `INVALID_ARGUMENT unexpected_hello`.
6. **Retry of a temporary NACK (owner decision D3).** A snapshot NACKed only with `RELOAD_BUSY`, `PREPARE_TIMEOUT` or `NOT_READY` is sent again on the same stream after a backoff of 1 s, doubling to 60 s. The backoff resets on an ACK, on a newer revision, and on a new stream. A newer revision is sent at once (nothing is in flight while a retry is pending) and cancels the pending retry; it never waits for the retry's time. A NACK with any other code is never retried; `SHUTTING_DOWN` is permanent.
7. **Live-stream closes.** Registration deleted: `PERMISSION_DENIED node_not_registered`, within 1 s through `NOTIFY gateway_control_registry` and at most 60 s through a periodic re-check of every stream. Certificate `notAfter` reached: `UNAUTHENTICATED certificate_expired`. Distributor shutdown: `UNAVAILABLE shutting_down`. A write not done within 30 s: `UNAVAILABLE write_timeout` (§5.3).

### 5.3 Heartbeats and timeouts

Each side sends `Heartbeat` every 10 s; the distributor starts once it has accepted `Hello`. Any received message resets the 30 s idle timer. On expiry the distributor ends the RPC with `UNAVAILABLE heartbeat_timeout` and the node cancels the RPC. **Write deadline (owner decision OD2):** every distributor write (snapshot or heartbeat) must complete within 30 s, the same bound as the idle timeout; otherwise the stream is closed with `UNAVAILABLE write_timeout`, so a node that stops reading (an HTTP/2 window held at zero) cannot hold a handler and its snapshot. A closing status the peer does not take within 1 s is dropped and the call cancelled. The node also closes if no `ControlMessage` arrives within 30 s of `Hello`. Every stream end leads to reconnect with backoff (§10).

### 5.4 NACK codes added by C2

- **Envelope:** `ENVELOPE_INVALID` (missing or malformed revision fields, epoch, snapshot id or set id, or a `source_id` other than `control-plane:<deployment_set_id>`); `PAYLOAD_FORMAT_UNSUPPORTED`; `PAYLOAD_TOO_LARGE` (over 4,194,304 bytes); `PAYLOAD_DIGEST_MISMATCH` (SHA-256 of the payload ≠ `payload_sha256`); `SECRETS_UNSUPPORTED`; `RUNTIME_TOO_OLD`; `CAPABILITY_MISSING` (one error per missing name, pointer `/required_capabilities/<i>`).
- **Fencing (§6):** `SOURCE_CHANGED`, `EPOCH_STALE`, `GENERATION_STALE`, `GENERATION_CONFLICT`.
- **Pipeline (§3.4):** `RESTART_REQUIRED`, `PREPARE_TIMEOUT`, `RELOAD_BUSY`, `NOT_READY`, `SHUTTING_DOWN`, `INTERNAL`.

Compile and prepare problems keep their existing codes, such as `INVALID_ADDRESS`, `TLS_UNAVAILABLE`, `PLUGIN_UNAVAILABLE`, `ENDPOINT_UNRESOLVED` and `LISTENER_UNAVAILABLE`.

### 5.5 Proto change

Comments only, wire- and source-compatible: the `payload_format` comment names `gateway.example.org/v1alpha1+json` (native, used by C2) and keeps `gateway.runtime/v1alpha1+json` reserved for K1; `Hello.deployment_set_id` is documented as "ignored by the control plane; send empty"; the header says where the generated code lives. No field, number, name or type changes. C2 needs no new message: refusals use gRPC status codes, and NACK detail fits `ApplyError`.

## 6. Fencing (node side, `fence.rs`)

**Envelope checks** (§5.1, §5.4) run first on every snapshot, including the digest check and the empty `secrets` check. Then, with A the active revision (none after a process start) and S the incoming one:

| # | Condition | Result |
|---|---|---|
| 1 | No active revision | Accept. |
| 2 | `S.source_id ≠ A.source_id` | NACK `SOURCE_CHANGED`. Moving a node to another set needs a restart (§9). |
| 3 | `S.epoch < A.epoch` | NACK `EPOCH_STALE`. |
| 4 | `S.epoch > A.epoch` | Accept at any generation; the only way a lower generation is accepted. |
| 5 | Same epoch, `S.generation < A.generation` | NACK `GENERATION_STALE`: a replay is never applied. |
| 6 | Same epoch and generation, same sha | Duplicate: ACK with the active revision and no re-apply (no prepare, no new local generation, no `reload` event). |
| 7 | Same epoch and generation, different sha | NACK `GENERATION_CONFLICT`, plus an `error` event `generation_conflict` with both hashes (hex). |
| 8 | Same epoch, `S.generation > A.generation` | Accept. |

An accepted snapshot goes on to the capability check and the pipeline. A NACKed snapshot never changes A, so a later resend of the same revision is attempted again. A is held in memory only: after a process restart any valid snapshot is accepted, and persisting A (disk cache) is C3.

**Epoch.** Stored in `set_epochs`, one per deployment set, starting at 1 when the set is created; a node never sends or changes it, and a publish never changes it. It increments only through `POST /api/v1/deployment-sets/{id}/fence` (admin, §9), to `max(current epoch, highest epoch any node of the set reported in Hello) + 1`. Use: after a database restore that lost revisions, the generation counter restarts below what nodes run and nodes refuse the re-used generations (rules 5 and 7); fencing lets the restored history win. The `max(...)` term covers a restore that also rolled the epoch back, because reconnecting nodes report their epoch. Only a reported revision of the node's own set counts (§7.4). **Bounds** (review MF1): a node may report any epoch, so a fence refuses with 409 `reported_epoch_out_of_range`, naming the node ids, when any node of the set reports an epoch more than `MAX_EPOCH_JUMP` = 1000 above the current one; deleting that node's registration drops its `node_status` row, and the next fence succeeds. 1000 is far above the number of fences a restore can lose (each fence is a manual admin action and raises the epoch by at least 1), and still leaves more than 9·10^15 fences of headroom at the largest allowed steps, so one compromised node can no longer push the epoch to 2^63−1, where every later fence would overflow `bigint` and the only-increase trigger would block any repair. A fence whose new epoch would pass 2^63−1 answers 409 `epoch_exhausted` and changes nothing.

## 7. Distributor

### 7.1 Process and configuration

**CLI.** `gateway-control distributor --config FILE`, with C1's exit codes: 0 ok; 2 invalid config, no `distributor` section, or a failed check of its files (below); 3 database unreachable within 10 s or schema not at the latest migration.

**Config.** C1's config file gains an optional `distributor` object. Its shape (unknown keys, malformed addresses) is validated by every command, because it is part of one config file. Only the `distributor` command checks its files (key file mode, key matching the certificate, CA bundle readable), before the schema check, and exits 2 naming the file when one fails; `serve` ignores them.

| Key | Meaning |
|---|---|
| `distributor.listen.address` | Default `127.0.0.1:8471`. Always TLS with a required client certificate. |
| `distributor.tls_cert_file`, `distributor.tls_key_file` | Required. The server certificate nodes verify; key file mode 0600 or 0400. |
| `distributor.client_ca_file` | Required. The operator CA bundle trusted for node certificates. |
| `distributor.health_address` | Default `127.0.0.1:8472`. Plain HTTP `GET /health/live` 200 and `GET /health/ready` 200, or 503 with `reasons[]` from `database_unavailable`, `listen_unavailable`. |

**Fixed constants** (not configurable in C2): 5 s poll; 10 s / 30 s heartbeat; 10 s Hello; 120 s apply; 1000 streams; gRPC receive cap 256 KiB and send cap 8 MiB; fence bound `MAX_EPOCH_JUMP` 1000 (§6); write deadline 30 s and closing-status bound 1 s (§5.3). gRPC server options (owner decisions OD2 and OD3): keepalive `grpc.keepalive_time_ms` 20000, `grpc.keepalive_timeout_ms` 10000 and `grpc.http2.ping_timeout_ms` 10000 (grpcio 1.85 times the keepalive PING with the latter, default 60 s), `grpc.http2.max_pings_without_data` 0; `grpc.server_handshake_timeout_ms` 5000 (gRPC's default is 120 s); `grpc.max_connection_idle_ms` 30000; `grpc.max_connection_age_ms` 3600000 with `grpc.max_connection_age_grace_ms` 300000; `maximum_concurrent_rpcs` 1100 (the 1000 streams plus 100 for refusals and supersedes in progress). Against the 10 s / 30 s heartbeat: a PING every 20 s with 10 s to answer cuts a silent transport within the same 30 s as the idle timeout, even while nothing is written; a node opens `Connect` right after its handshake and an open `Connect` is never idle, so the 30 s idle limit only cuts connections without an RPC; an age of 1 h (gRPC adds ±10 % jitter) is far past the 60 s after which a stream resets the node's backoff, so the forced reconnect waits 0.5–1 s and its snapshot is a duplicate the node ACKs without re-applying, and the 5 min grace exceeds the 120 s apply timeout. `gatewayd` sets no keepalive of its own on its channel, so it sends no PING the server could count as abuse (`too_many_pings`), and h2 answers the server's PINGs (`crates/gateway-distribution/tests/interop.rs`).

**Database.** Its own pool (min 2, max 5) plus one dedicated `LISTEN` connection. **Startup:** check the schema version; `UPDATE node_status SET connected = false`; drain the outbox backlog; `LISTEN` on `gateway_control_outbox` and `gateway_control_registry`; bind gRPC; report ready.

### 7.2 Authentication and authorization

`identity.py` parses `x509_pem_cert` from the grpc auth context with `cryptography` and extracts the single `zaaf://node/` URI SAN, `notAfter` and the serial; the TLS layer has already checked the chain and validity. The deployment set comes only from `node_identities.set_id`; no field of any message decides scope, generation or epoch. Every refusal is logged as `stream_refused`, with `code`, the `node_id` when known, the serial and the peer address. Registration is re-checked on `NOTIFY gateway_control_registry` and every 60 s for all open streams.

### 7.3 Outbox consumer, wake-up and `delivered_at`

**Wake-up.** The consumer wakes on `NOTIFY gateway_control_outbox` (payload `<set_id>`, sent by C1 publish and by `fence`) and also every 5 s. NOTIFY gives sub-second delivery without tight polling. The poll covers lost notifications and the gap while the `LISTEN` connection reconnects; a poll also runs right after every reconnect. Pure polling would need a short interval, at constant database cost, to reach the same latency.

**Pass.** One transaction, repeated until no row is left: `claim(conn, 100)` (C1 §10); per set keep the highest generation; read `(epoch, max generation, bytes, sha)` from `revisions` and `set_epochs`; verify `sha256(document) == content_sha256`; build the `Snapshot` and install it in memory as the set's current snapshot; `mark_delivered(conn, set_id, generation)`; commit. The sets of that transaction are fanned out after its commit.

**Reconcile.** After the claims, each pass compares the full key `(epoch, newest generation, content_sha256)` of every cached set with the database, in one query that reads no document. A set whose key differs is reloaded, verified, installed and fanned out; a set with no revision left, or whose newest revision fails the digest check, is dropped from memory and nothing is sent for it. So a fence and a restore that removed revisions both reach the nodes without an outbox row. A set whose cached snapshot the pass replaced or dropped cancels, at the end of the pass, any pending retry (§5.2 step 6) of another revision on that set's streams. A revision published after the claims and before the reconcile's read can be fanned out by the reconcile before its outbox row is stamped; the next pass stamps it and fans it out again. The stamp is never early, and the stream drops the duplicate because it is not newer than what it already sent.

**`delivered_at`** is set inside that transaction, once the snapshot for the set's highest undelivered generation has been built, verified and installed: the distributor has taken responsibility (C1 §10). It is not a node ACK.

**Failures.** A crash after commit loses nothing: a set's newest snapshot is always rebuilt from `revisions` on the next Hello or pass. A Hello reads only the key first and reuses the snapshot in memory when the key matches, so a restore is still seen at once without reading every document on every Hello. A digest mismatch leaves the row undelivered, logs `revision_digest_mismatch` at `error`, and sends nothing for that set; nodes keep their active config.

**Latency bound**, from publish commit until the `Snapshot` is written to every connected, idle, compatible stream of the set: ≤ 2 s with NOTIFY, ≤ 7 s with notifications lost. Both are asserted in tests.

### 7.4 Sessions, compatibility and status writes

**Compatibility.** `capabilities.py` derives `required_capabilities` from the document: always `routing` and `managed`; `https_listeners` if any `/spec/listeners/*/protocol` is `HTTPS`; `upstream_tls` if any `/spec/backends/*/tls/enabled` is true; `jwt` and `local_rate_limit` per `/spec/policies/*/kind`; `lua_plugins` if `/spec/plugins` is non-empty; `upstream_health` if any `/spec/backends/*/health` is an object, so a node from before E3 is shown `incompatible` instead of being sent a document it would NACK for an unknown field. The names match what `gatewayd` lists in `/v1/status`; a test checks them against a real binary. A node whose Hello lacks the payload format or a required capability is sent no snapshot. Its status becomes `incompatible` with `missing_capabilities`, re-evaluated on every new generation or fence. The node's own check (§5.4) stays the final authority.

**Version tie.** C1 binds publish to the control plane's `gatewayd` version. C2 does not gate on a node's `runtime_version`: a node of another version still receives the snapshot and its prepare decides (C1 §13 risk). `/nodes` shows `runtime_version`, so mixed fleets are visible during upgrades.

**Retries.** The temporary-NACK retry of §5.2 step 6 runs per stream: one pending retry at most, cancelled by a newer revision (which is sent at once), by a pass that replaced or dropped the set's snapshot (§7.3), and with the stream.

**Status writes** (`node_status`): on accept `connected = true`, `connected_at`, version, capabilities, formats, certificate serial and `not_after`, and both `reported_*` and `active_*` from `Hello.active_revision` (what the node is serving now, before any new apply); on send `last_sent_*`; on `ApplyResult` `last_result_*`, errors and `active_*` from its `active_revision`. A node-reported revision counts only when its `snapshot_id` starts with `<set_id>/` of the node's registered set; any other (a node moved from another set reports that set's revision until it restarts) is stored as NULL, so it neither raises this set's fence nor shows as its active revision. On close `connected = false`, `disconnected_at`. `last_seen_at` is kept in memory on every received message and flushed for all open streams every 30 s in one statement.

**Logs.** JSON lines: `stream_opened`, `stream_refused`, `stream_closed{code}`, `snapshot_sent`, `apply_result{status, error_codes}`, `outbox_processed`, `revision_digest_mismatch`. Never a payload, certificate PEM, key, DSN or `ApplyError.message`.

## 8. Data model: `0002_distribution.sql`

C2 adds tables. It does not change the meaning of any C1 table or column.

| Table | Columns and rules |
|---|---|
| `set_epochs` | `set_id uuid` PK, FK to `deployment_sets`; `epoch bigint NOT NULL CHECK (epoch >= 1)`; `updated_by text NULL`; `updated_at timestamptz`. Backfilled with 1 for existing sets. An `AFTER INSERT` trigger on `deployment_sets` inserts epoch 1, so C1 code is unchanged. A trigger rejects any `UPDATE` that does not increase `epoch`, and every `DELETE`. |
| `node_identities` | `node_id text` PK matching `^[a-z0-9][a-z0-9-]{0,62}$`; `set_id uuid NOT NULL`, FK; `description text NULL` (≤ 256); `created_by`, `created_at`, `updated_by`, `updated_at`. A trigger rejects an `UPDATE` of `set_id`. `INSERT` and `DELETE` call `pg_notify('gateway_control_registry', node_id)`. |
| `node_status` | `node_id` PK, FK to `node_identities` `ON DELETE CASCADE`. Connection: `connected bool`, `connected_at`, `disconnected_at`, `last_seen_at`. Node: `runtime_version text`, `capabilities text[]`, `payload_formats text[]`, `cert_serial text`, `cert_not_after timestamptz`. From Hello: `reported_epoch`, `reported_generation`, `reported_sha256`. From Hello on accept, then from every `ApplyResult` (§7.4): `active_epoch bigint`, `active_generation bigint`, `active_sha256 bytea`. Sends: `last_sent_epoch`, `last_sent_generation`, `last_sent_at`. Results: `last_result text` (`ack` or `nack`), `last_result_epoch`, `last_result_generation`, `last_result_at`, `last_errors jsonb` (≤ 200 items). Compatibility: `compatibility text` (`unknown`, `compatible` or `incompatible`), `missing_capabilities text[]`. Written only by the distributor. |

The C1 migration runner and checksum rule apply unchanged. `serve` and `distributor` both require schema version 2.

## 9. Admin API additions (`/api/v1`) and audit

| Method and path | Role | Notes |
|---|---|---|
| `GET /node-identities?set_id=&after=&limit=` | admin (global, or on the set) | Ordered by `node_id`; `limit` default 100, max 500; `next_after` for paging. Only nodes in sets where the caller is admin. |
| `POST /node-identities` | global admin (owner decision OD1) | Node ids are one namespace across sets, so binding an id to a set decides which set's config that node runs; a set admin could otherwise claim another team's node (security review M3). A set admin gets 403. Body `{node_id, set_id, description?}`. 201 with `Location: /api/v1/node-identities/{node_id}`. Duplicate 409 `node_identity_exists`; unknown set 404 `deployment_set_not_found`. |
| `GET /node-identities/{node_id}` | admin on its set | Unknown 404 `node_identity_not_found`. |
| `PUT /node-identities/{node_id}` | admin on its set | Body `{set_id, description}`. `set_id` must equal the current one, else 409 `node_identity_set_immutable`. To move a node: `DELETE`, then `POST`, then restart the node (§6 rule 2). |
| `DELETE /node-identities/{node_id}` | admin on its set | 204. The live stream is closed (§5.2); the node keeps serving its active config. |
| `POST /deployment-sets/{id}/fence` | admin on the set | No body. One transaction: lock the set row as publish does (`lock_timeout` 5 s gives 503 `set_busy` with `Retry-After: 1`); compute the new epoch (§6); update `set_epochs`; write the audit row; `pg_notify('gateway_control_outbox', set_id)`. 200 `{set_id, epoch, previous_epoch}`. 409 `reported_epoch_out_of_range` with `node_ids` when a node reports an epoch more than 1000 above the current one; 409 `epoch_exhausted` when the epoch would pass 2^63−1 (§6). Every connected node then receives the newest snapshot with the new epoch. |
| `GET /deployment-sets/{id}/nodes?after=&limit=` | viewer | See below. |

**`GET /deployment-sets/{id}/nodes`** returns the desired state `{set_id, epoch, generation, content_sha256}` of the current revision (`generation` 0 and `content_sha256` null before the first publish), `summary{registered, connected, converged, nacked}`, and `items[]` ordered by `node_id` (`limit` default 100, max 500). Each item has `node_id`, `description`, `connected` (true only when `node_status.connected` is true and `last_seen_at` is within 90 s), `connected_at`, `last_seen_at`, `runtime_version`, `capabilities`, `compatibility`, `missing_capabilities`, `certificate{serial, not_after}`, `active{epoch, generation, content_sha256}` or `null`, `converged` (`active` equals the desired `(epoch, generation, content_sha256)`), and `last_result{status, epoch, generation, at, errors[]}` or `null`. A registered node that never connected is listed with `connected: false`, `active: null` and `last_result: null`.

**Errors and access.** Errors, HTTP rules and RBAC order follow C1 §4 and §8. New problem codes: `node_identity_exists`, `node_identity_not_found`, `node_identity_set_immutable`, `reported_epoch_out_of_range`, `epoch_exhausted`. An invalid `node_id` gives 422 `request_invalid` with a pointer.

**Audit.** New actions `node_identity.create`, `node_identity.update`, `node_identity.delete` and `deployment_set.fence`, audited under C1 §9's rules. The `details` allow-list gains `node_id`, `epoch`, `previous_epoch` and `reported_epochs` (a fence's `[{node_id, reported_epoch}]` of the nodes that reported an epoch above the current one, highest first, at most 20; on a 409 `reported_epoch_out_of_range`, the nodes out of range); `description` never goes into `details`. Node connections, refusals and ACK/NACK are operational events: they go to logs and `node_status`, not to `audit_log`.

## 10. Reconnect and control-plane outage

**Backoff.** After the n-th consecutive failed or ended stream (n ≥ 1), the node waits `uniform(0.5·b, b)` with `b = min(60 s, 1 s · 2^(n−1))`, so the base runs 1, 2, 4 … 60 s. The counter resets when a stream has stayed open for 60 s, and on SIGHUP. `PERMISSION_DENIED` and `UNAUTHENTICATED` use the same schedule, because the operator may still register the node or rotate its certificate. They are logged at `error`.

**Reconnect.** Every new stream gets the newest snapshot (§5.2). Generations published while the node was away are never replayed one by one.

**While disconnected**, the node keeps serving its active config indefinitely, readiness is unchanged, and `managed_connected` is 0. A restart while the control plane is down leaves the node at `no_snapshot` until it connects; the disk cache for that case is C3.

**Client failure (owner decision D1).** A panic on the `managed-client` thread once the node serves restarts the client in-process; traffic is never interrupted. The crash counts as an ended stream: the client waits the backoff above before reconnecting, so consecutive crashes wait longer, and only a stream stable for 60 s after its Hello was answered resets the count (SIGHUP also resets it). Each crash logs `managed_client_failed` at `error` (with `retry_in_ms`, never the payload). The panic hook writes one `managed_client_panic` line at `error` for every panic on that thread, with its location and `fatal: false`; that includes a panic in a task on the client's runtime that tokio catches (tonic's and hyper's tasks), which ends the stream like any failure instead of restarting the client. After a crash, `/v1/status` shows `connected: false`, `last_error` starting `CLIENT_FAILED` and a real `next_attempt_at_ms`; the next reconnect attempt replaces `last_error` with its own outcome, and `connected` stays false and `managed_connected` 0 until a new stream's Hello is answered. The active revision and a running apply survive the restart. Before the first snapshot serves, such a panic still exits 3 like any startup panic; a panic while preparing a first snapshot stays a NACK `INTERNAL` (§3.3).

## 11. Testing

**Fixtures.** PostgreSQL 17 from `initdb` (or `GATEWAY_CONTROL_TEST_DSN`) and the fake OIDC issuer, as in C1 §11. A test CA generated at runtime with the `tests/integration/pki.py` pattern issues the distributor server certificate and node certificates with chosen SANs and validity windows; a second, untrusted CA exists too. A real `gatewayd` from `$ZAAF_GATEWAYD` or `target/release/gatewayd`; if missing, the run fails. `fake_control_plane.py` is a grpc.aio server using the test CA that sends crafted snapshots, for node-side cases the real distributor never produces.

**Required cases.**

| Area | Case |
|---|---|
| Refusals (real distributor) | Untrusted-CA certificate, expired certificate and not-yet-valid certificate: handshake fails. Unregistered node: `PERMISSION_DENIED node_not_registered`. No `zaaf://node/` SAN, or two: `identity_invalid`. `Hello.node_id` ≠ SAN: `node_id_mismatch`. A `Hello.deployment_set_id` naming another set changes nothing. Registration deleted mid-stream: closed within 2 s. Live stream closed at certificate `notAfter`. |
| Fencing (real node, fake CP) | Wrong sha: `PAYLOAD_DIGEST_MISMATCH`. Generation replay (lower): `GENERATION_STALE`, active unchanged. Duplicate same revision: ACK, with local generation and `reload_total` unchanged. Same generation, different hash: `GENERATION_CONFLICT` plus event. Lower epoch: `EPOCH_STALE`. Higher epoch, lower generation: applied. Other `source_id`: `SOURCE_CHANGED`. Non-empty `secrets` carrying a canary: `SECRETS_UNSUPPORTED`, and the canary is absent from all output. Oversize payload: `PAYLOAD_TOO_LARGE`. |
| Apply | A document that passes `gatewayd check` but fails node prepare (backend `ca_file` missing on the node): NACK with a pointer; the old config keeps serving traffic; `/nodes` shows the errors. A listener change: NACK `RESTART_REQUIRED`; after a node restart it converges and the new listener accepts. Snapshot `admin.socket_path` different from the bootstrap: ignored with a warning. `POST /v1/reload`: 409 `MANAGED_MODE` (the C1 "source ownership conflict" test, moved here). |
| Startup | Before any publish: no listener, readiness 503 `no_snapshot`, `READY=1` sent. A bad first snapshot is NACKed and the process stays up; the next valid one makes it ready. Bootstrap and identity exit codes per §3.1. |
| Distribution | Publish to ACK on 3 nodes ≤ 2 s after commit, with traffic switching; ≤ 7 s with `LISTEN` disabled (a test hook in the consumer). Five publishes while one apply is in flight: the node then receives only the newest. `delivered_at` is set after the build and before fan-out, and older rows are stamped too. A digest-corrupted revision (trigger disabled by the test as superuser) is not sent. Apply timeout closes the stream. Retry (D3, §5.2 step 6): a fake node NACKs `RELOAD_BUSY`, `PREPARE_TIMEOUT` or `NOT_READY` and the same snapshot is resent on the same stream after 1 s, 2 s, 4 s … (capped at 60 s) until it ACKs; a `GENERATION_STALE`, `RESTART_REQUIRED` or mixed NACK is never resent; a newer revision is sent at once and restarts the backoff; a restore that removed the NACKed revision cancels its retry. |
| Reconnect | Distributor killed: the node keeps serving and stays ready. Backoff delays are within the §10 bounds (Rust unit test with an injected clock). Two publishes while the distributor is down, then restart: the node receives only the newest and converges. Unregistered, then registered, then SIGHUP: connects at once. |
| Mixed capabilities | A real node plus a fake node whose Hello lacks `lua_plugins`, then publish a document with a plugin: the real node ACKs; the fake node gets no snapshot and shows `incompatible` with `missing_capabilities: ["lua_plugins"]`. A fake CP sending `required_capabilities: ["unknown_cap"]`: `CAPABILITY_MISSING` from the real node. The `capabilities.py` names are a subset of a real node's list. |
| Rotation | Certificate and key files replaced (same SAN, new serial), then SIGHUP: new stream with the new serial in `/nodes`, same pid, no traffic gap. Without SIGHUP the new serial is used at the next reconnect. A re-read with a mismatched key or another node id: the old pair is kept and `identity_reload_failed` is logged. |
| Admin API | Node-identity CRUD for each role (create: global admin only; read, update, delete: admin, set-scoped); audit rows for every mutation; immutable `set_id`. `fence`: epoch rule (including the `max` with a reported epoch), concurrency with publish, audit. `/nodes`: shape, paging, `converged`, the 90 s `connected` rule. Migration `0002`: fresh apply, backfill, triggers. |
| E2E | `tests/integration/test_distribution.py` and `test_fencing.py` run a real `gatewayd --managed`, the real Admin API and the real distributor against PostgreSQL 17 from `initdb`, with the test CA. They cover enroll, publish, ACK, NACK, restart, reconnect and fence end to end. |
| No secrets | The C1 canary plus a node private key never appear in distributor logs, node stderr, `/v1/status`, `/nodes`, `node_status` or `audit_log`. |

**Rust unit tests.** The fencing table (every row in §6), envelope checks, backoff bounds with a seeded RNG, SAN parsing, the bootstrap schema, and managed `restart_required`.

## 12. CI

- **`control-plane.yml`** also triggers on `crates/gateway-distribution/**`, `tools/proto-gen/**`, `contracts/proto/**` and the three new `tests/integration` files; builds `gatewayd`, runs the Python suite, then the two E2E files; regenerates the Python proto code and fails on `git diff --exit-code` or on any untracked file in the generated directory (`git status --porcelain --untracked-files=all`).
- **`rust.yml`** runs `scripts/check-tls-backend.sh`; regenerates the Rust proto code (`cargo run -p proto-gen`) and fails on a diff or an untracked file in the generated directory; its integration pytest run passes `--ignore` for the two E2E files, which need PostgreSQL. No test is skipped: each runs in exactly one workflow.

The existing hardening (pinned actions, `contents: read`, `persist-credentials: false`) applies.

## 13. Out of scope, source notes and risks

**Out of scope.** See §1. Also not in C2: per-certificate pinning; distributor metrics; a managed systemd unit beyond the `ExecReload` line and the `READY=1` rule; `docs/runbooks/managed.md` (C3).

**Source notes** (owner decisions of 2026-12-14 override older text):
- IP C2 lists `crates/gateway-runtime/src/distribution.rs` and `gateway_control/distribution.py`. C2 uses a new crate, which keeps tonic and prost out of the Pingora adapter, and the package `gateway_control/distributor/`.
- TD §10's `GET /v1/sets/{set_id}/nodes` becomes C1-style `/api/v1/deployment-sets/{id}/nodes`.
- TD §11 and the proto comment expect a `gateway.runtime/v1alpha1+json` payload. C2 ships native canonical bytes instead, so the bytes C1 validated and hashed are exactly the bytes nodes compile. The runtime IR format stays reserved for K1.
- TD §11's 24 h static-route TTL during an outage is C3's staleness policy. In C2 a disconnected node serves with no TTL.
- TD §11 ACKs a duplicate generation and hash idempotently, while the owner rule "refuses" it. §6 rule 6 does both: it refuses to re-apply, and it ACKs.
- TD §22's "enroll scoped cert" is operator-provisioned in v0.2.

**Risks.**
- **Revocation.** Deleting a registration refuses that node id, but a stolen certificate for a re-registered id works until it expires. There is no CRL or OCSP, so the README recommends certificates valid for at most 30 days.
- **In-memory fencing state.** After a node restart any valid snapshot is accepted, until C3's disk cache.
- **Capability mapping drift.** The Python mapping can drift from Rust. The node check is the final authority, and the subset test catches renames.
- **Single distributor.** It is a single point for updates, not for traffic: nodes keep serving. HA is E9.
- **Connections before TLS (owner decision OD3, security review M2).** grpc.aio has no accept hook, so the distributor cannot cap connections before the handshake; the 5 s handshake timeout (§7.1) only shortens how long each is held. The operator docs require the port to be reachable only from node networks, a per-source connection limit and `LimitNOFILE=65536`. A real cap in front of TLS comes with distributor HA in E9.
- **Snapshot paths (owner decision OD4, security review L3, accepted).** A snapshot can name any local file path the `gateway` user can read (listener key and certificate files, backend `ca_file`, `plugin_root`, whose Lua runs), chosen in managed mode by a control-plane publisher. Accepted for C2 (`User=gateway`, `ProtectSystem=strict`, an authenticated admin publishes); C3 adds a bootstrap `files.allowed_roots` list (NACK outside it) next to secret bundles.
- **Manual restarts.** Restart-required changes need a manual node restart. The `/nodes` view makes them visible (`last_result.errors[].code = RESTART_REQUIRED`).
- **Verify before coding:** tonic accepts an `https` URI with a custom connector and no TLS feature, and its `:scheme` interoperates with grpc.aio (option C is the fallback); the grpcio auth-context key that carries the PEM; the exact tonic feature names in the pinned release; `protox` handles `control.proto`; Pingora `Server::run` can start after the admin and metrics threads have served for minutes.

## 14. Definition of done

- `gatewayd serve --managed` and `check --managed` behave as in §3, and the bootstrap schema is committed under `contracts/config/`.
- `gateway-control distributor` runs from the hash-pinned lock, and migration `0002` applies on top of C1.
- Every §11 case passes locally (PostgreSQL 17 from `initdb`, the test CA, a real `gatewayd`) and in CI, with no skips. `check-tls-backend.sh` and both proto drift checks are clean.
- `control.proto` has comment changes only. The no-secrets test passes for logs, status, the API and the database.
- The `gatewayd` README documents managed mode, the bootstrap file, identity rotation (SIGHUP, reconnect, expiry), `RESTART_REQUIRED` handling and readiness before the first snapshot; `python/control-plane/README.md` documents the `distributor` section, node registration, `fence` and the nodes view.
- `docs/PROJECT_STRUCTURE.md` matches §2.
- A final whole-branch review is clean.
