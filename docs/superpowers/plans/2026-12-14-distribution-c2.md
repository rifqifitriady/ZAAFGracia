# Control Plane C2 (mTLS snapshot distribution and node enrollment) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Connect managed `gatewayd` nodes to the control plane: `gatewayd serve --managed BOOTSTRAP.json` opens one mTLS gRPC stream to a new `gateway-control distributor` process, proves its identity with an operator-issued certificate, receives the newest snapshot of its deployment set, applies it through the V6 reload pipeline and answers ACK or NACK, while the control plane records per-node convergence.

**Architecture:** Rust: a new crate `crates/gateway-distribution` (bootstrap, identity, OpenSSL connector, envelope and fencing checks, backoff, the client thread) uses `tonic` with no TLS feature over our own OpenSSL connector, so OpenSSL stays the only TLS backend; `gateway-runtime` gains `Reloader::apply_bytes`, and `apps/gatewayd/src/managed.rs` wires managed startup and implements the `Apply` trait. Python: a `gateway_control.distributor` package on `grpc.aio` beside the C1 Admin API, sharing its config file and PostgreSQL 17 database (migration `0002_distribution.sql`), woken by `LISTEN`/`NOTIFY` plus a 5 s poll; the Admin API gains the node registry, `fence` and the nodes view. Generated proto code is checked in for both languages and checked for drift in CI.

**Tech Stack:** Rust 1.99.1, `tonic` 0.14.9 (features `channel`, `codegen`), `prost` 0.14.6, `tonic-prost` 0.14.9, `openssl` 0.10 + `tokio-openssl` 0.6 (already in the tree), `protox` 0.10.0 and `tonic-prost-build` 0.14.9 (build tool only); Python ≥ 3.12, `grpcio` 1.85.4, `protobuf` 7.36.2, `grpcio-tools` 1.85.4 (codegen only), C1's FastAPI/psycopg stack; PostgreSQL 17.

**Spec:** `docs/superpowers/specs/2026-12-14-distribution-c2-design.md` (commit b143526, approved by the owner on 2026-12-14). **Builds on:** C1 (`docs/superpowers/specs/2026-12-14-control-plane-c1-design.md`, plan `docs/superpowers/plans/2026-12-14-control-plane-c1.md`). C2 starts after C1 is merged; every C1 name used below is the one the C1 plan defines.

## Global Constraints

Every task's requirements include this section. Values are exact.

**Scope (spec §1, §13)**
- Out of scope: canary rollout and rollback (C3); secret bundles (C3); disk cache and offline restart (C3); route TTL / staleness policy (C3); automatic or bootstrap-token enrollment; certificate revocation lists; distributor HA and leader election (E9); managed console UI (U3-managed); hot listener changes; listener-certificate hot rotation; per-certificate pinning; distributor metrics; a managed systemd unit beyond the `ExecReload` line and the `READY=1` rule; `docs/runbooks/managed.md`.
- Commit messages end with exactly `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Add only the files a task names; never `git add -A`.

**Dependencies**
- Rust: `tonic` and `prost` pinned with `=` like Pingora, `default-features = false`, only the client channel, codegen and prost features, never a feature whose name starts with `tls`. One TLS backend (ADR-002): `scripts/check-tls-backend.sh` runs `cargo tree -p gatewayd -e normal --target all -i <crate>` for `rustls`, `ring`, `aws-lc-rs`, `aws-lc-sys`, `native-tls`, `boring` and `boring-sys`; each must report no match. `tools/proto-gen` is a workspace member with `publish = false` that no shipped crate depends on; no `protoc` at build time.
- Every new crate version and Python pin was published on or before 2026-11-30 (at least two weeks old; the C1 lock uses the same cut-off).
- Python: new runtime dependencies `grpcio==1.85.4` and `protobuf==7.36.2`; `grpcio-tools==1.85.4` only to generate code (extra `codegen`). All hash-pinned in `requirements.lock` like C1.
- Proto: comment-only changes to `contracts/proto/gateway/control/v1/control.proto`; no field, number, name or type changes. Generated code checked in: `crates/gateway-distribution/src/proto/gateway.control.v1.rs` and `python/control-plane/src/gateway_control/proto/gateway/control/v1/{control_pb2,control_pb2_grpc}.py`.

**Node: managed mode (spec §3)**
- `gatewayd serve` takes exactly one of `--config FILE` or `--managed FILE`; both or neither is exit 2. `gatewayd check --managed FILE [--output json]` validates the bootstrap and loads the identity with no network access.
- Bootstrap (`contracts/config/managed-bootstrap-v1alpha1.schema.json`, JSON Schema 2020-12, `additionalProperties: false` everywhere, file cap 64 KiB): `/apiVersion` const `gateway.example.org/v1alpha1`; `/kind` const `ManagedBootstrap`; `/control_plane/endpoint` required `https://<host>:<port>` with an explicit port, no path, query or userinfo, ≤ 255 chars; `/control_plane/server_name` optional, default the endpoint host; `/identity/{certificate_file,private_key_file,ca_file}` required absolute paths, key file mode `mode & 0o007 == 0`; `/admin/socket_path` and `/telemetry/metrics_address` required, same rules as the native fields.
- Startup exit codes: bootstrap unreadable 3; schema-invalid 1 `BOOTSTRAP_INVALID` with pointers; identity file unreadable 3 `IDENTITY_UNAVAILABLE`; unparseable identity, key/certificate mismatch, world-accessible key file, or not exactly one `zaaf://node/` SAN 1 `IDENTITY_INVALID`; admin socket or metrics bind failure 3. An expired or not-yet-valid certificate logs `identity_expired` at `warn` and is not fatal.
- Node id: the single URI SAN `zaaf://node/<node-id>`, `^[a-z0-9][a-z0-9-]{0,62}$`. Identity re-read at every connection attempt and on SIGHUP (closes the stream, reconnects at once, backoff reset); a re-read must pass every startup check and keep the startup node id (`IDENTITY_CHANGED`), else `identity_reload_failed` and the old pair is kept.
- Before the first snapshot: `READY=1` once the admin socket is up; no listener bound; `GET /health/ready` 503 `{"ready":false,"reasons":["no_snapshot"]}`; `/v1/status` `generation: 0`, `config_sha256: null`, `managed.state: "waiting_for_snapshot"`; `POST /v1/reload` 409 `MANAGED_MODE`; SIGTERM/SIGINT closes the stream and exits 0 within 1 s. A bad first snapshot is NACKed and the node keeps waiting. ACK of the first snapshot only once every listener accepts (35 s, else exit 3 `LISTENER_UNAVAILABLE`, no ACK).
- Later snapshots: `Reloader::apply_bytes(Trigger::Managed, bytes)` on the `managed-apply` thread. Outcomes: `Applied` → ACK; `Invalid(problems)` → those problems; `RestartRequired(problems)` → `RESTART_REQUIRED` (always NACKed in managed mode; no policy overrides it); `Timeout` → `PREPARE_TIMEOUT`; `Busy` → `RELOAD_BUSY`; `ShuttingDown` → `SHUTTING_DOWN`; `Internal` → `INTERNAL`.
- The bootstrap owns `spec.admin.socket_path` and `spec.telemetry.metrics_address`; different snapshot values log one `managed_field_ignored` `warn` per pointer and per apply.
- Readiness reasons: closed set `no_snapshot`, `listeners_not_accepting`, `shutting_down`. Capability list gains `managed` (13 in total, with E3's `upstream_health`). Metrics: gauges `managed_connected`, `managed_epoch`, `managed_generation`; counters `managed_apply_total{result="ack|nack"}`, `managed_reconnects_total`.

**gRPC client (spec §4, §5, §10)**
- Connector: TCP + OpenSSL, 10 s total for TCP plus TLS, certificate chain and key checked with `check_private_key`, `ca_file` the only trust store, peer and host-name verification against `server_name`, ALPN `h2` required, minimum TLS 1.2, own current-thread runtime on thread `managed-client`. Message caps: decode 8 MiB, encode 256 KiB.
- `Hello`: `node_id` from the certificate; `deployment_set_id` empty; `runtime_version` = `CARGO_PKG_VERSION`; `supported_payload_formats` `["gateway.example.org/v1alpha1+json"]`; `capabilities` the `/v1/status` list; `active_revision` unset before the first apply.
- Heartbeat both ways every 10 s; nothing received for 30 s closes the stream. Backoff after the n-th consecutive failed or ended stream: `uniform(0.5·b, b)`, `b = min(60 s, 1 s · 2^(n−1))`; reset after a stream stayed open 60 s, and on SIGHUP. `PERMISSION_DENIED` and `UNAUTHENTICATED` use the same schedule, logged at `error`.
- Envelope NACK codes: `ENVELOPE_INVALID`, `PAYLOAD_FORMAT_UNSUPPORTED`, `PAYLOAD_TOO_LARGE` (over 4,194,304 bytes), `PAYLOAD_DIGEST_MISMATCH`, `SECRETS_UNSUPPORTED`, `RUNTIME_TOO_OLD`, `CAPABILITY_MISSING` (one per missing name, pointer `/required_capabilities/<i>`). `ApplyError`: code ≤ 64, pointer ≤ 512, message ≤ 512 chars, at most 200 entries, never values, keys or payload.
- Fencing (§6, A active, S incoming): no A → accept; source differs → `SOURCE_CHANGED`; `S.epoch < A.epoch` → `EPOCH_STALE`; higher epoch → accept at any generation; same epoch lower generation → `GENERATION_STALE`; same epoch and generation and sha → ACK with A, no re-apply; same epoch and generation, other sha → `GENERATION_CONFLICT` plus `error` event `generation_conflict` with both hashes; higher generation → accept. A NACK never changes A; A is in memory only.

**Distributor (spec §5.2, §7)**
- `gateway-control distributor --config FILE`; exit 0 ok, 2 invalid config or no `distributor` section, 3 database unreachable within 10 s or schema not at the latest migration. Config `distributor` object: `listen.address` (default `127.0.0.1:8471`, always TLS with a required client certificate), `tls_cert_file`, `tls_key_file` (mode 0600 or 0400), `client_ca_file` (all required), `health_address` (default `127.0.0.1:8472`, `GET /health/live` 200, `GET /health/ready` 200 or 503 with `reasons[]` from `database_unavailable`, `listen_unavailable`). `serve` ignores the object.
- Fixed constants: 5 s poll; 10 s / 30 s heartbeat; 10 s Hello; 120 s apply; 1000 streams; gRPC receive cap 256 KiB, send cap 8 MiB. Pool min 2, max 5, plus one `LISTEN` connection. Startup: schema check; `UPDATE node_status SET connected = false`; drain the outbox backlog; `LISTEN gateway_control_outbox` and `gateway_control_registry`; bind gRPC; ready.
- Checks in order, each ends the RPC with the status and the code as message: TLS chain and validity (handshake); one valid `zaaf://node/` SAN else `UNAUTHENTICATED identity_invalid`; registered else `PERMISSION_DENIED node_not_registered`; `Hello` first within 10 s else `INVALID_ARGUMENT hello_required` / `hello_timeout`; `Hello.node_id` = certificate id else `PERMISSION_DENIED node_id_mismatch`; ≤ 1000 streams else `RESOURCE_EXHAUSTED too_many_streams`. A newer stream for the node closes the older with `ABORTED superseded`. Live closes: `PERMISSION_DENIED node_not_registered` (≤ 1 s via NOTIFY, ≤ 60 s via re-check), `UNAUTHENTICATED certificate_expired`, `UNAVAILABLE shutting_down`, `UNAVAILABLE heartbeat_timeout`, `DEADLINE_EXCEEDED apply_timeout`, `INVALID_ARGUMENT unexpected_hello`.
- Newest snapshot at once on every new stream; one unacknowledged snapshot per stream, only the newest pending one is sent next; an `ApplyResult` for another `snapshot_id` is logged `apply_result_unexpected` and ignored. Snapshot: `source_id` `control-plane:<set_id>`, `epoch` decimal, `snapshot_id` `<set_id>/<epoch>/<generation>`, `payload_sha256` = C1 `content_sha256`, payload = C1 canonical bytes, `secrets` empty, `max_stale_seconds` 0, `minimum_runtime_version` empty.
- Outbox pass: one transaction per claim; `claim(conn, 100)`; highest generation per set; verify `sha256(document) == content_sha256`; install in memory; `mark_delivered`; commit; then fan-out. `delivered_at` = the distributor took responsibility, not a node ACK. A digest mismatch leaves the row undelivered, logs `revision_digest_mismatch` at `error`, sends nothing. Each pass re-reads the epochs of cached sets. Latency: ≤ 2 s from publish commit with NOTIFY, ≤ 7 s with notifications lost.
- Compatibility: `required_capabilities` from the document (`routing`, `managed`; `https_listeners`, `upstream_tls`, `jwt`, `local_rate_limit`, `lua_plugins`, `upstream_health` when used); an incompatible node gets no snapshot and is `incompatible` with `missing_capabilities`. No gate on `runtime_version`.
- Logs (JSON lines): `stream_opened`, `stream_refused`, `stream_closed{code}`, `snapshot_sent`, `apply_result{status, error_codes}`, `outbox_processed`, `revision_digest_mismatch`. Never a payload, certificate PEM, key, DSN or `ApplyError.message`.

**Data and Admin API (spec §8, §9)**
- `0002_distribution.sql`: `set_epochs` (epoch ≥ 1, backfilled 1, `AFTER INSERT` trigger on `deployment_sets`, only increasing, no delete); `node_identities` (`node_id` PK pattern above, `set_id` FK immutable, `description` ≤ 256, INSERT/DELETE `pg_notify('gateway_control_registry', node_id)`); `node_status` (columns of spec §8, FK `ON DELETE CASCADE`, written only by the distributor). `serve` and `distributor` require schema version 2.
- Routes: `GET/POST /api/v1/node-identities`, `GET/PUT/DELETE /api/v1/node-identities/{node_id}` (admin on the set; `limit` default 100 max 500, `next_after`; 409 `node_identity_exists`, 404 `node_identity_not_found`, 409 `node_identity_set_immutable`, invalid id 422 `request_invalid`); `POST /api/v1/deployment-sets/{id}/fence` (admin; set lock, `lock_timeout` 5 s → 503 `set_busy` + `Retry-After: 1`; epoch = max(current, highest reported) + 1; audit; NOTIFY; 200 `{set_id, epoch, previous_epoch}`); `GET /api/v1/deployment-sets/{id}/nodes` (viewer; `connected` only with `last_seen_at` within 90 s).
- Audit actions `node_identity.create`, `node_identity.update`, `node_identity.delete`, `deployment_set.fence`; `details` allow-list gains `node_id`, `epoch`, `previous_epoch`; `description` never in `details`.

**Tests and CI (spec §11, §12)**
- Fixtures: PostgreSQL 17 from `initdb` (or `GATEWAY_CONTROL_TEST_DSN`), the fake OIDC issuer, a runtime test CA plus an untrusted one, a real `gatewayd` (`$ZAAF_GATEWAYD` / `$GATEWAYD_BIN` or `target/release/gatewayd`; missing fails, never skips). No test is skipped; each runs in exactly one workflow.
- `control-plane.yml` also triggers on `crates/gateway-distribution/**`, `tools/proto-gen/**`, `contracts/proto/**` and `tests/integration/**`; builds `gatewayd`, runs the Python suite, then the two E2E files; regenerates the Python proto code and fails on `git diff --exit-code`. `rust.yml` runs `scripts/check-tls-backend.sh`, regenerates the Rust proto code (`cargo run -p proto-gen`) and diffs it, runs the interop proof, and passes `--ignore` for the two E2E files. Hardening as in the existing workflows: actions pinned by full SHA, `persist-credentials: false`, `permissions: contents: read`, `timeout-minutes` on every job.

## Plan decisions beyond the spec text

1. **The spike was run while planning.** `tonic` 0.14.9 with `default-features = false, features = ["channel", "codegen"]` over the connector in Task 1 held a bidirectional `Connect` stream against a Python `grpc.aio` server requiring client certificates (`https` endpoint, so tonic sends `:scheme https`; ALPN `h2`; the server read the client certificate from auth-context key `x509_pem_cert`). Without a `_tls-any` feature tonic skips its `HttpsUriWithoutTlsSupport` check, so an `https` URI with a custom connector works. `protox` 0.10.0 compiles `control.proto`. The whole plan was then materialised against `main` at b143526 plus the C1 code: `cargo fmt/clippy/test --workspace` clean, 536 Python tests and the 16 end-to-end tests passed on macOS with PostgreSQL 17. Task 1 keeps the proof as a test.
2. **Fallback.** If Task 1 Step 5 fails at execution time (a changed release), stop and report BLOCKED with the output. The fallback is spec §4 option C (hand-written gRPC over `h2` 0.4); it replaces only `connector.rs`'s caller in `client.rs` (`Client::stream`), so no other task changes.
3. **Envelope order:** secrets, payload format, size, set id, revision fields, minimum runtime version, digest; then fencing; then `CAPABILITY_MISSING`. The first failing check decides the NACK.
4. **`Apply` and events.** `gateway-distribution` cannot use `gateway_runtime::emit` (no Pingora dependency), so `client::spawn` takes an `Events` callback besides the `Apply` trait; `managed.rs` routes it to `gateway_runtime::emit`.
5. **One `AdminState` for both modes:** `reloader` and `listeners` become `OnceLock`s set when the first generation serves; `managed: Option<Arc<ManagedStatus>>`. Standalone sets them before serving, so standalone behaviour is unchanged. `/v1/status` gains `managed` (`null` in standalone).
6. **`serve.rs` split:** `prepare_first` (listener TLS, plugins, panic hook, probes, `Snapshot::prepare`) and `serve_generation` (JWKS, store, tracker, janitor, reloader, admin, metrics, Pingora) are shared by standalone and the first managed snapshot; `spawn_readiness` takes an `on_ready` callback (systemd for standalone, the first ACK for managed). `LISTENER_UNAVAILABLE` joins the exit-3 codes of `exit_code` (it already exited 3).
7. **Labelled counter.** `gateway-telemetry` gains `Metrics::register_labelled_counter` for `managed_apply_total{result}`.
8. **`outbox.claim` gains `after: int = 0`** (C1 signature unchanged for callers): a pass steps past rows it could not deliver (digest mismatch), so one corrupt set never hides other sets' rows.
9. **Port 0.** `distributor.listen.address` and `health_address` accept port 0 (tests); the bound gRPC port is logged in `distributor_listening{port}`.
10. **`GET .../nodes` shape:** `{desired: {set_id, epoch, generation, content_sha256}, summary: {registered, connected, converged, nacked}, items: [...], next_after}`; `nacked` counts nodes whose last result is a NACK. An invalid `node_id` in a path is 422 with pointer `""` (C1 decision 13); in a body, pointer `/node_id`.
11. **Incompatible format.** A Hello without `gateway.example.org/v1alpha1+json` is `incompatible` with `missing_capabilities` `["payload_format", ...]`.
12. **Three nodes on one host** cannot bind one document's listener, so the fan-out test runs one real `gatewayd` and two `FakeNode`s (Python gRPC clients) in one set; traffic switching is checked on the real node.
13. **E2E helpers.** Besides the spec's three files, `tests/integration/control_plane.py` holds the harness (processes, node wrapper) shared by both E2E files; `python/control-plane/tests/pgcluster.py` holds the PostgreSQL 17 starter shared by `tests/conftest.py` and the harness; `python/control-plane/tests/fake_node.py` is the Python node used by distributor tests and the mixed-capabilities E2E. The E2E files run in the control-plane venv plus `tests/integration/requirements.txt`.
14. **The interop proof** (`crates/gateway-distribution/tests/interop.rs`) needs Python with `grpcio`; it is `#[ignore]` in a plain `cargo test` and rust.yml runs it with `--ignored` and `ZAAF_INTEROP_PYTHON` pointing at the end-to-end venv.

## File map

| File | Responsibility | Task |
|---|---|---|
| `Cargo.toml`, `Cargo.lock`, `tools/proto-gen/{Cargo.toml,src/main.rs}` | workspace members, pins, Rust codegen | 1 |
| `contracts/proto/gateway/control/v1/control.proto` | comment-only changes | 1 |
| `crates/gateway-distribution/{Cargo.toml,src/lib.rs,src/connector.rs,src/proto/gateway.control.v1.rs}` | crate, OpenSSL connector, generated code | 1 (lib.rs grows in 2, 3, 5) |
| `crates/gateway-distribution/tests/{interop.rs,interop_server.py}` | the spike as a test | 1 |
| `scripts/check-tls-backend.sh`, `.github/workflows/rust.yml` | one TLS backend; CI | 1 (rust.yml again in 12) |
| `contracts/config/managed-bootstrap-v1alpha1.schema.json`, `crates/gateway-distribution/src/{bootstrap,identity}.rs` | bootstrap, identity | 2 |
| `crates/gateway-distribution/src/{envelope,fence,backoff}.rs` | envelope checks, fencing, backoff | 3 |
| `crates/gateway-runtime/src/{reload,restart,lib}.rs` | `apply_bytes`, `Trigger::Managed`, managed restart check | 4 |
| `crates/gateway-distribution/src/{status,client}.rs` | managed status, client thread | 5 |
| `apps/gatewayd/{Cargo.toml,src/{cli,main,check,config_file,serve,admin,sighup,managed}.rs,tests/managed_cli.rs}`, `crates/gateway-telemetry/src/metrics.rs` | managed mode in `gatewayd` | 6 |
| `python/control-plane/{pyproject.toml,requirements.lock,scripts/gen_proto.sh}`, `src/gateway_control/proto/**`, `src/gateway_control/{settings,logs}.py`, `.github/workflows/control-plane.yml` | deps, Python codegen, config section | 7 (yml again in 12) |
| `src/gateway_control/migrations/0002_distribution.sql` | schema | 8 |
| `src/gateway_control/{nodes,audit,app}.py`, `src/gateway_control/store/{epochs,node_identities,node_status}.py` | registry, fence, nodes view | 9 |
| `src/gateway_control/distributor/{__init__,identity,capabilities,snapshots,outbox_consumer}.py`, `src/gateway_control/store/outbox.py` | distributor data path | 10 |
| `src/gateway_control/distributor/{sessions,status,health,server}.py`, `src/gateway_control/cli.py` | streams and the process | 11 |
| `python/control-plane/tests/{pgcluster,fake_node}.py`, `tests/integration/{control_plane,fake_control_plane,test_fencing,test_distribution,pki}.py` | test infrastructure and E2E | 10–12 |
| `README.md`, `python/control-plane/README.md`, `docs/PROJECT_STRUCTURE.md` | documentation | 13 |

`src/…` and `tests/…` paths in Python tasks are relative to `python/control-plane/` unless they start with `tests/integration/`.

## Common commands

Rust, from the repository root (macOS): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake` (Linux: `libssl-dev`, as in `rust.yml`). Python, from `python/control-plane/` with the C1 venv: `.venv/bin/python -m pytest -q`, with `PG_BIN=/opt/homebrew/opt/postgresql@17/bin` (or `GATEWAY_CONTROL_TEST_DSN`) and a C2 `gatewayd` in `target/release/gatewayd` or `$ZAAF_GATEWAYD`. From Task 6 on, rebuild it after Rust changes: `cargo build --release --locked -p gatewayd`.

Patches: a `diff` block in a step is applied from the repository root by saving it to a file and running `git apply --verbose FILE` (all of them were generated against `main` at b143526 and applied cleanly in that order while planning; `git apply --check FILE` first). If a patch no longer applies because `main` changed there, apply its hunks by hand; never change the intended result. "Insert above `#[cfg(test)]`" means: the code goes at the top of the file, above the test module written in Step 1, separated by one blank line.

Work on a feature branch in an isolated worktree (superpowers:using-git-worktrees), never on `main`. If `git commit` reports an `index.lock`, wait a few seconds and retry; never delete the lock file.

---

### Task 1: Proof spike — tonic over our OpenSSL connector against grpc.aio, codegen and the TLS guard

**Files:**
- Modify: `Cargo.toml` (members, workspace dependency), `Cargo.lock` (generated, then pinned), `contracts/proto/gateway/control/v1/control.proto` (comments only), `.github/workflows/rust.yml`
- Create: `tools/proto-gen/Cargo.toml`, `tools/proto-gen/src/main.rs`
- Create: `crates/gateway-distribution/Cargo.toml`, `crates/gateway-distribution/src/lib.rs`, `crates/gateway-distribution/src/connector.rs`
- Create (generated): `crates/gateway-distribution/src/proto/gateway.control.v1.rs`
- Create: `scripts/check-tls-backend.sh`
- Test: `crates/gateway-distribution/tests/interop.rs`, `crates/gateway-distribution/tests/interop_server.py`

**Interfaces:**
- Consumes: nothing new (`openssl` 0.10 and `tokio-openssl` 0.6 are already in the tree through Pingora).
- Produces:
  - crate `gateway_distribution` with `pub mod proto` (prost messages `NodeMessage`, `ControlMessage`, `Hello`, `Revision`, `Snapshot`, `SecretMaterial`, `ApplyError`, `ApplyResult`, `Heartbeat`, enum `ApplyStatus { Unspecified, Ack, Nack }`, oneof modules `node_message::Payload::{Hello, ApplyResult, Heartbeat}` and `control_message::Payload::{Snapshot, Heartbeat}`, client `proto::configuration_service_client::ConfigurationServiceClient<T>` with `new`, `max_decoding_message_size`, `max_encoding_message_size`, `async connect(impl IntoStreamingRequest<Message = NodeMessage>) -> Result<Response<Streaming<ControlMessage>>, Status>`).
  - `gateway_distribution::connector`: `CONNECT_TIMEOUT: Duration` (10 s), `ssl_connector(chain: &[X509], key: &PKeyRef<Private>, trust: &[X509]) -> Result<SslConnector, ErrorStack>`, `OpenSslConnector::new(tls: SslConnector, server_name: &str)` implementing `tower::Service<http::Uri>` with `Response = TokioIo<SslStream<TcpStream>>`, `Error = io::Error`.
  - `cargo run --locked -p proto-gen` regenerates the Rust proto code; `scripts/check-tls-backend.sh` (exit 0 clean, 1 on a forbidden crate; `TLS_BACKEND_DENYLIST` overrides the list for a self-test).

- [ ] **Step 1: Workspace members and manifests**

Apply to `Cargo.toml`:

```diff
--- a/Cargo.toml
+++ b/Cargo.toml
@@ -5,7 +5,9 @@
     "crates/gateway-lua",
     "crates/gateway-policy",
     "crates/gateway-runtime",
+    "crates/gateway-distribution",
     "crates/gateway-telemetry",
+    "tools/proto-gen",
 ]
 resolver = "3"
 
@@ -23,6 +25,7 @@
 bytes = "1"
 clap = { version = "4.6", features = ["derive"] }
 gateway-config = { path = "crates/gateway-config" }
+gateway-distribution = { path = "crates/gateway-distribution" }
 gateway-lua = { path = "crates/gateway-lua" }
 gateway-policy = { path = "crates/gateway-policy" }
 gateway-runtime = { path = "crates/gateway-runtime" }
```

Create `crates/gateway-distribution/Cargo.toml`:

```toml
[package]
name = "gateway-distribution"
description = "Managed-mode client: mTLS gRPC to the ZAAF Gracia control plane"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
http = "1"
hyper-util = { version = "0.1", default-features = false, features = ["tokio"] }
openssl.workspace = true
serde_json.workspace = true
prost = { version = "=0.14.6", default-features = false, features = ["std", "derive"] }
tokio = { workspace = true, features = ["net", "rt", "sync", "time", "macros"] }
tokio-openssl = "0.6"
tokio-stream = { version = "0.1", default-features = false }
tonic = { version = "=0.14.9", default-features = false, features = ["channel", "codegen"] }
tonic-prost = { version = "=0.14.9", default-features = false }
tower = { version = "0.5", default-features = false, features = ["util"] }
```

Create `tools/proto-gen/Cargo.toml`:

```toml
[package]
name = "proto-gen"
description = "Regenerates the checked-in Rust code for contracts/proto (not shipped)"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish = false

[dependencies]
protox = { version = "=0.10.0", default-features = false }
tonic-prost-build = { version = "=0.14.9", default-features = false }
```

Create `tools/proto-gen/src/main.rs`:

```rust
//! Regenerates `crates/gateway-distribution/src/proto/gateway.control.v1.rs`
//! from `contracts/proto/gateway/control/v1/control.proto`, with `protox`
//! (pure Rust) instead of `protoc`. Run from anywhere:
//! `cargo run --locked -p proto-gen`. CI runs it and fails on a diff.

use std::path::Path;
use std::process::ExitCode;

fn main() -> ExitCode {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let includes = root.join("contracts/proto");
    let out_dir = root.join("crates/gateway-distribution/src/proto");
    let descriptors = match protox::compile(["gateway/control/v1/control.proto"], [&includes]) {
        Ok(descriptors) => descriptors,
        Err(error) => {
            eprintln!("proto-gen: {error}");
            return ExitCode::from(1);
        }
    };
    let generated = tonic_prost_build::configure()
        .build_client(true)
        .build_server(false)
        .build_transport(false)
        .out_dir(&out_dir)
        .compile_fds(descriptors);
    match generated {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("proto-gen: {error}");
            ExitCode::from(1)
        }
    }
}
```

Create `crates/gateway-distribution/src/lib.rs` (the connector module comes in Step 5):

```rust
//! Managed mode (C2): the node side of `ConfigurationService.Connect`.
//! No Pingora dependency: snapshots reach the gateway through the `Apply`
//! trait, implemented in `apps/gatewayd/src/managed.rs`.

/// Generated by `cargo run --locked -p proto-gen` from
/// `contracts/proto/gateway/control/v1/control.proto`; never edit by hand.
#[allow(clippy::all, clippy::pedantic, missing_docs)]
pub mod proto {
    include!("proto/gateway.control.v1.rs");
}
```

- [ ] **Step 2: Resolve and pin the new crates**

New crate versions must be published on or before 2026-11-30. Resolve, then pin the ones that are newer (the list was read from crates.io when this plan was written; the order matters for the `logos` family):

```bash
cargo metadata --format-version 1 > /dev/null
for spec in "hyper 1.13.0" "hyper-util 0.1.21" "sync_wrapper 1.0.2" "tonic-build 0.14.9" \
            "tracing-attributes 0.1.31" "logos 0.16.1" "logos-derive 0.16.1" "logos-codegen 0.16.1"; do
  set -- $spec; cargo update -p "$1" --precise "$2"
done
```

Run under `bash` (zsh does not split `$spec`). Expected: eight `Downgrading` lines, no error. Then check every crate version added to the lock against the cut-off:

```bash
python3 - . <<'EOF'
import json, subprocess, sys, urllib.request
CUTOFF = "2026-11-30"
def packages(text):
    out, name = set(), None
    for line in text.splitlines():
        if line.startswith("name = "): name = line.split('"')[1]
        elif line.startswith("version = ") and name: out.add((name, line.split('"')[1])); name = None
    return out
old = subprocess.run(["git", "show", "main:Cargo.lock"], capture_output=True, text=True).stdout
late = []
for name, version in sorted(packages(open("Cargo.lock").read()) - packages(old)):
    req = urllib.request.Request(f"https://crates.io/api/v1/crates/{name}/{version}", headers={"User-Agent": "zaaf-gracia-crate-age"})
    try:
        created = json.load(urllib.request.urlopen(req))["version"]["created_at"][:10]
    except Exception:
        continue  # a workspace crate
    if created > CUTOFF:
        late.append(f"{name} {version} {created}")
print("\n".join(late) or f"every new crate version was published on or before {CUTOFF}")
sys.exit(1 if late else 0)
EOF
```

Expected: `every new crate version was published on or before 2026-11-30`. If a line is listed, pin that crate to its newest version published on or before the cut-off with `cargo update -p NAME --precise VERSION` and run the check again.

- [ ] **Step 3: Comment-only proto changes and the generated Rust code**

Apply to `contracts/proto/gateway/control/v1/control.proto`:

```diff
--- a/contracts/proto/gateway/control/v1/control.proto
+++ b/contracts/proto/gateway/control/v1/control.proto
@@ -1,8 +1,13 @@
 syntax = "proto3";
 
+// Generated code is checked in: Rust in crates/gateway-distribution/src/proto/
+// (cargo run --locked -p proto-gen) and Python in
+// python/control-plane/src/gateway_control/proto/
+// (python/control-plane/scripts/gen_proto.sh). CI regenerates both and fails
+// on any difference.
+
 package gateway.control.v1;
 
-// Design contract. Generated code is produced during task C2.
 // Client certificate identity authorizes node_id/deployment_set_id; payload
 // fields alone never authorize a deployment set or a new epoch.
 service ConfigurationService {
@@ -26,6 +31,8 @@
 
 message Hello {
   string node_id = 1;
+  // Ignored by the control plane; send empty. The deployment set comes only
+  // from the node registry.
   string deployment_set_id = 2;
   string runtime_version = 3;
   repeated string supported_payload_formats = 4;
@@ -44,7 +51,9 @@
 message Snapshot {
   string deployment_set_id = 1;
   Revision revision = 2;
-  // gateway.runtime/v1alpha1+json; native config has a different API version.
+  // gateway.example.org/v1alpha1+json: native canonical configuration bytes
+  // (used since C2). gateway.runtime/v1alpha1+json stays reserved for the
+  // runtime IR (K1).
   string payload_format = 3;
   bytes runtime_config_json = 4;
   repeated string required_capabilities = 5;
```

Run: `cargo run --locked -p proto-gen`
Expected: exit 0 and a new file `crates/gateway-distribution/src/proto/gateway.control.v1.rs` (about 270 lines, first line `// This file is @generated by prost-build.`, containing `pub mod configuration_service_client`). Never edit it by hand.

Run: `git diff main -- contracts/proto | grep '^[-+][^-+]' | grep -v '^[-+][[:space:]]*//'`
Expected: no output (only comment and blank lines changed).

- [ ] **Step 4: Write the failing interop test**

Create `crates/gateway-distribution/tests/interop_server.py`:

```python
"""grpc.aio mTLS server for `tests/interop.rs` (C2 spec §4 proof).

Usage: interop_server.py DIRECTORY. Writes a CA, a server certificate for 127.0.0.1, a node
certificate with URI SAN zaaf://node/interop-1 and a node certificate from an untrusted CA into
DIRECTORY, starts `ConfigurationService.Connect` on 127.0.0.1:0 and prints one JSON line with the
port. Messages are raw protobuf bytes, so no generated code is needed: every received message is
reported on stdout as hex and answered with ControlMessage{heartbeat{sequence: n}}.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import json
import sys
from pathlib import Path

import grpc
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

METHOD = "/gateway.control.v1.ConfigurationService/Connect"


def varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def heartbeat(sequence: int) -> bytes:
    inner = b"\x08" + varint(sequence)
    return b"\x12" + varint(len(inner)) + inner


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _ca(cn: str) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn)).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _leaf(ca_key, ca_cert, san: x509.GeneralName, usage) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder().subject_name(_name("leaf")).issuer_name(ca_cert.subject).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([san]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM), _pem_key(key)


def write_pki(directory: Path) -> None:
    ca_key, ca_cert = _ca("interop CA")
    other_key, other_cert = _ca("untrusted CA")
    (directory / "ca.pem").write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    files = {
        "server": _leaf(ca_key, ca_cert, x509.IPAddress(ipaddress.ip_address("127.0.0.1")), ExtendedKeyUsageOID.SERVER_AUTH),
        "node": _leaf(ca_key, ca_cert, x509.UniformResourceIdentifier("zaaf://node/interop-1"), ExtendedKeyUsageOID.CLIENT_AUTH),
        "stranger": _leaf(other_key, other_cert, x509.UniformResourceIdentifier("zaaf://node/interop-1"), ExtendedKeyUsageOID.CLIENT_AUTH),
    }
    for label, (cert, key) in files.items():
        (directory / f"{label}.crt").write_bytes(cert)
        (directory / f"{label}.key").write_bytes(key)


async def connect(requests, context: grpc.aio.ServicerContext):
    auth = context.auth_context()
    pem = auth["x509_pem_cert"][0]
    cert = x509.load_pem_x509_certificate(pem)
    uris = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(
        x509.UniformResourceIdentifier
    )
    print(json.dumps({"event": "peer", "uris": uris}), flush=True)
    sequence = 0
    async for message in requests:
        sequence += 1
        print(json.dumps({"event": "received", "hex": message.hex()}), flush=True)
        yield heartbeat(sequence)


async def main(directory: Path) -> None:
    write_pki(directory)
    server = grpc.aio.server()
    handler = grpc.method_handlers_generic_handler(
        "gateway.control.v1.ConfigurationService", {"Connect": grpc.stream_stream_rpc_method_handler(connect)}
    )
    server.add_generic_rpc_handlers((handler,))
    credentials = grpc.ssl_server_credentials(
        [((directory / "server.key").read_bytes(), (directory / "server.crt").read_bytes())],
        root_certificates=(directory / "ca.pem").read_bytes(),
        require_client_auth=True,
    )
    port = server.add_secure_port("127.0.0.1:0", credentials)
    await server.start()
    print(json.dumps({"event": "listening", "port": port}), flush=True)
    await server.wait_for_termination()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
```

Create `crates/gateway-distribution/tests/interop.rs`:

```rust
//! Proof for C2 spec §4 option B: tonic (no TLS feature) over our OpenSSL
//! connector holds a bidirectional `Connect` stream with a Python grpc.aio
//! server that requires a client certificate. `https` endpoint (so tonic
//! sends `:scheme https`), ALPN `h2`, client certificate seen by the server.
//!
//! Needs a Python with `grpcio` and `cryptography`: `$ZAAF_INTEROP_PYTHON`
//! (rust.yml points it at the end-to-end venv). Ignored by a plain
//! `cargo test`; rust.yml runs it with `--ignored`.

use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdout, Command, Stdio};
use std::time::Duration;

use gateway_distribution::connector::{OpenSslConnector, ssl_connector};
use gateway_distribution::proto::configuration_service_client::ConfigurationServiceClient;
use gateway_distribution::proto::{Heartbeat, Hello, NodeMessage, control_message, node_message};
use openssl::pkey::PKey;
use openssl::x509::X509;
use serde_json::Value;
use tonic::transport::Endpoint;

struct Server {
    child: Child,
    stdout: BufReader<ChildStdout>,
    dir: PathBuf,
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Server {
    fn start(name: &str) -> (Server, u16) {
        let python = std::env::var("ZAAF_INTEROP_PYTHON").unwrap_or_else(|_| "python3".into());
        let dir = std::env::temp_dir().join(format!("zaaf-interop-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/interop_server.py");
        let mut child = Command::new(&python)
            .arg(script)
            .arg(&dir)
            .stdout(Stdio::piped())
            .spawn()
            .unwrap_or_else(|e| panic!("cannot run {python}: {e}; set ZAAF_INTEROP_PYTHON"));
        let stdout = BufReader::new(child.stdout.take().unwrap());
        let mut server = Server { child, stdout, dir };
        let line = server.line();
        assert_eq!(line["event"], "listening", "{line}");
        let port = line["port"].as_u64().unwrap() as u16;
        (server, port)
    }

    fn line(&mut self) -> Value {
        let mut text = String::new();
        assert!(
            self.stdout.read_line(&mut text).unwrap() > 0,
            "the interop server exited"
        );
        serde_json::from_str(&text).unwrap()
    }

    fn pem(&self, name: &str) -> Vec<u8> {
        std::fs::read(self.dir.join(name)).unwrap()
    }
}

fn connector(server: &Server, node: &str) -> OpenSslConnector {
    let chain = X509::stack_from_pem(&server.pem(&format!("{node}.crt"))).unwrap();
    let key = PKey::private_key_from_pem(&server.pem(&format!("{node}.key"))).unwrap();
    let trust = X509::stack_from_pem(&server.pem("ca.pem")).unwrap();
    OpenSslConnector::new(ssl_connector(&chain, &key, &trust).unwrap(), "127.0.0.1")
}

fn runtime() -> tokio::runtime::Runtime {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
}

fn hello() -> NodeMessage {
    NodeMessage {
        payload: Some(node_message::Payload::Hello(Hello {
            node_id: "interop-1".into(),
            ..Hello::default()
        })),
    }
}

fn beat(sequence: u64) -> NodeMessage {
    NodeMessage {
        payload: Some(node_message::Payload::Heartbeat(Heartbeat { sequence })),
    }
}

#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn a_bidirectional_stream_works_over_mutual_tls() {
    let (mut server, port) = Server::start("ok");
    let connector = connector(&server, "node");
    let replies = runtime().block_on(async move {
        let channel = Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
            .unwrap()
            .connect_with_connector(connector)
            .await
            .expect("mTLS connect");
        let mut client = ConfigurationServiceClient::new(channel)
            .max_decoding_message_size(8 * 1024 * 1024)
            .max_encoding_message_size(256 * 1024);
        let (tx, rx) = tokio::sync::mpsc::channel(4);
        tx.send(hello()).await.unwrap();
        let mut inbound = client
            .connect(tokio_stream::wrappers::ReceiverStream::new(rx))
            .await
            .expect("Connect opened")
            .into_inner();
        let mut sequences = Vec::new();
        for next in 2..=3 {
            let message = tokio::time::timeout(Duration::from_secs(10), inbound.message())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            match message.payload {
                Some(control_message::Payload::Heartbeat(h)) => sequences.push(h.sequence),
                other => panic!("unexpected {other:?}"),
            }
            tx.send(beat(next)).await.unwrap();
        }
        let last = inbound.message().await.unwrap().unwrap();
        if let Some(control_message::Payload::Heartbeat(h)) = last.payload {
            sequences.push(h.sequence);
        }
        drop(tx);
        sequences
    });
    assert_eq!(replies, [1, 2, 3]);
    let peer = server.line();
    assert_eq!(peer["event"], "peer");
    assert_eq!(peer["uris"], serde_json::json!(["zaaf://node/interop-1"]));
    // The first message the server decoded is the Hello: field 1, node id.
    let first = server.line();
    assert_eq!(first["hex"], "0a0b0a09696e7465726f702d31");
}

#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn a_certificate_from_another_ca_is_refused_in_the_handshake() {
    let (server, port) = Server::start("stranger");
    let connector = connector(&server, "stranger");
    let result = runtime().block_on(async move {
        let channel = Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
            .unwrap()
            .connect_with_connector(connector)
            .await?;
        let mut client = ConfigurationServiceClient::new(channel);
        let (tx, rx) = tokio::sync::mpsc::channel(1);
        tx.send(hello()).await.unwrap();
        client
            .connect(tokio_stream::wrappers::ReceiverStream::new(rx))
            .await
            .map(|_| ())
            .map_err(|status| Box::new(status) as Box<dyn std::error::Error + Send + Sync>)?;
        Ok::<(), Box<dyn std::error::Error + Send + Sync>>(())
    });
    assert!(
        result.is_err(),
        "the server must refuse the untrusted client"
    );
}

#[test]
#[ignore = "needs Python with grpcio; rust.yml runs it with --ignored"]
fn a_server_name_that_does_not_match_is_refused() {
    let (server, port) = Server::start("name");
    let chain = X509::stack_from_pem(&server.pem("node.crt")).unwrap();
    let key = PKey::private_key_from_pem(&server.pem("node.key")).unwrap();
    let trust = X509::stack_from_pem(&server.pem("ca.pem")).unwrap();
    let wrong = OpenSslConnector::new(
        ssl_connector(&chain, &key, &trust).unwrap(),
        "control.example",
    );
    let result = runtime().block_on(async move {
        Endpoint::from_shared(format!("https://127.0.0.1:{port}"))
            .unwrap()
            .connect_with_connector(wrong)
            .await
    });
    assert!(result.is_err());
}
```

The test needs a Python with `grpcio` and `cryptography`; the end-to-end venv has both:

```bash
python3 -m venv .venv-e2e
.venv-e2e/bin/pip install -r tests/integration/requirements.txt
```

Run: `ZAAF_INTEROP_PYTHON=$PWD/.venv-e2e/bin/python cargo test -p gateway-distribution --test interop -- --ignored`
Expected: FAIL to compile with `unresolved import gateway_distribution::connector`.

- [ ] **Step 5: The OpenSSL connector**

Create `crates/gateway-distribution/src/connector.rs`:

```rust
//! The only way this crate reaches the network: TCP plus OpenSSL, handed to
//! tonic as an established TLS stream (spec §4, option B). tonic is built
//! without any TLS feature, so it never sees a certificate or a key.

use std::future::Future;
use std::io;
use std::net::ToSocketAddrs;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Duration;

use http::Uri;
use hyper_util::rt::TokioIo;
use openssl::pkey::{PKeyRef, Private};
use openssl::ssl::{SslConnector, SslMethod, SslVersion};
use openssl::x509::X509;
use openssl::x509::store::X509StoreBuilder;
use tokio::net::TcpStream;
use tokio_openssl::SslStream;

/// TCP connect plus TLS handshake, together.
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// ALPN wire format for exactly `h2`.
const ALPN_H2: &[u8] = b"\x02h2";

/// Builds the client TLS context for one connection attempt: the node's chain
/// and key (checked against each other), `trust` as the only trust store,
/// TLS 1.2 or newer, ALPN `h2`.
pub fn ssl_connector(
    chain: &[X509],
    key: &PKeyRef<Private>,
    trust: &[X509],
) -> Result<SslConnector, openssl::error::ErrorStack> {
    let mut builder = SslConnector::builder(SslMethod::tls_client())?;
    builder.set_min_proto_version(Some(SslVersion::TLS1_2))?;
    let mut store = X509StoreBuilder::new()?;
    for cert in trust {
        store.add_cert(cert.clone())?;
    }
    // Replaces the store `builder()` filled from the system default paths.
    builder.set_cert_store(store.build());
    let (leaf, intermediates) = chain
        .split_first()
        .ok_or_else(openssl::error::ErrorStack::get)?;
    builder.set_certificate(leaf)?;
    for cert in intermediates {
        builder.add_extra_chain_cert(cert.clone())?;
    }
    builder.set_private_key(key)?;
    builder.check_private_key()?;
    builder.set_alpn_protos(ALPN_H2)?;
    Ok(builder.build())
}

/// A `tower::Service<Uri>` for `Endpoint::connect_with_connector`.
#[derive(Clone)]
pub struct OpenSslConnector {
    tls: Arc<SslConnector>,
    server_name: Arc<str>,
}

impl OpenSslConnector {
    pub fn new(tls: SslConnector, server_name: &str) -> Self {
        Self {
            tls: Arc::new(tls),
            server_name: Arc::from(server_name),
        }
    }
}

fn other(message: &'static str) -> io::Error {
    io::Error::other(message)
}

impl tower::Service<Uri> for OpenSslConnector {
    type Response = TokioIo<SslStream<TcpStream>>;
    type Error = io::Error;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, io::Error>> + Send>>;

    fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), io::Error>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, uri: Uri) -> Self::Future {
        let tls = Arc::clone(&self.tls);
        let server_name = Arc::clone(&self.server_name);
        Box::pin(async move {
            let host = uri.host().ok_or_else(|| other("endpoint has no host"))?;
            let host = host
                .trim_start_matches('[')
                .trim_end_matches(']')
                .to_string();
            let port = uri
                .port_u16()
                .ok_or_else(|| other("endpoint has no port"))?;
            let attempt = async move {
                let addresses: Vec<_> = tokio::task::spawn_blocking(move || {
                    (host.as_str(), port)
                        .to_socket_addrs()
                        .map(Iterator::collect::<Vec<_>>)
                })
                .await
                .map_err(|_| other("name resolution failed"))??;
                let mut last = other("endpoint resolved to no address");
                let mut tcp = None;
                for address in addresses {
                    match TcpStream::connect(address).await {
                        Ok(stream) => {
                            tcp = Some(stream);
                            break;
                        }
                        Err(error) => last = error,
                    }
                }
                let tcp = tcp.ok_or(last)?;
                tcp.set_nodelay(true)?;
                let ssl = tls
                    .configure()
                    .and_then(|c| c.into_ssl(&server_name))
                    .map_err(io::Error::other)?;
                let mut stream = SslStream::new(ssl, tcp).map_err(io::Error::other)?;
                Pin::new(&mut stream)
                    .connect()
                    .await
                    .map_err(|e| io::Error::other(e.to_string()))?;
                if stream.ssl().selected_alpn_protocol() != Some(b"h2") {
                    return Err(other("the control plane did not select ALPN h2"));
                }
                Ok(TokioIo::new(stream))
            };
            tokio::time::timeout(CONNECT_TIMEOUT, attempt)
                .await
                .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "connect timed out"))?
        })
    }
}
```

In `crates/gateway-distribution/src/lib.rs`, add above the `proto` module:

```rust
pub mod connector;

```

Run: `ZAAF_INTEROP_PYTHON=$PWD/.venv-e2e/bin/python cargo test -p gateway-distribution --test interop -- --ignored`
Expected: `test result: ok. 3 passed` (grpc's own `ssl_transport_security` log lines for the two refused handshakes are expected on stderr).

If this step fails (a changed release behaves differently from the one verified while planning), stop and report BLOCKED with the full output; do not enable any tonic TLS feature. The fallback (spec §4 option C) is decided by the controller.

- [ ] **Step 6: The TLS-backend guard**

Create `scripts/check-tls-backend.sh` (mode 0755: `chmod +x scripts/check-tls-backend.sh`):

```bash
#!/usr/bin/env bash
# One TLS backend for gatewayd (ADR-002, C2 spec §4): OpenSSL only. Fails when rustls, ring,
# aws-lc, native-tls or BoringSSL bindings appear anywhere in gatewayd's normal dependency tree,
# on any target. `cargo tree -i` exits 101 with "did not match any packages" when the crate is
# absent; any other result is a failure. TLS_BACKEND_DENYLIST replaces the list (self-test only).
set -euo pipefail
cd "$(dirname "$0")/.."
status=0
for crate in ${TLS_BACKEND_DENYLIST:-rustls ring aws-lc-rs aws-lc-sys native-tls boring boring-sys}; do
  if out=$(cargo tree --locked -p gatewayd -e normal --target all -i "$crate" 2>&1); then
    echo "forbidden TLS crate in gatewayd's dependency tree: $crate" >&2
    echo "$out" >&2
    status=1
  elif ! grep -q "did not match any packages" <<<"$out"; then
    echo "cargo tree failed while checking $crate:" >&2
    echo "$out" >&2
    status=1
  fi
done
if [ "$status" -eq 0 ]; then
  echo "gatewayd has one TLS backend (OpenSSL)"
fi
exit "$status"
```

Run: `scripts/check-tls-backend.sh`
Expected: `gatewayd has one TLS backend (OpenSSL)`, exit 0.

Run: `TLS_BACKEND_DENYLIST=openssl scripts/check-tls-backend.sh; echo "exit=$?"`
Expected: `forbidden TLS crate in gatewayd's dependency tree: openssl`, the inverse tree, `exit=1` (the detection path works).

Run: `for c in rustls ring aws-lc-rs aws-lc-sys native-tls boring boring-sys; do cargo tree --locked -p gateway-distribution -e normal --target all -i $c 2>&1 | head -1; done`
Expected: seven `error: package ID specification ... did not match any packages` lines (`gatewayd` depends on the crate from Task 6 on; the script then covers it).

- [ ] **Step 7: CI**

In `.github/workflows/rust.yml`, add to both `paths:` lists (after `"crates/**"`):

```yaml
      - "tools/**"
      - "scripts/check-tls-backend.sh"
      - "contracts/proto/**"
```

Replace

```yaml
  verify:
    name: Linux ${{ matrix.arch }}
    runs-on: ${{ matrix.runner }}
```

with

```yaml
  verify:
    name: Linux ${{ matrix.arch }}
    runs-on: ${{ matrix.runner }}
    timeout-minutes: 60
```

Replace

```yaml
      - name: Lint
        run: cargo "+$RUST_TOOLCHAIN" clippy --workspace --all-targets --locked -- -D warnings
```

with

```yaml
      - name: Lint
        run: cargo "+$RUST_TOOLCHAIN" clippy --workspace --all-targets --locked -- -D warnings
      - name: One TLS backend (OpenSSL)
        run: scripts/check-tls-backend.sh
      - name: Generated Rust proto code is current
        run: |
          cargo "+$RUST_TOOLCHAIN" run --locked -p proto-gen
          git diff --exit-code -- crates/gateway-distribution/src/proto
```

Replace

```yaml
      - name: End-to-end proxy tests
        run: |
          python3 -m venv .venv-e2e
          .venv-e2e/bin/pip install -r tests/integration/requirements.txt
          .venv-e2e/bin/python -m pytest tests/integration -q
```

with

```yaml
      - name: End-to-end proxy tests
        run: |
          python3 -m venv .venv-e2e
          .venv-e2e/bin/pip install -r tests/integration/requirements.txt
          ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo "+$RUST_TOOLCHAIN" test --locked -p gateway-distribution --test interop -- --ignored
          .venv-e2e/bin/python -m pytest tests/integration -q
```

Run: `grep -n 'uses: \|persist-credentials\|timeout-minutes\|contents: read' .github/workflows/rust.yml`
Expected: the unchanged pinned `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1`, `persist-credentials: false`, `contents: read` and the new `timeout-minutes: 60`.

- [ ] **Step 8: Full verification**

Run: `cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings && cargo test --workspace --locked`
Expected: all pass; `tests/interop.rs` reports `3 ignored`.

Run: `cargo run --locked -p proto-gen && git status --porcelain crates/gateway-distribution/src/proto`
Expected: no output (the generator is deterministic).

- [ ] **Step 9: Commit**

```bash
git add Cargo.toml Cargo.lock contracts/proto/gateway/control/v1/control.proto tools/proto-gen/Cargo.toml tools/proto-gen/src/main.rs crates/gateway-distribution/Cargo.toml crates/gateway-distribution/src/lib.rs crates/gateway-distribution/src/connector.rs crates/gateway-distribution/src/proto/gateway.control.v1.rs crates/gateway-distribution/tests/interop.rs crates/gateway-distribution/tests/interop_server.py scripts/check-tls-backend.sh .github/workflows/rust.yml
git commit -m "feat(distribution): prove tonic over our OpenSSL connector against grpc.aio

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Bootstrap file and node identity

**Files:**
- Create: `contracts/config/managed-bootstrap-v1alpha1.schema.json`
- Create: `crates/gateway-distribution/src/bootstrap.rs`, `crates/gateway-distribution/src/identity.rs` (each with its unit tests)
- Modify: `crates/gateway-distribution/Cargo.toml` (add `gateway-config`), `crates/gateway-distribution/src/lib.rs`

**Interfaces:**
- Consumes: `gateway_config::Problem` (`Problem::new(code: &'static str, pointer, message)`, fields `code`, `pointer`, `message`).
- Produces:
  - `gateway_distribution::bootstrap`: `BOOTSTRAP_INVALID`, `IO_ERROR`, `MAX_BOOTSTRAP_BYTES` (65536), `API_VERSION`, `KIND`, key lists `TOP_KEYS`, `CONTROL_PLANE_KEYS`, `IDENTITY_KEYS`, `ADMIN_KEYS`, `TELEMETRY_KEYS`; `#[derive(Clone, PartialEq, Eq, Debug)] struct Bootstrap { path: PathBuf (canonical), endpoint: String, host: String, port: u16, server_name: String, certificate_file: PathBuf, private_key_file: PathBuf, ca_file: PathBuf, admin_socket: PathBuf, metrics_address: SocketAddr }` with `directory(&self) -> &Path`; `enum BootstrapError { Unreadable(Problem), Invalid(Vec<Problem>) }` with `problems(&self) -> Vec<Problem>`; `load(path: &Path) -> Result<Bootstrap, BootstrapError>`; `parse(bytes: &[u8], path: PathBuf) -> Result<Bootstrap, Vec<Problem>>`.
  - `gateway_distribution::identity`: `IDENTITY_UNAVAILABLE`, `IDENTITY_INVALID`, `IDENTITY_CHANGED`, `NODE_URI_PREFIX`; `enum IdentityError { Unavailable(Problem), Invalid(Problem) }` with `problem(&self) -> &Problem`; `struct Identity { node_id: String, chain: Vec<X509>, key: PKey<Private>, serial: String (lower-case hex, no leading zeros), not_before_ms: i64, not_after_ms: i64, loaded_at_ms: u64 }` (Debug shows only id and serial) with `valid_at(&self, now_ms: i64) -> bool`; `now_ms() -> u64`; `node_id_of(cert: &X509) -> Option<String>`; `valid_node_id(&str) -> bool`; `load(certificate_file: &Path, private_key_file: &Path) -> Result<Identity, IdentityError>`; `reload(current: &Identity, certificate_file, private_key_file) -> Result<Identity, IdentityError>`; `load_trust(ca_file: &Path) -> Result<Vec<X509>, IdentityError>`; `#[cfg(test)] pub(crate) mod testpki` (`key()`, `ca() -> Ca`, `leaf(ca, uris, serial, days, key) -> X509`, `dir(label) -> PathBuf`, `write(dir, cert, extra, key, mode) -> (PathBuf, PathBuf)`).

- [ ] **Step 1: Write the schema and the failing tests**

Create `contracts/config/managed-bootstrap-v1alpha1.schema.json`:

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://gateway.example.org/schemas/managed-bootstrap-v1alpha1.schema.json",
  "title": "ManagedBootstrap v1alpha1: what gatewayd serve --managed reads before its first snapshot",
  "description": "At most 65536 bytes. Routes and listeners come only from the control plane. The node id is taken from the certificate's single zaaf://node/<node-id> URI SAN, never from this file. gatewayd also checks what JSON Schema cannot: the private key file mode has no world bits, and metrics_address parses as an IP address and port.",
  "type": "object",
  "properties": {
    "apiVersion": { "const": "gateway.example.org/v1alpha1" },
    "kind": { "const": "ManagedBootstrap" },
    "control_plane": {
      "type": "object",
      "properties": {
        "endpoint": {
          "type": "string",
          "maxLength": 255,
          "pattern": "^https://([^/?#@\\[\\]:]+|\\[[0-9A-Fa-f:.]+\\]):[0-9]{1,5}$",
          "description": "https://<host>:<port> with an explicit port and no path, query or userinfo."
        },
        "server_name": {
          "type": "string",
          "minLength": 1,
          "maxLength": 253,
          "description": "Name verified in the distributor certificate and sent as SNI. Default: the endpoint host."
        }
      },
      "required": ["endpoint"],
      "additionalProperties": false
    },
    "identity": {
      "type": "object",
      "properties": {
        "certificate_file": { "type": "string", "pattern": "^/", "description": "PEM leaf, then optional intermediates." },
        "private_key_file": { "type": "string", "pattern": "^/", "description": "PEM private key; the file mode must have no world bits." },
        "ca_file": { "type": "string", "pattern": "^/", "description": "PEM bundle trusted for the distributor's server certificate." }
      },
      "required": ["certificate_file", "private_key_file", "ca_file"],
      "additionalProperties": false
    },
    "admin": {
      "type": "object",
      "properties": {
        "socket_path": { "type": "string", "minLength": 1, "maxLength": 512 }
      },
      "required": ["socket_path"],
      "additionalProperties": false
    },
    "telemetry": {
      "type": "object",
      "properties": {
        "metrics_address": { "type": "string", "minLength": 1, "maxLength": 512 }
      },
      "required": ["metrics_address"],
      "additionalProperties": false
    }
  },
  "required": ["apiVersion", "kind", "control_plane", "identity", "admin", "telemetry"],
  "additionalProperties": false
}
```

Create `crates/gateway-distribution/src/bootstrap.rs` with only its tests (the implementation is added above them in Step 3):

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn doc() -> Value {
        json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://cp.example:8471" },
            "identity": {
                "certificate_file": "/etc/gateway/node.crt",
                "private_key_file": "/etc/gateway/node.key",
                "ca_file": "/etc/gateway/ca.pem"
            },
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090" }
        })
    }

    fn parse_doc(doc: &Value) -> Result<Bootstrap, Vec<Problem>> {
        parse(
            &serde_json::to_vec(doc).unwrap(),
            PathBuf::from("/etc/gateway/bootstrap.json"),
        )
    }

    fn pointers(doc: &Value) -> Vec<String> {
        let problems = parse_doc(doc).unwrap_err();
        assert!(problems.iter().all(|p| p.code == BOOTSTRAP_INVALID));
        problems.into_iter().map(|p| p.pointer).collect()
    }

    #[test]
    fn a_valid_bootstrap_parses_and_defaults_the_server_name() {
        let bootstrap = parse_doc(&doc()).unwrap();
        assert_eq!(bootstrap.endpoint, "https://cp.example:8471");
        assert_eq!(
            (bootstrap.host.as_str(), bootstrap.port),
            ("cp.example", 8471)
        );
        assert_eq!(bootstrap.server_name, "cp.example");
        assert_eq!(bootstrap.metrics_address, "127.0.0.1:9090".parse().unwrap());
        assert_eq!(
            bootstrap.admin_socket,
            PathBuf::from("/run/gateway/admin.sock")
        );
        assert_eq!(bootstrap.directory(), Path::new("/etc/gateway"));
    }

    #[test]
    fn an_explicit_server_name_and_an_ipv6_endpoint_are_kept() {
        let mut d = doc();
        d["control_plane"] =
            json!({ "endpoint": "https://[::1]:8471", "server_name": "cp.internal" });
        let bootstrap = parse_doc(&d).unwrap();
        assert_eq!(
            (bootstrap.host.as_str(), bootstrap.server_name.as_str()),
            ("::1", "cp.internal")
        );
    }

    #[test]
    fn endpoints_need_https_a_port_and_nothing_else() {
        for bad in [
            "http://cp.example:8471",
            "https://cp.example",
            "https://cp.example:0",
            "https://cp.example:8471/",
            "https://cp.example:8471/v1",
            "https://cp.example:8471?x=1",
            "https://user@cp.example:8471",
            "https://::1:8471",
            "https://:8471",
        ] {
            let mut d = doc();
            d["control_plane"]["endpoint"] = json!(bad);
            assert_eq!(pointers(&d), ["/control_plane/endpoint"], "{bad}");
        }
        let mut long = doc();
        long["control_plane"]["endpoint"] = json!(format!("https://{}.example:1", "a".repeat(250)));
        assert_eq!(pointers(&long), ["/control_plane/endpoint"]);
    }

    #[test]
    fn unknown_and_missing_fields_have_pointers() {
        let mut d = doc();
        d["extra"] = json!(1);
        d["identity"]["pin"] = json!("x");
        d["admin"].as_object_mut().unwrap().remove("socket_path");
        assert_eq!(
            pointers(&d),
            ["/extra", "/identity/pin", "/admin/socket_path"]
        );
    }

    #[test]
    fn constants_paths_and_addresses_are_checked() {
        let mut d = doc();
        d["apiVersion"] = json!("v2");
        d["kind"] = json!("GatewayConfig");
        d["identity"]["ca_file"] = json!("relative/ca.pem");
        d["telemetry"]["metrics_address"] = json!("localhost:9090");
        assert_eq!(
            pointers(&d),
            [
                "/apiVersion",
                "/kind",
                "/identity/ca_file",
                "/telemetry/metrics_address"
            ]
        );
    }

    #[test]
    fn invalid_json_and_oversize_files_are_invalid_not_unreadable() {
        let problems = parse(b"{ nope", PathBuf::from("/x")).unwrap_err();
        assert_eq!(
            (problems[0].code, problems[0].pointer.as_str()),
            (BOOTSTRAP_INVALID, "")
        );
        let dir = std::env::temp_dir().join(format!("zaaf-bootstrap-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let big = dir.join("big.json");
        std::fs::write(&big, vec![b' '; 64 * 1024 + 1]).unwrap();
        assert!(matches!(load(&big), Err(BootstrapError::Invalid(_))));
        assert!(matches!(
            load(&dir.join("missing.json")),
            Err(BootstrapError::Unreadable(_))
        ));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn messages_never_echo_values() {
        let mut d = doc();
        d["control_plane"]["endpoint"] = json!("http://secret-host:1");
        d["telemetry"]["metrics_address"] = json!("secret-host:9090");
        let problems = parse_doc(&d).unwrap_err();
        assert!(problems.iter().all(|p| !p.message.contains("secret-host")));
    }

    /// The Rust parser and the committed schema list the same keys.
    #[test]
    fn the_schema_lists_the_same_keys() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../contracts/config/managed-bootstrap-v1alpha1.schema.json"
        );
        let schema: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let keys = |v: &Value| -> Vec<String> {
            let mut k: Vec<String> = v["properties"]
                .as_object()
                .unwrap()
                .keys()
                .cloned()
                .collect();
            k.sort();
            k
        };
        let sorted = |k: &[&str]| -> Vec<String> {
            let mut k: Vec<String> = k.iter().map(|s| s.to_string()).collect();
            k.sort();
            k
        };
        assert_eq!(keys(&schema), sorted(&TOP_KEYS));
        assert_eq!(
            keys(&schema["properties"]["control_plane"]),
            sorted(&CONTROL_PLANE_KEYS)
        );
        assert_eq!(
            keys(&schema["properties"]["identity"]),
            sorted(&IDENTITY_KEYS)
        );
        assert_eq!(keys(&schema["properties"]["admin"]), sorted(&ADMIN_KEYS));
        assert_eq!(
            keys(&schema["properties"]["telemetry"]),
            sorted(&TELEMETRY_KEYS)
        );
        for section in ["", "control_plane", "identity", "admin", "telemetry"] {
            let node = if section.is_empty() {
                &schema
            } else {
                &schema["properties"][section]
            };
            assert_eq!(node["additionalProperties"], json!(false), "{section}");
        }
        assert_eq!(
            schema["properties"]["control_plane"]["required"],
            json!(["endpoint"])
        );
    }
}
```

Create `crates/gateway-distribution/src/identity.rs` with only its test modules:

```rust
#[cfg(test)]
pub(crate) mod testpki {
    //! Throwaway certificates for unit tests, written to a temp directory.
    use std::path::{Path, PathBuf};

    use openssl::asn1::Asn1Time;
    use openssl::bn::BigNum;
    use openssl::ec::{EcGroup, EcKey};
    use openssl::hash::MessageDigest;
    use openssl::nid::Nid;
    use openssl::pkey::{PKey, Private};
    use openssl::x509::extension::{BasicConstraints, SubjectAlternativeName};
    use openssl::x509::{X509, X509NameBuilder};

    pub fn key() -> PKey<Private> {
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
    }

    pub struct Ca {
        pub cert: X509,
        pub key: PKey<Private>,
    }

    fn name(cn: &str) -> openssl::x509::X509Name {
        let mut builder = X509NameBuilder::new().unwrap();
        builder.append_entry_by_text("CN", cn).unwrap();
        builder.build()
    }

    pub fn ca() -> Ca {
        let key = key();
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name("unit CA")).unwrap();
        builder.set_issuer_name(&name("unit CA")).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder
            .set_serial_number(&BigNum::from_u32(1).unwrap().to_asn1_integer().unwrap())
            .unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(2).unwrap())
            .unwrap();
        builder
            .append_extension(BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
        builder.sign(&key, MessageDigest::sha256()).unwrap();
        Ca {
            cert: builder.build(),
            key,
        }
    }

    /// A leaf with the given URI SANs (and one DNS SAN), serial and validity in days.
    pub fn leaf(
        ca: &Ca,
        uris: &[&str],
        serial: u32,
        days: (u32, u32),
        key: &PKey<Private>,
    ) -> X509 {
        let mut builder = X509::builder().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name("node")).unwrap();
        builder.set_issuer_name(ca.cert.subject_name()).unwrap();
        builder.set_pubkey(key).unwrap();
        builder
            .set_serial_number(&BigNum::from_u32(serial).unwrap().to_asn1_integer().unwrap())
            .unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(days.0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(days.1).unwrap())
            .unwrap();
        let mut san = SubjectAlternativeName::new();
        san.dns("node.example");
        for uri in uris {
            san.uri(uri);
        }
        let ctx = builder.x509v3_context(Some(&ca.cert), None);
        let ext = san.build(&ctx).unwrap();
        builder.append_extension(ext).unwrap();
        builder.sign(&ca.key, MessageDigest::sha256()).unwrap();
        builder.build()
    }

    pub fn dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "zaaf-identity-{label}-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// Writes `cert` (plus `extra` intermediates) and `key` with mode `mode`.
    pub fn write(
        dir: &Path,
        cert: &X509,
        extra: &[&X509],
        key: &PKey<Private>,
        mode: u32,
    ) -> (PathBuf, PathBuf) {
        use std::os::unix::fs::PermissionsExt;
        let cert_file = dir.join("node.crt");
        let key_file = dir.join("node.key");
        let mut pem = cert.to_pem().unwrap();
        for c in extra {
            pem.extend(c.to_pem().unwrap());
        }
        std::fs::write(&cert_file, pem).unwrap();
        std::fs::write(&key_file, key.private_key_to_pem_pkcs8().unwrap()).unwrap();
        std::fs::set_permissions(&key_file, std::fs::Permissions::from_mode(mode)).unwrap();
        (cert_file, key_file)
    }
}

#[cfg(test)]
mod tests {
    use super::testpki::*;
    use super::*;

    fn code(result: Result<Identity, IdentityError>) -> (&'static str, String, bool) {
        let error = result.expect_err("an error");
        let unavailable = matches!(error, IdentityError::Unavailable(_));
        let p = error.problem().clone();
        (p.code, p.pointer, unavailable)
    }

    #[test]
    fn a_valid_identity_loads_with_id_serial_and_validity() {
        let ca = ca();
        let key = key();
        let leaf = leaf(
            &ca,
            &["zaaf://node/edge-1", "spiffe://other/x"],
            0x1f2e,
            (0, 1),
            &key,
        );
        let dir = dir("valid");
        let (cert, key_file) = write(&dir, &leaf, &[&ca.cert], &key, 0o600);
        let identity = load(&cert, &key_file).unwrap();
        assert_eq!(identity.node_id, "edge-1");
        assert_eq!(identity.serial, "1f2e");
        assert_eq!(identity.chain.len(), 2);
        assert!(identity.valid_at(now_ms() as i64));
        assert!(!identity.valid_at(identity.not_after_ms + 1));
        assert!(!format!("{identity:?}").contains("BEGIN"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn san_rules_need_exactly_one_valid_node_uri() {
        let ca = ca();
        let key = key();
        for uris in [
            vec![],
            vec!["zaaf://node/a", "zaaf://node/b"],
            vec!["zaaf://node/Upper"],
            vec!["zaaf://node/-dash"],
            vec!["zaaf://node/"],
        ] {
            let dir = dir("san");
            let (cert, key_file) =
                write(&dir, &leaf(&ca, &uris, 2, (0, 1), &key), &[], &key, 0o600);
            assert_eq!(
                code(load(&cert, &key_file)),
                (IDENTITY_INVALID, "/identity/certificate_file".into(), false),
                "{uris:?}"
            );
            std::fs::remove_dir_all(dir).unwrap();
        }
        assert!(valid_node_id("a"));
        assert!(valid_node_id(&"a".repeat(63)));
        assert!(!valid_node_id(&"a".repeat(64)));
    }

    #[test]
    fn a_world_accessible_key_a_wrong_key_and_missing_files_are_refused() {
        let ca = ca();
        let key = key();
        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
        let dir = dir("keys");
        let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, 0o604);
        assert_eq!(code(load(&cert, &key_file)).0, IDENTITY_INVALID);
        let (cert, key_file) = write(&dir, &cert_leaf, &[], &super::testpki::key(), 0o600);
        assert_eq!(
            code(load(&cert, &key_file)),
            (IDENTITY_INVALID, "/identity/private_key_file".into(), false)
        );
        assert_eq!(
            code(load(&dir.join("none.crt"), &key_file)),
            (
                IDENTITY_UNAVAILABLE,
                "/identity/certificate_file".into(),
                true
            )
        );
        std::fs::write(&cert, b"not pem").unwrap();
        assert_eq!(code(load(&cert, &key_file)).0, IDENTITY_INVALID);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn an_expired_identity_loads_but_is_not_valid_now() {
        let ca = ca();
        let key = key();
        let dir = dir("future");
        let (cert, key_file) = write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-1"], 4, (1, 2), &key),
            &[],
            &key,
            0o400,
        );
        let identity = load(&cert, &key_file).unwrap();
        assert!(!identity.valid_at(now_ms() as i64));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn reload_keeps_the_node_id() {
        let ca = ca();
        let key = key();
        let dir = dir("reload");
        let (cert, key_file) = write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-1"], 5, (0, 1), &key),
            &[],
            &key,
            0o600,
        );
        let first = load(&cert, &key_file).unwrap();
        write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-1"], 6, (0, 1), &key),
            &[],
            &key,
            0o600,
        );
        assert_eq!(reload(&first, &cert, &key_file).unwrap().serial, "6");
        write(
            &dir,
            &leaf(&ca, &["zaaf://node/edge-2"], 7, (0, 1), &key),
            &[],
            &key,
            0o600,
        );
        assert_eq!(code(reload(&first, &cert, &key_file)).0, IDENTITY_CHANGED);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn trust_bundles_must_hold_a_certificate() {
        let dir = dir("trust");
        let ca_file = dir.join("ca.pem");
        std::fs::write(&ca_file, ca().cert.to_pem().unwrap()).unwrap();
        assert_eq!(load_trust(&ca_file).unwrap().len(), 1);
        std::fs::write(&ca_file, b"").unwrap();
        assert_eq!(
            load_trust(&ca_file).err().unwrap().problem().pointer,
            "/identity/ca_file"
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}
```

In `crates/gateway-distribution/Cargo.toml`, add as the first line under `[dependencies]`:

```toml
gateway-config.workspace = true
```

In `crates/gateway-distribution/src/lib.rs`, replace `pub mod connector;` with:

```rust
pub mod bootstrap;
pub mod connector;
pub mod identity;
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gateway-distribution --lib`
Expected: FAIL to compile (`cannot find function parse`, `cannot find value BOOTSTRAP_INVALID`, `cannot find function load`, …).

- [ ] **Step 3: Implement**

Insert at the top of `crates/gateway-distribution/src/bootstrap.rs`, above `#[cfg(test)]`:

```rust
//! The managed bootstrap file (spec §3.1,
//! `contracts/config/managed-bootstrap-v1alpha1.schema.json`): where the
//! control plane is, which identity files to use, and the two sockets the
//! node owns. Routes and listeners never come from here.

use std::io::Read;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};

use gateway_config::Problem;
use serde_json::{Map, Value};

pub const BOOTSTRAP_INVALID: &str = "BOOTSTRAP_INVALID";
/// Same code `gatewayd` uses for an unreadable configuration file.
pub const IO_ERROR: &str = "IO_ERROR";
pub const MAX_BOOTSTRAP_BYTES: u64 = 64 * 1024;
pub const API_VERSION: &str = "gateway.example.org/v1alpha1";
pub const KIND: &str = "ManagedBootstrap";

/// Top-level keys and the keys of each section, exactly as the schema lists them.
pub const TOP_KEYS: [&str; 6] = [
    "apiVersion",
    "kind",
    "control_plane",
    "identity",
    "admin",
    "telemetry",
];
pub const CONTROL_PLANE_KEYS: [&str; 2] = ["endpoint", "server_name"];
pub const IDENTITY_KEYS: [&str; 3] = ["certificate_file", "private_key_file", "ca_file"];
pub const ADMIN_KEYS: [&str; 1] = ["socket_path"];
pub const TELEMETRY_KEYS: [&str; 1] = ["metrics_address"];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bootstrap {
    /// Canonical path of the bootstrap file; relative paths in snapshots
    /// (`plugin_root`) resolve against its directory.
    pub path: PathBuf,
    /// `https://host:port`, as written.
    pub endpoint: String,
    pub host: String,
    pub port: u16,
    /// Verified in the distributor certificate and sent as SNI.
    pub server_name: String,
    pub certificate_file: PathBuf,
    pub private_key_file: PathBuf,
    pub ca_file: PathBuf,
    pub admin_socket: PathBuf,
    pub metrics_address: SocketAddr,
}

impl Bootstrap {
    /// The directory snapshot-relative paths resolve against.
    pub fn directory(&self) -> &Path {
        self.path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("/"))
    }
}

#[derive(Debug)]
pub enum BootstrapError {
    /// The file cannot be read (exit 3).
    Unreadable(Problem),
    /// The file is not a valid bootstrap (exit 1).
    Invalid(Vec<Problem>),
}

impl BootstrapError {
    pub fn problems(&self) -> Vec<Problem> {
        match self {
            BootstrapError::Unreadable(problem) => vec![problem.clone()],
            BootstrapError::Invalid(problems) => problems.clone(),
        }
    }
}

/// Reads (64 KiB cap), parses and validates the bootstrap file.
pub fn load(path: &Path) -> Result<Bootstrap, BootstrapError> {
    let unreadable = |error: std::io::Error| {
        BootstrapError::Unreadable(Problem::new(
            IO_ERROR,
            "",
            format!("cannot read the bootstrap file: {}", error.kind()),
        ))
    };
    let canonical = std::fs::canonicalize(path).map_err(unreadable)?;
    let file = std::fs::File::open(&canonical).map_err(unreadable)?;
    let mut bytes = Vec::new();
    file.take(MAX_BOOTSTRAP_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(unreadable)?;
    if bytes.len() as u64 > MAX_BOOTSTRAP_BYTES {
        return Err(BootstrapError::Invalid(vec![invalid(
            "",
            "the bootstrap file is larger than 64 KiB",
        )]));
    }
    parse(&bytes, canonical).map_err(BootstrapError::Invalid)
}

fn invalid(pointer: &str, message: &str) -> Problem {
    Problem::new(BOOTSTRAP_INVALID, pointer, message)
}

/// Validates the document. Every problem names a pointer; messages never
/// echo a value from the file.
pub fn parse(bytes: &[u8], path: PathBuf) -> Result<Bootstrap, Vec<Problem>> {
    let document: Value = serde_json::from_slice(bytes)
        .map_err(|_| vec![invalid("", "the bootstrap file is not valid JSON")])?;
    let mut problems = Vec::new();
    let top = object(&document, "", &TOP_KEYS, &TOP_KEYS, &mut problems);
    let Some(top) = top else {
        return Err(problems);
    };
    if top.get("apiVersion").is_some_and(|v| v != API_VERSION) {
        problems.push(invalid(
            "/apiVersion",
            "apiVersion must be gateway.example.org/v1alpha1",
        ));
    }
    if top.get("kind").is_some_and(|v| v != KIND) {
        problems.push(invalid("/kind", "kind must be ManagedBootstrap"));
    }
    let control = top.get("control_plane").and_then(|v| {
        object(
            v,
            "/control_plane",
            &CONTROL_PLANE_KEYS,
            &["endpoint"],
            &mut problems,
        )
    });
    let identity = top.get("identity").and_then(|v| {
        object(
            v,
            "/identity",
            &IDENTITY_KEYS,
            &IDENTITY_KEYS,
            &mut problems,
        )
    });
    let admin = top
        .get("admin")
        .and_then(|v| object(v, "/admin", &ADMIN_KEYS, &ADMIN_KEYS, &mut problems));
    let telemetry = top.get("telemetry").and_then(|v| {
        object(
            v,
            "/telemetry",
            &TELEMETRY_KEYS,
            &TELEMETRY_KEYS,
            &mut problems,
        )
    });

    let endpoint = control
        .and_then(|c| c.get("endpoint"))
        .and_then(|v| endpoint(v, &mut problems));
    let server_name = control.and_then(|c| c.get("server_name")).map(|v| {
        string(v, "/control_plane/server_name", 1, 253, &mut problems).unwrap_or_default()
    });
    let file = |key: &str, problems: &mut Vec<Problem>| {
        identity
            .and_then(|i| i.get(key))
            .and_then(|v| absolute_path(v, &format!("/identity/{key}"), problems))
    };
    let certificate_file = file("certificate_file", &mut problems);
    let private_key_file = file("private_key_file", &mut problems);
    let ca_file = file("ca_file", &mut problems);
    let admin_socket = admin
        .and_then(|a| a.get("socket_path"))
        .and_then(|v| string(v, "/admin/socket_path", 1, 512, &mut problems));
    let metrics_address = telemetry
        .and_then(|t| t.get("metrics_address"))
        .and_then(|v| string(v, "/telemetry/metrics_address", 1, 512, &mut problems))
        .and_then(|text| match text.parse::<SocketAddr>() {
            Ok(address) => Some(address),
            Err(_) => {
                problems.push(invalid(
                    "/telemetry/metrics_address",
                    "metrics_address must be an IP address and port",
                ));
                None
            }
        });
    if !problems.is_empty() {
        return Err(problems);
    }
    let (endpoint, host, port) = endpoint.expect("checked above");
    Ok(Bootstrap {
        path,
        server_name: server_name.unwrap_or_else(|| host.clone()),
        endpoint,
        host,
        port,
        certificate_file: certificate_file.expect("checked above"),
        private_key_file: private_key_file.expect("checked above"),
        ca_file: ca_file.expect("checked above"),
        admin_socket: PathBuf::from(admin_socket.expect("checked above")),
        metrics_address: metrics_address.expect("checked above"),
    })
}

/// An object with only `allowed` keys and every `required` key.
fn object<'a>(
    value: &'a Value,
    pointer: &str,
    allowed: &[&str],
    required: &[&str],
    problems: &mut Vec<Problem>,
) -> Option<&'a Map<String, Value>> {
    let Some(map) = value.as_object() else {
        problems.push(invalid(pointer, "must be an object"));
        return None;
    };
    for key in map.keys() {
        if !allowed.contains(&key.as_str()) {
            problems.push(invalid(
                &format!("{pointer}/{}", escape(key)),
                "unknown field",
            ));
        }
    }
    for key in required {
        if !map.contains_key(*key) {
            problems.push(invalid(
                &format!("{pointer}/{key}"),
                "missing required field",
            ));
        }
    }
    Some(map)
}

/// RFC 6901 escaping for a key in a pointer.
fn escape(key: &str) -> String {
    key.replace('~', "~0").replace('/', "~1")
}

fn string(
    value: &Value,
    pointer: &str,
    min: usize,
    max: usize,
    problems: &mut Vec<Problem>,
) -> Option<String> {
    match value.as_str() {
        Some(s) if (min..=max).contains(&s.chars().count()) => Some(s.to_string()),
        Some(_) => {
            problems.push(invalid(
                pointer,
                &format!("must be {min} to {max} characters"),
            ));
            None
        }
        None => {
            problems.push(invalid(pointer, "must be a string"));
            None
        }
    }
}

fn absolute_path(value: &Value, pointer: &str, problems: &mut Vec<Problem>) -> Option<PathBuf> {
    let text = string(value, pointer, 1, 4096, problems)?;
    let path = PathBuf::from(text);
    if path.is_absolute() {
        Some(path)
    } else {
        problems.push(invalid(pointer, "must be an absolute path"));
        None
    }
}

/// `https://<host>:<port>`: explicit port, no path, query, fragment or
/// userinfo, at most 255 characters.
fn endpoint(value: &Value, problems: &mut Vec<Problem>) -> Option<(String, String, u16)> {
    const POINTER: &str = "/control_plane/endpoint";
    let text = string(value, POINTER, 1, 255, problems)?;
    let parsed = text.strip_prefix("https://").and_then(|authority| {
        if authority.contains(['/', '?', '#', '@']) {
            return None;
        }
        let (host, port) = authority.rsplit_once(':')?;
        let port: u16 = port.parse().ok().filter(|p| *p > 0)?;
        let bare = host.strip_prefix('[').and_then(|h| h.strip_suffix(']'));
        let host = match bare {
            Some(v6) => v6.parse::<std::net::Ipv6Addr>().ok()?.to_string(),
            None if !host.is_empty() && !host.contains([':', '[', ']']) => host.to_string(),
            None => return None,
        };
        Some((host, port))
    });
    match parsed {
        Some((host, port)) => Some((text, host, port)),
        None => {
            problems.push(invalid(
                POINTER,
                "endpoint must be https://<host>:<port> with no path, query or userinfo",
            ));
            None
        }
    }
}
```

Insert at the top of `crates/gateway-distribution/src/identity.rs`, above the first `#[cfg(test)]`:

```rust
//! The node identity (spec §3.2): an operator-issued certificate whose single
//! URI SAN `zaaf://node/<node-id>` names the node, its private key, and the
//! CA bundle trusted for the distributor. Re-read at every connection attempt
//! and on SIGHUP; a failed re-read keeps the previous pair.

use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

use gateway_config::Problem;
use openssl::asn1::{Asn1Time, Asn1TimeRef};
use openssl::pkey::{PKey, Private};
use openssl::x509::X509;

pub const IDENTITY_UNAVAILABLE: &str = "IDENTITY_UNAVAILABLE";
pub const IDENTITY_INVALID: &str = "IDENTITY_INVALID";
pub const IDENTITY_CHANGED: &str = "IDENTITY_CHANGED";
pub const NODE_URI_PREFIX: &str = "zaaf://node/";
/// Largest identity or CA file read.
const MAX_PEM_BYTES: u64 = 1024 * 1024;

#[derive(Debug)]
pub enum IdentityError {
    /// A file cannot be read (exit 3 at startup).
    Unavailable(Problem),
    /// The material is unusable (exit 1 at startup).
    Invalid(Problem),
}

impl IdentityError {
    pub fn problem(&self) -> &Problem {
        match self {
            IdentityError::Unavailable(p) | IdentityError::Invalid(p) => p,
        }
    }
}

/// A loaded certificate chain and key. Never printed: `Debug` shows only
/// the node id and serial.
pub struct Identity {
    pub node_id: String,
    /// Leaf first, then intermediates.
    pub chain: Vec<X509>,
    pub key: PKey<Private>,
    /// Lower-case hex, no leading zeros.
    pub serial: String,
    pub not_before_ms: i64,
    pub not_after_ms: i64,
    pub loaded_at_ms: u64,
}

impl std::fmt::Debug for Identity {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Identity")
            .field("node_id", &self.node_id)
            .field("serial", &self.serial)
            .finish_non_exhaustive()
    }
}

impl Identity {
    /// True when `now_ms` is inside the certificate's validity window.
    pub fn valid_at(&self, now_ms: i64) -> bool {
        self.not_before_ms <= now_ms && now_ms <= self.not_after_ms
    }
}

pub fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

fn read(path: &Path, pointer: &str) -> Result<Vec<u8>, IdentityError> {
    use std::io::Read;
    let unavailable = |error: std::io::Error| {
        IdentityError::Unavailable(Problem::new(
            IDENTITY_UNAVAILABLE,
            pointer,
            format!("cannot read the file: {}", error.kind()),
        ))
    };
    let mut bytes = Vec::new();
    std::fs::File::open(path)
        .map_err(unavailable)?
        .take(MAX_PEM_BYTES)
        .read_to_end(&mut bytes)
        .map_err(unavailable)?;
    Ok(bytes)
}

fn invalid(pointer: &str, message: &str) -> IdentityError {
    IdentityError::Invalid(Problem::new(IDENTITY_INVALID, pointer, message))
}

fn unix_ms(time: &Asn1TimeRef) -> Result<i64, IdentityError> {
    let epoch = Asn1Time::from_unix(0)
        .map_err(|_| invalid("/identity/certificate_file", "cannot read the validity"))?;
    let diff = epoch
        .diff(time)
        .map_err(|_| invalid("/identity/certificate_file", "cannot read the validity"))?;
    Ok((i64::from(diff.days) * 86_400 + i64::from(diff.secs)) * 1000)
}

/// The node id of a certificate: the path of its single `zaaf://node/` URI
/// SAN, matching `^[a-z0-9][a-z0-9-]{0,62}$`. Other SAN types are ignored.
pub fn node_id_of(cert: &X509) -> Option<String> {
    let names = cert.subject_alt_names()?;
    let ids: Vec<&str> = names
        .iter()
        .filter_map(|name| name.uri())
        .filter_map(|uri| uri.strip_prefix(NODE_URI_PREFIX))
        .collect();
    match ids.as_slice() {
        [id] if valid_node_id(id) => Some((*id).to_string()),
        _ => None,
    }
}

/// `^[a-z0-9][a-z0-9-]{0,62}$`.
pub fn valid_node_id(id: &str) -> bool {
    let bytes = id.as_bytes();
    !bytes.is_empty()
        && bytes.len() <= 63
        && (bytes[0].is_ascii_lowercase() || bytes[0].is_ascii_digit())
        && bytes
            .iter()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-')
}

/// Loads and checks the certificate chain and key: readable files, a key
/// file with no world bits, a parseable chain and key that match, and
/// exactly one valid `zaaf://node/` URI SAN. Validity dates are not checked
/// here (an expired identity is a warning at startup, see `valid_at`).
pub fn load(certificate_file: &Path, private_key_file: &Path) -> Result<Identity, IdentityError> {
    const CERT: &str = "/identity/certificate_file";
    const KEY: &str = "/identity/private_key_file";
    let cert_pem = read(certificate_file, CERT)?;
    let mode = std::fs::metadata(private_key_file)
        .map_err(|e| {
            IdentityError::Unavailable(Problem::new(
                IDENTITY_UNAVAILABLE,
                KEY,
                format!("cannot read the file: {}", e.kind()),
            ))
        })?
        .permissions()
        .mode();
    if mode & 0o007 != 0 {
        return Err(invalid(
            KEY,
            "the private key file must not be accessible to every user",
        ));
    }
    let key_pem = read(private_key_file, KEY)?;
    let chain = X509::stack_from_pem(&cert_pem)
        .ok()
        .filter(|c| !c.is_empty())
        .ok_or_else(|| invalid(CERT, "the file holds no PEM certificate"))?;
    let key = PKey::private_key_from_pem(&key_pem)
        .map_err(|_| invalid(KEY, "the file holds no PEM private key"))?;
    let leaf = &chain[0];
    let matches = leaf
        .public_key()
        .map(|public| public.public_eq(&key))
        .unwrap_or(false);
    if !matches {
        return Err(invalid(
            KEY,
            "the private key does not match the certificate",
        ));
    }
    let node_id = node_id_of(leaf).ok_or_else(|| {
        invalid(
            CERT,
            "the certificate needs exactly one zaaf://node/<node-id> URI SAN",
        )
    })?;
    let serial = leaf
        .serial_number()
        .to_bn()
        .and_then(|bn| bn.to_hex_str().map(|s| s.to_lowercase()))
        .map_err(|_| invalid(CERT, "cannot read the serial number"))?;
    // OpenSSL pads to whole bytes; the distributor writes Python's `format(n, "x")`.
    let serial = match serial.trim_start_matches('0') {
        "" => "0".to_string(),
        trimmed => trimmed.to_string(),
    };
    Ok(Identity {
        node_id,
        not_before_ms: unix_ms(leaf.not_before())?,
        not_after_ms: unix_ms(leaf.not_after())?,
        serial,
        chain,
        key,
        loaded_at_ms: now_ms(),
    })
}

/// Re-reads the files. The new pair must pass every check of `load` and
/// keep the node id loaded at startup (`IDENTITY_CHANGED` otherwise).
pub fn reload(
    current: &Identity,
    certificate_file: &Path,
    private_key_file: &Path,
) -> Result<Identity, IdentityError> {
    let next = load(certificate_file, private_key_file)?;
    if next.node_id != current.node_id {
        return Err(IdentityError::Invalid(Problem::new(
            IDENTITY_CHANGED,
            "/identity/certificate_file",
            "the certificate names another node; changing the node id needs a restart",
        )));
    }
    Ok(next)
}

/// The CA bundle trusted for the distributor's certificate.
pub fn load_trust(ca_file: &Path) -> Result<Vec<X509>, IdentityError> {
    const CA: &str = "/identity/ca_file";
    let pem = read(ca_file, CA)?;
    X509::stack_from_pem(&pem)
        .ok()
        .filter(|c| !c.is_empty())
        .ok_or_else(|| invalid(CA, "the file holds no PEM certificate"))
}
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test -p gateway-distribution --lib`
Expected: `test result: ok. 14 passed` (8 bootstrap, 6 identity).

Run: `cargo clippy -p gateway-distribution --all-targets --locked -- -D warnings && cargo fmt --all -- --check`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add contracts/config/managed-bootstrap-v1alpha1.schema.json crates/gateway-distribution/Cargo.toml crates/gateway-distribution/src/lib.rs crates/gateway-distribution/src/bootstrap.rs crates/gateway-distribution/src/identity.rs
git commit -m "feat(distribution): parse the managed bootstrap and load the node identity

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Envelope checks, the fencing table and reconnect backoff

**Files:**
- Create: `crates/gateway-distribution/src/envelope.rs`, `src/fence.rs`, `src/backoff.rs` (each with its unit tests)
- Modify: `crates/gateway-distribution/src/lib.rs`

**Interfaces:**
- Consumes: `proto::{Snapshot, Revision, ApplyError, SecretMaterial}` (Task 1).
- Produces:
  - `gateway_distribution::envelope`: `PAYLOAD_FORMAT` (`gateway.example.org/v1alpha1+json`), `MAX_PAYLOAD_BYTES` (4194304), `MAX_ERRORS` (200), codes `ENVELOPE_INVALID`, `PAYLOAD_FORMAT_UNSUPPORTED`, `PAYLOAD_TOO_LARGE`, `PAYLOAD_DIGEST_MISMATCH`, `SECRETS_UNSUPPORTED`, `RUNTIME_TOO_OLD`, `CAPABILITY_MISSING`; `#[derive(Debug, Clone, PartialEq, Eq)] struct ApplyFailure { code: String, pointer: String, message: String }` with `new(code: &str, pointer, message)`; `errors_to_proto(&[ApplyFailure]) -> Vec<proto::ApplyError>`; `#[derive(Debug, Clone, PartialEq, Eq)] struct RevisionKey { source_id: String, epoch: u64, generation: u64, snapshot_id: String, payload_sha256: [u8; 32] }` with `to_proto() -> proto::Revision` and `sha_hex() -> String`; `hex(&[u8]) -> String`; `#[derive(Debug, Clone)] struct VerifiedSnapshot { deployment_set_id: String, revision: RevisionKey, required_capabilities: Vec<String>, payload: Vec<u8> }`; `parse_epoch(&str) -> Option<u64>`; `verify(proto::Snapshot, runtime_version: &str) -> Result<VerifiedSnapshot, Vec<ApplyFailure>>`; `missing_capabilities(required: &[String], supported: &[String]) -> Vec<ApplyFailure>`; `#[cfg(test)] pub(crate) mod tests` exporting `SET` and `snapshot(epoch, generation, payload) -> proto::Snapshot`.
  - `gateway_distribution::fence`: `SOURCE_CHANGED`, `EPOCH_STALE`, `GENERATION_STALE`, `GENERATION_CONFLICT`; `#[derive(Debug, Clone, Copy, PartialEq, Eq)] enum Fence { Accept, Duplicate, Reject(&'static str) }`; `decide(active: Option<&RevisionKey>, incoming: &RevisionKey) -> Fence`.
  - `gateway_distribution::backoff`: `BASE` (1 s), `CAP` (60 s), `STABLE_STREAM` (60 s); `base(n: u32) -> Duration`; `struct Backoff` with `new(seed: u64)`, `from_entropy()`, `failures() -> u32`, `reset()`, `after_stream(open_for: Duration) -> Duration`.

- [ ] **Step 1: Write the failing tests**

Create `crates/gateway-distribution/src/envelope.rs` with only its tests:

```rust
#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub const SET: &str = "6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21";

    /// A valid snapshot of `payload` at `epoch`/`generation`.
    pub fn snapshot(epoch: u64, generation: u64, payload: &[u8]) -> proto::Snapshot {
        proto::Snapshot {
            deployment_set_id: SET.into(),
            revision: Some(proto::Revision {
                source_id: format!("control-plane:{SET}"),
                epoch: epoch.to_string(),
                generation,
                snapshot_id: format!("{SET}/{epoch}/{generation}"),
                payload_sha256: openssl::sha::sha256(payload).to_vec(),
            }),
            payload_format: PAYLOAD_FORMAT.into(),
            runtime_config_json: payload.to_vec(),
            required_capabilities: vec!["routing".into(), "managed".into()],
            secrets: vec![],
            max_stale_seconds: 0,
            minimum_runtime_version: String::new(),
        }
    }

    fn code(snapshot: proto::Snapshot) -> String {
        verify(snapshot, "0.2.0").unwrap_err()[0].code.clone()
    }

    #[test]
    fn a_valid_envelope_is_verified() {
        let verified = verify(snapshot(3, 7, b"{}"), "0.2.0").unwrap();
        assert_eq!(
            (verified.revision.epoch, verified.revision.generation),
            (3, 7)
        );
        assert_eq!(verified.revision.snapshot_id, format!("{SET}/3/7"));
        assert_eq!(verified.revision.to_proto().epoch, "3");
        assert_eq!(verified.payload, b"{}");
    }

    #[test]
    fn each_envelope_rule_has_its_code() {
        let mut s = snapshot(1, 1, b"{}");
        s.secrets.push(proto::SecretMaterial {
            value: b"canary".to_vec(),
            ..Default::default()
        });
        assert_eq!(code(s), SECRETS_UNSUPPORTED);
        let mut s = snapshot(1, 1, b"{}");
        s.payload_format = "gateway.runtime/v1alpha1+json".into();
        assert_eq!(code(s), PAYLOAD_FORMAT_UNSUPPORTED);
        let big = vec![b' '; MAX_PAYLOAD_BYTES + 1];
        assert_eq!(code(snapshot(1, 1, &big)), PAYLOAD_TOO_LARGE);
        assert!(verify(snapshot(1, 1, &big[1..]), "0.2.0").is_ok());
        let mut s = snapshot(1, 1, b"{}");
        s.revision.as_mut().unwrap().payload_sha256 = vec![0; 32];
        assert_eq!(code(s), PAYLOAD_DIGEST_MISMATCH);
    }

    #[test]
    fn malformed_revisions_are_envelope_invalid() {
        let edits: Vec<fn(&mut proto::Snapshot)> = vec![
            |s| s.revision = None,
            |s| s.deployment_set_id = "not-a-uuid".into(),
            |s| s.revision.as_mut().unwrap().source_id = "control-plane:other".into(),
            |s| s.revision.as_mut().unwrap().epoch = "0".into(),
            |s| s.revision.as_mut().unwrap().epoch = "01".into(),
            |s| s.revision.as_mut().unwrap().epoch = "9223372036854775808".into(),
            |s| s.revision.as_mut().unwrap().epoch = "-1".into(),
            |s| s.revision.as_mut().unwrap().generation = 0,
            |s| s.revision.as_mut().unwrap().snapshot_id = "x/1/1".into(),
            |s| s.revision.as_mut().unwrap().payload_sha256 = vec![1; 31],
            |s| s.minimum_runtime_version = "1.2".into(),
        ];
        for (i, edit) in edits.into_iter().enumerate() {
            let mut s = snapshot(1, 1, b"{}");
            edit(&mut s);
            assert_eq!(code(s), ENVELOPE_INVALID, "edit {i}");
        }
        assert_eq!(parse_epoch("9223372036854775807"), Some(i64::MAX as u64));
    }

    #[test]
    fn minimum_runtime_version_compares_numerically() {
        let mut s = snapshot(1, 1, b"{}");
        s.minimum_runtime_version = "0.10.0".into();
        assert_eq!(code(s.clone()), RUNTIME_TOO_OLD);
        assert!(verify(s, "0.10.0").is_ok());
    }

    #[test]
    fn missing_capabilities_have_one_error_each() {
        let required = vec![
            "routing".to_string(),
            "unknown_cap".into(),
            "lua_plugins".into(),
        ];
        let supported = vec!["routing".to_string(), "managed".into()];
        let missing = missing_capabilities(&required, &supported);
        let pointers: Vec<_> = missing.iter().map(|m| m.pointer.as_str()).collect();
        assert_eq!(
            pointers,
            ["/required_capabilities/1", "/required_capabilities/2"]
        );
        assert!(missing.iter().all(|m| m.code == CAPABILITY_MISSING));
    }

    #[test]
    fn errors_are_capped_in_count_and_length() {
        let failures: Vec<_> = (0..250)
            .map(|_| ApplyFailure::new(&"C".repeat(70), "/p".repeat(300), "m".repeat(600)))
            .collect();
        let errors = errors_to_proto(&failures);
        assert_eq!(errors.len(), MAX_ERRORS);
        assert_eq!(
            (
                errors[0].code.len(),
                errors[0].pointer.len(),
                errors[0].message.len()
            ),
            (64, 512, 512)
        );
    }
}
```

Create `crates/gateway-distribution/src/fence.rs` with only its tests:

```rust
#[cfg(test)]
mod tests {
    use super::*;

    fn key(source: &str, epoch: u64, generation: u64, sha: u8) -> RevisionKey {
        RevisionKey {
            source_id: source.into(),
            epoch,
            generation,
            snapshot_id: format!("s/{epoch}/{generation}"),
            payload_sha256: [sha; 32],
        }
    }

    #[test]
    fn every_row_of_the_fencing_table() {
        let a = key("control-plane:a", 2, 10, 1);
        let rows = [
            (None, key("control-plane:a", 1, 1, 9), Fence::Accept),
            (
                Some(&a),
                key("control-plane:b", 2, 11, 1),
                Fence::Reject(SOURCE_CHANGED),
            ),
            (
                Some(&a),
                key("control-plane:a", 1, 99, 1),
                Fence::Reject(EPOCH_STALE),
            ),
            (Some(&a), key("control-plane:a", 3, 1, 5), Fence::Accept),
            (
                Some(&a),
                key("control-plane:a", 2, 9, 1),
                Fence::Reject(GENERATION_STALE),
            ),
            (Some(&a), key("control-plane:a", 2, 10, 1), Fence::Duplicate),
            (
                Some(&a),
                key("control-plane:a", 2, 10, 2),
                Fence::Reject(GENERATION_CONFLICT),
            ),
            (Some(&a), key("control-plane:a", 2, 11, 3), Fence::Accept),
        ];
        for (i, (active, incoming, expected)) in rows.into_iter().enumerate() {
            assert_eq!(decide(active, &incoming), expected, "row {}", i + 1);
        }
    }
}
```

Create `crates/gateway-distribution/src/backoff.rs` with only its tests:

```rust
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bases_double_from_one_second_to_the_cap() {
        let bases: Vec<u64> = (1..=8).map(|n| base(n).as_secs()).collect();
        assert_eq!(bases, [1, 2, 4, 8, 16, 32, 60, 60]);
        assert_eq!(base(1000), CAP);
    }

    #[test]
    fn delays_stay_within_half_and_full_base() {
        let mut backoff = Backoff::new(42);
        for n in 1..=200u32 {
            let delay = backoff.after_stream(Duration::ZERO);
            let b = base(n);
            assert!(delay >= b / 2 && delay <= b, "n={n} delay={delay:?}");
        }
        assert_eq!(backoff.failures(), 200);
    }

    #[test]
    fn jitter_spreads_the_delays() {
        let mut backoff = Backoff::new(7);
        let delays: Vec<Duration> = (0..50)
            .map(|_| {
                backoff.reset();
                backoff.after_stream(Duration::ZERO)
            })
            .collect();
        let min = delays.iter().min().unwrap();
        let max = delays.iter().max().unwrap();
        assert!(*max - *min > Duration::from_millis(200), "{min:?}..{max:?}");
    }

    #[test]
    fn a_stable_stream_or_a_reset_starts_over() {
        let mut backoff = Backoff::new(1);
        for _ in 0..5 {
            backoff.after_stream(Duration::from_secs(1));
        }
        assert_eq!(backoff.failures(), 5);
        assert!(backoff.after_stream(Duration::from_secs(60)) <= BASE);
        assert_eq!(backoff.failures(), 1);
        backoff.after_stream(Duration::from_secs(59));
        assert_eq!(backoff.failures(), 2);
        backoff.reset();
        assert!(backoff.after_stream(Duration::ZERO) <= BASE);
    }
}
```

In `crates/gateway-distribution/src/lib.rs`, replace the three `pub mod` lines with:

```rust
pub mod backoff;
pub mod bootstrap;
pub mod connector;
pub mod envelope;
pub mod fence;
pub mod identity;
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gateway-distribution --lib`
Expected: FAIL to compile (`cannot find function verify`, `cannot find function decide`, `cannot find struct Backoff`, …).

- [ ] **Step 3: Implement**

Insert at the top of `crates/gateway-distribution/src/envelope.rs`, above `#[cfg(test)]`:

```rust
//! Envelope checks (spec §5.1, §5.4): run first on every snapshot, before
//! fencing. The payload is not parsed here; only its size and digest are.

use crate::proto;

pub const PAYLOAD_FORMAT: &str = "gateway.example.org/v1alpha1+json";
pub const MAX_PAYLOAD_BYTES: usize = 4_194_304;

pub const ENVELOPE_INVALID: &str = "ENVELOPE_INVALID";
pub const PAYLOAD_FORMAT_UNSUPPORTED: &str = "PAYLOAD_FORMAT_UNSUPPORTED";
pub const PAYLOAD_TOO_LARGE: &str = "PAYLOAD_TOO_LARGE";
pub const PAYLOAD_DIGEST_MISMATCH: &str = "PAYLOAD_DIGEST_MISMATCH";
pub const SECRETS_UNSUPPORTED: &str = "SECRETS_UNSUPPORTED";
pub const RUNTIME_TOO_OLD: &str = "RUNTIME_TOO_OLD";
pub const CAPABILITY_MISSING: &str = "CAPABILITY_MISSING";

/// At most this many errors go into one `ApplyResult`.
pub const MAX_ERRORS: usize = 200;
const MAX_CODE_CHARS: usize = 64;
const MAX_POINTER_CHARS: usize = 512;
const MAX_MESSAGE_CHARS: usize = 512;

/// One NACK reason. Messages never carry values, keys or payload bytes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApplyFailure {
    pub code: String,
    pub pointer: String,
    pub message: String,
}

impl ApplyFailure {
    pub fn new(code: &str, pointer: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code: code.to_string(),
            pointer: pointer.into(),
            message: message.into(),
        }
    }

    fn to_proto(&self) -> proto::ApplyError {
        let cut = |s: &str, n: usize| s.chars().take(n).collect::<String>();
        proto::ApplyError {
            code: cut(&self.code, MAX_CODE_CHARS),
            pointer: cut(&self.pointer, MAX_POINTER_CHARS),
            message: cut(&self.message, MAX_MESSAGE_CHARS),
        }
    }
}

/// At most `MAX_ERRORS` errors, each field cut to its cap.
pub fn errors_to_proto(failures: &[ApplyFailure]) -> Vec<proto::ApplyError> {
    failures
        .iter()
        .take(MAX_ERRORS)
        .map(ApplyFailure::to_proto)
        .collect()
}

/// A checked revision: the fencing key.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RevisionKey {
    pub source_id: String,
    pub epoch: u64,
    pub generation: u64,
    pub snapshot_id: String,
    pub payload_sha256: [u8; 32],
}

impl RevisionKey {
    pub fn to_proto(&self) -> proto::Revision {
        proto::Revision {
            source_id: self.source_id.clone(),
            epoch: self.epoch.to_string(),
            generation: self.generation,
            snapshot_id: self.snapshot_id.clone(),
            payload_sha256: self.payload_sha256.to_vec(),
        }
    }

    pub fn sha_hex(&self) -> String {
        hex(&self.payload_sha256)
    }
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// A snapshot whose envelope passed every check.
#[derive(Debug, Clone)]
pub struct VerifiedSnapshot {
    pub deployment_set_id: String,
    pub revision: RevisionKey,
    pub required_capabilities: Vec<String>,
    pub payload: Vec<u8>,
}

/// Decimal `1 ≤ epoch ≤ 2^63−1` with no leading zeros.
pub fn parse_epoch(text: &str) -> Option<u64> {
    if text.is_empty() || text.starts_with('0') || !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse::<u64>()
        .ok()
        .filter(|e| *e >= 1 && *e <= i64::MAX as u64)
}

/// A lower-case or upper-case 8-4-4-4-12 UUID.
fn is_uuid(text: &str) -> bool {
    let bytes = text.as_bytes();
    bytes.len() == 36
        && bytes.iter().enumerate().all(|(i, b)| match i {
            8 | 13 | 18 | 23 => *b == b'-',
            _ => b.is_ascii_hexdigit(),
        })
}

/// Numeric `MAJOR.MINOR.PATCH`.
fn semver(text: &str) -> Option<(u64, u64, u64)> {
    let mut parts = text.split('.');
    let (a, b, c) = (parts.next()?, parts.next()?, parts.next()?);
    if parts.next().is_some() {
        return None;
    }
    let num = |s: &str| {
        (!s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
            .then(|| s.parse().ok())
            .flatten()
    };
    Some((num(a)?, num(b)?, num(c)?))
}

fn fail(code: &str, pointer: &str, message: &str) -> Vec<ApplyFailure> {
    vec![ApplyFailure::new(code, pointer, message)]
}

/// Checks the envelope of `snapshot` for a node running `runtime_version`.
/// The first failing check decides the NACK. `secrets` is checked first and
/// nothing in it is read, stored or logged.
pub fn verify(
    snapshot: proto::Snapshot,
    runtime_version: &str,
) -> Result<VerifiedSnapshot, Vec<ApplyFailure>> {
    if !snapshot.secrets.is_empty() {
        return Err(fail(
            SECRETS_UNSUPPORTED,
            "/secrets",
            "secret bundles are not supported by this node",
        ));
    }
    if snapshot.payload_format != PAYLOAD_FORMAT {
        return Err(fail(
            PAYLOAD_FORMAT_UNSUPPORTED,
            "/payload_format",
            "this node accepts only gateway.example.org/v1alpha1+json",
        ));
    }
    if snapshot.runtime_config_json.len() > MAX_PAYLOAD_BYTES {
        return Err(fail(
            PAYLOAD_TOO_LARGE,
            "/runtime_config_json",
            "the payload is larger than 4194304 bytes",
        ));
    }
    let set_id = snapshot.deployment_set_id;
    if !is_uuid(&set_id) {
        return Err(fail(
            ENVELOPE_INVALID,
            "/deployment_set_id",
            "deployment_set_id must be a UUID",
        ));
    }
    let Some(revision) = snapshot.revision else {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision",
            "the revision is missing",
        ));
    };
    if revision.source_id != format!("control-plane:{set_id}") {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/source_id",
            "source_id must be control-plane:<deployment_set_id>",
        ));
    }
    let Some(epoch) = parse_epoch(&revision.epoch) else {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/epoch",
            "epoch must be a decimal from 1 to 2^63-1",
        ));
    };
    if revision.generation == 0 || revision.generation > i64::MAX as u64 {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/generation",
            "generation must be at least 1",
        ));
    }
    if revision.snapshot_id != format!("{set_id}/{epoch}/{}", revision.generation) {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/snapshot_id",
            "snapshot_id must be <set_id>/<epoch>/<generation>",
        ));
    }
    let Ok(payload_sha256) = <[u8; 32]>::try_from(revision.payload_sha256.as_slice()) else {
        return Err(fail(
            ENVELOPE_INVALID,
            "/revision/payload_sha256",
            "payload_sha256 must be 32 bytes",
        ));
    };
    if !snapshot.minimum_runtime_version.is_empty() {
        let (Some(minimum), Some(running)) = (
            semver(&snapshot.minimum_runtime_version),
            semver(runtime_version),
        ) else {
            return Err(fail(
                ENVELOPE_INVALID,
                "/minimum_runtime_version",
                "minimum_runtime_version must be MAJOR.MINOR.PATCH",
            ));
        };
        if running < minimum {
            return Err(fail(
                RUNTIME_TOO_OLD,
                "/minimum_runtime_version",
                "this gatewayd is older than the snapshot requires",
            ));
        }
    }
    if openssl::sha::sha256(&snapshot.runtime_config_json) != payload_sha256 {
        return Err(fail(
            PAYLOAD_DIGEST_MISMATCH,
            "/revision/payload_sha256",
            "the payload does not match payload_sha256",
        ));
    }
    Ok(VerifiedSnapshot {
        deployment_set_id: set_id,
        revision: RevisionKey {
            source_id: revision.source_id,
            epoch,
            generation: revision.generation,
            snapshot_id: revision.snapshot_id,
            payload_sha256,
        },
        required_capabilities: snapshot.required_capabilities,
        payload: snapshot.runtime_config_json,
    })
}

/// `CAPABILITY_MISSING`, one error per required name this node lacks, with
/// pointer `/required_capabilities/<i>`.
pub fn missing_capabilities(required: &[String], supported: &[String]) -> Vec<ApplyFailure> {
    required
        .iter()
        .enumerate()
        .filter(|(_, name)| !supported.contains(name))
        .map(|(i, _)| {
            ApplyFailure::new(
                CAPABILITY_MISSING,
                format!("/required_capabilities/{i}"),
                "this node does not support a required capability",
            )
        })
        .collect()
}
```

Insert at the top of `crates/gateway-distribution/src/fence.rs`, above `#[cfg(test)]`:

```rust
//! Fencing (spec §6): what a node does with a verified snapshot given its
//! active revision. The active revision lives in memory only (C3 persists it).

use crate::envelope::RevisionKey;

pub const SOURCE_CHANGED: &str = "SOURCE_CHANGED";
pub const EPOCH_STALE: &str = "EPOCH_STALE";
pub const GENERATION_STALE: &str = "GENERATION_STALE";
pub const GENERATION_CONFLICT: &str = "GENERATION_CONFLICT";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Fence {
    /// Go on to the capability check and the pipeline.
    Accept,
    /// Same revision as the active one: ACK it without re-applying.
    Duplicate,
    /// NACK with this code; the active revision stays.
    Reject(&'static str),
}

/// The §6 table, row by row.
pub fn decide(active: Option<&RevisionKey>, incoming: &RevisionKey) -> Fence {
    let Some(active) = active else {
        return Fence::Accept; // 1
    };
    if incoming.source_id != active.source_id {
        return Fence::Reject(SOURCE_CHANGED); // 2
    }
    if incoming.epoch < active.epoch {
        return Fence::Reject(EPOCH_STALE); // 3
    }
    if incoming.epoch > active.epoch {
        return Fence::Accept; // 4
    }
    match incoming.generation.cmp(&active.generation) {
        std::cmp::Ordering::Less => Fence::Reject(GENERATION_STALE), // 5
        std::cmp::Ordering::Equal if incoming.payload_sha256 == active.payload_sha256 => {
            Fence::Duplicate // 6
        }
        std::cmp::Ordering::Equal => Fence::Reject(GENERATION_CONFLICT), // 7
        std::cmp::Ordering::Greater => Fence::Accept,                    // 8
    }
}
```

Insert at the top of `crates/gateway-distribution/src/backoff.rs`, above `#[cfg(test)]`:

```rust
//! Reconnect backoff (spec §10): after the n-th consecutive failed or ended
//! stream, wait `uniform(0.5·b, b)` with `b = min(60 s, 1 s · 2^(n−1))`. The
//! count resets after a stream stayed open 60 s, and on SIGHUP.

use std::time::Duration;

pub const BASE: Duration = Duration::from_secs(1);
pub const CAP: Duration = Duration::from_secs(60);
/// A stream open at least this long resets the count.
pub const STABLE_STREAM: Duration = Duration::from_secs(60);

/// The base delay `b` for the n-th consecutive failure (n ≥ 1).
pub fn base(n: u32) -> Duration {
    let doublings = n.saturating_sub(1).min(16);
    (BASE * 2u32.pow(doublings)).min(CAP)
}

/// xorshift64*: enough for jitter, seeded per process.
struct Rng(u64);

impl Rng {
    fn next_unit(&mut self) -> f64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        (x.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 11) as f64 / (1u64 << 53) as f64
    }
}

pub struct Backoff {
    failures: u32,
    rng: Rng,
}

impl Backoff {
    /// `seed` 0 is replaced, xorshift needs a non-zero state.
    pub fn new(seed: u64) -> Self {
        Self {
            failures: 0,
            rng: Rng(if seed == 0 {
                0x9E37_79B9_7F4A_7C15
            } else {
                seed
            }),
        }
    }

    /// A seed from the clock and the process id.
    pub fn from_entropy() -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(1);
        Self::new(nanos ^ (u64::from(std::process::id()) << 32))
    }

    pub fn failures(&self) -> u32 {
        self.failures
    }

    pub fn reset(&mut self) {
        self.failures = 0;
    }

    /// The delay before the next attempt, given how long the stream that
    /// just ended stayed open (`Duration::ZERO` when it never opened).
    pub fn after_stream(&mut self, open_for: Duration) -> Duration {
        if open_for >= STABLE_STREAM {
            self.failures = 0;
        }
        self.failures = self.failures.saturating_add(1);
        let b = base(self.failures).as_secs_f64();
        Duration::from_secs_f64(b * (0.5 + 0.5 * self.rng.next_unit()))
    }
}
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test -p gateway-distribution --lib`
Expected: `test result: ok. 25 passed` (14 from Task 2, 6 envelope, 1 fencing table with all eight rows, 4 backoff).

Run: `cargo clippy -p gateway-distribution --all-targets --locked -- -D warnings && cargo fmt --all -- --check`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/lib.rs crates/gateway-distribution/src/envelope.rs crates/gateway-distribution/src/fence.rs crates/gateway-distribution/src/backoff.rs
git commit -m "feat(distribution): check snapshot envelopes, fence revisions and back off reconnects

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: `Reloader::apply_bytes`, `Trigger::Managed` and the managed restart check

**Files:**
- Modify: `crates/gateway-runtime/src/reload.rs`, `crates/gateway-runtime/src/restart.rs`, `crates/gateway-runtime/src/lib.rs`
- Test: `crates/gateway-runtime/src/reload.rs` (new `tests` module), `crates/gateway-runtime/src/restart.rs` (one new test)

**Interfaces:**
- Consumes: the V6 `Reloader`, `ReloaderParts`, `Loaded`, `ReloadOutcome`, `restart_required` on `main`.
- Produces:
  - `gateway_runtime::BytesLoader` = `dyn Fn(&[u8]) -> Result<Loaded, Vec<Problem>> + Send + Sync`; `gateway_runtime::RestartCheck` = `fn(&CompiledConfig, &CompiledConfig) -> Vec<Problem>`.
  - `Trigger::Managed` (`as_str() == "managed"`).
  - `Reloader::new_managed(parts: ReloaderParts, bytes_loader: Box<BytesLoader>) -> Reloader` (restart check `restart_required_managed`; `parts.loader` is never called) and `Reloader::apply_bytes(&self, trigger: Trigger, bytes: &[u8]) -> ReloadOutcome` (same stages as `reload`, waits for a running apply, `Internal` on a reloader built with `new`). `Reloader::new` is unchanged for callers.
  - `gateway_runtime::restart_required_managed(active, candidate) -> Vec<Problem>`: listener id, address, protocol, `http2` and TLS-path changes only (no admin socket, no metrics address).

- [ ] **Step 1: Write the failing tests**

Append to `crates/gateway-runtime/src/reload.rs`:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use crate::events::NoTelemetry;
    use crate::generation::{Generation, prepare_generation};
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    const MINIMAL: &str = include_str!("../../../examples/standalone/gateway-minimal.json");

    fn compile(bytes: &[u8]) -> Result<Loaded, Vec<Problem>> {
        let native = parse_config(bytes).map_err(|e| e.problems)?;
        let config =
            compile_config(native, &CompileContext::standalone()).map_err(|e| e.problems)?;
        let sha256 = openssl::sha::sha256(bytes)
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        Ok(Loaded { config, sha256 })
    }

    fn parts() -> ReloaderParts {
        let first = Snapshot::prepare(compile(MINIMAL.as_bytes()).ok().unwrap().config, 1).unwrap();
        let generation = Generation::new(first);
        ReloaderParts {
            path: PathBuf::from("/etc/gateway/bootstrap.json"),
            loader: Box::new(|_| Err(Vec::new())),
            prepare: Box::new(prepare_generation),
            prepare_timeout: PREPARE_TIMEOUT,
            store: Arc::new(SnapshotStore::new_shared(Arc::clone(&generation.snapshot))),
            tracker: Arc::new(GenerationTracker::new(generation)),
            telemetry: Arc::new(NoTelemetry),
            ready: Arc::new(AtomicBool::new(true)),
            shutting_down: Arc::new(AtomicBool::new(false)),
            initial_sha256: "first".into(),
            jwks: JwksRefreshers::start().unwrap(),
        }
    }

    fn doc() -> Value {
        serde_json::from_str(MINIMAL).unwrap()
    }

    fn bytes(doc: &Value) -> Vec<u8> {
        serde_json::to_vec(doc).unwrap()
    }

    #[test]
    fn apply_bytes_runs_the_reload_pipeline_with_the_managed_trigger() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let mut next = doc();
        next["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
        let payload = bytes(&next);
        let outcome = reloader.apply_bytes(Trigger::Managed, &payload);
        assert!(
            matches!(
                outcome,
                ReloadOutcome::Applied {
                    generation: 2,
                    previous: 1,
                    changed: true,
                    ..
                }
            ),
            "{outcome:?}"
        );
        assert_eq!(reloader.active().generation, 2);
        assert_eq!(
            reloader.active().config_sha256,
            compile(&payload).ok().unwrap().sha256
        );
        let last = reloader.last().unwrap();
        assert_eq!((last.trigger.as_str(), last.result), ("managed", "ok"));
    }

    #[test]
    fn invalid_bytes_and_listener_changes_keep_the_active_generation() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        assert!(matches!(
            reloader.apply_bytes(Trigger::Managed, b"{ nope"),
            ReloadOutcome::Invalid(_)
        ));
        let mut moved = doc();
        moved["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18089");
        match reloader.apply_bytes(Trigger::Managed, &bytes(&moved)) {
            ReloadOutcome::RestartRequired(problems) => {
                assert_eq!(problems[0].pointer, "/spec/listeners/0/address");
            }
            other => panic!("{other:?}"),
        }
        assert_eq!(reloader.active().generation, 1);
    }

    #[test]
    fn managed_apply_ignores_the_bootstrap_owned_fields() {
        let reloader = Reloader::new_managed(parts(), Box::new(compile));
        let mut other = doc();
        other["spec"]["admin"]["socket_path"] = json!("/run/elsewhere/admin.sock");
        other["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:19999");
        assert!(matches!(
            reloader.apply_bytes(Trigger::Managed, &bytes(&other)),
            ReloadOutcome::Applied { .. }
        ));
    }

    #[test]
    fn a_file_reloader_refuses_bytes() {
        let reloader = Reloader::new(parts());
        assert!(matches!(
            reloader.apply_bytes(Trigger::Managed, MINIMAL.as_bytes()),
            ReloadOutcome::Internal
        ));
        assert_eq!(reloader.active().generation, 1);
    }
}
```

In `crates/gateway-runtime/src/restart.rs`, insert before `    #[test]\n    fn renaming_a_listener_needs_a_restart() {`:

```rust
    #[test]
    fn managed_mode_ignores_the_admin_socket_and_metrics_address() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["admin"]["socket_path"] = json!("/run/other/admin.sock");
        changed["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:19090");
        assert!(restart_required_managed(&active, &compile(&changed)).is_empty());
        changed["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18081");
        changed["spec"]["listeners"][0]["http2"] = json!(true);
        assert_eq!(
            pointers(&restart_required_managed(&active, &compile(&changed))),
            ["/spec/listeners/0/address", "/spec/listeners/0/http2"]
        );
    }
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gateway-runtime --lib -- reload::tests restart::tests`
Expected: FAIL to compile (`no function or associated item named new_managed`, `no method named apply_bytes`, `cannot find function restart_required_managed`, `no variant Managed`).

- [ ] **Step 3: Implement**

Apply (save each as a file and `git apply --verbose FILE`; the patches change no test code):

```diff
--- a/crates/gateway-runtime/src/reload.rs
+++ b/crates/gateway-runtime/src/reload.rs
@@ -18,7 +18,7 @@
 use crate::events::{Level, Telemetry, emit};
 use crate::generation::{GenerationTracker, Prepared, guarded, wait_for_jwks};
 use crate::jwks_refresh::JwksRefreshers;
-use crate::restart::restart_required;
+use crate::restart::{restart_required, restart_required_managed};
 use crate::snapshot::{Snapshot, SnapshotStore};
 
 /// Longest a prepare may take before the reload reports `timeout`.
@@ -36,6 +36,14 @@
 /// Reads and compiles the configuration file.
 pub type Loader = dyn Fn(&Path) -> Result<Loaded, Vec<Problem>> + Send + Sync;
 
+/// Compiles configuration bytes received from the control plane (managed
+/// mode). Same compile path and 4 MiB cap as `Loader`.
+pub type BytesLoader = dyn Fn(&[u8]) -> Result<Loaded, Vec<Problem>> + Send + Sync;
+
+/// The changes a reload cannot apply in place: `restart_required` for a
+/// file, `restart_required_managed` for control-plane snapshots.
+pub type RestartCheck = fn(&CompiledConfig, &CompiledConfig) -> Vec<Problem>;
+
 /// Prepares a configuration as a generation, given the active snapshot.
 pub type PrepareFn =
     dyn Fn(CompiledConfig, u64, &Path, &Arc<Snapshot>) -> Result<Prepared, Problem> + Send + Sync;
@@ -44,6 +52,8 @@
 pub enum Trigger {
     Admin,
     Signal,
+    /// A snapshot from the control plane (C2).
+    Managed,
 }
 
 impl Trigger {
@@ -51,6 +61,7 @@
         match self {
             Trigger::Admin => "admin",
             Trigger::Signal => "sighup",
+            Trigger::Managed => "managed",
         }
     }
 }
@@ -144,6 +155,8 @@
     path: PathBuf,
     config_dir: PathBuf,
     loader: Box<Loader>,
+    bytes_loader: Option<Box<BytesLoader>>,
+    restart_check: RestartCheck,
     prepare: Arc<PrepareFn>,
     prepare_timeout: Duration,
     store: Arc<SnapshotStore>,
@@ -174,7 +187,25 @@
 }
 
 impl Reloader {
+    /// A reloader for a configuration file (`gatewayd serve --config`).
     pub fn new(parts: ReloaderParts) -> Self {
+        Self::build(parts, None, restart_required)
+    }
+
+    /// A reloader for control-plane snapshots (`gatewayd serve --managed`):
+    /// `apply_bytes` compiles with `bytes_loader`, and the restart check
+    /// ignores the bootstrap-owned admin socket and metrics address.
+    /// `parts.path` is the bootstrap file; snapshot-relative paths resolve
+    /// against its directory. `parts.loader` is never called.
+    pub fn new_managed(parts: ReloaderParts, bytes_loader: Box<BytesLoader>) -> Self {
+        Self::build(parts, Some(bytes_loader), restart_required_managed)
+    }
+
+    fn build(
+        parts: ReloaderParts,
+        bytes_loader: Option<Box<BytesLoader>>,
+        restart_check: RestartCheck,
+    ) -> Self {
         let config_dir = parts
             .path
             .parent()
@@ -185,6 +216,8 @@
             path: parts.path,
             config_dir,
             loader: parts.loader,
+            bytes_loader,
+            restart_check,
             prepare: Arc::from(parts.prepare),
             prepare_timeout: parts.prepare_timeout,
             store: parts.store,
@@ -225,6 +258,26 @@
     /// Runs one reload. With `wait` false (admin) a running reload makes this
     /// one `Busy`; with `wait` true (SIGHUP) it runs after the running one.
     pub fn reload(&self, trigger: Trigger, wait: bool) -> ReloadOutcome {
+        self.reload_with(trigger, wait, &|| (self.loader)(&self.path))
+    }
+
+    /// Applies configuration bytes from the control plane through the same
+    /// stages as `reload` (managed mode). Waits for a running apply; only a
+    /// prepare stuck past its deadline makes it `Busy`. `Internal` when this
+    /// reloader was not built with `new_managed`.
+    pub fn apply_bytes(&self, trigger: Trigger, bytes: &[u8]) -> ReloadOutcome {
+        let Some(bytes_loader) = self.bytes_loader.as_ref() else {
+            return self.finish(trigger, ReloadOutcome::Internal);
+        };
+        self.reload_with(trigger, true, &|| bytes_loader(bytes))
+    }
+
+    fn reload_with(
+        &self,
+        trigger: Trigger,
+        wait: bool,
+        load: &dyn Fn() -> Result<Loaded, Vec<Problem>>,
+    ) -> ReloadOutcome {
         if !self.ready.load(Ordering::SeqCst) {
             return self.finish(trigger, ReloadOutcome::NotReady);
         }
@@ -249,7 +302,7 @@
         // A panic anywhere in the pipeline (a post-publish hook included) is
         // outcome `internal`: the caller gets an answer, `last` is updated and
         // the SIGHUP thread survives.
-        let outcome = catch_unwind(AssertUnwindSafe(|| self.run())).unwrap_or_else(|_| {
+        let outcome = catch_unwind(AssertUnwindSafe(|| self.run(load))).unwrap_or_else(|_| {
             emit(
                 Level::Error,
                 "reload_panicked",
@@ -276,20 +329,24 @@
         }
     }
 
-    fn run(&self) -> ReloadOutcome {
+    fn run(&self, load: &dyn Fn() -> Result<Loaded, Vec<Problem>>) -> ReloadOutcome {
         if self.prepare_is_stuck() {
             return ReloadOutcome::Busy;
         }
-        let loaded = match (self.loader)(&self.path) {
-            Ok(loaded) => loaded,
-            Err(problems) => return ReloadOutcome::Invalid(problems),
-        };
+        match load() {
+            Ok(loaded) => self.run_loaded(loaded),
+            Err(problems) => ReloadOutcome::Invalid(problems),
+        }
+    }
+
+    /// Every stage after load, shared by `reload` and `apply_bytes`.
+    fn run_loaded(&self, loaded: Loaded) -> ReloadOutcome {
         let unavailable = unavailable_capabilities(&loaded.config);
         if !unavailable.is_empty() {
             return ReloadOutcome::Invalid(unavailable);
         }
         let active = self.store.load();
-        let restart = restart_required(active.config(), &loaded.config);
+        let restart = (self.restart_check)(active.config(), &loaded.config);
         if !restart.is_empty() {
             return ReloadOutcome::RestartRequired(restart);
         }
```

```diff
--- a/crates/gateway-runtime/src/restart.rs
+++ b/crates/gateway-runtime/src/restart.rs
@@ -9,14 +9,45 @@
 /// Every change between `active` and `candidate` that needs a restart. Empty
 /// means the candidate can be reloaded. Messages never contain values.
 pub fn restart_required(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem> {
-    let mut problems = Vec::new();
-    let mut push = |pointer: String, what: &str| {
-        problems.push(Problem::new(
-            RESTART_REQUIRED,
-            pointer,
-            format!("changing {what} requires a restart"),
+    let mut problems = listener_changes(active, candidate);
+    let (old, new) = (&active.native.spec, &candidate.native.spec);
+    if old.admin.socket_path != new.admin.socket_path {
+        problems.push(problem(
+            "/spec/admin/socket_path".into(),
+            "the admin socket path",
         ));
-    };
+    }
+    if old.telemetry.metrics_address != new.telemetry.metrics_address {
+        problems.push(problem(
+            "/spec/telemetry/metrics_address".into(),
+            "the metrics address",
+        ));
+    }
+    problems
+}
+
+/// Managed mode (C2 spec §3.5): the bootstrap owns the admin socket and the
+/// metrics address, so only listener changes need a restart.
+pub fn restart_required_managed(
+    active: &CompiledConfig,
+    candidate: &CompiledConfig,
+) -> Vec<Problem> {
+    listener_changes(active, candidate)
+}
+
+fn problem(pointer: String, what: &str) -> Problem {
+    Problem::new(
+        RESTART_REQUIRED,
+        pointer,
+        format!("changing {what} requires a restart"),
+    )
+}
+
+/// Listener id, address, protocol, `http2` and TLS path changes, one problem
+/// per changed pointer.
+fn listener_changes(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem> {
+    let mut problems = Vec::new();
+    let mut push = |pointer: String, what: &str| problems.push(problem(pointer, what));
     if active.listeners.len() != candidate.listeners.len() {
         push("/spec/listeners".into(), "the number of listeners");
     } else {
@@ -52,16 +83,6 @@
             }
         }
     }
-    let (old, new) = (&active.native.spec, &candidate.native.spec);
-    if old.admin.socket_path != new.admin.socket_path {
-        push("/spec/admin/socket_path".into(), "the admin socket path");
-    }
-    if old.telemetry.metrics_address != new.telemetry.metrics_address {
-        push(
-            "/spec/telemetry/metrics_address".into(),
-            "the metrics address",
-        );
-    }
     problems
 }
 
```

```diff
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -41,10 +41,10 @@
 pub use plugin_step::{PLUGIN_INVALID, PLUGIN_UNAVAILABLE, PluginSet};
 pub use proxy::{GatewayProxy, RequestCtx, classify};
 pub use reload::{
-    ActiveInfo, JWKS_PREFETCH, Loaded, Loader, PREPARE_TIMEOUT, PrepareFn, ReloadOutcome,
-    ReloadReport, Reloader, ReloaderParts, Trigger,
+    ActiveInfo, BytesLoader, JWKS_PREFETCH, Loaded, Loader, PREPARE_TIMEOUT, PrepareFn,
+    ReloadOutcome, ReloadReport, Reloader, ReloaderParts, RestartCheck, Trigger,
 };
-pub use restart::{RESTART_REQUIRED, restart_required};
+pub use restart::{RESTART_REQUIRED, restart_required, restart_required_managed};
 pub use server::{
     GRACE_PERIOD_SECONDS, NoUpgradeShutdown, SHUTDOWN_TIMEOUT_SECONDS, ServerHooks, build_server,
     run_args,
```

`run()` is split so every stage after load (`run_loaded`) is shared by `reload` and `apply_bytes`, none duplicated.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test -p gateway-runtime --lib -- reload::tests restart::tests`
Expected: `test result: ok. 12 passed` (4 reload, 8 restart).

Run: `cargo test --workspace --locked && cargo clippy --workspace --all-targets --locked -- -D warnings && cargo fmt --all -- --check`
Expected: all pass (the V6 admin, SIGHUP and reload tests are unchanged).

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/reload.rs crates/gateway-runtime/src/restart.rs crates/gateway-runtime/src/lib.rs
git commit -m "feat(runtime): apply control-plane bytes through the reload pipeline

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: The distribution client

**Files:**
- Create: `crates/gateway-distribution/src/status.rs`, `crates/gateway-distribution/src/client.rs` (each with its unit tests)
- Modify: `crates/gateway-distribution/src/lib.rs`

**Interfaces:**
- Consumes: `bootstrap::Bootstrap`, `identity::{Identity, reload, load_trust, now_ms}` (Task 2); `envelope::*`, `fence::{decide, Fence, GENERATION_CONFLICT}`, `backoff::Backoff` (Task 3); `connector::{ssl_connector, OpenSslConnector}` (Task 1).
- Produces:
  - `gateway_distribution::status::ManagedStatus`: `new(node_id: &str, endpoint: &str)`, `node_id()`, `set_identity(serial: &str, not_after_ms: i64, loaded_at_ms: u64)`, `connected_at(at_ms)`, `disconnected(error: &str, next_ms: u64)`, `is_connected() -> bool`, `record_apply(at_ms, snapshot_id: &str, ack: bool, errors: &[ApplyFailure])`, `set_active(deployment_set_id: &str, revision: &RevisionKey)`, `active_numbers() -> (u64, u64)`, `to_json() -> serde_json::Value` (the `managed` object of spec §3.6), public counters `apply_ack`, `apply_nack`, `reconnects: AtomicU64`.
  - `gateway_distribution::client`: `HEARTBEAT_INTERVAL` (10 s), `IDLE_TIMEOUT` (30 s), `DECODE_CAP` (8 MiB), `ENCODE_CAP` (256 KiB); `#[derive(Debug, Clone, PartialEq, Eq)] enum ApplyOutcome { Applied, Rejected(Vec<ApplyFailure>) }`; `trait Apply: Send + Sync + 'static { fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome; }`; `enum EventLevel { Error, Warn, Info, Debug }`; `type Events = Arc<dyn Fn(EventLevel, &'static str, serde_json::Value) + Send + Sync>`; `struct ClientConfig { bootstrap: Bootstrap, identity: Identity, runtime_version: String, capabilities: Vec<String> }`; `enum Step { Apply(VerifiedSnapshot), Reply(proto::ApplyResult) }`; `struct Fencing` with `new(node_id, capabilities, runtime_version)`, `active()`, `on_snapshot(proto::Snapshot, &Events) -> Step`, `on_outcome(&VerifiedSnapshot, &ApplyOutcome) -> proto::ApplyResult`, `hello() -> proto::NodeMessage`; `code_name(tonic::Code) -> &'static str`; `struct ClientHandle` with `reconnect_now(&self)` and `shutdown(&self, within: Duration)`; `spawn(config: ClientConfig, apply: Arc<dyn Apply>, events: Events, status: Arc<ManagedStatus>) -> io::Result<ClientHandle>` (threads `managed-apply` and `managed-client`).
  - crate root re-exports: `Apply`, `ApplyOutcome`, `ClientConfig`, `ClientHandle`, `EventLevel`, `Events`, `ApplyFailure`, `RevisionKey`, `VerifiedSnapshot`, `ManagedStatus`.

- [ ] **Step 1: Write the failing tests**

Create `crates/gateway-distribution/src/status.rs` with only its tests:

```rust
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_status_starts_waiting_and_follows_the_client() {
        let status = ManagedStatus::new("edge-1", "https://cp:8471");
        status.set_identity("1f", 2000, 1000);
        let before = status.to_json();
        assert_eq!(before["state"], "waiting_for_snapshot");
        assert_eq!(before["active"], Value::Null);
        assert_eq!(before["control_plane"]["connected"], false);
        assert_eq!(
            before["identity"],
            json!({ "serial": "1f", "not_after_ms": 2000, "loaded_at_ms": 1000 })
        );

        status.connected_at(5);
        let key = RevisionKey {
            source_id: "control-plane:s".into(),
            epoch: 2,
            generation: 7,
            snapshot_id: "s/2/7".into(),
            payload_sha256: [0xab; 32],
        };
        status.set_active("s", &key);
        status.record_apply(6, "s/2/7", true, &[]);
        let after = status.to_json();
        assert_eq!(after["state"], "active");
        assert_eq!(after["deployment_set_id"], "s");
        assert_eq!(after["active"]["payload_sha256"], "ab".repeat(32));
        assert_eq!(after["last_apply"]["status"], "ack");
        assert_eq!(status.active_numbers(), (2, 7));
        assert_eq!(status.apply_ack.load(Ordering::Relaxed), 1);

        status.disconnected("UNAVAILABLE heartbeat_timeout", 99);
        let lost = status.to_json();
        assert_eq!(lost["control_plane"]["connected"], false);
        assert_eq!(
            lost["control_plane"]["last_error"],
            "UNAVAILABLE heartbeat_timeout"
        );
        assert_eq!(lost["control_plane"]["next_attempt_at_ms"], 99);
    }
}
```

Create `crates/gateway-distribution/src/client.rs` with only its tests:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use crate::envelope::tests::{SET, snapshot};

    type Seen = Arc<std::sync::Mutex<Vec<(EventLevel, String, Value)>>>;

    fn events() -> (Events, Seen) {
        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
        let sink = Arc::clone(&seen);
        let events: Events = Arc::new(move |level, name, fields| {
            sink.lock().unwrap().push((level, name.to_string(), fields))
        });
        (events, seen)
    }

    fn fencing() -> Fencing {
        Fencing::new("edge-1", vec!["routing".into(), "managed".into()], "0.2.0")
    }

    fn reply(step: Step) -> proto::ApplyResult {
        match step {
            Step::Reply(reply) => reply,
            Step::Apply(_) => panic!("expected a reply"),
        }
    }

    fn verified(step: Step) -> VerifiedSnapshot {
        match step {
            Step::Apply(v) => v,
            Step::Reply(r) => panic!("expected an apply, got {r:?}"),
        }
    }

    #[test]
    fn a_first_snapshot_is_applied_and_becomes_active_only_on_success() {
        let (events, _) = events();
        let mut fencing = fencing();
        let v = verified(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        let nack = fencing.on_outcome(
            &v,
            &ApplyOutcome::Rejected(vec![ApplyFailure::new("INVALID_VALUE", "/spec", "bad")]),
        );
        assert_eq!(
            (nack.status, nack.active_revision.is_none()),
            (ApplyStatus::Nack as i32, true)
        );
        assert_eq!(nack.errors[0].code, "INVALID_VALUE");
        assert!(fencing.active().is_none());
        let ack = fencing.on_outcome(&v, &ApplyOutcome::Applied);
        assert_eq!(ack.status, ApplyStatus::Ack as i32);
        assert_eq!(ack.active_revision.unwrap().generation, 3);
        assert_eq!(ack.attempted_snapshot_id, format!("{SET}/1/3"));
    }

    #[test]
    fn duplicates_are_acked_without_an_apply_and_conflicts_raise_an_event() {
        let (events, seen) = events();
        let mut fencing = fencing();
        let v = verified(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        fencing.on_outcome(&v, &ApplyOutcome::Applied);
        let duplicate = reply(fencing.on_snapshot(snapshot(1, 3, b"{}"), &events));
        assert_eq!(duplicate.status, ApplyStatus::Ack as i32);
        let conflict = reply(fencing.on_snapshot(snapshot(1, 3, b"{ }"), &events));
        assert_eq!(conflict.errors[0].code, GENERATION_CONFLICT);
        assert_eq!(conflict.active_revision.unwrap().generation, 3);
        let seen = seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        assert_eq!(
            (seen[0].0, seen[0].1.as_str()),
            (EventLevel::Error, "generation_conflict")
        );
        assert_eq!(seen[0].2["active_sha256"].as_str().unwrap().len(), 64);
        let stale = reply(fencing.on_snapshot(snapshot(1, 2, b"{}"), &events));
        assert_eq!(stale.errors[0].code, fence::GENERATION_STALE);
        assert!(matches!(
            fencing.on_snapshot(snapshot(2, 1, b"[]"), &events),
            Step::Apply(_)
        ));
    }

    #[test]
    fn envelope_and_capability_failures_are_nacked_with_the_attempted_id() {
        let (events, _) = events();
        let fencing = fencing();
        let mut bad = snapshot(1, 1, b"{}");
        bad.revision.as_mut().unwrap().payload_sha256 = vec![0; 32];
        let nack = reply(fencing.on_snapshot(bad, &events));
        assert_eq!(nack.errors[0].code, envelope::PAYLOAD_DIGEST_MISMATCH);
        assert_eq!(nack.attempted_snapshot_id, format!("{SET}/1/1"));
        let mut needs = snapshot(1, 1, b"{}");
        needs.required_capabilities.push("unknown_cap".into());
        let nack = reply(fencing.on_snapshot(needs, &events));
        assert_eq!(
            (
                nack.errors[0].code.as_str(),
                nack.errors[0].pointer.as_str()
            ),
            (envelope::CAPABILITY_MISSING, "/required_capabilities/2")
        );
    }

    #[test]
    fn hello_carries_the_active_revision_and_no_set_id() {
        let (events, _) = events();
        let mut fencing = fencing();
        let Some(node_message::Payload::Hello(hello)) = fencing.hello().payload else {
            panic!()
        };
        assert_eq!(
            (hello.node_id.as_str(), hello.deployment_set_id.as_str()),
            ("edge-1", "")
        );
        assert_eq!(hello.supported_payload_formats, [PAYLOAD_FORMAT]);
        assert!(hello.active_revision.is_none());
        let v = verified(fencing.on_snapshot(snapshot(4, 9, b"{}"), &events));
        fencing.on_outcome(&v, &ApplyOutcome::Applied);
        let Some(node_message::Payload::Hello(hello)) = fencing.hello().payload else {
            panic!()
        };
        assert_eq!(hello.active_revision.unwrap().epoch, "4");
    }

    #[test]
    fn status_codes_are_named_like_the_spec() {
        let status = tonic::Status::permission_denied("node_not_registered");
        assert_eq!(describe(&status), "PERMISSION_DENIED node_not_registered");
        assert_eq!(level_of(&status), EventLevel::Error);
        assert_eq!(
            level_of(&tonic::Status::unavailable("shutting_down")),
            EventLevel::Warn
        );
    }
}
```

Replace `crates/gateway-distribution/src/lib.rs` with:

```rust
//! Managed mode (C2): the node side of `ConfigurationService.Connect`.
//! No Pingora dependency: snapshots reach the gateway through the `Apply`
//! trait, implemented in `apps/gatewayd/src/managed.rs`.

pub mod backoff;
pub mod bootstrap;
pub mod client;
pub mod connector;
pub mod envelope;
pub mod fence;
pub mod identity;
pub mod status;

/// Generated by `cargo run --locked -p proto-gen` from
/// `contracts/proto/gateway/control/v1/control.proto`; never edit by hand.
#[allow(clippy::all, clippy::pedantic, missing_docs)]
pub mod proto {
    include!("proto/gateway.control.v1.rs");
}

pub use client::{Apply, ApplyOutcome, ClientConfig, ClientHandle, EventLevel, Events};
pub use envelope::{ApplyFailure, RevisionKey, VerifiedSnapshot};
pub use status::ManagedStatus;
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gateway-distribution --lib`
Expected: FAIL to compile (`cannot find struct ManagedStatus`, `cannot find struct Fencing`, `cannot find enum ApplyOutcome`, …).

- [ ] **Step 3: Implement**

Insert at the top of `crates/gateway-distribution/src/status.rs`, above `#[cfg(test)]`:

```rust
//! What the node reports about managed mode: the `managed` object of
//! `/v1/status` (spec §3.6) and the `managed_*` metrics. Written by the
//! client thread, read by the admin and metrics threads.

use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{Value, json};

use crate::envelope::{ApplyFailure, RevisionKey};

#[derive(Debug, Clone, PartialEq, Eq)]
struct LastApply {
    at_ms: u64,
    snapshot_id: String,
    status: &'static str,
    errors: Vec<ApplyFailure>,
}

#[derive(Debug, Default)]
struct Inner {
    deployment_set_id: Option<String>,
    connected: bool,
    connected_at_ms: Option<u64>,
    last_error: Option<String>,
    next_attempt_at_ms: Option<u64>,
    active: Option<RevisionKey>,
    last_apply: Option<LastApply>,
    serial: String,
    not_after_ms: i64,
    loaded_at_ms: u64,
}

pub struct ManagedStatus {
    node_id: String,
    endpoint: String,
    inner: Mutex<Inner>,
    pub apply_ack: AtomicU64,
    pub apply_nack: AtomicU64,
    pub reconnects: AtomicU64,
}

impl ManagedStatus {
    pub fn new(node_id: &str, endpoint: &str) -> Self {
        Self {
            node_id: node_id.to_string(),
            endpoint: endpoint.to_string(),
            inner: Mutex::new(Inner::default()),
            apply_ack: AtomicU64::new(0),
            apply_nack: AtomicU64::new(0),
            reconnects: AtomicU64::new(0),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn node_id(&self) -> &str {
        &self.node_id
    }

    pub fn set_identity(&self, serial: &str, not_after_ms: i64, loaded_at_ms: u64) {
        let mut inner = self.lock();
        inner.serial = serial.to_string();
        inner.not_after_ms = not_after_ms;
        inner.loaded_at_ms = loaded_at_ms;
    }

    pub fn connected_at(&self, at_ms: u64) {
        let mut inner = self.lock();
        inner.connected = true;
        inner.connected_at_ms = Some(at_ms);
        inner.last_error = None;
        inner.next_attempt_at_ms = None;
    }

    /// The stream ended (or never opened) with `error`; the next attempt is at `next_ms`.
    pub fn disconnected(&self, error: &str, next_ms: u64) {
        let mut inner = self.lock();
        inner.connected = false;
        inner.last_error = Some(error.to_string());
        inner.next_attempt_at_ms = Some(next_ms);
    }

    pub fn is_connected(&self) -> bool {
        self.lock().connected
    }

    pub fn record_apply(&self, at_ms: u64, snapshot_id: &str, ack: bool, errors: &[ApplyFailure]) {
        let counter = if ack {
            &self.apply_ack
        } else {
            &self.apply_nack
        };
        counter.fetch_add(1, Ordering::Relaxed);
        self.lock().last_apply = Some(LastApply {
            at_ms,
            snapshot_id: snapshot_id.to_string(),
            status: if ack { "ack" } else { "nack" },
            errors: errors.to_vec(),
        });
    }

    pub fn set_active(&self, deployment_set_id: &str, revision: &RevisionKey) {
        let mut inner = self.lock();
        inner.deployment_set_id = Some(deployment_set_id.to_string());
        inner.active = Some(revision.clone());
    }

    /// `(epoch, generation)` of the active revision, `(0, 0)` before one.
    pub fn active_numbers(&self) -> (u64, u64) {
        self.lock()
            .active
            .as_ref()
            .map_or((0, 0), |a| (a.epoch, a.generation))
    }

    pub fn to_json(&self) -> Value {
        let inner = self.lock();
        let active = inner.active.as_ref().map(|a| {
            json!({
                "source_id": a.source_id,
                "epoch": a.epoch,
                "generation": a.generation,
                "snapshot_id": a.snapshot_id,
                "payload_sha256": a.sha_hex(),
            })
        });
        let last_apply = inner.last_apply.as_ref().map(|l| {
            json!({
                "at_ms": l.at_ms,
                "snapshot_id": l.snapshot_id,
                "status": l.status,
                "errors": l.errors.iter().map(|e| json!({ "code": e.code, "pointer": e.pointer, "message": e.message })).collect::<Vec<_>>(),
            })
        });
        json!({
            "node_id": self.node_id,
            "deployment_set_id": inner.deployment_set_id,
            "state": if inner.active.is_some() { "active" } else { "waiting_for_snapshot" },
            "control_plane": {
                "endpoint": self.endpoint,
                "connected": inner.connected,
                "connected_at_ms": inner.connected_at_ms,
                "last_error": inner.last_error,
                "next_attempt_at_ms": inner.next_attempt_at_ms,
            },
            "active": active,
            "last_apply": last_apply,
            "identity": {
                "serial": inner.serial,
                "not_after_ms": inner.not_after_ms,
                "loaded_at_ms": inner.loaded_at_ms,
            },
        })
    }
}
```

Insert at the top of `crates/gateway-distribution/src/client.rs`, above `#[cfg(test)]`:

```rust
//! The distribution client (spec §4, §5, §10): one mTLS `Connect` stream at a
//! time on the `managed-client` thread (its own current-thread tokio
//! runtime), snapshots applied on the `managed-apply` thread, heartbeats every
//! 10 s while an apply runs, reconnect with backoff.
//!
//! `Fencing` holds every decision that needs no I/O and is unit-tested; the
//! async loop only moves messages.

use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Arc;
use std::sync::atomic::Ordering;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use serde_json::{Value, json};
use tokio::sync::{mpsc, oneshot};
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::Endpoint;

use crate::backoff::Backoff;
use crate::bootstrap::Bootstrap;
use crate::connector::{OpenSslConnector, ssl_connector};
use crate::envelope::{
    self, ApplyFailure, PAYLOAD_FORMAT, RevisionKey, VerifiedSnapshot, errors_to_proto,
};
use crate::fence::{self, Fence, GENERATION_CONFLICT};
use crate::identity::{self, Identity, now_ms};
use crate::proto::configuration_service_client::ConfigurationServiceClient;
use crate::proto::{self, ApplyStatus, control_message, node_message};
use crate::status::ManagedStatus;

pub const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(10);
/// Nothing received for this long ends the stream (also right after Hello).
pub const IDLE_TIMEOUT: Duration = Duration::from_secs(30);
pub const DECODE_CAP: usize = 8 * 1024 * 1024;
pub const ENCODE_CAP: usize = 256 * 1024;
/// TCP, TLS and the HTTP/2 handshake together.
const CHANNEL_TIMEOUT: Duration = Duration::from_secs(15);

/// What applying a snapshot gave.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ApplyOutcome {
    Applied,
    Rejected(Vec<ApplyFailure>),
}

/// The gateway side of an apply (implemented in `apps/gatewayd/src/managed.rs`).
/// Called on the `managed-apply` thread only; may block for a long time.
pub trait Apply: Send + Sync + 'static {
    fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome;
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventLevel {
    Error,
    Warn,
    Info,
    Debug,
}

/// Where the client writes its event lines (`gatewayd` routes them through
/// its level-filtered event queue).
pub type Events = Arc<dyn Fn(EventLevel, &'static str, Value) + Send + Sync>;

pub struct ClientConfig {
    pub bootstrap: Bootstrap,
    pub identity: Identity,
    /// `gatewayd`'s `CARGO_PKG_VERSION`.
    pub runtime_version: String,
    /// The enforced capability list of `/v1/status`.
    pub capabilities: Vec<String>,
}

/// What to do with one received snapshot.
#[derive(Debug)]
pub enum Step {
    /// Hand it to the pipeline.
    Apply(VerifiedSnapshot),
    /// Answer at once (NACK, or ACK of a duplicate).
    Reply(proto::ApplyResult),
}

/// The node's fencing state: the active revision, in memory only.
pub struct Fencing {
    node_id: String,
    capabilities: Vec<String>,
    runtime_version: String,
    active: Option<RevisionKey>,
}

fn result(
    node_id: &str,
    attempted: &str,
    ack: bool,
    active: Option<&RevisionKey>,
    errors: &[ApplyFailure],
) -> proto::ApplyResult {
    proto::ApplyResult {
        node_id: node_id.to_string(),
        attempted_snapshot_id: attempted.to_string(),
        status: if ack {
            ApplyStatus::Ack
        } else {
            ApplyStatus::Nack
        } as i32,
        active_revision: active.map(RevisionKey::to_proto),
        errors: errors_to_proto(errors),
    }
}

fn fence_failure(code: &'static str) -> ApplyFailure {
    let (pointer, message) = match code {
        fence::SOURCE_CHANGED => (
            "/revision/source_id",
            "the snapshot is from another deployment set; moving a node needs a restart",
        ),
        fence::EPOCH_STALE => (
            "/revision/epoch",
            "the snapshot's epoch is older than the active one",
        ),
        fence::GENERATION_STALE => (
            "/revision/generation",
            "the snapshot's generation is older than the active one",
        ),
        _ => (
            "/revision/payload_sha256",
            "the active revision has the same generation with other content",
        ),
    };
    ApplyFailure::new(code, pointer, message)
}

impl Fencing {
    pub fn new(node_id: &str, capabilities: Vec<String>, runtime_version: &str) -> Self {
        Self {
            node_id: node_id.to_string(),
            capabilities,
            runtime_version: runtime_version.to_string(),
            active: None,
        }
    }

    pub fn active(&self) -> Option<&RevisionKey> {
        self.active.as_ref()
    }

    /// Envelope checks, then fencing, then the capability check (spec §6).
    pub fn on_snapshot(&self, snapshot: proto::Snapshot, events: &Events) -> Step {
        let attempted = snapshot
            .revision
            .as_ref()
            .map(|r| r.snapshot_id.clone())
            .unwrap_or_default();
        let verified = match envelope::verify(snapshot, &self.runtime_version) {
            Ok(verified) => verified,
            Err(errors) => {
                return Step::Reply(result(
                    &self.node_id,
                    &attempted,
                    false,
                    self.active(),
                    &errors,
                ));
            }
        };
        match fence::decide(self.active(), &verified.revision) {
            Fence::Duplicate => {
                Step::Reply(result(&self.node_id, &attempted, true, self.active(), &[]))
            }
            Fence::Reject(code) => {
                if code == GENERATION_CONFLICT {
                    let active = self.active().map(RevisionKey::sha_hex);
                    events(
                        EventLevel::Error,
                        "generation_conflict",
                        json!({ "snapshot_id": attempted, "active_sha256": active, "incoming_sha256": verified.revision.sha_hex() }),
                    );
                }
                Step::Reply(result(
                    &self.node_id,
                    &attempted,
                    false,
                    self.active(),
                    &[fence_failure(code)],
                ))
            }
            Fence::Accept => {
                let missing = envelope::missing_capabilities(
                    &verified.required_capabilities,
                    &self.capabilities,
                );
                if missing.is_empty() {
                    Step::Apply(verified)
                } else {
                    Step::Reply(result(
                        &self.node_id,
                        &attempted,
                        false,
                        self.active(),
                        &missing,
                    ))
                }
            }
        }
    }

    /// Records the pipeline's outcome; only an applied snapshot moves the
    /// active revision.
    pub fn on_outcome(
        &mut self,
        verified: &VerifiedSnapshot,
        outcome: &ApplyOutcome,
    ) -> proto::ApplyResult {
        let id = &verified.revision.snapshot_id;
        match outcome {
            ApplyOutcome::Applied => {
                self.active = Some(verified.revision.clone());
                result(&self.node_id, id, true, self.active(), &[])
            }
            ApplyOutcome::Rejected(errors) => {
                result(&self.node_id, id, false, self.active(), errors)
            }
        }
    }

    pub fn hello(&self) -> proto::NodeMessage {
        proto::NodeMessage {
            payload: Some(node_message::Payload::Hello(proto::Hello {
                node_id: self.node_id.clone(),
                deployment_set_id: String::new(),
                runtime_version: self.runtime_version.clone(),
                supported_payload_formats: vec![PAYLOAD_FORMAT.to_string()],
                capabilities: self.capabilities.clone(),
                active_revision: self.active().map(RevisionKey::to_proto),
            })),
        }
    }
}

/// gRPC status names as the spec writes them.
pub fn code_name(code: tonic::Code) -> &'static str {
    use tonic::Code::*;
    match code {
        Ok => "OK",
        Cancelled => "CANCELLED",
        Unknown => "UNKNOWN",
        InvalidArgument => "INVALID_ARGUMENT",
        DeadlineExceeded => "DEADLINE_EXCEEDED",
        NotFound => "NOT_FOUND",
        AlreadyExists => "ALREADY_EXISTS",
        PermissionDenied => "PERMISSION_DENIED",
        ResourceExhausted => "RESOURCE_EXHAUSTED",
        FailedPrecondition => "FAILED_PRECONDITION",
        Aborted => "ABORTED",
        OutOfRange => "OUT_OF_RANGE",
        Unimplemented => "UNIMPLEMENTED",
        Internal => "INTERNAL",
        Unavailable => "UNAVAILABLE",
        DataLoss => "DATA_LOSS",
        Unauthenticated => "UNAUTHENTICATED",
    }
}

enum Command {
    Reconnect,
    Shutdown,
}

/// Why a stream ended.
enum End {
    /// Never opened: connect, TLS or the RPC itself failed.
    Failed(String, EventLevel),
    /// Opened, then ended.
    Closed(String, EventLevel),
    Reconnect,
    Shutdown,
}

/// The running client. `reconnect_now` is SIGHUP's action.
pub struct ClientHandle {
    commands: mpsc::UnboundedSender<Command>,
    thread: std::sync::Mutex<Option<JoinHandle<()>>>,
}

impl ClientHandle {
    /// Closes the current stream and reconnects at once with the backoff
    /// reset; the identity is re-read on that attempt.
    pub fn reconnect_now(&self) {
        let _ = self.commands.send(Command::Reconnect);
    }

    /// Closes the stream and waits at most `within` for the thread to end.
    pub fn shutdown(&self, within: Duration) {
        let _ = self.commands.send(Command::Shutdown);
        let deadline = Instant::now() + within;
        let thread = self.thread.lock().unwrap_or_else(|e| e.into_inner()).take();
        if let Some(thread) = thread {
            while !thread.is_finished() && Instant::now() < deadline {
                std::thread::sleep(Duration::from_millis(10));
            }
            if thread.is_finished() {
                let _ = thread.join();
            }
        }
    }
}

type Job = (VerifiedSnapshot, oneshot::Sender<ApplyOutcome>);

/// Starts the `managed-apply` and `managed-client` threads.
pub fn spawn(
    config: ClientConfig,
    apply: Arc<dyn Apply>,
    events: Events,
    status: Arc<ManagedStatus>,
) -> std::io::Result<ClientHandle> {
    let (jobs_tx, jobs_rx) = std::sync::mpsc::channel::<Job>();
    std::thread::Builder::new()
        .name("managed-apply".into())
        .spawn(move || {
            while let Ok((snapshot, reply)) = jobs_rx.recv() {
                let outcome = catch_unwind(AssertUnwindSafe(|| apply.apply(&snapshot)))
                    .unwrap_or_else(|_| {
                        ApplyOutcome::Rejected(vec![ApplyFailure::new(
                            "INTERNAL",
                            "",
                            "the apply failed unexpectedly",
                        )])
                    });
                let _ = reply.send(outcome);
            }
        })?;
    let (commands, commands_rx) = mpsc::unbounded_channel();
    let thread = std::thread::Builder::new()
        .name("managed-client".into())
        .spawn(move || {
            let runtime = match tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            {
                Ok(runtime) => runtime,
                Err(_) => {
                    events(
                        EventLevel::Error,
                        "managed_client_failed",
                        json!({ "reason": "runtime" }),
                    );
                    return;
                }
            };
            let mut client = Client {
                fencing: Fencing::new(
                    &config.identity.node_id,
                    config.capabilities.clone(),
                    &config.runtime_version,
                ),
                config,
                trust: Vec::new(),
                events,
                status,
                jobs: jobs_tx,
                commands: commands_rx,
                heartbeat: 0,
            };
            runtime.block_on(client.run());
        })?;
    Ok(ClientHandle {
        commands,
        thread: std::sync::Mutex::new(Some(thread)),
    })
}

struct Client {
    config: ClientConfig,
    trust: Vec<openssl::x509::X509>,
    fencing: Fencing,
    events: Events,
    status: Arc<ManagedStatus>,
    jobs: std::sync::mpsc::Sender<Job>,
    commands: mpsc::UnboundedReceiver<Command>,
    heartbeat: u64,
}

impl Client {
    async fn run(&mut self) {
        let mut backoff = Backoff::from_entropy();
        let mut first = true;
        loop {
            if !first {
                self.status.reconnects.fetch_add(1, Ordering::Relaxed);
                self.reload_identity();
            }
            first = false;
            let started = Instant::now();
            let end = self.stream().await;
            let open_for = started.elapsed();
            let (reason, level, opened) = match end {
                End::Shutdown => return,
                End::Reconnect => {
                    backoff.reset();
                    self.status.disconnected("reconnect requested", now_ms());
                    continue;
                }
                End::Failed(reason, level) => (reason, level, false),
                End::Closed(reason, level) => (reason, level, true),
            };
            let delay = backoff.after_stream(if opened { open_for } else { Duration::ZERO });
            self.status
                .disconnected(&reason, now_ms() + delay.as_millis() as u64);
            (self.events)(
                level,
                "managed_disconnected",
                json!({ "reason": reason, "retry_in_ms": delay.as_millis() as u64 }),
            );
            tokio::select! {
                _ = tokio::time::sleep(delay) => {}
                command = self.commands.recv() => match command {
                    Some(Command::Reconnect) => backoff.reset(),
                    Some(Command::Shutdown) | None => return,
                },
            }
        }
    }

    /// Re-reads the identity and the CA bundle; a failure keeps the old ones.
    fn reload_identity(&mut self) {
        let b = &self.config.bootstrap;
        match identity::reload(
            &self.config.identity,
            &b.certificate_file,
            &b.private_key_file,
        ) {
            Ok(next) => {
                self.status
                    .set_identity(&next.serial, next.not_after_ms, next.loaded_at_ms);
                self.config.identity = next;
            }
            Err(error) => {
                let p = error.problem();
                (self.events)(
                    EventLevel::Warn,
                    "identity_reload_failed",
                    json!({ "code": p.code, "pointer": p.pointer }),
                );
            }
        }
    }

    fn load_trust(&mut self) {
        match identity::load_trust(&self.config.bootstrap.ca_file) {
            Ok(trust) => self.trust = trust,
            Err(error) => {
                let p = error.problem();
                (self.events)(
                    EventLevel::Warn,
                    "identity_reload_failed",
                    json!({ "code": p.code, "pointer": p.pointer }),
                );
            }
        }
    }

    async fn stream(&mut self) -> End {
        self.load_trust();
        if !self.config.identity.valid_at(now_ms() as i64) {
            (self.events)(
                EventLevel::Warn,
                "identity_expired",
                json!({ "serial": self.config.identity.serial }),
            );
        }
        let tls = match ssl_connector(
            &self.config.identity.chain,
            &self.config.identity.key,
            &self.trust,
        ) {
            Ok(tls) => tls,
            Err(_) => {
                return End::Failed(
                    "TLS_SETUP the identity or CA bundle is unusable".into(),
                    EventLevel::Error,
                );
            }
        };
        let connector = OpenSslConnector::new(tls, &self.config.bootstrap.server_name);
        let endpoint = match Endpoint::from_shared(self.config.bootstrap.endpoint.clone()) {
            Ok(endpoint) => endpoint,
            Err(_) => return End::Failed("ENDPOINT_INVALID".into(), EventLevel::Error),
        };
        let channel =
            match tokio::time::timeout(CHANNEL_TIMEOUT, endpoint.connect_with_connector(connector))
                .await
            {
                Ok(Ok(channel)) => channel,
                Ok(Err(error)) => {
                    return End::Failed(
                        format!("CONNECT_FAILED {}", error_kind(&error)),
                        EventLevel::Warn,
                    );
                }
                Err(_) => return End::Failed("CONNECT_FAILED timeout".into(), EventLevel::Warn),
            };
        let mut rpc = ConfigurationServiceClient::new(channel)
            .max_decoding_message_size(DECODE_CAP)
            .max_encoding_message_size(ENCODE_CAP);
        let (tx, rx) = mpsc::channel::<proto::NodeMessage>(16);
        let _ = tx.try_send(self.fencing.hello());
        let mut inbound =
            match tokio::time::timeout(IDLE_TIMEOUT, rpc.connect(ReceiverStream::new(rx))).await {
                Ok(Ok(response)) => response.into_inner(),
                Ok(Err(status)) => return End::Failed(describe(&status), level_of(&status)),
                Err(_) => {
                    return End::Failed("UNAVAILABLE no answer to Hello".into(), EventLevel::Warn);
                }
            };
        self.status.connected_at(now_ms());
        (self.events)(
            EventLevel::Info,
            "managed_connected",
            json!({ "node_id": self.config.identity.node_id }),
        );
        let mut idle = tokio::time::Instant::now() + IDLE_TIMEOUT;
        let mut beat = tokio::time::interval_at(
            tokio::time::Instant::now() + HEARTBEAT_INTERVAL,
            HEARTBEAT_INTERVAL,
        );
        self.heartbeat = 0;
        let mut pending: Option<(VerifiedSnapshot, oneshot::Receiver<ApplyOutcome>)> = None;
        let mut queued: Option<proto::Snapshot> = None;
        loop {
            let applying = async {
                match pending.as_mut() {
                    Some((_, rx)) => rx.await.unwrap_or_else(|_| {
                        ApplyOutcome::Rejected(vec![ApplyFailure::new(
                            "INTERNAL",
                            "",
                            "the apply thread stopped",
                        )])
                    }),
                    None => std::future::pending().await,
                }
            };
            tokio::select! {
                message = inbound.message() => {
                    idle = tokio::time::Instant::now() + IDLE_TIMEOUT;
                    match message {
                        Ok(Some(proto::ControlMessage { payload: Some(control_message::Payload::Snapshot(snapshot)) })) => {
                            if pending.is_some() {
                                queued = Some(snapshot);
                            } else if let Some(job) = self.handle(snapshot, &tx).await {
                                pending = Some(job);
                            }
                        }
                        Ok(Some(_)) => {}
                        Ok(None) => return End::Closed("stream ended".into(), EventLevel::Warn),
                        Err(status) => return End::Closed(describe(&status), level_of(&status)),
                    }
                }
                outcome = applying => {
                    let (verified, _) = pending.take().expect("an apply was pending");
                    self.finish(&verified, &outcome, &tx).await;
                    if let Some(snapshot) = queued.take() {
                        pending = self.handle(snapshot, &tx).await;
                    }
                }
                _ = beat.tick() => {
                    self.heartbeat += 1;
                    let message = proto::NodeMessage {
                        payload: Some(node_message::Payload::Heartbeat(proto::Heartbeat { sequence: self.heartbeat })),
                    };
                    if tx.send(message).await.is_err() {
                        return End::Closed("stream ended".into(), EventLevel::Warn);
                    }
                }
                _ = tokio::time::sleep_until(idle) => {
                    return End::Closed("UNAVAILABLE heartbeat_timeout".into(), EventLevel::Warn);
                }
                command = self.commands.recv() => match command {
                    Some(Command::Reconnect) => return End::Reconnect,
                    Some(Command::Shutdown) | None => return End::Shutdown,
                },
            }
        }
    }

    /// Answers at once, or starts an apply and returns its pending result.
    async fn handle(
        &mut self,
        snapshot: proto::Snapshot,
        tx: &mpsc::Sender<proto::NodeMessage>,
    ) -> Option<(VerifiedSnapshot, oneshot::Receiver<ApplyOutcome>)> {
        match self.fencing.on_snapshot(snapshot, &self.events) {
            Step::Reply(reply) => {
                self.report(&reply);
                let _ = tx.send(apply_message(reply)).await;
                None
            }
            Step::Apply(verified) => {
                let (reply_tx, reply_rx) = oneshot::channel();
                if self.jobs.send((verified.clone(), reply_tx)).is_err() {
                    let failure = vec![ApplyFailure::new(
                        "INTERNAL",
                        "",
                        "the apply thread stopped",
                    )];
                    let reply = self
                        .fencing
                        .on_outcome(&verified, &ApplyOutcome::Rejected(failure));
                    self.report(&reply);
                    let _ = tx.send(apply_message(reply)).await;
                    return None;
                }
                Some((verified, reply_rx))
            }
        }
    }

    async fn finish(
        &mut self,
        verified: &VerifiedSnapshot,
        outcome: &ApplyOutcome,
        tx: &mpsc::Sender<proto::NodeMessage>,
    ) {
        let reply = self.fencing.on_outcome(verified, outcome);
        if matches!(outcome, ApplyOutcome::Applied) {
            self.status
                .set_active(&verified.deployment_set_id, &verified.revision);
        }
        self.report(&reply);
        let _ = tx.send(apply_message(reply)).await;
    }

    /// Status, counters and one `managed_apply` line for every ApplyResult.
    fn report(&self, reply: &proto::ApplyResult) {
        let ack = reply.status == ApplyStatus::Ack as i32;
        let errors: Vec<ApplyFailure> = reply
            .errors
            .iter()
            .map(|e| ApplyFailure::new(&e.code, e.pointer.clone(), e.message.clone()))
            .collect();
        self.status
            .record_apply(now_ms(), &reply.attempted_snapshot_id, ack, &errors);
        let codes: Vec<&str> = reply.errors.iter().map(|e| e.code.as_str()).collect();
        (self.events)(
            if ack {
                EventLevel::Info
            } else {
                EventLevel::Warn
            },
            "managed_apply",
            json!({ "snapshot_id": reply.attempted_snapshot_id, "status": if ack { "ack" } else { "nack" }, "error_codes": codes }),
        );
    }
}

fn apply_message(reply: proto::ApplyResult) -> proto::NodeMessage {
    proto::NodeMessage {
        payload: Some(node_message::Payload::ApplyResult(reply)),
    }
}

/// `CODE details`, e.g. `PERMISSION_DENIED node_not_registered`.
fn describe(status: &tonic::Status) -> String {
    let details: String = status.message().chars().take(64).collect();
    format!("{} {details}", code_name(status.code()))
        .trim_end()
        .to_string()
}

/// Refusals the operator must act on are errors (spec §10).
fn level_of(status: &tonic::Status) -> EventLevel {
    match status.code() {
        tonic::Code::PermissionDenied | tonic::Code::Unauthenticated => EventLevel::Error,
        _ => EventLevel::Warn,
    }
}

/// A transport error's kind without addresses or certificate details.
fn error_kind(error: &tonic::transport::Error) -> &'static str {
    use std::error::Error;
    let mut source = error.source();
    while let Some(inner) = source {
        if let Some(io) = inner.downcast_ref::<std::io::Error>() {
            return match io.kind() {
                std::io::ErrorKind::ConnectionRefused => "connection_refused",
                std::io::ErrorKind::TimedOut => "timeout",
                _ => "tls_or_io",
            };
        }
        source = inner.source();
    }
    "transport"
}
```

The stream loop keeps sending heartbeats while an apply runs on `managed-apply` (a first apply may take 70 s), any received message resets the 30 s idle timer, and a snapshot that arrives during an apply (which the distributor never sends) waits and only the newest is kept. `Client::stream` is the only caller of the tonic API; the fallback of decision 2 would replace it alone.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test -p gateway-distribution --lib`
Expected: `test result: ok. 31 passed` (25 earlier, 1 status, 5 client).

Run: `cargo clippy -p gateway-distribution --all-targets --locked -- -D warnings && cargo fmt --all -- --check`
Expected: clean.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/lib.rs crates/gateway-distribution/src/status.rs crates/gateway-distribution/src/client.rs
git commit -m "feat(distribution): run the managed client stream with fencing and heartbeats

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: `gatewayd serve --managed` and `check --managed`

**Files:**
- Create: `apps/gatewayd/src/managed.rs` (with unit tests)
- Modify: `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/{cli,main,check,config_file,serve,admin,sighup}.rs`, `crates/gateway-telemetry/src/metrics.rs`
- Test: `apps/gatewayd/tests/managed_cli.rs`; new unit tests in `admin.rs`, `config_file.rs`, `metrics.rs`

**Interfaces:**
- Consumes: everything `gateway-distribution` produces (Tasks 1–5); `Reloader::new_managed`, `apply_bytes`, `Trigger::Managed` (Task 4).
- Produces:
  - CLI: `ServeArgs { config: Option<PathBuf>, managed: Option<PathBuf>, output }` and `CheckArgs { config: Option<PathBuf>, managed: Option<PathBuf>, output }`, exactly one source (clap group, exit 2 otherwise); `check::run(args, path)`, `serve::run(args, path)`, `managed::check(path, output) -> u8`, `managed::run(args, path) -> u8`.
  - `config_file::compile_bytes(bytes: &[u8]) -> Result<(CompiledConfig, String), LoadError>` (same compile path and 4 MiB cap as files).
  - `serve`: `pub(crate)` `CAPABILITIES: [&str; 12]` (adds `managed`), `ACCESS_LOG_CAPACITY`, `SIGNAL_UNAVAILABLE`, `METRICS_POINTER`, `install_panic_hook()`, `exit_code(&Problem)` (now also `LISTENER_UNAVAILABLE` → 3), `start_admin(socket_path: &Path)`, `start_telemetry(address: &str, level: Level, pointer: &str, log: &AccessLog)`, `fail(output, problem) -> u8`, `struct FirstGeneration`, `prepare_first(config, config_dir) -> Result<FirstGeneration, Problem>`, `struct GenerationRun { output, sha256, reload_path, reloader: Box<dyn FnOnce(ReloaderParts) -> Reloader>, telemetry, metrics_address, log, admin: Arc<AdminState>, admin_socket: Option<AdminSocket>, on_reloader: Box<dyn FnOnce(Arc<Reloader>)>, on_ready: Box<dyn FnOnce() + Send> }`, `serve_generation(first, run) -> u8`, `notify_systemd()`.
  - `admin`: `MANAGED_MODE`; `AdminState { reloader: OnceLock<Arc<Reloader>>, ready, shutting_down, listeners: OnceLock<Value>, capabilities, managed: Option<Arc<ManagedStatus>> }` with `AdminState::new(capabilities, managed)`; readiness reasons `no_snapshot`, `listeners_not_accepting`, `shutting_down`; `/v1/status` gains `managed`; reload in managed mode 409 `MANAGED_MODE`.
  - `sighup`: `ManagedAction` = `Box<dyn Fn() + Send + Sync>`, `SighupSlot::attach_managed(action)`.
  - `gateway_telemetry::Metrics::register_labelled_counter(name, help, label, read) -> bool`.
  - Lifecycle event `managed_started{node_id, endpoint, metrics_address}`; events `managed_field_ignored{pointer}`, `config_warning`, `managed_reconnect`, plus the client's `managed_connected`, `managed_disconnected{reason, retry_in_ms}`, `managed_apply{snapshot_id, status, error_codes}`, `generation_conflict`, `identity_expired`, `identity_reload_failed{code, pointer}`.

- [ ] **Step 1: Write the failing CLI tests**

Create `apps/gatewayd/tests/managed_cli.rs`:

```rust
//! `gatewayd check --managed` and `gatewayd serve --managed` without a
//! control plane (C2 spec §3.1, §3.3): argument rules, bootstrap and
//! identity exit codes, and the waiting state before the first snapshot.
//! Snapshots, fencing and reconnects are covered end to end by
//! `tests/integration/test_distribution.py` and `test_fencing.py`.

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::time::{Duration, Instant};

use openssl::asn1::Asn1Time;
use openssl::bn::BigNum;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::x509::extension::{BasicConstraints, SubjectAlternativeName};
use openssl::x509::{X509, X509NameBuilder};
use serde_json::{Value, json};

fn key() -> PKey<Private> {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
}

fn cert(
    cn: &str,
    issuer: Option<(&X509, &PKey<Private>)>,
    key: &PKey<Private>,
    uris: &[&str],
    days: (u32, u32),
) -> X509 {
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", cn).unwrap();
    let name = name.build();
    let mut b = X509::builder().unwrap();
    b.set_version(2).unwrap();
    b.set_subject_name(&name).unwrap();
    b.set_issuer_name(issuer.map_or(&name, |(c, _)| c.subject_name()))
        .unwrap();
    b.set_pubkey(key).unwrap();
    b.set_serial_number(&BigNum::from_u32(7).unwrap().to_asn1_integer().unwrap())
        .unwrap();
    b.set_not_before(&Asn1Time::days_from_now(days.0).unwrap())
        .unwrap();
    b.set_not_after(&Asn1Time::days_from_now(days.1).unwrap())
        .unwrap();
    if issuer.is_none() {
        b.append_extension(BasicConstraints::new().critical().ca().build().unwrap())
            .unwrap();
    } else {
        let mut san = SubjectAlternativeName::new();
        san.dns("node.example");
        for uri in uris {
            san.uri(uri);
        }
        let ext = san
            .build(&b.x509v3_context(issuer.map(|(c, _)| &**c), None))
            .unwrap();
        b.append_extension(ext).unwrap();
    }
    b.sign(issuer.map_or(key, |(_, k)| k), MessageDigest::sha256())
        .unwrap();
    b.build()
}

/// A short private directory under /tmp (Unix socket paths are short).
fn private_dir(label: &str) -> PathBuf {
    static NEXT: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
    let n = NEXT.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    let dir = Path::new("/tmp").join(format!("zgm-{label}-{}-{n}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

struct Node {
    dir: PathBuf,
    bootstrap: PathBuf,
}

impl Drop for Node {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Node {
    /// Identity files for `uris`, a CA bundle and a bootstrap whose endpoint
    /// is a closed local port (nothing answers).
    fn new(label: &str, uris: &[&str], key_mode: u32, days: (u32, u32)) -> Node {
        let dir = private_dir(label);
        let ca_key = key();
        let ca = cert("test CA", None, &ca_key, &[], (0, 2));
        let node_key = key();
        let leaf = cert("node", Some((&ca, &ca_key)), &node_key, uris, days);
        std::fs::write(dir.join("ca.pem"), ca.to_pem().unwrap()).unwrap();
        std::fs::write(dir.join("node.crt"), leaf.to_pem().unwrap()).unwrap();
        std::fs::write(
            dir.join("node.key"),
            node_key.private_key_to_pem_pkcs8().unwrap(),
        )
        .unwrap();
        std::fs::set_permissions(
            dir.join("node.key"),
            std::fs::Permissions::from_mode(key_mode),
        )
        .unwrap();
        let closed = std::net::TcpListener::bind("127.0.0.1:0")
            .unwrap()
            .local_addr()
            .unwrap();
        let doc = json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": format!("https://127.0.0.1:{}", closed.port()) },
            "identity": {
                "certificate_file": dir.join("node.crt"),
                "private_key_file": dir.join("node.key"),
                "ca_file": dir.join("ca.pem"),
            },
            "admin": { "socket_path": dir.join("admin.sock") },
            "telemetry": { "metrics_address": "127.0.0.1:0" }
        });
        let bootstrap = dir.join("bootstrap.json");
        std::fs::write(&bootstrap, serde_json::to_vec(&doc).unwrap()).unwrap();
        Node { dir, bootstrap }
    }

    fn edit(&self, change: impl FnOnce(&mut Value)) {
        let mut doc: Value =
            serde_json::from_slice(&std::fs::read(&self.bootstrap).unwrap()).unwrap();
        change(&mut doc);
        std::fs::write(&self.bootstrap, serde_json::to_vec(&doc).unwrap()).unwrap();
    }

    fn socket(&self) -> PathBuf {
        self.dir.join("admin.sock")
    }
}

fn gatewayd(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .output()
        .unwrap()
}

fn check_json(node: &Node) -> (Option<i32>, Value) {
    let out = gatewayd(&[
        "check",
        "--managed",
        node.bootstrap.to_str().unwrap(),
        "--output",
        "json",
    ]);
    (
        out.status.code(),
        serde_json::from_slice(&out.stdout).unwrap_or(Value::Null),
    )
}

/// Runs `serve --managed` and kills it after 20 s at most.
fn serve_briefly(node: &Node) -> (Option<i32>, Value) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args([
            "serve",
            "--managed",
            node.bootstrap.to_str().unwrap(),
            "--output",
            "json",
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(20);
    while child.try_wait().unwrap().is_none() && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(50));
    }
    let _ = child.kill();
    let out = child.wait_with_output().unwrap();
    (
        out.status.code(),
        serde_json::from_slice(&out.stdout).unwrap_or(Value::Null),
    )
}

#[test]
fn serve_and_check_take_exactly_one_source() {
    let node = Node::new("args", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let both = gatewayd(&[
        "serve",
        "--config",
        "x.json",
        "--managed",
        node.bootstrap.to_str().unwrap(),
    ]);
    assert_eq!(both.status.code(), Some(2));
    assert_eq!(gatewayd(&["serve"]).status.code(), Some(2));
    assert_eq!(gatewayd(&["check"]).status.code(), Some(2));
}

#[test]
fn check_managed_validates_the_bootstrap_and_loads_the_identity() {
    let node = Node::new("check", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let (code, body) = check_json(&node);
    assert_eq!(code, Some(0), "{body}");
    assert_eq!(
        (
            body["valid"].as_bool(),
            body["node_id"].as_str(),
            body["serial"].as_str()
        ),
        (Some(true), Some("edge-1"), Some("7"))
    );
}

#[test]
fn bootstrap_problems_exit_3_when_unreadable_and_1_when_invalid() {
    let node = Node::new("boot", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let missing = gatewayd(&[
        "check",
        "--managed",
        "/nonexistent/bootstrap.json",
        "--output",
        "json",
    ]);
    assert_eq!(missing.status.code(), Some(3));
    node.edit(|doc| {
        doc["kind"] = json!("GatewayConfig");
        doc["control_plane"]["endpoint"] = json!("http://cp:1");
    });
    let (code, body) = check_json(&node);
    assert_eq!(code, Some(1));
    let pointers: Vec<&str> = body["errors"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["pointer"].as_str().unwrap())
        .collect();
    assert_eq!(pointers, ["/kind", "/control_plane/endpoint"]);
    assert!(
        body["errors"]
            .as_array()
            .unwrap()
            .iter()
            .all(|e| e["code"] == "BOOTSTRAP_INVALID")
    );
    assert_eq!(serve_briefly(&node).0, Some(1));
}

#[test]
fn identity_problems_exit_3_when_unreadable_and_1_when_invalid() {
    let unreadable = Node::new("idu", &["zaaf://node/edge-1"], 0o600, (0, 1));
    std::fs::remove_file(unreadable.dir.join("node.crt")).unwrap();
    let (code, body) = check_json(&unreadable);
    assert_eq!(
        (code, body["errors"][0]["code"].as_str()),
        (Some(3), Some("IDENTITY_UNAVAILABLE"))
    );
    assert_eq!(serve_briefly(&unreadable).0, Some(3));

    let world = Node::new("idw", &["zaaf://node/edge-1"], 0o644, (0, 1));
    let (code, body) = check_json(&world);
    assert_eq!(
        (code, body["errors"][0]["code"].as_str()),
        (Some(1), Some("IDENTITY_INVALID"))
    );
    assert_eq!(body["errors"][0]["pointer"], "/identity/private_key_file");

    let two = Node::new("id2", &["zaaf://node/a", "zaaf://node/b"], 0o600, (0, 1));
    let (code, body) = check_json(&two);
    assert_eq!(
        (code, body["errors"][0]["pointer"].as_str()),
        (Some(1), Some("/identity/certificate_file"))
    );
    assert_eq!(serve_briefly(&two).0, Some(1));
}

/// A running `serve --managed`, killed when dropped.
struct Managed {
    child: Child,
    stderr: PathBuf,
}

impl Drop for Managed {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn request(socket: &Path, method: &str, path: &str) -> Option<(u16, Value)> {
    use std::io::{Read, Write};
    let mut stream = std::os::unix::net::UnixStream::connect(socket).ok()?;
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .ok()?;
    write!(
        stream,
        "{method} {path} HTTP/1.1\r\nHost: gateway\r\ncontent-length: 0\r\n\r\n"
    )
    .ok()?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).ok()?;
    let text = String::from_utf8_lossy(&raw).into_owned();
    let status = text.split(' ').nth(1)?.parse().ok()?;
    Some((
        status,
        serde_json::from_str(text.split_once("\r\n\r\n")?.1).unwrap_or(Value::Null),
    ))
}

fn start(node: &Node, notify: Option<&Path>) -> Managed {
    let stderr = node.dir.join("gatewayd.stderr");
    let mut command = Command::new(env!("CARGO_BIN_EXE_gatewayd"));
    command
        .args(["serve", "--managed", node.bootstrap.to_str().unwrap()])
        .stdout(Stdio::null())
        .stderr(std::fs::File::create(&stderr).unwrap());
    if let Some(notify) = notify {
        command.env("NOTIFY_SOCKET", notify);
    }
    let managed = Managed {
        child: command.spawn().unwrap(),
        stderr,
    };
    let deadline = Instant::now() + Duration::from_secs(20);
    while request(&node.socket(), "GET", "/health/live").is_none() {
        assert!(Instant::now() < deadline, "admin socket never came up");
        std::thread::sleep(Duration::from_millis(25));
    }
    managed
}

#[test]
fn before_the_first_snapshot_the_node_waits_sends_ready_and_stops_on_sigterm() {
    let node = Node::new("wait", &["zaaf://node/edge-1"], 0o600, (0, 1));
    let notify_path = node.dir.join("notify.sock");
    let notify = std::os::unix::net::UnixDatagram::bind(&notify_path).unwrap();
    notify
        .set_read_timeout(Some(Duration::from_secs(20)))
        .unwrap();
    let mut managed = start(&node, Some(&notify_path));
    let mut buf = [0u8; 16];
    let n = notify.recv(&mut buf).unwrap();
    assert_eq!(&buf[..n], b"READY=1");

    let (code, body) = request(&node.socket(), "GET", "/health/ready").unwrap();
    assert_eq!(
        (code, body),
        (503, json!({ "ready": false, "reasons": ["no_snapshot"] }))
    );
    let (_, status) = request(&node.socket(), "GET", "/v1/status").unwrap();
    assert_eq!(status["generation"], 0);
    assert_eq!(status["config_sha256"], Value::Null);
    assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
    assert_eq!(status["managed"]["node_id"], "edge-1");
    assert_eq!(status["managed"]["identity"]["serial"], "7");
    assert_eq!(status["capabilities"].as_array().unwrap().len(), 12);
    let (code, body) = request(&node.socket(), "POST", "/v1/reload").unwrap();
    assert_eq!((code, body["code"].as_str()), (409, Some("MANAGED_MODE")));
    let deadline = Instant::now() + Duration::from_secs(10);
    while request(&node.socket(), "GET", "/v1/status").unwrap().1["managed"]["control_plane"]["last_error"].is_null() {
        assert!(Instant::now() < deadline, "no connection attempt was reported");
        std::thread::sleep(Duration::from_millis(50));
    }

    let started = Instant::now();
    assert!(
        Command::new("kill")
            .args(["-TERM", &managed.child.id().to_string()])
            .status()
            .unwrap()
            .success()
    );
    let code = loop {
        if let Some(status) = managed.child.try_wait().unwrap() {
            break status.code();
        }
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "did not exit within 1 s"
        );
        std::thread::sleep(Duration::from_millis(10));
    };
    assert_eq!(code, Some(0));
    assert!(!node.socket().exists(), "the admin socket was left behind");
}

#[test]
fn an_identity_that_is_not_yet_valid_is_a_warning_not_an_exit() {
    let node = Node::new("future", &["zaaf://node/edge-1"], 0o600, (1, 2));
    let mut managed = start(&node, None);
    assert!(managed.child.try_wait().unwrap().is_none());
    let log = std::fs::read_to_string(&managed.stderr).unwrap();
    assert!(log.contains("\"event\":\"identity_expired\""), "{log}");
}
```

Run: `cargo test -p gatewayd --test managed_cli`
Expected: FAIL — the `--managed` cases exit 2 with clap's `unexpected argument '--managed' found`.

- [ ] **Step 2: A labelled counter for `managed_apply_total{result}`**

Apply to `crates/gateway-telemetry/src/metrics.rs` (it includes the test `labelled_counters_render_with_the_counter_type`):

```diff
--- a/crates/gateway-telemetry/src/metrics.rs
+++ b/crates/gateway-telemetry/src/metrics.rs
@@ -89,6 +89,7 @@
 struct LabelledSource {
     name: &'static str,
     help: &'static str,
+    kind: &'static str,
     label: &'static str,
     read: LabelledGauge,
 }
@@ -432,9 +433,33 @@
     /// Returns `false`, and adds nothing, when `name` is already taken (see
     /// `register`).
     pub fn register_labelled_gauge(
+        &self,
+        name: &'static str,
+        help: &'static str,
+        label: &'static str,
+        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
+    ) -> bool {
+        self.register_labelled(name, help, "gauge", label, read)
+    }
+
+    /// Adds a counter with one label read at scrape time (managed mode's
+    /// `managed_apply_total{result}`). Returns `false`, and adds nothing,
+    /// when `name` is already taken (see `register`).
+    pub fn register_labelled_counter(
+        &self,
+        name: &'static str,
+        help: &'static str,
+        label: &'static str,
+        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
+    ) -> bool {
+        self.register_labelled(name, help, "counter", label, read)
+    }
+
+    fn register_labelled(
         &self,
         name: &'static str,
         help: &'static str,
+        kind: &'static str,
         label: &'static str,
         read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
     ) -> bool {
@@ -445,6 +470,7 @@
         sources.labelled.push(LabelledSource {
             name,
             help,
+            kind,
             label,
             read: Arc::new(read),
         });
@@ -607,7 +633,7 @@
             let _ = writeln!(out, "{PREFIX}{} {}", source.name, Number((source.read)()));
         }
         for source in &sources.labelled {
-            header(&mut out, source.name, source.help, "gauge");
+            header(&mut out, source.name, source.help, source.kind);
             for (label, value) in (source.read)() {
                 let _ = writeln!(
                     out,
@@ -1144,6 +1170,22 @@
     }
 
     #[test]
+    fn labelled_counters_render_with_the_counter_type() {
+        let m = Metrics::new("t");
+        assert!(m.register_labelled_counter(
+            "managed_apply_total",
+            "Snapshots answered.",
+            "result",
+            || { vec![("ack".into(), 2.0), ("nack".into(), 1.0)] }
+        ));
+        let text = m.render();
+        assert!(text.contains("# TYPE gatewayd_managed_apply_total counter\n"));
+        assert!(text.contains("gatewayd_managed_apply_total{result=\"ack\"} 2\n"));
+        assert!(text.contains("gatewayd_managed_apply_total{result=\"nack\"} 1\n"));
+        assert!(!m.register_labelled_counter("managed_apply_total", "Again.", "result", Vec::new));
+    }
+
+    #[test]
     fn duplicate_metric_names_are_rejected() {
         let m = Metrics::new("t");
         m.register_gauge("in_flight", "Requests in flight.", || 1.0);
```

Run: `cargo test -p gateway-telemetry labelled`
Expected: `test result: ok. 1 passed`.

- [ ] **Step 3: CLI, compile-from-bytes and the SIGHUP action**

Apply:

```diff
--- a/apps/gatewayd/Cargo.toml
+++ b/apps/gatewayd/Cargo.toml
@@ -10,6 +10,7 @@
 [dependencies]
 clap.workspace = true
 gateway-config.workspace = true
+gateway-distribution.workspace = true
 gateway-runtime.workspace = true
 gateway-telemetry.workspace = true
 pingora.workspace = true
```

```diff
--- a/apps/gatewayd/src/cli.rs
+++ b/apps/gatewayd/src/cli.rs
@@ -1,6 +1,6 @@
 use std::path::PathBuf;
 
-use clap::{Args, Parser, Subcommand, ValueEnum};
+use clap::{ArgGroup, Args, Parser, Subcommand, ValueEnum};
 
 /// ZAAF Gracia API Gateway data plane.
 #[derive(Parser)]
@@ -12,11 +12,13 @@
 
 #[derive(Subcommand)]
 pub enum Command {
-    /// Validate a configuration file without opening any socket.
+    /// Validate a configuration file, or a managed bootstrap and its identity,
+    /// without opening any socket.
     Check(CheckArgs),
     /// Show which route a request would select, without contacting upstreams.
     Explain(ExplainArgs),
-    /// Validate the configuration, then proxy traffic until SIGTERM or SIGINT.
+    /// Validate the configuration (or connect to the control plane with
+    /// `--managed`), then proxy traffic until SIGTERM or SIGINT.
     Serve(ServeArgs),
     /// Reload the configuration of a running gateway through its admin socket.
     Reload(AdminArgs),
@@ -32,10 +34,15 @@
 }
 
 #[derive(Args)]
+#[command(group(ArgGroup::new("source").required(true).args(["config", "managed"])))]
 pub struct CheckArgs {
     /// Path to the native JSON configuration.
     #[arg(long)]
-    pub config: PathBuf,
+    pub config: Option<PathBuf>,
+    /// Path to a managed bootstrap file; checks it and loads the identity,
+    /// with no network access.
+    #[arg(long)]
+    pub managed: Option<PathBuf>,
     #[arg(long, value_enum, default_value_t)]
     pub output: Output,
 }
@@ -65,10 +72,15 @@
 }
 
 #[derive(Args)]
+#[command(group(ArgGroup::new("source").required(true).args(["config", "managed"])))]
 pub struct ServeArgs {
     /// Path to the native JSON configuration.
     #[arg(long)]
-    pub config: PathBuf,
+    pub config: Option<PathBuf>,
+    /// Path to a managed bootstrap file: routes and listeners come from the
+    /// control plane.
+    #[arg(long)]
+    pub managed: Option<PathBuf>,
     /// Format of startup errors.
     #[arg(long, value_enum, default_value_t)]
     pub output: Output,
```

```diff
--- a/apps/gatewayd/src/main.rs
+++ b/apps/gatewayd/src/main.rs
@@ -5,6 +5,7 @@
 mod config_file;
 mod exit;
 mod explain;
+mod managed;
 mod output;
 mod sd_notify;
 mod serve;
@@ -19,9 +20,17 @@
 fn main() -> ExitCode {
     let cli = Cli::parse();
     let code = match cli.command {
-        Command::Check(args) => check::run(&args),
+        Command::Check(args) => match (&args.config, &args.managed) {
+            (Some(config), None) => check::run(&args, config),
+            (None, Some(bootstrap)) => managed::check(bootstrap, args.output),
+            _ => exit::USAGE,
+        },
         Command::Explain(args) => explain::run(&args),
-        Command::Serve(args) => serve::run(&args),
+        Command::Serve(args) => match (&args.config, &args.managed) {
+            (Some(config), None) => serve::run(&args, config),
+            (None, Some(bootstrap)) => managed::run(&args, bootstrap),
+            _ => exit::USAGE,
+        },
         Command::Reload(args) => admin_client::run(&args, "POST", "/v1/reload"),
         Command::Status(args) => admin_client::run(&args, "GET", "/v1/status"),
     };
```

```diff
--- a/apps/gatewayd/src/check.rs
+++ b/apps/gatewayd/src/check.rs
@@ -1,10 +1,12 @@
+use std::path::Path;
+
 use serde_json::json;
 
 use crate::cli::{CheckArgs, Output};
 use crate::{config_file, exit, output};
 
-pub fn run(args: &CheckArgs) -> u8 {
-    let config = match config_file::load(&args.config) {
+pub fn run(args: &CheckArgs, path: &Path) -> u8 {
+    let config = match config_file::load(path) {
         Ok(config) => config,
         Err(error) => {
             output::problems(args.output, &error.problems);
```

```diff
--- a/apps/gatewayd/src/config_file.rs
+++ b/apps/gatewayd/src/config_file.rs
@@ -36,15 +36,34 @@
 
 /// Like `load`, and also returns the lower-case hex SHA-256 of the file bytes.
 pub fn load_with_digest(path: &Path) -> Result<(CompiledConfig, String), LoadError> {
-    let bytes = read_bounded(path)?;
-    let digest = sha256_hex(&bytes);
-    let native = parse_config(&bytes)?;
+    compile_bytes(&read_bounded(path)?)
+}
+
+/// Parses and compiles configuration bytes (a file's, or a control-plane
+/// snapshot's) and returns them with the lower-case hex SHA-256 of the bytes.
+pub fn compile_bytes(bytes: &[u8]) -> Result<(CompiledConfig, String), LoadError> {
+    if bytes.len() as u64 > MAX_CONFIG_BYTES {
+        return Err(too_large());
+    }
+    let digest = sha256_hex(bytes);
+    let native = parse_config(bytes)?;
     Ok((
         compile_config(native, &CompileContext::standalone())?,
         digest,
     ))
 }
 
+fn too_large() -> LoadError {
+    LoadError {
+        exit_code: exit::CONFIG,
+        problems: vec![Problem::new(
+            CONFIG_TOO_LARGE,
+            "",
+            format!("configuration file is larger than {MAX_CONFIG_BYTES} bytes"),
+        )],
+    }
+}
+
 fn sha256_hex(bytes: &[u8]) -> String {
     openssl::sha::sha256(bytes)
         .iter()
@@ -67,14 +86,7 @@
         .read_to_end(&mut bytes)
         .map_err(io_error)?;
     if bytes.len() as u64 > MAX_CONFIG_BYTES {
-        return Err(LoadError {
-            exit_code: exit::CONFIG,
-            problems: vec![Problem::new(
-                CONFIG_TOO_LARGE,
-                "",
-                format!("configuration file is larger than {MAX_CONFIG_BYTES} bytes"),
-            )],
-        });
+        return Err(too_large());
     }
     Ok(bytes)
 }
@@ -219,6 +231,20 @@
     }
 
     #[test]
+    fn compile_bytes_matches_the_file_path_and_caps_the_size() {
+        let path = temp_file("bytes.json", FIXED.as_bytes());
+        let (from_file, file_digest) = load_with_digest(&path).ok().unwrap();
+        let (from_bytes, digest) = compile_bytes(FIXED.as_bytes()).ok().unwrap();
+        assert_eq!(
+            (digest.as_str(), from_bytes.native),
+            (file_digest.as_str(), from_file.native)
+        );
+        let big = vec![b' '; MAX_CONFIG_BYTES as usize + 1];
+        let error = compile_bytes(&big).err().unwrap();
+        assert_eq!(error.problems[0].code, CONFIG_TOO_LARGE);
+    }
+
+    #[test]
     fn an_unreadable_or_invalid_file_has_no_digest() {
         let missing = std::env::temp_dir().join("zaaf-no-such-config.json");
         assert!(load_with_digest(&missing).is_err());
```

```diff
--- a/apps/gatewayd/src/sighup.rs
+++ b/apps/gatewayd/src/sighup.rs
@@ -1,4 +1,5 @@
-//! SIGHUP reloads the configuration. Pingora 0.9.1 installs no SIGHUP
+//! SIGHUP reloads the configuration; in managed mode it re-reads the identity
+//! and reconnects instead (C2 spec §3.2). Pingora 0.9.1 installs no SIGHUP
 //! handler, so without this the default action would end the process.
 //! Signals that arrive while a reload runs are coalesced by tokio into one
 //! more `recv`, so they cause at most one re-run.
@@ -10,9 +11,13 @@
 use serde_json::json;
 use tokio::signal::unix::{SignalKind, signal};
 
+/// What SIGHUP does in managed mode.
+pub type ManagedAction = Box<dyn Fn() + Send + Sync>;
+
 #[derive(Default)]
 pub struct SighupSlot {
     reloader: OnceLock<Arc<Reloader>>,
+    managed: OnceLock<ManagedAction>,
 }
 
 impl SighupSlot {
@@ -20,6 +25,11 @@
     pub fn attach(&self, reloader: Arc<Reloader>) {
         let _ = self.reloader.set(reloader);
     }
+
+    /// Managed mode: from now on SIGHUP runs `action` and never reloads.
+    pub fn attach_managed(&self, action: ManagedAction) {
+        let _ = self.managed.set(action);
+    }
 }
 
 /// Registers the SIGHUP handler on thread `sighup` and returns once it is
@@ -51,6 +61,16 @@
                 };
                 let _ = registered_tx.send(Ok(()));
                 while hangups.recv().await.is_some() {
+                    if let Some(action) = thread_slot.managed.get() {
+                        if catch_unwind(AssertUnwindSafe(action)).is_err() {
+                            emit(
+                                Level::Error,
+                                "sighup_panicked",
+                                json!({ "trigger": "sighup" }),
+                            );
+                        }
+                        continue;
+                    }
                     match thread_slot.reloader.get() {
                         // Blocking is fine: this runtime runs nothing else.
                         // `reload` contains its own panics; this guard keeps the
```

- [ ] **Step 4: Split `serve.rs` so the first managed snapshot reuses standalone startup**

Apply the top-of-file changes:

```diff
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -1,5 +1,5 @@
 use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr, TcpListener, TcpStream};
-use std::path::Path;
+use std::path::{Path, PathBuf};
 use std::sync::Arc;
 use std::sync::atomic::{AtomicBool, Ordering};
 use std::time::{Duration, Instant};
@@ -7,24 +7,27 @@
 use gateway_config::{CompiledConfig, CompiledListener, Problem, codes};
 use gateway_runtime::{
     ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, GatewayTelemetry, Generation,
-    GenerationTracker, JwksRefreshers, Loaded, PLUGIN_UNAVAILABLE, PREPARE_TIMEOUT, PluginSet,
-    Reloader, ReloaderParts, ServerHooks, Snapshot, SnapshotStore, TLS_UNAVAILABLE, build_server,
-    emit_lifecycle, install_pingora_log, install_sink, listener_tls, prepare_generation, run_args,
-    set_level, spawn_janitor, startup_warnings, unavailable_capabilities,
+    GenerationTracker, JwksRefreshers, Level, Loaded, PLUGIN_UNAVAILABLE, PREPARE_TIMEOUT,
+    PluginSet, Reloader, ReloaderParts, ServerHooks, Snapshot, SnapshotStore, TLS_UNAVAILABLE,
+    build_server, emit_lifecycle, install_pingora_log, install_sink, listener_tls,
+    prepare_generation, run_args, set_level, spawn_janitor, startup_warnings,
+    unavailable_capabilities,
 };
 use gateway_telemetry::{Metrics, MetricsServer};
-use serde_json::json;
+use pingora::listeners::tls::TlsSettings;
+use serde_json::{Value, json};
 
-use crate::cli::ServeArgs;
+use crate::cli::{Output, ServeArgs};
 use crate::{admin, config_file, exit, output, sd_notify, sighup};
 
 pub const LISTENER_UNAVAILABLE: &str = "LISTENER_UNAVAILABLE";
 pub const METRICS_UNAVAILABLE: &str = "METRICS_UNAVAILABLE";
 /// A startup thread or signal handler could not be created.
-const SIGNAL_UNAVAILABLE: &str = "SIGNAL_UNAVAILABLE";
+pub(crate) const SIGNAL_UNAVAILABLE: &str = "SIGNAL_UNAVAILABLE";
 
-/// Capabilities `/v1/status` lists as enforced.
-const CAPABILITIES: [&str; 11] = [
+/// Capabilities `/v1/status` lists as enforced (and a managed node sends in
+/// `Hello`).
+pub(crate) const CAPABILITIES: [&str; 12] = [
     "routing",
     "https_listeners",
     "upstream_tls",
@@ -36,10 +39,11 @@
     "metrics",
     "log_level",
     "total_deadline",
+    "managed",
 ];
 
 /// Access log queue length; entries beyond it are dropped and counted.
-const ACCESS_LOG_CAPACITY: usize = 4096;
+pub(crate) const ACCESS_LOG_CAPACITY: usize = 4096;
 
 /// Binds every listener address, reporting the first that is unusable. The
 /// returned sockets reserve the addresses: the caller keeps them alive while
@@ -86,7 +90,7 @@
 /// with `exit::IO` only while `FATAL` is set (or on the access-log thread, see
 /// below). Unlike `panic = "abort"` it behaves identically in debug builds
 /// (the CLI tests). The line never carries the panic payload.
-fn install_panic_hook() {
+pub(crate) fn install_panic_hook() {
     FATAL.store(true, Ordering::SeqCst);
     std::panic::set_hook(Box::new(|info| {
         use std::io::Write;
@@ -176,10 +180,16 @@
 /// Ends the startup phase once every listener accepts connections: logs
 /// `event=ready` and lets request-path panics stop being fatal. If they never
 /// do (Pingora gave up binding), reports `LISTENER_UNAVAILABLE` and exits.
-/// Raises `ready` for the admin socket, which is already serving by then.
+/// Raises `ready` for the admin socket, which is already serving by then,
+/// then calls `on_ready` (systemd notification, or the managed first ACK).
 /// `addresses` also holds the metrics endpoint; `listeners` counts only the
 /// proxy listeners.
-fn spawn_readiness(addresses: Vec<SocketAddr>, listeners: usize, ready: Arc<AtomicBool>) {
+fn spawn_readiness(
+    addresses: Vec<SocketAddr>,
+    listeners: usize,
+    ready: Arc<AtomicBool>,
+    on_ready: Box<dyn FnOnce() + Send>,
+) {
     std::thread::Builder::new()
         .name("readiness".into())
         .spawn(move || {
@@ -190,14 +200,7 @@
                 // in prepare, and that must not exit the process.
                 FATAL.store(false, Ordering::SeqCst);
                 ready.store(true, Ordering::SeqCst);
-                // Under systemd `Type=notify`, start completes only now. Failing to
-                // notify never stops the gateway: systemd then times the start out.
-                if let Err(error) = sd_notify::notify_ready(std::env::var_os("NOTIFY_SOCKET").as_deref()) {
-                    eprintln!(
-                        "{}",
-                        json!({ "level": "warn", "event": "sd_notify_failed", "message": error.kind().to_string() })
-                    );
-                }
+                on_ready();
             } else {
                 eprintln!(
                     "{}",
@@ -223,12 +226,13 @@
 
 /// Exit code for a startup problem: unreadable files and unresolvable
 /// endpoints are I/O (3); unusable TLS material or plugins are configuration (1).
-fn exit_code(problem: &Problem) -> u8 {
+pub(crate) fn exit_code(problem: &Problem) -> u8 {
     match problem.code {
         TLS_UNAVAILABLE
         | ENDPOINT_UNRESOLVED
         | PLUGIN_UNAVAILABLE
         | METRICS_UNAVAILABLE
+        | LISTENER_UNAVAILABLE
         | admin::ADMIN_UNAVAILABLE => exit::IO,
         _ => exit::CONFIG,
     }
```

Then replace everything from the line `/// Binds the admin socket (V6a). Serving starts once the reloader exists.` up to, not including, `#[cfg(test)]` with:

```rust
/// Binds the admin socket (V6a). Serving starts once the reloader exists.
pub(crate) fn start_admin(socket_path: &Path) -> Result<admin::AdminSocket, Problem> {
    admin::bind(socket_path)
}

pub(crate) const METRICS_POINTER: &str = "/spec/telemetry/metrics_address";

/// Applies `level`, routes Pingora's own log and the event lines through the
/// access-log queue, and opens the metrics endpoint at `address`. Binding
/// happens here, before traffic, so a busy address fails startup with
/// `METRICS_UNAVAILABLE` at `pointer` (the native or the bootstrap field).
pub(crate) fn start_telemetry(
    address: &str,
    level: Level,
    pointer: &str,
    log: &AccessLog,
) -> Result<(Arc<GatewayTelemetry>, SocketAddr), Problem> {
    set_level(level);
    install_pingora_log(log.clone());
    // Events written by background threads (the JWKS refresher) share the
    // bounded queue, so an unread stderr cannot stall them.
    install_sink(log.clone());
    let address: SocketAddr = address.parse().map_err(|_| {
        Problem::new(
            codes::INVALID_ADDRESS,
            pointer,
            "metrics_address must be an IP address and port",
        )
    })?;
    let metrics = Metrics::new(env!("CARGO_PKG_VERSION"));
    let server = MetricsServer::start(address, Arc::clone(&metrics)).map_err(|error| {
        Problem::new(
            METRICS_UNAVAILABLE,
            pointer,
            format!("cannot bind the metrics endpoint: {}", error.kind()),
        )
    })?;
    let dropped = log.clone();
    metrics.register_counter(
        "access_log_dropped_total",
        "Access-log and event lines dropped because the queue was full.",
        move || dropped.dropped() as f64,
    );
    Ok((Arc::new(GatewayTelemetry::new(metrics)), server.address()))
}

pub(crate) fn fail(output: Output, problem: Problem) -> u8 {
    let code = exit_code(&problem);
    output::problems(output, &[problem]);
    code
}

/// The first generation: TLS material, plugins and snapshot prepared, and
/// every listener address reserved by a probe socket.
pub(crate) struct FirstGeneration {
    snapshot: Snapshot,
    tls: Vec<Option<TlsSettings>>,
    probes: Vec<TcpListener>,
    addresses: Vec<SocketAddr>,
    listeners: Vec<Value>,
}

/// The startup steps before any socket is handed to Pingora, in order:
/// `listener_tls`, `PluginSet::prepare` (plugin roots resolve against
/// `config_dir`), the panic hook, `probe_listeners`, `Snapshot::prepare`.
/// Standalone `serve` and the first managed snapshot share it.
pub(crate) fn prepare_first(
    config: CompiledConfig,
    config_dir: &Path,
) -> Result<FirstGeneration, Problem> {
    // Certificates and keys are checked before any socket is bound.
    let tls = listener_tls(&config.listeners)?;
    // Plugin bundles are read and compiled, and the Lua executor started,
    // before any socket is bound.
    let plugins = PluginSet::prepare(&config, config_dir)?.map(Arc::new);
    install_panic_hook();
    // Fail fast with a clear error if a listener address cannot be bound.
    // Every probe socket stays open until all listeners are checked, so
    // addresses that collide with each other are caught too, and they are held
    // through snapshot preparation and server construction; they are released
    // immediately before Pingora binds again.
    let probes = probe_listeners(&config.listeners)?;
    let addresses = config.listeners.iter().map(|l| l.address).collect();
    let listeners = config
        .listeners
        .iter()
        .map(|l| json!({ "id": l.id, "address": l.address.to_string(), "http2": l.http2 }))
        .collect();
    let snapshot = Snapshot::prepare(config, 1)?.with_plugins(plugins);
    Ok(FirstGeneration {
        snapshot,
        tls,
        probes,
        addresses,
        listeners,
    })
}

/// What differs between standalone and managed once the first generation is
/// prepared.
pub(crate) struct GenerationRun {
    pub output: Output,
    /// Lower-case hex SHA-256 of the first configuration's bytes.
    pub sha256: String,
    /// The path a reload resolves against: the configuration file, or the
    /// bootstrap file in managed mode.
    pub reload_path: PathBuf,
    /// Builds the reloader from the shared parts (`Reloader::new` with the
    /// file loader, or `Reloader::new_managed`).
    pub reloader: Box<dyn FnOnce(ReloaderParts) -> Reloader>,
    pub telemetry: Arc<GatewayTelemetry>,
    pub metrics_address: SocketAddr,
    pub log: AccessLog,
    pub admin: Arc<admin::AdminState>,
    /// Standalone: served here once the reloader exists. Managed: `None`,
    /// the admin socket is already serving.
    pub admin_socket: Option<admin::AdminSocket>,
    /// Called once with the reloader (SIGHUP attach, managed apply).
    pub on_reloader: Box<dyn FnOnce(Arc<Reloader>)>,
    /// Called on the readiness thread once every listener accepts.
    pub on_ready: Box<dyn FnOnce() + Send>,
}

/// Starts serving the first generation and runs Pingora until shutdown.
pub(crate) fn serve_generation(first: FirstGeneration, run: GenerationRun) -> u8 {
    let FirstGeneration {
        snapshot,
        tls,
        probes,
        addresses,
        listeners,
    } = first;
    // The process-wide JWKS refresher (one `jwks-refresh` thread) starts
    // after telemetry, so its lines go through the event queue. Every JWKS
    // cache of the first generation is registered with it; JWT routes answer
    // 503 jwks_unavailable until a cache's first fetch succeeds.
    let jwks = match JwksRefreshers::start() {
        Ok(jwks) => jwks,
        Err(_) => {
            output::problems(
                run.output,
                &[Problem::new(
                    SIGNAL_UNAVAILABLE,
                    "",
                    "cannot start the JWKS refresher",
                )],
            );
            return exit::IO;
        }
    };
    let first = Generation::new(snapshot);
    jwks.add(first.snapshot.policies().jwks_sources());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    let telemetry = run.telemetry;
    if spawn_janitor(Arc::clone(&tracker), telemetry.clone()).is_err() {
        output::problems(
            run.output,
            &[Problem::new(
                SIGNAL_UNAVAILABLE,
                "",
                "cannot start the generation janitor",
            )],
        );
        return exit::IO;
    }
    let admin_state = run.admin;
    let reloader = Arc::new((run.reloader)(ReloaderParts {
        path: run.reload_path,
        loader: Box::new(|_: &Path| Err(Vec::new())),
        prepare: Box::new(prepare_generation),
        prepare_timeout: PREPARE_TIMEOUT,
        store: Arc::clone(&store),
        tracker: Arc::clone(&tracker),
        telemetry: telemetry.clone(),
        ready: Arc::clone(&admin_state.ready),
        shutting_down: Arc::clone(&admin_state.shutting_down),
        initial_sha256: run.sha256,
        jwks: Arc::clone(&jwks),
    }));
    let _ = admin_state.listeners.set(json!(listeners));
    let _ = admin_state.reloader.set(Arc::clone(&reloader));
    (run.on_reloader)(Arc::clone(&reloader));
    let _admin = match run.admin_socket {
        Some(socket) => match admin::serve(socket, Arc::clone(&admin_state)) {
            Ok(server) => Some(server),
            Err(e) => {
                return fail(
                    run.output,
                    Problem::new(
                        admin::ADMIN_UNAVAILABLE,
                        "/spec/admin/socket_path",
                        format!("cannot start the admin server: {}", e.kind()),
                    ),
                );
            }
        },
        None => None,
    };
    let metrics = Arc::clone(telemetry.metrics());
    let generation = Arc::clone(&store);
    metrics.register_gauge(
        "generation",
        "Configuration generation serving new requests.",
        move || generation.load().generation() as f64,
    );
    // Read from the store at scrape time, so a reload that publishes a new
    // snapshot is followed without re-registering.
    let jwks_store = Arc::clone(&store);
    metrics.register_labelled_gauge(
        "jwks_age_seconds",
        "Seconds since each JWT policy's JWKS was last fetched.",
        "policy",
        move || {
            let now = std::time::Instant::now();
            jwks_store
                .load()
                .policies()
                .jwks_sources()
                .iter()
                .filter_map(|s| {
                    s.cache
                        .age(now)
                        .map(|age| (s.policy_id.clone(), age.as_secs_f64()))
                })
                .collect()
        },
    );
    let queue_store = Arc::clone(&store);
    metrics.register_gauge(
        "plugin_queue_depth",
        "Lua invocations waiting for an executor thread.",
        move || {
            queue_store
                .load()
                .plugins()
                .map_or(0, PluginSet::queue_depth) as f64
        },
    );
    let hooks = ServerHooks {
        telemetry,
        metrics: Some(metrics),
        ..ServerHooks::default()
    };
    let server = build_server(store, run.log, tls, hooks);
    emit_lifecycle(
        "starting",
        json!({
            "generation": 1,
            "listeners": listeners,
            "metrics_address": run.metrics_address.to_string(),
        }),
    );
    drop(probes);
    let listener_count = addresses.len();
    let mut ready_addresses = addresses;
    ready_addresses.push(run.metrics_address);
    spawn_readiness(
        ready_addresses,
        listener_count,
        Arc::clone(&admin_state.ready),
        run.on_ready,
    );
    server.run(run_args(Arc::clone(&admin_state.shutting_down)));
    // `_admin` drops at the end of `run` and unlinks the socket.
    exit::OK
}

/// Under systemd `Type=notify`, start completes only now. Failing to notify
/// never stops the gateway: systemd then times the start out.
pub(crate) fn notify_systemd() {
    if let Err(error) = sd_notify::notify_ready(std::env::var_os("NOTIFY_SOCKET").as_deref()) {
        eprintln!(
            "{}",
            json!({ "level": "warn", "event": "sd_notify_failed", "message": error.kind().to_string() })
        );
    }
}

pub fn run(args: &ServeArgs, path: &Path) -> u8 {
    // Before anything slow: SIGHUP's default action would end the process.
    let sighup = match sighup::install() {
        Ok(slot) => slot,
        Err(_) => {
            output::problems(
                args.output,
                &[Problem::new(
                    SIGNAL_UNAVAILABLE,
                    "",
                    "cannot install the SIGHUP handler",
                )],
            );
            return exit::IO;
        }
    };

    let (config, sha256) = match config_file::load_with_digest(path) {
        Ok(loaded) => loaded,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    // A reload never takes a path from a caller: it re-reads this one.
    let config_path = match std::fs::canonicalize(path) {
        Ok(path) => path,
        Err(e) => {
            output::problems(
                args.output,
                &[Problem::new(
                    config_file::IO_ERROR,
                    "",
                    format!("cannot resolve the configuration path: {}", e.kind()),
                )],
            );
            return exit::IO;
        }
    };

    let unavailable = unavailable_capabilities(&config);
    if !unavailable.is_empty() {
        output::problems(args.output, &unavailable);
        return exit::CONFIG;
    }
    for warning in startup_warnings(&config) {
        eprintln!(
            "{}",
            json!({ "level": "warn", "code": warning.code, "pointer": warning.pointer, "message": warning.message })
        );
    }

    // `plugin_root` is relative to the file, as resolved (a symlinked
    // configuration behaves as a reload does).
    let config_dir = config_path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("/"))
        .to_path_buf();
    let first = match prepare_first(config, &config_dir) {
        Ok(first) => first,
        Err(problem) => return fail(args.output, problem),
    };
    // Admin and telemetry start after every configuration error has been
    // reported, and before the listeners are released to Pingora.
    let spec = &first.snapshot.config().native.spec;
    let admin_socket = match start_admin(Path::new(&spec.admin.socket_path)) {
        Ok(socket) => socket,
        Err(problem) => return fail(args.output, problem),
    };
    let log = AccessLog::start(ACCESS_LOG_CAPACITY);
    let (telemetry, metrics_address) = match start_telemetry(
        &spec.telemetry.metrics_address,
        spec.telemetry.log_level.into(),
        METRICS_POINTER,
        &log,
    ) {
        Ok(started) => started,
        Err(problem) => return fail(args.output, problem),
    };
    let admin = Arc::new(admin::AdminState::new(CAPABILITIES.to_vec(), None));
    serve_generation(
        first,
        GenerationRun {
            output: args.output,
            sha256,
            reload_path: config_path,
            reloader: Box::new(|parts| {
                Reloader::new(ReloaderParts {
                    loader: Box::new(|path: &Path| {
                        config_file::load_with_digest(path)
                            .map(|(config, sha256)| Loaded { config, sha256 })
                            .map_err(|error| error.problems)
                    }),
                    ..parts
                })
            }),
            telemetry,
            metrics_address,
            log,
            admin,
            admin_socket: Some(admin_socket),
            on_reloader: Box::new(move |reloader| sighup.attach(reloader)),
            on_ready: Box::new(notify_systemd),
        },
    )
}
```

Standalone order is unchanged: load, capability gate, warnings, `prepare_first`, admin bind, telemetry, then `serve_generation` (JWKS, store, tracker, janitor, reloader, SIGHUP attach, admin serve, gauges, Pingora, readiness with the systemd notification).

- [ ] **Step 5: Managed status and readiness on the admin socket**

Apply (it includes the two new admin tests and the updated test rig):

```diff
--- a/apps/gatewayd/src/admin.rs
+++ b/apps/gatewayd/src/admin.rs
@@ -1,5 +1,6 @@
 //! The admin Unix socket (spec §3.1): `GET /health/live`, `GET /health/ready`,
-//! `GET /v1/status`, `POST /v1/reload`. A minimal HTTP/1.1 server on its own
+//! `GET /v1/status`, `POST /v1/reload`. In managed mode (C2) it serves from
+//! startup, before any snapshot, and reload is refused with `MANAGED_MODE`. A minimal HTTP/1.1 server on its own
 //! threads (not a Pingora service: Pingora's UDS bind deletes whatever file
 //! the path names). Access control is the socket file's permissions: mode
 //! 0660, the process group.
@@ -9,15 +10,18 @@
 use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt, PermissionsExt};
 use std::os::unix::net::{UnixListener, UnixStream};
 use std::path::{Path, PathBuf};
-use std::sync::Arc;
 use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
+use std::sync::{Arc, OnceLock};
 use std::time::{Duration, Instant};
 
 use gateway_config::Problem;
+use gateway_distribution::ManagedStatus;
 use gateway_runtime::{ReloadOutcome, Reloader, Trigger};
 use serde_json::{Value, json};
 
 pub const ADMIN_UNAVAILABLE: &str = "ADMIN_UNAVAILABLE";
+/// `POST /v1/reload` on a managed node: the control plane owns the config.
+pub const MANAGED_MODE: &str = "MANAGED_MODE";
 const POINTER: &str = "/spec/admin/socket_path";
 /// Largest request head the admin server reads.
 pub const MAX_HEAD_BYTES: usize = 8 * 1024;
@@ -137,13 +141,30 @@
 
 /// What the admin endpoints read.
 pub struct AdminState {
-    pub reloader: Arc<Reloader>,
+    /// Set once the first generation serves (at startup in standalone mode,
+    /// with the first snapshot in managed mode).
+    pub reloader: OnceLock<Arc<Reloader>>,
     pub ready: Arc<AtomicBool>,
     pub shutting_down: Arc<AtomicBool>,
-    /// `[{ "id", "address" }]` of the listeners.
-    pub listeners: Value,
+    /// `[{ "id", "address" }]` of the listeners, set with the reloader.
+    pub listeners: OnceLock<Value>,
     /// Names of the enforced capabilities.
     pub capabilities: Vec<&'static str>,
+    /// `Some` in managed mode.
+    pub managed: Option<Arc<ManagedStatus>>,
+}
+
+impl AdminState {
+    pub fn new(capabilities: Vec<&'static str>, managed: Option<Arc<ManagedStatus>>) -> Self {
+        Self {
+            reloader: OnceLock::new(),
+            ready: Arc::new(AtomicBool::new(false)),
+            shutting_down: Arc::new(AtomicBool::new(false)),
+            listeners: OnceLock::new(),
+            capabilities,
+            managed,
+        }
+    }
 }
 
 /// The running admin server; dropping it removes the socket file.
@@ -352,9 +373,13 @@
     }
 }
 
+/// Closed set of reasons: `no_snapshot`, `listeners_not_accepting`,
+/// `shutting_down`.
 fn ready(state: &AdminState) -> Response {
     let mut reasons = Vec::new();
-    if !state.ready.load(Ordering::SeqCst) {
+    if state.reloader.get().is_none() {
+        reasons.push("no_snapshot");
+    } else if !state.ready.load(Ordering::SeqCst) {
         reasons.push("listeners_not_accepting");
     }
     if state.shutting_down.load(Ordering::SeqCst) {
@@ -368,38 +393,59 @@
 }
 
 fn status(state: &AdminState) -> Value {
-    let active = state.reloader.active();
-    let retained: Vec<Value> = state
-        .reloader
-        .tracker()
-        .retained()
-        .iter()
-        .map(|r| json!({ "generation": r.generation, "pinned": r.pinned, "draining": r.draining }))
-        .collect();
-    let last = state.reloader.last().map(|r| {
-        json!({
-            "at_ms": r.at_ms,
-            "trigger": r.trigger.as_str(),
-            "result": r.result,
-            "problems": r.problems,
-        })
-    });
-    json!({
+    let shutting_down = state.shutting_down.load(Ordering::SeqCst);
+    let mut body = json!({
         "version": env!("CARGO_PKG_VERSION"),
-        "generation": active.generation,
-        "config_sha256": active.config_sha256,
-        "activated_at_ms": active.activated_at_ms,
-        "ready": state.ready.load(Ordering::SeqCst) && !state.shutting_down.load(Ordering::SeqCst),
-        "shutting_down": state.shutting_down.load(Ordering::SeqCst),
-        "listeners": state.listeners,
-        "retained_generations": retained,
-        "last_reload": last,
+        "generation": 0,
+        "config_sha256": null,
+        "activated_at_ms": null,
+        "ready": false,
+        "shutting_down": shutting_down,
+        "listeners": state.listeners.get().cloned().unwrap_or_else(|| json!([])),
+        "retained_generations": [],
+        "last_reload": null,
         "capabilities": state.capabilities,
-    })
+        "managed": state.managed.as_ref().map(|m| m.to_json()),
+    });
+    if let Some(reloader) = state.reloader.get() {
+        let active = reloader.active();
+        let retained: Vec<Value> = reloader
+            .tracker()
+            .retained()
+            .iter()
+            .map(|r| json!({ "generation": r.generation, "pinned": r.pinned, "draining": r.draining }))
+            .collect();
+        let last = reloader.last().map(|r| {
+            json!({
+                "at_ms": r.at_ms,
+                "trigger": r.trigger.as_str(),
+                "result": r.result,
+                "problems": r.problems,
+            })
+        });
+        body["generation"] = json!(active.generation);
+        body["config_sha256"] = json!(active.config_sha256);
+        body["activated_at_ms"] = json!(active.activated_at_ms);
+        body["ready"] = json!(state.ready.load(Ordering::SeqCst) && !shutting_down);
+        body["retained_generations"] = json!(retained);
+        body["last_reload"] = json!(last);
+    }
+    body
 }
 
 fn reload(state: &AdminState) -> Response {
-    match state.reloader.reload(Trigger::Admin, false) {
+    if state.managed.is_some() {
+        return problem(
+            409,
+            MANAGED_MODE,
+            "this node is managed: its configuration comes from the control plane",
+            &[],
+        );
+    }
+    let Some(reloader) = state.reloader.get() else {
+        return problem(503, "not_ready", "the gateway is still starting", &[]);
+    };
+    match reloader.reload(Trigger::Admin, false) {
         ReloadOutcome::Applied {
             generation,
             previous,
@@ -621,6 +667,7 @@
         config: PathBuf,
         ready: Arc<AtomicBool>,
         shutting_down: Arc<AtomicBool>,
+        state: Arc<AdminState>,
         _server: AdminServer,
     }
 
@@ -660,20 +707,22 @@
             jwks: JwksRefreshers::start().unwrap(),
         }));
         let state = Arc::new(AdminState {
-            reloader,
+            reloader: OnceLock::from(reloader),
             ready: Arc::clone(&ready),
             shutting_down: Arc::clone(&shutting_down),
-            listeners: json!([{ "id": "http", "address": "127.0.0.1:8080" }]),
+            listeners: OnceLock::from(json!([{ "id": "http", "address": "127.0.0.1:8080" }])),
             capabilities: vec!["jwt"],
+            managed: None,
         });
         let socket = dir.join("admin.sock");
-        let server = serve(bind(&socket).unwrap(), state).unwrap();
+        let server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
         Rig {
             dir,
             socket,
             config,
             ready,
             shutting_down,
+            state,
             _server: server,
         }
     }
@@ -757,7 +806,63 @@
         assert_eq!(status.body["last_reload"], Value::Null);
     }
 
+    /// A managed node before its first snapshot: no reloader yet.
+    fn managed_rig() -> (Rig, Arc<AdminState>) {
+        let rig = rig();
+        let state = Arc::new(AdminState::new(
+            vec!["managed"],
+            Some(Arc::new(ManagedStatus::new("edge-1", "https://cp:8471"))),
+        ));
+        (rig, state)
+    }
+
     #[test]
+    fn a_managed_node_before_its_first_snapshot_is_not_ready_and_refuses_reload() {
+        let (rig, state) = managed_rig();
+        let socket = rig.dir.join("managed.sock");
+        let _server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
+        let ready = get(&socket, "/health/ready");
+        assert_eq!(
+            (ready.status, ready.body),
+            (503, json!({ "ready": false, "reasons": ["no_snapshot"] }))
+        );
+        let status = get(&socket, "/v1/status").body;
+        assert_eq!(status["generation"], 0);
+        assert_eq!(status["config_sha256"], Value::Null);
+        assert_eq!(status["listeners"], json!([]));
+        assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
+        assert_eq!(status["managed"]["node_id"], "edge-1");
+        let reload = post(&socket, "/v1/reload");
+        assert_eq!(
+            (reload.status, reload.body["code"].as_str()),
+            (409, Some(MANAGED_MODE))
+        );
+        state.shutting_down.store(true, Ordering::SeqCst);
+        assert_eq!(
+            get(&socket, "/health/ready").body["reasons"],
+            json!(["no_snapshot", "shutting_down"])
+        );
+    }
+
+    #[test]
+    fn a_managed_node_reports_its_generation_once_serving() {
+        let (rig, state) = managed_rig();
+        let socket = rig.dir.join("serving.sock");
+        let _server = serve(bind(&socket).unwrap(), Arc::clone(&state)).unwrap();
+        let _ = state
+            .reloader
+            .set(Arc::clone(rig.state.reloader.get().unwrap()));
+        assert_eq!(
+            get(&socket, "/health/ready").body["reasons"],
+            json!(["listeners_not_accepting"])
+        );
+        state.ready.store(true, Ordering::SeqCst);
+        assert_eq!(get(&socket, "/health/ready").status, 200);
+        assert_eq!(get(&socket, "/v1/status").body["generation"], 1);
+        assert_eq!(post(&socket, "/v1/reload").status, 409);
+    }
+
+    #[test]
     fn readiness_is_503_with_reasons_until_ready_and_while_shutting_down() {
         let rig = rig();
         rig.ready.store(false, Ordering::SeqCst);
```

- [ ] **Step 6: Managed startup and the `Apply` implementation**

Create `apps/gatewayd/src/managed.rs`:

```rust
//! `gatewayd serve --managed BOOTSTRAP.json` and `gatewayd check --managed`
//! (C2 spec §3). The bootstrap names the control plane, the identity files,
//! the admin socket and the metrics address; listeners and routes come only
//! from snapshots.
//!
//! Startup: bootstrap and identity, admin socket and metrics, the
//! distribution client, `READY=1`. Until a snapshot is active no listener is
//! bound and readiness is 503 `no_snapshot`. The first snapshot runs the
//! standalone startup steps on the `managed-apply` thread; the main thread
//! then serves it and the ACK goes out once every listener accepts. Later
//! snapshots go through `Reloader::apply_bytes`.

use std::net::SocketAddr;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use gateway_config::{CompiledConfig, Problem};
use gateway_distribution::bootstrap::{self, Bootstrap, BootstrapError};
use gateway_distribution::client::{self, ClientConfig, ClientHandle};
use gateway_distribution::identity::{self, IdentityError, now_ms};
use gateway_distribution::{
    Apply, ApplyFailure, ApplyOutcome, EventLevel, Events, ManagedStatus, VerifiedSnapshot,
};
use gateway_runtime::{
    AccessLog, Level, Loaded, METRICS_EXPOSED, ReloadOutcome, Reloader, Trigger, emit,
    emit_lifecycle, set_level, startup_warnings, unavailable_capabilities,
};
use gateway_telemetry::Metrics;
use serde_json::json;
use tokio::signal::unix::{SignalKind, signal};

use crate::cli::{Output, ServeArgs};
use crate::serve::{
    self, ACCESS_LOG_CAPACITY, CAPABILITIES, FirstGeneration, GenerationRun, SIGNAL_UNAVAILABLE,
};
use crate::{admin, config_file, exit, output, sighup};

/// How long SIGTERM or SIGINT before the first snapshot may take to close
/// the stream; the process then exits 0 (within 1 s in total).
const STOP_WITHIN: Duration = Duration::from_millis(500);
const WAIT_TICK: Duration = Duration::from_millis(50);

fn bootstrap_exit(error: &BootstrapError) -> u8 {
    match error {
        BootstrapError::Unreadable(_) => exit::IO,
        BootstrapError::Invalid(_) => exit::CONFIG,
    }
}

fn identity_exit(error: &IdentityError) -> u8 {
    match error {
        IdentityError::Unavailable(_) => exit::IO,
        IdentityError::Invalid(_) => exit::CONFIG,
    }
}

/// Bootstrap, identity and CA bundle, with the startup exit codes of §3.1.
fn load_all(path: &Path, output: Output) -> Result<(Bootstrap, identity::Identity), u8> {
    let bootstrap = bootstrap::load(path).map_err(|error| {
        output::problems(output, &error.problems());
        bootstrap_exit(&error)
    })?;
    let identity = identity::load(&bootstrap.certificate_file, &bootstrap.private_key_file)
        .map_err(|error| {
            output::problems(output, std::slice::from_ref(error.problem()));
            identity_exit(&error)
        })?;
    identity::load_trust(&bootstrap.ca_file).map_err(|error| {
        output::problems(output, std::slice::from_ref(error.problem()));
        identity_exit(&error)
    })?;
    Ok((bootstrap, identity))
}

/// `gatewayd check --managed FILE`: no network access.
pub fn check(path: &Path, output: Output) -> u8 {
    let (bootstrap, identity) = match load_all(path, output) {
        Ok(loaded) => loaded,
        Err(code) => return code,
    };
    match output {
        Output::Json => output::json(&json!({
            "valid": true,
            "node_id": identity.node_id,
            "serial": identity.serial,
            "not_after_ms": identity.not_after_ms,
            "endpoint": bootstrap.endpoint,
            "server_name": bootstrap.server_name,
        })),
        Output::Text => println!(
            "managed bootstrap is valid: node `{}`, control plane {}",
            identity.node_id, bootstrap.endpoint
        ),
    }
    exit::OK
}

fn warn_line(event: &str, fields: serde_json::Value) {
    let mut line = json!({ "level": "warn", "event": event });
    if let (Some(line), Some(fields)) = (line.as_object_mut(), fields.as_object()) {
        line.extend(fields.clone());
    }
    eprintln!("{line}");
}

fn events() -> Events {
    Arc::new(|level, event, fields| {
        let level = match level {
            EventLevel::Error => Level::Error,
            EventLevel::Warn => Level::Warn,
            EventLevel::Info => Level::Info,
            EventLevel::Debug => Level::Debug,
        };
        emit(level, event, fields);
    })
}

/// Gauges `managed_connected`, `managed_epoch`, `managed_generation`;
/// counters `managed_apply_total{result}` and `managed_reconnects_total`.
fn register_metrics(metrics: &Metrics, status: &Arc<ManagedStatus>) {
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_connected",
        "1 while the control-plane stream is open.",
        move || f64::from(u8::from(s.is_connected())),
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_epoch",
        "Epoch of the active control-plane revision (0 before one).",
        move || s.active_numbers().0 as f64,
    );
    let s = Arc::clone(status);
    metrics.register_gauge(
        "managed_generation",
        "Generation of the active control-plane revision (0 before one).",
        move || s.active_numbers().1 as f64,
    );
    let s = Arc::clone(status);
    metrics.register_labelled_counter(
        "managed_apply_total",
        "Snapshots answered, by result.",
        "result",
        move || {
            vec![
                ("ack".into(), s.apply_ack.load(Ordering::Relaxed) as f64),
                ("nack".into(), s.apply_nack.load(Ordering::Relaxed) as f64),
            ]
        },
    );
    let s = Arc::clone(status);
    metrics.register_counter(
        "managed_reconnects_total",
        "Connection attempts after the first.",
        move || s.reconnects.load(Ordering::Relaxed) as f64,
    );
}

/// Compiles snapshot bytes like a configuration file. The bootstrap owns the
/// admin socket and metrics address: different snapshot values are ignored,
/// with one `managed_field_ignored` warning each (spec §3.5).
fn load_snapshot(bootstrap: &Bootstrap, bytes: &[u8]) -> Result<Loaded, Vec<Problem>> {
    let (config, sha256) = config_file::compile_bytes(bytes).map_err(|error| error.problems)?;
    warn_ignored(&config, &bootstrap.admin_socket, bootstrap.metrics_address);
    Ok(Loaded { config, sha256 })
}

fn warn_ignored(config: &CompiledConfig, admin_socket: &Path, metrics: SocketAddr) {
    let spec = &config.native.spec;
    if Path::new(&spec.admin.socket_path) != admin_socket {
        emit(
            Level::Warn,
            "managed_field_ignored",
            json!({ "pointer": "/spec/admin/socket_path" }),
        );
    }
    if spec.telemetry.metrics_address.parse::<SocketAddr>().ok() != Some(metrics) {
        emit(
            Level::Warn,
            "managed_field_ignored",
            json!({ "pointer": "/spec/telemetry/metrics_address" }),
        );
    }
}

fn rejected(problems: Vec<Problem>) -> ApplyOutcome {
    ApplyOutcome::Rejected(
        problems
            .into_iter()
            .map(|p| ApplyFailure::new(p.code, p.pointer, p.message))
            .collect(),
    )
}

fn single(code: &str, message: &str) -> ApplyOutcome {
    ApplyOutcome::Rejected(vec![ApplyFailure::new(code, "", message)])
}

/// The reload outcome as an ACK or NACK (spec §3.4).
fn outcome(reload: ReloadOutcome) -> ApplyOutcome {
    match reload {
        ReloadOutcome::Applied { .. } => ApplyOutcome::Applied,
        ReloadOutcome::Invalid(problems) | ReloadOutcome::RestartRequired(problems) => {
            rejected(problems)
        }
        ReloadOutcome::Timeout => single(
            "PREPARE_TIMEOUT",
            "preparing the configuration took too long",
        ),
        ReloadOutcome::Busy => single("RELOAD_BUSY", "an earlier prepare has not finished"),
        ReloadOutcome::ShuttingDown => single("SHUTTING_DOWN", "the gateway is shutting down"),
        ReloadOutcome::NotReady | ReloadOutcome::Internal => {
            single("INTERNAL", "the apply failed unexpectedly")
        }
    }
}

/// Handed from the `managed-apply` thread to the main thread.
struct FirstSnapshot {
    first: FirstGeneration,
    sha256: String,
    level: Level,
    /// Fired by the readiness thread once every listener accepts.
    acked: mpsc::Sender<()>,
}

struct ManagedApply {
    bootstrap: Bootstrap,
    reloader: OnceLock<Arc<Reloader>>,
    first: Mutex<Option<mpsc::Sender<FirstSnapshot>>>,
}

impl Apply for ManagedApply {
    fn apply(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        match self.reloader.get() {
            Some(reloader) => outcome(reloader.apply_bytes(Trigger::Managed, &snapshot.payload)),
            None => self.apply_first(snapshot),
        }
    }
}

impl ManagedApply {
    /// The standalone startup steps (spec §3.3 step 5). Any failure is a NACK
    /// and the node keeps waiting; it never exits for a bad first snapshot.
    fn apply_first(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
        let loaded = match load_snapshot(&self.bootstrap, &snapshot.payload) {
            Ok(loaded) => loaded,
            Err(problems) => return rejected(problems),
        };
        let unavailable = unavailable_capabilities(&loaded.config);
        if !unavailable.is_empty() {
            return rejected(unavailable);
        }
        // The snapshot's metrics address is ignored, so is its warning.
        for warning in startup_warnings(&loaded.config)
            .into_iter()
            .filter(|w| w.code != METRICS_EXPOSED)
        {
            emit(
                Level::Warn,
                "config_warning",
                json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
            );
        }
        let level = loaded.config.native.spec.telemetry.log_level.into();
        let first = match serve::prepare_first(loaded.config, self.bootstrap.directory()) {
            Ok(first) => first,
            Err(problem) => return rejected(vec![problem]),
        };
        let Some(sender) = self.first.lock().unwrap_or_else(|e| e.into_inner()).take() else {
            return single("INTERNAL", "the first snapshot was already handed over");
        };
        let (acked, ready) = mpsc::channel();
        let handed = FirstSnapshot {
            first,
            sha256: loaded.sha256,
            level,
            acked,
        };
        if sender.send(handed).is_err() {
            return single("SHUTTING_DOWN", "the gateway is shutting down");
        }
        // No timeout here: the readiness thread exits the process with
        // LISTENER_UNAVAILABLE (and no ACK) if the listeners never accept.
        match ready.recv() {
            Ok(()) => ApplyOutcome::Applied,
            Err(_) => single("SHUTTING_DOWN", "the gateway is shutting down"),
        }
    }
}

/// SIGTERM and SIGINT while no snapshot is serving raise `stop`; once
/// Pingora runs, its own handler shuts down and this one does nothing.
fn install_stop_signals(stop: Arc<AtomicBool>, serving: Arc<AtomicBool>) -> std::io::Result<()> {
    let (registered_tx, registered_rx) = mpsc::sync_channel(1);
    std::thread::Builder::new()
        .name("managed-signals".into())
        .spawn(move || {
            let runtime = match tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            {
                Ok(runtime) => runtime,
                Err(error) => {
                    let _ = registered_tx.send(Err(error));
                    return;
                }
            };
            runtime.block_on(async move {
                let (mut term, mut int) = match (
                    signal(SignalKind::terminate()),
                    signal(SignalKind::interrupt()),
                ) {
                    (Ok(term), Ok(int)) => (term, int),
                    (Err(error), _) | (_, Err(error)) => {
                        let _ = registered_tx.send(Err(error));
                        return;
                    }
                };
                let _ = registered_tx.send(Ok(()));
                loop {
                    tokio::select! {
                        _ = term.recv() => {}
                        _ = int.recv() => {}
                    }
                    if !serving.load(Ordering::SeqCst) {
                        stop.store(true, Ordering::SeqCst);
                    }
                }
            });
        })?;
    registered_rx
        .recv()
        .map_err(|_| std::io::Error::other("the signal thread ended early"))?
}

fn signal_unavailable(output: Output, message: &str) -> u8 {
    output::problems(output, &[Problem::new(SIGNAL_UNAVAILABLE, "", message)]);
    exit::IO
}

pub fn run(args: &ServeArgs, path: &Path) -> u8 {
    // 1. Signal handlers before anything slow, then bootstrap and identity.
    let sighup = match sighup::install() {
        Ok(slot) => slot,
        Err(_) => return signal_unavailable(args.output, "cannot install the SIGHUP handler"),
    };
    let stop = Arc::new(AtomicBool::new(false));
    let serving = Arc::new(AtomicBool::new(false));
    if install_stop_signals(Arc::clone(&stop), Arc::clone(&serving)).is_err() {
        return signal_unavailable(args.output, "cannot install the SIGTERM handler");
    }
    let (bootstrap, identity) = match load_all(path, args.output) {
        Ok(loaded) => loaded,
        Err(code) => return code,
    };
    if !identity.valid_at(now_ms() as i64) {
        warn_line("identity_expired", json!({ "serial": identity.serial }));
    }
    if !bootstrap.metrics_address.ip().to_canonical().is_loopback() {
        warn_line(
            "config_warning",
            json!({ "code": METRICS_EXPOSED, "pointer": "/telemetry/metrics_address",
                    "message": "the metrics endpoint is reachable from other hosts and has no authentication" }),
        );
    }
    // A panic before the first generation serves is fatal, as in standalone.
    serve::install_panic_hook();

    // 2. Admin socket and metrics from the bootstrap; log level `info`.
    let admin_socket = match serve::start_admin(&bootstrap.admin_socket) {
        Ok(socket) => socket,
        Err(problem) => return serve::fail(args.output, problem),
    };
    let log = AccessLog::start(ACCESS_LOG_CAPACITY);
    let (telemetry, metrics_address) = match serve::start_telemetry(
        &bootstrap.metrics_address.to_string(),
        Level::Info,
        "/telemetry/metrics_address",
        &log,
    ) {
        Ok(started) => started,
        Err(problem) => return serve::fail(args.output, problem),
    };
    let status = Arc::new(ManagedStatus::new(&identity.node_id, &bootstrap.endpoint));
    status.set_identity(
        &identity.serial,
        identity.not_after_ms,
        identity.loaded_at_ms,
    );
    register_metrics(telemetry.metrics(), &status);
    let admin = Arc::new(admin::AdminState::new(
        CAPABILITIES.to_vec(),
        Some(Arc::clone(&status)),
    ));
    let _admin_server = match admin::serve(admin_socket, Arc::clone(&admin)) {
        Ok(server) => server,
        Err(e) => {
            return serve::fail(
                args.output,
                Problem::new(
                    admin::ADMIN_UNAVAILABLE,
                    "/admin/socket_path",
                    format!("cannot start the admin server: {}", e.kind()),
                ),
            );
        }
    };

    // 3. The distribution client, then READY=1: "started" means the process
    // and the admin socket are up; traffic readiness is /health/ready.
    let (first_tx, first_rx) = mpsc::channel::<FirstSnapshot>();
    let apply = Arc::new(ManagedApply {
        bootstrap: bootstrap.clone(),
        reloader: OnceLock::new(),
        first: Mutex::new(Some(first_tx)),
    });
    emit_lifecycle(
        "managed_started",
        json!({
            "node_id": identity.node_id,
            "endpoint": bootstrap.endpoint,
            "metrics_address": metrics_address.to_string(),
        }),
    );
    let config = ClientConfig {
        bootstrap: bootstrap.clone(),
        identity,
        runtime_version: env!("CARGO_PKG_VERSION").to_string(),
        capabilities: CAPABILITIES.iter().map(|c| c.to_string()).collect(),
    };
    let client: Arc<ClientHandle> = match client::spawn(
        config,
        Arc::clone(&apply) as Arc<dyn Apply>,
        events(),
        Arc::clone(&status),
    ) {
        Ok(client) => Arc::new(client),
        Err(_) => return signal_unavailable(args.output, "cannot start the distribution client"),
    };
    let on_hangup = Arc::clone(&client);
    sighup.attach_managed(Box::new(move || {
        emit(
            Level::Info,
            "managed_reconnect",
            json!({ "trigger": "sighup" }),
        );
        on_hangup.reconnect_now();
    }));
    serve::notify_systemd();

    // 4. Wait for the first snapshot, or for SIGTERM/SIGINT.
    let handed = loop {
        match first_rx.recv_timeout(WAIT_TICK) {
            Ok(handed) => break handed,
            Err(RecvTimeoutError::Timeout) if !stop.load(Ordering::SeqCst) => {}
            Err(_) => {
                admin.shutting_down.store(true, Ordering::SeqCst);
                client.shutdown(STOP_WITHIN);
                // `_admin_server` drops here and unlinks the socket.
                return exit::OK;
            }
        }
    };

    // 6. Serve it; the ACK goes out from the readiness thread.
    serving.store(true, Ordering::SeqCst);
    set_level(handed.level);
    let acked = handed.acked;
    let reload_bootstrap = bootstrap.clone();
    let apply_slot = Arc::clone(&apply);
    let code = serve::serve_generation(
        handed.first,
        GenerationRun {
            output: args.output,
            sha256: handed.sha256,
            reload_path: bootstrap.path.clone(),
            reloader: Box::new(move |parts| {
                Reloader::new_managed(
                    parts,
                    Box::new(move |bytes: &[u8]| load_snapshot(&reload_bootstrap, bytes)),
                )
            }),
            telemetry,
            metrics_address,
            log,
            admin,
            admin_socket: None,
            on_reloader: Box::new(move |reloader| {
                let _ = apply_slot.reloader.set(reloader);
            }),
            on_ready: Box::new(move || {
                let _ = acked.send(());
            }),
        },
    );
    client.shutdown(STOP_WITHIN);
    code
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_distribution::bootstrap::parse;
    use std::path::PathBuf;

    fn bootstrap() -> Bootstrap {
        let doc = json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://127.0.0.1:8471" },
            "identity": {
                "certificate_file": "/etc/gateway/node.crt",
                "private_key_file": "/etc/gateway/node.key",
                "ca_file": "/etc/gateway/ca.pem"
            },
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090" }
        });
        parse(
            &serde_json::to_vec(&doc).unwrap(),
            PathBuf::from("/etc/gateway/b.json"),
        )
        .unwrap()
    }

    #[test]
    fn reload_outcomes_map_to_the_spec_codes() {
        assert_eq!(
            outcome(ReloadOutcome::Applied {
                generation: 2,
                previous: 1,
                changed: true,
                warnings: vec![],
            }),
            ApplyOutcome::Applied
        );
        let restart = outcome(ReloadOutcome::RestartRequired(vec![Problem::new(
            gateway_runtime::RESTART_REQUIRED,
            "/spec/listeners/0/address",
            "changing a listener address requires a restart",
        )]));
        let ApplyOutcome::Rejected(errors) = restart else {
            panic!()
        };
        assert_eq!(
            (errors[0].code.as_str(), errors[0].pointer.as_str()),
            ("RESTART_REQUIRED", "/spec/listeners/0/address")
        );
        let code = |o: ReloadOutcome| match outcome(o) {
            ApplyOutcome::Rejected(e) => e[0].code.clone(),
            ApplyOutcome::Applied => "ACK".into(),
        };
        assert_eq!(code(ReloadOutcome::Timeout), "PREPARE_TIMEOUT");
        assert_eq!(code(ReloadOutcome::Busy), "RELOAD_BUSY");
        assert_eq!(code(ReloadOutcome::ShuttingDown), "SHUTTING_DOWN");
        assert_eq!(code(ReloadOutcome::Internal), "INTERNAL");
        assert_eq!(code(ReloadOutcome::NotReady), "INTERNAL");
    }

    #[test]
    fn snapshots_compile_like_files_and_keep_the_digest() {
        let bytes = include_bytes!("../../../examples/standalone/gateway-minimal.json");
        let loaded = load_snapshot(&bootstrap(), bytes).unwrap();
        assert_eq!(loaded.config.listeners.len(), 1);
        assert_eq!(loaded.sha256.len(), 64);
        assert!(load_snapshot(&bootstrap(), b"{ nope").is_err());
    }

    #[test]
    fn a_first_snapshot_that_cannot_compile_is_nacked_and_keeps_waiting() {
        let (tx, rx) = mpsc::channel();
        let apply = ManagedApply {
            bootstrap: bootstrap(),
            reloader: OnceLock::new(),
            first: Mutex::new(Some(tx)),
        };
        let snapshot = VerifiedSnapshot {
            deployment_set_id: String::new(),
            revision: gateway_distribution::RevisionKey {
                source_id: String::new(),
                epoch: 1,
                generation: 1,
                snapshot_id: String::new(),
                payload_sha256: [0; 32],
            },
            required_capabilities: vec![],
            payload: b"{\"apiVersion\": 1}".to_vec(),
        };
        assert!(matches!(apply.apply(&snapshot), ApplyOutcome::Rejected(_)));
        assert!(rx.try_recv().is_err());
        assert!(
            apply.first.lock().unwrap().is_some(),
            "still waiting for a first snapshot"
        );
    }
}
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `cargo test -p gatewayd --test managed_cli`
Expected: `test result: ok. 6 passed`.

Run: `cargo test -p gatewayd --bins`
Expected: all pass, including `admin::tests::a_managed_node_before_its_first_snapshot_is_not_ready_and_refuses_reload`, `admin::tests::a_managed_node_reports_its_generation_once_serving`, `config_file::tests::compile_bytes_matches_the_file_path_and_caps_the_size` and the three `managed::tests`.

Run: `cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings && cargo test --workspace --locked`
Expected: all pass.

Run: `scripts/check-tls-backend.sh && cargo tree --locked -p gatewayd -e normal -i tonic | head -3`
Expected: `gatewayd has one TLS backend (OpenSSL)`, then `tonic v0.14.9` under `gateway-distribution` under `gatewayd`.

- [ ] **Step 8: Standalone behaviour is unchanged end to end**

Run: `cargo build --release --locked -p gatewayd && .venv-e2e/bin/python -m pytest tests/integration -q`
Expected: every existing integration test passes (standalone `serve`, reload, admin, TLS, Lua, drain).

- [ ] **Step 9: Commit**

```bash
git add apps/gatewayd/Cargo.toml apps/gatewayd/src/cli.rs apps/gatewayd/src/main.rs apps/gatewayd/src/check.rs apps/gatewayd/src/config_file.rs apps/gatewayd/src/serve.rs apps/gatewayd/src/admin.rs apps/gatewayd/src/sighup.rs apps/gatewayd/src/managed.rs apps/gatewayd/tests/managed_cli.rs crates/gateway-telemetry/src/metrics.rs Cargo.lock
git commit -m "feat(gatewayd): serve --managed from a bootstrap file and the control plane

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Python gRPC dependencies, generated proto code and the `distributor` config section

**Files:**
- Modify: `python/control-plane/pyproject.toml`, `python/control-plane/requirements.lock` (regenerated), `src/gateway_control/settings.py`, `src/gateway_control/logs.py`, `.github/workflows/control-plane.yml`
- Create: `python/control-plane/scripts/gen_proto.sh`; empty `src/gateway_control/proto/__init__.py`, `src/gateway_control/proto/gateway/__init__.py`, `src/gateway_control/proto/gateway/control/__init__.py`, `src/gateway_control/proto/gateway/control/v1/__init__.py`
- Create (generated): `src/gateway_control/proto/gateway/control/v1/control_pb2.py`, `src/gateway_control/proto/gateway/control/v1/control_pb2_grpc.py`
- Test: `tests/test_proto.py` (new), `tests/test_settings.py` and `tests/test_logs.py` (append)

**Interfaces:**
- Consumes: C1 `gateway_control.settings` (`_object`, `_string`, `_optional_file`, `ConfigError`, `Settings`), `gateway_control.logs.log`; Task 1's `control.proto`.
- Produces:
  - `gateway_control.proto.gateway.control.v1.control_pb2` (`ControlMessage`, `NodeMessage`, `Hello`, `Revision`, `Snapshot`, `SecretMaterial`, `ApplyError`, `ApplyResult`, `Heartbeat`, `APPLY_STATUS_ACK`, `APPLY_STATUS_NACK`) and `control_pb2_grpc` (`ConfigurationServiceServicer`, `ConfigurationServiceStub`, `add_ConfigurationServiceServicer_to_server`).
  - `gateway_control.settings`: `DEFAULT_DISTRIBUTOR_LISTEN = "127.0.0.1:8471"`, `DEFAULT_DISTRIBUTOR_HEALTH = "127.0.0.1:8472"`, `@dataclass(frozen=True) DistributorSettings(host: str, port: int, tls_cert_file: Path, tls_key_file: Path, client_ca_file: Path, health_host: str, health_port: int)`, `Settings.distributor: DistributorSettings | None = None` (last field).
  - `gateway_control.logs.FIELDS` gains `node_id`, `serial`, `peer`, `snapshot_id`, `generation`, `epoch`, `error_codes`, `count`, `port`; list values are written as JSON arrays of strings.
  - `scripts/gen_proto.sh [PYTHON]`.

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_proto.py`:

```python
"""The checked-in Python code generated from contracts/proto (C2 spec §5.5): it imports from inside
the package and round-trips the messages the distributor sends."""

from __future__ import annotations

from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc


def test_the_generated_code_round_trips_a_snapshot() -> None:
    message = pb.ControlMessage(
        snapshot=pb.Snapshot(
            deployment_set_id="s",
            revision=pb.Revision(source_id="control-plane:s", epoch="1", generation=2, snapshot_id="s/1/2", payload_sha256=b"x" * 32),
            payload_format="gateway.example.org/v1alpha1+json",
            runtime_config_json=b"{}",
            required_capabilities=["routing", "managed"],
        )
    )
    parsed = pb.ControlMessage.FromString(message.SerializeToString())
    assert parsed.WhichOneof("payload") == "snapshot"
    assert parsed.snapshot.revision.generation == 2
    assert pb.ApplyStatus.Name(pb.APPLY_STATUS_NACK) == "APPLY_STATUS_NACK"
    assert hasattr(rpc, "ConfigurationServiceServicer") and hasattr(rpc, "add_ConfigurationServiceServicer_to_server")
```

Append to `python/control-plane/tests/test_logs.py`:

```python


def test_distributor_fields_and_code_lists(capsys: pytest.CaptureFixture[str]) -> None:
    log("apply_result", level="warn", node_id="edge-1", snapshot_id="s/1/2", status="nack", error_codes=["A", "B"])
    record = json.loads(capsys.readouterr().err)
    assert (record["node_id"], record["status"], record["error_codes"]) == ("edge-1", "nack", ["A", "B"])
```

Append to `python/control-plane/tests/test_settings.py`:

```python
# --- C2: the distributor section -----------------------------------------------------------------


def distributor(files: dict[str, Path], **overrides: Any) -> dict[str, Any]:
    files["key"].chmod(0o600)
    section: dict[str, Any] = {"tls_cert_file": str(files["cert"]), "tls_key_file": str(files["key"]), "client_ca_file": str(files["ca"])}
    section.update(overrides)
    return section


def test_the_distributor_section_is_optional_and_gets_its_defaults(files: dict[str, Path]) -> None:
    assert parse_settings(config(files)).distributor is None
    settings = parse_settings(config(files, distributor=distributor(files)))
    assert settings.distributor is not None
    d = settings.distributor
    assert (d.host, d.port, d.health_host, d.health_port) == ("127.0.0.1", 8471, "127.0.0.1", 8472)
    assert (d.tls_cert_file, d.tls_key_file, d.client_ca_file) == (files["cert"], files["key"], files["ca"])
    zero = parse_settings(config(files, distributor=distributor(files, listen={"address": "0.0.0.0:0"}, health_address="[::1]:0"))).distributor
    assert zero is not None and (zero.host, zero.port, zero.health_host, zero.health_port) == ("0.0.0.0", 0, "::1", 0)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"extra": 1}, "distributor: unknown key 'extra'"),
        ({"listen": {"address": "127.0.0.1"}}, "distributor.listen.address"),
        ({"listen": {"address": "127.0.0.1:70000"}}, "distributor.listen.address"),
        ({"health_address": "nope"}, "distributor.health_address"),
        ({"client_ca_file": "/nonexistent/ca.pem"}, "distributor.client_ca_file"),
    ],
)
def test_invalid_distributor_sections_are_refused(files: dict[str, Path], change: dict[str, Any], message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_settings(config(files, distributor=distributor(files, **change)))


def test_the_distributor_needs_its_files_and_a_private_key(files: dict[str, Path]) -> None:
    for key in ("tls_cert_file", "tls_key_file", "client_ca_file"):
        section = distributor(files)
        del section[key]
        with pytest.raises(ConfigError, match=f"missing key '{key}'"):
            parse_settings(config(files, distributor=section))
    section = distributor(files)
    files["key"].chmod(0o644)
    with pytest.raises(ConfigError, match="distributor.tls_key_file: mode must be 0600 or 0400"):
        parse_settings(config(files, distributor=section))
```

- [ ] **Step 2: Run the tests to verify they fail**

Run (from `python/control-plane/`): `.venv/bin/python -m pytest tests/test_proto.py tests/test_logs.py tests/test_settings.py -q`
Expected: `ModuleNotFoundError: No module named 'gateway_control.proto'` for `test_proto.py`; `log field not allowed: error_codes`; `distributor: unknown key` / `unknown key 'distributor'` failures in the settings tests.

- [ ] **Step 3: Dependencies and the hashed lock**

In `python/control-plane/pyproject.toml`, replace

```toml
  "fastapi==0.165.0",
  "httpx2==2.16.2",
```

with

```toml
  "fastapi==0.165.0",
  "grpcio==1.85.4",
  "httpx2==2.16.2",
  "protobuf==7.36.2",
```

and replace

```toml
test = [
  "pytest==9.2.0",
]
```

with

```toml
test = [
  "pytest==9.2.0",
]
# Only to regenerate src/gateway_control/proto (scripts/gen_proto.sh); never imported at runtime.
codegen = [
  "grpcio-tools==1.85.4",
]
```

Regenerate the lock and install it:

```bash
uv pip compile pyproject.toml requirements-build.in --extra test --extra codegen --universal --python-version 3.12 \
  --generate-hashes --exclude-newer 2026-11-30 --output-file requirements.lock
.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r requirements.lock
```

Run: `git diff -U0 requirements.lock | grep '^[-+][a-z]'`
Expected: exactly three added pins, `+grpcio==1.85.4 \`, `+grpcio-tools==1.85.4 \`, `+protobuf==7.36.2 \`, and nothing removed.

- [ ] **Step 4: Generate the Python proto code**

Create `python/control-plane/scripts/gen_proto.sh` (then `chmod +x scripts/gen_proto.sh`):

```bash
#!/bin/sh
# Regenerates src/gateway_control/proto/gateway/control/v1/control_pb2{,_grpc}.py from
# contracts/proto/gateway/control/v1/control.proto (C2). The import path maps the proto
# directory onto the package, so the generated modules import each other as
# gateway_control.proto.gateway.control.v1. Needs grpcio-tools (the `codegen` extra).
# Usage: scripts/gen_proto.sh [PYTHON]   (default: the package's .venv)
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
python=${1:-"$here/.venv/bin/python"}
cd "$here"
"$python" -m grpc_tools.protoc \
  -Igateway_control/proto=../../contracts/proto \
  --python_out=src \
  --grpc_python_out=src \
  gateway_control/proto/gateway/control/v1/control.proto
```

Create the four empty package files: `touch src/gateway_control/proto/__init__.py src/gateway_control/proto/gateway/__init__.py src/gateway_control/proto/gateway/control/__init__.py src/gateway_control/proto/gateway/control/v1/__init__.py` (create the directories first with `mkdir -p src/gateway_control/proto/gateway/control/v1`).

Run: `scripts/gen_proto.sh`
Expected: exit 0; `src/gateway_control/proto/gateway/control/v1/control_pb2.py` (header `# Protobuf Python Version: 7.35.1`, which the 7.36.2 runtime accepts) and `control_pb2_grpc.py` (`GRPC_GENERATED_VERSION = '1.85.4'`, importing `from gateway_control.proto.gateway.control.v1 import control_pb2`). Never edit them by hand.

Run: `.venv/bin/python -m pip install --no-deps --no-build-isolation -e .`
Expected: the new packages are importable.

- [ ] **Step 5: The `distributor` section and the log fields**

In `src/gateway_control/settings.py`, replace

```python
DEFAULT_LISTEN = "127.0.0.1:8470"
```

with

```python
DEFAULT_LISTEN = "127.0.0.1:8470"
DEFAULT_DISTRIBUTOR_LISTEN = "127.0.0.1:8471"
DEFAULT_DISTRIBUTOR_HEALTH = "127.0.0.1:8472"
```

Insert above `@dataclass(frozen=True)\nclass Settings:`:

```python
@dataclass(frozen=True)
class DistributorSettings:
    """The optional `distributor` section (C2): gRPC with a required client certificate, and a
    plain-HTTP health endpoint. Port 0 picks a free port (tests)."""

    host: str
    port: int
    tls_cert_file: Path
    tls_key_file: Path
    client_ca_file: Path
    health_host: str
    health_port: int


```

In `class Settings`, replace

```python
    global_roles: dict[str, str]
    set_roles: dict[str, dict[str, str]]
```

with

```python
    global_roles: dict[str, str]
    set_roles: dict[str, dict[str, str]]
    distributor: DistributorSettings | None = None
```

In `parse_settings`, replace

```python
    top = _object(document, "config", {"listen", "database", "gatewayd", "oidc", "role_mapping"}, {"database", "gatewayd", "oidc"})
```

with

```python
    top = _object(
        document, "config", {"listen", "database", "gatewayd", "oidc", "role_mapping", "distributor"}, {"database", "gatewayd", "oidc"}
    )
```

and replace

```python
        global_roles=global_roles,
        set_roles=set_roles,
    )
```

with

```python
        global_roles=global_roles,
        set_roles=set_roles,
        distributor=_distributor(top["distributor"]) if "distributor" in top else None,
    )


def _distributor(value: Any) -> DistributorSettings:
    section = _object(
        value,
        "distributor",
        {"listen", "tls_cert_file", "tls_key_file", "client_ca_file", "health_address"},
        {"tls_cert_file", "tls_key_file", "client_ca_file"},
    )
    listen = _object(section.get("listen", {}), "distributor.listen", {"address"})
    host, port = _bind_address(listen.get("address", DEFAULT_DISTRIBUTOR_LISTEN), "distributor.listen.address")
    health_host, health_port = _bind_address(section.get("health_address", DEFAULT_DISTRIBUTOR_HEALTH), "distributor.health_address")
    cert = _optional_file(section["tls_cert_file"], "distributor.tls_cert_file")
    ca = _optional_file(section["client_ca_file"], "distributor.client_ca_file")
    assert cert is not None and ca is not None
    key = Path(_string(section["tls_key_file"], "distributor.tls_key_file"))
    _private_file(key, "distributor.tls_key_file")
    return DistributorSettings(host, port, cert, key, ca, health_host, health_port)


def _bind_address(value: Any, key: str) -> tuple[str, int]:
    """HOST:PORT with a port from 0 (any free port) to 65535."""
    host, sep, port_text = _string(value, key).rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not sep or not host or not port_text.isdigit() or int(port_text) > 65535:
        raise ConfigError(f"{key}: must be HOST:PORT with a port from 0 to 65535")
    return host, int(port_text)


def _private_file(path: Path, key: str) -> None:
    """A regular file with mode 0600 or 0400 (private keys, the DSN)."""
    try:
        info = path.stat()
    except OSError as error:
        raise ConfigError(f"{key}: cannot be read") from error
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError(f"{key}: must be a regular file")
    if stat.S_IMODE(info.st_mode) not in (0o600, 0o400):
        raise ConfigError(f"{key}: mode must be 0600 or 0400")
```

In `src/gateway_control/logs.py`, replace

```python
    "reason",
    "exit_status",
)
```

with

```python
    "reason",
    "exit_status",
    # C2 distributor
    "node_id",
    "serial",
    "peer",
    "snapshot_id",
    "generation",
    "epoch",
    "error_codes",
    "count",
    "port",
)
```

and replace

```python
            record[name] = value if isinstance(value, (bool, int, float)) else str(value)
```

with

```python
            if isinstance(value, (bool, int, float)):
                record[name] = value
            elif isinstance(value, (list, tuple)):
                record[name] = [str(item) for item in value]
            else:
                record[name] = str(value)
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_proto.py tests/test_logs.py tests/test_settings.py -q`
Expected: all pass (1 proto, 3 logs, the settings tests including 7 new ones).

Run: `.venv/bin/python -m pytest -q`
Expected: the whole C1 suite still passes.

- [ ] **Step 7: CI drift check for the Python code**

In `.github/workflows/control-plane.yml`, add to both `paths:` lists (after `"crates/**"`):

```yaml
      - "tools/proto-gen/**"
      - "contracts/proto/**"
```

and replace

```yaml
      - name: Tests (PostgreSQL 17, real gatewayd)
```

with

```yaml
      - name: Generated Python proto code is current
        working-directory: python/control-plane
        run: |
          scripts/gen_proto.sh .venv/bin/python
          git diff --exit-code -- src/gateway_control/proto
      - name: Tests (PostgreSQL 17, real gatewayd)
```

The hash-checked install step already installs `grpcio-tools` (the lock covers the `codegen` extra).

Run: `scripts/gen_proto.sh && git status --porcelain src/gateway_control/proto`
Expected: no output.

- [ ] **Step 8: Commit**

```bash
git add python/control-plane/pyproject.toml python/control-plane/requirements.lock python/control-plane/scripts/gen_proto.sh python/control-plane/src/gateway_control/proto python/control-plane/src/gateway_control/settings.py python/control-plane/src/gateway_control/logs.py python/control-plane/tests/test_proto.py python/control-plane/tests/test_logs.py python/control-plane/tests/test_settings.py .github/workflows/control-plane.yml
git commit -m "feat(control-plane): add gRPC dependencies, generated proto code and the distributor config

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Migration `0002_distribution.sql`

**Files:**
- Create: `src/gateway_control/migrations/0002_distribution.sql`
- Modify (tests): `tests/test_migrations.py` (expectations that hard-code the migration list; append new tests), `tests/test_cli.py` (two strings)

**Interfaces:**
- Consumes: C1 schema (`deployment_sets`, `revisions`, the `reject_change()` trigger function), migration runner.
- Produces: tables `set_epochs (set_id PK/FK, epoch bigint ≥ 1, updated_by, updated_at)`, `node_identities (node_id PK pattern-checked, set_id FK immutable, description ≤ 256, created_by, created_at, updated_by, updated_at)`, `node_status` (all columns of spec §8, `last_errors jsonb` array ≤ 200, `compatibility` in `unknown|compatible|incompatible`); triggers `deployment_sets_epoch` (AFTER INSERT → epoch 1), `set_epochs_increase` (UPDATE must raise the epoch, `check_violation`), `set_epochs_no_delete`/`set_epochs_no_truncate` (`restrict_violation`), `node_identities_set_immutable` (`check_violation`), `node_identities_registry` (`pg_notify('gateway_control_registry', node_id)` on INSERT and DELETE). `load_migrations()` returns versions `[1, 2]`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_migrations.py`, replace the `TABLES = {...}` line with:

```python
TABLES = {"deployment_sets", "drafts", "validations", "revisions", "audit_log", "outbox", "role_assignments", "schema_migrations",
          "set_epochs", "node_identities", "node_status"}
SHIPPED = [m.version for m in load_migrations()]  # [1, 2] since C2
NEXT = SHIPPED[-1] + 1  # a version after every shipped migration, for test-only migrations
```

Then make the remaining expectations follow the shipped list:

| Replace | With |
|---|---|
| `assert [(m.version, m.name) for m in migrations] == [(1, "initial")]` | `assert [(m.version, m.name) for m in migrations] == [(1, "initial"), (2, "distribution")]` |
| `assert [m.version for m in pending(conn, load_migrations())] == [1]` | `assert [m.version for m in pending(conn, load_migrations())] == SHIPPED` |
| `assert migrate(conn, load_migrations()) == [1]` | `assert migrate(conn, load_migrations()) == SHIPPED` |
| `assert recorded == [(1, "initial", load_migrations()[0].sha256)]` | `assert recorded == [(m.version, m.name, m.sha256) for m in load_migrations()]` |
| `assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations")] == [1]` | `assert [r[0] for r in conn.execute("SELECT version FROM schema_migrations")] == SHIPPED` |
| `assert sorted(results) == [[], [1]]` | `assert sorted(results) == [[], SHIPPED]` |
| every `Migration(2, ` (test-only migrations appended after the shipped ones) | `Migration(NEXT, ` |

If the merged file has further tests that compare against `[1]` for the shipped list (for example `assert migrate(_UnlockFails(conn), load_migrations()) == [1]`), change them to `SHIPPED` the same way.

Append to `tests/test_migrations.py`:

```python
# --- C2: 0002_distribution -----------------------------------------------------------------------


def test_0002_backfills_an_epoch_for_every_existing_set(empty_database: str) -> None:
    initial, distribution = load_migrations()
    with connect(empty_database) as conn:
        migrate(conn, [initial])
        conn.execute("INSERT INTO deployment_sets (name) VALUES ('payments')")
        assert migrate(conn, [initial, distribution]) == [2]
        assert conn.execute("SELECT s.name, e.epoch FROM set_epochs e JOIN deployment_sets s ON s.id = e.set_id").fetchall() == [("payments", 1)]


def test_a_new_set_gets_epoch_1_and_epochs_only_increase(database: str) -> None:
    with connect(database) as conn:
        set_id = _set(conn)
        assert conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,)).fetchone() == (1,)
        conn.execute("UPDATE set_epochs SET epoch = 3 WHERE set_id = %s", (set_id,))
        for statement in ("UPDATE set_epochs SET epoch = 3 WHERE set_id = %s", "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s"):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(statement, (set_id,))
        with pytest.raises(psycopg.errors.RestrictViolation):
            conn.execute("DELETE FROM set_epochs WHERE set_id = %s", (set_id,))


def test_node_identities_keep_their_set_and_notify_the_registry(database: str) -> None:
    with connect(database) as conn, connect(database) as listener:
        listener.execute("LISTEN gateway_control_registry")
        set_id, other = _set(conn), _set(conn)
        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (set_id,))
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE node_identities SET set_id = %s WHERE node_id = 'edge-1'", (other,))
        for bad in ("Edge-1", "-x", "x" * 64):
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES (%s, %s, 'a', 'a')", (bad, set_id))
        conn.execute("INSERT INTO node_status (node_id, connected) VALUES ('edge-1', true)")
        conn.execute("DELETE FROM node_identities WHERE node_id = 'edge-1'")
        assert conn.execute("SELECT count(*) FROM node_status").fetchone() == (0,)
        payloads = [n.payload for n in listener.notifies(timeout=2, stop_after=2)]
    assert payloads == ["edge-1", "edge-1"]
```

In `tests/test_cli.py`, replace `"pending migrations: 0001"` with `"pending migrations: 0001, 0002"` and `"applied migrations: 0001"` with `"applied migrations: 0001, 0002"`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_migrations.py tests/test_cli.py -q`
Expected: FAIL (`load_migrations()` returns only version 1, so `(2, "distribution")`, the three tables, the triggers and the CLI strings are missing).

- [ ] **Step 3: The migration**

Create `src/gateway_control/migrations/0002_distribution.sql`:

```sql
-- ZAAF Gracia control plane C2: distribution and node enrollment (C2 spec §8).
-- Adds tables only; no C1 table or column changes meaning. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

-- One epoch per deployment set, from 1. Only `POST .../fence` raises it; nothing lowers or deletes it.
CREATE TABLE set_epochs (
    set_id uuid PRIMARY KEY REFERENCES deployment_sets (id),
    epoch bigint NOT NULL CHECK (epoch >= 1),
    updated_by text NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO set_epochs (set_id, epoch) SELECT id, 1 FROM deployment_sets;

-- C1 code creates sets unchanged: the epoch row follows by trigger.
CREATE FUNCTION set_epochs_create() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO set_epochs (set_id, epoch) VALUES (NEW.id, 1);
    RETURN NEW;
END
$$;

CREATE TRIGGER deployment_sets_epoch AFTER INSERT ON deployment_sets
    FOR EACH ROW EXECUTE FUNCTION set_epochs_create();

CREATE FUNCTION set_epochs_only_increase() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.set_id <> OLD.set_id OR NEW.epoch <= OLD.epoch THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'set_epochs.epoch only increases';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER set_epochs_increase BEFORE UPDATE ON set_epochs
    FOR EACH ROW EXECUTE FUNCTION set_epochs_only_increase();
CREATE TRIGGER set_epochs_no_delete BEFORE DELETE ON set_epochs
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER set_epochs_no_truncate BEFORE TRUNCATE ON set_epochs
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- node id -> deployment set. A node is moved by DELETE then INSERT (and a node restart).
CREATE TABLE node_identities (
    node_id text PRIMARY KEY CHECK (node_id ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    description text NULL CHECK (description IS NULL OR char_length(description) <= 256),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX node_identities_set_node ON node_identities (set_id, node_id);

CREATE FUNCTION node_identities_keep_set() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.set_id <> OLD.set_id OR NEW.node_id <> OLD.node_id THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'node_identities.set_id is immutable';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER node_identities_set_immutable BEFORE UPDATE ON node_identities
    FOR EACH ROW EXECUTE FUNCTION node_identities_keep_set();

-- The distributor closes a deleted node's stream within 1 s (and re-checks every 60 s).
CREATE FUNCTION node_identities_notify() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('gateway_control_registry', CASE WHEN TG_OP = 'DELETE' THEN OLD.node_id ELSE NEW.node_id END);
    RETURN NULL;
END
$$;

CREATE TRIGGER node_identities_registry AFTER INSERT OR DELETE ON node_identities
    FOR EACH ROW EXECUTE FUNCTION node_identities_notify();

-- Per-node convergence, written only by the distributor.
CREATE TABLE node_status (
    node_id text PRIMARY KEY REFERENCES node_identities (node_id) ON DELETE CASCADE,
    connected boolean NOT NULL DEFAULT false,
    connected_at timestamptz NULL,
    disconnected_at timestamptz NULL,
    last_seen_at timestamptz NULL,
    runtime_version text NULL,
    capabilities text[] NOT NULL DEFAULT '{}',
    payload_formats text[] NOT NULL DEFAULT '{}',
    cert_serial text NULL,
    cert_not_after timestamptz NULL,
    reported_epoch bigint NULL,
    reported_generation bigint NULL,
    reported_sha256 bytea NULL,
    active_epoch bigint NULL,
    active_generation bigint NULL,
    active_sha256 bytea NULL,
    last_sent_epoch bigint NULL,
    last_sent_generation bigint NULL,
    last_sent_at timestamptz NULL,
    last_result text NULL CHECK (last_result IN ('ack', 'nack')),
    last_result_epoch bigint NULL,
    last_result_generation bigint NULL,
    last_result_at timestamptz NULL,
    last_errors jsonb NOT NULL DEFAULT '[]'
        CHECK (jsonb_typeof(last_errors) = 'array' AND jsonb_array_length(last_errors) <= 200),
    compatibility text NOT NULL DEFAULT 'unknown' CHECK (compatibility IN ('unknown', 'compatible', 'incompatible')),
    missing_capabilities text[] NOT NULL DEFAULT '{}'
);
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_migrations.py tests/test_cli.py -q`
Expected: all pass, including `test_0002_backfills_an_epoch_for_every_existing_set`, `test_a_new_set_gets_epoch_1_and_epochs_only_increase`, `test_node_identities_keep_their_set_and_notify_the_registry`.

Run: `grep -n "== \[1\]\|Migration(2," tests/test_migrations.py`
Expected: no output.

Run: `.venv/bin/python -m pytest -q`
Expected: the whole suite passes (the migrated template now includes 0002; C1 code is unchanged).

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/migrations/0002_distribution.sql python/control-plane/tests/test_migrations.py python/control-plane/tests/test_cli.py
git commit -m "feat(control-plane): add the distribution schema (epochs, node identities, node status)

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: Admin API — node registry, fence and the nodes view

**Files:**
- Create: `src/gateway_control/nodes.py`, `src/gateway_control/store/epochs.py`, `src/gateway_control/store/node_identities.py`, `src/gateway_control/store/node_status.py`
- Modify: `src/gateway_control/audit.py` (`DETAIL_KEYS`), `src/gateway_control/app.py` (router), `tests/conftest.py` (`register_node`)
- Test: `tests/test_nodes.py`

**Interfaces:**
- Consumes: C1 `audit.{AuditEntry, audited, write}`, `problems.{Problem, read_json}`, `rbac.{Caller, SetAccess, current_caller, forbidden, load_set, set_access}`, `services.get_services`, `store.{sets, revisions, outbox}` (`sets.lock`, `sets.get`, `sets.all_sets`, `revisions.latest`, `outbox.CHANNEL`), `store.pool.utc_iso`; conftest `client`, `token_for`, `create_set`, `put_draft`, `validate`, `publish`, `run_app`, `make_app`, `example_document`, `rows`, `execute`.
- Produces:
  - `gateway_control.store.epochs`: `async get(conn, set_id) -> int`, `async for_sets(conn, set_ids: list[UUID]) -> dict[UUID, int]`, `async fence(conn, set_id, actor) -> tuple[int, int]` (previous, new; caller holds the set lock).
  - `gateway_control.store.node_identities`: `@dataclass(frozen=True) NodeIdentity(node_id, set_id: UUID, description, created_by, created_at, updated_by, updated_at)`, `async get(conn, node_id)`, `async create(conn, node_id, set_id, description, actor)` (raises `UniqueViolation`), `async update(conn, node_id, description, actor)`, `async delete(conn, node_id) -> bool`, `async page(conn, set_ids, after, limit)`, `async sets_of(conn, node_ids: list[str]) -> dict[str, UUID]`.
  - `gateway_control.store.node_status`: `CONNECTED_WITHIN_SECONDS = 90`, `Revision = tuple[int | None, int | None, bytes | None]`; distributor writes `disconnect_all`, `accepted(conn, node_id, *, runtime_version, capabilities, payload_formats, cert_serial, cert_not_after, reported)`, `sent(conn, node_id, epoch, generation)`, `compatibility(conn, node_id, missing)`, `result(conn, node_id, *, ack, epoch, generation, errors, active)`, `closed(conn, node_id)`, `seen(conn, node_ids)`; reads `@dataclass(frozen=True) NodeRow(...)`, `async page(conn, set_id, after, limit) -> list[NodeRow]`, `async summary(conn, set_id, desired: Revision) -> dict[str, int]`.
  - `gateway_control.nodes`: `router`, `NODE_ID_PATTERN`, `DESCRIPTION_PATTERN`, `PAGE_DEFAULT = 100`, `PAGE_MAX = 500`, `CreateIdentityBody`, `UpdateIdentityBody`, `identity_json`, `node_json`; routes of spec §9.
  - `gateway_control.audit.DETAIL_KEYS` gains `node_id`, `epoch`, `previous_epoch`.
  - `tests/conftest.py`: `register_node(dsn, node_id, set_id, description=None)`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/conftest.py`:

```python


# --- C2: node identities, publishing without the API, the distributor --------------------------


def register_node(dsn: str, node_id: str, set_id: str, description: str | None = None) -> None:
    execute(
        dsn,
        "INSERT INTO node_identities (node_id, set_id, description, created_by, updated_by) VALUES (%s, %s, %s, 'test', 'test')",
        (node_id, set_id, description),
    )
```

Create `tests/test_nodes.py`:

```python
"""Node registry, fence and the nodes view (C2 spec §9)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from typing import Any

import httpx2
import psycopg
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, run_app, validate
from fastapi import FastAPI
from fastapi.testclient import TestClient

Headers = Callable[..., dict[str, str]]


def audit(database: str, action: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = %s ORDER BY id", (action,))


def register(client: TestClient, headers: dict[str, str], node_id: str, set_id: str, **body: Any) -> httpx2.Response:
    return client.post("/api/v1/node-identities", json={"node_id": node_id, "set_id": set_id, **body}, headers=headers)


@pytest.fixture
def admin(token_for: Headers) -> dict[str, str]:
    return token_for("root", "gc-admins")


@pytest.fixture
def payments(client: TestClient, admin: dict[str, str]) -> str:
    return create_set(client, admin, "payments")


# --- node identities -----------------------------------------------------------------------------


def test_a_set_admin_registers_reads_updates_and_deletes_a_node(
    client: TestClient, database: str, payments: str, token_for: Headers
) -> None:
    pam = token_for("pam", "pay-admins")
    created = register(client, pam, "edge-1", payments, description="rack 4")
    assert created.status_code == 201, created.text
    assert created.headers["Location"] == "/api/v1/node-identities/edge-1"
    body = created.json()
    assert {k: body[k] for k in ("node_id", "set_id", "description", "created_by")} == {
        "node_id": "edge-1", "set_id": payments, "description": "rack 4", "created_by": "pam",
    }
    assert client.get("/api/v1/node-identities/edge-1", headers=pam).json() == body
    updated = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": None}, headers=pam)
    assert (updated.status_code, updated.json()["description"], updated.json()["updated_by"]) == (200, None, "pam")
    assert client.delete("/api/v1/node-identities/edge-1", headers=pam).status_code == 204
    missing = client.get("/api/v1/node-identities/edge-1", headers=pam)
    assert (missing.status_code, missing.json()["code"]) == (404, "node_identity_not_found")
    for action in ("node_identity.create", "node_identity.update", "node_identity.delete"):
        assert audit(database, action) == [("pam", "admin", "ok", {"node_id": "edge-1"})]


def test_only_admins_of_the_set_manage_its_nodes(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    orders = create_set(client, admin, "orders")
    for headers in (token_for("pub", "gc-publishers"), token_for("pv", "pay-viewers"), token_for("pam", "pay-admins")):
        response = register(client, headers, "edge-1", orders)
        assert (response.status_code, response.json()["required_role"]) == (403, "admin")
    assert [r[2] for r in audit(database, "node_identity.create")] == ["denied"] * 3
    assert register(client, admin, "edge-1", orders).status_code == 201
    pam = token_for("pam", "pay-admins")
    assert client.get("/api/v1/node-identities/edge-1", headers=pam).status_code == 403
    assert client.delete("/api/v1/node-identities/edge-1", headers=pam).status_code == 403
    assert audit(database, "node_identity.delete")[-1][2] == "denied"


def test_duplicates_unknown_sets_invalid_ids_and_set_changes_are_refused(
    client: TestClient, database: str, payments: str, admin: dict[str, str]
) -> None:
    assert register(client, admin, "edge-1", payments).status_code == 201
    duplicate = register(client, admin, "edge-1", payments)
    assert (duplicate.status_code, duplicate.json()["code"]) == (409, "node_identity_exists")
    unknown = register(client, admin, "edge-2", "00000000-0000-4000-8000-000000000000")
    assert (unknown.status_code, unknown.json()["code"]) == (404, "deployment_set_not_found")
    for bad in ("Edge", "-edge", "e" * 64, "edge_1"):
        invalid = register(client, admin, bad, payments)
        assert (invalid.status_code, invalid.json()["code"], invalid.json()["errors"][0]["pointer"]) == (422, "request_invalid", "/node_id")
    assert client.get("/api/v1/node-identities/Edge", headers=admin).status_code == 422
    long = register(client, admin, "edge-3", payments, description="x" * 257)
    assert (long.status_code, long.json()["errors"][0]["pointer"]) == (422, "/description")
    orders = create_set(client, admin, "orders")
    moved = client.put("/api/v1/node-identities/edge-1", json={"set_id": orders, "description": "x"}, headers=admin)
    assert (moved.status_code, moved.json()["code"]) == (409, "node_identity_set_immutable")
    assert audit(database, "node_identity.update")[-1][2:] == ("conflict", {"node_id": "edge-1", "problem_code": "node_identity_set_immutable"})
    assert rows(database, "SELECT set_id::text FROM node_identities") == [(payments,)]


def test_the_description_never_reaches_the_audit_log(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    register(client, admin, "edge-1", payments, description="secret-description-marker")
    assert "secret-description-marker" not in str(rows(database, "SELECT details FROM audit_log"))


def test_listing_pages_by_node_id_and_shows_only_admin_sets(client: TestClient, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    orders = create_set(client, admin, "orders")
    for node_id in ("edge-3", "edge-1", "edge-2"):
        register(client, admin, node_id, payments)
    register(client, admin, "other-1", orders)
    first = client.get("/api/v1/node-identities", params={"limit": 2}, headers=admin).json()
    assert [i["node_id"] for i in first["items"]] == ["edge-1", "edge-2"]
    second = client.get("/api/v1/node-identities", params={"limit": 2, "after": first["next_after"]}, headers=admin).json()
    assert ([i["node_id"] for i in second["items"]], second["next_after"]) == (["edge-3", "other-1"], "other-1")
    pam = token_for("pam", "pay-admins")
    assert [i["node_id"] for i in client.get("/api/v1/node-identities", headers=pam).json()["items"]] == ["edge-1", "edge-2", "edge-3"]
    assert client.get("/api/v1/node-identities", params={"set_id": orders}, headers=pam).status_code == 403
    assert client.get("/api/v1/node-identities", headers=token_for("v", "gc-viewers")).status_code == 403
    assert client.get("/api/v1/node-identities", params={"limit": 501}, headers=admin).status_code == 422


# --- fence ---------------------------------------------------------------------------------------


def test_fence_raises_the_epoch_past_every_reported_one(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    fence = lambda headers: client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=headers)  # noqa: E731
    denied = fence(token_for("pub", "gc-publishers"))
    assert (denied.status_code, denied.json()["required_role"]) == (403, "admin")
    first = fence(admin)
    assert (first.status_code, first.json()) == (200, {"set_id": payments, "epoch": 2, "previous_epoch": 1})
    register_node(database, "edge-1", payments)
    execute(database, "INSERT INTO node_status (node_id, reported_epoch) VALUES ('edge-1', 7)")
    assert fence(admin).json() == {"set_id": payments, "epoch": 8, "previous_epoch": 2}
    assert [(r[2], r[3]) for r in audit(database, "deployment_set.fence")] == [
        ("denied", {"problem_code": "forbidden"}),
        ("ok", {"epoch": 2, "previous_epoch": 1}),
        ("ok", {"epoch": 8, "previous_epoch": 2}),
    ]


def test_fence_waits_for_the_set_lock_and_gives_set_busy(client: TestClient, database: str, payments: str, admin: dict[str, str]) -> None:
    locked, release = threading.Event(), threading.Event()

    def hold() -> None:
        with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
            conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR UPDATE", (payments,))
            locked.set()
            release.wait(30)

    holder = threading.Thread(target=hold)
    holder.start()
    locked.wait(10)
    try:
        busy = client.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin)
    finally:
        release.set()
        holder.join()
    assert (busy.status_code, busy.json()["code"], busy.headers["Retry-After"]) == (503, "set_busy", "1")
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(1,)]


def test_fence_and_publish_serialise_on_the_set(
    make_app: Callable[..., FastAPI], client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    publisher = token_for("pub", "gc-publishers", "gc-editors")
    assert put_draft(client, publisher, payments, example_document(), 0).status_code == 200
    assert validate(client, publisher, payments).status_code == 200

    async def both(http: httpx2.AsyncClient) -> list[int]:
        responses = await asyncio.gather(
            http.post(f"/api/v1/deployment-sets/{payments}/publish", json={"draft_version": 1}, headers={**publisher, "If-Match": '"0"'}),
            http.post(f"/api/v1/deployment-sets/{payments}/fence", headers=admin),
        )
        return [r.status_code for r in responses]

    assert asyncio.run(run_app(make_app(), both)) == [201, 200]
    assert rows(database, "SELECT epoch FROM set_epochs WHERE set_id = %s", (payments,)) == [(2,)]
    assert publish(client, publisher, payments, 1, 1).status_code == 409  # no_changes: the revision exists


# --- the nodes view ------------------------------------------------------------------------------


def test_nodes_before_any_publish_and_for_a_node_that_never_connected(client: TestClient, database: str, payments: str, token_for: Headers) -> None:
    register_node(database, "edge-1", payments, "rack 4")
    body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("v", "pay-viewers")).json()
    assert body["desired"] == {"set_id": payments, "epoch": 1, "generation": 0, "content_sha256": None}
    assert body["summary"] == {"registered": 1, "connected": 0, "converged": 0, "nacked": 0}
    [item] = body["items"]
    assert {k: item[k] for k in ("node_id", "description", "connected", "active", "converged", "last_result", "compatibility")} == {
        "node_id": "edge-1", "description": "rack 4", "connected": False, "active": None, "converged": False,
        "last_result": None, "compatibility": "unknown",
    }
    assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("n")).status_code == 403


def test_nodes_show_convergence_results_and_the_90_second_connected_rule(
    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
) -> None:
    editor = token_for("ed", "gc-publishers", "gc-editors")
    put_draft(client, editor, payments, example_document(), 0)
    validate(client, editor, payments)
    revision = publish(client, editor, payments, 0, 1).json()
    sha = bytes.fromhex(revision["content_sha256"])
    for node_id in ("edge-1", "edge-2", "edge-3"):
        register_node(database, node_id, payments)
    execute(
        database,
        """INSERT INTO node_status (node_id, connected, last_seen_at, active_epoch, active_generation, active_sha256,
                                    last_result, last_result_epoch, last_result_generation, last_result_at, cert_serial)
           VALUES ('edge-1', true, now(), 1, 1, %s, 'ack', 1, 1, now(), 'ab12'),
                  ('edge-2', true, now() - interval '100 seconds', NULL, NULL, NULL, 'nack', 1, 1, now(), NULL)""",
        (sha,),
    )
    execute(database, """UPDATE node_status SET last_errors = '[{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "m"}]' WHERE node_id = 'edge-2'""")
    body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"limit": 2}, headers=admin).json()
    assert body["summary"] == {"registered": 3, "connected": 1, "converged": 1, "nacked": 1}
    one, two = body["items"]
    assert (one["connected"], one["converged"], one["active"], one["certificate"]["serial"]) == (
        True, True, {"epoch": 1, "generation": 1, "content_sha256": sha.hex()}, "ab12",
    )
    assert (two["connected"], two["converged"], two["last_result"]["status"]) == (False, False, "nack")
    assert two["last_result"]["errors"][0]["code"] == "RESTART_REQUIRED"
    assert body["next_after"] == "edge-2"
    rest = client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"after": "edge-2"}, headers=admin).json()
    assert ([i["node_id"] for i in rest["items"]], rest["next_after"]) == (["edge-3"], None)
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_nodes.py -q`
Expected: FAIL — every route answers 404 `not_found` (no router yet).

- [ ] **Step 3: The stores**

Create `src/gateway_control/store/epochs.py`:

```python
"""`set_epochs` (C2 spec §6, §8): one epoch per deployment set, from 1, raised only by `fence`."""

from __future__ import annotations

from uuid import UUID

from gateway_control.store.pool import Connection


async def get(conn: Connection, set_id: UUID) -> int:
    cursor = await conn.execute("SELECT epoch FROM set_epochs WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None, "every set has an epoch row (0002 trigger)"
    return int(row["epoch"])


async def for_sets(conn: Connection, set_ids: list[UUID]) -> dict[UUID, int]:
    cursor = await conn.execute("SELECT set_id, epoch FROM set_epochs WHERE set_id = ANY(%s)", (set_ids,))
    return {row["set_id"]: int(row["epoch"]) for row in await cursor.fetchall()}


async def fence(conn: Connection, set_id: UUID, actor: str) -> tuple[int, int]:
    """Raises the epoch to max(current, highest epoch a node of the set reported in Hello) + 1.
    Call inside a transaction that holds the set lock. Returns (previous, new)."""
    previous = await get(conn, set_id)
    cursor = await conn.execute(
        """SELECT coalesce(max(s.reported_epoch), 0) AS reported
           FROM node_status s JOIN node_identities n ON n.node_id = s.node_id
           WHERE n.set_id = %s""",
        (set_id,),
    )
    row = await cursor.fetchone()
    assert row is not None
    epoch = max(previous, int(row["reported"])) + 1
    await conn.execute(
        "UPDATE set_epochs SET epoch = %s, updated_by = %s, updated_at = now() WHERE set_id = %s",
        (epoch, actor, set_id),
    )
    return previous, epoch
```

Create `src/gateway_control/store/node_identities.py`:

```python
"""`node_identities` (C2 spec §8): node id -> deployment set, managed through the Admin API.
INSERT and DELETE notify `gateway_control_registry` (trigger), so the distributor reacts at once."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class NodeIdentity:
    node_id: str
    set_id: UUID
    description: str | None
    created_by: str
    created_at: datetime
    updated_by: str
    updated_at: datetime


_COLUMNS = "node_id, set_id, description, created_by, created_at, updated_by, updated_at"


async def get(conn: Connection, node_id: str) -> NodeIdentity | None:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM node_identities WHERE node_id = %s", (node_id,))
    row = await cursor.fetchone()
    return NodeIdentity(**row) if row else None


async def create(conn: Connection, node_id: str, set_id: UUID, description: str | None, actor: str) -> NodeIdentity:
    """Raises psycopg.errors.UniqueViolation when the node id is registered."""
    cursor = await conn.execute(
        f"""INSERT INTO node_identities (node_id, set_id, description, created_by, updated_by)
            VALUES (%s, %s, %s, %s, %s) RETURNING {_COLUMNS}""",
        (node_id, set_id, description, actor, actor),
    )
    row = await cursor.fetchone()
    assert row is not None
    return NodeIdentity(**row)


async def update(conn: Connection, node_id: str, description: str | None, actor: str) -> NodeIdentity | None:
    cursor = await conn.execute(
        f"""UPDATE node_identities SET description = %s, updated_by = %s, updated_at = now()
            WHERE node_id = %s RETURNING {_COLUMNS}""",
        (description, actor, node_id),
    )
    row = await cursor.fetchone()
    return NodeIdentity(**row) if row else None


async def delete(conn: Connection, node_id: str) -> bool:
    cursor = await conn.execute("DELETE FROM node_identities WHERE node_id = %s", (node_id,))
    return cursor.rowcount == 1


async def page(conn: Connection, set_ids: list[UUID], after: str | None, limit: int) -> list[NodeIdentity]:
    """Ordered by node id, only nodes of `set_ids`, starting after `after`."""
    cursor = await conn.execute(
        f"""SELECT {_COLUMNS} FROM node_identities
            WHERE set_id = ANY(%s) AND (%s::text IS NULL OR node_id > %s)
            ORDER BY node_id LIMIT %s""",
        (set_ids, after, after, limit),
    )
    return [NodeIdentity(**row) for row in await cursor.fetchall()]


async def sets_of(conn: Connection, node_ids: list[str]) -> dict[str, UUID]:
    """The registered set of each node id (missing ids are not registered)."""
    cursor = await conn.execute("SELECT node_id, set_id FROM node_identities WHERE node_id = ANY(%s)", (node_ids,))
    return {row["node_id"]: row["set_id"] for row in await cursor.fetchall()}
```

Create `src/gateway_control/store/node_status.py`:

```python
"""`node_status` (C2 spec §7.4, §8): per-node convergence. Written only by the distributor; read by
`GET /api/v1/deployment-sets/{id}/nodes`."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from gateway_control.store.pool import Connection

# `connected` in the API needs a heartbeat seen within this many seconds (spec §9).
CONNECTED_WITHIN_SECONDS = 90

Revision = tuple[int | None, int | None, bytes | None]
"""(epoch, generation, payload sha256) as a node reported it; all None when unset."""


# --- distributor writes --------------------------------------------------------------------------


async def disconnect_all(conn: Connection) -> None:
    """At distributor startup: no stream survives a restart."""
    await conn.execute("UPDATE node_status SET connected = false, disconnected_at = now() WHERE connected")


async def accepted(
    conn: Connection,
    node_id: str,
    *,
    runtime_version: str,
    capabilities: list[str],
    payload_formats: list[str],
    cert_serial: str,
    cert_not_after: datetime,
    reported: Revision,
) -> None:
    await conn.execute(
        """INSERT INTO node_status (node_id, connected, connected_at, last_seen_at, runtime_version, capabilities,
                                    payload_formats, cert_serial, cert_not_after, reported_epoch, reported_generation,
                                    reported_sha256)
           VALUES (%s, true, now(), now(), %s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (node_id) DO UPDATE SET
               connected = true, connected_at = now(), last_seen_at = now(),
               runtime_version = EXCLUDED.runtime_version, capabilities = EXCLUDED.capabilities,
               payload_formats = EXCLUDED.payload_formats, cert_serial = EXCLUDED.cert_serial,
               cert_not_after = EXCLUDED.cert_not_after, reported_epoch = EXCLUDED.reported_epoch,
               reported_generation = EXCLUDED.reported_generation, reported_sha256 = EXCLUDED.reported_sha256""",
        (node_id, runtime_version, capabilities, payload_formats, cert_serial, cert_not_after, *reported),
    )


async def sent(conn: Connection, node_id: str, epoch: int, generation: int) -> None:
    await conn.execute(
        """UPDATE node_status SET last_sent_epoch = %s, last_sent_generation = %s, last_sent_at = now()
           WHERE node_id = %s""",
        (epoch, generation, node_id),
    )


async def compatibility(conn: Connection, node_id: str, missing: list[str]) -> None:
    await conn.execute(
        "UPDATE node_status SET compatibility = %s, missing_capabilities = %s WHERE node_id = %s",
        ("incompatible" if missing else "compatible", missing, node_id),
    )


async def result(
    conn: Connection,
    node_id: str,
    *,
    ack: bool,
    epoch: int,
    generation: int,
    errors: list[dict[str, str]],
    active: Revision,
) -> None:
    await conn.execute(
        """UPDATE node_status SET last_result = %s, last_result_epoch = %s, last_result_generation = %s,
               last_result_at = now(), last_errors = %s, active_epoch = %s, active_generation = %s,
               active_sha256 = %s
           WHERE node_id = %s""",
        ("ack" if ack else "nack", epoch, generation, Jsonb(errors), *active, node_id),
    )


async def closed(conn: Connection, node_id: str) -> None:
    await conn.execute(
        "UPDATE node_status SET connected = false, disconnected_at = now() WHERE node_id = %s", (node_id,)
    )


async def seen(conn: Connection, node_ids: list[str]) -> None:
    """One statement for every open stream that received a message since the last flush."""
    await conn.execute("UPDATE node_status SET last_seen_at = now() WHERE node_id = ANY(%s)", (node_ids,))


# --- API reads -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class NodeRow:
    node_id: str
    description: str | None
    connected: bool
    connected_at: datetime | None
    last_seen_at: datetime | None
    runtime_version: str | None
    capabilities: list[str]
    compatibility: str
    missing_capabilities: list[str]
    cert_serial: str | None
    cert_not_after: datetime | None
    active_epoch: int | None
    active_generation: int | None
    active_sha256: bytes | None
    last_result: str | None
    last_result_epoch: int | None
    last_result_generation: int | None
    last_result_at: datetime | None
    last_errors: list[dict[str, Any]]


_ROWS = f"""
SELECT n.node_id, n.description,
       coalesce(s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds', false) AS connected,
       s.connected_at, s.last_seen_at, s.runtime_version, coalesce(s.capabilities, '{{}}') AS capabilities,
       coalesce(s.compatibility, 'unknown') AS compatibility,
       coalesce(s.missing_capabilities, '{{}}') AS missing_capabilities, s.cert_serial, s.cert_not_after,
       s.active_epoch, s.active_generation, s.active_sha256, s.last_result, s.last_result_epoch,
       s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors
FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
"""


async def page(conn: Connection, set_id: UUID, after: str | None, limit: int) -> list[NodeRow]:
    cursor = await conn.execute(
        _ROWS + " WHERE n.set_id = %s AND (%s::text IS NULL OR n.node_id > %s) ORDER BY n.node_id LIMIT %s",
        (set_id, after, after, limit),
    )
    return [NodeRow(**row) for row in await cursor.fetchall()]


async def summary(conn: Connection, set_id: UUID, desired: Revision) -> dict[str, int]:
    """Counts over every registered node of the set: registered, connected, converged (active equals
    `desired`), nacked (last result was a NACK)."""
    epoch, generation, sha = desired
    cursor = await conn.execute(
        f"""SELECT count(*) AS registered,
                   count(*) FILTER (WHERE s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds') AS connected,
                   count(*) FILTER (WHERE s.active_epoch = %s AND s.active_generation = %s AND s.active_sha256 = %s) AS converged,
                   count(*) FILTER (WHERE s.last_result = 'nack') AS nacked
            FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
            WHERE n.set_id = %s""",
        (epoch, generation, sha, set_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return {key: int(row[key]) for key in ("registered", "connected", "converged", "nacked")}
```

- [ ] **Step 4: The routes**

Create `src/gateway_control/nodes.py`:

```python
"""Node registry, fencing and the nodes view (C2 spec §9).

`/node-identities` maps a node id (the certificate's `zaaf://node/<id>` SAN) to a deployment set;
only admins of that set manage it, and every change is audited. `POST .../fence` raises a set's
epoch so restored history wins over what nodes run. `GET .../nodes` shows per-node convergence.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from gateway_control.audit import AuditEntry, audited, write
from gateway_control.problems import Problem, read_json
from gateway_control.rbac import Caller, SetAccess, current_caller, forbidden, load_set, set_access
from gateway_control.services import get_services
from gateway_control.store import epochs as epochs_store
from gateway_control.store import node_identities as identities_store
from gateway_control.store import node_status as status_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import sets as sets_store
from gateway_control.store.pool import utc_iso

NODE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
# Free text: no control characters.
DESCRIPTION_PATTERN = r"^[^\x00-\x1f\x7f]*$"
PAGE_DEFAULT = 100
PAGE_MAX = 500

router = APIRouter(prefix="/api/v1")


class CreateIdentityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: str = Field(pattern=NODE_ID_PATTERN)
    set_id: UUID
    description: str | None = Field(None, max_length=256, pattern=DESCRIPTION_PATTERN)


class UpdateIdentityBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    set_id: UUID
    description: str | None = Field(max_length=256, pattern=DESCRIPTION_PATTERN)


def identity_json(identity: identities_store.NodeIdentity) -> dict[str, Any]:
    return {
        "node_id": identity.node_id,
        "set_id": str(identity.set_id),
        "description": identity.description,
        "created_by": identity.created_by,
        "created_at": utc_iso(identity.created_at),
        "updated_by": identity.updated_by,
        "updated_at": utc_iso(identity.updated_at),
    }


def not_found() -> Problem:
    return Problem(404, "node_identity_not_found", "Node identity not found.")


async def _identity_and_role(request: Request, caller: Caller, node_id: str) -> tuple[identities_store.NodeIdentity, str | None]:
    """The registration (404 when unknown) and the caller's role on its set."""
    async with get_services(request).db.connection() as conn, conn.transaction():
        identity = await identities_store.get(conn, node_id)
        if identity is None:
            raise not_found()
        deployment_set = await sets_store.get(conn, identity.set_id)
    assert deployment_set is not None
    request.state.set_id = str(identity.set_id)
    return identity, caller.role_on(deployment_set)


@router.get("/node-identities")
async def list_identities(
    request: Request,
    caller: Caller = Depends(current_caller),
    set_id: UUID | None = None,
    after: str | None = Query(None, pattern=NODE_ID_PATTERN),
    limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        every_set = await sets_store.all_sets(conn)
        if set_id is not None:
            target = next((s for s in every_set if s.id == set_id), None)
            if target is None:
                raise Problem(404, "deployment_set_not_found", "Deployment set not found.")
            if caller.role_on(target) != "admin":
                raise forbidden("admin")
            visible = [set_id]
        else:
            visible = [s.id for s in every_set if caller.role_on(s) == "admin"]
            if not visible:
                raise forbidden("admin")
        rows = await identities_store.page(conn, visible, after, limit)
    return {"items": [identity_json(r) for r in rows], "next_after": rows[-1].node_id if len(rows) == limit else None}


@router.post("/node-identities", status_code=201)
async def create_identity(request: Request, caller: Caller = Depends(current_caller)) -> JSONResponse:
    services = get_services(request)
    body = await read_json(request, CreateIdentityBody)
    deployment_set = await load_set(request, body.set_id)
    role = caller.role_on(deployment_set)
    entry = AuditEntry(caller.subject, role, "node_identity.create", deployment_set.id, request.state.request_id, {"node_id": body.node_id})
    async with audited(services.db, entry):
        if role != "admin":
            raise forbidden("admin")
        try:
            async with services.db.connection() as conn, conn.transaction():
                created = await identities_store.create(conn, body.node_id, body.set_id, body.description, caller.subject)
                await write(conn, entry, "ok")
        except psycopg.errors.UniqueViolation:
            raise Problem(409, "node_identity_exists", "This node id is already registered.") from None
    location = f"/api/v1/node-identities/{created.node_id}"
    return JSONResponse(identity_json(created), status_code=201, headers={"Location": location})


@router.get("/node-identities/{node_id}")
async def get_identity(
    request: Request, node_id: str = Path(pattern=NODE_ID_PATTERN), caller: Caller = Depends(current_caller)
) -> dict[str, Any]:
    identity, role = await _identity_and_role(request, caller, node_id)
    if role != "admin":
        raise forbidden("admin")
    return identity_json(identity)


@router.put("/node-identities/{node_id}")
async def update_identity(
    request: Request, node_id: str = Path(pattern=NODE_ID_PATTERN), caller: Caller = Depends(current_caller)
) -> dict[str, Any]:
    services = get_services(request)
    body = await read_json(request, UpdateIdentityBody)
    identity, role = await _identity_and_role(request, caller, node_id)
    entry = AuditEntry(caller.subject, role, "node_identity.update", identity.set_id, request.state.request_id, {"node_id": node_id})
    async with audited(services.db, entry):
        if role != "admin":
            raise forbidden("admin")
        if body.set_id != identity.set_id:
            raise Problem(409, "node_identity_set_immutable", "A node's set cannot change; delete and register it again.")
        async with services.db.connection() as conn, conn.transaction():
            updated = await identities_store.update(conn, node_id, body.description, caller.subject)
            if updated is None:
                raise not_found()
            await write(conn, entry, "ok")
    return identity_json(updated)


@router.delete("/node-identities/{node_id}", status_code=204)
async def delete_identity(
    request: Request, node_id: str = Path(pattern=NODE_ID_PATTERN), caller: Caller = Depends(current_caller)
) -> Response:
    services = get_services(request)
    identity, role = await _identity_and_role(request, caller, node_id)
    entry = AuditEntry(caller.subject, role, "node_identity.delete", identity.set_id, request.state.request_id, {"node_id": node_id})
    async with audited(services.db, entry):
        if role != "admin":
            raise forbidden("admin")
        async with services.db.connection() as conn, conn.transaction():
            if not await identities_store.delete(conn, node_id):
                raise not_found()
            await write(conn, entry, "ok")
    return Response(status_code=204)


@router.post("/deployment-sets/{set_id}/fence")
async def fence(request: Request, access: SetAccess = Depends(set_access("admin", "deployment_set.fence"))) -> dict[str, Any]:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "deployment_set.fence")
    async with audited(services.db, entry):
        async with services.db.connection() as conn, conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            try:
                await sets_store.lock(conn, set_id)
            except psycopg.errors.LockNotAvailable:
                raise Problem(503, "set_busy", "A publish or fence holds this deployment set.", headers={"Retry-After": "1"}) from None
            previous, epoch = await epochs_store.fence(conn, set_id, access.caller.subject)
            entry.details.update(epoch=epoch, previous_epoch=previous)
            await write(conn, entry, "ok")
            await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(set_id)))
    return {"set_id": str(set_id), "epoch": epoch, "previous_epoch": previous}


def _revision_json(epoch: int | None, generation: int | None, sha: bytes | None) -> dict[str, Any] | None:
    if epoch is None or generation is None or sha is None:
        return None
    return {"epoch": epoch, "generation": generation, "content_sha256": sha.hex()}


def node_json(row: status_store.NodeRow, desired: dict[str, Any]) -> dict[str, Any]:
    active = _revision_json(row.active_epoch, row.active_generation, row.active_sha256)
    converged = active is not None and active == {k: desired[k] for k in ("epoch", "generation", "content_sha256")}
    last_result = None
    if row.last_result is not None:
        last_result = {
            "status": row.last_result,
            "epoch": row.last_result_epoch,
            "generation": row.last_result_generation,
            "at": utc_iso(row.last_result_at) if row.last_result_at else None,
            "errors": row.last_errors,
        }
    return {
        "node_id": row.node_id,
        "description": row.description,
        "connected": row.connected,
        "connected_at": utc_iso(row.connected_at) if row.connected_at else None,
        "last_seen_at": utc_iso(row.last_seen_at) if row.last_seen_at else None,
        "runtime_version": row.runtime_version,
        "capabilities": row.capabilities,
        "compatibility": row.compatibility,
        "missing_capabilities": row.missing_capabilities,
        "certificate": {"serial": row.cert_serial, "not_after": utc_iso(row.cert_not_after) if row.cert_not_after else None},
        "active": active,
        "converged": converged,
        "last_result": last_result,
    }


@router.get("/deployment-sets/{set_id}/nodes")
async def list_nodes(
    request: Request,
    access: SetAccess = Depends(set_access("viewer")),
    after: str | None = Query(None, pattern=NODE_ID_PATTERN),
    limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
) -> dict[str, Any]:
    set_id = access.deployment_set.id
    async with get_services(request).db.connection() as conn, conn.transaction():
        epoch = await epochs_store.get(conn, set_id)
        latest = await revisions_store.latest(conn, set_id)
        sha = latest.content_sha256 if latest else None
        desired = {
            "set_id": str(set_id),
            "epoch": epoch,
            "generation": latest.generation if latest else 0,
            "content_sha256": sha.hex() if sha else None,
        }
        summary = await status_store.summary(conn, set_id, (epoch, desired["generation"], sha))
        rows = await status_store.page(conn, set_id, after, limit)
    return {
        "desired": desired,
        "summary": summary,
        "items": [node_json(row, desired) for row in rows],
        "next_after": rows[-1].node_id if len(rows) == limit else None,
    }
```

In `src/gateway_control/audit.py`, replace

```python
        "role",
        "previous_role",
    }
)
```

with

```python
        "role",
        "previous_role",
        # C2
        "node_id",
        "epoch",
        "previous_epoch",
    }
)
```

In `src/gateway_control/app.py`, replace `from gateway_control import publish, rbac, validate` with `from gateway_control import nodes, publish, rbac, validate`, and in `create_app` replace

```python
    app.include_router(validate.router)
```

with

```python
    app.include_router(validate.router)
    app.include_router(nodes.router)
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_nodes.py -q`
Expected: `10 passed` (the `set_busy` case waits for the 5 s lock timeout).

Run: `.venv/bin/python -m pytest -q`
Expected: the whole suite passes.

- [ ] **Step 6: Commit**

```bash
git add python/control-plane/src/gateway_control/nodes.py python/control-plane/src/gateway_control/store/epochs.py python/control-plane/src/gateway_control/store/node_identities.py python/control-plane/src/gateway_control/store/node_status.py python/control-plane/src/gateway_control/audit.py python/control-plane/src/gateway_control/app.py python/control-plane/tests/conftest.py python/control-plane/tests/test_nodes.py
git commit -m "feat(control-plane): add the node registry, fence and the nodes view

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 10: Distributor data path — identity, capabilities, snapshots and the outbox consumer

**Files:**
- Create: `src/gateway_control/distributor/__init__.py`, `src/gateway_control/distributor/identity.py`, `src/gateway_control/distributor/capabilities.py`, `src/gateway_control/distributor/snapshots.py`, `src/gateway_control/distributor/outbox_consumer.py`
- Modify: `src/gateway_control/store/outbox.py` (`claim` gains `after`), `tests/pki.py` (`issue_client`), `tests/conftest.py` (`publish_document`)
- Test: `tests/test_outbox_consumer.py`

**Interfaces:**
- Consumes: C1 `store.outbox.{CHANNEL, OutboxItem, claim, mark_delivered}`, `store.pool.Database`, `logs.log`; `store.epochs.for_sets` (Task 9); `control_pb2` (Task 7); `store.drafts.canonical_bytes` (C1).
- Produces:
  - `gateway_control.distributor`: `PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"`.
  - `distributor.identity`: `NODE_URI_PREFIX`, `NODE_ID_RE`, `class IdentityInvalid(Exception)`, `@dataclass(frozen=True) PeerIdentity(node_id: str, serial: str, not_after: datetime)`, `peer_identity(auth_context: Mapping[str, Sequence[bytes]]) -> PeerIdentity`.
  - `distributor.capabilities`: `ALWAYS = ("routing", "managed")`, `NAMES` (every name it can require), `required_capabilities(document) -> list[str]`.
  - `distributor.snapshots`: `class DigestMismatch(Exception)` (`.set_id`, `.generation`), `@dataclass(frozen=True) SetSnapshot(set_id: UUID, epoch: int, generation: int, sha256: bytes, document: bytes, required: tuple[str, ...])` with `snapshot_id`, `with_epoch(epoch)`, `message() -> pb.ControlMessage`; `async load_current(conn, set_id) -> SetSnapshot | None`.
  - `distributor.outbox_consumer`: `POLL_SECONDS = 5.0`, `CLAIM_LIMIT = 100`, `REGISTRY_CHANNEL = "gateway_control_registry"`, `class OutboxConsumer(db, dsn, publish: Callable[[SetSnapshot], None], *, on_registry: Callable[[str], None] = ..., listen: bool = True)` with `cache: dict[UUID, SetSnapshot]`, `listening: bool`, `wake()`, `async snapshot_for(set_id) -> SetSnapshot | None`, `async run_pass()`, `async run(stop: asyncio.Event)`.
  - `store.outbox.claim(conn, limit, *, after: int = 0)`.
  - `tests/pki.py`: `TestCa.issue_client(label, uris, *, not_before=None, not_after=None) -> Issued` (client EKU, key mode 0600).
  - `tests/conftest.py`: `publish_document(dsn, set_id, document) -> int` (what C1's publish commits, without the API).

- [ ] **Step 1: Write the failing tests**

In `tests/pki.py`, insert above `    def other_key(self, label: str) -> Path:`:

```python
    def issue_client(
        self,
        label: str,
        uris: list[str],
        *,
        not_before: dt.datetime | None = None,
        not_after: dt.datetime | None = None,
    ) -> Issued:
        """A client certificate whose SANs are `uris` (node identities use
        `zaaf://node/<id>`), valid from `not_before` (default: 5 minutes ago)
        to `not_after` (default: in one day). The key file has mode 0600."""
        key = _key()
        now = dt.datetime.now(dt.timezone.utc)
        sans: list[x509.GeneralName] = [x509.UniformResourceIdentifier(uri) for uri in uris]
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(label))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before or now - dt.timedelta(minutes=5))
            .not_valid_after(not_after or now + dt.timedelta(days=1))
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
        )
        if sans:
            builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
        cert = builder.sign(self.key, hashes.SHA256())
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        issued.key_file.write_bytes(_key_pem(key))
        issued.key_file.chmod(0o600)
        return issued
```

In `tests/conftest.py`, add `import hashlib` to the standard-library imports, then append below `register_node`:

```python
def publish_document(dsn: str, set_id: str, document: dict[str, Any]) -> int:
    """What C1's publish commits for `document` (revision, outbox row, NOTIFY), without the API and
    without `gatewayd check`, so distributor tests can publish anything. Returns the generation."""
    from gateway_control.store.drafts import canonical_bytes

    data = canonical_bytes(document)
    with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
        conn.execute("SELECT id FROM deployment_sets WHERE id = %s FOR UPDATE", (set_id,))
        row = conn.execute("SELECT coalesce(max(generation), 0) + 1 FROM revisions WHERE set_id = %s", (set_id,)).fetchone()
        assert row is not None
        generation = int(row[0])
        conn.execute(
            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
               VALUES (%s, %s, %s, %s, 'test', 0)""",
            (set_id, generation, hashlib.sha256(data).digest(), data),
        )
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
        conn.execute("SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))
    return generation
```

Create `tests/test_outbox_consumer.py`:

```python
"""The distributor's data path (C2 spec §7.2–§7.4): peer identity, required capabilities, snapshot
building and the outbox consumer, against real PostgreSQL 17 without gRPC."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import execute, insert_set, publish_document, rows
from pki import TestCa

from gateway_control.distributor import capabilities, identity, outbox_consumer
from gateway_control.distributor.outbox_consumer import OutboxConsumer
from gateway_control.distributor.snapshots import SetSnapshot
from gateway_control.store.drafts import canonical_bytes
from gateway_control.store.pool import Database

DOCUMENT: dict[str, Any] = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": []}}


def doc(n: int) -> dict[str, Any]:
    return {**DOCUMENT, "metadata": {"name": f"gen-{n}"}}


# --- units ---------------------------------------------------------------------------------------


def test_the_peer_identity_is_the_single_node_uri(test_ca: TestCa) -> None:
    def context(uris: list[str]) -> dict[str, list[bytes]]:
        return {"x509_pem_cert": [test_ca.issue_client(f"u-{time.monotonic_ns()}", uris).cert_file.read_bytes()]}

    peer = identity.peer_identity(context(["zaaf://node/edge-1", "spiffe://x/y"]))
    assert peer.node_id == "edge-1"
    assert peer.serial == peer.serial.lower() and not peer.serial.startswith("0")
    for uris in ([], ["zaaf://node/a", "zaaf://node/b"], ["zaaf://node/Bad"]):
        with pytest.raises(identity.IdentityInvalid):
            identity.peer_identity(context(uris))
    with pytest.raises(identity.IdentityInvalid):
        identity.peer_identity({})


def test_required_capabilities_follow_the_document() -> None:
    assert capabilities.required_capabilities(DOCUMENT) == ["routing", "managed"]
    full = {
        "spec": {
            "listeners": [{"protocol": "HTTPS"}],
            "backends": [{"tls": {"enabled": True}}],
            "policies": [{"kind": "jwt"}, {"kind": "local_rate_limit"}],
            "plugins": [{"id": "p"}],
        }
    }
    assert capabilities.required_capabilities(full) == list(capabilities.NAMES)


# --- the consumer --------------------------------------------------------------------------------


class Consumer:
    """An `OutboxConsumer` on a private event loop; `published` records the fan-out, and
    `stamped` whether every outbox row of the set was delivered at that moment."""

    def __init__(self, dsn: str, *, listen: bool = True) -> None:
        self.dsn = dsn
        self.loop = asyncio.new_event_loop()
        self.db = Database(dsn, min_size=1, max_size=2)
        self.loop.run_until_complete(self.db.open())
        self.published: list[tuple[SetSnapshot, bool]] = []
        self.consumer = OutboxConsumer(self.db, dsn, self._publish, listen=listen)

    def _publish(self, snapshot: SetSnapshot) -> None:
        undelivered = rows(self.dsn, "SELECT count(*) FROM outbox WHERE set_id = %s AND delivered_at IS NULL", (snapshot.set_id,))
        self.published.append((snapshot, undelivered == [(0,)]))

    def run_pass(self) -> list[tuple[int, int]]:
        self.loop.run_until_complete(self.consumer.run_pass())
        return [(s.epoch, s.generation) for s, _ in self.published]

    def close(self) -> None:
        self.loop.run_until_complete(self.db.close())
        self.loop.close()


@pytest.fixture
def make_consumer(database: str) -> Any:
    made: list[Consumer] = []

    def make(**options: Any) -> Consumer:
        consumer = Consumer(database, **options)
        made.append(consumer)
        return consumer

    yield make
    for consumer in made:
        consumer.close()


def test_a_pass_builds_the_newest_snapshot_and_stamps_older_rows_first(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    for n in (1, 2, 3):
        publish_document(database, set_id, doc(n))
    consumer = make_consumer()
    assert consumer.run_pass() == [(1, 3)]
    snapshot, stamped = consumer.published[0]
    assert stamped, "delivered_at is set and committed before fan-out"
    data = canonical_bytes(doc(3))
    assert (snapshot.document, snapshot.sha256, snapshot.required) == (data, hashlib.sha256(data).digest(), ("routing", "managed"))
    assert snapshot.snapshot_id == f"{set_id}/1/3"
    message = snapshot.message().snapshot
    assert (message.revision.source_id, message.revision.epoch, message.payload_format) == (
        f"control-plane:{set_id}", "1", "gateway.example.org/v1alpha1+json",
    )
    assert rows(database, "SELECT count(*) FROM outbox WHERE delivered_at IS NULL") == [(0,)]
    assert consumer.run_pass() == [(1, 3)], "nothing new: no second fan-out"


def test_passes_step_past_more_rows_than_one_claim(database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbox_consumer, "CLAIM_LIMIT", 2)
    sets = [insert_set(database, f"set-{n}") for n in range(3)]
    for set_id in sets:
        publish_document(database, set_id, doc(1))
        publish_document(database, set_id, doc(2))
    consumer = make_consumer()
    assert sorted(consumer.run_pass()) == [(1, 2)] * 3
    assert rows(database, "SELECT count(*) FROM outbox WHERE delivered_at IS NULL") == [(0,)]


def test_a_digest_mismatch_leaves_the_row_and_sends_nothing(
    database: str, make_consumer: Callable[..., Consumer], capsys: pytest.CaptureFixture[str]
) -> None:
    corrupt, healthy = insert_set(database, "corrupt"), insert_set(database, "healthy")
    # As superuser: allow a stored document that does not hash to content_sha256.
    execute(database, "ALTER TABLE revisions DROP CONSTRAINT IF EXISTS revisions_sha_matches_document")
    with psycopg.connect(database, autocommit=True) as conn, conn.transaction():
        conn.execute(
            "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
            (corrupt, hashlib.sha256(b"other").digest(), canonical_bytes(doc(1))),
        )
        conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (corrupt,))
    publish_document(database, healthy, doc(1))
    consumer = make_consumer()
    assert [s.set_id for s, _ in consumer.published] == [] and consumer.run_pass() == [(1, 1)]
    assert str(consumer.published[0][0].set_id) == healthy
    assert rows(database, "SELECT set_id::text FROM outbox WHERE delivered_at IS NULL") == [(corrupt,)]
    assert '"event":"revision_digest_mismatch"' in capsys.readouterr().err
    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(corrupt))) is None


def test_a_new_epoch_is_picked_up_without_an_outbox_row(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    publish_document(database, set_id, doc(1))
    consumer = make_consumer()
    consumer.run_pass()
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
    assert consumer.run_pass() == [(1, 1), (2, 1)]


def test_a_set_never_published_has_no_snapshot(database: str, make_consumer: Callable[..., Consumer]) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer()
    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id))) is None
    publish_document(database, set_id, doc(1))
    rebuilt = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
    assert rebuilt is not None and rebuilt.generation == 1


@pytest.mark.parametrize(("listen", "bound"), [(True, 2.0), (False, 7.0)])
def test_a_publish_wakes_the_consumer_within_the_bound(
    database: str, make_consumer: Callable[..., Consumer], listen: bool, bound: float
) -> None:
    set_id = insert_set(database, "payments")
    consumer = make_consumer(listen=listen)
    stop = asyncio.Event()

    async def scenario() -> float:
        task = asyncio.create_task(consumer.consumer.run(stop))
        await asyncio.sleep(1.0)  # the first pass and, with listen, the LISTEN connection
        committed = time.monotonic()
        await asyncio.to_thread(publish_document, database, set_id, doc(1))
        while not consumer.published:
            await asyncio.sleep(0.02)
        elapsed = time.monotonic() - committed
        stop.set()
        consumer.consumer.wake()
        await task
        return elapsed

    assert consumer.loop.run_until_complete(scenario()) <= bound
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_outbox_consumer.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'gateway_control.distributor'`.

- [ ] **Step 3: Implement**

In `src/gateway_control/store/outbox.py`, replace

```python
async def claim(conn: Connection, limit: int) -> list[OutboxItem]:
    cursor = await conn.execute(
        """SELECT id, set_id, generation, created_at FROM outbox WHERE delivered_at IS NULL
           ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""",
        (limit,),
    )
```

with

```python
async def claim(conn: Connection, limit: int, *, after: int = 0) -> list[OutboxItem]:
    """Undelivered rows with `id > after`, oldest first (`after` lets one pass step past rows it
    could not deliver, C2)."""
    cursor = await conn.execute(
        """SELECT id, set_id, generation, created_at FROM outbox WHERE delivered_at IS NULL AND id > %s
           ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""",
        (after, limit),
    )
```

Create `src/gateway_control/distributor/__init__.py`:

```python
"""The distributor (C2 spec §7): `gateway-control distributor --config FILE`.

One mTLS gRPC `ConfigurationService.Connect` stream per node. The node is identified by its client
certificate's `zaaf://node/<id>` SAN and scoped by `node_identities`; it receives the newest snapshot
of its deployment set, one unacknowledged snapshot at a time, and answers with ACK or NACK.
"""

PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
```

Create `src/gateway_control/distributor/identity.py`:

```python
"""The peer's identity from its client certificate (C2 spec §7.2). The TLS layer has already checked
the chain against `client_ca_file` and the validity window."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from cryptography import x509

NODE_URI_PREFIX = "zaaf://node/"
NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class IdentityInvalid(Exception):
    """No single valid `zaaf://node/` URI SAN."""


@dataclass(frozen=True)
class PeerIdentity:
    node_id: str
    serial: str  # lower-case hex, no leading zeros (as gatewayd reports it)
    not_after: datetime  # UTC


def peer_identity(auth_context: Mapping[str, Sequence[bytes]]) -> PeerIdentity:
    """Parses `x509_pem_cert` from the grpc auth context."""
    pems = auth_context.get("x509_pem_cert") or []
    if len(pems) != 1:
        raise IdentityInvalid()
    try:
        cert = x509.load_pem_x509_certificate(pems[0])
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except (ValueError, x509.ExtensionNotFound):
        raise IdentityInvalid() from None
    ids = [
        uri[len(NODE_URI_PREFIX) :]
        for uri in names.get_values_for_type(x509.UniformResourceIdentifier)
        if uri.startswith(NODE_URI_PREFIX)
    ]
    if len(ids) != 1 or not NODE_ID_RE.fullmatch(ids[0]):
        raise IdentityInvalid()
    return PeerIdentity(ids[0], format(cert.serial_number, "x"), cert.not_valid_after_utc)
```

Create `src/gateway_control/distributor/capabilities.py`:

```python
"""`Snapshot.required_capabilities` derived from the document (C2 spec §7.4). The names match what
`gatewayd` lists in `/v1/status`; the node's own check stays the final authority."""

from __future__ import annotations

from typing import Any

ALWAYS = ("routing", "managed")
# Every name this module can require; each must be one gatewayd lists (checked end to end).
NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins")


def required_capabilities(document: Any) -> list[str]:
    spec = document.get("spec", {}) if isinstance(document, dict) else {}
    listeners = spec.get("listeners") or []
    backends = spec.get("backends") or []
    kinds = {policy.get("kind") for policy in spec.get("policies") or [] if isinstance(policy, dict)}
    required = list(ALWAYS)
    if any(isinstance(l, dict) and l.get("protocol") == "HTTPS" for l in listeners):
        required.append("https_listeners")
    if any(isinstance(b, dict) and isinstance(b.get("tls"), dict) and b["tls"].get("enabled") is True for b in backends):
        required.append("upstream_tls")
    if "jwt" in kinds:
        required.append("jwt")
    if "local_rate_limit" in kinds:
        required.append("local_rate_limit")
    if spec.get("plugins"):
        required.append("lua_plugins")
    return required
```

Create `src/gateway_control/distributor/snapshots.py`:

```python
"""A set's newest snapshot, built from `revisions` and `set_epochs` (C2 spec §5.1, §7.3)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass
from uuid import UUID

from gateway_control.distributor import PAYLOAD_FORMAT
from gateway_control.distributor.capabilities import required_capabilities
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store.pool import Connection


class DigestMismatch(Exception):
    def __init__(self, set_id: UUID, generation: int) -> None:
        super().__init__(f"revision {generation} of {set_id} does not match its content_sha256")
        self.set_id = set_id
        self.generation = generation


@dataclass(frozen=True)
class SetSnapshot:
    set_id: UUID
    epoch: int
    generation: int
    sha256: bytes
    document: bytes
    required: tuple[str, ...]

    @property
    def snapshot_id(self) -> str:
        return f"{self.set_id}/{self.epoch}/{self.generation}"

    def with_epoch(self, epoch: int) -> SetSnapshot:
        return dataclasses.replace(self, epoch=epoch)

    def message(self) -> pb.ControlMessage:
        """The C1 canonical bytes, byte for byte. No secrets, no TTL, no minimum version in C2."""
        revision = pb.Revision(
            source_id=f"control-plane:{self.set_id}",
            epoch=str(self.epoch),
            generation=self.generation,
            snapshot_id=self.snapshot_id,
            payload_sha256=self.sha256,
        )
        return pb.ControlMessage(
            snapshot=pb.Snapshot(
                deployment_set_id=str(self.set_id),
                revision=revision,
                payload_format=PAYLOAD_FORMAT,
                runtime_config_json=self.document,
                required_capabilities=list(self.required),
            )
        )


async def load_current(conn: Connection, set_id: UUID) -> SetSnapshot | None:
    """The newest revision with the current epoch; None before the first publish. Raises
    DigestMismatch when the stored document does not hash to `content_sha256`."""
    cursor = await conn.execute(
        """SELECT e.epoch, r.generation, r.content_sha256, r.document
           FROM set_epochs e
           LEFT JOIN LATERAL (SELECT generation, content_sha256, document FROM revisions
                              WHERE set_id = e.set_id ORDER BY generation DESC LIMIT 1) r ON true
           WHERE e.set_id = %s""",
        (set_id,),
    )
    row = await cursor.fetchone()
    if row is None or row["generation"] is None:
        return None
    document = bytes(row["document"])
    sha = bytes(row["content_sha256"])
    if hashlib.sha256(document).digest() != sha:
        raise DigestMismatch(set_id, int(row["generation"]))
    return SetSnapshot(
        set_id=set_id,
        epoch=int(row["epoch"]),
        generation=int(row["generation"]),
        sha256=sha,
        document=document,
        required=tuple(required_capabilities(json.loads(document))),
    )
```

Create `src/gateway_control/distributor/outbox_consumer.py`:

```python
"""Outbox consumer and wake-up (C2 spec §7.3).

Wakes on `NOTIFY gateway_control_outbox` (sent by publish and by fence) and every 5 s; a poll also
runs right after every (re)connect of the LISTEN connection. Each pass claims undelivered rows, keeps
the highest generation per set, builds and verifies that set's newest snapshot, installs it in
memory, stamps `delivered_at` and commits; only then does fan-out start. `delivered_at` means the
distributor took responsibility, not that a node acknowledged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID

import psycopg

from gateway_control.distributor.snapshots import DigestMismatch, SetSnapshot, load_current
from gateway_control.logs import log
from gateway_control.store import epochs as epochs_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store.pool import Database

POLL_SECONDS = 5.0
CLAIM_LIMIT = 100
REGISTRY_CHANNEL = "gateway_control_registry"
LISTEN_RETRY_SECONDS = 1.0


class OutboxConsumer:
    """`publish(snapshot)` fans a new snapshot out to the set's streams. `on_registry(node_id)` hears
    registry changes. `listen=False` (a test hook) drops the LISTEN connection, leaving the poll."""

    def __init__(
        self,
        db: Database,
        dsn: str,
        publish: Callable[[SetSnapshot], None],
        *,
        on_registry: Callable[[str], None] = lambda _node_id: None,
        listen: bool = True,
    ) -> None:
        self.db = db
        self.dsn = dsn
        self.publish = publish
        self.on_registry = on_registry
        self.listen = listen
        self.cache: dict[UUID, SetSnapshot] = {}
        self.listening = False
        self._wake = asyncio.Event()

    def wake(self) -> None:
        self._wake.set()

    def _install(self, snapshot: SetSnapshot) -> bool:
        """Keeps the newest snapshot per set; True when it replaced something older."""
        current = self.cache.get(snapshot.set_id)
        if current is not None and (current.epoch, current.generation) >= (snapshot.epoch, snapshot.generation):
            return False
        self.cache[snapshot.set_id] = snapshot
        return True

    async def snapshot_for(self, set_id: UUID) -> SetSnapshot | None:
        """The set's newest snapshot for a new stream, rebuilt from `revisions` when not cached."""
        cached = self.cache.get(set_id)
        if cached is not None:
            return cached
        try:
            async with self.db.connection() as conn, conn.transaction():
                snapshot = await load_current(conn, set_id)
        except DigestMismatch as error:
            log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
            return None
        if snapshot is not None:
            self._install(snapshot)
        return self.cache.get(set_id)

    async def run_pass(self) -> None:
        built: list[SetSnapshot] = []
        after = 0
        while True:
            async with self.db.connection() as conn, conn.transaction():
                items = await outbox_store.claim(conn, CLAIM_LIMIT, after=after)
                if not items:
                    break
                after = items[-1].id
                newest: dict[UUID, int] = {}
                for item in items:
                    newest[item.set_id] = max(newest.get(item.set_id, 0), item.generation)
                for set_id in newest:
                    try:
                        snapshot = await load_current(conn, set_id)
                    except DigestMismatch as error:
                        # The rows stay undelivered; nothing is sent for this set.
                        log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
                        continue
                    if snapshot is None:
                        continue
                    count = await outbox_store.mark_delivered(conn, set_id, snapshot.generation)
                    log("outbox_processed", set_id=set_id, generation=snapshot.generation, count=count)
                    built.append(snapshot)
        # A fence changes no outbox row: re-read the epochs of every cached set.
        if self.cache:
            async with self.db.connection() as conn, conn.transaction():
                epochs = await epochs_store.for_sets(conn, list(self.cache))
            for set_id, epoch in epochs.items():
                if self.cache[set_id].epoch != epoch:
                    built.append(self.cache[set_id].with_epoch(epoch))
        for snapshot in built:
            if self._install(snapshot):
                self.publish(snapshot)

    async def run(self, stop: asyncio.Event) -> None:
        """Passes on every wake-up and every `POLL_SECONDS`, until `stop` is set."""
        listener = asyncio.create_task(self._listen(stop)) if self.listen else None
        try:
            while not stop.is_set():
                self._wake.clear()
                try:
                    await self.run_pass()
                except Exception as error:  # a database outage must not end the consumer
                    log("outbox_pass_failed", level="error", reason=type(error).__name__)
                try:
                    await asyncio.wait_for(self._wake.wait(), POLL_SECONDS)
                except TimeoutError:
                    pass
        finally:
            if listener is not None:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)

    async def _listen(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                async with await psycopg.AsyncConnection.connect(self.dsn, autocommit=True) as conn:
                    await conn.execute(f"LISTEN {outbox_store.CHANNEL}")
                    await conn.execute(f"LISTEN {REGISTRY_CHANNEL}")
                    self.listening = True
                    self.wake()  # notifications sent while not listening are covered by a poll
                    async for notify in conn.notifies():
                        if notify.channel == REGISTRY_CHANNEL:
                            self.on_registry(notify.payload)
                        else:
                            self.wake()
            except psycopg.Error as error:
                log("listen_failed", level="warn", reason=type(error).__name__)
            finally:
                self.listening = False
            await asyncio.sleep(LISTEN_RETRY_SECONDS)
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_outbox_consumer.py -q`
Expected: `9 passed`.

Run: `.venv/bin/python -m pytest -q`
Expected: the whole suite passes (C1's `claim` tests still pass: `after` defaults to 0).

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/distributor/__init__.py python/control-plane/src/gateway_control/distributor/identity.py python/control-plane/src/gateway_control/distributor/capabilities.py python/control-plane/src/gateway_control/distributor/snapshots.py python/control-plane/src/gateway_control/distributor/outbox_consumer.py python/control-plane/src/gateway_control/store/outbox.py python/control-plane/tests/pki.py python/control-plane/tests/conftest.py python/control-plane/tests/test_outbox_consumer.py
git commit -m "feat(control-plane): build and deliver set snapshots from the outbox

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 11: Distributor streams, health and the `distributor` command

**Files:**
- Create: `src/gateway_control/distributor/sessions.py`, `src/gateway_control/distributor/status.py`, `src/gateway_control/distributor/health.py`, `src/gateway_control/distributor/server.py`
- Modify: `src/gateway_control/cli.py`, `tests/conftest.py` (fixtures)
- Create (tests): `tests/fake_node.py`
- Test: `tests/test_distributor.py`, `tests/test_cli.py` (append)

**Interfaces:**
- Consumes: Task 10's data path; Task 9's `store.node_identities.sets_of` and `store.node_status` writes; C1 `cli.{check_schema, _error, EXIT_OK, EXIT_USAGE, EXIT_UNAVAILABLE}`, `store.pool.{Database, DatabaseUnavailable}`.
- Produces:
  - `distributor.sessions`: module constants `HELLO_TIMEOUT_SECONDS = 10.0`, `HEARTBEAT_SECONDS = 10.0`, `IDLE_TIMEOUT_SECONDS = 30.0`, `APPLY_TIMEOUT_SECONDS = 120.0`, `MAX_STREAMS = 1000`, `MAX_ERRORS = 200` (read at use time; tests shorten them with `monkeypatch`); `class Close(Exception)` (`.code: grpc.StatusCode`, `.details: str`); `parse_epoch(text) -> int | None`; `revision_of(pb.Revision | None) -> (epoch, generation, sha)`; `missing_for(snapshot, hello) -> list[str]`; `errors_of(pb.ApplyResult) -> list[dict]`; `@dataclass Session(node_id, set_id, peer, hello, address, events, in_flight, waiting, seen)` with `offer`, `close`, `seconds_to_expiry`; `class SessionRegistry` with `by_node`, `count_other`, `add` (returns the superseded session), `remove`, `offer`, `close_all`.
  - `distributor.status`: `SEEN_FLUSH_SECONDS = 30.0`, `class StatusWriter(db)` with `accepted(session) -> bool`, `sent`, `compatibility`, `result`, `closed`, `flush_seen`.
  - `distributor.health`: `async start(host, port, reasons: Callable[[], Awaitable[list[str]]]) -> asyncio.Server`.
  - `distributor.server`: `POOL_MIN = 2`, `POOL_MAX = 5`, `RECEIVE_CAP_BYTES = 262144`, `SEND_CAP_BYTES = 8388608`, `REGISTRY_RECHECK_SECONDS = 60.0`; `class Distributor(settings, *, listen=True)` with `db`, `sessions`, `consumer`, `port`, `health_port`, `async start()`, `async stop()`, `async ready_reasons() -> list[str]`, `async registered_set(node_id)`, `async recheck(node_ids)`; `async serve(settings)` (until SIGTERM/SIGINT). Log events of spec §7.4 plus `distributor_listening{port}` and `apply_result_unexpected`.
  - `gateway_control.cli.run_distributor(settings) -> int`; subcommand `gateway-control distributor --config FILE`.
  - `tests/fake_node.py`: `PAYLOAD_FORMAT`, `GATEWAYD_CAPABILITIES`, `hello(node_id, *, capabilities, deployment_set_id, active, formats) -> pb.NodeMessage`, `heartbeat(sequence)`, `apply_result(node_id, snapshot, *, ack=True, errors=())`, `class FakeNode(port, ca_file, cert_file, key_file, first)` with `send`, `recv`, `snapshot`, `no_snapshot`, `ended`, `close`, attribute `call`.
  - `tests/conftest.py`: `class RunningDistributor(settings, *, listen=True)` (`port`, `distributor`, `call`, `wait_open`, `stop`), fixtures `distributor_section`, `start_distributor`, `connect_node`.

- [ ] **Step 1: Write the failing tests**

Create `tests/fake_node.py`:

```python
"""A node's side of `ConfigurationService.Connect` for distributor tests (C2 spec §11): the sync
grpc API, mutual TLS with a certificate from the test CA, and queues so tests stay synchronous.
`tests/integration/test_distribution.py` uses it too, as a node that lacks a capability."""

from __future__ import annotations

import queue
import threading
import time
from pathlib import Path

import grpc

from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc

PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
# What gatewayd 0.2 lists in /v1/status (apps/gatewayd/src/serve.rs CAPABILITIES).
GATEWAYD_CAPABILITIES = (
    "routing", "https_listeners", "upstream_tls", "streams", "jwt", "local_rate_limit",
    "lua_plugins", "reload", "metrics", "log_level", "total_deadline", "managed",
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

    def __init__(self, port: int, ca_file: Path, cert_file: Path, key_file: Path, first: pb.NodeMessage | None) -> None:
        credentials = grpc.ssl_channel_credentials(ca_file.read_bytes(), key_file.read_bytes(), cert_file.read_bytes())
        self.channel = grpc.secure_channel(f"127.0.0.1:{port}", credentials)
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
```

In `tests/conftest.py`, add `import asyncio`, `import threading` and `import time` to the standard-library imports, `from datetime import datetime` beside `from dataclasses import dataclass`, `from fake_node import FakeNode, hello` beside the other test-helper imports (`from oidc_issuer import ...`), and `from gateway_control.proto.gateway.control.v1 import control_pb2 as pb` beside `from gateway_control.app import create_app`. Then append at the end of the file:

```python
class RunningDistributor:
    """A real `Distributor` on its own event loop in a background thread."""

    def __init__(self, settings: Settings, *, listen: bool = True) -> None:
        from gateway_control.distributor.server import Distributor

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

        async def make() -> Distributor:
            distributor = Distributor(settings, listen=listen)
            await distributor.start()
            return distributor

        self.distributor = self.call(make())
        assert self.distributor.port

    @property
    def port(self) -> int:
        return int(self.distributor.port or 0)

    def call(self, coroutine: Any, timeout: float = 30) -> Any:
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def wait_open(self, node_id: str, timeout: float = 10) -> None:
        """Waits until the distributor has accepted a stream for `node_id`."""
        deadline = time.monotonic() + timeout
        while node_id not in self.distributor.sessions.by_node:
            assert time.monotonic() < deadline, f"no stream for {node_id}"
            time.sleep(0.02)

    def stop(self) -> None:
        if self.loop.is_closed():
            return
        self.call(self.distributor.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(10)
        self.loop.close()


@pytest.fixture
def distributor_section(test_ca: TestCa) -> dict[str, Any]:
    """A `distributor` config section: server certificate for 127.0.0.1 from the test CA, which
    also issues node certificates; free ports."""
    server = test_ca.issue(f"distributor-{uuid.uuid4().hex[:8]}", ["127.0.0.1"])
    server.key_file.chmod(0o600)
    return {
        "listen": {"address": "127.0.0.1:0"},
        "health_address": "127.0.0.1:0",
        "tls_cert_file": str(server.cert_file),
        "tls_key_file": str(server.key_file),
        "client_ca_file": str(test_ca.ca_file),
    }


@pytest.fixture
def start_distributor(make_settings: Callable[..., Settings], distributor_section: dict[str, Any]) -> Iterator[Callable[..., RunningDistributor]]:
    started: list[RunningDistributor] = []

    def start(*, listen: bool = True, settings: Settings | None = None) -> RunningDistributor:
        running = RunningDistributor(settings or make_settings(distributor=distributor_section), listen=listen)
        started.append(running)
        return running

    yield start
    for running in reversed(started):
        running.stop()


@pytest.fixture
def connect_node(test_ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    """connect_node(distributor, "edge-1") opens a stream with a certificate for zaaf://node/edge-1
    and sends Hello. `uris`, `ca`, `not_before`/`not_after` and `first` change that."""
    nodes: list[FakeNode] = []

    def connect(
        running: RunningDistributor,
        node_id: str = "edge-1",
        *,
        uris: list[str] | None = None,
        ca: TestCa | None = None,
        not_before: datetime | None = None,
        not_after: datetime | None = None,
        first: pb.NodeMessage | None | str = "hello",
        **hello_fields: Any,
    ) -> FakeNode:
        label = f"{node_id}-{uuid.uuid4().hex[:8]}"
        cert = (ca or test_ca).issue_client(
            label, uris if uris is not None else [f"zaaf://node/{node_id}"], not_before=not_before, not_after=not_after
        )
        message = hello(node_id, **hello_fields) if first == "hello" else first
        node = FakeNode(running.port, test_ca.ca_file, cert.cert_file, cert.key_file, message)  # type: ignore[arg-type]
        nodes.append(node)
        return node

    yield connect
    for node in nodes:
        node.close()
```

Create `tests/test_distributor.py`:

```python
"""The distributor (C2 spec §5, §7) with an in-process server, real PostgreSQL 17 and fake nodes."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import socket
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import grpc
import pytest
from conftest import RunningDistributor, execute, insert_set, publish_document, register_node, rows
from fake_node import FakeNode, apply_result, heartbeat, hello
from pki import TestCa

from gateway_control.distributor import outbox_consumer, sessions
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store.drafts import canonical_bytes

Start = Callable[..., RunningDistributor]
Connect = Callable[..., FakeNode]
DOCUMENT: dict[str, Any] = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": []}}


def doc(n: int) -> dict[str, Any]:
    return {**DOCUMENT, "metadata": {"name": f"gen-{n}"}}


@pytest.fixture
def payments(database: str) -> str:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-1", set_id)
    return set_id


# --- units ---------------------------------------------------------------------------------------


def test_reported_revisions_parse_strictly() -> None:
    assert sessions.parse_epoch("12") == 12
    assert [sessions.parse_epoch(t) for t in ("", "0", "01", "-1", "9223372036854775808", "１")] == [None] * 6
    good = pb.Revision(snapshot_id="s/2/3", epoch="2", generation=3, payload_sha256=b"x" * 32)
    assert sessions.revision_of(good) == (2, 3, b"x" * 32)
    assert sessions.revision_of(pb.Revision(snapshot_id="s", epoch="2", generation=3, payload_sha256=b"x")) == (None, None, None)


# --- refusals (spec §5.2) ------------------------------------------------------------------------


def test_certificates_outside_the_ca_or_validity_fail_the_handshake(
    start_distributor: Start, connect_node: Connect, payments: str, tmp_path: Path
) -> None:
    running = start_distributor()
    now = dt.datetime.now(dt.UTC)
    stranger = TestCa(tmp_path, name="untrusted CA")
    for node in (
        connect_node(running, ca=stranger),
        connect_node(running, not_before=now - dt.timedelta(days=2), not_after=now - dt.timedelta(days=1)),
        connect_node(running, not_before=now + dt.timedelta(days=1), not_after=now + dt.timedelta(days=2)),
    ):
        assert node.ended()[0] == grpc.StatusCode.UNAVAILABLE
    assert rows(running.distributor.settings.dsn, "SELECT count(*) FROM node_status") == [(0,)]


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ({"uris": []}, (grpc.StatusCode.UNAUTHENTICATED, "identity_invalid")),
        ({"uris": ["zaaf://node/edge-1", "zaaf://node/edge-2"]}, (grpc.StatusCode.UNAUTHENTICATED, "identity_invalid")),
        ({"node_id": "edge-9"}, (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")),
        ({"first": heartbeat(1)}, (grpc.StatusCode.INVALID_ARGUMENT, "hello_required")),
        ({"first": hello("edge-2")}, (grpc.StatusCode.PERMISSION_DENIED, "node_id_mismatch")),
    ],
)
def test_refusals_end_the_rpc_with_the_spec_status(
    start_distributor: Start, connect_node: Connect, payments: str, setup: dict[str, Any], expected: tuple[grpc.StatusCode, str]
) -> None:
    running = start_distributor()
    assert connect_node(running, **setup).ended() == expected


def test_a_missing_hello_times_out(start_distributor: Start, connect_node: Connect, payments: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions, "HELLO_TIMEOUT_SECONDS", 0.5)
    running = start_distributor()
    assert connect_node(running, first=None).ended() == (grpc.StatusCode.INVALID_ARGUMENT, "hello_timeout")


def test_a_second_hello_and_too_many_streams_are_refused(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    register_node(database, "edge-2", payments)
    monkeypatch.setattr(sessions, "MAX_STREAMS", 1)
    running = start_distributor()
    first = connect_node(running, "edge-1")
    running.wait_open("edge-1")
    assert connect_node(running, "edge-2").ended() == (grpc.StatusCode.RESOURCE_EXHAUSTED, "too_many_streams")
    first.send(hello("edge-1"))
    assert first.ended() == (grpc.StatusCode.INVALID_ARGUMENT, "unexpected_hello")


def test_a_newer_stream_supersedes_the_older_one(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    publish_document(running.distributor.settings.dsn, payments, doc(1))
    older = connect_node(running)
    older.snapshot()
    newer = connect_node(running)
    assert newer.snapshot().revision.generation == 1
    assert older.ended() == (grpc.StatusCode.ABORTED, "superseded")


# --- snapshots and results -----------------------------------------------------------------------


def test_a_new_stream_gets_the_newest_snapshot_and_the_status_follows(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, test_ca: TestCa
) -> None:
    publish_document(database, payments, doc(1))
    publish_document(database, payments, doc(2))
    running = start_distributor()
    other = insert_set(database, "orders")
    node = connect_node(running, deployment_set_id=other)  # Hello's set id is never read
    snapshot = node.snapshot()
    data = canonical_bytes(doc(2))
    assert snapshot.deployment_set_id == payments
    assert (snapshot.revision.source_id, snapshot.revision.epoch, snapshot.revision.generation) == (f"control-plane:{payments}", "1", 2)
    assert snapshot.revision.snapshot_id == f"{payments}/1/2"
    assert snapshot.revision.payload_sha256 == hashlib.sha256(data).digest()
    assert snapshot.runtime_config_json == data
    assert snapshot.payload_format == "gateway.example.org/v1alpha1+json"
    assert list(snapshot.required_capabilities) == ["routing", "managed"]
    assert (list(snapshot.secrets), snapshot.max_stale_seconds, snapshot.minimum_runtime_version) == ([], 0, "")
    [(connected, version, sent, compat)] = rows(
        database, "SELECT connected, runtime_version, last_sent_generation, compatibility FROM node_status WHERE node_id = 'edge-1'"
    )
    assert (connected, version, sent, compat) == (True, "0.2.0", 2, "compatible")
    node.send(apply_result("edge-1", snapshot, ack=False, errors=(pb.ApplyError(code="RESTART_REQUIRED", pointer="/spec/listeners/0/address", message="restart"),)))
    deadline = time.monotonic() + 5
    while rows(database, "SELECT last_result FROM node_status WHERE node_id = 'edge-1'") != [("nack",)]:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    [(errors, active)] = rows(database, "SELECT last_errors, active_generation FROM node_status WHERE node_id = 'edge-1'")
    assert (errors, active) == ([{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "restart"}], None)


def test_a_set_without_a_revision_gets_heartbeats_only(
    start_distributor: Start, connect_node: Connect, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "HEARTBEAT_SECONDS", 0.2)
    running = start_distributor()
    node = connect_node(running)
    message = node.recv()
    assert message is not None and message.heartbeat.sequence == 1
    node.no_snapshot(1.0)


def test_one_snapshot_in_flight_and_only_the_newest_waiting_one_is_sent(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    first = node.snapshot()
    for n in range(2, 7):
        publish_document(database, payments, doc(n))
    node.no_snapshot(1.5)
    node.send(apply_result("edge-1", first))
    assert node.snapshot().revision.generation == 6
    node.no_snapshot(1.0)


def test_a_result_for_another_snapshot_is_ignored_and_no_result_times_out(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "APPLY_TIMEOUT_SECONDS", 1.5)
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    snapshot = node.snapshot()
    other = pb.Snapshot()
    other.CopyFrom(snapshot)
    other.revision.snapshot_id = f"{payments}/1/99"
    node.send(apply_result("edge-1", other))
    assert node.ended() == (grpc.StatusCode.DEADLINE_EXCEEDED, "apply_timeout")


def test_silence_ends_the_stream_and_heartbeats_keep_it(
    start_distributor: Start, connect_node: Connect, payments: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sessions, "IDLE_TIMEOUT_SECONDS", 1.0)
    running = start_distributor()
    node = connect_node(running)
    for sequence in range(1, 6):  # 2 s of heartbeats every 0.4 s keep a 1 s idle timer from firing
        node.send(heartbeat(sequence))
        time.sleep(0.4)
    assert node.call.is_active()
    assert node.ended(timeout=5) == (grpc.StatusCode.UNAVAILABLE, "heartbeat_timeout")


def test_deleting_the_registration_closes_the_stream_within_two_seconds(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    running = start_distributor()
    node = connect_node(running)
    running.wait_open("edge-1")
    started = time.monotonic()
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-1'")
    assert node.ended(timeout=5) == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
    assert time.monotonic() - started <= 2.0


def test_the_stream_closes_when_the_certificate_expires(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    node = connect_node(running, not_after=dt.datetime.now(dt.UTC) + dt.timedelta(seconds=3))
    assert node.ended(timeout=15) == (grpc.StatusCode.UNAUTHENTICATED, "certificate_expired")


def test_shutdown_closes_streams_as_unavailable(start_distributor: Start, connect_node: Connect, payments: str) -> None:
    running = start_distributor()
    node = connect_node(running)
    running.wait_open("edge-1")
    running.stop()
    assert node.ended() == (grpc.StatusCode.UNAVAILABLE, "shutting_down")


# --- fan-out (spec §7.3, §7.4) ------------------------------------------------------------------


@pytest.mark.parametrize(("listen", "bound"), [(True, 2.0), (False, 7.0)])
def test_publish_reaches_every_idle_node_within_the_bound(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, listen: bool, bound: float
) -> None:
    for node_id in ("edge-2", "edge-3"):
        register_node(database, node_id, payments)
    running = start_distributor(listen=listen)
    nodes = [connect_node(running, node_id) for node_id in ("edge-1", "edge-2", "edge-3")]
    for node in nodes:
        node.no_snapshot(0.5)
    committed = time.monotonic()
    publish_document(database, payments, doc(1))
    for node in nodes:
        assert node.snapshot(timeout=bound + 1).revision.generation == 1
        assert time.monotonic() - committed <= bound


def test_a_fence_resends_the_same_generation_with_the_new_epoch(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    publish_document(database, payments, doc(1))
    running = start_distributor()
    node = connect_node(running)
    node.send(apply_result("edge-1", node.snapshot()))
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (payments,))
    execute(database, "SELECT pg_notify('gateway_control_outbox', %s)", (payments,))
    fenced = node.snapshot()
    assert (fenced.revision.epoch, fenced.revision.generation) == ("2", 1)
    assert fenced.revision.snapshot_id == f"{payments}/2/1"


def test_an_incompatible_node_gets_nothing_and_is_marked(
    start_distributor: Start, connect_node: Connect, database: str, payments: str
) -> None:
    running = start_distributor()
    node = connect_node(running, capabilities=("routing", "managed", "reload"))
    node.no_snapshot(0.5)
    publish_document(database, payments, {**DOCUMENT, "spec": {"plugins": [{"id": "p"}]}})
    node.no_snapshot(2.0)
    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
        ("incompatible", ["lua_plugins"])
    ]


def test_health_reports_live_and_ready(start_distributor: Start) -> None:
    running = start_distributor()

    def get(path: str) -> tuple[int, dict[str, Any]]:
        with socket.create_connection(("127.0.0.1", running.distributor.health_port), timeout=5) as sock:
            sock.sendall(f"GET {path} HTTP/1.1\r\nhost: x\r\n\r\n".encode())
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        return int(head.split()[1]), json.loads(body)

    assert get("/health/live") == (200, {"status": "live"})
    assert get("/health/ready") == (200, {"status": "ready"})
    assert get("/nope")[0] == 404


def test_logs_never_carry_the_payload_or_a_key(
    start_distributor: Start, connect_node: Connect, database: str, payments: str, capsys: pytest.CaptureFixture[str]
) -> None:
    canary = "c2-canary-7f3a9e"
    publish_document(database, payments, {**DOCUMENT, "metadata": {"name": canary}})
    running = start_distributor()
    node = connect_node(running)
    snapshot = node.snapshot()
    node.send(apply_result("edge-1", snapshot, ack=False, errors=(pb.ApplyError(code="X", pointer="/p", message=f"msg-{canary}"),)))
    time.sleep(0.5)
    err = capsys.readouterr().err
    assert '"event":"snapshot_sent"' in err and '"event":"apply_result"' in err
    assert canary not in err and "PRIVATE KEY" not in err and running.distributor.settings.dsn not in err
    assert outbox_consumer.POLL_SECONDS == 5.0 and sessions.APPLY_TIMEOUT_SECONDS == 120.0
```

Append to `tests/test_cli.py`:

```python
# --- C2: distributor -----------------------------------------------------------------------------


def test_distributor_needs_its_section_and_a_current_schema(
    database: str, empty_database: str, config_for: Any, distributor_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
    assert cli.main(["distributor", "--config", config_for(database)]) == 2
    assert "no distributor section" in capsys.readouterr().err
    assert cli.main(["distributor", "--config", config_for(empty_database, distributor=distributor_section)]) == 3
    assert "schema_outdated" in capsys.readouterr().err


def test_distributor_runs_until_sigterm(database: str, config_for: Any, distributor_section: dict[str, Any]) -> None:
    import signal
    import subprocess
    import sys
    import time

    config = config_for(database, distributor=distributor_section)
    process = subprocess.Popen([sys.executable, "-m", "gateway_control", "distributor", "--config", config], stderr=subprocess.PIPE, text=True)
    assert process.stderr is not None
    deadline = time.monotonic() + 20
    line = ""
    while '"event":"distributor_listening"' not in line:
        assert time.monotonic() < deadline and process.poll() is None
        line = process.stderr.readline()
    process.send_signal(signal.SIGTERM)
    assert process.wait(10) == 0
    process.stderr.close()
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `.venv/bin/python -m pytest tests/test_distributor.py tests/test_cli.py -q`
Expected: FAIL with `ModuleNotFoundError: No module named 'gateway_control.distributor.server'` (and `invalid choice: 'distributor'` from the CLI).

- [ ] **Step 3: Sessions, status writes and health**

Create `src/gateway_control/distributor/sessions.py`:

```python
"""One `Connect` stream (C2 spec §5.2, §5.3, §7.4).

The handler runs one loop per stream: messages from the node, new snapshots for the set, close
requests (superseded, unregistered, shutdown) and timers (heartbeat every 10 s, 30 s idle, 120 s
per unacknowledged snapshot, certificate `notAfter`). At most one snapshot is unacknowledged; a
newer one waits, and only the newest waiting one is sent.

The constants are module attributes read at use time, so tests can shorten them.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import grpc

from gateway_control.distributor import PAYLOAD_FORMAT
from gateway_control.distributor.identity import PeerIdentity
from gateway_control.distributor.snapshots import SetSnapshot
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb

HELLO_TIMEOUT_SECONDS = 10.0
HEARTBEAT_SECONDS = 10.0
IDLE_TIMEOUT_SECONDS = 30.0
APPLY_TIMEOUT_SECONDS = 120.0
MAX_STREAMS = 1000
MAX_ERRORS = 200


class Close(Exception):
    """Ends the stream with this gRPC status; `details` is the spec's code."""

    def __init__(self, code: grpc.StatusCode, details: str) -> None:
        super().__init__(details)
        self.code = code
        self.details = details


def parse_epoch(text: str) -> int | None:
    """Decimal 1..2^63-1, no leading zeros (spec §5.1)."""
    if not text or text[0] == "0" or not text.isascii() or not text.isdigit():
        return None
    value = int(text)
    return value if value <= 2**63 - 1 else None


def revision_of(revision: pb.Revision | None) -> tuple[int | None, int | None, bytes | None]:
    """(epoch, generation, sha) of a node-reported revision; Nones when unset or malformed."""
    if revision is None or not revision.snapshot_id:
        return (None, None, None)
    epoch = parse_epoch(revision.epoch)
    generation = revision.generation if 0 < revision.generation <= 2**63 - 1 else None
    sha = bytes(revision.payload_sha256) if len(revision.payload_sha256) == 32 else None
    if epoch is None or generation is None or sha is None:
        return (None, None, None)
    return (epoch, generation, sha)


def missing_for(snapshot: SetSnapshot, hello: pb.Hello) -> list[str]:
    """What the node lacks for this snapshot: required capability names, or `payload_format` when it
    does not accept the native format. Empty means compatible."""
    missing = [] if PAYLOAD_FORMAT in hello.supported_payload_formats else ["payload_format"]
    missing += [name for name in snapshot.required if name not in hello.capabilities]
    return missing


def errors_of(result: pb.ApplyResult) -> list[dict[str, str]]:
    return [
        {"code": e.code[:64], "pointer": e.pointer[:512], "message": e.message[:512]}
        for e in list(result.errors)[:MAX_ERRORS]
    ]


@dataclass(eq=False)
class Session:
    node_id: str
    set_id: UUID
    peer: PeerIdentity
    hello: pb.Hello
    address: str
    events: asyncio.Queue[tuple[str, Any]] = field(default_factory=asyncio.Queue)
    in_flight: SetSnapshot | None = None
    waiting: SetSnapshot | None = None
    seen: bool = False  # received a message since the last `last_seen_at` flush

    def offer(self, snapshot: SetSnapshot) -> None:
        self.events.put_nowait(("snapshot", snapshot))

    def close(self, code: grpc.StatusCode, details: str) -> None:
        self.events.put_nowait(("close", Close(code, details)))

    def seconds_to_expiry(self) -> float:
        return (self.peer.not_after - datetime.now(UTC)).total_seconds()


class SessionRegistry:
    """Open streams by node id. A newer accepted stream for a node replaces the older one."""

    def __init__(self) -> None:
        self.by_node: dict[str, Session] = {}

    def count_other(self, node_id: str) -> int:
        return len(self.by_node) - (1 if node_id in self.by_node else 0)

    def add(self, session: Session) -> Session | None:
        older = self.by_node.get(session.node_id)
        self.by_node[session.node_id] = session
        return older

    def remove(self, session: Session) -> None:
        if self.by_node.get(session.node_id) is session:
            del self.by_node[session.node_id]

    def offer(self, snapshot: SetSnapshot) -> None:
        for session in list(self.by_node.values()):
            if session.set_id == snapshot.set_id:
                session.offer(snapshot)

    def close_all(self, code: grpc.StatusCode, details: str) -> None:
        for session in list(self.by_node.values()):
            session.close(code, details)
```

Create `src/gateway_control/distributor/status.py`:

```python
"""`node_status` writes (C2 spec §7.4): on accept, on send, on ApplyResult, on close, and one
`last_seen_at` statement for every open stream every 30 s."""

from __future__ import annotations

import psycopg

from gateway_control.distributor.sessions import Session, errors_of, revision_of
from gateway_control.distributor.snapshots import SetSnapshot
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store import node_status as status_store
from gateway_control.store.pool import Database

SEEN_FLUSH_SECONDS = 30.0


class StatusWriter:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def accepted(self, session: Session) -> bool:
        """False when the registration was deleted meanwhile (the row's foreign key)."""
        hello = session.hello
        try:
            async with self.db.connection() as conn, conn.transaction():
                await status_store.accepted(
                    conn,
                    session.node_id,
                    runtime_version=hello.runtime_version[:64],
                    capabilities=list(hello.capabilities)[:64],
                    payload_formats=list(hello.supported_payload_formats)[:16],
                    cert_serial=session.peer.serial,
                    cert_not_after=session.peer.not_after,
                    reported=revision_of(hello.active_revision if hello.HasField("active_revision") else None),
                )
        except psycopg.errors.ForeignKeyViolation:
            return False
        return True

    async def sent(self, session: Session, snapshot: SetSnapshot) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.sent(conn, session.node_id, snapshot.epoch, snapshot.generation)

    async def compatibility(self, session: Session, missing: list[str]) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.compatibility(conn, session.node_id, missing)

    async def result(self, session: Session, snapshot: SetSnapshot, result: pb.ApplyResult) -> None:
        active = revision_of(result.active_revision if result.HasField("active_revision") else None)
        async with self.db.connection() as conn, conn.transaction():
            await status_store.result(
                conn,
                session.node_id,
                ack=result.status == pb.APPLY_STATUS_ACK,
                epoch=snapshot.epoch,
                generation=snapshot.generation,
                errors=errors_of(result) if result.status != pb.APPLY_STATUS_ACK else [],
                active=active,
            )

    async def closed(self, node_id: str) -> None:
        async with self.db.connection() as conn, conn.transaction():
            await status_store.closed(conn, node_id)

    async def flush_seen(self, sessions: list[Session]) -> None:
        seen = [s for s in sessions if s.seen]
        if not seen:
            return
        for session in seen:
            session.seen = False
        async with self.db.connection() as conn, conn.transaction():
            await status_store.seen(conn, [s.node_id for s in seen])
```

Create `src/gateway_control/distributor/health.py`:

```python
"""The distributor's plain-HTTP health endpoint (C2 spec §7.1): `GET /health/live` 200, and
`GET /health/ready` 200 or 503 with `reasons[]` from `database_unavailable`, `listen_unavailable`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

READ_TIMEOUT_SECONDS = 5.0
MAX_HEAD_BYTES = 8192


def _response(status: int, body: dict[str, object]) -> bytes:
    payload = json.dumps(body, separators=(",", ":")).encode()
    reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed", 503: "Service Unavailable"}[status]
    head = (
        f"HTTP/1.1 {status} {reason}\r\ncontent-type: application/json\r\ncontent-length: {len(payload)}\r\n"
        "cache-control: no-store\r\nconnection: close\r\n\r\n"
    )
    return head.encode() + payload


async def start(host: str, port: int, reasons: Callable[[], Awaitable[list[str]]]) -> asyncio.Server:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_SECONDS)
            method, path, *_ = head[:MAX_HEAD_BYTES].decode("latin-1").split(" ", 2)
            if path not in ("/health/live", "/health/ready"):
                response = _response(404, {"code": "not_found"})
            elif method != "GET":
                response = _response(405, {"code": "method_not_allowed"})
            elif path == "/health/live":
                response = _response(200, {"status": "live"})
            else:
                found = await reasons()
                response = _response(503, {"status": "not_ready", "reasons": found}) if found else _response(200, {"status": "ready"})
            writer.write(response)
            await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError, ConnectionError):
            pass
        finally:
            writer.close()

    return await asyncio.start_server(handle, host, port, limit=MAX_HEAD_BYTES)
```

- [ ] **Step 4: The server and the process**

Create `src/gateway_control/distributor/server.py`:

```python
"""The distributor process (C2 spec §5.2, §7): gRPC server, stream handling and lifecycle.

Startup: open the pool (min 2, max 5); mark every node disconnected; drain the outbox backlog;
LISTEN; bind gRPC with a required client certificate; serve health. Shutdown closes every stream
with `UNAVAILABLE shutting_down`.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from uuid import UUID

import grpc

from gateway_control.distributor import sessions
from gateway_control.distributor.health import start as start_health
from gateway_control.distributor.identity import IdentityInvalid, PeerIdentity, peer_identity
from gateway_control.distributor.outbox_consumer import OutboxConsumer
from gateway_control.distributor.sessions import Close, Session, SessionRegistry, missing_for
from gateway_control.distributor.snapshots import SetSnapshot
from gateway_control.distributor.status import SEEN_FLUSH_SECONDS, StatusWriter
from gateway_control.logs import log
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc
from gateway_control.settings import Settings
from gateway_control.store import node_identities as identities_store
from gateway_control.store import node_status as status_store
from gateway_control.store.pool import Database

POOL_MIN = 2
POOL_MAX = 5
RECEIVE_CAP_BYTES = 256 * 1024
SEND_CAP_BYTES = 8 * 1024 * 1024
REGISTRY_RECHECK_SECONDS = 60.0
SHUTDOWN_GRACE_SECONDS = 1.0


class Distributor:
    """`listen=False` is the consumer's test hook: no LISTEN connection, only the 5 s poll."""

    def __init__(self, settings: Settings, *, listen: bool = True) -> None:
        assert settings.distributor is not None
        self.settings = settings
        self.config = settings.distributor
        self.db = Database(settings.dsn, min_size=POOL_MIN, max_size=POOL_MAX)
        self.sessions = SessionRegistry()
        self.status = StatusWriter(self.db)
        self.consumer = OutboxConsumer(self.db, settings.dsn, self.sessions.offer, on_registry=self._registry_changed, listen=listen)
        self.port: int | None = None
        self.health_port: int | None = None
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._server: grpc.aio.Server | None = None
        self._health: asyncio.Server | None = None

    async def start(self) -> None:
        await self.db.open()
        async with self.db.connection() as conn, conn.transaction():
            await status_store.disconnect_all(conn)
        await self.consumer.run_pass()
        self._tasks = [
            asyncio.create_task(self.consumer.run(self._stop)),
            asyncio.create_task(self._maintenance()),
        ]
        server = grpc.aio.server(
            options=[
                ("grpc.max_receive_message_length", RECEIVE_CAP_BYTES),
                ("grpc.max_send_message_length", SEND_CAP_BYTES),
            ]
        )
        rpc.add_ConfigurationServiceServicer_to_server(_Servicer(self), server)
        credentials = grpc.ssl_server_credentials(
            [(self.config.tls_key_file.read_bytes(), self.config.tls_cert_file.read_bytes())],
            root_certificates=self.config.client_ca_file.read_bytes(),
            require_client_auth=True,
        )
        self.port = server.add_secure_port(f"{self.config.host}:{self.config.port}", credentials)
        await server.start()
        self._server = server
        self._health = await start_health(self.config.health_host, self.config.health_port, self.ready_reasons)
        self.health_port = self._health.sockets[0].getsockname()[1]
        log("distributor_listening", port=self.port)

    async def ready_reasons(self) -> list[str]:
        reasons = []
        if not await self.db.ping():
            reasons.append("database_unavailable")
        if self._server is None or not self.port:
            reasons.append("listen_unavailable")
        return reasons

    async def stop(self) -> None:
        self._stop.set()
        self.sessions.close_all(grpc.StatusCode.UNAVAILABLE, "shutting_down")
        if self._server is not None:
            await self._server.stop(SHUTDOWN_GRACE_SECONDS)
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._health is not None:
            self._health.close()
            await self._health.wait_closed()
        await self.db.close()

    async def registered_set(self, node_id: str) -> UUID | None:
        async with self.db.connection() as conn, conn.transaction():
            return (await identities_store.sets_of(conn, [node_id])).get(node_id)

    async def recheck(self, node_ids: list[str]) -> None:
        """Closes the streams of nodes that are no longer registered to the set they were accepted for."""
        open_sessions = [self.sessions.by_node[n] for n in node_ids if n in self.sessions.by_node]
        if not open_sessions:
            return
        async with self.db.connection() as conn, conn.transaction():
            registered = await identities_store.sets_of(conn, [s.node_id for s in open_sessions])
        for session in open_sessions:
            if registered.get(session.node_id) != session.set_id:
                session.close(grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")

    def _registry_changed(self, node_id: str) -> None:
        task = asyncio.create_task(self.recheck([node_id]))
        self._tasks.append(task)

    async def _maintenance(self) -> None:
        """`last_seen_at` every 30 s; every open stream's registration every 60 s."""
        since_recheck = 0.0
        while not self._stop.is_set():
            await asyncio.sleep(SEEN_FLUSH_SECONDS)
            since_recheck += SEEN_FLUSH_SECONDS
            with contextlib.suppress(Exception):
                await self.status.flush_seen(list(self.sessions.by_node.values()))
                if since_recheck >= REGISTRY_RECHECK_SECONDS:
                    since_recheck = 0.0
                    await self.recheck(list(self.sessions.by_node))
            self._tasks = [t for t in self._tasks if not t.done()]


async def _refuse(context: grpc.aio.ServicerContext, code: grpc.StatusCode, details: str, peer: PeerIdentity | None) -> None:
    log(
        "stream_refused",
        level="warn",
        code=details,
        node_id=peer.node_id if peer else None,
        serial=peer.serial if peer else None,
        peer=context.peer(),
    )
    await context.abort(code, details)


class _Servicer(rpc.ConfigurationServiceServicer):
    def __init__(self, distributor: Distributor) -> None:
        self.d = distributor

    async def Connect(self, request_iterator, context: grpc.aio.ServicerContext):  # noqa: N802 (gRPC method name)
        d = self.d
        try:
            peer = peer_identity(context.auth_context())
        except IdentityInvalid:
            return await _refuse(context, grpc.StatusCode.UNAUTHENTICATED, "identity_invalid", None)
        set_id = await d.registered_set(peer.node_id)
        if set_id is None:
            return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, "node_not_registered", peer)
        try:
            first = await asyncio.wait_for(anext(request_iterator), sessions.HELLO_TIMEOUT_SECONDS)
        except TimeoutError:
            return await _refuse(context, grpc.StatusCode.INVALID_ARGUMENT, "hello_timeout", peer)
        except StopAsyncIteration:
            return await _refuse(context, grpc.StatusCode.INVALID_ARGUMENT, "hello_required", peer)
        if not first.HasField("hello"):
            return await _refuse(context, grpc.StatusCode.INVALID_ARGUMENT, "hello_required", peer)
        if first.hello.node_id != peer.node_id:
            return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, "node_id_mismatch", peer)
        if d.sessions.count_other(peer.node_id) >= sessions.MAX_STREAMS:
            return await _refuse(context, grpc.StatusCode.RESOURCE_EXHAUSTED, "too_many_streams", peer)
        session = Session(peer.node_id, set_id, peer, first.hello, context.peer())
        older = d.sessions.add(session)
        if older is not None:
            older.close(grpc.StatusCode.ABORTED, "superseded")
        code = "ok"
        try:
            if not await d.status.accepted(session):
                code = "node_not_registered"
                return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, code, peer)
            log("stream_opened", node_id=peer.node_id, set_id=set_id, serial=peer.serial, peer=context.peer())
            await context.send_initial_metadata(())
            await _run(d, session, request_iterator, context)
        except Close as close:
            code = close.details
            await context.abort(close.code, close.details)
        finally:
            d.sessions.remove(session)
            with contextlib.suppress(Exception):
                await d.status.closed(session.node_id)
            log("stream_closed", node_id=peer.node_id, code=code)


async def _offer(d: Distributor, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float | None:
    """Sends `snapshot` now (returns its apply deadline), keeps it as the waiting one, or drops it
    for an incompatible node."""
    missing = missing_for(snapshot, session.hello)
    await d.status.compatibility(session, missing)
    if missing:
        return None
    if session.in_flight is not None:
        session.waiting = snapshot
        return None
    return await _send(d, session, snapshot, context)


async def _send(d: Distributor, session: Session, snapshot: SetSnapshot, context: grpc.aio.ServicerContext) -> float:
    await context.write(snapshot.message())
    session.in_flight = snapshot
    await d.status.sent(session, snapshot)
    log("snapshot_sent", node_id=session.node_id, set_id=session.set_id, snapshot_id=snapshot.snapshot_id)
    return asyncio.get_running_loop().time() + sessions.APPLY_TIMEOUT_SECONDS


async def _run(d: Distributor, session: Session, request_iterator, context: grpc.aio.ServicerContext) -> None:
    loop = asyncio.get_running_loop()

    async def read() -> None:
        try:
            async for message in request_iterator:
                session.events.put_nowait(("message", message))
        finally:
            session.events.put_nowait(("eof", None))

    reader = asyncio.create_task(read())
    try:
        apply_deadline: float | None = None
        snapshot = await d.consumer.snapshot_for(session.set_id)
        if snapshot is not None:
            apply_deadline = await _offer(d, session, snapshot, context)
        now = loop.time()
        next_beat, idle_deadline, sequence = now + sessions.HEARTBEAT_SECONDS, now + sessions.IDLE_TIMEOUT_SECONDS, 0
        expiry = now + session.seconds_to_expiry()
        while True:
            deadline = min(next_beat, idle_deadline, expiry, apply_deadline or float("inf"))
            try:
                kind, value = await asyncio.wait_for(session.events.get(), max(0.0, deadline - loop.time()))
            except TimeoutError:
                now = loop.time()
                if now >= expiry:
                    raise Close(grpc.StatusCode.UNAUTHENTICATED, "certificate_expired") from None
                if apply_deadline is not None and now >= apply_deadline:
                    raise Close(grpc.StatusCode.DEADLINE_EXCEEDED, "apply_timeout") from None
                if now >= idle_deadline:
                    raise Close(grpc.StatusCode.UNAVAILABLE, "heartbeat_timeout") from None
                if now >= next_beat:
                    sequence += 1
                    await context.write(pb.ControlMessage(heartbeat=pb.Heartbeat(sequence=sequence)))
                    next_beat = now + sessions.HEARTBEAT_SECONDS
                continue
            if kind == "close":
                raise value
            if kind == "eof":
                return
            if kind == "snapshot":
                sent = await _offer(d, session, value, context)
                apply_deadline = sent or apply_deadline
                continue
            # A message from the node: any message resets the idle timer.
            idle_deadline = loop.time() + sessions.IDLE_TIMEOUT_SECONDS
            session.seen = True
            message: pb.NodeMessage = value
            if message.HasField("hello"):
                raise Close(grpc.StatusCode.INVALID_ARGUMENT, "unexpected_hello")
            if not message.HasField("apply_result"):
                continue
            result = message.apply_result
            in_flight = session.in_flight
            if in_flight is None or result.attempted_snapshot_id != in_flight.snapshot_id:
                log("apply_result_unexpected", level="warn", node_id=session.node_id, snapshot_id=result.attempted_snapshot_id[:128])
                continue
            await d.status.result(session, in_flight, result)
            ack = result.status == pb.APPLY_STATUS_ACK
            log(
                "apply_result",
                level="info" if ack else "warn",
                node_id=session.node_id,
                snapshot_id=in_flight.snapshot_id,
                status="ack" if ack else "nack",
                error_codes=sorted({e.code[:64] for e in result.errors})[:20],
            )
            session.in_flight, apply_deadline = None, None
            waiting, session.waiting = session.waiting, None
            if waiting is not None and waiting.snapshot_id != in_flight.snapshot_id:
                apply_deadline = await _send(d, session, waiting, context)
    finally:
        reader.cancel()


async def serve(settings: Settings) -> None:
    """Runs until SIGTERM or SIGINT."""
    distributor = Distributor(settings)
    await distributor.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    try:
        await stop.wait()
    finally:
        await distributor.stop()
```

In `src/gateway_control/cli.py`, replace the first line of the module docstring

```python
"""`gateway-control serve --config FILE` and `gateway-control migrate --config FILE [--check]`.
```

with

```python
"""`gateway-control serve --config FILE`, `gateway-control migrate --config FILE [--check]` and
`gateway-control distributor --config FILE` (C2).
```

replace `import argparse` with

```python
import argparse
import asyncio
```

replace

```python
    migrate_cmd.add_argument("--check", action="store_true", help="exit 1 if migrations are pending; change nothing")
    return parser
```

with

```python
    migrate_cmd.add_argument("--check", action="store_true", help="exit 1 if migrations are pending; change nothing")
    distributor = commands.add_parser("distributor", help="distribute snapshots to managed nodes over mTLS gRPC")
    distributor.add_argument("--config", required=True, type=Path)
    return parser
```

insert above `def main(argv: list[str] | None = None) -> int:`:

```python
def run_distributor(settings: Settings) -> int:
    """Exit 2 without a `distributor` section, 3 when the database is unreachable, the schema is
    behind or the listen address cannot be bound."""
    if settings.distributor is None:
        _error("distributor: the config file has no distributor section")
        return EXIT_USAGE
    status = check_schema(settings)
    if status != EXIT_OK:
        return status
    from gateway_control.distributor.server import serve
    from gateway_control.store.pool import DatabaseUnavailable

    try:
        asyncio.run(serve(settings))
    except DatabaseUnavailable:
        _error("database_unavailable: cannot connect to the database")
        return EXIT_UNAVAILABLE
    except RuntimeError:
        _error("listen_unavailable: cannot bind distributor.listen.address")
        return EXIT_UNAVAILABLE
    return EXIT_OK
```

and replace

```python
    if args.command == "migrate":
        return run_migrate(settings, check=args.check)
```

with

```python
    if args.command == "migrate":
        return run_migrate(settings, check=args.check)
    if args.command == "distributor":
        return run_distributor(settings)
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `.venv/bin/python -m pytest tests/test_distributor.py tests/test_cli.py -q`
Expected: all pass (`test_distributor.py`: 24 tests in about 50 s; the `listen=False` latency case waits for the 5 s poll).

Run: `.venv/bin/python -m pytest -q`
Expected: the whole suite passes with no warnings (warnings are errors: every grpc server and channel is closed by its fixture).

Run: `.venv/bin/gateway-control distributor --help`
Expected: usage with `--config`, exit 0.

- [ ] **Step 6: Commit**

```bash
git add python/control-plane/src/gateway_control/distributor/sessions.py python/control-plane/src/gateway_control/distributor/status.py python/control-plane/src/gateway_control/distributor/health.py python/control-plane/src/gateway_control/distributor/server.py python/control-plane/src/gateway_control/cli.py python/control-plane/tests/fake_node.py python/control-plane/tests/conftest.py python/control-plane/tests/test_distributor.py python/control-plane/tests/test_cli.py
git commit -m "feat(control-plane): serve mTLS snapshot streams from gateway-control distributor

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 12: End-to-end tests and CI

**Files:**
- Create: `python/control-plane/tests/pgcluster.py`
- Modify: `python/control-plane/tests/conftest.py` (the PostgreSQL section moves to `pgcluster.py`), `tests/integration/pki.py` (`issue_client`), `.github/workflows/control-plane.yml`, `.github/workflows/rust.yml`
- Create: `tests/integration/control_plane.py`, `tests/integration/fake_control_plane.py`
- Test: `tests/integration/test_fencing.py`, `tests/integration/test_distribution.py`

**Interfaces:**
- Consumes: everything above; the integration conftest (`REPO`, `admin_request`, `gatewayd_bin`, `make_config`, `backend`, fixtures `ca`, `echo`), `upstreams.{EchoServer, free_port}`; `python/control-plane/tests/{oidc_issuer,fake_node}.py`.
- Produces:
  - `python/control-plane/tests/pgcluster.py`: `@dataclass(frozen=True) PgServer(admin_dsn: str, started_here: bool = False)` with `dsn(dbname)`, `admin()`; `require_17(server)`, `pg_bin()`, `postgres_17()` (context manager), `create_database(server, template) -> str`, `drop_database(server, name)`.
  - `tests/integration/fake_control_plane.py`: `PAYLOAD_FORMAT`, `SET_ID`, `snapshot(document, *, epoch=1, generation=1, set_id=SET_ID, source_id=None, sha256=None, required=("routing", "managed"), secrets=()) -> pb.Snapshot`, `class FakeControlPlane(ca, server)` with `port`, `send(snapshot)`, `close_stream()`, `hello()`, `result()`, `stop()`.
  - `tests/integration/control_plane.py`: `wait_for(condition, timeout, what)`, `private_dir(prefix)`, `class ControlPlane(pg, workdir, ca)` (`port`, `dsn`, `call`, `create_set`, `register`, `publish -> (generation, monotonic time)`, `nodes`, `node`, `start_distributor`, `kill_distributor`, `distributor_log`, `stop`), `class ManagedNode(ca, node_id, endpoint_port, *, issued=None)` (`socket`, `cert_file`, `key_file`, `log_path`, `proc`, `install(issued)`, `start`, `request`, `status`, `events`, `applied`, `metrics`, `signal`, `stop`, `restart`), `document(port, socket, backends, **spec)`.

- [ ] **Step 1: Share the PostgreSQL 17 starter**

Create `python/control-plane/tests/pgcluster.py`:

```python
"""PostgreSQL 17 for tests: `GATEWAY_CONTROL_TEST_DSN` (CI), else a throwaway `initdb` cluster on a
private Unix socket (no TCP port). Used by `tests/conftest.py` and, since C2, by the end-to-end
harness `tests/integration/control_plane.py`. A missing or non-17 server fails, never skips."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo


@dataclass(frozen=True)
class PgServer:
    admin_dsn: str
    started_here: bool = False  # True for the throwaway cluster started by `postgres_17` (Unix socket only)

    def dsn(self, dbname: str) -> str:
        return make_conninfo(self.admin_dsn, dbname=dbname)

    def admin(self) -> psycopg.Connection:
        return psycopg.connect(self.admin_dsn, autocommit=True, connect_timeout=10)


def require_17(server: PgServer) -> None:
    with server.admin() as conn:
        row = conn.execute("SHOW server_version_num").fetchone()
    assert row is not None
    if int(row[0]) // 10000 != 17:
        pytest.fail(f"PostgreSQL 17 is required; the test server reports server_version_num {row[0]}", pytrace=False)


def pg_bin() -> Path | None:
    if os.environ.get("PG_BIN"):
        return Path(os.environ["PG_BIN"])
    found = shutil.which("initdb")
    return Path(found).parent if found else None


@contextlib.contextmanager
def postgres_17() -> Iterator[PgServer]:
    dsn = os.environ.get("GATEWAY_CONTROL_TEST_DSN")
    if dsn:
        server = PgServer(dsn)
        require_17(server)
        yield server
        return
    bin_dir = pg_bin()
    if bin_dir is None or not (bin_dir / "initdb").is_file():
        pytest.fail(
            "PostgreSQL 17 not found. Install it (macOS: `brew install postgresql@17`, then "
            '`export PG_BIN="$(brew --prefix postgresql@17)/bin"`) or set GATEWAY_CONTROL_TEST_DSN.',
            pytrace=False,
        )
    # Unix socket paths are limited to about 104 bytes on macOS: keep the directory short.
    root = Path(tempfile.mkdtemp(prefix="gcpg-", dir="/tmp"))
    data, sockets = root / "data", root / "sock"
    sockets.mkdir(mode=0o700)
    try:
        subprocess.run(
            [bin_dir / "initdb", "-D", data, "-U", "postgres", "--auth=trust", "-E", "UTF8", "--no-locale"],
            check=True, capture_output=True, timeout=120,
        )
        subprocess.run(
            [bin_dir / "pg_ctl", "-D", data, "-l", root / "server.log", "-w", "-t", "60",
             "-o", f"-c listen_addresses='' -c unix_socket_directories={sockets} -c fsync=off", "start"],
            check=True, capture_output=True, timeout=90,
        )
        server = PgServer(f"host={sockets} port=5432 user=postgres dbname=postgres", started_here=True)
        require_17(server)
        yield server
    finally:
        subprocess.run([bin_dir / "pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"], capture_output=True, timeout=60)
        shutil.rmtree(root, ignore_errors=True)


def create_database(server: PgServer, template: str) -> str:
    name = "gc_" + uuid.uuid4().hex[:16]
    with server.admin() as conn:
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)))
    return name


def drop_database(server: PgServer, name: str) -> None:
    with server.admin() as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
```

In `python/control-plane/tests/conftest.py`:
- delete the class `PgServer` and the functions `_require_17`, `_pg_bin`, `_create_db` and `_drop_db` (they now live in `pgcluster.py`; if the merged `PgServer` has more fields than `admin_dsn` and `started_here`, add them to `pgcluster.PgServer` unchanged);
- replace the whole `pg` fixture with

```python
@pytest.fixture(scope="session")
def pg() -> Iterator[PgServer]:
    """GATEWAY_CONTROL_TEST_DSN (CI), else a throwaway cluster from initdb on a private Unix socket."""
    with postgres_17() as server:
        yield server
```

- replace every `_create_db(` with `create_database(` and every `_drop_db(` with `drop_database(`;
- add `from pgcluster import PgServer, create_database, drop_database, postgres_17` after `from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey`;
- remove the imports that are now unused: `import shutil`, `import subprocess`, `from dataclasses import dataclass`, `from psycopg import sql`, `from psycopg.conninfo import make_conninfo` (keep any the merged file still uses elsewhere: `grep -n "shutil\.\|subprocess\.\|@dataclass\|sql\.\|make_conninfo" tests/conftest.py` must print nothing for a removed one).

Run (from `python/control-plane/`): `.venv/bin/python -m pytest -q`
Expected: the whole suite passes (`from conftest import PgServer` in `test_migrations.py` still resolves).

- [ ] **Step 2: Write the end-to-end tests**

In `tests/integration/pki.py`, insert above `    def other_key(self, label: str) -> Path:` the same method as in Task 10:

```python
    def issue_client(
        self,
        label: str,
        uris: list[str],
        *,
        not_before: dt.datetime | None = None,
        not_after: dt.datetime | None = None,
    ) -> Issued:
        """A client certificate whose SANs are `uris` (node identities use
        `zaaf://node/<id>`), valid from `not_before` (default: 5 minutes ago)
        to `not_after` (default: in one day). The key file has mode 0600."""
        key = _key()
        now = dt.datetime.now(dt.timezone.utc)
        sans: list[x509.GeneralName] = [x509.UniformResourceIdentifier(uri) for uri in uris]
        builder = (
            x509.CertificateBuilder()
            .subject_name(_name(label))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before or now - dt.timedelta(minutes=5))
            .not_valid_after(not_after or now + dt.timedelta(days=1))
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
        )
        if sans:
            builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
        cert = builder.sign(self.key, hashes.SHA256())
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        issued.key_file.write_bytes(_key_pem(key))
        issued.key_file.chmod(0o600)
        return issued
```

Run: `diff tests/integration/pki.py python/control-plane/tests/pki.py`
Expected: no output (the copies stay identical).

Create `tests/integration/fake_control_plane.py`:

```python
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

import grpc
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc

from pki import Issued, TestCa

PAYLOAD_FORMAT = "gateway.example.org/v1alpha1+json"
SET_ID = "6f1c1b7e-2f0a-4c55-9d43-0d1f5a3b9e21"
HEARTBEAT_SECONDS = 10.0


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
) -> pb.Snapshot:
    """A snapshot of `document` that passes every envelope check unless an
    argument says otherwise."""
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
                if message is None:
                    await context.abort(grpc.StatusCode.UNAVAILABLE, "closed_by_test")
                await context.write(message)
        finally:
            self.fake._connected.clear()
            reader.cancel()


class FakeControlPlane:
    """Listens on 127.0.0.1:`port`; trusts client certificates from `ca`."""

    def __init__(self, ca: TestCa, server: Issued) -> None:
        self.hellos: queue.Queue[pb.Hello] = queue.Queue()
        self.results: queue.Queue[pb.ApplyResult] = queue.Queue()
        self._outbound: asyncio.Queue | None = None
        self._connected = threading.Event()
        self._loop = asyncio.new_event_loop()
        started = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ca, server, started), daemon=True)
        self._thread.start()
        started.wait(10)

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
        self.port = self._server.add_secure_port("127.0.0.1:0", credentials)
        await self._server.start()

    def _call(self, coroutine, timeout: float = 10):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(timeout)

    def send(self, message: pb.Snapshot, timeout: float = 30) -> None:
        """Writes `message` on the node's open stream (waits for one)."""
        assert self._connected.wait(timeout), "no node is connected"
        outbound = self._outbound
        self._call(outbound.put(pb.ControlMessage(snapshot=message)))

    def close_stream(self, timeout: float = 30) -> None:
        """Ends the open stream with UNAVAILABLE; the node reconnects."""
        assert self._connected.wait(timeout), "no node is connected"
        outbound = self._outbound
        self._call(outbound.put(None))

    def hello(self, timeout: float = 30) -> pb.Hello:
        return self.hellos.get(timeout=timeout)

    def result(self, timeout: float = 90) -> pb.ApplyResult:
        return self.results.get(timeout=timeout)

    def stop(self) -> None:
        self._call(self._server.stop(0))
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
```

Create `tests/integration/control_plane.py`:

```python
"""End-to-end harness for C2 (spec §11): the real control plane and real managed nodes.

- PostgreSQL 17 from `initdb` (or `GATEWAY_CONTROL_TEST_DSN`) and the fake OIDC issuer, reused
  from `python/control-plane/tests` (`pgcluster.py`, `oidc_issuer.py`, `fake_node.py`).
- `ControlPlane`: `gateway-control migrate`, `serve` (Admin API) and `distributor` as processes.
- `ManagedNode`: `gatewayd serve --managed` with a node certificate from the test CA.

Imported only by `test_distribution.py` and `test_fencing.py`, which run in the control-plane
venv (control-plane.yml); rust.yml ignores both.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from conftest import REPO, admin_request, gatewayd_bin
from pki import Issued, TestCa
from upstreams import free_port

sys.path.append(str(REPO / "python" / "control-plane" / "tests"))

from oidc_issuer import AUDIENCE, FakeIssuer, SigningKey  # noqa: E402
from pgcluster import PgServer, create_database, drop_database  # noqa: E402

GATEWAY_CONTROL = [sys.executable, "-m", "gateway_control"]
ADMIN_GROUP = "gc-admins"


def wait_for(condition: Callable[[], Any], timeout: float, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)


def private_dir(prefix: str) -> Path:
    """A short 0700 directory under /tmp (Unix socket paths are short; the admin socket refuses a
    world-writable parent)."""
    path = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp"))
    path.chmod(0o700)
    return path


class ControlPlane:
    def __init__(self, pg: PgServer, workdir: Path, ca: TestCa) -> None:
        self.pg = pg
        self.workdir = workdir
        self.database = create_database(pg, "template0")
        self.dsn = pg.dsn(self.database)
        self.key = SigningKey("rsa-1")
        self.issuer = FakeIssuer(ca, [self.key])
        server = ca.issue("distributor", ["127.0.0.1"])
        server.key_file.chmod(0o600)
        dsn_file = workdir / "dsn"
        dsn_file.write_text(self.dsn)
        dsn_file.chmod(0o600)
        self.api_port = free_port()
        # Fixed, so a restarted distributor is where the nodes' bootstraps point.
        self.port = free_port()
        self.config = workdir / "control-plane.json"
        self.config.write_text(json.dumps({
            "listen": {"address": f"127.0.0.1:{self.api_port}"},
            "database": {"dsn_file": str(dsn_file)},
            "gatewayd": {"binary": str(gatewayd_bin())},
            "oidc": {"issuer": self.issuer.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(self.issuer.ca_file)},
            "role_mapping": {"global": {ADMIN_GROUP: "admin"}},
            "distributor": {
                "listen": {"address": f"127.0.0.1:{self.port}"},
                "health_address": "127.0.0.1:0",
                "tls_cert_file": str(server.cert_file),
                "tls_key_file": str(server.key_file),
                "client_ca_file": str(ca.ca_file),
            },
        }))
        subprocess.run([*GATEWAY_CONTROL, "migrate", "--config", str(self.config)], check=True, capture_output=True, timeout=60)
        self.api = self._spawn("serve", "api.stderr")
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.api_port}", timeout=30)
        wait_for(self._api_ready, 30, "the Admin API")
        self.headers = {"Authorization": f"Bearer {self.issuer.token(self.key, 'root', groups=[ADMIN_GROUP])}"}
        self.distributor: subprocess.Popen[bytes] | None = None
        self.start_distributor()

    def _spawn(self, command: str, log: str) -> subprocess.Popen[bytes]:
        with open(self.workdir / log, "ab") as stderr:
            return subprocess.Popen([*GATEWAY_CONTROL, command, "--config", str(self.config)], stderr=stderr)

    def _api_ready(self) -> bool:
        try:
            return self.http.get("/health/ready").status_code == 200
        except httpx.HTTPError:
            return False

    def distributor_log(self) -> str:
        return (self.workdir / "distributor.stderr").read_text()

    def start_distributor(self) -> None:
        log = self.workdir / "distributor.stderr"
        before = log.read_text().count("distributor_listening") if log.exists() else 0
        self.distributor = self._spawn("distributor", "distributor.stderr")
        wait_for(lambda: self.distributor_log().count("distributor_listening") > before, 30, "the distributor")

    def kill_distributor(self) -> None:
        assert self.distributor is not None
        self.distributor.kill()
        self.distributor.wait(10)

    def stop(self) -> None:
        for process in (self.distributor, self.api):
            if process is not None and process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(10)
                except subprocess.TimeoutExpired:
                    process.kill()
        self.http.close()
        self.issuer.stop()
        drop_database(self.pg, self.database)

    # --- Admin API ------------------------------------------------------------------------------

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        return self.http.request(method, f"/api/v1{path}", headers={**self.headers, **kwargs.pop("headers", {})}, **kwargs)

    def create_set(self, name: str) -> str:
        response = self.call("POST", "/deployment-sets", json={"name": name})
        assert response.status_code == 201, response.text
        return response.json()["id"]

    def register(self, node_id: str, set_id: str) -> None:
        response = self.call("POST", "/node-identities", json={"node_id": node_id, "set_id": set_id})
        assert response.status_code == 201, response.text

    def publish(self, set_id: str, document: dict[str, Any]) -> tuple[int, float]:
        """Draft, validate and publish `document`; returns (generation, monotonic time of the 201)."""
        draft = self.call("GET", f"/deployment-sets/{set_id}/draft").json()
        put = self.call("PUT", f"/deployment-sets/{set_id}/draft", json={"document": document}, headers={"If-Match": f'"{draft["version"]}"'})
        assert put.status_code == 200, put.text
        checked = self.call("POST", f"/deployment-sets/{set_id}/draft/validate")
        assert checked.status_code == 200 and checked.json()["valid"], checked.text
        generation = self.call("GET", f"/deployment-sets/{set_id}").json()["generation"]
        published = self.call(
            "POST", f"/deployment-sets/{set_id}/publish", json={"draft_version": put.json()["version"]}, headers={"If-Match": f'"{generation}"'}
        )
        assert published.status_code == 201, published.text
        return published.json()["generation"], time.monotonic()

    def nodes(self, set_id: str) -> dict[str, Any]:
        response = self.call("GET", f"/deployment-sets/{set_id}/nodes")
        assert response.status_code == 200, response.text
        return response.json()

    def node(self, set_id: str, node_id: str) -> dict[str, Any]:
        return next(item for item in self.nodes(set_id)["items"] if item["node_id"] == node_id)


class ManagedNode:
    """`gatewayd serve --managed`; the identity files live in the node's own directory so tests can
    rotate them by rename."""

    def __init__(self, ca: TestCa, node_id: str, endpoint_port: int, *, issued: Issued | None = None) -> None:
        self.ca = ca
        self.node_id = node_id
        self.dir = private_dir("zgn-")
        self.cert_file, self.key_file = self.dir / "node.crt", self.dir / "node.key"
        self.install(issued or ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"]))
        self.socket = str(self.dir / "admin.sock")
        self.bootstrap = self.dir / "bootstrap.json"
        self.bootstrap.write_text(json.dumps({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": {"endpoint": f"https://127.0.0.1:{endpoint_port}"},
            "identity": {"certificate_file": str(self.cert_file), "private_key_file": str(self.key_file), "ca_file": str(ca.ca_file)},
            "admin": {"socket_path": self.socket},
            "telemetry": {"metrics_address": "127.0.0.1:0"},
        }))
        self.log_path = self.dir / "gatewayd.stderr"
        self.start()

    def install(self, issued: Issued) -> None:
        """Replaces the identity files by rename, as an operator rotating them would."""
        for source, target in ((issued.cert_file, self.cert_file), (issued.key_file, self.key_file)):
            staged = target.with_suffix(".new")
            staged.write_bytes(source.read_bytes())
            staged.chmod(0o600)
            os.replace(staged, target)

    def start(self) -> None:
        with open(self.log_path, "ab") as stderr:
            self.proc = subprocess.Popen([str(gatewayd_bin()), "serve", "--managed", str(self.bootstrap)], stderr=stderr)
        wait_for(lambda: self.request("GET", "/health/live")[0] == 200, 30, "the admin socket")

    def request(self, method: str, path: str) -> tuple[int, dict[str, Any]]:
        try:
            return admin_request(self.socket, method, path, timeout=10)
        except OSError:
            return 0, {}

    def status(self) -> dict[str, Any]:
        return self.request("GET", "/v1/status")[1]

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]

    def events(self, name: str) -> list[dict[str, Any]]:
        return [line for line in self.lines() if line.get("event") == name]

    def applied(self) -> list[dict[str, Any]]:
        return self.events("managed_apply")

    def metrics(self) -> str:
        started = self.events("managed_started")[-1]
        return httpx.get(f"http://{started['metrics_address']}/metrics", timeout=10).text

    def signal(self, signum: int) -> None:
        self.proc.send_signal(signum)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)  # Pingora's fast shutdown
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)

    def restart(self) -> None:
        self.stop()
        self.start()


def document(port: int, socket: str, backends: list[dict[str, Any]], **spec: Any) -> dict[str, Any]:
    """A servable native document for a managed node: one listener on `port`. The admin socket and
    metrics address are the node's (the bootstrap owns them; equal values log no warning)."""
    from conftest import make_config

    config = make_config(port, backends)
    config["spec"]["admin"]["socket_path"] = socket
    config["spec"].update(spec)
    return config
```

Create `tests/integration/test_fencing.py`:

```python
"""Node-side checks of C2 (spec §5.4, §6) with a real `gatewayd --managed` and a fake control plane
that sends crafted snapshots, plus a fence through the real control plane."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, wait_for
from fake_control_plane import SET_ID, FakeControlPlane, pb, snapshot
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import EchoServer, free_port

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
OTHER_SET = "0b7c2f61-2f5e-4c0a-8a0e-5e1b9d7f3c42"


@pytest.fixture
def fake(ca: TestCa) -> Iterator[FakeControlPlane]:
    server = FakeControlPlane(ca, ca.issue("fake-cp", ["127.0.0.1"]))
    yield server
    server.stop()


@pytest.fixture
def node(ca: TestCa, fake: FakeControlPlane) -> Iterator[ManagedNode]:
    managed = ManagedNode(ca, "edge-1", fake.port)
    assert fake.hello().node_id == "edge-1"
    yield managed
    managed.stop()


@pytest.fixture
def served(node: ManagedNode, fake: FakeControlPlane, echo: Any) -> tuple[ManagedNode, bytes, int]:
    """The node serving generation 1 (epoch 2) of a one-listener document."""
    port = free_port()
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
    fake.send(snapshot(data, epoch=2, generation=5))
    assert fake.result().status == ACK
    return node, data, port


def get(port: int) -> httpx.Response:
    return httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5)


def nack_code(fake: FakeControlPlane, message: pb.Snapshot) -> str:
    fake.send(message)
    result = fake.result()
    assert result.status == NACK, result
    return result.errors[0].code


def test_the_first_snapshot_is_applied_and_served(served: tuple[ManagedNode, bytes, int]) -> None:
    node, data, port = served
    assert get(port).status_code == 200
    status = node.status()
    assert status["managed"]["state"] == "active"
    assert status["managed"]["active"]["generation"] == 5
    assert status["config_sha256"] == hashlib.sha256(data).hexdigest()
    assert node.request("POST", "/v1/reload")[0] == 409


def test_fencing_rules_against_the_active_revision(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, port = served
    other = json.loads(data)
    other["spec"]["limits"]["max_in_flight"] = 7
    other_bytes = json.dumps(other).encode()
    assert nack_code(fake, snapshot(data, epoch=2, generation=4)) == "GENERATION_STALE"
    assert nack_code(fake, snapshot(data, epoch=1, generation=9)) == "EPOCH_STALE"
    assert nack_code(fake, snapshot(other_bytes, epoch=2, generation=5)) == "GENERATION_CONFLICT"
    assert node.events("generation_conflict")[-1]["incoming_sha256"] == hashlib.sha256(other_bytes).hexdigest()
    assert nack_code(fake, snapshot(data, epoch=3, generation=1, set_id=OTHER_SET)) == "SOURCE_CHANGED"
    assert node.status()["managed"]["active"]["generation"] == 5
    # A higher epoch is accepted at a lower generation.
    fake.send(snapshot(other_bytes, epoch=3, generation=1))
    assert fake.result().status == ACK
    assert node.status()["managed"]["active"] == {
        "source_id": f"control-plane:{SET_ID}", "epoch": 3, "generation": 1,
        "snapshot_id": f"{SET_ID}/3/1", "payload_sha256": hashlib.sha256(other_bytes).hexdigest(),
    }
    assert get(port).status_code == 200


def test_a_duplicate_is_acked_without_a_reload(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, _ = served
    reloads = lambda: re.findall(r'gatewayd_reload_total\{result="ok"\} (\d+)', node.metrics())  # noqa: E731
    before, reloaded = node.status(), reloads()
    fake.send(snapshot(data, epoch=2, generation=5))
    result = fake.result()
    assert (result.status, result.active_revision.generation) == (ACK, 5)
    after = node.status()
    assert (after["generation"], after["last_reload"]) == (before["generation"], before["last_reload"])
    assert reloads() == reloaded


def test_envelope_failures_are_nacked(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, _ = served
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, sha256=b"\x00" * 32)) == "PAYLOAD_DIGEST_MISMATCH"
    big = b" " * (4 * 1024 * 1024 + 1)
    assert nack_code(fake, snapshot(big, epoch=2, generation=6)) == "PAYLOAD_TOO_LARGE"
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, required=("routing", "unknown_cap"))) == "CAPABILITY_MISSING"
    canary = "zcanary-secret-" + hashlib.sha256(b"c2").hexdigest()[:12]
    secret = pb.SecretMaterial(secret_id="s", version="1", media_type="text/plain", value=canary.encode())
    assert nack_code(fake, snapshot(data, epoch=2, generation=6, secrets=(secret,))) == "SECRETS_UNSUPPORTED"
    assert canary not in node.log_path.read_text()
    assert canary not in json.dumps(node.status())
    assert node.status()["managed"]["active"]["generation"] == 5


def test_bootstrap_owned_fields_are_ignored_with_a_warning(served: tuple[ManagedNode, bytes, int], fake: FakeControlPlane) -> None:
    node, data, _ = served
    changed = json.loads(data)
    changed["spec"]["admin"]["socket_path"] = "/run/elsewhere/admin.sock"
    fake.send(snapshot(json.dumps(changed).encode(), epoch=2, generation=6))
    assert fake.result().status == ACK
    assert [e["pointer"] for e in node.events("managed_field_ignored")] == ["/spec/admin/socket_path"]
    assert node.request("GET", "/health/ready")[0] == 200


def test_a_bad_first_snapshot_is_nacked_and_the_node_keeps_waiting(node: ManagedNode, fake: FakeControlPlane, echo: Any) -> None:
    taken = EchoServer("busy")  # its port makes the listener unbindable
    try:
        busy_port = int(taken.address.rsplit(":", 1)[1])
        bad = json.dumps(document(busy_port, node.socket, [backend("echo-a", "127.0.0.1:9")])).encode()
        assert nack_code(fake, snapshot(bad, generation=1)) == "LISTENER_UNAVAILABLE"
    finally:
        taken.close()
    assert node.proc.poll() is None
    assert node.request("GET", "/health/ready") == (503, {"ready": False, "reasons": ["no_snapshot"]})
    port = free_port()
    good = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()
    fake.send(snapshot(good, generation=2))
    assert fake.result().status == ACK
    wait_for(lambda: node.request("GET", "/health/ready")[0] == 200, 10, "readiness")


# --- fence through the real control plane --------------------------------------------------------


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


def test_a_fence_moves_every_connected_node_to_the_new_epoch(pg: PgServer, tmp_path: Path, ca: TestCa, echo: Any) -> None:
    cp = ControlPlane(pg, tmp_path, ca)
    node = None
    try:
        set_id = cp.create_set("payments")
        cp.register("edge-1", set_id)
        node = ManagedNode(ca, "edge-1", cp.port)
        port = free_port()
        cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
        wait_for(lambda: cp.node(set_id, "edge-1")["converged"], 15, "convergence")
        fenced = cp.call("POST", f"/deployment-sets/{set_id}/fence")
        assert fenced.json()["epoch"] == 2
        wait_for(lambda: (cp.node(set_id, "edge-1")["active"] or {}).get("epoch") == 2, 15, "the new epoch")
        assert cp.nodes(set_id)["summary"]["converged"] == 1
        assert node.status()["managed"]["active"]["epoch"] == 2
        assert get(port).status_code == 200
    finally:
        if node is not None:
            node.stop()
        cp.stop()
```

Create `tests/integration/test_distribution.py`:

```python
"""C2 end to end (spec §11): a real `gatewayd --managed`, the real Admin API and the real
distributor against PostgreSQL 17 from `initdb`, with the test CA. Enroll, publish, ACK, NACK,
restart, reconnect, capabilities, rotation and the no-secrets proof."""

from __future__ import annotations

import json
import signal
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from conftest import REPO, backend
from control_plane import ControlPlane, ManagedNode, document, wait_for
from fake_node import FakeNode, apply_result, hello
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

from gateway_control.distributor.capabilities import NAMES


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
    started: list[ManagedNode] = []

    def start(node_id: str = "edge-1") -> ManagedNode:
        node = ManagedNode(ca, node_id, cp.port)
        started.append(node)
        return node

    yield start
    for node in started:
        node.stop()


@pytest.fixture
def fake_nodes(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    opened: list[FakeNode] = []

    def connect(node_id: str, **hello_fields: Any) -> FakeNode:
        cert = ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"])
        node = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello(node_id, **hello_fields))
        opened.append(node)
        return node

    yield connect
    for node in opened:
        node.close()


def upstream(port: int) -> str:
    response = httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5)
    assert response.status_code == 200, response.text
    return response.headers["x-upstream"]


def enrolled(cp: ControlPlane, *node_ids: str) -> str:
    set_id = cp.create_set("payments")
    for node_id in node_ids:
        cp.register(node_id, set_id)
    return set_id


def converged(cp: ControlPlane, set_id: str, node_id: str, generation: int) -> bool:
    item = cp.node(set_id, node_id)
    return bool(item["converged"]) and item["active"]["generation"] == generation


def test_before_any_publish_the_node_waits_without_listeners(cp: ControlPlane, start_node: Callable[..., ManagedNode]) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    wait_for(lambda: cp.node(set_id, "edge-1")["connected"], 15, "the node to connect")
    assert node.request("GET", "/health/ready") == (503, {"ready": False, "reasons": ["no_snapshot"]})
    status = node.status()
    assert (status["generation"], status["listeners"], status["managed"]["state"]) == (0, [], "waiting_for_snapshot")
    assert status["managed"]["control_plane"]["connected"] is True
    assert cp.nodes(set_id)["desired"]["generation"] == 0


def test_publish_reaches_three_nodes_within_two_seconds_and_traffic_switches(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1", "edge-2", "edge-3")
    node = start_node()
    others = {node_id: fake_nodes(node_id) for node_id in ("edge-2", "edge-3")}
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 3, 15, "three connected nodes")
    port = free_port()
    a, b = echo("echo-a"), echo("echo-b")
    for name, address, generation in (("echo-a", a.address, 1), ("echo-b", b.address, 2)):
        _, committed = cp.publish(set_id, document(port, node.socket, [backend(name, address)]))
        for node_id, other in others.items():
            snapshot = other.snapshot(timeout=5)
            assert snapshot.revision.generation == generation
            assert time.monotonic() - committed <= 2.0
            other.send(apply_result(node_id, snapshot))
        wait_for(lambda g=generation: converged(cp, set_id, "edge-1", g), 5, "the real node's ACK")
        assert time.monotonic() - committed <= 2.0 + 0.5  # 0.5 s for the polling of /nodes
        assert upstream(port) == name
        wait_for(lambda: cp.nodes(set_id)["summary"]["converged"] == 3, 5, "three ACKs")


def test_nacks_keep_the_old_config_and_show_their_pointer(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    a = echo("echo-a")
    broken_tls = backend("echo-a", a.address, tls={"enabled": True, "ca_file": "/nonexistent/upstream-ca.pem", "server_name": "echo.local"})
    # A bad first snapshot is NACKed and the node keeps waiting.
    cp.publish(set_id, document(port, node.socket, [broken_tls]))
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("status") == "nack", 15, "the NACK")
    error = cp.node(set_id, "edge-1")["last_result"]["errors"][0]
    assert error["pointer"] == "/spec/backends/0/tls/ca_file"
    assert node.proc.poll() is None
    assert node.request("GET", "/health/ready")[1]["reasons"] == ["no_snapshot"]
    # A valid one makes it ready.
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 15, "the first ACK")
    wait_for(lambda: node.request("GET", "/health/ready")[0] == 200, 10, "readiness")
    # A later failure keeps the active config serving.
    cp.publish(set_id, document(port, node.socket, [broken_tls]))
    wait_for(lambda: cp.node(set_id, "edge-1")["last_result"]["generation"] == 3, 15, "the second NACK")
    item = cp.node(set_id, "edge-1")
    assert (item["last_result"]["status"], item["active"]["generation"], item["converged"]) == ("nack", 2, False)
    assert upstream(port) == "echo-a"


def test_a_listener_change_is_restart_required_until_the_node_restarts(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    a = echo("echo-a")
    first_port, second_port = free_port(), free_port()
    cp.publish(set_id, document(first_port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    cp.publish(set_id, document(second_port, node.socket, [backend("echo-a", a.address)]))
    wait_for(lambda: cp.node(set_id, "edge-1")["last_result"]["generation"] == 2, 15, "the NACK")
    errors = cp.node(set_id, "edge-1")["last_result"]["errors"]
    assert [(e["code"], e["pointer"]) for e in errors] == [("RESTART_REQUIRED", "/spec/listeners/0/address")]
    assert upstream(first_port) == "echo-a"
    node.restart()
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 30, "convergence after the restart")
    wait_for(lambda: node.request("GET", "/health/ready")[0] == 200, 10, "readiness")
    assert upstream(second_port) == "echo-a"


def test_a_lost_distributor_keeps_the_node_serving_and_it_catches_up_with_the_newest(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    servers = {name: echo(name) for name in ("echo-a", "echo-b", "echo-c")}
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", servers["echo-a"].address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    cp.kill_distributor()
    wait_for(lambda: not node.status()["managed"]["control_plane"]["connected"], 40, "the node to notice")
    assert node.request("GET", "/health/ready")[0] == 200
    assert upstream(port) == "echo-a"
    for name in ("echo-b", "echo-c"):
        cp.publish(set_id, document(port, node.socket, [backend(name, servers[name].address)]))
    cp.start_distributor()
    wait_for(lambda: converged(cp, set_id, "edge-1", 3), 90, "convergence after the restart")  # backoff ≤ 60 s
    assert upstream(port) == "echo-c"
    applied = [e["snapshot_id"].rsplit("/", 1)[1] for e in node.applied()]
    assert "2" not in applied and applied.count("3") == 1


def test_a_node_registered_late_connects_at_once_after_sighup(cp: ControlPlane, start_node: Callable[..., ManagedNode]) -> None:
    set_id = cp.create_set("payments")
    node = start_node()
    wait_for(
        lambda: "node_not_registered" in (node.status()["managed"]["control_plane"]["last_error"] or "")
        and node.status()["managed"]["control_plane"]["next_attempt_at_ms"] - time.time() * 1000 > 3000,
        60,
        "a backoff of more than 3 s",
    )
    assert any(e["level"] == "error" for e in node.events("managed_disconnected"))
    cp.register("edge-1", set_id)
    sent = time.monotonic()
    node.signal(signal.SIGHUP)
    wait_for(lambda: node.status()["managed"]["control_plane"]["connected"], 3, "the reconnect")
    assert time.monotonic() - sent < 3


def test_mixed_capabilities(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1", "edge-2")
    node = start_node()
    lacking = fake_nodes("edge-2", capabilities=("routing", "managed", "reload"))
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    assert set(NAMES) <= set(node.status()["capabilities"])
    port = free_port()
    lua = json.loads((REPO / "examples" / "standalone" / "gateway-lua.json").read_text())
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["spec"]["plugins"] = lua["spec"]["plugins"]
    config["spec"]["lua_executor"] = lua["spec"]["lua_executor"]
    config["spec"]["plugin_root"] = str(REPO / "plugins" / "lua")
    config["spec"]["routes"][0]["plugin_ids"] = [lua["spec"]["plugins"][0]["id"]]
    cp.publish(set_id, config)
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the real node's ACK")
    lacking.no_snapshot(2.0)
    other = cp.node(set_id, "edge-2")
    assert (other["compatibility"], other["missing_capabilities"]) == ("incompatible", ["lua_plugins"])


def test_identity_rotation(cp: ControlPlane, start_node: Callable[..., ManagedNode], ca: TestCa, echo: Any) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    port = free_port()
    cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
    serial = lambda: cp.node(set_id, "edge-1")["certificate"]["serial"]  # noqa: E731
    first, pid = serial(), node.proc.pid
    failures: list[int] = []
    stop = threading.Event()

    def traffic() -> None:
        while not stop.is_set():
            try:
                code = httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5).status_code
            except httpx.HTTPError:
                code = 0
            if code != 200:
                failures.append(code)

    loop = threading.Thread(target=traffic)
    loop.start()
    try:
        # SIGHUP: a new stream with the new serial, same process, no traffic gap.
        node.install(ca.issue_client(f"edge-1-r1-{time.monotonic_ns()}", ["zaaf://node/edge-1"]))
        node.signal(signal.SIGHUP)
        second = wait_for(lambda: serial() != first and serial(), 15, "the new serial after SIGHUP")
        assert node.proc.pid == pid
    finally:
        stop.set()
        loop.join()
    assert failures == []
    # A bad pair (another node id, or a key that does not match) is refused and the old one kept.
    node.install(ca.issue_client(f"edge-2-{time.monotonic_ns()}", ["zaaf://node/edge-2"]))
    node.signal(signal.SIGHUP)
    wait_for(lambda: any(e["code"] == "IDENTITY_CHANGED" for e in node.events("identity_reload_failed")), 15, "the refused re-read")
    good = ca.issue_client(f"edge-1-r2-{time.monotonic_ns()}", ["zaaf://node/edge-1"])
    node.cert_file.write_bytes(good.cert_file.read_bytes())
    node.key_file.write_bytes(ca.issue_client(f"edge-1-k-{time.monotonic_ns()}", ["zaaf://node/edge-1"]).key_file.read_bytes())
    node.signal(signal.SIGHUP)
    wait_for(lambda: any(e["code"] == "IDENTITY_INVALID" for e in node.events("identity_reload_failed")), 15, "the mismatched key")
    wait_for(lambda: cp.node(set_id, "edge-1")["connected"], 15, "the reconnect with the old pair")
    assert serial() == second
    # Without SIGHUP, the next reconnect uses the files on disk.
    node.install(good)
    cp.kill_distributor()
    cp.start_distributor()
    wait_for(lambda: serial() not in (first, second), 90, "the serial after a reconnect")


def test_no_secret_reaches_logs_status_api_or_database(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
) -> None:
    set_id = enrolled(cp, "edge-1")
    node = start_node()
    canary = "zcanary" + format(time.monotonic_ns(), "x")
    port = free_port()
    config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    config["metadata"]["name"] = canary
    cp.publish(set_id, config)
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the ACK")
    key_pem = node.key_file.read_text().strip().splitlines()[1]
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        tables = json.dumps(
            [conn.execute(f"SELECT * FROM {table}").fetchall() for table in ("node_status", "audit_log")], default=str
        )
    places = {
        "distributor log": cp.distributor_log(),
        "node stderr": node.log_path.read_text(),
        "/v1/status": json.dumps(node.status()),
        "/nodes": json.dumps(cp.nodes(set_id)),
        "node_status and audit_log": tables,
    }
    for place, text in places.items():
        assert canary not in text, place
        assert key_pem not in text and "PRIVATE KEY" not in text, place
```

- [ ] **Step 3: Run them**

From the repository root, with the control-plane venv plus the integration requirements, PostgreSQL 17 and the C2 release binary:

```bash
cargo build --release --locked -p gatewayd
python/control-plane/.venv/bin/python -m pip install -r tests/integration/requirements.txt
export PG_BIN=/opt/homebrew/opt/postgresql@17/bin GATEWAYD_BIN=$PWD/target/release/gatewayd
python/control-plane/.venv/bin/python -m pytest tests/integration/test_fencing.py tests/integration/test_distribution.py -q
```

Expected: `16 passed` (7 fencing, 9 distribution) in well under 5 minutes. They cover: fencing rows against a real node, envelope NACKs, the secrets canary, bootstrap-owned fields, a bad first snapshot, fence through the real control plane; and before-publish waiting, publish → ACK on three nodes ≤ 2 s with traffic switching, NACKs with pointers keeping the old config, `RESTART_REQUIRED` until restart, distributor loss and catch-up with only the newest, late registration plus SIGHUP, mixed capabilities and the capability-name subset, identity rotation (SIGHUP, refused re-reads, next reconnect) and the no-secrets proof.

Run: `GATEWAYD_BIN=$PWD/target/release/gatewayd .venv-e2e/bin/python -m pytest tests/integration -q --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py`
Expected: the existing integration suite passes in the rust.yml venv, which has no `gateway_control`.

- [ ] **Step 4: CI**

In `.github/workflows/control-plane.yml`, add `- "tests/integration/**"` to both `paths:` lists, change `timeout-minutes: 30` to `timeout-minutes: 45`, and append after the `Tests (PostgreSQL 17, real gatewayd)` step:

```yaml
      - name: End-to-end distribution tests (real gatewayd --managed, Admin API, distributor)
        env:
          GATEWAY_CONTROL_TEST_DSN: "host=127.0.0.1 port=5432 user=postgres password=ci-only-password dbname=postgres"
          GATEWAYD_BIN: ${{ github.workspace }}/target/release/gatewayd
        run: |
          python/control-plane/.venv/bin/python -m pip install --disable-pip-version-check -r tests/integration/requirements.txt
          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
```

In `.github/workflows/rust.yml`, replace

```yaml
          .venv-e2e/bin/python -m pytest tests/integration -q
```

with

```yaml
          # The two distribution files need PostgreSQL and run in control-plane.yml.
          .venv-e2e/bin/python -m pytest tests/integration -q \
            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
```

Run: `grep -n "uses: \|persist-credentials\|timeout-minutes\|contents: read" .github/workflows/control-plane.yml .github/workflows/rust.yml`
Expected: only the pinned `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1`, `persist-credentials: false`, `contents: read`, and `timeout-minutes: 45` / `timeout-minutes: 60`.

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/tests/pgcluster.py python/control-plane/tests/conftest.py tests/integration/pki.py tests/integration/fake_control_plane.py tests/integration/control_plane.py tests/integration/test_fencing.py tests/integration/test_distribution.py .github/workflows/control-plane.yml .github/workflows/rust.yml
git commit -m "test: run managed gatewayd against the real control plane end to end

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 13: Documentation and the final check

**Files:**
- Modify: `README.md`, `python/control-plane/README.md`, `docs/PROJECT_STRUCTURE.md`

**Interfaces:**
- Consumes: the behaviour of Tasks 1–12.
- Produces: operator documentation of managed mode (DoD of spec §14).

- [ ] **Step 1: `README.md` (gatewayd)**

Insert above `### Known limitations`:

````markdown
### Managed mode (C2)

`gatewayd serve --managed /etc/gateway/bootstrap.json` takes its routes and listeners from the control plane instead of a file. `serve` takes exactly one of `--config` and `--managed`. `gatewayd check --managed FILE [--output json]` validates the bootstrap and loads the identity without any network access.

The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](contracts/config/managed-bootstrap-v1alpha1.schema.json), at most 64 KiB) holds only the control-plane endpoint, the identity files, the admin socket and the metrics address:

```json
{
  "apiVersion": "gateway.example.org/v1alpha1",
  "kind": "ManagedBootstrap",
  "control_plane": { "endpoint": "https://control.example.internal:8471" },
  "identity": {
    "certificate_file": "/etc/gateway/node.crt",
    "private_key_file": "/etc/gateway/node.key",
    "ca_file": "/etc/gateway/control-plane-ca.pem"
  },
  "admin": { "socket_path": "/run/gateway/admin.sock" },
  "telemetry": { "metrics_address": "127.0.0.1:9090" }
}
```

- **Identity.** The operator's CA issues the node certificate; its single URI SAN `zaaf://node/<node-id>` (`^[a-z0-9][a-z0-9-]{0,62}$`) is the node id. The key file must not be readable by every user. `control_plane.server_name` (default: the endpoint host) is verified in the distributor's certificate against `ca_file`, the only trust store. An admin registers the node id to a deployment set (`python/control-plane/README.md`); an unregistered node is refused and keeps retrying. Exit codes: unreadable bootstrap 3; invalid bootstrap 1 `BOOTSTRAP_INVALID`; unreadable identity 3 `IDENTITY_UNAVAILABLE`; unusable identity 1 `IDENTITY_INVALID`. An expired or not-yet-valid certificate only logs `identity_expired`.
- **Rotation without restart.** Replace the certificate and key files (write new files, then rename them into place). The node re-reads them at every connection attempt; `systemctl reload` (`ExecReload=/bin/kill -HUP $MAINPID` in the managed unit) re-reads them at once and reconnects; at the latest the distributor closes the stream when the old certificate's `notAfter` passes. A re-read that fails, or names another node id (`IDENTITY_CHANGED`), logs `identity_reload_failed` and keeps the old pair. SIGHUP never reloads configuration in managed mode.
- **Startup and readiness.** systemd `READY=1` is sent once the admin socket is up: "started" means the process is up. Traffic readiness is `GET /health/ready`, 503 `{"ready":false,"reasons":["no_snapshot"]}` until the first snapshot is serving; no listener is bound before. A first snapshot that fails (for example an unbindable listener) is NACKed and the node keeps waiting instead of exiting. SIGTERM or SIGINT before the first snapshot exits 0 within 1 s.
- **Snapshots.** Later snapshots go through the same reload pipeline as `POST /v1/reload` (which a managed node refuses with 409 `MANAGED_MODE`). The bootstrap owns `spec.admin.socket_path` and `spec.telemetry.metrics_address`: different snapshot values are ignored with a `managed_field_ignored` warning.
- **Restart-required changes.** A change of any listener id, address, protocol, `http2` or TLS certificate/key path is always NACKed `RESTART_REQUIRED` and the active config keeps serving; the deployment set's nodes view lists it in `last_result.errors`. Restart the node to apply it: it then receives the newest snapshot as its first and binds the new listeners.
- **Fencing.** A node refuses a snapshot from another deployment set (`SOURCE_CHANGED`), an older epoch (`EPOCH_STALE`), an older generation (`GENERATION_STALE`) or the same generation with other content (`GENERATION_CONFLICT`, logged as `generation_conflict`); the same revision again is acknowledged without a reload. The active revision is held in memory: after a restart any valid snapshot is accepted.
- **Control-plane outage.** The node keeps serving its active configuration with no time limit and stays ready; it reconnects with exponential backoff (1 s doubling to 60 s, with jitter). A restart while the control plane is down leaves it at `no_snapshot` until it connects.
- **Status and metrics.** `/v1/status` adds `managed` (`node_id`, `deployment_set_id`, `state`, `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active`, `last_apply`, `identity{serial, not_after_ms, loaded_at_ms}`; `null` in standalone mode), and the capability list includes `managed`. Metrics: `gatewayd_managed_connected`, `gatewayd_managed_epoch`, `gatewayd_managed_generation`, `gatewayd_managed_apply_total{result="ack|nack"}`, `gatewayd_managed_reconnects_total`.
- **One TLS library.** The control-plane client uses OpenSSL like the data plane; `scripts/check-tls-backend.sh` fails CI if another TLS stack enters `gatewayd`'s dependency tree.

````

In the first code block of `## Test`, replace the line `.venv-e2e/bin/python -m pytest tests/integration -q` with these lines:

```sh
ZAAF_INTEROP_PYTHON=$PWD/.venv-e2e/bin/python cargo test --locked -p gateway-distribution --test interop -- --ignored
.venv-e2e/bin/python -m pytest tests/integration -q \
  --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
scripts/check-tls-backend.sh
cargo run --locked -p proto-gen && git diff --exit-code -- crates/gateway-distribution/src/proto
```

and add this paragraph right after that code block:

```markdown
The managed-mode end-to-end tests (`tests/integration/test_distribution.py`, `test_fencing.py`) need PostgreSQL 17 and the control plane; see [python/control-plane/README.md](python/control-plane/README.md).
```

In `## Layout`, insert after the `crates/gateway-config/` row:

```markdown
| `crates/gateway-distribution/` | Managed mode client: bootstrap, node identity, OpenSSL connector for tonic, envelope and fencing checks, backoff (no Pingora) |
```

and after the `crates/gateway-telemetry/` row:

```markdown
| `tools/proto-gen/` | Regenerates the checked-in Rust code for `contracts/proto` (not shipped) |
| `python/control-plane/` | `gateway-control`: Admin API (C1) and the snapshot distributor (C2) |
| `scripts/` | `check-tls-backend.sh` (one TLS backend for `gatewayd`) |
```

- [ ] **Step 2: `python/control-plane/README.md`**

Replace the title line `# ZAAF Gracia control plane (C1)` with `# ZAAF Gracia control plane`. Insert above `## Development and tests`:

````markdown
## Distributor (C2)

`gateway-control distributor --config FILE` runs beside `serve`, with the same config file and
database (schema version 2: run `gateway-control migrate` first). Exactly one distributor per
installation. Exit codes: 0 ok; 2 invalid config or no `distributor` section; 3 database
unreachable within 10 s, schema behind, or the listen address unusable.

```json
"distributor": {
  "listen": {"address": "0.0.0.0:8471"},
  "tls_cert_file": "/etc/gateway-control/distributor.crt",
  "tls_key_file": "/etc/gateway-control/distributor.key",
  "client_ca_file": "/etc/gateway-control/node-ca.pem",
  "health_address": "127.0.0.1:8472"
}
```

- `listen.address` (default `127.0.0.1:8471`) is always TLS with a required client certificate
  from `client_ca_file`, the operator CA that issues node certificates. The key file mode must be
  0600 or 0400. `serve` ignores this section.
- `health_address` (default `127.0.0.1:8472`): plain HTTP `GET /health/live` and
  `GET /health/ready` (503 with `reasons[]` from `database_unavailable`, `listen_unavailable`).
- A node's identity is its certificate's single URI SAN `zaaf://node/<node-id>`; its deployment
  set comes only from the node registry. On connect it gets the set's newest snapshot; publishes
  reach every connected, compatible node within 2 s (`LISTEN`/`NOTIFY`, with a 5 s poll as a
  fallback). One snapshot at a time is unacknowledged; nodes answer ACK or NACK.
- Logs are JSON lines on stderr (`stream_opened`, `stream_refused`, `stream_closed`,
  `snapshot_sent`, `apply_result`, `outbox_processed`, `revision_digest_mismatch`); never a
  payload, certificate, key or DSN.
- Revocation: deleting a registration closes the node's stream within a second, but there is no
  CRL or OCSP; issue node certificates valid for at most 30 days.

## Node registration

Admins of a deployment set register its nodes (every change is audited):

| Method and path | Notes |
|---|---|
| `GET /api/v1/node-identities?set_id=&after=&limit=` | nodes of the sets where you are admin; `limit` ≤ 500, `next_after` |
| `POST /api/v1/node-identities` | `{node_id, set_id, description?}` → 201; 409 `node_identity_exists` |
| `GET /api/v1/node-identities/{node_id}` | 404 `node_identity_not_found` |
| `PUT /api/v1/node-identities/{node_id}` | `{set_id, description}`; another `set_id` is 409 `node_identity_set_immutable` |
| `DELETE /api/v1/node-identities/{node_id}` | 204; the node's live stream is closed, it keeps serving its active config |

To move a node to another set: `DELETE`, `POST` with the new set, then restart the node.

## Fencing

`POST /api/v1/deployment-sets/{id}/fence` (admin) raises the set's epoch to
`max(current, highest epoch any node of the set reported) + 1` and resends the newest snapshot
with it. Use it after restoring a database backup that lost revisions: nodes refuse re-used
generations under the old epoch, and accept the restored history under the new one. 200
`{set_id, epoch, previous_epoch}`; 503 `set_busy` with `Retry-After: 1` while a publish holds the
set.

## The nodes view

`GET /api/v1/deployment-sets/{id}/nodes?after=&limit=` (viewer) returns `desired` (`set_id`,
`epoch`, `generation`, `content_sha256` of the current revision), `summary` (`registered`,
`connected`, `converged`, `nacked`) and per node: `connected` (a heartbeat within 90 s),
`runtime_version`, `capabilities`, `compatibility` and `missing_capabilities`,
`certificate{serial, not_after}`, `active`, `converged` and `last_result{status, epoch,
generation, at, errors[]}`. A `RESTART_REQUIRED` error means the node must be restarted to apply
a listener change.

````

Append to `## Development and tests`:

````markdown

Generated gRPC code lives in `src/gateway_control/proto/` and is checked in; after a change to
`contracts/proto`, run `scripts/gen_proto.sh` (CI fails when it drifts). The managed-mode
end-to-end tests run a real `gatewayd --managed`, `gateway-control serve` and `distributor`:

```sh
.venv/bin/python -m pip install -r ../../tests/integration/requirements.txt
cd ../.. && GATEWAYD_BIN=$PWD/target/release/gatewayd \
  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
```
````

- [ ] **Step 3: `docs/PROJECT_STRUCTURE.md`**

In the tree, replace

```text
│   ├── gateway-config/{Cargo.toml,src/,tests/,README.md}
```

with

```text
│   ├── gateway-config/{Cargo.toml,src/,tests/,README.md}
│   ├── gateway-distribution/{Cargo.toml,src/,tests/}  # C2 managed client
```

replace

```text
│   ├── config/lua-plugin-v1.schema.json
```

with

```text
│   ├── config/lua-plugin-v1.schema.json
│   ├── config/managed-bootstrap-v1alpha1.schema.json
```

and replace

```text
├── tools/check_blueprint.py
```

with

```text
├── tools/{check_blueprint.py,proto-gen/}
├── scripts/check-tls-backend.sh
```

In the module table, insert after the `| Runtime | ...` row:

```text
| Distribution | `crates/gateway-distribution/src/{bootstrap,identity,connector,client,envelope,fence,backoff,status}.rs`, `apps/gatewayd/src/managed.rs` | C2: managed node; tonic over the OpenSSL connector, no Pingora; applies snapshots through the `Apply` trait |
```

Replace the `| CP | ...` row with:

```text
| CP | `python/control-plane/pyproject.toml`, `python/control-plane/src/gateway_control/{app,cli,settings,services,auth,rbac,validate,publish,nodes,audit,problems,logs}.py`, `python/control-plane/src/gateway_control/store/{pool,sets,drafts,validations,revisions,roles,audit,outbox,migrate,epochs,node_identities,node_status}.py`, `python/control-plane/src/gateway_control/distributor/{server,sessions,identity,outbox_consumer,snapshots,capabilities,status,health}.py` | C1: admin API, OIDC/RBAC, draft/validasi/publish, audit dan outbox; C2: registry node, fence, nodes view dan distributor mTLS gRPC; plugin tidak berjalan di proses ini |
```

Replace the `| CP schema | ...` row with:

```text
| CP schema | `python/control-plane/src/gateway_control/migrations/{0001_initial,0002_distribution}.sql` | C1: deployment set, draft, validasi, revision, audit, outbox dan role override; C2: set_epochs, node_identities, node_status |
```

Replace the `| Generated contracts | ...` row with:

```text
| Generated contracts | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` (`cargo run -p proto-gen`), `python/control-plane/src/gateway_control/proto/` (`scripts/gen_proto.sh`) | Dihasilkan dari `contracts/proto`, di-commit, diperiksa drift di CI |
```

- [ ] **Step 4: Final verification**

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
scripts/check-tls-backend.sh
cargo run --locked -p proto-gen && git diff --exit-code -- crates/gateway-distribution/src/proto
(cd python/control-plane && scripts/gen_proto.sh && git diff --exit-code -- src/gateway_control/proto)
cargo build --release --locked -p gatewayd
ZAAF_INTEROP_PYTHON=$PWD/.venv-e2e/bin/python cargo test --locked -p gateway-distribution --test interop -- --ignored
.venv-e2e/bin/python -m pytest tests/integration -q --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
(cd python/control-plane && .venv/bin/python -m pytest -q)
GATEWAYD_BIN=$PWD/target/release/gatewayd python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
git diff main -- contracts/proto | grep '^[-+][^-+]' | grep -v '^[-+][[:space:]]*//'
```

Expected: every command passes; the last prints nothing (comment-only proto change).

- [ ] **Step 5: Commit**

```bash
git add README.md python/control-plane/README.md docs/PROJECT_STRUCTURE.md
git commit -m "docs: document managed mode, the distributor, node registration and fencing

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## Self-review against the spec

- **§1 decisions:** operator-provisioned certificates, SAN identity, registry, refusal of unregistered nodes (Tasks 2, 9, 11); `--managed` with a bootstrap that owns only endpoint, identity, admin socket and metrics (Tasks 2, 6); canonical C1 bytes as payload with `content_sha256` (Tasks 10, 11); `RESTART_REQUIRED` always NACKed (Tasks 4, 6, 12); one distributor process beside the Admin API (Task 11); NOTIFY plus 5 s poll with both latency bounds asserted (Tasks 10, 11, 12); fencing with a stored epoch changed only by `fence` (Tasks 3, 8, 9); heartbeats 10/30 s (Tasks 5, 11); backoff and newest-on-reconnect (Tasks 3, 5, 12); tonic without TLS features over OpenSSL, CI guard (Task 1, decision 1); checked-in generated code with drift checks (Tasks 1, 7); comment-only proto (Task 1 Step 3, Task 13 Step 4).
- **§2 layout:** every module the spec lists exists (`bootstrap`, `identity`, `connector`, `client`, `envelope`, `fence`, `backoff` plus `status`; `managed.rs`; the `reload.rs`/`restart.rs` changes; `start_telemetry(address, level)`; `tools/proto-gen`; the Python `distributor/{__init__,server,identity,sessions,outbox_consumer,snapshots,capabilities,status,health}.py`, `nodes.py`, the three stores, `0002_distribution.sql`, the generated Python code; the schema; the three `tests/integration` files). Extra helpers are listed in decision 13.
- **§3 node:** CLI rules and `check --managed` (Task 6); bootstrap schema and every pointer rule (Task 2); exit codes (Tasks 2, 6, `managed_cli.rs`); identity rules, rotation by reconnect, SIGHUP and expiry, `IDENTITY_CHANGED`, `identity_reload_failed`, status identity fields (Tasks 2, 5, 6, 11, 12); startup steps 1–6, `READY=1`, `no_snapshot`, 409 `MANAGED_MODE`, exit 0 within 1 s, bad first snapshot NACK, ACK after readiness (Tasks 6, 12); later snapshots through `apply_bytes` on `managed-apply` and the outcome mapping (Tasks 4, 6); local generation versus `managed.active` and `config_sha256` = payload sha (Tasks 6, 12); bootstrap-owned fields and `managed_field_ignored` (Tasks 4, 6, 12); readiness reasons, `/v1/status.managed`, 12 capabilities, the five metrics (Task 6).
- **§4 gRPC client:** option B with `=` pins and no `tls*` feature, the connector rules, `managed-client` runtime, caps (Tasks 1, 5); CI guard (Tasks 1, 6); fallback (decision 2).
- **§5 protocol:** every field use of §5.1 (Tasks 3, 5, 10, 11); the sequence and every refusal with its status (Task 11 tests); newest-at-once, heartbeats-only without a revision, one in flight, 120 s apply timeout, unexpected results ignored, second Hello (Task 11); live closes for deletion (≤ 1 s NOTIFY, 60 s re-check), expiry, shutdown (Task 11); heartbeats and idle timeouts both sides (Tasks 5, 11); all NACK codes of §5.4 (Tasks 3, 6, 12); comment-only proto (Task 1).
- **§6 fencing:** every row (Task 3 unit test, Task 12 real node), duplicate ACK without reload (Task 12), conflict event with both hashes (Tasks 5, 12), in-memory active revision; epoch storage, fence formula with the reported-epoch `max` (Tasks 8, 9).
- **§7 distributor:** CLI and exit codes (Task 11), config keys and defaults, key mode (Task 7), fixed constants (Task 11), pool 2/5 plus LISTEN, startup order (Task 11); auth via `x509_pem_cert`, scope only from the registry, `stream_refused` fields, 60 s re-check (Tasks 10, 11); wake-up, pass, `delivered_at` before fan-out, digest mismatch, epoch re-read, both latency bounds (Tasks 10, 11, 12); compatibility and `missing_capabilities`, no version gate, status writes, 30 s `last_seen_at` flush, logs and what they never contain (Tasks 10, 11, 12).
- **§8 data:** the three tables, backfill, triggers, cascade, schema version 2 for `serve` and `distributor` (Task 8; `check_schema` already requires every shipped migration).
- **§9 Admin API:** every route, RBAC order, paging, problem codes, `fence` transaction with `set_busy`, nodes view with the 90 s rule and `converged`, audit actions and the allow-list, `description` never audited (Task 9).
- **§10 reconnect:** schedule, resets on a 60 s stream and on SIGHUP, refusals at `error`, keep serving with no TTL, `managed_connected` 0 (Tasks 3, 5, 12).
- **§11 tests:** fixtures (PostgreSQL 17 from `initdb` or DSN, fake issuer, runtime CA and an untrusted one, real `gatewayd`, `fake_control_plane.py`); every row of the table — refusals and live closes (Task 11), fencing with a real node (Task 12), apply cases (Tasks 6, 12), startup (Tasks 6, 12), distribution incl. `LISTEN` disabled, five publishes while in flight, `delivered_at`, digest corruption, apply timeout (Tasks 10–12), reconnect incl. backoff bounds with a seeded RNG and injected open time (Tasks 3, 12), mixed capabilities and the name subset (Tasks 11, 12), rotation (Task 12), Admin API and migration (Tasks 8, 9), E2E (Task 12), no secrets (Tasks 11, 12); Rust unit tests for fencing, envelope, backoff, SAN, bootstrap schema, managed `restart_required` (Tasks 2–4).
- **§12 CI:** control-plane.yml triggers, gatewayd build, Python suite, the two E2E files, Python drift (Tasks 7, 12); rust.yml guard, Rust drift, `--ignore` of the E2E files, the interop proof (Tasks 1, 12); hardening kept and `timeout-minutes` on every job.
- **§13–14:** nothing out of scope is built; the READMEs document managed mode, bootstrap, rotation, `RESTART_REQUIRED`, readiness, the `distributor` section, registration, `fence` and the nodes view; `PROJECT_STRUCTURE.md` matches §2 (Task 13). The final whole-branch review is the executing workflow's last step.
- **Placeholder scan:** no TBD/TODO; every code step carries the full file, the exact patch or the exact old/new text. The only values read at execution time are the crate publication dates (checked by a script against a fixed cut-off, with the expected pins given).
- **Type consistency:** names in each Interfaces block match their definitions and later uses — `ssl_connector`/`OpenSslConnector` (1 → 5), `Bootstrap`/`Identity`/`load_trust` (2 → 5, 6), `RevisionKey`/`VerifiedSnapshot`/`ApplyFailure`/`Fence` (3 → 5, 6), `apply_bytes`/`new_managed`/`Trigger::Managed` (4 → 6), `ManagedStatus`/`Apply`/`ApplyOutcome`/`Events`/`ClientHandle::{reconnect_now, shutdown}` (5 → 6), `register_node`/`publish_document`/`RunningDistributor`/`connect_node` (9–11 → 11, 12), `epochs.for_sets` (9 → 10), `node_identities.sets_of` and the `node_status` writes (9 → 11), `outbox.claim(after=)` (10), `capabilities.NAMES` (10 → 12), `FakeNode`/`hello`/`apply_result` (11 → 12), `pgcluster.postgres_17`/`create_database` (12). The whole plan was materialised and every test listed above passed while planning (decision 1).
