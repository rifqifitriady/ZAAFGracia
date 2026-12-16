# Control Plane C3b (node: disk cache, offline restart, staleness, readiness endpoint, allowed roots) Implementation Plan

**Goal:** Make a managed `gatewayd` safe to run without its control plane: it keeps a disk copy of its last ACKed snapshot and its fencing state, waits up to 15 s for the control plane at startup and then serves the cache, enforces a set's opt-in staleness limit with 503 `config_stale`, confines snapshot file paths to bootstrap-declared roots, and reports readiness on an optional plain-HTTP endpoint; with the managed systemd unit, the nightly 30-minute outage run and `docs/runbooks/managed.md`.

**Architecture:** `crates/gateway-distribution/src/` gains `cache.rs` (format, atomic write, load and checks), `clock.rs` (a `Clock` trait: wall and monotonic time, injectable), `staleness.rs` (deadline computation and the `managed-contact` thread), `paths.rs` (allowed-roots check), plus changes in `bootstrap.rs`, `fence.rs`, `client.rs`, `envelope.rs`, `identity.rs` and `status.rs`. `crates/gateway-runtime/src/serve_gate.rs` (new) is a process-wide gate the proxy checks per request, never closed in standalone mode; `proxy.rs` answers 503 `config_stale` when it is closed. `crates/gateway-telemetry/src/server.rs`'s one-thread HTTP/1.1 server takes a handler, so the readiness endpoint reuses it. `apps/gatewayd/src/managed.rs` wires the startup wait, cache fallback, first-prepare deadline, gate and readiness endpoint; `admin.rs` adds the readiness reason and status fields; `serve.rs` the capability list and the certificate expiry gauge.

**Tech Stack:** Rust 1.99.1 with C2's crates (`tonic` 0.14.9, `prost` 0.14.6, `openssl` 0.10, `tokio`), Pingora 0.9.1 unchanged, and `libc` 0.2 (0.2.191, already in `Cargo.lock`) as a new direct dependency of `gateway-distribution`; Python ≥ 3.12 for the end-to-end tests (`pytest` 9.2.0, `httpx` 0.29.0, `grpcio` 1.85.4, `cryptography` 50.0.2, hash-pinned); PostgreSQL 17 for the real-control-plane cases; GitHub Actions.

**Spec:** `docs/design/specs/2026-12-15-managed-rollout-c3-design.md` (commit 9bde709). **Builds on:** C2 (`docs/design/specs/2026-12-14-distribution-c2-design.md`, plan `docs/design/plans/2026-12-14-distribution-c2.md`) as on `feat/distribution-c2`. **Beside:** C3a (control plane: rollout, rollback, policy, inventory), which merges first (spec §20). C3b's node work runs against `tests/integration/fake_control_plane.py`; only Task 15 needs C3a.

## Global Constraints

Every task's requirements include this section. Values are exact.

**Scope (spec §1, §20, §21)**
- C3b content (spec §20): bootstrap additions; `cache.rs`, `clock.rs`, `staleness.rs`, `paths.rs`, `serve_gate.rs`; persisted fencing; startup wait and cache fallback; first-prepare deadline; readiness endpoint; metrics, status and events; C2 fixes L3, L4, N-7, A20; managed unit; nightly workflow; requirements lock. Tests: Rust units; `test_cp_outage.py`, `test_cp_outage_30min.py`, `test_secret_bootstrap.py`; the readiness-endpoint assertions added to `test_rollout.py`. Ends with `docs/runbooks/managed.md`, OPERATIONS, TD §8/§11/§22, the breakpoint `feat: harden managed rollout and offline behavior`.
- C3a owns (not this plan): migration `0003_rollout.sql`, `plan.py`, rollouts, policy, rollback and the `immediate` RBAC, `canary` registrations, `/nodes` and `/rollouts`, the distributor plan, per-node offers and the rollout monitor, `max_stale_seconds` on revisions and snapshots with `managed_staleness`, proto comments and the descriptor pin, C2 fixes L1 and N-6, `python/control-plane/README.md`, TD §10, plan wording K10 and K11.
- Out of scope (spec §21): control-plane secret bundles, API credentials and a secret store (E2); load-balancer integration and rolling updates of the binary, distributor HA and leader election, certificate pinning, revocation and EKU checks (E9); fleet-wide `/nodes` (U4); managed console screens (U3-managed, U4); environments and promotion (E7); metric-based canary verdicts and percentage waves; hot listener changes (V6 follow-up); snapshot signing.
- Proto: comment changes only; no field, number, name or type changes (spec §8). C3b changes no `.proto` file.
- Add only the files a task names; never `git add -A`.

**Dependencies and platform (C2 constraints, unchanged)**
- One TLS backend (ADR-002): OpenSSL only. `scripts/check-tls-backend.sh` must keep passing; no crate whose name starts with `rustls`, `ring`, `aws-lc`, `native-tls`, `boring`, `s2n` or `quiche` enters the tree.
- The only new Rust dependency is `libc = "0.2"` in `crates/gateway-distribution/Cargo.toml` (0.2.191, already locked through other crates). No new Python runtime dependency.
- Snapshot payload cap 4,194,304 bytes (C2 `PAYLOAD_TOO_LARGE`); the cache's `snapshot.v1` cap 6,291,456 bytes covers it plus base64 and the JSON envelope.
- Logs are JSON lines on stderr (C2 `emit`); no event carries a payload, a path inside the payload, a key or a certificate.
- C2 owner decisions stay: D1 (a client-thread crash after serving restarts the client in-process with the 1 s → 60 s backoff), D2 (SIGTERM during the first prepare exits 0 within 1 s), D3 (temporary NACK codes `RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY` are resent by the distributor after 1 s doubling to 60 s; permanent codes are not).

**Bootstrap additions (spec §10.1)** — all optional; `additionalProperties: false` stays, so a C2 node refuses a bootstrap that uses them.
- `/cache/enabled`: boolean, default `true`. `false`: no cache files, no persisted fencing, C2's offline behaviour.
- `/cache/directory`: absolute, ≤ 4096 chars; default `/var/lib/gateway/managed`.
- `/cache/startup_wait_seconds`: integer 0–120, default 15.
- `/files/allowed_roots`: array of 1–16 absolute directory paths, each ≤ 4096 chars; default `[<directory of the bootstrap file>]`. Each must exist and be a directory at startup, else exit 1 `BOOTSTRAP_INVALID` with its pointer. Stored canonicalised.
- `/health/address`: IP and port, same rules as `/telemetry/metrics_address`. Absent: no readiness endpoint.
- New startup failures: a cache directory that cannot be created, is not a directory, is owned by another user or has any group or world bit (`mode & 0o077 ≠ 0`) exits 1 `CACHE_DIRECTORY_INVALID` (pointer `/cache/directory`); an unbindable `health.address` exits 3 `HEALTH_ENDPOINT_UNAVAILABLE` (pointer `/health/address`). A missing directory is created with mode 0700 when its parent exists. `gatewayd check --managed` performs the same checks without binding.
- Review L4: the identity certificate, `ca_file` and the bootstrap file must have no group or world write bit (`mode & 0o022 == 0`), else `IDENTITY_INVALID` or `BOOTSTRAP_INVALID`.

**Cache files (spec §10.2)**
- `snapshot.v1` body (JSON object, exact keys, unknown keys refused): `kind: "snapshot"`, `node_id`, `deployment_set_id`, `revision{source_id, epoch (decimal string), generation, snapshot_id, payload_sha256 (hex)}`, `payload_format`, `required_capabilities[]`, `max_stale_seconds`, `minimum_runtime_version`, `runtime_version` (the writer's), `stored_at_ms`, `payload_base64`; cap 6,291,456 bytes.
- `contact.v1` body: `kind: "contact"`, `node_id`, `source_id`, `last_contact_at_ms`; cap 4096 bytes.
- Format: line 1 is exactly `zaaf-managed-cache 1 sha256=<64 lower-case hex>\n`, the SHA-256 of every byte after that newline; the rest is the JSON body in UTF-8.
- Atomic write: create `<name>.tmp-<pid>` with `O_CREAT | O_EXCL | O_NOFOLLOW`, mode 0600; write; `fsync`; `rename` over `<name>`; `fsync` the directory. Leftover `*.tmp-*` files are removed at startup.
- `snapshot.v1` is written on the `managed-apply` thread after an `Applied` outcome and before the outcome goes back to the client; a duplicate ACK writes nothing; a write failure logs `cache_write_failed` (`error`, with the `io` kind), sets `managed.cache.last_write_error`, counts in `gatewayd_managed_cache_writes_total{result="error"}` and does not turn the ACK into a NACK.
- `contact.v1` is written by the `managed-contact` thread when the stored value is at least 60 s older than the newest, and once at clean shutdown.
- Load checks in order, each failure logging `cache_rejected{file, reason}` at `warn`: 1 `O_NOFOLLOW`, regular file owned by the process user, `mode & 0o077 == 0` (`permissions`, renamed); 2 size within the cap (`too_large`, renamed); 3 header exact and SHA-256 matches (`checksum`, renamed); 4 JSON body with exactly the keys (`format`, renamed); 5 `node_id` equals the identity's (`node_mismatch`, renamed); 6 `payload_base64` decodes and its SHA-256 equals `revision.payload_sha256` (`checksum`, renamed); 7 the rebuilt envelope passes `envelope::verify` (`envelope`, kept); 8 staleness allows serving (`stale`, kept). A rename replaces an earlier `<name>.rejected`. Checks 1–6: **intact** (its revision is the fencing floor). All eight: **servable**. A missing or invalid `contact.v1`, or one whose `source_id` differs from the snapshot's, is replaced by the snapshot's `stored_at_ms`.

**Fencing with persisted state (spec §10.3)** — floor F (the active revision, or after a restart the intact cache's revision), flag `serving`:
1 no F → accept; 2a source differs, not serving → accept, log `source_changed` at `warn`, the cache is no longer servable for the process; 2b source differs, serving → NACK `SOURCE_CHANGED`; 3 lower epoch → NACK `EPOCH_STALE`; 4 higher epoch → accept; 5 same epoch, lower generation → NACK `GENERATION_STALE`; 6a same epoch and generation, same sha, serving → duplicate ACK, no re-apply; 6b same, not serving → accept (applied, then ACKed); 7 same epoch and generation, other sha → NACK `GENERATION_CONFLICT` plus the `generation_conflict` event; 8 same epoch, higher generation → accept.

**Startup (spec §10.4, §10.5)**
- Load the cache before the client starts; F fences from the first snapshot on, but `Hello.active_revision` reports only a revision this process serves.
- Wait up to `startup_wait_seconds` for the first snapshot to arrive from the control plane. Use the cache when the wait ends with no snapshot received, or when a control-plane snapshot from the cache's own source is NACKed with a permanent code before anything serves. Temporary-only NACKs keep waiting; a snapshot from another source rules the cache out. The cached snapshot is applied through the first-snapshot path on `managed-apply`; no ACK is sent for it; state `active_from_cache`; an open stream is closed and reopened at once (backoff reset) so Hello reports the served revision.
- Cache failure leaves C2's state (no listener, `no_snapshot`); logs `cache_apply_failed{error_codes}`; SIGHUP retries the cache while nothing serves.
- `startup_wait_seconds: 0` applies the cache at once.
- First-snapshot prepare runs on a `first-prepare` thread with a 30 s deadline: on timeout NACK `PREPARE_TIMEOUT` (or `cache_apply_failed{PREPARE_TIMEOUT}`), the thread is left to finish, and another first snapshot answers `RELOAD_BUSY` while it runs.

**Staleness (spec §10.6)**
- Anchor: every `ControlMessage` received on a stream whose Hello was answered sets `last_contact` (monotonic in process; wall time to `contact.v1`). After a restart, `last_contact` is `contact.v1` (or `stored_at_ms`); a persisted time in the future is clamped to now and logged `cache_clock_skew`.
- Limit L = the serving revision's `max_stale_seconds`; 0 means none. A newly applied revision applies its own L to the current anchor.
- At `now − last_contact ≥ L`: the serve gate closes, every new request gets 503 `{"code":"config_stale","request_id":…}` before route selection, readiness reports `snapshot_stale`, the event `config_stale` (`warn`, with `last_contact_at_ms`, `max_stale_seconds`) is written once. Running streams are not cut. The next control-plane message reopens the gate and logs `config_fresh`.
- JWKS, listener and upstream TLS files, and node identity keep their own rules; gauges `gatewayd_listener_certificate_not_after_seconds{listener}` (standalone too) and `gatewayd_managed_identity_not_after_seconds`.

**Readiness (spec §10.7)** — reasons, a closed set, in this order: `no_snapshot`, `listeners_not_accepting`, `snapshot_stale`, `shutting_down`. With `health.address` set, plain HTTP/1.1 `GET /health/ready` and `GET /health/live` with the admin socket's status codes and bodies; other paths 404, other methods 405; bound at startup with the admin socket and metrics; the metrics endpoint's one-thread server and its 2 s per-connection budget.

**Allowed roots (spec §10.8)** — in managed mode, after compiling a snapshot (control plane or cache) and before prepare: `/spec/plugin_root` (resolved against the bootstrap directory when relative), `/spec/listeners/*/tls/certificate_file`, `/spec/listeners/*/tls/private_key_file`, `/spec/backends/*/tls/ca_file`. Lexical check (normalise `.` and `..`, component-wise prefix of a root), then the canonical path when the file exists; always denied: the identity certificate, key and CA files, the bootstrap file, and anything inside the cache directory. NACK `PATH_NOT_ALLOWED` with the field's pointer, one error per path. A missing path passes here. Standalone mode is unchanged.

**Status, metrics, logs (spec §10.9)**
- `/v1/status` `managed` gains `state` (`waiting_for_snapshot`, `active`, `active_from_cache`), `staleness{max_stale_seconds, last_contact_at_ms, stale_at_ms | null, stale}`, `cache{enabled, directory, stored{generation, stored_at_ms} | null, last_write_at_ms, last_write_error, last_load{at_ms, result: "servable" | "intact" | "rejected" | "absent", reason}}`, `startup{wait_seconds, source: "control_plane" | "cache" | null}`, `health_address` (`null` when unset). Capabilities: 18 names with `managed_staleness` (E1a's `client_ip`, `ip_access` and `cors` are in the list since the Task 15 merge).
- Metrics: `gatewayd_managed_stale` (0/1), `gatewayd_managed_last_contact_age_seconds`, `gatewayd_managed_max_stale_seconds` (0 = none), `gatewayd_managed_serving_from_cache` (0/1), `gatewayd_managed_cache_writes_total{result="ok|error"}`, `gatewayd_listener_certificate_not_after_seconds{listener}`, `gatewayd_managed_identity_not_after_seconds`.
- Events: `cache_written` (`debug`), `cache_write_failed`, `cache_loaded{generation, stored_at_ms}`, `cache_rejected{file, reason}`, `cache_applied`, `cache_apply_failed{error_codes}`, `cache_clock_skew`, `startup_wait_expired`, `source_changed`, `config_stale`, `config_fresh`, `health_listening{address}`.
- Bundled C2 fixes: A11/N-7 (`attempted_snapshot_id` cut to 128 characters; trailing NACK errors dropped until the encoded `ApplyResult` fits the 256 KiB cap); A20 (`Reloader::reload()` on a managed reloader returns `Internal`).

**Error codes (spec §12, node rows)** — NACK `PATH_NOT_ALLOWED`; `CAPABILITY_MISSING` also covers `managed_staleness`; traffic 503 `config_stale`; readiness `snapshot_stale`; startup exit 1 `CACHE_DIRECTORY_INVALID`, exit 3 `HEALTH_ENDPOINT_UNAVAILABLE`, exit 1 `BOOTSTRAP_INVALID` for new bootstrap fields.

**Tests and CI (spec §16, §17)**
- E2E bootstraps set `cache.directory` to a temporary 0700 directory, `startup_wait_seconds: 2` except where the default is the subject, and `health.address` on a free loopback port. A missing `gatewayd` binary fails the run; no test is skipped; each runs in exactly one workflow.
- `control-plane.yml` runs `test_rollout.py`, `test_cp_outage.py` and `test_secret_bootstrap.py` after C2's two files; `deploy/vm/**` joins its paths. `rust.yml` and `package.yml` add `--ignore` for those three files and `test_cp_outage_30min.py`.
- `nightly.yml` (new): `schedule` (daily, 02:00 UTC) and `workflow_dispatch`; builds `gatewayd` (release), PostgreSQL 17 as `control-plane.yml`, runs `test_cp_outage_30min.py` with a 45-minute job timeout, uploads the timeline and logs; pinned actions, `contents: read`, `persist-credentials: false`.
- Review A5: `tests/integration/requirements.txt` gains a hash-pinned lock installed with `--require-hashes` in every workflow that installs it.
- Definition of done (spec §22, C3b part): every §16 case passes locally and in CI with no skips; the nightly workflow runs the 30-minute test green once before C3b merges; the no-secrets test covers the cache; `docs/runbooks/managed.md` has the §18 sections; the §19 wording changes are made; `docs/PROJECT_STRUCTURE.md` matches §3.

## Plan decisions beyond the spec text

1. **Materialised while planning.** Every Rust and Python change below was written and run against `feat/managed-rollout-c3` at 9bde709 (C2 at 60629f5): `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings` clean at every task commit, each task's Step 2 failure and Step 4 tests reproduced by replaying this document's blocks on a clean checkout, and `cargo test --workspace --locked` green at the end; `test_secret_bootstrap.py` (19 tests), `test_cp_outage.py` (7 tests), `test_distribution.py` and `test_fencing.py` passed on macOS with PostgreSQL 17. The whole patch set was also applied on top of a merge with `feat/distribution-c2` at 51ef3aa without a conflict. The patches in Tasks 2–13 are those diffs.
2. **Relative paths in the roots check.** `plugin_root` resolves against the bootstrap file's directory (spec §10.8). A relative TLS path resolves against the process working directory, which is how `gateway-config` opens it at prepare.
3. **Roots keep two forms.** Each root stores the path as written (normalised) and its canonical form, and a path passes when it is inside either. On macOS `/tmp` is a symlink to `/private/tmp`, so a root written as `/tmp/x` must accept `/tmp/x/a.pem` lexically and `/private/tmp/x/a.pem` canonically.
4. **`check --managed` never creates the cache directory.** It applies the `CACHE_DIRECTORY_INVALID` checks to an existing directory and accepts a missing one whose parent exists; `serve` creates it (0700).
5. **Cache check 7 includes the capability check.** The rebuilt envelope passes `envelope::verify` and the node's own capability list covers `required_capabilities`, as for a control-plane snapshot; otherwise `envelope`, kept.
6. **"Arrived" means envelope-valid.** A control-plane snapshot whose envelope fails (NACKed `ENVELOPE_INVALID` and the like) does not end the startup wait.
7. **`contact.v1` is written only while serving,** with the serving revision's `source_id`. Before anything serves there is nothing for a contact time to protect.
8. **Stale transitions are logged by the monitor thread** (`managed-contact`, 1 s tick); the gate itself closes at its deadline with no thread involved, so traffic turns 503 exactly at L, and the `config_stale` line follows within 1 s.
9. **The listener certificate gauge** is computed once from the configuration active at the first prepare (listener TLS files change only with a restart, spec §10.6 and C2 restart rules).
10. **No node-side range check on `max_stale_seconds`.** The node enforces any value it receives; the 1800–31,536,000 range is C3a's API and database rule.
11. **`gatewayd_managed_last_contact_age_seconds` is NaN** before any contact, so an alert on it never fires for a node that has not connected yet.
12. **`last_load.reason` after a failed cache apply** is `"apply_failed"` with `result: "servable"`; the codes are in the `cache_apply_failed` event.
13. **A duplicate ACK confirms `active`.** A cached apply leaves `active_from_cache`; the control plane's resend of the same revision is a fencing row 6a duplicate, and its ACK turns the state to `active`.
14. **A cached apply that finishes during a connection attempt** aborts that attempt and reconnects at once (backoff reset), so the next Hello carries the served revision.
15. **The outage E2E stops the distributor and the Admin API, not PostgreSQL.** The node never talks to the database, and the harness shares one PostgreSQL 17 per test module; stopping both control-plane processes is the outage the node can see.
16. **E2E allowed roots.** `ManagedNode` lists the node directory, the test CA directory and the repository's `plugins/` as roots, so C2's existing E2E documents (CA files from the test CA, `plugins/lua`) keep passing.
17. **The nightly test needs C3a's policy endpoint** (`PUT /deployment-sets/{id}/policy`); it is written in Task 13 and runs green for the first time in Task 15.
18. **Review A21 stays as is** (spec §14: deferred).
19. **Python formatting.** CI runs no Python formatter on `tests/integration`; new files are checked with `uvx ruff check --select F,E9`.
20. **The nightly workflow also runs on a pull request that changes it or `test_cp_outage_30min.py`.** GitHub offers `workflow_dispatch` only for workflows already on the default branch, so without this trigger the 30-minute run could not be green before C3b merges (spec §22). Other pull requests never run it.
21. **The breakpoint commit** ticks the four C3 boxes in `docs/IMPLEMENTATION_PLAN.md` and updates the README roadmap row, as the earlier milestones' breakpoints did.
22. **The cargo cache of the nightly job** uses `control-plane.yml`'s key, so a scheduled run on `main` restores that workflow's release build and the 45-minute timeout goes to the test.

## Interface expected from C3a

Task 15 merges C3a. Until then C3b uses `tests/integration/fake_control_plane.py`, whose `snapshot(..., max_stale_seconds=…)` builds exactly what C3a's distributor sends:
- `Snapshot.max_stale_seconds` (u64): the revision's `max_stale_seconds`, or 0 when it is `NULL` (C3a stores 1800–31,536,000 or `NULL`).
- `Snapshot.required_capabilities` also lists `managed_staleness` when `max_stale_seconds > 0`; `gateway_control.distributor.capabilities.NAMES` includes `managed_staleness`.
- `GET /api/v1/deployment-sets/{id}/policy` → `{set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at}` with `ETag: "<version>"`; `PUT` the same path (admin, `If-Match: "<version>"`) with body `{canary_soak_seconds, max_stale_seconds}` (both required, `null` = no limit) → 200; the limit is copied onto the next revision at publish.
- `POST /api/v1/node-identities` accepts optional `canary` (default `false`).
- A set with no canary node rolls out at once; every other C2 field and route is unchanged.

## File map

| File | Responsibility | Task |
|---|---|---|
| `crates/gateway-distribution/src/{clock,staleness}.rs`, `crates/gateway-runtime/src/{serve_gate,proxy,lib}.rs` | injectable clock, staleness deadline and monitor, serve gate, 503 `config_stale` | 2 |
| `crates/gateway-distribution/src/paths.rs` | allowed roots | 3 (4) |
| `crates/gateway-distribution/src/{bootstrap,identity}.rs`, `contracts/config/managed-bootstrap-v1alpha1.schema.json`, `apps/gatewayd/src/managed.rs` (`load_snapshot`) | bootstrap additions, L4 modes, `PATH_NOT_ALLOWED` | 4 |
| `crates/gateway-distribution/{Cargo.toml,src/cache.rs,src/envelope.rs}`, `Cargo.lock` | the disk cache | 5 |
| `crates/gateway-distribution/src/status.rs` | status fields | 6 (8, 11) |
| `crates/gateway-distribution/src/{fence,client}.rs` | persisted fencing, N-7 | 7 |
| `crates/gateway-distribution/src/client.rs` | startup wait, cache fallback, cache writes, contact, SIGHUP retry | 8 |
| `crates/gateway-telemetry/src/{server,lib}.rs` | handler-based HTTP server | 9 |
| `apps/gatewayd/src/{managed,serve}.rs`, `crates/gateway-runtime/src/reload.rs` | first-prepare deadline, A20 | 10 |
| `apps/gatewayd/src/{managed,admin,serve}.rs`, `apps/gatewayd/tests/managed_cli.rs`, `crates/gateway-runtime/src/{tls,lib}.rs`, `crates/gateway-distribution/src/status.rs` | wiring: cache, monitor, readiness endpoint, metrics, capabilities | 11 |
| `tests/integration/{control_plane,fake_control_plane,managed_cache,test_secret_bootstrap}.py` | harness and plan checkbox 3 | 12 |
| `tests/integration/{test_cp_outage,test_cp_outage_30min}.py`, `tests/integration/requirements.lock`, `.github/workflows/{nightly,control-plane,rust,package}.yml` | plan checkbox 2 and CI | 13 |
| `deploy/vm/gatewayd-managed.service`, `deploy/package.sh`, `docs/runbooks/managed.md`, `docs/{OPERATIONS,TECHNICAL_DESIGN,IMPLEMENTATION_PLAN,PROJECT_STRUCTURE,DOCUMENTATION_CHANGELOG}.md`, `README.md` | unit, runbook, documentation | 14 |
| `tests/integration/{test_rollout,test_cp_outage}.py`, `python/control-plane/tests/fake_node.py` | after C3a: readiness-endpoint and `incompatible` cases, breakpoint | 15 |

## Common commands

Rust, from the repository root (macOS): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake` (Linux: `libssl-dev`, as in `rust.yml`). Every task ends with `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings` clean.

End-to-end, from the repository root: a venv with the control plane and the integration lock (Task 13 adds the lock; before it, `tests/integration/requirements.txt`):

```bash
python3 -m venv .venv-c3
.venv-c3/bin/python -m pip install --require-hashes --only-binary=:all: -r python/control-plane/requirements.lock
.venv-c3/bin/python -m pip install --no-deps --no-build-isolation -e python/control-plane
.venv-c3/bin/python -m pip install -r tests/integration/requirements.txt
cargo build --release --locked -p gatewayd
export GATEWAYD_BIN="$PWD/target/release/gatewayd" PG_BIN=/opt/homebrew/opt/postgresql@17/bin
```

Patches: a `diff` block in a step is applied from the repository root by saving it to a file and running `git apply --verbose FILE` (`git apply --check FILE` first). All of them were generated against 9bde709 and applied cleanly, in this order, while planning. If a patch no longer applies because the branch changed there, apply its hunks by hand; never change the intended result. A step that shows a test patch and later an implementation patch for the same file splits one change: apply them in that order. "Insert above `#[cfg(test)]`" means the code goes at the top of the file, above the test module written in Step 1.

Work in the worktree `.worktrees/feat-managed-rollout-c3` on branch `feat/managed-rollout-c3`, never on `main`. If `git commit` reports an `index.lock`, wait a few seconds and retry; never delete the lock file.

---

### Task 1: Bring the branch up to C2 and check the baseline

The spec was written against `feat/distribution-c2` at 60629f5; C2 kept receiving fixes after that. Merge `feat/distribution-c2` (or `main`, once C2 has merged into it) before any C3b code.

**Files:**
- Modify: none by hand (a merge commit only)

**Interfaces:**
- Consumes: C2 as merged: `gateway_distribution::{bootstrap, identity, envelope, fence, client, status}`, `apps/gatewayd/src/managed.rs` (`ManagedApply`, `load_snapshot`, `run`, `check`), `tests/integration/{control_plane,fake_control_plane}.py`.
- Produces: a branch on which the 9bde709-based patches of Tasks 2–13 apply.

- [ ] **Step 1: Merge C2**

```bash
cd .worktrees/feat-managed-rollout-c3
git fetch --all --prune
# main once C2 has merged into it, else the C2 branch itself.
if git merge-base --is-ancestor feat/distribution-c2 origin/main 2>/dev/null; then source=origin/main; else source=feat/distribution-c2; fi
git merge --no-ff -m "Merge $source into feat/managed-rollout-c3" "$source"
```

Expected: `Merge made by the 'ort' strategy.` (or `Already up to date.`). A conflict can only be in files C3b does not touch yet (the branch holds only the spec commit); resolve it in favour of the C2 side, `git add` the resolved files by name and finish with `git commit --no-edit`.

- [ ] **Step 2: Check the baseline**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked 2>&1 | grep -E "^test result|FAILED" | grep -v " 0 failed" || echo "all green"
scripts/check-tls-backend.sh
```

Expected: no formatting diff, no clippy warning, `all green`, and the TLS guard reports no other backend.

- [ ] **Step 3: Check that the C3b patches still apply where they touch C2 code**

```bash
grep -n "fn load_snapshot\|pub(crate) const CAPABILITIES" apps/gatewayd/src/managed.rs apps/gatewayd/src/serve.rs
grep -n "pub struct ClientConfig\|pub struct Fencing" crates/gateway-distribution/src/client.rs
```

Expected: each name is found once. If one moved or was renamed, note the new name; the later patches need their hunks applied by hand there.

The merge commit of Step 1 is this task's only commit.

---

### Task 2: Injectable clock, staleness deadline and the serve gate (503 `config_stale`)

The staleness rule as pure, clock-injected code (spec §10.6), the `managed-contact` monitor thread that logs `config_stale`/`config_fresh` once per transition and persists the contact time at most every 60 s, and the process-wide gate the proxy checks before route selection. Nothing calls them yet outside tests; standalone mode never sets a deadline, so the gate stays open.

**Files:**
- Create: `crates/gateway-distribution/src/clock.rs`, `crates/gateway-distribution/src/staleness.rs`, `crates/gateway-runtime/src/serve_gate.rs`
- Modify: `crates/gateway-distribution/src/lib.rs`, `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/proxy.rs` (`request_filter`)

**Interfaces:**
- Consumes: `gateway_distribution::client::{Events, EventLevel}` (C2: `Events = Arc<dyn Fn(EventLevel, &str, Value) + Send + Sync>`); `gateway_runtime::proxy` `request_filter` and its problem-response helper.
- Produces:
  - `clock::Clock` (trait, `Send + Sync + 'static`): `fn mono_ms(&self) -> i64`, `fn wall_ms(&self) -> i64`, `fn instant_at(&self, mono_ms: i64) -> Instant`; `clock::SystemClock::shared() -> Arc<dyn Clock>`; `clock::TestClock::new(wall_ms: i64) -> Arc<TestClock>`, `TestClock::advance(&self, by: Duration)`, `TestClock::now(&self) -> Instant`.
  - `staleness::{PERSIST_EVERY_MS: i64 = 60_000, MONITOR_TICK: Duration = 1 s, MONITOR_THREAD: &str = "managed-contact"}`; `type Publish = Box<dyn Fn(Option<Instant>) + Send + Sync>`; `enum Persisted { Written, Failed, Skipped }`; `type Persist = Box<dyn Fn(i64) -> Persisted + Send>` (only `Failed` starts the 60 s retry gate); `fn deadline(anchor_mono_ms: Option<i64>, limit_seconds: u64) -> Option<i64>`; `fn fresh_at(contact_wall_ms: i64, now_wall_ms: i64, limit_seconds: u64) -> bool`.
  - `staleness::Staleness::new(clock: Arc<dyn Clock>, publish: Publish) -> Staleness` with `contact(&self)`, `restore(&self, wall_ms: i64) -> bool` (true when the time was in the future and was clamped to now; `Cache::load` logs `cache_clock_skew` for a persisted future time), `set_limit(&self, seconds: u64)`, `limit_seconds(&self) -> u64`, `last_contact_wall_ms(&self) -> Option<i64>`, `stale_at_wall_ms(&self) -> Option<i64>`, `age_ms(&self) -> Option<i64>`, `is_stale(&self) -> bool`, `to_json(&self) -> Value` (`{max_stale_seconds, last_contact_at_ms, stale_at_ms, stale}`).
  - `staleness::Watch::tick(&mut self, &Staleness, &Persist, &Events, force: bool)`; `staleness::Monitor::spawn(staleness: Arc<Staleness>, persist: Persist, events: Events, tick: Duration) -> io::Result<Monitor>`, `Monitor::shutdown(self)` (persists once more).
  - `gateway_runtime::serve_gate::{CONFIG_STALE = "config_stale", ServeGate, serve_gate}`: `ServeGate::new()`, `set_deadline(&self, at: Option<Instant>)`, `is_open_at(&self, now: Instant) -> bool`, `is_open(&self) -> bool`; `serve_gate() -> &'static ServeGate`. `proxy.rs` answers 503 `config_stale` first in `request_filter` when `!serve_gate().is_open()`.

- [ ] **Step 1: Write the failing tests**

The tests cover: both clock axes and the instant mapping; deadlines need a limit and an anchor; serving at L − 1 ms and stale at L, reopened by a message; a restored contact keeps its age and a future one is clamped; the watch logs each change once and persists at most every minute; the monitor persists once more at shutdown; the gate closes at its deadline and reopens when moved.

Patch for `crates/gateway-distribution/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/lib.rs b/crates/gateway-distribution/src/lib.rs
--- a/crates/gateway-distribution/src/lib.rs
+++ b/crates/gateway-distribution/src/lib.rs
@@ -5,10 +5,12 @@
 pub mod backoff;
 pub mod bootstrap;
 pub mod client;
+pub mod clock;
 pub mod connector;
 pub mod envelope;
 pub mod fence;
 pub mod identity;
+pub mod staleness;
 pub mod status;
 
 /// Generated by `cargo run --locked -p proto-gen` from
```

Create `crates/gateway-distribution/src/clock.rs` with its test module; the implementation goes above it in Step 3:

```rust
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_test_clock_moves_both_axes_and_maps_instants() {
        let clock = TestClock::new(1_000_000);
        assert_eq!((clock.mono_ms(), clock.wall_ms()), (0, 1_000_000));
        let before = clock.now();
        clock.advance(Duration::from_millis(1500));
        assert_eq!((clock.mono_ms(), clock.wall_ms()), (1500, 1_001_500));
        assert_eq!(clock.now() - before, Duration::from_millis(1500));
        assert_eq!(clock.instant_at(-5_000), clock.instant_at(0));
    }

    #[test]
    fn the_system_clock_is_monotonic_and_near_the_wall() {
        let clock = SystemClock;
        let a = clock.mono_ms();
        let b = clock.mono_ms();
        assert!(b >= a);
        assert!(clock.wall_ms() > 1_700_000_000_000);
        assert!(clock.instant_at(clock.mono_ms()) <= Instant::now());
    }
}
```

Create `crates/gateway-distribution/src/staleness.rs` with its test module; the implementation goes above it in Step 3:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use crate::clock::TestClock;

    type Seen = Arc<Mutex<Vec<(EventLevel, String, Value)>>>;

    fn sink() -> (Events, Seen) {
        let seen: Seen = Arc::new(Mutex::new(Vec::new()));
        let s = Arc::clone(&seen);
        (
            Arc::new(move |level, name, fields| {
                s.lock().unwrap().push((level, name.to_string(), fields))
            }),
            seen,
        )
    }

    fn staleness(clock: &Arc<TestClock>) -> (Arc<Staleness>, Arc<Mutex<Option<Instant>>>) {
        let published = Arc::new(Mutex::new(None));
        let p = Arc::clone(&published);
        let s = Staleness::new(
            Arc::clone(clock) as Arc<dyn Clock>,
            Box::new(move |at| *p.lock().unwrap() = at),
        );
        (Arc::new(s), published)
    }

    #[test]
    fn deadlines_need_a_limit_and_an_anchor() {
        assert_eq!(deadline(Some(5), 0), None);
        assert_eq!(deadline(None, 1800), None);
        assert_eq!(deadline(Some(5), 1800), Some(1_800_005));
        assert_eq!(deadline(Some(i64::MAX - 1), u64::MAX), Some(i64::MAX));
        assert!(fresh_at(0, 1_799_999, 1800));
        assert!(!fresh_at(0, 1_800_000, 1800));
        assert!(fresh_at(0, i64::MAX, 0));
        assert!(fresh_at(10, 0, 1800), "a future contact counts as age 0");
    }

    #[test]
    fn the_limit_runs_from_the_last_contact_and_a_message_reopens() {
        let clock = TestClock::new(1_000_000);
        let (s, published) = staleness(&clock);
        s.contact();
        assert!(!s.is_stale());
        assert_eq!(*published.lock().unwrap(), None, "no limit yet");
        s.set_limit(1800);
        assert_eq!(
            *published.lock().unwrap(),
            Some(clock.instant_at(1_800_000))
        );
        clock.advance(Duration::from_millis(1_799_999));
        assert!(!s.is_stale());
        clock.advance(Duration::from_millis(1));
        assert!(s.is_stale());
        assert_eq!(s.to_json()["stale"], true);
        assert_eq!(s.to_json()["stale_at_ms"], 1_000_000 + 1_800_000);
        s.contact();
        assert!(!s.is_stale());
        assert_eq!(
            *published.lock().unwrap(),
            Some(clock.instant_at(1_800_000 + 1_800_000))
        );
        s.set_limit(0);
        assert_eq!(*published.lock().unwrap(), None);
        assert_eq!(s.to_json()["stale_at_ms"], Value::Null);
    }

    #[test]
    fn a_restored_contact_keeps_its_age_and_a_future_one_is_clamped() {
        let clock = TestClock::new(10_000_000);
        let (s, _) = staleness(&clock);
        assert!(!s.restore(10_000_000 - 1_790_000));
        s.set_limit(1800);
        assert_eq!(s.age_ms(), Some(1_790_000));
        assert!(!s.is_stale());
        clock.advance(Duration::from_secs(10));
        assert!(s.is_stale());
        assert!(s.restore(99_000_000), "a future contact is clamped");
        assert_eq!(s.last_contact_wall_ms(), Some(clock.wall_ms()));
        assert_eq!(s.age_ms(), Some(0));
    }

    #[test]
    fn the_watch_logs_each_change_once_and_persists_at_most_every_minute() {
        let clock = TestClock::new(5_000_000);
        let (s, _) = staleness(&clock);
        let (events, seen) = sink();
        let written: Arc<Mutex<Vec<i64>>> = Arc::new(Mutex::new(Vec::new()));
        let w = Arc::clone(&written);
        let persist: Persist = Box::new(move |ms| {
            w.lock().unwrap().push(ms);
            true
        });
        let mut watch = Watch::default();
        watch.tick(&s, &persist, &events, false);
        assert!(written.lock().unwrap().is_empty(), "no contact yet");
        s.contact();
        s.set_limit(1800);
        watch.tick(&s, &persist, &events, false);
        clock.advance(Duration::from_secs(30));
        s.contact();
        watch.tick(&s, &persist, &events, false);
        clock.advance(Duration::from_secs(30));
        s.contact();
        watch.tick(&s, &persist, &events, false);
        assert_eq!(*written.lock().unwrap(), [5_000_000, 5_060_000]);
        clock.advance(Duration::from_secs(1800));
        watch.tick(&s, &persist, &events, false);
        watch.tick(&s, &persist, &events, false);
        s.contact();
        watch.tick(&s, &persist, &events, true);
        let names: Vec<String> = seen.lock().unwrap().iter().map(|e| e.1.clone()).collect();
        assert_eq!(names, ["config_stale", "config_fresh"]);
        let stale = &seen.lock().unwrap()[0];
        assert_eq!(stale.0, EventLevel::Warn);
        assert_eq!(stale.2["max_stale_seconds"], 1800);
        assert_eq!(stale.2["last_contact_at_ms"], 5_060_000);
        assert_eq!(
            written.lock().unwrap().last(),
            Some(&(5_060_000 + 1_800_000))
        );
    }

    #[test]
    fn the_monitor_thread_persists_once_more_at_shutdown() {
        let clock = TestClock::new(1_000);
        let (s, _) = staleness(&clock);
        let (events, _) = sink();
        let written: Arc<Mutex<Vec<i64>>> = Arc::new(Mutex::new(Vec::new()));
        let w = Arc::clone(&written);
        s.contact();
        let monitor = Monitor::spawn(
            Arc::clone(&s),
            Box::new(move |ms| {
                w.lock().unwrap().push(ms);
                true
            }),
            events,
            Duration::from_secs(3600),
        )
        .unwrap();
        // The first tick writes the anchor at once.
        while written.lock().unwrap().is_empty() {
            std::thread::sleep(Duration::from_millis(5));
        }
        clock.advance(Duration::from_secs(5));
        s.contact();
        monitor.shutdown();
        assert_eq!(*written.lock().unwrap(), [1_000, 6_000]);
    }
}
```

Patch for `crates/gateway-runtime/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/lib.rs b/crates/gateway-runtime/src/lib.rs
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -16,6 +16,7 @@ mod policy_step;
 mod proxy;
 mod reload;
 mod restart;
+mod serve_gate;
 mod server;
 mod snapshot;
 mod telemetry;
@@ -52,6 +53,7 @@ pub use reload::{
     ReloadOutcome, ReloadReport, Reloader, ReloaderParts, RestartCheck, Trigger,
 };
 pub use restart::{RESTART_REQUIRED, restart_required, restart_required_managed};
+pub use serve_gate::{CONFIG_STALE, ServeGate, serve_gate};
 pub use server::{
     GRACE_PERIOD_SECONDS, NoUpgradeShutdown, SHUTDOWN_TIMEOUT_SECONDS, ServerHooks, build_server,
     run_args,
```

Create `crates/gateway-runtime/src/serve_gate.rs` with its test module; the implementation goes above it in Step 3:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn the_gate_closes_at_its_deadline_and_reopens_when_moved() {
        let gate = ServeGate::new();
        let t0 = Instant::now();
        assert!(
            gate.is_open_at(t0 + Duration::from_secs(3600)),
            "no deadline"
        );
        let at = t0 + Duration::from_secs(1800);
        gate.set_deadline(Some(at));
        assert!(gate.is_open_at(at - Duration::from_millis(1)));
        assert!(!gate.is_open_at(at));
        assert!(!gate.is_open_at(at + Duration::from_secs(1)));
        gate.set_deadline(Some(at + Duration::from_secs(1800)));
        assert!(gate.is_open_at(at));
        gate.set_deadline(None);
        assert!(gate.is_open());
    }

    #[test]
    fn a_deadline_before_the_gate_existed_is_past() {
        let early = Instant::now();
        std::thread::sleep(Duration::from_millis(2));
        let gate = ServeGate::new();
        gate.set_deadline(Some(early));
        assert!(!gate.is_open());
        assert!(serve_gate().is_open(), "the process gate starts open");
    }
}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run` and `cargo test --locked -p gateway-runtime --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0432]: unresolved import `crate::clock::TestClock`
error[E0433]: cannot find type `Duration` in this scope
error[E0425]: cannot find value `SystemClock` in this scope
```

`cargo test --locked -p gateway-runtime --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0432]: unresolved imports `serve_gate::CONFIG_STALE`, `serve_gate::ServeGate`, `serve_gate::serve_gate`
error[E0433]: cannot find type `Instant` in this scope
error[E0433]: cannot find type `ServeGate` in this scope
```

- [ ] **Step 3: Implement**

Insert above `#[cfg(test)]` in `crates/gateway-distribution/src/clock.rs`:

```rust
//! Time for staleness and the cache (C3 spec §10.6): wall time for what is
//! persisted, monotonic time for deadlines inside the process. Injectable,
//! so unit tests move time without waiting; `gatewayd` has no test-clock
//! hook and always uses `SystemClock`.

use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub trait Clock: Send + Sync + 'static {
    /// Milliseconds on this clock's monotonic axis; never decreases.
    fn mono_ms(&self) -> i64;
    /// Unix time in milliseconds.
    fn wall_ms(&self) -> i64;
    /// The `Instant` at `mono_ms` on this axis, for the serve gate. A time
    /// before the axis' origin maps to the origin, which is also past.
    fn instant_at(&self, mono_ms: i64) -> Instant;
}

/// Converts a point on an axis that starts at `origin`.
fn instant_from(origin: Instant, mono_ms: i64) -> Instant {
    if mono_ms <= 0 {
        return origin;
    }
    origin
        .checked_add(Duration::from_millis(mono_ms as u64))
        .unwrap_or(origin + Duration::from_secs(86_400 * 365 * 100))
}

/// The process clock: `Instant` since the first use, and `SystemTime`.
pub struct SystemClock;

static ORIGIN: OnceLock<Instant> = OnceLock::new();

fn origin() -> Instant {
    *ORIGIN.get_or_init(Instant::now)
}

impl SystemClock {
    pub fn shared() -> Arc<dyn Clock> {
        Arc::new(SystemClock)
    }
}

impl Clock for SystemClock {
    fn mono_ms(&self) -> i64 {
        origin().elapsed().as_millis() as i64
    }

    fn wall_ms(&self) -> i64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_millis() as i64)
            .unwrap_or(0)
    }

    fn instant_at(&self, mono_ms: i64) -> Instant {
        instant_from(origin(), mono_ms)
    }
}

/// A clock tests move by hand. Both axes advance together.
pub struct TestClock {
    origin: Instant,
    mono: AtomicI64,
    wall: AtomicI64,
}

impl TestClock {
    /// Monotonic time 0 at wall time `wall_ms`.
    pub fn new(wall_ms: i64) -> Arc<Self> {
        Arc::new(Self {
            origin: Instant::now(),
            mono: AtomicI64::new(0),
            wall: AtomicI64::new(wall_ms),
        })
    }

    pub fn advance(&self, by: Duration) {
        let ms = by.as_millis() as i64;
        self.mono.fetch_add(ms, Ordering::SeqCst);
        self.wall.fetch_add(ms, Ordering::SeqCst);
    }

    /// The `Instant` of "now" on this clock.
    pub fn now(&self) -> Instant {
        self.instant_at(self.mono_ms())
    }
}

impl Clock for TestClock {
    fn mono_ms(&self) -> i64 {
        self.mono.load(Ordering::SeqCst)
    }

    fn wall_ms(&self) -> i64 {
        self.wall.load(Ordering::SeqCst)
    }

    fn instant_at(&self, mono_ms: i64) -> Instant {
        instant_from(self.origin, mono_ms)
    }
}

```

Insert above `#[cfg(test)]` in `crates/gateway-distribution/src/staleness.rs`:

```rust
//! The staleness limit (C3 spec §10.6). The clock runs from the last message
//! the node received from the control plane on an answered stream (the
//! anchor); the limit is the serving revision's `max_stale_seconds`, 0 for
//! none. Every change republishes the deadline through `publish` (in
//! `gatewayd`, the serve gate), so a per-request check is one load and one
//! compare. `Monitor` logs `config_stale` / `config_fresh` once per change
//! and persists the anchor to `contact.v1` at most every 60 s.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use crate::client::{EventLevel, Events};
use crate::clock::Clock;

/// How often the anchor is written to `contact.v1` at most.
pub const PERSIST_EVERY_MS: i64 = 60_000;
/// How often the monitor looks at the deadline.
pub const MONITOR_TICK: Duration = Duration::from_secs(1);
/// The monitor thread's name.
pub const MONITOR_THREAD: &str = "managed-contact";

/// Where the deadline goes (the serve gate); `None` keeps it open.
pub type Publish = Box<dyn Fn(Option<Instant>) + Send + Sync>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Anchor {
    mono_ms: i64,
    wall_ms: i64,
}

#[derive(Debug, Default)]
struct Inner {
    limit_seconds: u64,
    anchor: Option<Anchor>,
}

/// `anchor + limit`, on the monotonic axis; `None` without a limit or an anchor.
pub fn deadline(anchor_mono_ms: Option<i64>, limit_seconds: u64) -> Option<i64> {
    if limit_seconds == 0 {
        return None;
    }
    let limit_ms = i64::try_from(limit_seconds.saturating_mul(1000)).unwrap_or(i64::MAX);
    anchor_mono_ms.map(|anchor| anchor.saturating_add(limit_ms))
}

/// True when a cached revision whose last contact was at `contact_wall_ms`
/// may still serve at `now_wall_ms` (spec §10.2 check 8).
pub fn fresh_at(contact_wall_ms: i64, now_wall_ms: i64, limit_seconds: u64) -> bool {
    let age = now_wall_ms.saturating_sub(contact_wall_ms).max(0);
    match deadline(Some(0), limit_seconds) {
        Some(limit_ms) => age < limit_ms,
        None => true,
    }
}

pub struct Staleness {
    clock: Arc<dyn Clock>,
    inner: Mutex<Inner>,
    publish: Publish,
}

impl Staleness {
    pub fn new(clock: Arc<dyn Clock>, publish: Publish) -> Self {
        Self {
            clock,
            inner: Mutex::new(Inner::default()),
            publish,
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Republishes the deadline; called with the lock held, so two changes
    /// never publish out of order.
    fn republish(&self, inner: &Inner) {
        let at = deadline(inner.anchor.map(|a| a.mono_ms), inner.limit_seconds);
        (self.publish)(at.map(|ms| self.clock.instant_at(ms)));
    }

    /// A message arrived from the control plane now.
    pub fn contact(&self) {
        let anchor = Anchor {
            mono_ms: self.clock.mono_ms(),
            wall_ms: self.clock.wall_ms(),
        };
        let mut inner = self.lock();
        inner.anchor = Some(anchor);
        self.republish(&inner);
    }

    /// After a restart: the persisted last contact. A time in the future is
    /// clamped to now; the return value is true when it was.
    pub fn restore(&self, wall_ms: i64) -> bool {
        let now_wall = self.clock.wall_ms();
        let skewed = wall_ms > now_wall;
        let wall_ms = wall_ms.min(now_wall);
        let anchor = Anchor {
            mono_ms: self.clock.mono_ms() - (now_wall - wall_ms),
            wall_ms,
        };
        let mut inner = self.lock();
        inner.anchor = Some(anchor);
        self.republish(&inner);
        skewed
    }

    /// The serving revision's limit; a new revision applies its own limit
    /// to the current anchor.
    pub fn set_limit(&self, seconds: u64) {
        let mut inner = self.lock();
        inner.limit_seconds = seconds;
        self.republish(&inner);
    }

    pub fn limit_seconds(&self) -> u64 {
        self.lock().limit_seconds
    }

    pub fn last_contact_wall_ms(&self) -> Option<i64> {
        self.lock().anchor.map(|a| a.wall_ms)
    }

    /// Wall time at which the node turns stale, when a limit applies.
    pub fn stale_at_wall_ms(&self) -> Option<i64> {
        let inner = self.lock();
        deadline(inner.anchor.map(|a| a.wall_ms), inner.limit_seconds)
    }

    /// Milliseconds since the last contact.
    pub fn age_ms(&self) -> Option<i64> {
        let now = self.clock.mono_ms();
        self.lock().anchor.map(|a| (now - a.mono_ms).max(0))
    }

    pub fn is_stale(&self) -> bool {
        let now = self.clock.mono_ms();
        let inner = self.lock();
        deadline(inner.anchor.map(|a| a.mono_ms), inner.limit_seconds).is_some_and(|d| now >= d)
    }

    /// The `staleness` object of `/v1/status`.
    pub fn to_json(&self) -> Value {
        let stale = self.is_stale();
        let inner = self.lock();
        json!({
            "max_stale_seconds": inner.limit_seconds,
            "last_contact_at_ms": inner.anchor.map(|a| a.wall_ms),
            "stale_at_ms": deadline(inner.anchor.map(|a| a.wall_ms), inner.limit_seconds),
            "stale": stale,
        })
    }
}

/// Writes the anchor to `contact.v1`; true on success.
pub type Persist = Box<dyn Fn(i64) -> bool + Send>;

/// One monitor step's memory: the last state logged and the last anchor
/// written.
#[derive(Debug, Default)]
pub struct Watch {
    stale: bool,
    persisted_ms: Option<i64>,
}

impl Watch {
    /// Logs a change of state once, and persists the anchor when it is at
    /// least `PERSIST_EVERY_MS` newer than the one written last (`force`:
    /// whenever it changed, at clean shutdown).
    pub fn tick(&mut self, staleness: &Staleness, persist: &Persist, events: &Events, force: bool) {
        let stale = staleness.is_stale();
        if stale != self.stale {
            self.stale = stale;
            let fields = json!({
                "last_contact_at_ms": staleness.last_contact_wall_ms(),
                "max_stale_seconds": staleness.limit_seconds(),
            });
            if stale {
                events(EventLevel::Warn, "config_stale", fields);
            } else {
                events(EventLevel::Info, "config_fresh", fields);
            }
        }
        let Some(latest) = staleness.last_contact_wall_ms() else {
            return;
        };
        let due = match self.persisted_ms {
            None => true,
            Some(written) if force => latest != written,
            Some(written) => latest - written >= PERSIST_EVERY_MS,
        };
        if due && persist(latest) {
            self.persisted_ms = Some(latest);
        }
    }
}

/// The `managed-contact` thread.
pub struct Monitor {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl Monitor {
    pub fn spawn(
        staleness: Arc<Staleness>,
        persist: Persist,
        events: Events,
        tick: Duration,
    ) -> std::io::Result<Monitor> {
        let stop = Arc::new(AtomicBool::new(false));
        let stopping = Arc::clone(&stop);
        let thread = std::thread::Builder::new()
            .name(MONITOR_THREAD.into())
            .spawn(move || {
                let mut watch = Watch::default();
                loop {
                    let last = stopping.load(Ordering::SeqCst);
                    watch.tick(&staleness, &persist, &events, last);
                    if last {
                        return;
                    }
                    std::thread::park_timeout(tick);
                }
            })?;
        Ok(Monitor {
            stop,
            thread: Some(thread),
        })
    }

    /// Writes the anchor once more and ends the thread.
    pub fn shutdown(mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(thread) = self.thread.take() {
            thread.thread().unpark();
            let _ = thread.join();
        }
    }
}

```

Insert above `#[cfg(test)]` in `crates/gateway-runtime/src/serve_gate.rs`:

```rust
//! The serve gate (C3 spec §10.6): a process-wide deadline after which new
//! requests get 503 `config_stale`. Managed mode sets it from the staleness
//! limit; standalone never does, so the gate stays open there. A check is
//! one atomic load, plus one clock read only when a deadline is set.

use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Instant;

/// The 503 code of a request refused by a closed gate.
pub const CONFIG_STALE: &str = "config_stale";

/// 0: no deadline. Otherwise nanoseconds after `origin`, plus one, so a
/// deadline at the origin itself is still a deadline.
pub struct ServeGate {
    origin: Instant,
    deadline: AtomicU64,
}

impl ServeGate {
    pub fn new() -> Self {
        Self {
            origin: Instant::now(),
            deadline: AtomicU64::new(0),
        }
    }

    /// `None` opens the gate for good; `Some(at)` closes it from `at` on.
    /// A deadline before the gate existed is already past.
    pub fn set_deadline(&self, at: Option<Instant>) {
        let encoded = match at {
            None => 0,
            Some(at) => {
                let after = at.saturating_duration_since(self.origin).as_nanos();
                u64::try_from(after).unwrap_or(u64::MAX - 1) + 1
            }
        };
        self.deadline.store(encoded, Ordering::Relaxed);
    }

    /// True when a request arriving at `now` may be served.
    pub fn is_open_at(&self, now: Instant) -> bool {
        match self.deadline.load(Ordering::Relaxed) {
            0 => true,
            encoded => {
                let elapsed = now.saturating_duration_since(self.origin).as_nanos();
                u64::try_from(elapsed).unwrap_or(u64::MAX) + 1 < encoded
            }
        }
    }

    pub fn is_open(&self) -> bool {
        self.deadline.load(Ordering::Relaxed) == 0 || self.is_open_at(Instant::now())
    }
}

impl Default for ServeGate {
    fn default() -> Self {
        Self::new()
    }
}

/// The gate the proxy checks.
pub fn serve_gate() -> &'static ServeGate {
    static GATE: OnceLock<ServeGate> = OnceLock::new();
    GATE.get_or_init(ServeGate::new)
}

```

Implementation patch for `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -24,6 +24,7 @@ use crate::lifecycle::Lifecycle;
 use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
 use crate::plugin_step;
 use crate::policy_step;
+use crate::serve_gate::{CONFIG_STALE, serve_gate};
 use crate::snapshot::{Snapshot, SnapshotStore};
 
 /// Pingora adapter for one listener. Every request pins one snapshot in
@@ -160,6 +161,11 @@ impl ProxyHttp for GatewayProxy {
     }
 
     async fn request_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<bool> {
+        // A managed node past its staleness limit (C3 §10.6); never closed
+        // in standalone mode.
+        if !serve_gate().is_open() {
+            return respond(session, ctx, 503, CONFIG_STALE).await;
+        }
         let Some(permit) = admit(&ctx.snapshot, &self.in_flight) else {
             return respond(session, ctx, 503, "overloaded").await;
         };
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib -- clock:: staleness::` and `cargo test --locked -p gateway-runtime --lib serve_gate`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib -- clock:: staleness::` → exit 0:

```text
test result: ok. 7 passed; 0 failed; 0 ignored; 0 measured; 56 filtered out
```

`cargo test --locked -p gateway-runtime --lib serve_gate` → exit 0:

```text
test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 138 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/clock.rs crates/gateway-distribution/src/staleness.rs crates/gateway-distribution/src/lib.rs \
  crates/gateway-runtime/src/serve_gate.rs crates/gateway-runtime/src/lib.rs crates/gateway-runtime/src/proxy.rs
git commit -m "feat(distribution): injectable clock, staleness deadline and the config_stale serve gate"
```

---

### Task 3: Allowed roots (`paths.rs`)

The path confinement check of spec §10.8, pure and independent of the bootstrap: a lexical check (normalise `.` and `..`, component-wise prefix), then the canonical path when the file exists, and the always-denied files and trees. Each root keeps its normalised and its canonical form (plan decision 3).

**Files:**
- Create: `crates/gateway-distribution/src/paths.rs`
- Modify: `crates/gateway-distribution/src/lib.rs`

**Interfaces:**
- Consumes: `gateway_config::Problem` (`Problem::new(code, pointer, message)`, as C2 uses it).
- Produces: `paths::PATH_NOT_ALLOWED: &str = "PATH_NOT_ALLOWED"`; `paths::AllowedRoot { pub written: PathBuf, pub canonical: Option<PathBuf> }`; `paths::normalize(path: &Path) -> PathBuf`; `paths::PathPolicy::new(roots: Vec<AllowedRoot>, denied_files: &[&Path], denied_trees: &[&Path]) -> PathPolicy`; `PathPolicy::check(&self, pointer: &str, path: &Path) -> Result<(), Problem>`; `PathPolicy::check_all(&self, paths: &[(String, PathBuf)]) -> Vec<Problem>` (one problem per refused path, in input order). Task 4 adds `PathPolicy::for_bootstrap(&Bootstrap)`.

- [ ] **Step 1: Write the failing tests**

Lexical normalisation; paths inside a root pass and `..` escapes are refused; a symlink out of a root is refused and one inside passes; a root written through a symlink accepts both spellings; identity, bootstrap and cache paths are always refused.

Patch for `crates/gateway-distribution/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/lib.rs b/crates/gateway-distribution/src/lib.rs
--- a/crates/gateway-distribution/src/lib.rs
+++ b/crates/gateway-distribution/src/lib.rs
@@ -10,6 +10,7 @@ pub mod connector;
 pub mod envelope;
 pub mod fence;
 pub mod identity;
+pub mod paths;
 pub mod staleness;
 pub mod status;
 
```

Create `crates/gateway-distribution/src/paths.rs` with its test module; the implementation goes above it in Step 3:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    fn dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("zaaf-paths-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::canonicalize(dir).unwrap()
    }

    fn root(path: &Path) -> AllowedRoot {
        AllowedRoot {
            written: path.to_path_buf(),
            canonical: std::fs::canonicalize(path).ok(),
        }
    }

    fn code(policy: &PathPolicy, path: &Path) -> Option<&'static str> {
        policy.check("/spec/x", path).err().map(|p| p.code)
    }

    #[test]
    fn normalisation_is_lexical() {
        assert_eq!(normalize(Path::new("/a/./b/../c")), PathBuf::from("/a/c"));
        assert_eq!(normalize(Path::new("/../../etc")), PathBuf::from("/etc"));
        assert_eq!(normalize(Path::new("/a/b/")), PathBuf::from("/a/b"));
    }

    #[test]
    fn paths_inside_a_root_pass_and_escapes_are_refused() {
        let base = dir("lexical");
        let tls = base.join("tls");
        std::fs::create_dir(&tls).unwrap();
        std::fs::write(tls.join("cert.pem"), b"x").unwrap();
        let policy = PathPolicy::new(vec![root(&tls)], &[], &[]);
        assert_eq!(code(&policy, &tls.join("cert.pem")), None);
        assert_eq!(
            code(&policy, &tls.join("missing.pem")),
            None,
            "checked later"
        );
        assert_eq!(code(&policy, &tls.join("../tls/cert.pem")), None);
        assert_eq!(
            code(&policy, &tls.join("../other.pem")),
            Some(PATH_NOT_ALLOWED)
        );
        assert_eq!(
            code(&policy, Path::new("/etc/passwd")),
            Some(PATH_NOT_ALLOWED)
        );
        // Component-wise: `tls-other` is not inside `tls`.
        assert_eq!(
            code(&policy, &base.join("tls-other/cert.pem")),
            Some(PATH_NOT_ALLOWED)
        );
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_symlink_out_of_a_root_is_refused_and_one_inside_passes() {
        let base = dir("symlink");
        let tls = base.join("tls");
        std::fs::create_dir(&tls).unwrap();
        std::fs::write(base.join("outside.pem"), b"x").unwrap();
        std::fs::write(tls.join("real.pem"), b"x").unwrap();
        symlink(base.join("outside.pem"), tls.join("escape.pem")).unwrap();
        symlink(tls.join("real.pem"), tls.join("alias.pem")).unwrap();
        let policy = PathPolicy::new(vec![root(&tls)], &[], &[]);
        let refused = policy.check(
            "/spec/listeners/0/tls/certificate_file",
            &tls.join("escape.pem"),
        );
        let problem = refused.unwrap_err();
        assert_eq!(
            (problem.code, problem.pointer.as_str()),
            (PATH_NOT_ALLOWED, "/spec/listeners/0/tls/certificate_file")
        );
        assert!(
            !problem.message.contains("outside.pem"),
            "no path in messages"
        );
        assert_eq!(code(&policy, &tls.join("alias.pem")), None);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn a_root_written_through_a_symlink_accepts_both_spellings() {
        let base = dir("spelling");
        std::fs::create_dir(base.join("real")).unwrap();
        std::fs::write(base.join("real/cert.pem"), b"x").unwrap();
        symlink(base.join("real"), base.join("link")).unwrap();
        let policy = PathPolicy::new(vec![root(&base.join("link"))], &[], &[]);
        assert_eq!(code(&policy, &base.join("link/cert.pem")), None);
        assert_eq!(code(&policy, &base.join("real/cert.pem")), None);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn identity_bootstrap_and_cache_paths_are_always_refused() {
        let base = dir("denied");
        let key = base.join("node.key");
        std::fs::write(&key, b"k").unwrap();
        let cache = base.join("cache");
        std::fs::create_dir(&cache).unwrap();
        let policy = PathPolicy::new(vec![root(&base)], &[&key], &[&cache]);
        assert_eq!(code(&policy, &key), Some(PATH_NOT_ALLOWED));
        assert_eq!(
            code(&policy, &base.join("./x/../node.key")),
            Some(PATH_NOT_ALLOWED)
        );
        assert_eq!(
            code(&policy, &cache.join("snapshot.v1")),
            Some(PATH_NOT_ALLOWED)
        );
        symlink(&key, base.join("innocent.pem")).unwrap();
        assert_eq!(
            code(&policy, &base.join("innocent.pem")),
            Some(PATH_NOT_ALLOWED)
        );
        let problems = policy.check_all(&[
            ("/spec/a".into(), base.join("fine.pem")),
            ("/spec/b".into(), key.clone()),
        ]);
        assert_eq!(problems.len(), 1);
        assert_eq!(problems[0].pointer, "/spec/b");
        std::fs::remove_dir_all(base).unwrap();
    }
}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0425]: cannot find type `PathBuf` in this scope
error[E0425]: cannot find type `Path` in this scope
error[E0425]: cannot find type `AllowedRoot` in this scope
```

- [ ] **Step 3: Implement**

Insert above `#[cfg(test)]` in `crates/gateway-distribution/src/paths.rs`:

```rust
//! `files.allowed_roots` (C3 spec §10.8, closes C2 review L3): node-local
//! paths a snapshot names must lie inside a root the bootstrap declares,
//! first as written (`.` and `..` resolved without touching the disk), then,
//! when the file exists, after resolving symlinks. The node identity files,
//! the bootstrap file and the cache directory are refused even inside a
//! root. A path that does not exist passes here and fails later with its
//! prepare code. Messages never name the path.

use std::path::{Component, Path, PathBuf};

use gateway_config::Problem;

pub const PATH_NOT_ALLOWED: &str = "PATH_NOT_ALLOWED";

/// One root: as written in the bootstrap (made absolute and normalised)
/// and, once `bootstrap::load` checked it on disk, its canonical form.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AllowedRoot {
    pub written: PathBuf,
    pub canonical: Option<PathBuf>,
}

/// `.` and `..` resolved lexically; `..` never climbs above `/`.
pub fn normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            Component::Prefix(_) | Component::RootDir => out.push(component.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                if out.parent().is_some() {
                    out.pop();
                }
            }
            Component::Normal(name) => out.push(name),
        }
    }
    out
}

/// A path in both forms the checks compare: normalised, and canonical when
/// it exists.
struct Forms {
    lexical: PathBuf,
    canonical: Option<PathBuf>,
}

impl Forms {
    fn of(path: &Path) -> Self {
        Self {
            lexical: normalize(path),
            canonical: std::fs::canonicalize(path).ok(),
        }
    }

    fn iter(&self) -> impl Iterator<Item = &PathBuf> {
        std::iter::once(&self.lexical).chain(self.canonical.as_ref())
    }
}

pub struct PathPolicy {
    roots: Vec<AllowedRoot>,
    denied_files: Vec<Forms>,
    denied_trees: Vec<Forms>,
}

impl PathPolicy {
    pub fn new(roots: Vec<AllowedRoot>, denied_files: &[&Path], denied_trees: &[&Path]) -> Self {
        Self {
            roots,
            denied_files: denied_files.iter().map(|p| Forms::of(p)).collect(),
            denied_trees: denied_trees.iter().map(|p| Forms::of(p)).collect(),
        }
    }

    fn inside_lexically(&self, path: &Path) -> bool {
        self.roots.iter().any(|root| {
            path.starts_with(&root.written)
                || root.canonical.as_ref().is_some_and(|c| path.starts_with(c))
        })
    }

    fn inside_canonically(&self, path: &Path) -> bool {
        self.roots.iter().any(|root| {
            let canonical = root.canonical.as_ref().unwrap_or(&root.written);
            path.starts_with(canonical)
        })
    }

    fn denied(&self, forms: &Forms) -> bool {
        forms.iter().any(|path| {
            self.denied_files
                .iter()
                .any(|d| d.iter().any(|denied| path == denied))
                || self
                    .denied_trees
                    .iter()
                    .any(|d| d.iter().any(|denied| path.starts_with(denied)))
        })
    }

    /// Checks one absolute path named at `pointer`.
    pub fn check(&self, pointer: &str, path: &Path) -> Result<(), Problem> {
        let refuse = |message: &str| Err(Problem::new(PATH_NOT_ALLOWED, pointer, message));
        let forms = Forms::of(path);
        if !self.inside_lexically(&forms.lexical) {
            return refuse("the path is outside files.allowed_roots");
        }
        if let Some(canonical) = &forms.canonical
            && !self.inside_canonically(canonical)
        {
            return refuse("the path resolves outside files.allowed_roots");
        }
        if self.denied(&forms) {
            return refuse("the path names a file the node never takes from a snapshot");
        }
        Ok(())
    }

    /// Every `(pointer, path)`; one problem per refused path.
    pub fn check_all(&self, paths: &[(String, PathBuf)]) -> Vec<Problem> {
        paths
            .iter()
            .filter_map(|(pointer, path)| self.check(pointer, path).err())
            .collect()
    }
}

```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib paths::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib paths::` → exit 0:

```text
test result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 63 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/paths.rs crates/gateway-distribution/src/lib.rs
git commit -m "feat(distribution): allowed-roots path check, lexical and canonical"
```

---

### Task 4: Bootstrap additions, file modes (L4) and `PATH_NOT_ALLOWED` on every snapshot

The bootstrap gains `cache`, `files` and `health` (spec §10.1) in the schema and the hand-written loader, with their pointers; the loader also refuses a bootstrap file that group or others can write, and roots that do not exist or are not directories. `identity.rs` refuses a certificate or CA file writable by others (L4). `managed.rs`'s `load_snapshot` runs the roots check on the four path kinds after compiling (L3).

**Files:**
- Modify: `contracts/config/managed-bootstrap-v1alpha1.schema.json`, `crates/gateway-distribution/src/bootstrap.rs`, `crates/gateway-distribution/src/identity.rs`, `crates/gateway-distribution/src/paths.rs` (`for_bootstrap`), `crates/gateway-distribution/src/client.rs` (test fixture only), `apps/gatewayd/src/managed.rs` (`load_snapshot`, `snapshot_paths`)

**Interfaces:**
- Consumes: Task 3 `PathPolicy`, `AllowedRoot`, `normalize`; C2 `bootstrap::{Bootstrap, BootstrapError, load}`, `identity::load`.
- Produces:
  - `bootstrap::CacheSettings { pub enabled: bool, pub directory: PathBuf, pub startup_wait: Duration }`; `Bootstrap` gains `pub cache: CacheSettings`, `pub allowed_roots: Vec<AllowedRoot>`, `pub health_address: Option<SocketAddr>`.
  - Constants `DEFAULT_CACHE_DIRECTORY = "/var/lib/gateway/managed"`, `DEFAULT_STARTUP_WAIT_SECONDS: u64 = 15`, `MAX_STARTUP_WAIT_SECONDS: u64 = 120`, `MAX_ALLOWED_ROOTS: usize = 16`, `TOP_KEYS`, `REQUIRED_KEYS`, `CACHE_KEYS`, `FILES_KEYS`, `HEALTH_KEYS`.
  - `PathPolicy::for_bootstrap(bootstrap: &Bootstrap) -> PathPolicy` (denied: the three identity files and the bootstrap file; denied tree: the cache directory when the cache is enabled).
  - `apps/gatewayd/src/managed.rs`: `fn load_snapshot(bootstrap: &Bootstrap, bytes: &[u8]) -> Result<Loaded, Vec<Problem>>` (unchanged signature, now returning `PATH_NOT_ALLOWED` problems); `fn snapshot_paths(bootstrap: &Bootstrap, config: &CompiledConfig) -> Vec<(String, PathBuf)>`.

- [ ] **Step 1: Write the failing tests**

The C3 sections default when absent, parse, and are checked with pointers; `load` checks the file mode and each root on disk; a certificate or CA file writable by others is refused; snapshot paths outside the allowed roots are refused with their pointers. C2's test bootstrap literal in `client.rs` gains the three new fields.

Test patch for `crates/gateway-distribution/src/bootstrap.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/bootstrap.rs b/crates/gateway-distribution/src/bootstrap.rs
--- a/crates/gateway-distribution/src/bootstrap.rs
+++ b/crates/gateway-distribution/src/bootstrap.rs
@@ -627,7 +627,20 @@ mod tests {
             keys(&schema["properties"]["telemetry"]),
             sorted(&TELEMETRY_KEYS)
         );
-        for section in ["", "control_plane", "identity", "admin", "telemetry"] {
+        assert_eq!(keys(&schema["properties"]["cache"]), sorted(&CACHE_KEYS));
+        assert_eq!(keys(&schema["properties"]["files"]), sorted(&FILES_KEYS));
+        assert_eq!(keys(&schema["properties"]["health"]), sorted(&HEALTH_KEYS));
+        assert_eq!(schema["required"], json!(REQUIRED_KEYS));
+        for section in [
+            "",
+            "control_plane",
+            "identity",
+            "admin",
+            "telemetry",
+            "cache",
+            "files",
+            "health",
+        ] {
             let node = if section.is_empty() {
                 &schema
             } else {
@@ -640,4 +653,140 @@ mod tests {
             json!(["endpoint"])
         );
     }
+
+    // ---- C3: cache, allowed roots, readiness endpoint, file modes ----
+
+    #[test]
+    fn the_c3_sections_default_when_absent() {
+        let bootstrap = parse_doc(&doc()).unwrap();
+        assert_eq!(
+            bootstrap.cache,
+            CacheSettings {
+                enabled: true,
+                directory: PathBuf::from("/var/lib/gateway/managed"),
+                startup_wait: Duration::from_secs(15),
+            }
+        );
+        assert_eq!(
+            bootstrap.allowed_roots,
+            [AllowedRoot {
+                written: PathBuf::from("/etc/gateway"),
+                canonical: None
+            }]
+        );
+        assert_eq!(bootstrap.health_address, None);
+    }
+
+    #[test]
+    fn the_c3_sections_parse() {
+        let mut d = doc();
+        d["cache"] =
+            json!({ "enabled": false, "directory": "/srv/cache", "startup_wait_seconds": 0 });
+        d["files"] = json!({ "allowed_roots": ["/etc/gateway/tls/", "/srv/./plugins/../lua"] });
+        d["health"] = json!({ "address": "0.0.0.0:8081" });
+        let bootstrap = parse_doc(&d).unwrap();
+        assert!(!bootstrap.cache.enabled);
+        assert_eq!(bootstrap.cache.directory, PathBuf::from("/srv/cache"));
+        assert_eq!(bootstrap.cache.startup_wait, Duration::ZERO);
+        let written: Vec<_> = bootstrap
+            .allowed_roots
+            .iter()
+            .map(|r| r.written.clone())
+            .collect();
+        assert_eq!(
+            written,
+            [PathBuf::from("/etc/gateway/tls"), PathBuf::from("/srv/lua")]
+        );
+        assert_eq!(
+            bootstrap.health_address,
+            Some("0.0.0.0:8081".parse().unwrap())
+        );
+    }
+
+    #[test]
+    fn the_c3_sections_are_checked_with_pointers() {
+        let mut d = doc();
+        d["cache"] =
+            json!({ "enabled": "yes", "directory": "cache", "startup_wait_seconds": 121, "x": 1 });
+        d["files"] = json!({ "allowed_roots": ["/ok", "relative"] });
+        d["health"] = json!({ "address": "localhost:8081" });
+        assert_eq!(
+            pointers(&d),
+            [
+                "/cache/x",
+                "/cache/enabled",
+                "/cache/directory",
+                "/cache/startup_wait_seconds",
+                "/files/allowed_roots/1",
+                "/health/address"
+            ]
+        );
+        for bad in [json!([]), json!("/etc"), json!(vec!["/r"; 17])] {
+            let mut d = doc();
+            d["files"] = json!({ "allowed_roots": bad });
+            assert_eq!(pointers(&d), ["/files/allowed_roots"]);
+        }
+        let mut d = doc();
+        d["cache"] = json!({ "startup_wait_seconds": 1.5 });
+        d["health"] = json!({});
+        assert_eq!(
+            pointers(&d),
+            ["/cache/startup_wait_seconds", "/health/address"]
+        );
+    }
+
+    fn write_private(dir: &Path, name: &str, doc: &Value, mode: u32) -> PathBuf {
+        let file = dir.join(name);
+        std::fs::write(&file, serde_json::to_vec(doc).unwrap()).unwrap();
+        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(mode)).unwrap();
+        file
+    }
+
+    #[test]
+    fn load_checks_the_file_mode_and_each_root_on_disk() {
+        let dir = std::env::temp_dir().join(format!("zaaf-bootstrap-c3-{}", std::process::id()));
+        std::fs::create_dir_all(dir.join("tls")).unwrap();
+        let canonical_dir = std::fs::canonicalize(&dir).unwrap();
+
+        let plain = write_private(&dir, "plain.json", &doc(), 0o644);
+        let bootstrap = load(&plain).unwrap();
+        assert_eq!(bootstrap.allowed_roots.len(), 1);
+        assert_eq!(bootstrap.allowed_roots[0].written, dir);
+        assert_eq!(
+            bootstrap.allowed_roots[0].canonical,
+            Some(canonical_dir.clone())
+        );
+
+        for mode in [0o664, 0o646] {
+            let writable = write_private(&dir, "writable.json", &doc(), mode);
+            let Err(BootstrapError::Invalid(problems)) = load(&writable) else {
+                panic!("mode {mode:o} must be refused")
+            };
+            assert_eq!(problems[0].pointer, "", "{mode:o}");
+        }
+
+        let mut d = doc();
+        d["files"] = json!({ "allowed_roots": [dir.join("tls"), dir.join("missing"), dir.join("plain.json")] });
+        let rooted = write_private(&dir, "rooted.json", &d, 0o600);
+        let Err(BootstrapError::Invalid(problems)) = load(&rooted) else {
+            panic!("missing roots must be refused")
+        };
+        let pointers: Vec<_> = problems.iter().map(|p| p.pointer.as_str()).collect();
+        assert_eq!(
+            pointers,
+            ["/files/allowed_roots/1", "/files/allowed_roots/2"]
+        );
+
+        d["files"] = json!({ "allowed_roots": [dir.join("tls")] });
+        let rooted = write_private(&dir, "rooted.json", &d, 0o600);
+        let bootstrap = load(&rooted).unwrap();
+        assert_eq!(
+            bootstrap.allowed_roots,
+            [AllowedRoot {
+                written: dir.join("tls"),
+                canonical: Some(canonical_dir.join("tls")),
+            }]
+        );
+        std::fs::remove_dir_all(dir).unwrap();
+    }
 }
```

Test patch for `crates/gateway-distribution/src/identity.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/identity.rs b/crates/gateway-distribution/src/identity.rs
--- a/crates/gateway-distribution/src/identity.rs
+++ b/crates/gateway-distribution/src/identity.rs
@@ -721,4 +721,36 @@ mod tests {
         );
         std::fs::remove_dir_all(dir).unwrap();
     }
+
+    #[test]
+    fn a_certificate_or_ca_file_writable_by_others_is_refused() {
+        use std::os::unix::fs::PermissionsExt;
+        let ca = ca();
+        let key = key();
+        let cert_leaf = leaf(&ca, &["zaaf://node/edge-1"], 3, (0, 1), &key);
+        let dir = dir("writable");
+        let (cert, key_file) = write(&dir, &cert_leaf, &[], &key, 0o600);
+        for (mode, ok) in [(0o644, true), (0o640, true), (0o664, false), (0o646, false)] {
+            std::fs::set_permissions(&cert, std::fs::Permissions::from_mode(mode)).unwrap();
+            let result = load(&cert, &key_file);
+            if ok {
+                assert!(result.is_ok(), "{mode:o}");
+            } else {
+                assert_eq!(
+                    code(result),
+                    (IDENTITY_INVALID, "/identity/certificate_file".into(), false),
+                    "{mode:o}"
+                );
+            }
+        }
+        let ca_file = dir.join("ca.pem");
+        std::fs::write(&ca_file, ca.cert.to_pem().unwrap()).unwrap();
+        std::fs::set_permissions(&ca_file, std::fs::Permissions::from_mode(0o664)).unwrap();
+        let problem = load_trust(&ca_file).err().unwrap();
+        assert_eq!(
+            (problem.problem().code, problem.problem().pointer.as_str()),
+            (IDENTITY_INVALID, "/identity/ca_file")
+        );
+        std::fs::remove_dir_all(dir).unwrap();
+    }
 }
```

Test patch for `crates/gateway-distribution/src/client.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/client.rs b/crates/gateway-distribution/src/client.rs
--- a/crates/gateway-distribution/src/client.rs
+++ b/crates/gateway-distribution/src/client.rs
@@ -1178,6 +1178,7 @@ mod tests {
     use std::path::{Path, PathBuf};
     use std::sync::atomic::AtomicUsize;
 
+    use crate::bootstrap::CacheSettings;
     use crate::identity::testpki::{self, Ca};
     use fake::FakeCp;
 
@@ -1212,6 +1213,13 @@ mod tests {
             ca_file: dir.join("ca.pem"),
             admin_socket: dir.join("admin.sock"),
             metrics_address: "127.0.0.1:0".parse().unwrap(),
+            cache: CacheSettings {
+                enabled: false,
+                directory: dir.join("cache"),
+                startup_wait: Duration::ZERO,
+            },
+            allowed_roots: vec![],
+            health_address: None,
         }
     }
 
```

Test patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -765,6 +765,60 @@ mod tests {
         );
     }
 
+    #[test]
+    fn snapshot_paths_outside_the_allowed_roots_are_refused_with_their_pointers() {
+        let b = bootstrap();
+        let codes = |edit: fn(&mut serde_json::Value)| -> Vec<(String, String)> {
+            match load_snapshot(&b, &minimal(edit)) {
+                Ok(_) => vec![],
+                Err(problems) => problems
+                    .into_iter()
+                    .map(|p| (p.code.to_string(), p.pointer))
+                    .collect(),
+            }
+        };
+        assert!(codes(|_| {}).is_empty());
+        assert!(codes(|doc| doc["spec"]["plugin_root"] = json!("plugins")).is_empty());
+        assert_eq!(
+            codes(|doc| doc["spec"]["plugin_root"] = json!("../other")),
+            [(
+                "PATH_NOT_ALLOWED".to_string(),
+                "/spec/plugin_root".to_string()
+            )]
+        );
+        assert_eq!(
+            codes(|doc| {
+                doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
+                doc["spec"]["listeners"][0]["tls"] = json!({
+                    "certificate_file": "/etc/elsewhere/tls.crt",
+                    "private_key_file": "/etc/gateway/node.key",
+                });
+            }),
+            [
+                (
+                    "PATH_NOT_ALLOWED".to_string(),
+                    "/spec/listeners/0/tls/certificate_file".to_string()
+                ),
+                (
+                    "PATH_NOT_ALLOWED".to_string(),
+                    "/spec/listeners/0/tls/private_key_file".to_string()
+                ),
+            ],
+            "outside every root, and the identity key itself"
+        );
+        assert_eq!(
+            codes(|doc| doc["spec"]["backends"][0]["tls"] = json!({
+                "enabled": true,
+                "server_name": "echo.internal",
+                "ca_file": "/etc/gateway/../../root/ca.pem",
+            })),
+            [(
+                "PATH_NOT_ALLOWED".to_string(),
+                "/spec/backends/0/tls/ca_file".to_string()
+            )]
+        );
+    }
+
     fn first_apply() -> (
         Arc<ManagedApply>,
         mpsc::Sender<FirstSnapshot>,
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0432]: unresolved import `crate::bootstrap::CacheSettings`
error[E0425]: cannot find value `CACHE_KEYS` in this scope
error[E0425]: cannot find value `FILES_KEYS` in this scope
```

- [ ] **Step 3: Implement**

Patch for `contracts/config/managed-bootstrap-v1alpha1.schema.json` (apply with `git apply`):

```diff
diff --git a/contracts/config/managed-bootstrap-v1alpha1.schema.json b/contracts/config/managed-bootstrap-v1alpha1.schema.json
--- a/contracts/config/managed-bootstrap-v1alpha1.schema.json
+++ b/contracts/config/managed-bootstrap-v1alpha1.schema.json
@@ -2,7 +2,7 @@
   "$schema": "https://json-schema.org/draft/2020-12/schema",
   "$id": "https://gateway.example.org/schemas/managed-bootstrap-v1alpha1.schema.json",
   "title": "ManagedBootstrap v1alpha1: what gatewayd serve --managed reads before its first snapshot",
-  "description": "At most 65536 bytes. Routes and listeners come only from the control plane. The node id is taken from the certificate's single zaaf://node/<node-id> URI SAN, never from this file. gatewayd also checks what JSON Schema cannot: the document has no duplicate keys, a bracketed endpoint host parses as an IPv6 address, the private key file mode has no world bits, and metrics_address parses as an IP address and port.",
+  "description": "At most 65536 bytes. Routes and listeners come only from the control plane. The node id is taken from the certificate's single zaaf://node/<node-id> URI SAN, never from this file. gatewayd also checks what JSON Schema cannot: the document has no duplicate keys, a bracketed endpoint host parses as an IPv6 address, the private key file mode has no world bits, the bootstrap, certificate and CA files have no group or world write bit, metrics_address and health.address parse as an IP address and port, each allowed root is an existing directory, and the cache directory is owned by the gatewayd user with no group or world bits.",
   "type": "object",
   "properties": {
     "apiVersion": { "const": "gateway.example.org/v1alpha1" },
@@ -51,6 +51,37 @@
       },
       "required": ["metrics_address"],
       "additionalProperties": false
+    },
+    "cache": {
+      "type": "object",
+      "description": "The disk copy of the last ACKed snapshot and the fencing state, for a restart while the control plane is down.",
+      "properties": {
+        "enabled": { "type": "boolean", "default": true, "description": "false: no cache files and no persisted fencing state." },
+        "directory": { "type": "string", "maxLength": 4096, "pattern": "^/", "default": "/var/lib/gateway/managed", "description": "Created with mode 0700 when missing and its parent exists; must be owned by the gatewayd user with mode & 0o077 == 0." },
+        "startup_wait_seconds": { "type": "integer", "minimum": 0, "maximum": 120, "default": 15, "description": "How long startup waits for a control-plane snapshot before it serves the cache." }
+      },
+      "additionalProperties": false
+    },
+    "files": {
+      "type": "object",
+      "properties": {
+        "allowed_roots": {
+          "type": "array",
+          "minItems": 1,
+          "maxItems": 16,
+          "items": { "type": "string", "maxLength": 4096, "pattern": "^/" },
+          "description": "Directories that snapshot paths (listener and upstream TLS files, plugin_root) must lie in, as written and after resolving symlinks. Default: the bootstrap file's directory. The identity files, the bootstrap file and the cache directory are refused even inside a root."
+        }
+      },
+      "additionalProperties": false
+    },
+    "health": {
+      "type": "object",
+      "properties": {
+        "address": { "type": "string", "minLength": 1, "maxLength": 512, "description": "IP address and port of a plain-HTTP GET /health/ready and GET /health/live endpoint for load balancers." }
+      },
+      "required": ["address"],
+      "additionalProperties": false
     }
   },
   "required": ["apiVersion", "kind", "control_plane", "identity", "admin", "telemetry"],
```

Implementation patch for `crates/gateway-distribution/src/bootstrap.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/bootstrap.rs b/crates/gateway-distribution/src/bootstrap.rs
--- a/crates/gateway-distribution/src/bootstrap.rs
+++ b/crates/gateway-distribution/src/bootstrap.rs
@@ -1,15 +1,20 @@
 //! The managed bootstrap file (spec §3.1,
 //! `contracts/config/managed-bootstrap-v1alpha1.schema.json`): where the
 //! control plane is, which identity files to use, and the two sockets the
-//! node owns. Routes and listeners never come from here.
+//! node owns. Routes and listeners never come from here. C3 adds the disk
+//! cache, `files.allowed_roots` and the optional readiness endpoint.
 
 use std::io::Read;
 use std::net::SocketAddr;
+use std::os::unix::fs::PermissionsExt;
 use std::path::{Path, PathBuf};
+use std::time::Duration;
 
 use gateway_config::Problem;
 use serde_json::{Map, Value};
 
+use crate::paths::{AllowedRoot, normalize};
+
 pub const BOOTSTRAP_INVALID: &str = "BOOTSTRAP_INVALID";
 /// Same code `gatewayd` uses for an unreadable configuration file.
 pub const IO_ERROR: &str = "IO_ERROR";
@@ -17,8 +22,24 @@ pub const MAX_BOOTSTRAP_BYTES: u64 = 64 * 1024;
 pub const API_VERSION: &str = "gateway.example.org/v1alpha1";
 pub const KIND: &str = "ManagedBootstrap";
 
+pub const DEFAULT_CACHE_DIRECTORY: &str = "/var/lib/gateway/managed";
+pub const DEFAULT_STARTUP_WAIT_SECONDS: u64 = 15;
+pub const MAX_STARTUP_WAIT_SECONDS: u64 = 120;
+pub const MAX_ALLOWED_ROOTS: usize = 16;
+
 /// Top-level keys and the keys of each section, exactly as the schema lists them.
-pub const TOP_KEYS: [&str; 6] = [
+pub const TOP_KEYS: [&str; 9] = [
+    "apiVersion",
+    "kind",
+    "control_plane",
+    "identity",
+    "admin",
+    "telemetry",
+    "cache",
+    "files",
+    "health",
+];
+pub const REQUIRED_KEYS: [&str; 6] = [
     "apiVersion",
     "kind",
     "control_plane",
@@ -30,6 +51,20 @@ pub const CONTROL_PLANE_KEYS: [&str; 2] = ["endpoint", "server_name"];
 pub const IDENTITY_KEYS: [&str; 3] = ["certificate_file", "private_key_file", "ca_file"];
 pub const ADMIN_KEYS: [&str; 1] = ["socket_path"];
 pub const TELEMETRY_KEYS: [&str; 1] = ["metrics_address"];
+pub const CACHE_KEYS: [&str; 3] = ["enabled", "directory", "startup_wait_seconds"];
+pub const FILES_KEYS: [&str; 1] = ["allowed_roots"];
+pub const HEALTH_KEYS: [&str; 1] = ["address"];
+
+/// The disk cache (C3 §10.1–§10.4).
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct CacheSettings {
+    /// False: no cache files, no persisted fencing state (C2's behaviour).
+    pub enabled: bool,
+    pub directory: PathBuf,
+    /// How long startup waits for a control-plane snapshot before it
+    /// serves the cache.
+    pub startup_wait: Duration,
+}
 
 #[derive(Debug, Clone, PartialEq, Eq)]
 pub struct Bootstrap {
@@ -47,6 +82,12 @@ pub struct Bootstrap {
     pub ca_file: PathBuf,
     pub admin_socket: PathBuf,
     pub metrics_address: SocketAddr,
+    pub cache: CacheSettings,
+    /// Where snapshot paths may point (C3 §10.8). Default: the bootstrap
+    /// file's directory.
+    pub allowed_roots: Vec<AllowedRoot>,
+    /// The plain-HTTP readiness endpoint; `None`: not served.
+    pub health_address: Option<SocketAddr>,
 }
 
 impl Bootstrap {
@@ -76,7 +117,10 @@ impl BootstrapError {
     }
 }
 
-/// Reads (64 KiB cap), parses and validates the bootstrap file.
+/// Reads (64 KiB cap), parses and validates the bootstrap file, then
+/// checks what needs the disk: the file mode (no group or world write bit)
+/// and each allowed root (an existing directory, stored with its canonical
+/// form).
 pub fn load(path: &Path) -> Result<Bootstrap, BootstrapError> {
     let unreadable = |error: std::io::Error| {
         BootstrapError::Unreadable(Problem::new(
@@ -87,6 +131,13 @@ pub fn load(path: &Path) -> Result<Bootstrap, BootstrapError> {
     };
     let canonical = std::fs::canonicalize(path).map_err(unreadable)?;
     let file = std::fs::File::open(&canonical).map_err(unreadable)?;
+    let mode = file.metadata().map_err(unreadable)?.permissions().mode();
+    if mode & 0o022 != 0 {
+        return Err(BootstrapError::Invalid(vec![invalid(
+            "",
+            "the bootstrap file must not be writable by group or other users",
+        )]));
+    }
     let mut bytes = Vec::new();
     file.take(MAX_BOOTSTRAP_BYTES + 1)
         .read_to_end(&mut bytes)
@@ -97,7 +148,36 @@ pub fn load(path: &Path) -> Result<Bootstrap, BootstrapError> {
             "the bootstrap file is larger than 64 KiB",
         )]));
     }
-    parse(&bytes, canonical).map_err(BootstrapError::Invalid)
+    let (mut bootstrap, explicit_roots) =
+        parse_inner(&bytes, canonical.clone()).map_err(BootstrapError::Invalid)?;
+    if explicit_roots {
+        let mut problems = Vec::new();
+        for (i, root) in bootstrap.allowed_roots.iter_mut().enumerate() {
+            match std::fs::metadata(&root.written) {
+                Ok(meta) if meta.is_dir() => {
+                    root.canonical = std::fs::canonicalize(&root.written).ok();
+                }
+                _ => problems.push(invalid(
+                    &format!("/files/allowed_roots/{i}"),
+                    "must name an existing directory",
+                )),
+            }
+        }
+        if !problems.is_empty() {
+            return Err(BootstrapError::Invalid(problems));
+        }
+    } else {
+        // The directory as the operator wrote the path, and as resolved.
+        let written = std::path::absolute(path)
+            .ok()
+            .and_then(|p| p.parent().map(normalize))
+            .unwrap_or_else(|| bootstrap.directory().to_path_buf());
+        bootstrap.allowed_roots = vec![AllowedRoot {
+            written,
+            canonical: Some(bootstrap.directory().to_path_buf()),
+        }];
+    }
+    Ok(bootstrap)
 }
 
 fn invalid(pointer: &str, message: &str) -> Problem {
@@ -105,8 +185,14 @@ fn invalid(pointer: &str, message: &str) -> Problem {
 }
 
 /// Validates the document. Every problem names a pointer; messages never
-/// echo a value from the file.
+/// echo a value from the file. Nothing here touches the disk: allowed
+/// roots have no canonical form yet (`load` adds it).
 pub fn parse(bytes: &[u8], path: PathBuf) -> Result<Bootstrap, Vec<Problem>> {
+    parse_inner(bytes, path).map(|(bootstrap, _)| bootstrap)
+}
+
+/// `parse`, and whether `files.allowed_roots` was given.
+fn parse_inner(bytes: &[u8], path: PathBuf) -> Result<(Bootstrap, bool), Vec<Problem>> {
     let document: Value = serde_json::from_slice(bytes)
         .map_err(|_| vec![invalid("", "the bootstrap file is not valid JSON")])?;
     // As in the native config: every reader must see the same document.
@@ -114,7 +200,7 @@ pub fn parse(bytes: &[u8], path: PathBuf) -> Result<Bootstrap, Vec<Problem>> {
         return Err(vec![invalid(&pointer, "duplicate key")]);
     }
     let mut problems = Vec::new();
-    let top = object(&document, "", &TOP_KEYS, &TOP_KEYS, &mut problems);
+    let top = object(&document, "", &TOP_KEYS, &REQUIRED_KEYS, &mut problems);
     let Some(top) = top else {
         return Err(problems);
     };
@@ -188,22 +274,124 @@ pub fn parse(bytes: &[u8], path: PathBuf) -> Result<Bootstrap, Vec<Problem>> {
                 None
             }
         });
+    let cache = top
+        .get("cache")
+        .and_then(|v| object(v, "/cache", &CACHE_KEYS, &[], &mut problems))
+        .map(|c| cache_settings(c, &mut problems))
+        .unwrap_or_else(default_cache);
+    let roots = top
+        .get("files")
+        .and_then(|v| object(v, "/files", &FILES_KEYS, &[], &mut problems))
+        .and_then(|f| f.get("allowed_roots"))
+        .map(|v| allowed_roots(v, &mut problems));
+    let health_address = top
+        .get("health")
+        .and_then(|v| object(v, "/health", &HEALTH_KEYS, &HEALTH_KEYS, &mut problems))
+        .and_then(|h| h.get("address"))
+        .and_then(|v| socket_address(v, "/health/address", &mut problems));
     if !problems.is_empty() {
         return Err(problems);
     }
     let (endpoint, host, port) = endpoint.expect("checked above");
-    Ok(Bootstrap {
-        path,
-        server_name: server_name.unwrap_or_else(|| host.clone()),
-        endpoint,
-        host,
-        port,
-        certificate_file: certificate_file.expect("checked above"),
-        private_key_file: private_key_file.expect("checked above"),
-        ca_file: ca_file.expect("checked above"),
-        admin_socket: PathBuf::from(admin_socket.expect("checked above")),
-        metrics_address: metrics_address.expect("checked above"),
-    })
+    let explicit = roots.is_some();
+    let directory = path
+        .parent()
+        .filter(|p| !p.as_os_str().is_empty())
+        .unwrap_or(Path::new("/"))
+        .to_path_buf();
+    let allowed_roots = roots.flatten().unwrap_or_else(|| {
+        vec![AllowedRoot {
+            written: directory,
+            canonical: None,
+        }]
+    });
+    Ok((
+        Bootstrap {
+            path,
+            server_name: server_name.unwrap_or_else(|| host.clone()),
+            endpoint,
+            host,
+            port,
+            certificate_file: certificate_file.expect("checked above"),
+            private_key_file: private_key_file.expect("checked above"),
+            ca_file: ca_file.expect("checked above"),
+            admin_socket: PathBuf::from(admin_socket.expect("checked above")),
+            metrics_address: metrics_address.expect("checked above"),
+            cache,
+            allowed_roots,
+            health_address,
+        },
+        explicit,
+    ))
+}
+
+fn default_cache() -> CacheSettings {
+    CacheSettings {
+        enabled: true,
+        directory: PathBuf::from(DEFAULT_CACHE_DIRECTORY),
+        startup_wait: Duration::from_secs(DEFAULT_STARTUP_WAIT_SECONDS),
+    }
+}
+
+fn cache_settings(section: &Map<String, Value>, problems: &mut Vec<Problem>) -> CacheSettings {
+    let mut cache = default_cache();
+    if let Some(value) = section.get("enabled") {
+        match value.as_bool() {
+            Some(enabled) => cache.enabled = enabled,
+            None => problems.push(invalid("/cache/enabled", "must be a boolean")),
+        }
+    }
+    if let Some(value) = section.get("directory")
+        && let Some(directory) = absolute_path(value, "/cache/directory", problems)
+    {
+        cache.directory = directory;
+    }
+    if let Some(value) = section.get("startup_wait_seconds") {
+        match value.as_u64().filter(|s| *s <= MAX_STARTUP_WAIT_SECONDS) {
+            Some(seconds) => cache.startup_wait = Duration::from_secs(seconds),
+            None => problems.push(invalid(
+                "/cache/startup_wait_seconds",
+                "must be an integer from 0 to 120",
+            )),
+        }
+    }
+    cache
+}
+
+/// 1 to 16 absolute paths, each at most 4096 characters, normalised.
+/// `None` inside when any entry is invalid (the problems say which).
+fn allowed_roots(value: &Value, problems: &mut Vec<Problem>) -> Option<Vec<AllowedRoot>> {
+    const POINTER: &str = "/files/allowed_roots";
+    let Some(items) = value.as_array() else {
+        problems.push(invalid(POINTER, "must be an array"));
+        return None;
+    };
+    if items.is_empty() || items.len() > MAX_ALLOWED_ROOTS {
+        problems.push(invalid(POINTER, "must hold 1 to 16 directories"));
+        return None;
+    }
+    let before = problems.len();
+    let roots: Vec<AllowedRoot> = items
+        .iter()
+        .enumerate()
+        .filter_map(|(i, item)| absolute_path(item, &format!("{POINTER}/{i}"), problems))
+        .map(|path| AllowedRoot {
+            written: normalize(&path),
+            canonical: None,
+        })
+        .collect();
+    (problems.len() == before).then_some(roots)
+}
+
+fn socket_address(value: &Value, pointer: &str, problems: &mut Vec<Problem>) -> Option<SocketAddr> {
+    let text = string(value, pointer, 1, 512, problems)?;
+    match text.parse::<SocketAddr>() {
+        Ok(address) => Some(address),
+        Err(_) => {
+            problems.push(invalid(pointer, "must be an IP address and port"));
+            None
+        }
+    }
 }
 
 /// An object with only `allowed` keys and every `required` key.
```

Implementation patch for `crates/gateway-distribution/src/identity.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/identity.rs b/crates/gateway-distribution/src/identity.rs
--- a/crates/gateway-distribution/src/identity.rs
+++ b/crates/gateway-distribution/src/identity.rs
@@ -95,10 +95,6 @@ fn read_open(file: &File, pointer: &str) -> Result<Vec<u8>, IdentityError> {
     Ok(bytes)
 }
 
-fn read(path: &Path, pointer: &str) -> Result<Vec<u8>, IdentityError> {
-    read_open(&File::open(path).map_err(unavailable(pointer))?, pointer)
-}
-
 /// True when `path` (following symlinks) still names the file `file` was
 /// opened from.
 fn unchanged(path: &Path, file: &File) -> bool {
@@ -122,6 +118,7 @@ fn read_pair(
     loop {
         attempt += 1;
         let cert = File::open(certificate_file).map_err(unavailable(CERT))?;
+        not_writable_by_others(&cert, CERT)?;
         let key = File::open(private_key_file).map_err(unavailable(KEY))?;
         let mode = key
             .metadata()
@@ -143,6 +140,23 @@ fn read_pair(
     }
 }
 
+/// C3 (review L4): the certificate and CA files must have no group or
+/// world write bit, checked on the open descriptor like the key's mode.
+fn not_writable_by_others(file: &File, pointer: &str) -> Result<(), IdentityError> {
+    let mode = file
+        .metadata()
+        .map_err(unavailable(pointer))?
+        .permissions()
+        .mode();
+    if mode & 0o022 != 0 {
+        return Err(invalid(
+            pointer,
+            "the file must not be writable by group or other users",
+        ));
+    }
+    Ok(())
+}
+
 /// Parses a PEM private key. Never prompts: an encrypted key makes OpenSSL
 /// ask the callback for a passphrase, which refuses at once.
 fn parse_key(pem: &[u8]) -> Result<PKey<Private>, IdentityError> {
@@ -281,7 +295,9 @@ pub fn reload(
 /// The CA bundle trusted for the distributor's certificate.
 pub fn load_trust(ca_file: &Path) -> Result<Vec<X509>, IdentityError> {
     const CA: &str = "/identity/ca_file";
-    let pem = read(ca_file, CA)?;
+    let file = File::open(ca_file).map_err(unavailable(CA))?;
+    not_writable_by_others(&file, CA)?;
+    let pem = read_open(&file, CA)?;
     X509::stack_from_pem(&pem)
         .ok()
         .filter(|c| !c.is_empty())
```

Implementation patch for `crates/gateway-distribution/src/paths.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/paths.rs b/crates/gateway-distribution/src/paths.rs
--- a/crates/gateway-distribution/src/paths.rs
+++ b/crates/gateway-distribution/src/paths.rs
@@ -10,6 +10,8 @@ use std::path::{Component, Path, PathBuf};
 
 use gateway_config::Problem;
 
+use crate::bootstrap::Bootstrap;
+
 pub const PATH_NOT_ALLOWED: &str = "PATH_NOT_ALLOWED";
 
 /// One root: as written in the bootstrap (made absolute and normalised)
@@ -73,6 +75,21 @@ impl PathPolicy {
         }
     }
 
+    /// The bootstrap's roots; the identity files, the bootstrap file and
+    /// the cache directory are denied.
+    pub fn for_bootstrap(bootstrap: &Bootstrap) -> Self {
+        Self::new(
+            bootstrap.allowed_roots.clone(),
+            &[
+                &bootstrap.certificate_file,
+                &bootstrap.private_key_file,
+                &bootstrap.ca_file,
+                &bootstrap.path,
+            ],
+            &[&bootstrap.cache.directory],
+        )
+    }
+
     fn inside_lexically(&self, path: &Path) -> bool {
         self.roots.iter().any(|root| {
             path.starts_with(&root.written)
```

Implementation patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -11,7 +11,7 @@
 //! snapshots go through `Reloader::apply_bytes`.
 
 use std::net::SocketAddr;
-use std::path::Path;
+use std::path::{Path, PathBuf};
 use std::sync::atomic::{AtomicBool, Ordering};
 use std::sync::mpsc::{self, RecvTimeoutError};
 use std::sync::{Arc, Mutex, OnceLock};
@@ -21,6 +21,7 @@ use gateway_config::{CompiledConfig, Problem};
 use gateway_distribution::bootstrap::{self, Bootstrap, BootstrapError};
 use gateway_distribution::client::{self, ClientConfig, ClientHandle};
 use gateway_distribution::identity::{self, IdentityError, now_ms};
+use gateway_distribution::paths::PathPolicy;
 use gateway_distribution::{
     Apply, ApplyFailure, ApplyOutcome, EventLevel, Events, ManagedStatus, VerifiedSnapshot,
 };
@@ -162,11 +163,18 @@ fn register_metrics(metrics: &Metrics, status: &Arc<ManagedStatus>) {
     );
 }
 
-/// Compiles snapshot bytes like a configuration file. The bootstrap owns the
-/// admin socket and metrics address: different snapshot values are ignored,
-/// with one `managed_field_ignored` warning each (spec §3.5).
+/// Compiles snapshot bytes like a configuration file, then confines the
+/// node-local paths it names to `files.allowed_roots` (C3 spec §10.8). The
+/// bootstrap owns the admin socket and metrics address: different snapshot
+/// values are ignored, with one `managed_field_ignored` warning each (C2
+/// spec §3.5).
 fn load_snapshot(bootstrap: &Bootstrap, bytes: &[u8]) -> Result<Loaded, Vec<Problem>> {
     let (config, sha256) = config_file::compile_bytes(bytes).map_err(|error| error.problems)?;
+    let refused =
+        PathPolicy::for_bootstrap(bootstrap).check_all(&snapshot_paths(bootstrap, &config));
+    if !refused.is_empty() {
+        return Err(refused);
+    }
     for pointer in ignored_fields(&config, &bootstrap.admin_socket, bootstrap.metrics_address) {
         emit(
             Level::Warn,
@@ -177,6 +185,40 @@ fn load_snapshot(bootstrap: &Bootstrap, bytes: &[u8]) -> Result<Loaded, Vec<Prob
     Ok(Loaded { config, sha256 })
 }
 
+/// The node-local paths a snapshot names, absolute, with their pointers:
+/// `plugin_root` resolves against the bootstrap directory (as the runtime
+/// resolves it in managed mode), TLS files against the working directory
+/// (as `listener_tls` and the upstream CA bundle open them).
+fn snapshot_paths(bootstrap: &Bootstrap, config: &CompiledConfig) -> Vec<(String, PathBuf)> {
+    let spec = &config.native.spec;
+    let cwd = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("/"));
+    let mut paths = Vec::new();
+    if let Some(root) = &spec.plugin_root {
+        paths.push((
+            "/spec/plugin_root".to_string(),
+            bootstrap.directory().join(root),
+        ));
+    }
+    for (i, listener) in spec.listeners.iter().enumerate() {
+        if let Some(tls) = &listener.tls {
+            paths.push((
+                format!("/spec/listeners/{i}/tls/certificate_file"),
+                cwd.join(&tls.certificate_file),
+            ));
+            paths.push((
+                format!("/spec/listeners/{i}/tls/private_key_file"),
+                cwd.join(&tls.private_key_file),
+            ));
+        }
+    }
+    for (i, backend) in spec.backends.iter().enumerate() {
+        if let Some(ca_file) = &backend.tls.ca_file {
+            paths.push((format!("/spec/backends/{i}/tls/ca_file"), cwd.join(ca_file)));
+        }
+    }
+    paths
+}
+
 /// The snapshot fields the bootstrap owns whose values differ from it.
 fn ignored_fields(
     config: &CompiledConfig,
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib -- bootstrap:: identity:: paths::` and `cargo test --locked -p gatewayd --bin gatewayd managed::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib -- bootstrap:: identity:: paths::` → exit 0:

```text
test result: ok. 32 passed; 0 failed; 0 ignored; 0 measured; 41 filtered out
```

`cargo test --locked -p gatewayd --bin gatewayd managed::` → exit 0:

```text
test result: ok. 7 passed; 0 failed; 2 ignored; 0 measured; 49 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add contracts/config/managed-bootstrap-v1alpha1.schema.json crates/gateway-distribution/src/bootstrap.rs \
  crates/gateway-distribution/src/identity.rs crates/gateway-distribution/src/paths.rs crates/gateway-distribution/src/client.rs \
  apps/gatewayd/src/managed.rs
git commit -m "feat(distribution): bootstrap cache, files and health sections; refuse paths outside the allowed roots" \
  -m "Closes C2 review L3 and L4."
```

---

### Task 5: The disk cache (`cache.rs`)

The two files of spec §10.2: format, atomic write, the eight load checks with their reasons, `.rejected` renames, the contact file, and the directory check shared by `check` and `serve`. `VerifiedSnapshot` gains the two envelope fields the cache must persist.

**Files:**
- Create: `crates/gateway-distribution/src/cache.rs`
- Modify: `crates/gateway-distribution/Cargo.toml` (`libc = "0.2"`), `Cargo.lock` (adds `"libc"` to `gateway-distribution`'s dependencies only), `crates/gateway-distribution/src/envelope.rs` (`VerifiedSnapshot`), `crates/gateway-distribution/src/lib.rs`, `apps/gatewayd/src/managed.rs` (test fixture only)

**Interfaces:**
- Consumes: Task 2 `Clock`, `staleness::fresh_at`; C2 `envelope::{verify, VerifiedSnapshot, RevisionKey}`, `client::Events`.
- Produces:
  - `envelope::VerifiedSnapshot` gains `pub max_stale_seconds: u64` and `pub minimum_runtime_version: String` (copied from the proto `Snapshot`).
  - `cache::{SNAPSHOT_FILE = "snapshot.v1", CONTACT_FILE = "contact.v1", SNAPSHOT_CAP: u64 = 6_291_456, CONTACT_CAP: u64 = 4096, CACHE_DIRECTORY_INVALID}`; `cache::euid() -> u32`; `cache::check_directory(dir: &Path, create: bool) -> Result<(), Problem>` (pointer `/cache/directory`).
  - `cache::LoadResult { Servable, Intact, Rejected, Absent }` with `as_str()`; `cache::CacheLoad { pub at_ms: i64, pub result: LoadResult, pub reason: Option<&'static str>, pub revision: Option<RevisionKey>, pub stored_at_ms: Option<i64>, pub snapshot: Option<VerifiedSnapshot>, pub last_contact_ms: Option<i64> }`.
  - `cache::Cache::open(dir: &Path, node_id: &str, runtime_version: &str, capabilities: Vec<String>, clock: Arc<dyn Clock>, events: Events) -> Result<Cache, Problem>` (creates the directory, removes `*.tmp-*`); `Cache::store(&self, &VerifiedSnapshot) -> io::Result<i64>` (returns `stored_at_ms`); `Cache::store_contact(&self, source_id: &str, wall_ms: i64) -> io::Result<()>`; `Cache::load(&self) -> CacheLoad`; `Cache::directory(&self) -> &Path`.
  - Test helpers in `cache::tests` (`pub(crate)`): `sink()`, `private_dir()`, `open(..)`, `verified(..)`, used by Task 8's client tests.

- [ ] **Step 1: Write the failing tests**

A stored snapshot loads back servable with its revision; `contact.v1` replaces `stored_at_ms` and staleness decides servability; each load check has its reason and bad files are set aside; a leftover temporary file is removed and a write replaces atomically; a bad contact file is set aside and `stored_at_ms` counts; the directory must be private and owned. `managed.rs`'s test `verified()` literal gains the two new `VerifiedSnapshot` fields.

Patch for `crates/gateway-distribution/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/lib.rs b/crates/gateway-distribution/src/lib.rs
--- a/crates/gateway-distribution/src/lib.rs
+++ b/crates/gateway-distribution/src/lib.rs
@@ -4,6 +4,7 @@
 
 pub mod backoff;
 pub mod bootstrap;
+pub mod cache;
 pub mod client;
 pub mod clock;
 pub mod connector;
```

Create `crates/gateway-distribution/src/cache.rs` with its test module; the implementation goes above it in Step 3:

```rust
#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::clock::TestClock;
    use crate::envelope::tests::{SET, snapshot};
    use std::os::unix::fs::PermissionsExt;
    use std::sync::Mutex;
    use std::time::Duration;

    pub type Seen = Arc<Mutex<Vec<(String, Value)>>>;

    pub fn sink() -> (Events, Seen) {
        let seen: Seen = Arc::new(Mutex::new(Vec::new()));
        let s = Arc::clone(&seen);
        (
            Arc::new(move |_, name, fields| s.lock().unwrap().push((name.to_string(), fields))),
            seen,
        )
    }

    pub fn private_dir(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("zaaf-cache-{label}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        DirBuilder::new().mode(0o700).create(&dir).unwrap();
        dir
    }

    pub fn open(dir: &Path, clock: &Arc<TestClock>) -> (Cache, Seen) {
        let (events, seen) = sink();
        let cache = Cache::open(
            dir,
            "edge-1",
            "0.2.0",
            vec!["routing".into(), "managed".into()],
            Arc::clone(clock) as Arc<dyn Clock>,
            events,
        )
        .unwrap();
        (cache, seen)
    }

    pub fn verified(generation: u64, max_stale_seconds: u64) -> VerifiedSnapshot {
        let mut s = snapshot(2, generation, br#"{"kind":"GatewayConfig"}"#);
        s.max_stale_seconds = max_stale_seconds;
        envelope::verify(s, "0.2.0").unwrap()
    }

    fn reasons(seen: &Seen) -> Vec<String> {
        seen.lock()
            .unwrap()
            .iter()
            .filter(|(n, _)| n == "cache_rejected")
            .map(|(_, f)| {
                format!(
                    "{}:{}",
                    f["file"].as_str().unwrap(),
                    f["reason"].as_str().unwrap()
                )
            })
            .collect()
    }

    #[test]
    fn a_stored_snapshot_loads_back_servable_with_its_revision() {
        let dir = private_dir("roundtrip");
        let clock = TestClock::new(1_700_000_000_000);
        let (cache, seen) = open(&dir, &clock);
        assert_eq!(cache.load().result, LoadResult::Absent);
        let snap = verified(7, 0);
        assert_eq!(cache.store(&snap).unwrap(), 1_700_000_000_000);
        let mode = std::fs::metadata(dir.join(SNAPSHOT_FILE)).unwrap().mode() & 0o777;
        assert_eq!(mode, 0o600);
        let text = std::fs::read_to_string(dir.join(SNAPSHOT_FILE)).unwrap();
        let (header, body) = text.split_once('\n').unwrap();
        assert_eq!(
            header,
            format!(
                "zaaf-managed-cache 1 sha256={}",
                hex(&openssl::sha::sha256(body.as_bytes()))
            )
        );
        let load = cache.load();
        assert_eq!((load.result, load.reason), (LoadResult::Servable, None));
        assert_eq!(load.revision.as_ref().unwrap(), &snap.revision);
        assert_eq!(
            load.last_contact_ms,
            Some(1_700_000_000_000),
            "stored_at_ms without contact.v1"
        );
        let back = load.snapshot.unwrap();
        assert_eq!(back.payload, snap.payload);
        assert_eq!(back.deployment_set_id, SET);
        assert!(reasons(&seen).is_empty());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn contact_v1_replaces_stored_at_and_staleness_decides_servability() {
        let dir = private_dir("contact");
        let clock = TestClock::new(10_000_000);
        let (cache, seen) = open(&dir, &clock);
        cache.store(&verified(3, 1800)).unwrap();
        let source = format!("control-plane:{SET}");
        clock.advance(Duration::from_secs(100));
        cache.store_contact(&source, clock.wall_ms()).unwrap();
        clock.advance(Duration::from_secs(1790));
        let load = cache.load();
        assert_eq!(load.result, LoadResult::Servable);
        assert_eq!(load.last_contact_ms, Some(10_100_000));
        clock.advance(Duration::from_secs(10));
        let load = cache.load();
        assert_eq!(
            (load.result, load.reason),
            (LoadResult::Intact, Some("stale"))
        );
        assert!(load.revision.is_some(), "a stale cache still fences");
        assert!(dir.join(SNAPSHOT_FILE).exists(), "kept");
        // Another source's contact is ignored: stored_at_ms counts.
        cache
            .store_contact("control-plane:other", clock.wall_ms())
            .unwrap();
        assert_eq!(cache.load().last_contact_ms, Some(10_000_000));
        // A contact in the future is clamped to now.
        cache
            .store_contact(&source, clock.wall_ms() + 60_000)
            .unwrap();
        let load = cache.load();
        assert_eq!(load.last_contact_ms, Some(clock.wall_ms()));
        assert!(
            seen.lock()
                .unwrap()
                .iter()
                .any(|(n, _)| n == "cache_clock_skew")
        );
        std::fs::remove_dir_all(dir).unwrap();
    }

    fn corrupt(
        dir: &Path,
        clock: &Arc<TestClock>,
        edit: impl Fn(&Path),
    ) -> (CacheLoad, Vec<String>) {
        let (cache, seen) = open(dir, clock);
        cache.store(&verified(4, 0)).unwrap();
        edit(&dir.join(SNAPSHOT_FILE));
        let load = cache.load();
        (load, reasons(&seen))
    }

    #[test]
    fn each_load_check_has_its_reason_and_bad_files_are_set_aside() {
        let dir = private_dir("checks");
        let clock = TestClock::new(1_000_000);
        let rewrite = |path: &Path, body: &str| {
            std::fs::write(path, encode(body.as_bytes())).unwrap();
        };
        let body = |path: &Path| -> Value {
            let text = std::fs::read_to_string(path).unwrap();
            serde_json::from_str(text.split_once('\n').unwrap().1).unwrap()
        };
        type Edit = Box<dyn Fn(&Path)>;
        let cases: Vec<(&str, Edit)> = vec![
            (
                "permissions",
                Box::new(|p| {
                    std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o644)).unwrap()
                }),
            ),
            (
                "permissions",
                Box::new(|p| {
                    let real = p.with_file_name("real");
                    std::fs::rename(p, &real).unwrap();
                    std::os::unix::fs::symlink(&real, p).unwrap();
                }),
            ),
            (
                "too_large",
                Box::new(|p| {
                    let file = OpenOptions::new().append(true).open(p).unwrap();
                    file.set_len(SNAPSHOT_CAP + 1).unwrap();
                }),
            ),
            (
                "checksum",
                Box::new(|p| {
                    let mut bytes = std::fs::read(p).unwrap();
                    let last = bytes.len() - 2;
                    bytes[last] ^= 1;
                    std::fs::write(p, bytes).unwrap();
                }),
            ),
            (
                "checksum",
                Box::new(|p| {
                    let bytes = std::fs::read(p).unwrap();
                    std::fs::write(p, &bytes[..bytes.len() / 2]).unwrap();
                }),
            ),
            (
                "format",
                Box::new(move |p| {
                    let mut v = body(p);
                    v["extra"] = json!(1);
                    rewrite(p, &v.to_string());
                }),
            ),
            (
                "node_mismatch",
                Box::new(move |p| {
                    let mut v = body(p);
                    v["node_id"] = json!("edge-2");
                    rewrite(p, &v.to_string());
                }),
            ),
            (
                "checksum",
                Box::new(move |p| {
                    let mut v = body(p);
                    v["payload_base64"] = json!(openssl::base64::encode_block(b"{}"));
                    rewrite(p, &v.to_string());
                }),
            ),
        ];
        for (i, (reason, edit)) in cases.into_iter().enumerate() {
            let _ = std::fs::remove_file(dir.join("real"));
            let (load, seen) = corrupt(&dir, &clock, edit);
            assert_eq!(
                (load.result, load.reason),
                (LoadResult::Rejected, Some(reason)),
                "case {i}"
            );
            assert!(load.revision.is_none(), "case {i}");
            assert_eq!(seen, [format!("snapshot.v1:{reason}")], "case {i}");
            assert!(!dir.join(SNAPSHOT_FILE).exists(), "case {i}");
            assert!(dir.join("snapshot.v1.rejected").exists(), "case {i}");
        }
        // Check 7 keeps the file: the envelope no longer verifies.
        let (load, seen) = corrupt(&dir, &clock, |p| {
            let mut v = body(p);
            v["required_capabilities"] = json!(["routing", "teleport"]);
            rewrite(p, &v.to_string());
        });
        assert_eq!(
            (load.result, load.reason),
            (LoadResult::Intact, Some("envelope"))
        );
        assert_eq!(seen, ["snapshot.v1:envelope"]);
        assert!(dir.join(SNAPSHOT_FILE).exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_leftover_temporary_file_is_removed_and_a_write_replaces_atomically() {
        let dir = private_dir("leftover");
        let clock = TestClock::new(1_000);
        std::fs::write(dir.join("snapshot.v1.tmp-99999"), b"half").unwrap();
        std::fs::write(dir.join("unrelated"), b"keep").unwrap();
        let (cache, _) = open(&dir, &clock);
        assert!(!dir.join("snapshot.v1.tmp-99999").exists());
        assert!(dir.join("unrelated").exists());
        cache.store(&verified(1, 0)).unwrap();
        cache.store(&verified(2, 0)).unwrap();
        assert_eq!(cache.load().revision.unwrap().generation, 2);
        let names: Vec<String> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .filter(|n| n.contains(".tmp-"))
            .collect();
        assert!(names.is_empty(), "{names:?}");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_bad_contact_file_is_set_aside_and_stored_at_counts() {
        let dir = private_dir("badcontact");
        let clock = TestClock::new(50_000);
        let (cache, seen) = open(&dir, &clock);
        cache.store(&verified(1, 0)).unwrap();
        std::fs::write(
            dir.join(CONTACT_FILE),
            b"zaaf-managed-cache 1 sha256=00\n{}",
        )
        .unwrap();
        std::fs::set_permissions(
            dir.join(CONTACT_FILE),
            std::fs::Permissions::from_mode(0o600),
        )
        .unwrap();
        let load = cache.load();
        assert_eq!(load.result, LoadResult::Servable);
        assert_eq!(load.last_contact_ms, Some(50_000));
        assert_eq!(reasons(&seen), ["contact.v1:checksum"]);
        assert!(dir.join("contact.v1.rejected").exists());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn the_directory_must_be_private_and_owned() {
        let base = private_dir("directory");
        let made = base.join("made");
        check_directory(&made, false).unwrap();
        assert!(!made.exists(), "check never creates");
        check_directory(&made, true).unwrap();
        assert_eq!(std::fs::metadata(&made).unwrap().mode() & 0o777, 0o700);
        std::fs::set_permissions(&made, std::fs::Permissions::from_mode(0o755)).unwrap();
        let problem = check_directory(&made, true).unwrap_err();
        assert_eq!(
            (problem.code, problem.pointer.as_str()),
            (CACHE_DIRECTORY_INVALID, "/cache/directory")
        );
        std::fs::write(base.join("file"), b"x").unwrap();
        assert!(check_directory(&base.join("file"), true).is_err());
        assert!(check_directory(&base.join("no/parent"), true).is_err());
        std::os::unix::fs::symlink(&base, base.join("link")).unwrap();
        assert!(
            check_directory(&base.join("link"), true).is_err(),
            "a symlink is refused"
        );
        std::fs::remove_dir_all(base).unwrap();
    }
}
```

Test patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -700,6 +700,8 @@ mod tests {
             },
             required_capabilities: vec![],
             payload: payload.to_vec(),
+            max_stale_seconds: 0,
+            minimum_runtime_version: String::new(),
         }
     }
 
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error: cannot find macro `json` in this scope
```

- [ ] **Step 3: Implement**

`libc` is already in `Cargo.lock` (0.2.191) through other crates; the lock change only lists it under `gateway-distribution`. If `cargo build --locked` still reports that the lock needs updating, run `cargo update -p gateway-distribution --offline` once and check that `git diff Cargo.lock` shows only the added `"libc",` line.

Patch for `crates/gateway-distribution/Cargo.toml` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/Cargo.toml b/crates/gateway-distribution/Cargo.toml
--- a/crates/gateway-distribution/Cargo.toml
+++ b/crates/gateway-distribution/Cargo.toml
@@ -11,6 +11,7 @@ publish.workspace = true
 gateway-config.workspace = true
 http = "1"
 hyper-util = { version = "0.1", default-features = false, features = ["tokio"] }
+libc = "0.2"
 openssl.workspace = true
 serde_json.workspace = true
 prost = { version = "=0.14.6", default-features = false, features = ["std", "derive"] }
```

Patch for `Cargo.lock` (apply with `git apply`):

```diff
diff --git a/Cargo.lock b/Cargo.lock
--- a/Cargo.lock
+++ b/Cargo.lock
@@ -662,6 +662,7 @@ dependencies = [
  "h2",
  "http",
  "hyper-util",
+ "libc",
  "openssl",
  "prost",
  "regex",
```

Implementation patch for `crates/gateway-distribution/src/envelope.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/envelope.rs b/crates/gateway-distribution/src/envelope.rs
--- a/crates/gateway-distribution/src/envelope.rs
+++ b/crates/gateway-distribution/src/envelope.rs
@@ -93,6 +93,10 @@ pub struct VerifiedSnapshot {
     pub revision: RevisionKey,
     pub required_capabilities: Vec<String>,
     pub payload: Vec<u8>,
+    /// The revision's staleness limit in seconds; 0 means none (C3 §10.6).
+    pub max_stale_seconds: u64,
+    /// Kept for the disk cache, which rebuilds and re-verifies the envelope.
+    pub minimum_runtime_version: String,
 }
 
 /// Decimal `1 ≤ epoch ≤ 2^63−1` with no leading zeros.
@@ -249,6 +253,8 @@ pub fn verify(
         },
         required_capabilities: snapshot.required_capabilities,
         payload: snapshot.runtime_config_json,
+        max_stale_seconds: snapshot.max_stale_seconds,
+        minimum_runtime_version: snapshot.minimum_runtime_version,
     })
 }
 
```

Insert above `#[cfg(test)]` in `crates/gateway-distribution/src/cache.rs`:

```rust
//! The disk cache (C3 spec §10.2): the last ACKed snapshot (`snapshot.v1`)
//! and the last control-plane contact (`contact.v1`), so a node restarts
//! while the control plane is down and keeps its fencing state. Each file
//! is one header line `zaaf-managed-cache 1 sha256=<hex>` (the SHA-256 of
//! the rest, which detects truncation and corruption; not a signature)
//! and a JSON body with exactly the keys below. Written only by the node:
//! a temporary file created with `O_EXCL | O_NOFOLLOW`, mode 0600, fsync,
//! rename, fsync of the directory. The cache holds the published document
//! only: never a private key or a secret value.

use std::fs::{DirBuilder, File, OpenOptions};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use gateway_config::Problem;
use serde_json::{Map, Value, json};

use crate::client::{EventLevel, Events};
use crate::clock::Clock;
use crate::envelope::{self, PAYLOAD_FORMAT, RevisionKey, VerifiedSnapshot, hex};
use crate::proto;
use crate::staleness::fresh_at;

pub const SNAPSHOT_FILE: &str = "snapshot.v1";
pub const CONTACT_FILE: &str = "contact.v1";
pub const SNAPSHOT_CAP: u64 = 6_291_456;
pub const CONTACT_CAP: u64 = 4096;
pub const CACHE_DIRECTORY_INVALID: &str = "CACHE_DIRECTORY_INVALID";
const POINTER: &str = "/cache/directory";
const HEADER_PREFIX: &str = "zaaf-managed-cache 1 sha256=";
const SNAPSHOT_KEYS: [&str; 11] = [
    "kind",
    "node_id",
    "deployment_set_id",
    "revision",
    "payload_format",
    "required_capabilities",
    "max_stale_seconds",
    "minimum_runtime_version",
    "runtime_version",
    "stored_at_ms",
    "payload_base64",
];
const REVISION_KEYS: [&str; 5] = [
    "source_id",
    "epoch",
    "generation",
    "snapshot_id",
    "payload_sha256",
];
const CONTACT_KEYS: [&str; 4] = ["kind", "node_id", "source_id", "last_contact_at_ms"];

/// The effective user id the cache files must belong to.
pub fn euid() -> u32 {
    // SAFETY: geteuid has no preconditions and cannot fail.
    unsafe { libc::geteuid() }
}

fn refuse(message: impl Into<String>) -> Problem {
    Problem::new(CACHE_DIRECTORY_INVALID, POINTER, message)
}

/// The cache directory: a directory (not a symlink) owned by this user with
/// `mode & 0o077 == 0`. With `create`, a missing directory whose parent
/// exists is created with mode 0700; without (`gatewayd check`), such a
/// directory passes.
pub fn check_directory(dir: &Path, create: bool) -> Result<(), Problem> {
    match std::fs::symlink_metadata(dir) {
        Ok(_) => {}
        Err(error) if error.kind() == ErrorKind::NotFound => {
            let parent_exists = dir.parent().is_some_and(Path::is_dir);
            if !parent_exists {
                return Err(refuse("the cache directory and its parent do not exist"));
            }
            if !create {
                return Ok(());
            }
            DirBuilder::new().mode(0o700).create(dir).map_err(|error| {
                refuse(format!(
                    "cannot create the cache directory: {}",
                    error.kind()
                ))
            })?;
        }
        Err(error) => {
            return Err(refuse(format!(
                "cannot check the cache directory: {}",
                error.kind()
            )));
        }
    }
    let meta = std::fs::symlink_metadata(dir).map_err(|error| {
        refuse(format!(
            "cannot check the cache directory: {}",
            error.kind()
        ))
    })?;
    if !meta.is_dir() {
        return Err(refuse("the cache directory is not a directory"));
    }
    if meta.uid() != euid() {
        return Err(refuse(
            "the cache directory must be owned by the gatewayd user",
        ));
    }
    if meta.mode() & 0o077 != 0 {
        return Err(refuse(
            "the cache directory must have no group or other permission bits",
        ));
    }
    Ok(())
}

/// Header line plus body.
fn encode(body: &[u8]) -> Vec<u8> {
    let mut bytes = format!("{HEADER_PREFIX}{}\n", hex(&openssl::sha::sha256(body))).into_bytes();
    bytes.extend_from_slice(body);
    bytes
}

/// The body when the header line is exact and its digest matches.
fn decode(bytes: &[u8]) -> Option<&[u8]> {
    let newline = bytes.iter().position(|b| *b == b'\n')?;
    let header = std::str::from_utf8(&bytes[..newline]).ok()?;
    let digest = header.strip_prefix(HEADER_PREFIX)?;
    let lower_hex = digest.len() == 64
        && digest
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    let body = &bytes[newline + 1..];
    (lower_hex && digest == hex(&openssl::sha::sha256(body))).then_some(body)
}

/// Exactly `keys`, no more.
fn exact<'a>(value: &'a Value, keys: &[&str]) -> Option<&'a Map<String, Value>> {
    let map = value.as_object()?;
    (map.len() == keys.len() && keys.iter().all(|k| map.contains_key(*k))).then_some(map)
}

fn sha_from_hex(text: &str) -> Option<[u8; 32]> {
    if text.len() != 64 {
        return None;
    }
    let mut out = [0u8; 32];
    for (i, chunk) in text.as_bytes().chunks(2).enumerate() {
        let pair = std::str::from_utf8(chunk).ok()?;
        out[i] = u8::from_str_radix(pair, 16).ok()?;
    }
    (hex(&out) == text).then_some(out)
}

/// `snapshot.v1` as read back: the revision (the fencing state) and the
/// envelope fields.
struct Stored {
    deployment_set_id: String,
    revision: RevisionKey,
    required_capabilities: Vec<String>,
    max_stale_seconds: u64,
    minimum_runtime_version: String,
    stored_at_ms: i64,
    payload: Vec<u8>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LoadResult {
    /// Checks 1–8 passed: startup may serve it.
    Servable,
    /// Checks 1–6 passed: its revision fences, it does not serve.
    Intact,
    /// A check 1–6 failed; the file was renamed `<name>.rejected`.
    Rejected,
    Absent,
}

impl LoadResult {
    pub fn as_str(self) -> &'static str {
        match self {
            LoadResult::Servable => "servable",
            LoadResult::Intact => "intact",
            LoadResult::Rejected => "rejected",
            LoadResult::Absent => "absent",
        }
    }
}

/// What `Cache::load` found.
#[derive(Debug, Clone)]
pub struct CacheLoad {
    pub at_ms: i64,
    pub result: LoadResult,
    /// The failed check: `permissions`, `too_large`, `checksum`, `format`,
    /// `node_mismatch`, `envelope` or `stale`.
    pub reason: Option<&'static str>,
    /// Intact or servable: the persisted fencing state.
    pub revision: Option<RevisionKey>,
    pub stored_at_ms: Option<i64>,
    /// Servable: the snapshot startup applies when the wait ends.
    pub snapshot: Option<VerifiedSnapshot>,
    /// `contact.v1`, else `stored_at_ms`; never in the future.
    pub last_contact_ms: Option<i64>,
}

pub struct Cache {
    dir: PathBuf,
    node_id: String,
    runtime_version: String,
    capabilities: Vec<String>,
    clock: Arc<dyn Clock>,
    events: Events,
}

impl Cache {
    /// Checks (and creates) the directory and removes `*.tmp-*` files a
    /// crash left behind.
    pub fn open(
        dir: &Path,
        node_id: &str,
        runtime_version: &str,
        capabilities: Vec<String>,
        clock: Arc<dyn Clock>,
        events: Events,
    ) -> Result<Self, Problem> {
        check_directory(dir, true)?;
        if let Ok(entries) = std::fs::read_dir(dir) {
            for entry in entries.flatten() {
                let name = entry.file_name();
                let name = name.to_string_lossy();
                let ours = name.starts_with(SNAPSHOT_FILE) || name.starts_with(CONTACT_FILE);
                if ours && name.contains(".tmp-") {
                    let _ = std::fs::remove_file(entry.path());
                }
            }
        }
        Ok(Self {
            dir: dir.to_path_buf(),
            node_id: node_id.to_string(),
            runtime_version: runtime_version.to_string(),
            capabilities,
            clock,
            events,
        })
    }

    pub fn directory(&self) -> &Path {
        &self.dir
    }

    /// Temporary file, fsync, rename over `name`, fsync of the directory.
    fn write_atomic(&self, name: &str, body: &[u8]) -> std::io::Result<()> {
        let temporary = self.dir.join(format!("{name}.tmp-{}", std::process::id()));
        let written = (|| {
            let mut file = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .custom_flags(libc::O_NOFOLLOW)
                .open(&temporary)?;
            file.write_all(&encode(body))?;
            file.sync_all()?;
            std::fs::rename(&temporary, self.dir.join(name))?;
            File::open(&self.dir)?.sync_all()
        })();
        if written.is_err() {
            let _ = std::fs::remove_file(&temporary);
        }
        written
    }

    /// Writes `snapshot.v1`; returns its `stored_at_ms`.
    pub fn store(&self, snapshot: &VerifiedSnapshot) -> std::io::Result<i64> {
        let stored_at_ms = self.clock.wall_ms();
        let r = &snapshot.revision;
        let body = json!({
            "kind": "snapshot",
            "node_id": self.node_id,
            "deployment_set_id": snapshot.deployment_set_id,
            "revision": {
                "source_id": r.source_id,
                "epoch": r.epoch.to_string(),
                "generation": r.generation,
                "snapshot_id": r.snapshot_id,
                "payload_sha256": r.sha_hex(),
            },
            "payload_format": PAYLOAD_FORMAT,
            "required_capabilities": snapshot.required_capabilities,
            "max_stale_seconds": snapshot.max_stale_seconds,
            "minimum_runtime_version": snapshot.minimum_runtime_version,
            "runtime_version": self.runtime_version,
            "stored_at_ms": stored_at_ms,
            "payload_base64": openssl::base64::encode_block(&snapshot.payload),
        });
        self.write_atomic(SNAPSHOT_FILE, body.to_string().as_bytes())?;
        Ok(stored_at_ms)
    }

    /// Writes `contact.v1`.
    pub fn store_contact(&self, source_id: &str, wall_ms: i64) -> std::io::Result<()> {
        let body = json!({
            "kind": "contact",
            "node_id": self.node_id,
            "source_id": source_id,
            "last_contact_at_ms": wall_ms,
        });
        self.write_atomic(CONTACT_FILE, body.to_string().as_bytes())
    }

    fn reject(&self, name: &str, reason: &'static str, rename: bool) {
        if rename {
            let from = self.dir.join(name);
            let _ = std::fs::rename(&from, self.dir.join(format!("{name}.rejected")));
        }
        (self.events)(
            EventLevel::Warn,
            "cache_rejected",
            json!({ "file": name, "reason": reason }),
        );
    }

    /// Checks 1–3: the body of `name`, `Ok(None)` when it does not exist.
    fn read_checked(&self, name: &str, cap: u64) -> Result<Option<Vec<u8>>, &'static str> {
        let path = self.dir.join(name);
        let file = match OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)
        {
            Ok(file) => file,
            Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
            Err(_) => return Err("permissions"),
        };
        let meta = file.metadata().map_err(|_| "permissions")?;
        if !meta.is_file() || meta.uid() != euid() || meta.mode() & 0o077 != 0 {
            return Err("permissions");
        }
        if meta.len() > cap {
            return Err("too_large");
        }
        let mut bytes = Vec::new();
        file.take(cap + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| "permissions")?;
        if bytes.len() as u64 > cap {
            return Err("too_large");
        }
        decode(&bytes)
            .map(<[u8]>::to_vec)
            .map(Some)
            .ok_or("checksum")
    }

    /// Checks 4–6 of `snapshot.v1`.
    fn parse_snapshot(&self, body: &[u8]) -> Result<Stored, &'static str> {
        let value: Value = serde_json::from_slice(body).map_err(|_| "format")?;
        let map = exact(&value, &SNAPSHOT_KEYS).ok_or("format")?;
        let text = |key: &str| map.get(key).and_then(Value::as_str).ok_or("format");
        let number = |key: &str| map.get(key).and_then(Value::as_u64).ok_or("format");
        if text("kind")? != "snapshot" || text("payload_format")? != PAYLOAD_FORMAT {
            return Err("format");
        }
        let revision =
            exact(map.get("revision").ok_or("format")?, &REVISION_KEYS).ok_or("format")?;
        let rtext = |key: &str| revision.get(key).and_then(Value::as_str).ok_or("format");
        let required_capabilities = map
            .get("required_capabilities")
            .and_then(Value::as_array)
            .ok_or("format")?
            .iter()
            .map(|c| c.as_str().map(str::to_string).ok_or("format"))
            .collect::<Result<Vec<_>, _>>()?;
        let stored = Stored {
            deployment_set_id: text("deployment_set_id")?.to_string(),
            revision: RevisionKey {
                source_id: rtext("source_id")?.to_string(),
                epoch: envelope::parse_epoch(rtext("epoch")?).ok_or("format")?,
                generation: revision
                    .get("generation")
                    .and_then(Value::as_u64)
                    .ok_or("format")?,
                snapshot_id: rtext("snapshot_id")?.to_string(),
                payload_sha256: sha_from_hex(rtext("payload_sha256")?).ok_or("format")?,
            },
            required_capabilities,
            max_stale_seconds: number("max_stale_seconds")?,
            minimum_runtime_version: text("minimum_runtime_version")?.to_string(),
            stored_at_ms: i64::try_from(number("stored_at_ms")?).map_err(|_| "format")?,
            payload: Vec::new(),
        };
        text("runtime_version")?;
        if text("node_id")? != self.node_id {
            return Err("node_mismatch");
        }
        let payload =
            openssl::base64::decode_block(text("payload_base64")?).map_err(|_| "checksum")?;
        if openssl::sha::sha256(&payload) != stored.revision.payload_sha256 {
            return Err("checksum");
        }
        Ok(Stored { payload, ..stored })
    }

    /// Check 7: the rebuilt envelope verifies as a control-plane snapshot
    /// would, and this node has every required capability.
    fn verify(&self, stored: &Stored) -> Option<VerifiedSnapshot> {
        let r = &stored.revision;
        let snapshot = proto::Snapshot {
            deployment_set_id: stored.deployment_set_id.clone(),
            revision: Some(r.to_proto()),
            payload_format: PAYLOAD_FORMAT.to_string(),
            runtime_config_json: stored.payload.clone(),
            required_capabilities: stored.required_capabilities.clone(),
            secrets: Vec::new(),
            max_stale_seconds: stored.max_stale_seconds,
            minimum_runtime_version: stored.minimum_runtime_version.clone(),
        };
        let verified = envelope::verify(snapshot, &self.runtime_version).ok()?;
        envelope::missing_capabilities(&verified.required_capabilities, &self.capabilities)
            .is_empty()
            .then_some(verified)
    }

    /// `contact.v1`'s time when it is valid and from `source_id`.
    fn contact(&self, source_id: &str) -> Option<i64> {
        let body = match self.read_checked(CONTACT_FILE, CONTACT_CAP) {
            Ok(Some(body)) => body,
            Ok(None) => return None,
            Err(reason) => {
                self.reject(CONTACT_FILE, reason, true);
                return None;
            }
        };
        let parsed = serde_json::from_slice::<Value>(&body).ok();
        let map = parsed.as_ref().and_then(|v| exact(v, &CONTACT_KEYS));
        let fields = map.and_then(|m| {
            let kind = m.get("kind")?.as_str()?;
            let node = m.get("node_id")?.as_str()?;
            let source = m.get("source_id")?.as_str()?;
            let at = i64::try_from(m.get("last_contact_at_ms")?.as_u64()?).ok()?;
            (kind == "contact").then_some((node, source, at))
        });
        match fields {
            None => {
                self.reject(CONTACT_FILE, "format", true);
                None
            }
            Some((node, _, _)) if node != self.node_id => {
                self.reject(CONTACT_FILE, "node_mismatch", true);
                None
            }
            Some((_, source, at)) => (source == source_id).then_some(at),
        }
    }

    /// Runs the eight load checks of spec §10.2 in order.
    pub fn load(&self) -> CacheLoad {
        let now = self.clock.wall_ms();
        let mut load = CacheLoad {
            at_ms: now,
            result: LoadResult::Absent,
            reason: None,
            revision: None,
            stored_at_ms: None,
            snapshot: None,
            last_contact_ms: None,
        };
        let stored = match self
            .read_checked(SNAPSHOT_FILE, SNAPSHOT_CAP)
            .and_then(|body| body.map(|b| self.parse_snapshot(&b)).transpose())
        {
            Ok(Some(stored)) => stored,
            Ok(None) => return load,
            Err(reason) => {
                self.reject(SNAPSHOT_FILE, reason, true);
                load.result = LoadResult::Rejected;
                load.reason = Some(reason);
                return load;
            }
        };
        (self.events)(
            EventLevel::Info,
            "cache_loaded",
            json!({ "generation": stored.revision.generation, "stored_at_ms": stored.stored_at_ms }),
        );
        let mut contact = self
            .contact(&stored.revision.source_id)
            .unwrap_or(stored.stored_at_ms);
        if contact > now {
            (self.events)(
                EventLevel::Warn,
                "cache_clock_skew",
                json!({ "last_contact_at_ms": contact, "now_ms": now }),
            );
            contact = now;
        }
        load.result = LoadResult::Intact;
        load.revision = Some(stored.revision.clone());
        load.stored_at_ms = Some(stored.stored_at_ms);
        load.last_contact_ms = Some(contact);
        let Some(verified) = self.verify(&stored) else {
            self.reject(SNAPSHOT_FILE, "envelope", false);
            load.reason = Some("envelope");
            return load;
        };
        if !fresh_at(contact, now, stored.max_stale_seconds) {
            self.reject(SNAPSHOT_FILE, "stale", false);
            load.reason = Some("stale");
            return load;
        }
        load.result = LoadResult::Servable;
        load.snapshot = Some(verified);
        load
    }
}

```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib cache::` and `cargo test --locked -p gatewayd --bin gatewayd managed::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib cache::` → exit 0:

```text
test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 73 filtered out
```

`cargo test --locked -p gatewayd --bin gatewayd managed::` → exit 0:

```text
test result: ok. 7 passed; 0 failed; 2 ignored; 0 measured; 49 filtered out
```

Then `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings` and `scripts/check-tls-backend.sh`: no output, guard passes.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/cache.rs crates/gateway-distribution/src/lib.rs crates/gateway-distribution/src/envelope.rs \
  crates/gateway-distribution/Cargo.toml Cargo.lock apps/gatewayd/src/managed.rs
git commit -m "feat(distribution): disk cache with checksummed atomic files and ordered load checks"
```

---

### Task 6: Status fields for the cache, staleness and startup

`ManagedStatus` gains what `/v1/status` shows in spec §10.9 (`state` `active_from_cache`, `staleness`, `cache`, `startup`, `health_address`) and the counters behind the cache metrics. Without `configure` (C2 callers) the new fields are `null`, so nothing else changes yet.

**Files:**
- Modify: `crates/gateway-distribution/src/status.rs`

**Interfaces:**
- Consumes: Task 2 `Staleness`; Task 5 `CacheLoad`, `LoadResult`; C2 `ManagedStatus`, `RevisionKey`.
- Produces: `status::Source { ControlPlane, Cache }`; `status::Settings { pub cache_enabled: bool, pub cache_directory: String, pub wait_seconds: u64, pub health_address: Option<String> }`; on `ManagedStatus`: `pub cache_writes_ok: AtomicU64`, `pub cache_writes_error: AtomicU64`, `configure(&self, Settings, Arc<Staleness>)`, `staleness(&self) -> Option<&Arc<Staleness>>`, `cache_written(&self, generation: u64, stored_at_ms: i64)`, `cache_write_failed(&self, at_ms: i64, kind: &str)`, `cache_loaded(&self, &CacheLoad)`, `cache_apply_failed(&self, at_ms: i64)` (reason `"apply_failed"`), `serving_from_cache(&self) -> bool`, `set_active_from_cache(&self, deployment_set_id: &str, revision: &RevisionKey)`. Task 8 adds `confirm_active`; Task 11 adds `active_source` and `identity_not_after_ms`.

- [ ] **Step 1: Write the failing tests**

The C3 fields follow the cache and the source; without C3 settings the new fields are `null`.

Test patch for `crates/gateway-distribution/src/status.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/status.rs b/crates/gateway-distribution/src/status.rs
--- a/crates/gateway-distribution/src/status.rs
+++ b/crates/gateway-distribution/src/status.rs
@@ -210,4 +210,101 @@ mod tests {
         );
         assert_eq!(lost["control_plane"]["next_attempt_at_ms"], 99);
     }
+
+    #[test]
+    fn the_c3_fields_follow_the_cache_and_the_source() {
+        use crate::cache::{CacheLoad, LoadResult};
+        use crate::clock::{Clock, TestClock};
+
+        let clock = TestClock::new(1_000_000);
+        let status = ManagedStatus::new("edge-1", "https://cp:8471");
+        let staleness = Arc::new(Staleness::new(
+            Arc::clone(&clock) as Arc<dyn Clock>,
+            Box::new(|_| {}),
+        ));
+        status.configure(
+            Settings {
+                cache_enabled: true,
+                cache_directory: "/var/lib/gateway/managed".into(),
+                wait_seconds: 15,
+                health_address: Some("127.0.0.1:9091".into()),
+            },
+            Arc::clone(&staleness),
+        );
+        let key = RevisionKey {
+            source_id: "control-plane:s".into(),
+            epoch: 2,
+            generation: 7,
+            snapshot_id: "s/2/7".into(),
+            payload_sha256: [0xab; 32],
+        };
+        status.cache_loaded(&CacheLoad {
+            at_ms: 1_000_000,
+            result: LoadResult::Servable,
+            reason: None,
+            revision: Some(key.clone()),
+            stored_at_ms: Some(900_000),
+            snapshot: None,
+            last_contact_ms: Some(950_000),
+        });
+        staleness.restore(950_000);
+        staleness.set_limit(1800);
+        status.set_active_from_cache("s", &key);
+        let cached = status.to_json();
+        assert_eq!(cached["state"], "active_from_cache");
+        assert_eq!(
+            cached["startup"],
+            json!({ "wait_seconds": 15, "source": "cache" })
+        );
+        assert_eq!(cached["health_address"], "127.0.0.1:9091");
+        assert_eq!(
+            cached["cache"],
+            json!({
+                "enabled": true,
+                "directory": "/var/lib/gateway/managed",
+                "stored": { "generation": 7, "stored_at_ms": 900_000 },
+                "last_write_at_ms": null,
+                "last_write_error": null,
+                "last_load": { "at_ms": 1_000_000, "result": "servable", "reason": null },
+            })
+        );
+        assert_eq!(
+            cached["staleness"],
+            json!({
+                "max_stale_seconds": 1800,
+                "last_contact_at_ms": 950_000,
+                "stale_at_ms": 950_000 + 1_800_000,
+                "stale": false,
+            })
+        );
+        assert!(status.serving_from_cache());
+
+        // The control plane's duplicate ACK confirms it; the source stays.
+        status.set_active("s", &key);
+        status.cache_write_failed(1_100_000, "permission denied");
+        let confirmed = status.to_json();
+        assert_eq!(confirmed["state"], "active");
+        assert_eq!(confirmed["startup"]["source"], "cache");
+        assert_eq!(confirmed["cache"]["last_write_error"], "permission denied");
+        assert!(!status.serving_from_cache());
+        status.cache_written(8, 1_200_000);
+        let written = status.to_json();
+        assert_eq!(written["cache"]["stored"]["generation"], 8);
+        assert_eq!(written["cache"]["last_write_error"], Value::Null);
+        assert_eq!(status.cache_writes_ok.load(Ordering::Relaxed), 1);
+        assert_eq!(status.cache_writes_error.load(Ordering::Relaxed), 1);
+    }
+
+    #[test]
+    fn without_c3_settings_the_new_fields_are_null() {
+        let status = ManagedStatus::new("edge-1", "https://cp:8471");
+        let json = status.to_json();
+        assert_eq!(json["staleness"], Value::Null);
+        assert_eq!(json["cache"], Value::Null);
+        assert_eq!(
+            json["startup"],
+            json!({ "wait_seconds": 0, "source": null })
+        );
+        assert_eq!(json["health_address"], Value::Null);
+    }
 }
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0433]: cannot find type `Arc` in this scope
error[E0433]: cannot find type `Staleness` in this scope
error[E0425]: cannot find type `Arc` in this scope
```

- [ ] **Step 3: Implement**

Implementation patch for `crates/gateway-distribution/src/status.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/status.rs b/crates/gateway-distribution/src/status.rs
--- a/crates/gateway-distribution/src/status.rs
+++ b/crates/gateway-distribution/src/status.rs
@@ -1,13 +1,48 @@
 //! What the node reports about managed mode: the `managed` object of
-//! `/v1/status` (spec §3.6) and the `managed_*` metrics. Written by the
-//! client thread, read by the admin and metrics threads.
+//! `/v1/status` (C2 spec §3.6, C3 spec §10.9) and the `managed_*` metrics.
+//! Written by the client and apply threads, read by the admin and metrics
+//! threads.
 
-use std::sync::Mutex;
 use std::sync::atomic::{AtomicU64, Ordering};
+use std::sync::{Arc, Mutex, OnceLock};
 
 use serde_json::{Value, json};
 
+use crate::cache::CacheLoad;
 use crate::envelope::{ApplyFailure, RevisionKey};
+use crate::staleness::Staleness;
+
+/// Where the serving revision came from at startup.
+#[derive(Debug, Clone, Copy, PartialEq, Eq)]
+pub enum Source {
+    ControlPlane,
+    Cache,
+}
+
+impl Source {
+    fn as_str(self) -> &'static str {
+        match self {
+            Source::ControlPlane => "control_plane",
+            Source::Cache => "cache",
+        }
+    }
+}
+
+/// The bootstrap settings `/v1/status` shows (C3 spec §10.9).
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct Settings {
+    pub cache_enabled: bool,
+    pub cache_directory: String,
+    pub wait_seconds: u64,
+    pub health_address: Option<String>,
+}
+
+#[derive(Debug, Clone, PartialEq, Eq)]
+struct LastLoad {
+    at_ms: i64,
+    result: &'static str,
+    reason: Option<&'static str>,
+}
 
 #[derive(Debug, Clone, PartialEq, Eq)]
 struct LastApply {
@@ -29,15 +64,28 @@ struct Inner {
     serial: String,
     not_after_ms: i64,
     loaded_at_ms: u64,
+    settings: Option<Settings>,
+    /// The active revision was applied from the cache and the control plane
+    /// has not confirmed it yet.
+    from_cache: bool,
+    source: Option<Source>,
+    /// `(generation, stored_at_ms)` of `snapshot.v1` as last written or loaded.
+    stored: Option<(u64, i64)>,
+    last_write_at_ms: Option<i64>,
+    last_write_error: Option<String>,
+    last_load: Option<LastLoad>,
 }
 
 pub struct ManagedStatus {
     node_id: String,
     endpoint: String,
     inner: Mutex<Inner>,
+    staleness: OnceLock<Arc<Staleness>>,
     pub apply_ack: AtomicU64,
     pub apply_nack: AtomicU64,
     pub reconnects: AtomicU64,
+    pub cache_writes_ok: AtomicU64,
+    pub cache_writes_error: AtomicU64,
 }
 
 impl ManagedStatus {
@@ -46,12 +94,71 @@ impl ManagedStatus {
             node_id: node_id.to_string(),
             endpoint: endpoint.to_string(),
             inner: Mutex::new(Inner::default()),
+            staleness: OnceLock::new(),
             apply_ack: AtomicU64::new(0),
             apply_nack: AtomicU64::new(0),
             reconnects: AtomicU64::new(0),
+            cache_writes_ok: AtomicU64::new(0),
+            cache_writes_error: AtomicU64::new(0),
+        }
+    }
+
+    /// The bootstrap settings and the staleness tracker, once at startup.
+    pub fn configure(&self, settings: Settings, staleness: Arc<Staleness>) {
+        self.lock().settings = Some(settings);
+        let _ = self.staleness.set(staleness);
+    }
+
+    pub fn staleness(&self) -> Option<&Arc<Staleness>> {
+        self.staleness.get()
+    }
+
+    /// `snapshot.v1` was written.
+    pub fn cache_written(&self, generation: u64, stored_at_ms: i64) {
+        self.cache_writes_ok.fetch_add(1, Ordering::Relaxed);
+        let mut inner = self.lock();
+        inner.stored = Some((generation, stored_at_ms));
+        inner.last_write_at_ms = Some(stored_at_ms);
+        inner.last_write_error = None;
+    }
+
+    /// Writing `snapshot.v1` failed with this `io` kind.
+    pub fn cache_write_failed(&self, at_ms: i64, kind: &str) {
+        self.cache_writes_error.fetch_add(1, Ordering::Relaxed);
+        let mut inner = self.lock();
+        inner.last_write_at_ms = Some(at_ms);
+        inner.last_write_error = Some(kind.to_string());
+    }
+
+    /// What startup found in the cache.
+    pub fn cache_loaded(&self, load: &CacheLoad) {
+        let mut inner = self.lock();
+        inner.last_load = Some(LastLoad {
+            at_ms: load.at_ms,
+            result: load.result.as_str(),
+            reason: load.reason,
+        });
+        inner.stored = load
+            .revision
+            .as_ref()
+            .zip(load.stored_at_ms)
+            .map(|(r, at)| (r.generation, at));
+    }
+
+    /// Applying the servable cache failed: `last_load.reason` names it.
+    pub fn cache_apply_failed(&self, at_ms: i64) {
+        let mut inner = self.lock();
+        if let Some(load) = inner.last_load.as_mut() {
+            load.at_ms = at_ms;
+            load.reason = Some("apply_failed");
         }
     }
 
+    /// 1 while the active revision came from the cache and is unconfirmed.
+    pub fn serving_from_cache(&self) -> bool {
+        self.lock().from_cache
+    }
+
     fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
         self.inner.lock().unwrap_or_else(|e| e.into_inner())
     }
@@ -111,10 +218,23 @@ impl ManagedStatus {
         });
     }
 
+    /// A revision from the control plane is active (applied, or a
+    /// duplicate ACK confirming the cached one): `state` is `active`.
     pub fn set_active(&self, deployment_set_id: &str, revision: &RevisionKey) {
+        self.activate(deployment_set_id, revision, Source::ControlPlane);
+    }
+
+    /// The cached revision is active, unconfirmed: `active_from_cache`.
+    pub fn set_active_from_cache(&self, deployment_set_id: &str, revision: &RevisionKey) {
+        self.activate(deployment_set_id, revision, Source::Cache);
+    }
+
+    fn activate(&self, deployment_set_id: &str, revision: &RevisionKey, source: Source) {
         let mut inner = self.lock();
         inner.deployment_set_id = Some(deployment_set_id.to_string());
         inner.active = Some(revision.clone());
+        inner.from_cache = source == Source::Cache;
+        inner.source.get_or_insert(source);
     }
 
     /// `(epoch, generation)` of the active revision, `(0, 0)` before one.
@@ -144,10 +264,34 @@ impl ManagedStatus {
                 "errors": l.errors.iter().map(|e| json!({ "code": e.code, "pointer": e.pointer, "message": e.message })).collect::<Vec<_>>(),
             })
         });
+        let state = match (&inner.active, inner.from_cache) {
+            (None, _) => "waiting_for_snapshot",
+            (Some(_), true) => "active_from_cache",
+            (Some(_), false) => "active",
+        };
+        let settings = inner.settings.clone();
+        let cache = settings.as_ref().map(|s| {
+            json!({
+                "enabled": s.cache_enabled,
+                "directory": s.cache_directory,
+                "stored": inner.stored.map(|(generation, stored_at_ms)| json!({ "generation": generation, "stored_at_ms": stored_at_ms })),
+                "last_write_at_ms": inner.last_write_at_ms,
+                "last_write_error": inner.last_write_error,
+                "last_load": inner.last_load.as_ref().map(|l| json!({ "at_ms": l.at_ms, "result": l.result, "reason": l.reason })),
+            })
+        });
+        let staleness = self.staleness.get().map(|s| s.to_json());
         json!({
             "node_id": self.node_id,
             "deployment_set_id": inner.deployment_set_id,
-            "state": if inner.active.is_some() { "active" } else { "waiting_for_snapshot" },
+            "state": state,
+            "staleness": staleness,
+            "cache": cache,
+            "startup": {
+                "wait_seconds": settings.as_ref().map_or(0, |s| s.wait_seconds),
+                "source": inner.source.map(Source::as_str),
+            },
+            "health_address": settings.as_ref().and_then(|s| s.health_address.clone()),
             "control_plane": {
                 "endpoint": self.endpoint,
                 "connected": inner.connected,
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib status::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib status::` → exit 0:

```text
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 78 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/status.rs
git commit -m "feat(distribution): managed status shows staleness, cache and startup source"
```

---

### Task 7: Fencing with a persisted floor; bounded `ApplyResult` (N-7)

`fence::decide` implements the §10.3 table with a floor and a `serving` flag (rows 2a and 6b are new). `client::Fencing` holds the floor from the cache until a revision serves; `Hello.active_revision` reports only a served revision. `ApplyResult` cuts `attempted_snapshot_id` to 128 characters and drops trailing errors until it fits the 256 KiB encode cap (review A11/N-7). Multi-fault precedence tests cover review A23.

**Files:**
- Modify: `crates/gateway-distribution/src/fence.rs`, `crates/gateway-distribution/src/client.rs`

**Interfaces:**
- Consumes: C2 `RevisionKey`, `Fencing::on_outcome(&RevisionKey)`, `ENCODE_CAP`.
- Produces: `fence::Fence { Accept, Moved, Duplicate, Reject(&'static str) }`; `fence::decide(floor: Option<&RevisionKey>, serving: bool, incoming: &RevisionKey) -> Fence`; `client::Fencing::with_floor(self, Option<RevisionKey>) -> Fencing`, `Fencing::active(&self) -> Option<&RevisionKey>` (the floor only while serving), `Fencing::floor(&self) -> Option<&RevisionKey>`, `Fencing::is_serving(&self) -> bool`; `client::MAX_ATTEMPTED_CHARS: usize = 128`; the event `source_changed` (`warn`) on row 2a; test helpers `client::tests::{OTHER_SET, other_set(epoch, generation)}`.

- [ ] **Step 1: Write the failing tests**

Every row of the table including 2a, 2b, 6a and 6b; the first matching row wins when several faults combine; a persisted floor fences but is not reported until it serves; another source is accepted before serving and refused after; an apply result is cut to fit the encode cap.

Test patch for `crates/gateway-distribution/src/fence.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/fence.rs b/crates/gateway-distribution/src/fence.rs
--- a/crates/gateway-distribution/src/fence.rs
+++ b/crates/gateway-distribution/src/fence.rs
@@ -60,33 +60,112 @@ mod tests {
     fn every_row_of_the_fencing_table() {
         let a = key("control-plane:a", 2, 10, 1);
         let rows = [
-            (None, key("control-plane:a", 1, 1, 9), Fence::Accept),
             (
+                "1",
+                None,
+                true,
+                key("control-plane:a", 1, 1, 9),
+                Fence::Accept,
+            ),
+            (
+                "2a",
+                Some(&a),
+                false,
+                key("control-plane:b", 1, 1, 1),
+                Fence::Moved,
+            ),
+            (
+                "2b",
                 Some(&a),
+                true,
                 key("control-plane:b", 2, 11, 1),
                 Fence::Reject(SOURCE_CHANGED),
             ),
             (
+                "3",
                 Some(&a),
+                false,
                 key("control-plane:a", 1, 99, 1),
                 Fence::Reject(EPOCH_STALE),
             ),
-            (Some(&a), key("control-plane:a", 3, 1, 5), Fence::Accept),
             (
+                "4",
+                Some(&a),
+                true,
+                key("control-plane:a", 3, 1, 5),
+                Fence::Accept,
+            ),
+            (
+                "5",
                 Some(&a),
+                false,
                 key("control-plane:a", 2, 9, 1),
                 Fence::Reject(GENERATION_STALE),
             ),
-            (Some(&a), key("control-plane:a", 2, 10, 1), Fence::Duplicate),
             (
+                "6a",
                 Some(&a),
+                true,
+                key("control-plane:a", 2, 10, 1),
+                Fence::Duplicate,
+            ),
+            (
+                "6b",
+                Some(&a),
+                false,
+                key("control-plane:a", 2, 10, 1),
+                Fence::Accept,
+            ),
+            (
+                "7",
+                Some(&a),
+                false,
                 key("control-plane:a", 2, 10, 2),
                 Fence::Reject(GENERATION_CONFLICT),
             ),
-            (Some(&a), key("control-plane:a", 2, 11, 3), Fence::Accept),
+            (
+                "8",
+                Some(&a),
+                true,
+                key("control-plane:a", 2, 11, 3),
+                Fence::Accept,
+            ),
+        ];
+        for (row, floor, serving, incoming, expected) in rows {
+            assert_eq!(decide(floor, serving, &incoming), expected, "row {row}");
+        }
+    }
+
+    /// Review A23: when several rows could apply, the first in table order
+    /// decides.
+    #[test]
+    fn the_first_matching_row_wins_when_several_faults_combine() {
+        let a = key("control-plane:a", 2, 10, 1);
+        let cases = [
+            // Other source and a lower epoch: the source row decides.
+            (
+                true,
+                key("control-plane:b", 1, 1, 9),
+                Fence::Reject(SOURCE_CHANGED),
+            ),
+            (false, key("control-plane:b", 1, 1, 9), Fence::Moved),
+            // Lower epoch with a higher generation: the epoch decides.
+            (
+                true,
+                key("control-plane:a", 1, 99, 9),
+                Fence::Reject(EPOCH_STALE),
+            ),
+            // Higher epoch with a lower generation and another sha: accepted.
+            (true, key("control-plane:a", 3, 1, 9), Fence::Accept),
+            // Same generation, other sha, not serving: still a conflict.
+            (
+                false,
+                key("control-plane:a", 2, 10, 9),
+                Fence::Reject(GENERATION_CONFLICT),
+            ),
         ];
-        for (i, (active, incoming, expected)) in rows.into_iter().enumerate() {
-            assert_eq!(decide(active, &incoming), expected, "row {}", i + 1);
+        for (i, (serving, incoming, expected)) in cases.into_iter().enumerate() {
+            assert_eq!(decide(Some(&a), serving, &incoming), expected, "case {i}");
         }
     }
 }
```

Test patch for `crates/gateway-distribution/src/client.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/client.rs b/crates/gateway-distribution/src/client.rs
--- a/crates/gateway-distribution/src/client.rs
+++ b/crates/gateway-distribution/src/client.rs
@@ -1106,6 +1106,108 @@ mod tests {
         assert_eq!(hello.active_revision.unwrap().epoch, "4");
     }
 
+    fn key_of(epoch: u64, generation: u64, payload: &[u8]) -> RevisionKey {
+        verify_ok_at(epoch, generation, payload).revision
+    }
+
+    fn verify_ok_at(epoch: u64, generation: u64, payload: &[u8]) -> VerifiedSnapshot {
+        envelope::verify(snapshot(epoch, generation, payload), "0.2.0").unwrap()
+    }
+
+    #[test]
+    fn a_persisted_floor_fences_but_is_not_reported_until_it_serves() {
+        let (events, _) = events();
+        let floor = key_of(2, 7, b"{}");
+        let mut fencing = fencing().with_floor(Some(floor.clone()));
+        assert!(fencing.active().is_none());
+        let Some(node_message::Payload::Hello(hello)) = fencing.hello().payload else {
+            panic!()
+        };
+        assert!(
+            hello.active_revision.is_none(),
+            "an unserved floor is not reported"
+        );
+        // Rows 3, 5, 7 against the floor.
+        let stale = reply(fencing.on_snapshot(snapshot(2, 6, b"{}"), &events));
+        assert_eq!(stale.errors[0].code, fence::GENERATION_STALE);
+        assert!(stale.active_revision.is_none());
+        let epoch = reply(fencing.on_snapshot(snapshot(1, 9, b"{}"), &events));
+        assert_eq!(epoch.errors[0].code, fence::EPOCH_STALE);
+        let conflict = reply(fencing.on_snapshot(snapshot(2, 7, b"[]"), &events));
+        assert_eq!(conflict.errors[0].code, GENERATION_CONFLICT);
+        // Row 6b: the persisted revision itself is applied, not ACKed.
+        let same = verified(fencing.on_snapshot(snapshot(2, 7, b"{}"), &events));
+        assert_eq!(same.revision, floor);
+        fencing.on_outcome(&same.revision, &ApplyOutcome::Applied);
+        assert!(fencing.is_serving());
+        // Row 6a once serving.
+        let duplicate = reply(fencing.on_snapshot(snapshot(2, 7, b"{}"), &events));
+        assert_eq!(duplicate.status, ApplyStatus::Ack as i32);
+        assert_eq!(duplicate.active_revision.unwrap().generation, 7);
+    }
+
+    pub(crate) const OTHER_SET: &str = "0b9e8f3a-6c1d-4e2f-8a7b-5c4d3e2f1a0b";
+
+    /// A valid snapshot of another deployment set (a moved node).
+    pub(crate) fn other_set(epoch: u64, generation: u64) -> proto::Snapshot {
+        let mut other = snapshot(epoch, generation, b"{}");
+        other.deployment_set_id = OTHER_SET.into();
+        let revision = other.revision.as_mut().unwrap();
+        revision.source_id = format!("control-plane:{OTHER_SET}");
+        revision.snapshot_id = format!("{OTHER_SET}/{epoch}/{generation}");
+        other
+    }
+
+    #[test]
+    fn another_source_is_accepted_before_serving_and_refused_after() {
+        let (events, seen) = events();
+        let other = other_set(1, 1);
+        let moved = fencing().with_floor(Some(key_of(2, 7, b"{}")));
+        assert!(matches!(
+            moved.on_snapshot(other.clone(), &events),
+            Step::Apply(_)
+        ));
+        let seen_now = seen.lock().unwrap().clone();
+        assert_eq!(seen_now.len(), 1);
+        assert_eq!(
+            (seen_now[0].0, seen_now[0].1.as_str()),
+            (EventLevel::Warn, "source_changed")
+        );
+        assert_eq!(seen_now[0].2["to"], format!("control-plane:{OTHER_SET}"));
+        let mut serving = fencing();
+        let v = verified(serving.on_snapshot(snapshot(2, 7, b"{}"), &events));
+        serving.on_outcome(&v.revision, &ApplyOutcome::Applied);
+        let refused = reply(serving.on_snapshot(other, &events));
+        assert_eq!(refused.errors[0].code, fence::SOURCE_CHANGED);
+    }
+
+    #[test]
+    fn an_apply_result_is_cut_to_fit_the_encode_cap() {
+        let long = "x".repeat(300);
+        let errors: Vec<ApplyFailure> = (0..envelope::MAX_ERRORS)
+            .map(|i| {
+                ApplyFailure::new(
+                    "INVALID_VALUE",
+                    format!("/spec/routes/{i}"),
+                    "\u{1F600}".repeat(600),
+                )
+            })
+            .collect();
+        let nack = result("edge-1", &long, false, None, &errors);
+        assert_eq!(
+            nack.attempted_snapshot_id.chars().count(),
+            MAX_ATTEMPTED_CHARS
+        );
+        assert!(prost::Message::encoded_len(&nack) + FRAME_SLACK <= ENCODE_CAP);
+        assert!(!nack.errors.is_empty() && nack.errors.len() < envelope::MAX_ERRORS);
+        assert_eq!(
+            nack.errors[0].pointer, "/spec/routes/0",
+            "the first errors are kept"
+        );
+        let small = result("edge-1", "s/1/1", false, None, &errors[..3]);
+        assert_eq!(small.errors.len(), 3);
+    }
+
     #[test]
     fn status_codes_are_named_like_the_spec() {
         let status = tonic::Status::permission_denied("node_not_registered");
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0425]: cannot find value `MAX_ATTEMPTED_CHARS` in this scope
error[E0425]: cannot find value `FRAME_SLACK` in this scope
error[E0599]: no method named `with_floor` found for struct `client::Fencing` in the current scope
```

- [ ] **Step 3: Implement**

Implementation patch for `crates/gateway-distribution/src/fence.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/fence.rs b/crates/gateway-distribution/src/fence.rs
--- a/crates/gateway-distribution/src/fence.rs
+++ b/crates/gateway-distribution/src/fence.rs
@@ -1,5 +1,6 @@
-//! Fencing (spec §6): what a node does with a verified snapshot given its
-//! active revision. The active revision lives in memory only (C3 persists it).
+//! Fencing (C2 spec §6, C3 spec §10.3): what a node does with a verified
+//! snapshot given its floor F (the active revision, or after a restart the
+//! intact cache's revision) and whether a revision of this process serves.
 
 use crate::envelope::RevisionKey;
 
@@ -12,30 +13,41 @@ pub const GENERATION_CONFLICT: &str = "GENERATION_CONFLICT";
 pub enum Fence {
     /// Go on to the capability check and the pipeline.
     Accept,
-    /// Same revision as the active one: ACK it without re-applying.
+    /// Row 2a: accept a snapshot from another source while nothing serves
+    /// (a moved node); log `source_changed`, the cache can no longer serve.
+    Moved,
+    /// Same revision as the serving one: ACK it without re-applying.
     Duplicate,
-    /// NACK with this code; the active revision stays.
+    /// NACK with this code; the floor stays.
     Reject(&'static str),
 }
 
-/// The §6 table, row by row.
-pub fn decide(active: Option<&RevisionKey>, incoming: &RevisionKey) -> Fence {
-    let Some(active) = active else {
+/// The §10.3 table, row by row.
+pub fn decide(floor: Option<&RevisionKey>, serving: bool, incoming: &RevisionKey) -> Fence {
+    let Some(floor) = floor else {
         return Fence::Accept; // 1
     };
-    if incoming.source_id != active.source_id {
-        return Fence::Reject(SOURCE_CHANGED); // 2
+    if incoming.source_id != floor.source_id {
+        return if serving {
+            Fence::Reject(SOURCE_CHANGED) // 2b
+        } else {
+            Fence::Moved // 2a
+        };
     }
-    if incoming.epoch < active.epoch {
+    if incoming.epoch < floor.epoch {
         return Fence::Reject(EPOCH_STALE); // 3
     }
-    if incoming.epoch > active.epoch {
+    if incoming.epoch > floor.epoch {
         return Fence::Accept; // 4
     }
-    match incoming.generation.cmp(&active.generation) {
+    match incoming.generation.cmp(&floor.generation) {
         std::cmp::Ordering::Less => Fence::Reject(GENERATION_STALE), // 5
-        std::cmp::Ordering::Equal if incoming.payload_sha256 == active.payload_sha256 => {
-            Fence::Duplicate // 6
+        std::cmp::Ordering::Equal if incoming.payload_sha256 == floor.payload_sha256 => {
+            if serving {
+                Fence::Duplicate // 6a
+            } else {
+                Fence::Accept // 6b
+            }
         }
         std::cmp::Ordering::Equal => Fence::Reject(GENERATION_CONFLICT), // 7
         std::cmp::Ordering::Greater => Fence::Accept,                    // 8
```

Implementation patch for `crates/gateway-distribution/src/client.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/client.rs b/crates/gateway-distribution/src/client.rs
--- a/crates/gateway-distribution/src/client.rs
+++ b/crates/gateway-distribution/src/client.rs
@@ -102,14 +102,22 @@ pub enum Step {
     Reply(proto::ApplyResult),
 }
 
-/// The node's fencing state: the active revision, in memory only.
+/// The node's fencing state (C3 spec §10.3): the floor F (the revision
+/// this process serves, or after a restart the intact cache's revision) and
+/// whether a revision of this process serves.
 pub struct Fencing {
     node_id: String,
     capabilities: Vec<String>,
     runtime_version: String,
-    active: Option<RevisionKey>,
+    floor: Option<RevisionKey>,
+    serving: bool,
 }
 
+/// `attempted_snapshot_id` is cut to this many characters (review N-7).
+pub const MAX_ATTEMPTED_CHARS: usize = 128;
+/// Room for the `NodeMessage` field header around an `ApplyResult`.
+const FRAME_SLACK: usize = 16;
+
 fn result(
     node_id: &str,
     attempted: &str,
@@ -117,9 +125,9 @@ fn result(
     active: Option<&RevisionKey>,
     errors: &[ApplyFailure],
 ) -> proto::ApplyResult {
-    proto::ApplyResult {
+    let mut reply = proto::ApplyResult {
         node_id: node_id.to_string(),
-        attempted_snapshot_id: attempted.to_string(),
+        attempted_snapshot_id: attempted.chars().take(MAX_ATTEMPTED_CHARS).collect(),
         status: if ack {
             ApplyStatus::Ack
         } else {
@@ -127,7 +135,14 @@ fn result(
         } as i32,
         active_revision: active.map(RevisionKey::to_proto),
         errors: errors_to_proto(errors),
+    };
+    // Review N-7: trailing errors go until the message fits the encode cap,
+    // so a NACK is never refused by the client's own transport.
+    while !reply.errors.is_empty() && prost::Message::encoded_len(&reply) + FRAME_SLACK > ENCODE_CAP
+    {
+        reply.errors.pop();
     }
+    reply
 }
 
 fn fence_failure(code: &'static str) -> ApplyFailure {
@@ -158,12 +173,30 @@ impl Fencing {
             node_id: node_id.to_string(),
             capabilities,
             runtime_version: runtime_version.to_string(),
-            active: None,
+            floor: None,
+            serving: false,
         }
     }
 
+    /// Starts from the intact cache's revision (C3 spec §10.4 step 1): it
+    /// fences, but nothing serves it yet.
+    pub fn with_floor(mut self, floor: Option<RevisionKey>) -> Self {
+        self.floor = floor;
+        self
+    }
+
+    /// The revision this process serves: what Hello and every ApplyResult
+    /// report. Never the persisted floor alone.
     pub fn active(&self) -> Option<&RevisionKey> {
-        self.active.as_ref()
+        self.floor.as_ref().filter(|_| self.serving)
+    }
+
+    pub fn floor(&self) -> Option<&RevisionKey> {
+        self.floor.as_ref()
+    }
+
+    pub fn is_serving(&self) -> bool {
+        self.serving
     }
 
     /// Envelope checks (including the 4 MiB cap), then fencing, then the
@@ -186,13 +219,13 @@ impl Fencing {
                 ));
             }
         };
-        match fence::decide(self.active(), &verified.revision) {
+        match fence::decide(self.floor(), self.serving, &verified.revision) {
             Fence::Duplicate => {
                 Step::Reply(result(&self.node_id, &attempted, true, self.active(), &[]))
             }
             Fence::Reject(code) => {
                 if code == GENERATION_CONFLICT {
-                    let active = self.active().map(RevisionKey::sha_hex);
+                    let active = self.floor().map(RevisionKey::sha_hex);
                     events(
                         EventLevel::Error,
                         "generation_conflict",
@@ -207,7 +240,17 @@ impl Fencing {
                     &[fence_failure(code)],
                 ))
             }
-            Fence::Accept => {
+            Fence::Accept | Fence::Moved => {
+                if self
+                    .floor()
+                    .is_some_and(|f| f.source_id != verified.revision.source_id)
+                {
+                    events(
+                        EventLevel::Warn,
+                        "source_changed",
+                        json!({ "snapshot_id": attempted, "from": self.floor().map(|f| f.source_id.clone()), "to": verified.revision.source_id }),
+                    );
+                }
                 let missing = envelope::missing_capabilities(
                     &verified.required_capabilities,
                     &self.capabilities,
@@ -228,7 +271,7 @@ impl Fencing {
     }
 
     /// Records the pipeline's outcome; only an applied snapshot moves the
-    /// active revision.
+    /// floor, and from then on this process serves.
     pub fn on_outcome(
         &mut self,
         revision: &RevisionKey,
@@ -237,7 +280,8 @@ impl Fencing {
         let id = &revision.snapshot_id;
         match outcome {
             ApplyOutcome::Applied => {
-                self.active = Some(revision.clone());
+                self.floor = Some(revision.clone());
+                self.serving = true;
                 result(&self.node_id, id, true, self.active(), &[])
             }
             ApplyOutcome::Rejected(errors) => {
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib -- fence:: client::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib -- fence:: client::` → exit 0:

```text
test result: ok. 19 passed; 0 failed; 0 ignored; 0 measured; 66 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/fence.rs crates/gateway-distribution/src/client.rs
git commit -m "feat(distribution): fence against a persisted floor; bound ApplyResult to the encode cap" \
  -m "Closes C2 review A11/N-7 and A23."
```

---

### Task 8: Client startup wait, cache fallback, cache writes and contact

The client side of spec §10.4: the wait for an arriving control-plane snapshot, the fallback to the cache (wait expired, or a permanent NACK of the cache's own source before anything serves), the reconnect after a cached apply, the SIGHUP retry, the cache write on the apply thread before the ACK, and the contact anchor on every received message. `gatewayd` passes C2-equivalent defaults (no cache, no wait) until Task 11.

**Files:**
- Modify: `crates/gateway-distribution/src/client.rs`, `crates/gateway-distribution/src/status.rs` (`confirm_active`), `apps/gatewayd/src/managed.rs` (`ClientConfig` fields)

**Interfaces:**
- Consumes: Tasks 2, 5, 6, 7.
- Produces:
  - `client::ClientConfig` gains `pub staleness: Arc<Staleness>`, `pub cache: Option<Arc<Cache>>`, `pub startup: Startup`.
  - `client::Startup { pub floor: Option<RevisionKey>, pub cached: Option<VerifiedSnapshot>, pub wait: Duration }` (`Default`: none, none, zero).
  - `client::TEMPORARY: [&str; 3] = ["RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY"]`.
  - Events `startup_wait_expired`, `cache_applied`, `cache_apply_failed{error_codes}`, `cache_written` (`debug`), `cache_write_failed{io}`.
  - `status::ManagedStatus::confirm_active(&self)` (a duplicate ACK turns `active_from_cache` into `active`).

- [ ] **Step 1: Write the failing tests**

Five client tests against an in-process fake distributor: the cache serves when the wait ends and the control plane confirms it; a snapshot in time is applied and cached and the cache is not used; a permanent NACK of the same source serves the cache at once; a temporary NACK keeps waiting and another source rules the cache out; a failed cache apply is retried on SIGHUP.

Test patch for `crates/gateway-distribution/src/client.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/client.rs b/crates/gateway-distribution/src/client.rs
--- a/crates/gateway-distribution/src/client.rs
+++ b/crates/gateway-distribution/src/client.rs
@@ -1403,6 +1403,7 @@ mod tests {
         gate: Arc<Gate>,
         called: mpsc::UnboundedReceiver<String>,
         release: std::sync::mpsc::Sender<ApplyOutcome>,
+        staleness: Arc<Staleness>,
     }
 
     impl Node {
@@ -1466,6 +1467,45 @@ mod tests {
         ca: Ca,
         panics: Option<Panics>,
         timing: Timing,
+    ) -> Node {
+        start_full(label, cp, ca, panics, timing, |_| {
+            (None, Startup::default())
+        })
+    }
+
+    /// A cache in `<dir>/cache` for `edge-1`.
+    fn cache_in(dir: &Path) -> Arc<Cache> {
+        let (events, _) = events();
+        Arc::new(
+            Cache::open(
+                &dir.join("cache"),
+                "edge-1",
+                "0.2.0",
+                vec!["routing".into(), "managed".into()],
+                crate::clock::SystemClock::shared(),
+                events,
+            )
+            .unwrap(),
+        )
+    }
+
+    /// The servable cache holds generation 7 (`snap(7)`'s payload).
+    fn cached_seven(wait: Duration) -> Startup {
+        let cached = verify_ok_at(1, 7, br#"{"generation":7}"#);
+        Startup {
+            floor: Some(cached.revision.clone()),
+            cached: Some(cached),
+            wait,
+        }
+    }
+
+    fn start_full(
+        label: &str,
+        cp: &FakeCp,
+        ca: Ca,
+        panics: Option<Panics>,
+        timing: Timing,
+        setup: impl FnOnce(&Path) -> (Option<Arc<Cache>>, Startup),
     ) -> Node {
         let dir = testpki::dir(label);
         write_identity(&dir, &ca, "edge-1", 2);
@@ -1489,11 +1529,19 @@ mod tests {
             running: AtomicUsize::new(0),
             most: AtomicUsize::new(0),
         });
+        let staleness = Arc::new(Staleness::new(
+            crate::clock::SystemClock::shared(),
+            Box::new(|_| {}),
+        ));
+        let (cache, startup) = setup(&dir);
         let config = ClientConfig {
             bootstrap,
             identity,
             runtime_version: "0.2.0".into(),
             capabilities: vec!["routing".into(), "managed".into()],
+            staleness: Arc::clone(&staleness),
+            cache,
+            startup,
         };
         let handle = spawn_with(
             config,
@@ -1512,6 +1560,7 @@ mod tests {
             gate,
             called,
             release,
+            staleness,
         }
     }
 
@@ -1690,6 +1739,181 @@ mod tests {
         assert!(node.handle.shutdown(Duration::from_secs(1)));
     }
 
+    // ---- C3: startup wait, cache fallback, cache writes, contact ----
+
+    fn rejected(code: &str) -> ApplyOutcome {
+        ApplyOutcome::Rejected(vec![ApplyFailure::new(code, "", "refused")])
+    }
+
+    #[tokio::test]
+    async fn the_cache_serves_when_the_wait_ends_and_the_control_plane_confirms_it() {
+        let ca = testpki::ca_named("cache CA 1");
+        let mut cp = FakeCp::start(&ca).await;
+        let mut node = start_full("cache-wait", &cp, ca, None, fast(), |_| {
+            (None, cached_seven(Duration::from_millis(300)))
+        });
+        let (first, _) = cp.opened().await;
+        assert!(
+            cp.hello(first).await.active_revision.is_none(),
+            "the floor is not reported"
+        );
+        let started = Instant::now();
+        assert_eq!(node.called().await, id(7));
+        assert!(started.elapsed() >= Duration::from_millis(250));
+        node.event("startup_wait_expired", |f| f["generation"] == 7)
+            .await;
+        node.release.send(ApplyOutcome::Applied).unwrap();
+        node.event("cache_applied", |f| f["generation"] == 7).await;
+        assert_eq!(node.status.to_json()["state"], "active_from_cache");
+        assert_eq!(
+            node.status.apply_ack.load(Ordering::Relaxed),
+            0,
+            "no ACK for the cache"
+        );
+
+        // It reconnects at once; the new Hello reports the cached revision,
+        // and the control plane's resend is a duplicate: ACK, no re-apply.
+        let (second, _) = cp.opened().await;
+        assert_eq!(
+            cp.hello(second).await.active_revision.unwrap().generation,
+            7
+        );
+        cp.send(snap(7));
+        let ack = cp.apply_result(second).await;
+        assert_eq!(ack.status, ApplyStatus::Ack as i32);
+        assert!(node.called.try_recv().is_err());
+        assert_eq!(node.status.to_json()["state"], "active");
+        assert!(
+            node.staleness.last_contact_wall_ms().is_some(),
+            "a message is contact"
+        );
+        assert!(node.handle.shutdown(Duration::from_secs(1)));
+    }
+
+    #[tokio::test]
+    async fn a_snapshot_in_time_is_applied_and_cached_and_the_cache_is_not_used() {
+        let ca = testpki::ca_named("cache CA 2");
+        let mut cp = FakeCp::start(&ca).await;
+        let mut node = start_full("cache-in-time", &cp, ca, None, fast(), |dir| {
+            (
+                Some(cache_in(dir)),
+                cached_seven(Duration::from_millis(300)),
+            )
+        });
+        let (stream, _) = cp.opened().await;
+        cp.hello(stream).await;
+        let mut eight = snap(8);
+        if let Some(control_message::Payload::Snapshot(s)) = eight.payload.as_mut() {
+            s.max_stale_seconds = 1800;
+        }
+        cp.send(eight);
+        assert_eq!(node.called().await, id(8));
+        // Held past the deadline: the cache must not start meanwhile.
+        tokio::time::sleep(Duration::from_millis(500)).await;
+        node.release.send(ApplyOutcome::Applied).unwrap();
+        assert_eq!(
+            cp.apply_result(stream).await.status,
+            ApplyStatus::Ack as i32
+        );
+        assert!(cp.quiet_for(stream, Duration::from_millis(400)).await);
+        assert!(node.called.try_recv().is_err(), "the cache was applied");
+        assert_eq!(node.staleness.limit_seconds(), 1800);
+        let status = node.status.to_json();
+        assert_eq!(status["state"], "active");
+        assert_eq!(node.status.cache_writes_ok.load(Ordering::Relaxed), 1);
+        let load = cache_in(&node.dir).load();
+        assert_eq!(
+            load.revision.unwrap().generation,
+            8,
+            "written before the ACK"
+        );
+        assert!(node.handle.shutdown(Duration::from_secs(1)));
+    }
+
+    #[tokio::test]
+    async fn a_permanent_nack_of_the_same_source_serves_the_cache_at_once() {
+        let ca = testpki::ca_named("cache CA 3");
+        let mut cp = FakeCp::start(&ca).await;
+        let mut node = start_full("cache-stale-cp", &cp, ca, None, fast(), |_| {
+            (None, cached_seven(Duration::from_secs(60)))
+        });
+        let (stream, _) = cp.opened().await;
+        cp.hello(stream).await;
+        cp.send(snap(6));
+        let nack = cp.apply_result(stream).await;
+        assert_eq!(nack.errors[0].code, fence::GENERATION_STALE);
+        assert_eq!(node.called().await, id(7), "long before the 60 s wait");
+        node.release.send(ApplyOutcome::Applied).unwrap();
+        let (second, _) = cp.opened().await;
+        assert_eq!(
+            cp.hello(second).await.active_revision.unwrap().generation,
+            7
+        );
+        assert!(node.handle.shutdown(Duration::from_secs(1)));
+    }
+
+    #[tokio::test]
+    async fn a_temporary_nack_keeps_waiting_and_another_source_rules_the_cache_out() {
+        let ca = testpki::ca_named("cache CA 4");
+        let mut cp = FakeCp::start(&ca).await;
+        let mut node = start_full("cache-moved", &cp, ca, None, fast(), |_| {
+            (None, cached_seven(Duration::from_millis(400)))
+        });
+        let (stream, _) = cp.opened().await;
+        cp.hello(stream).await;
+        // Same source, temporary NACK: the cache still waits for its deadline.
+        cp.send(snap(8));
+        assert_eq!(node.called().await, id(8));
+        node.release.send(rejected("RELOAD_BUSY")).unwrap();
+        assert_eq!(
+            cp.apply_result(stream).await.status,
+            ApplyStatus::Nack as i32
+        );
+        // Another source arrives before the deadline: the cache is out.
+        cp.send(proto::ControlMessage {
+            payload: Some(control_message::Payload::Snapshot(tests::other_set(1, 1))),
+        });
+        assert_eq!(node.called().await, format!("{}/1/1", tests::OTHER_SET));
+        node.event("source_changed", |_| true).await;
+        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
+        assert_eq!(
+            cp.apply_result(stream).await.status,
+            ApplyStatus::Nack as i32
+        );
+        tokio::time::sleep(Duration::from_millis(600)).await;
+        assert!(
+            node.called.try_recv().is_err(),
+            "the old set's cache was used"
+        );
+        assert_eq!(node.status.to_json()["state"], "waiting_for_snapshot");
+        assert!(node.handle.shutdown(Duration::from_secs(1)));
+    }
+
+    #[tokio::test]
+    async fn a_failed_cache_apply_is_retried_on_sighup() {
+        let ca = testpki::ca_named("cache CA 5");
+        let mut cp = FakeCp::start(&ca).await;
+        let mut node = start_full("cache-retry", &cp, ca, None, fast(), |_| {
+            (None, cached_seven(Duration::ZERO))
+        });
+        assert_eq!(node.called().await, id(7));
+        node.release.send(rejected("TLS_UNAVAILABLE")).unwrap();
+        let (_, failed) = node
+            .event("cache_apply_failed", |f| {
+                f["error_codes"][0] == "TLS_UNAVAILABLE"
+            })
+            .await;
+        assert_eq!(failed["error_codes"].as_array().unwrap().len(), 1);
+        assert_eq!(node.status.to_json()["state"], "waiting_for_snapshot");
+        node.handle.reconnect_now();
+        assert_eq!(node.called().await, id(7));
+        node.release.send(ApplyOutcome::Applied).unwrap();
+        node.event("cache_applied", |_| true).await;
+        assert_eq!(node.status.to_json()["state"], "active_from_cache");
+        let _ = cp.opened().await;
+        assert!(node.handle.shutdown(Duration::from_secs(1)));
+    }
+
     #[tokio::test]
     async fn refusals_are_errors_and_shutdown_is_prompt_while_connecting() {
         let ca = testpki::ca_named("loop CA 4");
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-distribution --lib --no-run`

Expected:

`cargo test --locked -p gateway-distribution --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0425]: cannot find type `Staleness` in this scope
error[E0425]: cannot find type `Cache` in this scope
error[E0433]: cannot find type `Cache` in this scope
```

- [ ] **Step 3: Implement**

Implementation patch for `crates/gateway-distribution/src/client.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-distribution/src/client.rs b/crates/gateway-distribution/src/client.rs
--- a/crates/gateway-distribution/src/client.rs
+++ b/crates/gateway-distribution/src/client.rs
@@ -22,6 +22,7 @@ use tonic::transport::{Channel, Endpoint};
 
 use crate::backoff::{self, Backoff};
 use crate::bootstrap::Bootstrap;
+use crate::cache::{self, Cache};
 use crate::connector::{HandshakeError, OpenSslConnector, ssl_connector};
 use crate::envelope::{
     self, ApplyFailure, MAX_PAYLOAD_BYTES, PAYLOAD_FORMAT, RevisionKey, VerifiedSnapshot,
@@ -31,6 +32,7 @@ use crate::fence::{self, Fence, GENERATION_CONFLICT};
 use crate::identity::{self, Identity, now_ms};
 use crate::proto::configuration_service_client::ConfigurationServiceClient;
 use crate::proto::{self, ApplyStatus, control_message, node_message};
+use crate::staleness::{Staleness, fresh_at};
 use crate::status::ManagedStatus;
 
 pub const HEARTBEAT_INTERVAL: Duration = Duration::from_secs(10);
@@ -91,8 +93,38 @@ pub struct ClientConfig {
     pub runtime_version: String,
     /// The enforced capability list of `/v1/status`.
     pub capabilities: Vec<String>,
+    /// The anchor and limit of C3 §10.6; every received message is contact.
+    pub staleness: Arc<Staleness>,
+    /// `snapshot.v1` is written here after each applied control-plane
+    /// snapshot, before its ACK; `None` with `cache.enabled: false`.
+    pub cache: Option<Arc<Cache>>,
+    pub startup: Startup,
 }
 
+/// What the cache gave startup (C3 spec §10.4).
+#[derive(Debug, Default)]
+pub struct Startup {
+    /// The intact cache's revision: the fencing floor.
+    pub floor: Option<RevisionKey>,
+    /// The servable cache: applied when `wait` ends with no control-plane
+    /// snapshot, or at once after a permanent NACK of its own source.
+    pub cached: Option<VerifiedSnapshot>,
+    pub wait: Duration,
+}
+
+/// NACK codes the distributor retries (C2 D3); they keep the startup wait.
+pub const TEMPORARY: [&str; 3] = ["RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY"];
+/// NACK codes of an envelope that never reached fencing: such a snapshot
+/// does not count as arrived (C3 spec §10.4 step 2).
+const ENVELOPE_CODES: [&str; 6] = [
+    envelope::ENVELOPE_INVALID,
+    envelope::PAYLOAD_FORMAT_UNSUPPORTED,
+    envelope::PAYLOAD_TOO_LARGE,
+    envelope::PAYLOAD_DIGEST_MISMATCH,
+    envelope::SECRETS_UNSUPPORTED,
+    envelope::RUNTIME_TOO_OLD,
+];
+
 /// What to do with one received snapshot.
 #[derive(Debug)]
 pub enum Step {
@@ -378,13 +410,16 @@ enum End {
     Failed(String, EventLevel),
     /// Opened, then ended.
     Closed(String, EventLevel),
+    /// The cache now serves: reconnect at once so Hello reports it.
     Reconnect,
+    /// SIGHUP: reconnect at once, and retry a failed cache apply.
+    Retry,
     Shutdown,
 }
 
 fn command_end(command: Option<Command>) -> End {
     match command {
-        Some(Command::Reconnect) => End::Reconnect,
+        Some(Command::Reconnect) => End::Retry,
         Some(Command::Shutdown) | None => End::Shutdown,
     }
 }
@@ -424,7 +459,40 @@ impl ClientHandle {
     }
 }
 
-type Job = (VerifiedSnapshot, oneshot::Sender<ApplyOutcome>);
+/// Where a snapshot handed to the apply thread came from.
+#[derive(Debug, Clone, Copy, PartialEq, Eq)]
+enum Origin {
+    ControlPlane,
+    Cache,
+}
+
+type Job = (VerifiedSnapshot, Origin, oneshot::Sender<ApplyOutcome>);
+
+/// After an applied control-plane snapshot, on the apply thread and before
+/// the outcome goes back (so the ACK follows the write): `snapshot.v1`. A
+/// failure is logged and counted, never turned into a NACK (C3 §10.2).
+fn record(cache: &Cache, snapshot: &VerifiedSnapshot, status: &ManagedStatus, events: &Events) {
+    let generation = snapshot.revision.generation;
+    match cache.store(snapshot) {
+        Ok(stored_at_ms) => {
+            status.cache_written(generation, stored_at_ms);
+            events(
+                EventLevel::Debug,
+                "cache_written",
+                json!({ "generation": generation, "stored_at_ms": stored_at_ms }),
+            );
+        }
+        Err(error) => {
+            let kind = error.kind().to_string();
+            status.cache_write_failed(now_ms() as i64, &kind);
+            events(
+                EventLevel::Error,
+                "cache_write_failed",
+                json!({ "io": kind }),
+            );
+        }
+    }
+}
 
 /// Starts the `managed-apply` and `managed-client` threads.
 pub fn spawn(
@@ -444,24 +512,44 @@ pub(crate) fn spawn_with(
     timing: Timing,
 ) -> std::io::Result<ClientHandle> {
     let (jobs_tx, jobs_rx) = std::sync::mpsc::channel::<Job>();
+    let cache = config.cache.clone();
+    let (apply_status, apply_events) = (Arc::clone(&status), Arc::clone(&events));
     // Ends when the client thread drops `jobs_tx` and no apply is running.
     let applier = std::thread::Builder::new()
         .name(APPLY_THREAD.into())
         .spawn(move || {
-            while let Ok((snapshot, reply)) = jobs_rx.recv() {
-                let _ = reply.send(run_apply(apply.as_ref(), &snapshot));
+            while let Ok((snapshot, origin, reply)) = jobs_rx.recv() {
+                let outcome = run_apply(apply.as_ref(), &snapshot);
+                if let (ApplyOutcome::Applied, Origin::ControlPlane, Some(cache)) =
+                    (&outcome, origin, &cache)
+                {
+                    record(cache, &snapshot, &apply_status, &apply_events);
+                }
+                let _ = reply.send(outcome);
             }
         })?;
     let (commands, mut commands_rx) = mpsc::unbounded_channel();
     let client = std::thread::Builder::new()
         .name(CLIENT_THREAD.into())
         .spawn(move || {
+            let mut config = config;
+            let startup = std::mem::take(&mut config.startup);
             let mut client = Client {
                 fencing: Fencing::new(
                     &config.identity.node_id,
                     config.capabilities.clone(),
                     &config.runtime_version,
-                ),
+                )
+                .with_floor(startup.floor),
+                fallback: match startup.cached {
+                    Some(snapshot) => Fallback::Waiting {
+                        snapshot,
+                        deadline: Instant::now() + startup.wait,
+                        held: false,
+                        early: false,
+                    },
+                    None => Fallback::None,
+                },
                 config,
                 trust: Vec::new(),
                 events,
@@ -511,17 +599,76 @@ pub(crate) fn spawn_with(
 struct Attempt {
     deployment_set_id: String,
     revision: RevisionKey,
+    max_stale_seconds: u64,
+    origin: Origin,
 }
 
 impl Attempt {
-    fn of(verified: &VerifiedSnapshot) -> Self {
+    fn of(verified: &VerifiedSnapshot, origin: Origin) -> Self {
         Self {
             deployment_set_id: verified.deployment_set_id.clone(),
             revision: verified.revision.clone(),
+            max_stale_seconds: verified.max_stale_seconds,
+            origin,
+        }
+    }
+}
+
+/// The cache fallback of C3 spec §10.4 steps 2–4.
+enum Fallback {
+    /// No servable cache, the cache was used, or another source ruled it out.
+    None,
+    /// The servable cache, applied at `deadline` unless a control-plane
+    /// snapshot arrived (`held` while it applies). `early`: a permanent
+    /// NACK of its own source moved the deadline to now.
+    Waiting {
+        snapshot: VerifiedSnapshot,
+        deadline: Instant,
+        held: bool,
+        early: bool,
+    },
+    /// Handed to the apply thread; kept for a SIGHUP retry.
+    Applying(VerifiedSnapshot),
+    /// Its apply failed; SIGHUP retries it while nothing serves.
+    Failed(VerifiedSnapshot),
+}
+
+impl Fallback {
+    fn source(&self) -> Option<&str> {
+        match self {
+            Fallback::Waiting { snapshot, .. } => Some(&snapshot.revision.source_id),
+            _ => None,
+        }
+    }
+
+    /// A permanent NACK of the cache's own source: serve it now.
+    fn now(&mut self) {
+        if let Fallback::Waiting {
+            deadline,
+            held,
+            early,
+            ..
+        } = self
+        {
+            *deadline = Instant::now();
+            *held = false;
+            *early = true;
         }
     }
 }
 
+/// Resolves when the cache is due; never while an apply is pending.
+async fn fallback_due(fallback: &Fallback, pending: bool) {
+    match fallback {
+        Fallback::Waiting {
+            deadline,
+            held: false,
+            ..
+        } if !pending => tokio::time::sleep_until((*deadline).into()).await,
+        _ => std::future::pending().await,
+    }
+}
+
 /// The one apply in flight, and the stream its snapshot came on.
 struct Pending {
     attempt: Attempt,
@@ -567,6 +714,7 @@ struct Client {
     stream_id: u64,
     /// When the current stream's Hello was answered; `None` between streams.
     opened: Option<Instant>,
+    fallback: Fallback,
 }
 
 impl Client {
@@ -604,7 +752,10 @@ impl Client {
             let (end, open_for) = self.stream(commands).await;
             let (reason, level) = match end {
                 End::Shutdown => return,
-                End::Reconnect => {
+                End::Reconnect | End::Retry => {
+                    if matches!(end, End::Retry) {
+                        self.retry_cache();
+                    }
                     self.backoff.reset();
                     self.status.disconnected("reconnect requested", now_ms());
                     continue;
@@ -669,15 +820,18 @@ impl Client {
         let sleep = tokio::time::sleep(delay);
         tokio::pin!(sleep);
         loop {
+            let busy = self.pending.is_some();
             tokio::select! {
                 _ = &mut sleep => return true,
                 outcome = next_outcome(&mut self.pending) => {
                     let pending = self.pending.take().expect("an apply was pending");
                     let _ = self.finish(&pending.attempt, &outcome, None);
                 }
+                _ = fallback_due(&self.fallback, busy) => self.use_cache(),
                 command = commands.recv() => match command {
                     Some(Command::Reconnect) => {
                         self.backoff.reset();
+                        self.retry_cache();
                         return true;
                     }
                     Some(Command::Shutdown) | None => return false,
@@ -739,9 +893,26 @@ impl Client {
                 json!({ "serial": self.config.identity.serial }),
             );
         }
-        let open = tokio::select! {
-            open = self.open() => open,
-            command = commands.recv() => return (command_end(command), Duration::ZERO),
+        let dial = match self.dial() {
+            Ok(dial) => dial,
+            Err(end) => return (end, Duration::ZERO),
+        };
+        let opening = open(dial);
+        tokio::pin!(opening);
+        // The cache may come due, and its apply end, while connecting.
+        let open = loop {
+            let busy = self.pending.is_some();
+            tokio::select! {
+                open = &mut opening => break open,
+                command = commands.recv() => return (command_end(command), Duration::ZERO),
+                outcome = next_outcome(&mut self.pending) => {
+                    let pending = self.pending.take().expect("an apply was pending");
+                    if let Err(end) = self.finish(&pending.attempt, &outcome, None) {
+                        return (end, Duration::ZERO);
+                    }
+                }
+                _ = fallback_due(&self.fallback, busy) => self.use_cache(),
+            }
         };
         let open = match open {
             Ok(open) => open,
@@ -763,9 +934,10 @@ impl Client {
         (end, open_for)
     }
 
-    /// TLS from the current identity and trust, the channel, then `Connect`
-    /// with Hello queued as the first message.
-    async fn open(&self) -> Result<Open, End> {
+    /// TLS from the current identity and trust, the endpoint and Hello:
+    /// everything `open` needs, owned, so the client stays free while it
+    /// connects.
+    fn dial(&self) -> Result<Dial, End> {
         let tls = ssl_connector(
             &self.config.identity.chain,
             &self.config.identity.key,
@@ -775,49 +947,102 @@ impl Client {
         let connector = OpenSslConnector::new(tls, &self.config.bootstrap.server_name);
         let endpoint = Endpoint::from_shared(self.config.bootstrap.endpoint.clone())
             .map_err(|_| End::Failed("ENDPOINT_INVALID".into(), EventLevel::Error))?;
-        let channel =
-            match tokio::time::timeout(CHANNEL_TIMEOUT, endpoint.connect_with_connector(connector))
-                .await
-            {
-                Ok(Ok(channel)) => channel,
-                Ok(Err(error)) => {
-                    return Err(End::Failed(
-                        format!("CONNECT_FAILED {}", error_kind(&error)),
-                        EventLevel::Warn,
-                    ));
-                }
-                Err(_) => {
-                    return Err(End::Failed(
-                        "CONNECT_FAILED timeout".into(),
-                        EventLevel::Warn,
-                    ));
-                }
-            };
-        let mut rpc = ConfigurationServiceClient::new(channel)
-            .max_decoding_message_size(DECODE_CAP)
-            .max_encoding_message_size(ENCODE_CAP);
-        let (tx, rx) = mpsc::channel::<proto::NodeMessage>(OUTBOUND);
-        let _ = tx.try_send(self.fencing.hello());
-        let inbound = match tokio::time::timeout(
-            self.timing.idle,
-            rpc.connect(ReceiverStream::new(rx)),
-        )
-        .await
+        Ok(Dial {
+            connector,
+            endpoint,
+            hello: self.fencing.hello(),
+            idle: self.timing.idle,
+        })
+    }
+
+    /// Applies the servable cache through the first-snapshot path, on the
+    /// apply thread like any snapshot (C3 spec §10.4 step 3). No ACK.
+    fn use_cache(&mut self) {
+        let Fallback::Waiting {
+            snapshot, early, ..
+        } = std::mem::replace(&mut self.fallback, Fallback::None)
+        else {
+            return;
+        };
+        if !early {
+            (self.events)(
+                EventLevel::Info,
+                "startup_wait_expired",
+                json!({ "generation": snapshot.revision.generation }),
+            );
+        }
+        let (reply_tx, reply_rx) = oneshot::channel();
+        let attempt = Attempt::of(&snapshot, Origin::Cache);
+        if self
+            .jobs
+            .send((snapshot.clone(), Origin::Cache, reply_tx))
+            .is_err()
         {
-            Ok(Ok(response)) => response.into_inner(),
-            Ok(Err(status)) => return Err(End::Failed(describe(&status), level_of(&status))),
-            Err(_) => {
-                return Err(End::Failed(
-                    "UNAVAILABLE no answer to Hello".into(),
-                    EventLevel::Warn,
-                ));
-            }
+            self.fallback = Fallback::Failed(snapshot);
+            return;
+        }
+        self.fallback = Fallback::Applying(snapshot);
+        // Stream 0 never exists: no result goes to the control plane.
+        self.pending = Some(Pending {
+            attempt,
+            outcome: reply_rx,
+            stream_id: 0,
+        });
+    }
+
+    /// SIGHUP while nothing serves: a failed cache apply is tried again,
+    /// if the cache is still fresh (C3 spec §10.4 step 4).
+    fn retry_cache(&mut self) {
+        if self.fencing.is_serving() {
+            return;
+        }
+        let Fallback::Failed(snapshot) = std::mem::replace(&mut self.fallback, Fallback::None)
+        else {
+            return;
+        };
+        let contact = self.config.staleness.last_contact_wall_ms().unwrap_or(0);
+        if !fresh_at(contact, now_ms() as i64, snapshot.max_stale_seconds) {
+            (self.events)(
+                EventLevel::Warn,
+                "cache_rejected",
+                json!({ "file": cache::SNAPSHOT_FILE, "reason": "stale" }),
+            );
+            return;
+        }
+        self.fallback = Fallback::Waiting {
+            snapshot,
+            deadline: Instant::now(),
+            held: false,
+            early: true,
         };
-        Ok(Open {
-            _rpc: rpc,
-            inbound,
-            tx,
-        })
+    }
+
+    /// A control-plane snapshot that passed the envelope arrived: one from
+    /// the cache's own source holds the fallback while it applies; one from
+    /// another source rules the cache out (fencing row 2a).
+    fn arrived(&mut self, source: &str) {
+        match self.fallback.source() {
+            Some(cached) if cached == source => {
+                if let Fallback::Waiting { held, .. } = &mut self.fallback {
+                    *held = true;
+                }
+            }
+            Some(_) => self.fallback = Fallback::None,
+            None => {}
+        }
+    }
+
+    /// A NACK of an arrived control-plane snapshot from the cache's source:
+    /// temporary codes keep waiting until the deadline, any other code
+    /// serves the cache now (C3 spec §10.4 step 3b).
+    fn refused(&mut self, codes: &[&str]) {
+        if codes.iter().all(|c| TEMPORARY.contains(c)) {
+            if let Fallback::Waiting { held, .. } = &mut self.fallback {
+                *held = false;
+            }
+        } else {
+            self.fallback.now();
+        }
     }
 
     /// The open stream: snapshots in, results and heartbeats out. Ends only
@@ -845,9 +1070,14 @@ impl Client {
         // sends one); only the newest is kept.
         let mut queued: Option<proto::Snapshot> = None;
         loop {
+            let busy = self.pending.is_some();
             tokio::select! {
                 message = inbound.message() => {
                     idle = tokio::time::Instant::now() + idle_for;
+                    if matches!(message, Ok(Some(_))) {
+                        // C3 §10.6: any message on an answered stream is contact.
+                        self.config.staleness.contact();
+                    }
                     match message {
                         Ok(Some(proto::ControlMessage { payload: Some(control_message::Payload::Snapshot(snapshot)) })) => {
                             if self.pending.is_some() {
@@ -870,6 +1100,7 @@ impl Client {
                         self.handle(snapshot, &tx, stream_id)?;
                     }
                 }
+                _ = fallback_due(&self.fallback, busy) => self.use_cache(),
                 _ = beat.tick() => {
                     heartbeat += 1;
                     send(&tx, proto::NodeMessage {
@@ -891,15 +1122,34 @@ impl Client {
         tx: &mpsc::Sender<proto::NodeMessage>,
         stream_id: u64,
     ) -> Result<(), End> {
+        let source = snapshot
+            .revision
+            .as_ref()
+            .map(|r| r.source_id.clone())
+            .unwrap_or_default();
         match self.fencing.on_snapshot(snapshot, &self.events) {
             Step::Reply(reply) => {
+                let codes: Vec<&str> = reply.errors.iter().map(|e| e.code.as_str()).collect();
+                let reached_fencing = !codes.iter().any(|c| ENVELOPE_CODES.contains(c));
+                if reply.status == ApplyStatus::Nack as i32 && reached_fencing {
+                    self.arrived(&source);
+                    self.refused(&codes);
+                } else if reply.status == ApplyStatus::Ack as i32 {
+                    // A duplicate: the control plane confirms what serves.
+                    self.status.confirm_active();
+                }
                 self.report(&reply);
                 send(tx, apply_message(reply))
             }
             Step::Apply(verified) => {
+                self.arrived(&source);
                 let (reply_tx, reply_rx) = oneshot::channel();
-                let attempt = Attempt::of(&verified);
-                if self.jobs.send((verified, reply_tx)).is_err() {
+                let attempt = Attempt::of(&verified, Origin::ControlPlane);
+                if self
+                    .jobs
+                    .send((verified, Origin::ControlPlane, reply_tx))
+                    .is_err()
+                {
                     let failure = vec![ApplyFailure::new(
                         "INTERNAL",
                         "",
@@ -927,10 +1177,21 @@ impl Client {
         outcome: &ApplyOutcome,
         tx: Option<&mpsc::Sender<proto::NodeMessage>>,
     ) -> Result<(), End> {
+        if attempt.origin == Origin::Cache {
+            return self.finish_cached(attempt, outcome);
+        }
         let reply = self.fencing.on_outcome(&attempt.revision, outcome);
-        if matches!(outcome, ApplyOutcome::Applied) {
-            self.status
-                .set_active(&attempt.deployment_set_id, &attempt.revision);
+        match outcome {
+            ApplyOutcome::Applied => {
+                self.fallback = Fallback::None;
+                self.config.staleness.set_limit(attempt.max_stale_seconds);
+                self.status
+                    .set_active(&attempt.deployment_set_id, &attempt.revision);
+            }
+            ApplyOutcome::Rejected(errors) => {
+                let codes: Vec<&str> = errors.iter().map(|e| e.code.as_str()).collect();
+                self.refused(&codes);
+            }
         }
         self.report(&reply);
         match tx {
@@ -939,6 +1200,41 @@ impl Client {
         }
     }
 
+    /// The cache's own outcome: no ApplyResult. Applied: the node serves
+    /// it as `active_from_cache` and reconnects at once, so the next Hello
+    /// reports it (C3 spec §10.4 step 3). Failed: logged, kept for SIGHUP.
+    fn finish_cached(&mut self, attempt: &Attempt, outcome: &ApplyOutcome) -> Result<(), End> {
+        let Fallback::Applying(snapshot) = std::mem::replace(&mut self.fallback, Fallback::None)
+        else {
+            return Ok(());
+        };
+        match outcome {
+            ApplyOutcome::Applied => {
+                let _ = self.fencing.on_outcome(&attempt.revision, outcome);
+                self.config.staleness.set_limit(attempt.max_stale_seconds);
+                self.status
+                    .set_active_from_cache(&attempt.deployment_set_id, &attempt.revision);
+                (self.events)(
+                    EventLevel::Info,
+                    "cache_applied",
+                    json!({ "generation": attempt.revision.generation }),
+                );
+                Err(End::Reconnect)
+            }
+            ApplyOutcome::Rejected(errors) => {
+                let codes: Vec<&str> = errors.iter().map(|e| e.code.as_str()).collect();
+                self.status.cache_apply_failed(now_ms() as i64);
+                (self.events)(
+                    EventLevel::Error,
+                    "cache_apply_failed",
+                    json!({ "error_codes": codes }),
+                );
+                self.fallback = Fallback::Failed(snapshot);
+                Ok(())
+            }
+        }
+    }
+
     /// Status, counters and one `managed_apply` line for every ApplyResult.
     fn report(&self, reply: &proto::ApplyResult) {
         let ack = reply.status == ApplyStatus::Ack as i32;
@@ -962,6 +1258,62 @@ impl Client {
     }
 }
 
+/// What `open` needs, taken from the client before the connect starts.
+struct Dial {
+    connector: OpenSslConnector,
+    endpoint: Endpoint,
+    hello: proto::NodeMessage,
+    idle: Duration,
+}
+
+/// The channel, then `Connect` with Hello queued as the first message.
+async fn open(dial: Dial) -> Result<Open, End> {
+    let Dial {
+        connector,
+        endpoint,
+        hello,
+        idle,
+    } = dial;
+    let channel =
+        match tokio::time::timeout(CHANNEL_TIMEOUT, endpoint.connect_with_connector(connector))
+            .await
+        {
+            Ok(Ok(channel)) => channel,
+            Ok(Err(error)) => {
+                return Err(End::Failed(
+                    format!("CONNECT_FAILED {}", error_kind(&error)),
+                    EventLevel::Warn,
+                ));
+            }
+            Err(_) => {
+                return Err(End::Failed(
+                    "CONNECT_FAILED timeout".into(),
+                    EventLevel::Warn,
+                ));
+            }
+        };
+    let mut rpc = ConfigurationServiceClient::new(channel)
+        .max_decoding_message_size(DECODE_CAP)
+        .max_encoding_message_size(ENCODE_CAP);
+    let (tx, rx) = mpsc::channel::<proto::NodeMessage>(OUTBOUND);
+    let _ = tx.try_send(hello);
+    let inbound = match tokio::time::timeout(idle, rpc.connect(ReceiverStream::new(rx))).await {
+        Ok(Ok(response)) => response.into_inner(),
+        Ok(Err(status)) => return Err(End::Failed(describe(&status), level_of(&status))),
+        Err(_) => {
+            return Err(End::Failed(
+                "UNAVAILABLE no answer to Hello".into(),
+                EventLevel::Warn,
+            ));
+        }
+    };
+    Ok(Open {
+        _rpc: rpc,
+        inbound,
+        tx,
+    })
+}
+
 /// Queues `message` without waiting; a full or closed queue ends the stream.
 fn send(tx: &mpsc::Sender<proto::NodeMessage>, message: proto::NodeMessage) -> Result<(), End> {
     tx.try_send(message).map_err(|error| match error {
```

Patch for `crates/gateway-distribution/src/status.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/status.rs b/crates/gateway-distribution/src/status.rs
--- a/crates/gateway-distribution/src/status.rs
+++ b/crates/gateway-distribution/src/status.rs
@@ -224,6 +224,12 @@ impl ManagedStatus {
         self.activate(deployment_set_id, revision, Source::ControlPlane);
     }
 
+    /// The control plane ACKed the serving revision as a duplicate:
+    /// `active_from_cache` becomes `active`.
+    pub fn confirm_active(&self) {
+        self.lock().from_cache = false;
+    }
+
     /// The cached revision is active, unconfirmed: `active_from_cache`.
     pub fn set_active_from_cache(&self, deployment_set_id: &str, revision: &RevisionKey) {
         self.activate(deployment_set_id, revision, Source::Cache);
```

Patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -19,9 +19,11 @@ use std::time::Duration;
 
 use gateway_config::{CompiledConfig, Problem};
 use gateway_distribution::bootstrap::{self, Bootstrap, BootstrapError};
-use gateway_distribution::client::{self, ClientConfig, ClientHandle};
+use gateway_distribution::client::{self, ClientConfig, ClientHandle, Startup};
+use gateway_distribution::clock::SystemClock;
 use gateway_distribution::identity::{self, IdentityError, now_ms};
 use gateway_distribution::paths::PathPolicy;
+use gateway_distribution::staleness::Staleness;
 use gateway_distribution::{
     Apply, ApplyFailure, ApplyOutcome, EventLevel, Events, ManagedStatus, VerifiedSnapshot,
 };
@@ -526,6 +528,10 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
         identity,
         runtime_version: env!("CARGO_PKG_VERSION").to_string(),
         capabilities: CAPABILITIES.iter().map(|c| c.to_string()).collect(),
+        // Wired to the cache and the serve gate in a later task.
+        staleness: Arc::new(Staleness::new(SystemClock::shared(), Box::new(|_| {}))),
+        cache: None,
+        startup: Startup::default(),
     };
     let client: Arc<ClientHandle> = match client::spawn(
         config,
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-distribution --lib client::` (run it three times: the timing tests must not flake) and `cargo test --locked -p gatewayd --bin gatewayd managed::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-distribution --lib client::` → exit 0:

```text
test result: ok. 22 passed; 0 failed; 0 ignored; 0 measured; 68 filtered out
```

`cargo test --locked -p gatewayd --bin gatewayd managed::` → exit 0:

```text
test result: ok. 7 passed; 0 failed; 2 ignored; 0 measured; 49 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-distribution/src/client.rs crates/gateway-distribution/src/status.rs apps/gatewayd/src/managed.rs
git commit -m "feat(distribution): wait for the control plane at startup, then serve the disk cache"
```

---

### Task 9: A handler-based one-thread HTTP server in `gateway-telemetry`

The metrics endpoint's server is generalised to take a handler (spec §3), so the readiness endpoint reuses its one thread, its 2 s per-connection budget and its 404/405 rules. `MetricsServer` keeps its API.

**Files:**
- Modify: `crates/gateway-telemetry/src/server.rs`, `crates/gateway-telemetry/src/lib.rs`

**Interfaces:**
- Consumes: the existing `MetricsServer::start(address, metrics)`.
- Produces: `gateway_telemetry::{HttpServer, Handler, Reply}`: `Reply { pub status: u16, pub content_type: &'static str, pub body: String }`; `type Handler = Arc<dyn Fn(&str) -> Option<Reply> + Send + Sync>` (`Some` for a known path, served on `GET`, 405 otherwise; `None` is 404); `HttpServer::start(address: SocketAddr, thread: &str, handler: Handler) -> io::Result<HttpServer>`, `HttpServer::address(&self) -> SocketAddr`.

- [ ] **Step 1: Write the failing test**

A handler serves its own paths with its status; other paths 404, other methods 405.

Test patch for `crates/gateway-telemetry/src/server.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-telemetry/src/server.rs b/crates/gateway-telemetry/src/server.rs
--- a/crates/gateway-telemetry/src/server.rs
+++ b/crates/gateway-telemetry/src/server.rs
@@ -349,6 +349,37 @@ mod tests {
         assert!(started.elapsed() < IO_TIMEOUT, "{:?}", started.elapsed());
     }
 
+    #[test]
+    fn a_handler_serves_its_own_paths_with_its_status() {
+        let handler: Handler = Arc::new(|path| match path {
+            "/health/ready" => Some(Reply {
+                status: 503,
+                content_type: "application/json",
+                body: r#"{"ready":false}"#.into(),
+            }),
+            "/health/live" => Some(Reply {
+                status: 200,
+                content_type: "application/json",
+                body: r#"{"live":true}"#.into(),
+            }),
+            _ => None,
+        });
+        let s = HttpServer::start("127.0.0.1:0".parse().unwrap(), "health", handler).unwrap();
+        let ready = exchange(s.address(), b"GET /health/ready HTTP/1.1\r\n\r\n");
+        assert!(
+            ready.starts_with("HTTP/1.1 503 Service Unavailable\r\n"),
+            "{ready}"
+        );
+        assert!(ready.contains("content-type: application/json\r\n"));
+        assert!(ready.ends_with(r#"{"ready":false}"#));
+        let live = exchange(s.address(), b"GET /health/live?x=1 HTTP/1.1\r\n\r\n");
+        assert!(live.starts_with("HTTP/1.1 200 OK\r\n"), "{live}");
+        let post = exchange(s.address(), b"POST /health/ready HTTP/1.1\r\n\r\n");
+        assert!(post.starts_with("HTTP/1.1 405"), "{post}");
+        let other = exchange(s.address(), b"GET /metrics HTTP/1.1\r\n\r\n");
+        assert!(other.starts_with("HTTP/1.1 404"), "{other}");
+    }
+
     #[test]
     fn busy_addresses_fail_at_start() {
         let s = server();
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `cargo test --locked -p gateway-telemetry --lib --no-run`

Expected:

`cargo test --locked -p gateway-telemetry --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0425]: cannot find type `Handler` in this scope
error[E0422]: cannot find struct, variant or union type `Reply` in this scope
error[E0433]: cannot find type `HttpServer` in this scope
```

- [ ] **Step 3: Implement**

Implementation patch for `crates/gateway-telemetry/src/server.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-telemetry/src/server.rs b/crates/gateway-telemetry/src/server.rs
--- a/crates/gateway-telemetry/src/server.rs
+++ b/crates/gateway-telemetry/src/server.rs
@@ -1,5 +1,8 @@
-//! The `/metrics` endpoint: plain HTTP/1.1 on `telemetry.metrics_address`,
-//! served by one dedicated thread, one connection at a time.
+//! A one-thread plain HTTP/1.1 server, one connection at a time, with a
+//! 2 s budget per connection: the `/metrics` endpoint on
+//! `telemetry.metrics_address`, and in managed mode the readiness endpoint
+//! on `health.address` (C3 spec §10.7). Only `GET` is served; what a path
+//! answers comes from a handler.
 
 use std::io::{self, Read, Write};
 use std::net::{Shutdown, SocketAddr, TcpListener, TcpStream};
@@ -21,22 +24,34 @@ const MAX_DRAIN_BYTES: usize = 64 * 1024;
 /// `EMFILE` and `ENFILE`: accept keeps failing until descriptors free up.
 const FD_EXHAUSTED: [i32; 2] = [24, 23];
 
-/// A running metrics endpoint.
+/// What a path answers.
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct Reply {
+    pub status: u16,
+    pub content_type: &'static str,
+    pub body: String,
+}
+
+/// The routes: `Some` for a known path (served on `GET`, 405 otherwise),
+/// `None` for 404. Called on the server thread; it must not block.
+pub type Handler = Arc<dyn Fn(&str) -> Option<Reply> + Send + Sync>;
+
+/// A running one-thread HTTP endpoint.
 #[derive(Debug)]
-pub struct MetricsServer {
+pub struct HttpServer {
     address: SocketAddr,
 }
 
-impl MetricsServer {
+impl HttpServer {
     /// Binds `address` now (so a busy address fails startup at once) and
-    /// serves scrapes on a background thread. Port 0 picks a free port;
-    /// `address()` reports the one bound.
-    pub fn start(address: SocketAddr, metrics: Arc<Metrics>) -> io::Result<Self> {
+    /// serves on a background thread named `thread`. Port 0 picks a free
+    /// port; `address()` reports the one bound.
+    pub fn start(address: SocketAddr, thread: &str, handler: Handler) -> io::Result<Self> {
         let listener = TcpListener::bind(address)?;
         let address = listener.local_addr()?;
         std::thread::Builder::new()
-            .name(METRICS_THREAD.into())
-            .spawn(move || serve(listener, metrics))?;
+            .name(thread.into())
+            .spawn(move || serve(listener, handler))?;
         Ok(Self { address })
     }
 
@@ -45,12 +60,38 @@ impl MetricsServer {
     }
 }
 
-fn serve(listener: TcpListener, metrics: Arc<Metrics>) {
+/// A running metrics endpoint.
+#[derive(Debug)]
+pub struct MetricsServer {
+    server: HttpServer,
+}
+
+impl MetricsServer {
+    /// `GET /metrics` on `address` (see `HttpServer::start`).
+    pub fn start(address: SocketAddr, metrics: Arc<Metrics>) -> io::Result<Self> {
+        let handler: Handler = Arc::new(move |path| {
+            (path == "/metrics").then(|| Reply {
+                status: 200,
+                content_type: "text/plain; version=0.0.4; charset=utf-8",
+                body: metrics.render(),
+            })
+        });
+        Ok(Self {
+            server: HttpServer::start(address, METRICS_THREAD, handler)?,
+        })
+    }
+
+    pub fn address(&self) -> SocketAddr {
+        self.server.address()
+    }
+}
+
+fn serve(listener: TcpListener, handler: Handler) {
     for stream in listener.incoming() {
         match stream {
-            // A bug in one scrape must not end the endpoint.
+            // A bug in one request must not end the endpoint.
             Ok(stream) => {
-                let _ = catch_unwind(AssertUnwindSafe(|| handle(stream, &metrics)));
+                let _ = catch_unwind(AssertUnwindSafe(|| handle(stream, &handler)));
             }
             Err(error)
                 if error
@@ -64,13 +105,13 @@ fn serve(listener: TcpListener, metrics: Arc<Metrics>) {
     }
 }
 
-fn handle(mut stream: TcpStream, metrics: &Metrics) -> io::Result<()> {
+fn handle(mut stream: TcpStream, handler: &Handler) -> io::Result<()> {
     // One budget for reading the head and writing the reply. A timeout per
     // read() or write() restarts on every byte, so a client trickling bytes
     // could hold the only serving thread for hours.
     let deadline = Instant::now() + IO_TIMEOUT;
     let response = match read_head(&mut stream, deadline)? {
-        Head::Complete(head) => respond(&head, metrics),
+        Head::Complete(head) => respond(&head, handler),
         Head::BareLf => Response::text(400, "Bad Request", "bad request\n"),
         Head::TooLarge => {
             Response::text(431, "Request Header Fields Too Large", "head too large\n")
@@ -183,6 +224,17 @@ struct Response {
     body: String,
 }
 
+/// Reason phrases of the statuses a handler returns.
+fn reason(status: u16) -> &'static str {
+    match status {
+        200 => "OK",
+        404 => "Not Found",
+        500 => "Internal Server Error",
+        503 => "Service Unavailable",
+        _ => "Unknown",
+    }
+}
+
 impl Response {
     fn text(status: u16, reason: &'static str, body: &str) -> Self {
         Self {
@@ -194,6 +246,16 @@ impl Response {
         }
     }
 
+    fn of(reply: Reply) -> Self {
+        Self {
+            status: reply.status,
+            reason: reason(reply.status),
+            content_type: reply.content_type,
+            allow: None,
+            body: reply.body,
+        }
+    }
+
     fn bytes(&self) -> Vec<u8> {
         let mut head = format!(
             "HTTP/1.1 {} {}\r\ncontent-type: {}\r\ncontent-length: {}\r\ncache-control: no-store\r\nconnection: close\r\n",
@@ -212,8 +274,8 @@ impl Response {
     }
 }
 
-/// `GET /metrics` only: other paths are 404, other methods 405.
-fn respond(head: &[u8], metrics: &Metrics) -> Response {
+/// `GET` on the handler's paths: other paths are 404, other methods 405.
+fn respond(head: &[u8], handler: &Handler) -> Response {
     let line = head.split(|b| *b == b'\r').next().unwrap_or_default();
     let mut parts = line.split(|b| *b == b' ');
     let (Some(method), Some(target), Some(version)) = (parts.next(), parts.next(), parts.next())
@@ -224,21 +286,18 @@ fn respond(head: &[u8], metrics: &Metrics) -> Response {
         return Response::text(400, "Bad Request", "bad request\n");
     }
     let path = target.split(|b| *b == b'?').next().unwrap_or_default();
-    if path != b"/metrics" {
+    let Some(reply) = std::str::from_utf8(path)
+        .ok()
+        .and_then(|path| handler(path))
+    else {
         return Response::text(404, "Not Found", "not found\n");
-    }
+    };
     if method != b"GET" {
         let mut response = Response::text(405, "Method Not Allowed", "method not allowed\n");
         response.allow = Some("GET");
         return response;
     }
-    Response {
-        status: 200,
-        reason: "OK",
-        content_type: "text/plain; version=0.0.4; charset=utf-8",
-        allow: None,
-        body: metrics.render(),
-    }
+    Response::of(reply)
 }
 
 #[cfg(test)]
```

Patch for `crates/gateway-telemetry/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-telemetry/src/lib.rs b/crates/gateway-telemetry/src/lib.rs
--- a/crates/gateway-telemetry/src/lib.rs
+++ b/crates/gateway-telemetry/src/lib.rs
@@ -15,4 +15,4 @@ pub use logs::{LogLevel, access_line, should_log};
 pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
 pub use observation::{Observation, PluginOutcome, PolicyOutcome};
 pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};
-pub use server::{METRICS_THREAD, MetricsServer};
+pub use server::{Handler, HttpServer, METRICS_THREAD, MetricsServer, Reply};
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-telemetry`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gateway-telemetry` → exit 0:

```text
test result: ok. 46 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-telemetry/src/server.rs crates/gateway-telemetry/src/lib.rs
git commit -m "refactor(telemetry): one-thread HTTP server with a handler, reused by metrics"
```

---

### Task 10: First-snapshot prepare deadline (N-2) and `reload()` on a managed reloader (A20)

`ManagedApply` prepares a first snapshot on a `first-prepare` thread with V6's 30 s deadline: `PREPARE_TIMEOUT` on expiry, `RELOAD_BUSY` while the abandoned prepare still runs (spec §10.5). `Reloader::reload()` on a managed reloader returns `Internal` instead of running the empty loader.

**Files:**
- Modify: `apps/gatewayd/src/managed.rs` (`ManagedApply`, `prepare_within`, `prepare_first`), `apps/gatewayd/src/serve.rs` (`CONTAINED` comment), `crates/gateway-runtime/src/reload.rs`

**Interfaces:**
- Consumes: C2 `serve::prepare_first`, `serve::contained`, `gateway_runtime::PREPARE_TIMEOUT`, `ReloadOutcome::Internal`.
- Produces: `managed.rs` `FIRST_PREPARE_THREAD: &str = "first-prepare"`; `ManagedApply::new(bootstrap: Bootstrap, load: Load, first: mpsc::Sender<FirstSnapshot>) -> ManagedApply` with fields `prepare_timeout: Duration` and `stuck: Mutex<Option<JoinHandle<()>>>`; `fn prepare_first(bootstrap: &Bootstrap, load: Load, snapshot: &VerifiedSnapshot) -> Result<(FirstGeneration, String, Level), ApplyOutcome>` (free function, runs on the thread).

- [ ] **Step 1: Write the failing tests**

A first prepare past its deadline is NACKed and blocks the next until it ends (a held loader, released by a static flag); a managed reloader refuses a file reload.

Test patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -679,12 +679,7 @@ mod tests {
     #[test]
     fn a_first_snapshot_that_cannot_compile_is_nacked_and_keeps_waiting() {
         let (tx, rx) = mpsc::channel();
-        let apply = ManagedApply {
-            bootstrap: bootstrap(),
-            load: load_snapshot,
-            reloader: OnceLock::new(),
-            first: Mutex::new(Some(tx)),
-        };
+        let apply = ManagedApply::new(bootstrap(), load_snapshot, tx);
         let snapshot = verified(b"{\"apiVersion\": 1}");
         assert!(matches!(apply.apply(&snapshot), ApplyOutcome::Rejected(_)));
         assert!(rx.try_recv().is_err());
@@ -737,12 +732,7 @@ mod tests {
         }
         serve::install_panic_hook();
         let (tx, rx) = mpsc::channel();
-        let apply = ManagedApply {
-            bootstrap: bootstrap(),
-            load: panicking_load,
-            reloader: OnceLock::new(),
-            first: Mutex::new(Some(tx)),
-        };
+        let apply = ManagedApply::new(bootstrap(), panicking_load, tx);
         let outcome = apply.apply(&verified(b"{}"));
         let ApplyOutcome::Rejected(errors) = &outcome else {
             child_fail!("a panicking first prepare must be a NACK, got {outcome:?}")
@@ -815,6 +805,43 @@ mod tests {
         );
     }
 
+    /// Released by the test below; the load then refuses the snapshot.
+    static RELEASE: AtomicBool = AtomicBool::new(false);
+
+    fn held_load(_: &Bootstrap, _: &[u8]) -> Result<Loaded, Vec<Problem>> {
+        while !RELEASE.load(Ordering::SeqCst) {
+            std::thread::sleep(Duration::from_millis(5));
+        }
+        Err(vec![Problem::new("INVALID_VALUE", "/spec", "refused")])
+    }
+
+    #[test]
+    fn a_first_prepare_past_its_deadline_is_nacked_and_blocks_the_next_until_it_ends() {
+        let (tx, _rx) = mpsc::channel();
+        let mut apply = ManagedApply::new(bootstrap(), held_load, tx);
+        apply.prepare_timeout = Duration::from_millis(200);
+        let code = |outcome: ApplyOutcome| match outcome {
+            ApplyOutcome::Rejected(errors) => errors[0].code.clone(),
+            ApplyOutcome::Applied => "ACK".into(),
+        };
+        let started = std::time::Instant::now();
+        assert_eq!(code(apply.apply(&verified(b"{}"))), "PREPARE_TIMEOUT");
+        assert!(started.elapsed() >= Duration::from_millis(200));
+        assert_eq!(code(apply.apply(&verified(b"{}"))), "RELOAD_BUSY");
+        RELEASE.store(true, Ordering::SeqCst);
+        while apply
+            .stuck
+            .lock()
+            .unwrap()
+            .as_ref()
+            .is_some_and(|t| !t.is_finished())
+        {
+            std::thread::sleep(Duration::from_millis(5));
+        }
+        assert_eq!(code(apply.apply(&verified(b"{}"))), "INVALID_VALUE");
+        assert!(apply.first.lock().unwrap().is_some(), "still waiting");
+    }
+
     #[test]
     fn snapshot_paths_outside_the_allowed_roots_are_refused_with_their_pointers() {
         let b = bootstrap();
@@ -875,12 +902,7 @@ mod tests {
         mpsc::Receiver<FirstSnapshot>,
     ) {
         let (tx, rx) = mpsc::channel();
-        let apply = Arc::new(ManagedApply {
-            bootstrap: bootstrap(),
-            load: load_snapshot,
-            reloader: OnceLock::new(),
-            first: Mutex::new(Some(tx.clone())),
-        });
+        let apply = Arc::new(ManagedApply::new(bootstrap(), load_snapshot, tx.clone()));
         (apply, tx, rx)
     }
 
```

Test patch for `crates/gateway-runtime/src/reload.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/reload.rs b/crates/gateway-runtime/src/reload.rs
--- a/crates/gateway-runtime/src/reload.rs
+++ b/crates/gateway-runtime/src/reload.rs
@@ -614,6 +614,17 @@ mod tests {
         ));
     }
 
+    #[test]
+    fn a_managed_reloader_refuses_a_file_reload() {
+        let reloader = Reloader::new_managed(parts(), Box::new(compile));
+        assert!(matches!(
+            reloader.reload(Trigger::Signal, true),
+            ReloadOutcome::Internal
+        ));
+        assert_eq!(reloader.active().generation, 1);
+        assert_eq!(reloader.last().unwrap().result, "internal");
+    }
+
     #[test]
     fn a_file_reloader_refuses_bytes() {
         let reloader = Reloader::new(parts());
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gatewayd --bin gatewayd --no-run` and `cargo test --locked -p gateway-runtime --lib a_managed_reloader_refuses_a_file_reload`

Expected:

`cargo test --locked -p gatewayd --bin gatewayd --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0599]: no associated function or constant named `new` found for struct `managed::ManagedApply` in the current scope
```

`cargo test --locked -p gateway-runtime --lib a_managed_reloader_refuses_a_file_reload` → FAIL (exit 101), the test fails:

```text
test reload::tests::a_managed_reloader_refuses_a_file_reload ... FAILED
test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 140 filtered out
```

- [ ] **Step 3: Implement**

Implementation patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -28,8 +28,8 @@ use gateway_distribution::{
     Apply, ApplyFailure, ApplyOutcome, EventLevel, Events, ManagedStatus, VerifiedSnapshot,
 };
 use gateway_runtime::{
-    AccessLog, Level, Loaded, METRICS_EXPOSED, ReloadOutcome, Reloader, Trigger, emit,
-    emit_lifecycle, set_level, startup_warnings, unavailable_capabilities,
+    AccessLog, Level, Loaded, METRICS_EXPOSED, PREPARE_TIMEOUT, ReloadOutcome, Reloader, Trigger,
+    emit, emit_lifecycle, set_level, startup_warnings, unavailable_capabilities,
 };
 use gateway_telemetry::Metrics;
 use serde_json::json;
@@ -284,11 +284,20 @@ struct FirstSnapshot {
 /// Compiles snapshot bytes (`load_snapshot`; a stand-in in tests).
 type Load = fn(&Bootstrap, &[u8]) -> Result<Loaded, Vec<Problem>>;
 
+/// The thread that prepares a first snapshot (C3 spec §10.5, review N-2).
+pub(crate) const FIRST_PREPARE_THREAD: &str = "first-prepare";
+
 struct ManagedApply {
     bootstrap: Bootstrap,
     load: Load,
     reloader: OnceLock<Arc<Reloader>>,
     first: Mutex<Option<mpsc::Sender<FirstSnapshot>>>,
+    /// V6's 30 s; shorter in tests.
+    prepare_timeout: Duration,
+    /// A first prepare that outlived its deadline, left to finish: while it
+    /// runs, another first snapshot answers `RELOAD_BUSY` instead of racing
+    /// it for the probe sockets.
+    stuck: Mutex<Option<std::thread::JoinHandle<()>>>,
 }
 
 impl Apply for ManagedApply {
@@ -301,15 +310,24 @@ impl Apply for ManagedApply {
 }
 
 impl ManagedApply {
+    fn new(bootstrap: Bootstrap, load: Load, first: mpsc::Sender<FirstSnapshot>) -> Self {
+        Self {
+            bootstrap,
+            load,
+            reloader: OnceLock::new(),
+            first: Mutex::new(Some(first)),
+            prepare_timeout: PREPARE_TIMEOUT,
+            stuck: Mutex::new(None),
+        }
+    }
+
     /// The standalone startup steps (spec §3.3 step 5). Any failure is a NACK
     /// and the node keeps waiting; it never exits for a bad first snapshot,
     /// not even when preparing it panics.
     fn apply_first(&self, snapshot: &VerifiedSnapshot) -> ApplyOutcome {
-        let (first, sha256, level) = match serve::contained(|| self.prepare_first(snapshot)) {
-            Ok(Ok(prepared)) => prepared,
-            Ok(Err(outcome)) => return outcome,
-            // The hook logged it; the probes and plugins dropped on unwind.
-            Err(_) => return single("INTERNAL", "the apply failed unexpectedly"),
+        let (first, sha256, level) = match self.prepare_within(snapshot) {
+            Ok(prepared) => prepared,
+            Err(outcome) => return outcome,
         };
         let Some(sender) = self.first.lock().unwrap_or_else(|e| e.into_inner()).take() else {
             return single("INTERNAL", "the first snapshot was already handed over");
@@ -332,35 +350,75 @@ impl ManagedApply {
         }
     }
 
-    /// Compile, checks and `serve::prepare_first`: the part that runs
-    /// control-plane input, with panics contained.
-    fn prepare_first(
+    /// `prepare_first` on the `first-prepare` thread with V6's deadline (C3
+    /// spec §10.5). On timeout the thread is left to finish and the snapshot
+    /// is NACKed `PREPARE_TIMEOUT` (temporary: the distributor retries it).
+    fn prepare_within(
         &self,
         snapshot: &VerifiedSnapshot,
     ) -> Result<(FirstGeneration, String, Level), ApplyOutcome> {
-        let loaded = (self.load)(&self.bootstrap, &snapshot.payload).map_err(rejected)?;
-        let unavailable = unavailable_capabilities(&loaded.config);
-        if !unavailable.is_empty() {
-            return Err(rejected(unavailable));
+        let mut stuck = self.stuck.lock().unwrap_or_else(|e| e.into_inner());
+        if stuck.as_ref().is_some_and(|thread| !thread.is_finished()) {
+            return Err(single("RELOAD_BUSY", "an earlier prepare has not finished"));
         }
-        // The snapshot's metrics address is ignored, so is its warning.
-        for warning in startup_warnings(&loaded.config)
-            .into_iter()
-            .filter(|w| w.code != METRICS_EXPOSED)
-        {
-            emit(
-                Level::Warn,
-                "config_warning",
-                json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
-            );
+        *stuck = None;
+        let (tx, rx) = mpsc::channel();
+        let (bootstrap, load, snapshot) = (self.bootstrap.clone(), self.load, snapshot.clone());
+        let thread = std::thread::Builder::new()
+            .name(FIRST_PREPARE_THREAD.into())
+            .spawn(move || {
+                // A late result is dropped with its probe sockets.
+                let _ = tx.send(serve::contained(|| {
+                    prepare_first(&bootstrap, load, &snapshot)
+                }));
+            })
+            .map_err(|_| single("INTERNAL", "cannot start the prepare thread"))?;
+        match rx.recv_timeout(self.prepare_timeout) {
+            Ok(Ok(prepared)) => prepared,
+            // The hook logged it; the probes and plugins dropped on unwind.
+            Ok(Err(_)) | Err(RecvTimeoutError::Disconnected) => {
+                Err(single("INTERNAL", "the apply failed unexpectedly"))
+            }
+            Err(RecvTimeoutError::Timeout) => {
+                *stuck = Some(thread);
+                Err(single(
+                    "PREPARE_TIMEOUT",
+                    "preparing the configuration took too long",
+                ))
+            }
         }
-        let level = loaded.config.native.spec.telemetry.log_level.into();
-        let first = serve::prepare_first(loaded.config, self.bootstrap.directory())
-            .map_err(|problem| rejected(vec![problem]))?;
-        Ok((first, loaded.sha256, level))
     }
 }
 
+/// Compile, checks and `serve::prepare_first`: the part that runs
+/// control-plane input, with panics contained by the caller.
+fn prepare_first(
+    bootstrap: &Bootstrap,
+    load: Load,
+    snapshot: &VerifiedSnapshot,
+) -> Result<(FirstGeneration, String, Level), ApplyOutcome> {
+    let loaded = load(bootstrap, &snapshot.payload).map_err(rejected)?;
+    let unavailable = unavailable_capabilities(&loaded.config);
+    if !unavailable.is_empty() {
+        return Err(rejected(unavailable));
+    }
+    // The snapshot's metrics address is ignored, so is its warning.
+    for warning in startup_warnings(&loaded.config)
+        .into_iter()
+        .filter(|w| w.code != METRICS_EXPOSED)
+    {
+        emit(
+            Level::Warn,
+            "config_warning",
+            json!({ "code": warning.code, "pointer": warning.pointer, "message": warning.message }),
+        );
+    }
+    let level = loaded.config.native.spec.telemetry.log_level.into();
+    let first = serve::prepare_first(loaded.config, bootstrap.directory())
+        .map_err(|problem| rejected(vec![problem]))?;
+    Ok((first, loaded.sha256, level))
+}
+
 /// SIGTERM and SIGINT raise `stop`, from startup on. While waiting for the
 /// first snapshot the main thread polls it; once Pingora runs, its own
 /// handler shuts down, and `stop` covers only the hand-over, before that
@@ -509,12 +567,11 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
     // 3. The distribution client, then READY=1: "started" means the process
     // and the admin socket are up; traffic readiness is /health/ready.
     let (first_tx, first_rx) = mpsc::channel::<FirstSnapshot>();
-    let apply = Arc::new(ManagedApply {
-        bootstrap: bootstrap.clone(),
-        load: load_snapshot,
-        reloader: OnceLock::new(),
-        first: Mutex::new(Some(first_tx)),
-    });
+    let apply = Arc::new(ManagedApply::new(
+        bootstrap.clone(),
+        load_snapshot,
+        first_tx,
+    ));
     emit_lifecycle(
         "managed_started",
         json!({
```

Patch for `apps/gatewayd/src/serve.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -85,7 +85,7 @@ fn probe_listeners(listeners: &[CompiledListener]) -> Result<Vec<TcpListener>, P
 static FATAL: AtomicBool = AtomicBool::new(false);
 
 thread_local! {
-    /// Set on the `managed-apply` thread while it prepares a first snapshot
+    /// Set on the `first-prepare` thread while it prepares a first snapshot
     /// (see `contained`): a panic there is a NACK even while `FATAL` is set.
     static CONTAINED: Cell<bool> = const { Cell::new(false) };
 }
```

Implementation patch for `crates/gateway-runtime/src/reload.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-runtime/src/reload.rs b/crates/gateway-runtime/src/reload.rs
--- a/crates/gateway-runtime/src/reload.rs
+++ b/crates/gateway-runtime/src/reload.rs
@@ -268,7 +268,13 @@ impl Reloader {
 
     /// Runs one reload. With `wait` false (admin) a running reload makes this
     /// one `Busy`; with `wait` true (SIGHUP) it runs after the running one.
+    /// `Internal` on a managed reloader, which has no file to read (C3
+    /// §10.9, review A20): its configuration comes only through
+    /// `apply_bytes`.
     pub fn reload(&self, trigger: Trigger, wait: bool) -> ReloadOutcome {
+        if self.bytes_loader.is_some() {
+            return self.finish(trigger, ReloadOutcome::Internal);
+        }
         self.reload_with(trigger, wait, &|| (self.loader)(&self.path))
     }
 
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gatewayd --bin gatewayd managed::` and `cargo test --locked -p gateway-runtime --lib reload::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gatewayd --bin gatewayd managed::` → exit 0:

```text
test result: ok. 8 passed; 0 failed; 2 ignored; 0 measured; 49 filtered out
```

`cargo test --locked -p gateway-runtime --lib reload::` → exit 0:

```text
test result: ok. 6 passed; 0 failed; 0 ignored; 0 measured; 135 filtered out
```

Then `cargo fmt --all -- --check` and `cargo clippy --workspace --all-targets --locked -- -D warnings`: no output.

- [ ] **Step 5: Commit**

```bash
git add apps/gatewayd/src/managed.rs apps/gatewayd/src/serve.rs crates/gateway-runtime/src/reload.rs
git commit -m "fix(gatewayd): bound the first managed prepare to 30 s; refuse file reloads on a managed reloader" \
  -m "Closes C2 review N-2 and A20."
```

---

### Task 11: Wire it into `gatewayd`: cache, monitor, readiness endpoint, metrics, capabilities

`managed::run` opens the cache (exit 1 `CACHE_DIRECTORY_INVALID`), loads it, publishes the staleness deadline to the serve gate, starts the `managed-contact` monitor and the readiness endpoint (exit 3 `HEALTH_ENDPOINT_UNAVAILABLE`, event `health_listening`), passes the startup state to the client, and stops the monitor on both exits. `check --managed` checks the cache directory without creating it. `admin.rs` adds `snapshot_stale` and serves the same readiness through `health()`. The capability list gains `managed_staleness` (18 names after the Task 15 merges with E1a and E1b). New metrics, and the listener certificate gauge (standalone too).

**Files:**
- Modify: `apps/gatewayd/src/managed.rs`, `apps/gatewayd/src/admin.rs`, `apps/gatewayd/src/serve.rs`, `apps/gatewayd/tests/managed_cli.rs`, `crates/gateway-distribution/src/status.rs`, `crates/gateway-runtime/src/tls.rs`, `crates/gateway-runtime/src/lib.rs`

**Interfaces:**
- Consumes: Tasks 2–10.
- Produces:
  - `admin::health(state: &AdminState, path: &str) -> Option<(u16, Value)>` (`/health/live`, `/health/ready`; `None` otherwise); readiness reasons in the order `no_snapshot`/`listeners_not_accepting`, `snapshot_stale`, `shutting_down`; `/v1/status` `ready` is `reasons().is_empty()`.
  - `managed.rs`: `HEALTH_ENDPOINT_UNAVAILABLE` (exit 3, pointer `/health/address`), `HEALTH_THREAD = "health"`, `fn start_health(address: SocketAddr, admin: Arc<AdminState>) -> Result<HttpServer, Problem>`, `fn open_cache(&Bootstrap, node_id: &str) -> Result<Option<Arc<Cache>>, Problem>`, `fn load_startup(..)`, `fn persist_contact(cache: Option<Arc<Cache>>, status: Arc<ManagedStatus>) -> Persist`.
  - `serve::CAPABILITIES: [&str; 14]` with `"managed_staleness"`.
  - `gateway_runtime::listener_certificate_not_after(listeners: &[CompiledListener]) -> Vec<(String, f64)>`.
  - `status::ManagedStatus::active_source(&self) -> Option<String>`, `identity_not_after_ms(&self) -> i64`.
  - Metrics `gatewayd_managed_stale`, `gatewayd_managed_last_contact_age_seconds` (NaN before any contact), `gatewayd_managed_max_stale_seconds`, `gatewayd_managed_serving_from_cache`, `gatewayd_managed_cache_writes_total{result}`, `gatewayd_managed_identity_not_after_seconds`, `gatewayd_listener_certificate_not_after_seconds{listener}`.

- [ ] **Step 1: Write the failing tests**

`managed_cli.rs`: the bootstrap of `Node::new` gains a private cache directory; the capability count becomes 18 (after the Task 15 merges; 14 when this task was written) and the status asserts the new fields; an open (0755) cache directory exits 1 in `check` and `serve`; the readiness endpoint serves readiness and a busy address exits 3. `admin.rs`: a stale managed node reports `snapshot_stale` until a message arrives. `tls.rs`: certificate expiry is read per HTTPS listener.

Patch for `apps/gatewayd/tests/managed_cli.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/tests/managed_cli.rs b/apps/gatewayd/tests/managed_cli.rs
--- a/apps/gatewayd/tests/managed_cli.rs
+++ b/apps/gatewayd/tests/managed_cli.rs
@@ -122,7 +122,8 @@ impl Node {
                 "ca_file": dir.join("ca.pem"),
             },
             "admin": { "socket_path": dir.join("admin.sock") },
-            "telemetry": { "metrics_address": "127.0.0.1:0" }
+            "telemetry": { "metrics_address": "127.0.0.1:0" },
+            "cache": { "directory": dir.join("cache") }
         });
         let bootstrap = dir.join("bootstrap.json");
         std::fs::write(&bootstrap, serde_json::to_vec(&doc).unwrap()).unwrap();
@@ -360,7 +361,21 @@ fn before_the_first_snapshot_the_node_waits_sends_ready_and_stops_on_sigterm() {
     assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
     assert_eq!(status["managed"]["node_id"], "edge-1");
     assert_eq!(status["managed"]["identity"]["serial"], "7");
-    assert_eq!(status["capabilities"].as_array().unwrap().len(), 13);
+    assert_eq!(status["capabilities"].as_array().unwrap().len(), 14);
+    assert!(
+        status["capabilities"]
+            .as_array()
+            .unwrap()
+            .contains(&json!("managed_staleness"))
+    );
+    assert_eq!(
+        status["managed"]["startup"],
+        json!({ "wait_seconds": 15, "source": null })
+    );
+    assert_eq!(status["managed"]["cache"]["enabled"], true);
+    assert_eq!(status["managed"]["cache"]["last_load"]["result"], "absent");
+    assert_eq!(status["managed"]["staleness"]["stale"], false);
+    assert_eq!(status["managed"]["health_address"], Value::Null);
     let (code, body) = request(&node.socket(), "POST", "/v1/reload").unwrap();
     assert_eq!((code, body["code"].as_str()), (409, Some("MANAGED_MODE")));
     let deadline = Instant::now() + Duration::from_secs(10);
@@ -441,6 +456,107 @@ fn admin_socket_and_metrics_bind_failures_exit_3_at_the_bootstrap_pointers() {
     assert!(!node.socket().exists(), "the admin socket was left behind");
 }
 
+/// `GET path` over plain HTTP; `(status, body)`.
+fn http_get(address: &str, path: &str) -> Option<(u16, Value)> {
+    use std::io::{Read, Write};
+    let mut stream = std::net::TcpStream::connect(address).ok()?;
+    stream.set_read_timeout(Some(Duration::from_secs(5))).ok()?;
+    write!(stream, "GET {path} HTTP/1.1\r\nHost: lb\r\n\r\n").ok()?;
+    let mut raw = Vec::new();
+    stream.read_to_end(&mut raw).ok()?;
+    let text = String::from_utf8_lossy(&raw).into_owned();
+    let status = text.split(' ').nth(1)?.parse().ok()?;
+    Some((
+        status,
+        serde_json::from_str(text.split_once("\r\n\r\n")?.1).unwrap_or(Value::Null),
+    ))
+}
+
+#[test]
+fn an_open_cache_directory_exits_1_in_check_and_serve() {
+    let node = Node::new("cachedir", &["zaaf://node/edge-1"], 0o600, (0, 1));
+    // Missing with an existing parent: check passes and creates nothing.
+    let (code, _) = check_json(&node);
+    assert_eq!(code, Some(0));
+    assert!(
+        !node.dir.join("cache").exists(),
+        "check created the cache directory"
+    );
+    std::fs::create_dir(node.dir.join("cache")).unwrap();
+    std::fs::set_permissions(
+        node.dir.join("cache"),
+        std::fs::Permissions::from_mode(0o755),
+    )
+    .unwrap();
+    for (code, body) in [check_json(&node), serve_briefly(&node)] {
+        assert_eq!(
+            (
+                code,
+                body["errors"][0]["code"].as_str(),
+                body["errors"][0]["pointer"].as_str()
+            ),
+            (
+                Some(1),
+                Some("CACHE_DIRECTORY_INVALID"),
+                Some("/cache/directory")
+            )
+        );
+    }
+    assert!(
+        !node.socket().exists(),
+        "serve bound the admin socket first"
+    );
+}
+
+#[test]
+fn the_readiness_endpoint_serves_readiness_and_a_busy_address_exits_3() {
+    let node = Node::new("health", &["zaaf://node/edge-1"], 0o600, (0, 1));
+    let busy = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
+    let taken = busy.local_addr().unwrap().to_string();
+    node.edit(|doc| doc["health"] = json!({ "address": taken }));
+    let (code, body) = serve_briefly(&node);
+    assert_eq!(
+        (
+            code,
+            body["errors"][0]["code"].as_str(),
+            body["errors"][0]["pointer"].as_str()
+        ),
+        (
+            Some(3),
+            Some("HEALTH_ENDPOINT_UNAVAILABLE"),
+            Some("/health/address")
+        )
+    );
+    drop(busy);
+
+    let free = std::net::TcpListener::bind("127.0.0.1:0")
+        .unwrap()
+        .local_addr()
+        .unwrap()
+        .to_string();
+    node.edit(|doc| doc["health"] = json!({ "address": free }));
+    let managed = start(&node, None);
+    assert_eq!(
+        http_get(&free, "/health/ready").unwrap(),
+        (503, json!({ "ready": false, "reasons": ["no_snapshot"] }))
+    );
+    assert_eq!(http_get(&free, "/health/live").unwrap().0, 200);
+    assert_eq!(http_get(&free, "/v1/status").unwrap().0, 404);
+    let (_, status) = request(&node.socket(), "GET", "/v1/status").unwrap();
+    assert_eq!(status["managed"]["health_address"], json!(free));
+    let log = std::fs::read_to_string(&managed.stderr).unwrap();
+    assert!(log.contains("\"event\":\"health_listening\""), "{log}");
+    assert_eq!(
+        std::fs::metadata(node.dir.join("cache"))
+            .unwrap()
+            .permissions()
+            .mode()
+            & 0o777,
+        0o700,
+        "serve creates the cache directory 0700"
+    );
+}
+
 #[test]
 fn sighup_reconnects_instead_of_reloading() {
     let node = Node::new("hup", &["zaaf://node/edge-1"], 0o600, (0, 1));
```

Test patch for `apps/gatewayd/src/admin.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/admin.rs b/apps/gatewayd/src/admin.rs
--- a/apps/gatewayd/src/admin.rs
+++ b/apps/gatewayd/src/admin.rs
@@ -868,6 +868,56 @@ mod tests {
         );
     }
 
+    #[test]
+    fn a_stale_managed_node_reports_snapshot_stale_until_a_message_arrives() {
+        use gateway_distribution::clock::{Clock, TestClock};
+        use gateway_distribution::staleness::Staleness;
+        use gateway_distribution::status::Settings;
+
+        let (rig, state) = managed_rig();
+        let clock = TestClock::new(1_000_000);
+        let staleness = Arc::new(Staleness::new(
+            Arc::clone(&clock) as Arc<dyn Clock>,
+            Box::new(|_| {}),
+        ));
+        state.managed.as_ref().unwrap().configure(
+            Settings {
+                cache_enabled: true,
+                cache_directory: "/var/lib/gateway/managed".into(),
+                wait_seconds: 15,
+                health_address: None,
+            },
+            Arc::clone(&staleness),
+        );
+        let _ = state
+            .reloader
+            .set(Arc::clone(rig.state.reloader.get().unwrap()));
+        state.ready.store(true, Ordering::SeqCst);
+        staleness.contact();
+        staleness.set_limit(1800);
+        assert_eq!(health(&state, "/health/ready").unwrap().0, 200);
+        clock.advance(Duration::from_millis(1_799_999));
+        assert_eq!(health(&state, "/health/ready").unwrap().0, 200);
+        clock.advance(Duration::from_millis(1));
+        assert_eq!(
+            health(&state, "/health/ready").unwrap(),
+            (
+                503,
+                json!({ "ready": false, "reasons": ["snapshot_stale"] })
+            )
+        );
+        state.shutting_down.store(true, Ordering::SeqCst);
+        assert_eq!(
+            health(&state, "/health/ready").unwrap().1["reasons"],
+            json!(["snapshot_stale", "shutting_down"])
+        );
+        state.shutting_down.store(false, Ordering::SeqCst);
+        staleness.contact();
+        assert_eq!(health(&state, "/health/ready").unwrap().0, 200);
+        assert_eq!(health(&state, "/health/live").unwrap().0, 200);
+        assert_eq!(health(&state, "/v1/status"), None);
+    }
+
     #[test]
     fn a_managed_node_reports_its_generation_once_serving() {
         let (rig, state) = managed_rig();
```

Test patch for `crates/gateway-runtime/src/tls.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/tls.rs b/crates/gateway-runtime/src/tls.rs
--- a/crates/gateway-runtime/src/tls.rs
+++ b/crates/gateway-runtime/src/tls.rs
@@ -164,3 +164,72 @@ fn internal(pointer: &str) -> Problem {
         "the TLS library could not prepare this certificate",
     )
 }
+#[cfg(test)]
+mod tests {
+    use super::*;
+    use gateway_config::ListenerProtocol;
+    use openssl::ec::{EcGroup, EcKey};
+    use openssl::hash::MessageDigest;
+    use openssl::nid::Nid;
+    use openssl::x509::{X509Builder, X509NameBuilder};
+
+    /// A self-signed certificate valid until `not_after` (Unix seconds).
+    fn certificate(not_after: i64) -> Vec<u8> {
+        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
+        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
+        let mut name = X509NameBuilder::new().unwrap();
+        name.append_entry_by_text("CN", "listener.test").unwrap();
+        let name = name.build();
+        let mut builder = X509Builder::new().unwrap();
+        builder.set_version(2).unwrap();
+        builder.set_subject_name(&name).unwrap();
+        builder.set_issuer_name(&name).unwrap();
+        builder.set_pubkey(&key).unwrap();
+        builder
+            .set_not_before(&Asn1Time::from_unix(not_after - 86_400).unwrap())
+            .unwrap();
+        builder
+            .set_not_after(&Asn1Time::from_unix(not_after).unwrap())
+            .unwrap();
+        builder.sign(&key, MessageDigest::sha256()).unwrap();
+        builder.build().to_pem().unwrap()
+    }
+
+    fn listener(id: &str, certificate_file: Option<String>) -> CompiledListener {
+        CompiledListener {
+            id: id.into(),
+            address: "127.0.0.1:8443".parse().unwrap(),
+            protocol: if certificate_file.is_some() {
+                ListenerProtocol::Https
+            } else {
+                ListenerProtocol::Http
+            },
+            http2: false,
+            tls: certificate_file.map(|certificate_file| ListenerTls {
+                certificate_file,
+                private_key_file: "/unused.key".into(),
+            }),
+        }
+    }
+
+    #[test]
+    fn certificate_expiry_is_read_per_https_listener() {
+        let dir = std::env::temp_dir().join(format!("zaaf-tls-not-after-{}", std::process::id()));
+        std::fs::create_dir_all(&dir).unwrap();
+        let file = dir.join("leaf.pem");
+        std::fs::write(&file, certificate(2_000_000_000)).unwrap();
+        let listeners = [
+            listener("plain", None),
+            listener("https", Some(file.to_string_lossy().into_owned())),
+            listener(
+                "missing",
+                Some(dir.join("none.pem").to_string_lossy().into_owned()),
+            ),
+        ];
+        assert_eq!(
+            listener_certificate_not_after(&listeners),
+            [("https".to_string(), 2_000_000_000.0)]
+        );
+        std::fs::remove_dir_all(dir).unwrap();
+    }
+}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gatewayd --no-run` and `cargo test --locked -p gateway-runtime --lib --no-run`

Expected:

`cargo test --locked -p gatewayd --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0425]: cannot find function `health` in this scope
```

`cargo test --locked -p gateway-runtime --lib --no-run` → FAIL (exit 101), the build stops with errors such as:

```text
error[E0425]: cannot find function `listener_certificate_not_after` in this scope
```

- [ ] **Step 3: Implement**

Implementation patch for `crates/gateway-runtime/src/tls.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/crates/gateway-runtime/src/tls.rs b/crates/gateway-runtime/src/tls.rs
--- a/crates/gateway-runtime/src/tls.rs
+++ b/crates/gateway-runtime/src/tls.rs
@@ -38,6 +38,29 @@ pub fn listener_tls(listeners: &[CompiledListener]) -> Result<Vec<Option<TlsSett
         .collect()
 }
 
+/// `(listener id, Unix seconds)` of each HTTPS listener's leaf certificate
+/// expiry, for `gatewayd_listener_certificate_not_after_seconds` (C3
+/// §10.6). Listener TLS changes need a restart, so the first generation's
+/// files are the active ones for the life of the process. A file that
+/// cannot be read or parsed is left out (prepare already refused it).
+pub fn listener_certificate_not_after(listeners: &[CompiledListener]) -> Vec<(String, f64)> {
+    let epoch = match Asn1Time::from_unix(0) {
+        Ok(epoch) => epoch,
+        Err(_) => return Vec::new(),
+    };
+    listeners
+        .iter()
+        .filter_map(|listener| {
+            let tls = listener.tls.as_ref()?;
+            let pem = std::fs::read(&tls.certificate_file).ok()?;
+            let leaf = X509::stack_from_pem(&pem).ok()?.into_iter().next()?;
+            let diff = epoch.diff(leaf.not_after()).ok()?;
+            let seconds = i64::from(diff.days) * 86_400 + i64::from(diff.secs);
+            Some((listener.id.clone(), seconds as f64))
+        })
+        .collect()
+}
+
 /// Loads the `ca_file` of every TLS backend, in backend order (`None` when
 /// the backend is plaintext or uses the system trust store).
 pub fn backend_cas(backends: &[CompiledBackend]) -> Result<Vec<Option<CaBundle>>, Problem> {
@@ -164,6 +187,7 @@ fn internal(pointer: &str) -> Problem {
         "the TLS library could not prepare this certificate",
     )
 }
+
 #[cfg(test)]
 mod tests {
     use super::*;
```

Patch for `crates/gateway-runtime/src/lib.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-runtime/src/lib.rs b/crates/gateway-runtime/src/lib.rs
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -62,5 +62,7 @@ pub use snapshot::{
     ENDPOINT_UNRESOLVED, NoHealthyUpstream, Snapshot, SnapshotStore, StaleGeneration, Upstream,
 };
 pub use telemetry::GatewayTelemetry;
-pub use tls::{CaBundle, TLS_INVALID, TLS_UNAVAILABLE, listener_tls};
+pub use tls::{
+    CaBundle, TLS_INVALID, TLS_UNAVAILABLE, listener_certificate_not_after, listener_tls,
+};
 pub use weighted::WeightedCursor;
```

Patch for `crates/gateway-distribution/src/status.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/status.rs b/crates/gateway-distribution/src/status.rs
--- a/crates/gateway-distribution/src/status.rs
+++ b/crates/gateway-distribution/src/status.rs
@@ -154,6 +154,17 @@ impl ManagedStatus {
         }
     }
 
+    /// The serving revision's source: `contact.v1` is written for it.
+    pub fn active_source(&self) -> Option<String> {
+        self.lock().active.as_ref().map(|a| a.source_id.clone())
+    }
+
+    /// The node certificate's expiry, for
+    /// `gatewayd_managed_identity_not_after_seconds`.
+    pub fn identity_not_after_ms(&self) -> i64 {
+        self.lock().not_after_ms
+    }
+
     /// 1 while the active revision came from the cache and is unconfirmed.
     pub fn serving_from_cache(&self) -> bool {
         self.lock().from_cache
```

Implementation patch for `apps/gatewayd/src/admin.rs` (apply with `git apply`, after its test patch):

```diff
diff --git a/apps/gatewayd/src/admin.rs b/apps/gatewayd/src/admin.rs
--- a/apps/gatewayd/src/admin.rs
+++ b/apps/gatewayd/src/admin.rs
@@ -365,30 +365,55 @@ fn route(request: &Request, state: &AdminState) -> Response {
             response
         }
         Some(_) => match request.path.as_str() {
-            "/health/live" => Response::json(200, json!({ "live": true })),
-            "/health/ready" => ready(state),
+            "/health/live" | "/health/ready" => {
+                let (status, body) = health(state, &request.path).unwrap_or_default();
+                Response::json(status, body)
+            }
             "/v1/status" => Response::json(200, status(state)),
             _ => reload(state),
         },
     }
 }
 
-/// Closed set of reasons: `no_snapshot`, `listeners_not_accepting`,
-/// `shutting_down`.
-fn ready(state: &AdminState) -> Response {
+/// Closed set of reasons, in this order: `no_snapshot` or
+/// `listeners_not_accepting`, `snapshot_stale` (a managed set's staleness
+/// limit passed, C3 spec §10.7), `shutting_down`.
+fn reasons(state: &AdminState) -> Vec<&'static str> {
     let mut reasons = Vec::new();
     if state.reloader.get().is_none() {
         reasons.push("no_snapshot");
     } else if !state.ready.load(Ordering::SeqCst) {
         reasons.push("listeners_not_accepting");
     }
+    let stale = state
+        .managed
+        .as_ref()
+        .and_then(|m| m.staleness())
+        .is_some_and(|s| s.is_stale());
+    if stale {
+        reasons.push("snapshot_stale");
+    }
     if state.shutting_down.load(Ordering::SeqCst) {
         reasons.push("shutting_down");
     }
-    if reasons.is_empty() {
-        Response::json(200, json!({ "ready": true }))
-    } else {
-        Response::json(503, json!({ "ready": false, "reasons": reasons }))
+    reasons
+}
+
+/// `GET /health/ready` and `GET /health/live`: status and body, shared by
+/// the admin socket and the readiness endpoint (C3 spec §10.7); `None` for
+/// any other path.
+pub fn health(state: &AdminState, path: &str) -> Option<(u16, Value)> {
+    match path {
+        "/health/live" => Some((200, json!({ "live": true }))),
+        "/health/ready" => {
+            let reasons = reasons(state);
+            Some(if reasons.is_empty() {
+                (200, json!({ "ready": true }))
+            } else {
+                (503, json!({ "ready": false, "reasons": reasons }))
+            })
+        }
+        _ => None,
     }
 }
 
@@ -445,7 +470,7 @@ fn status(state: &AdminState) -> Value {
         body["generation"] = json!(active.generation);
         body["config_sha256"] = json!(active.config_sha256);
         body["activated_at_ms"] = json!(active.activated_at_ms);
-        body["ready"] = json!(state.ready.load(Ordering::SeqCst) && !shutting_down);
+        body["ready"] = json!(reasons(state).is_empty());
         body["retained_generations"] = json!(retained);
         body["last_reload"] = json!(last);
         body["upstream_health"] = json!(upstream_health);
```

Patch for `apps/gatewayd/src/serve.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -31,7 +31,7 @@ const HEALTH_UNAVAILABLE: &str = "HEALTH_UNAVAILABLE";
 
 /// Capabilities `/v1/status` lists as enforced (and a managed node sends in
 /// `Hello`).
-pub(crate) const CAPABILITIES: [&str; 13] = [
+pub(crate) const CAPABILITIES: [&str; 14] = [
     "routing",
     "https_listeners",
     "upstream_tls",
@@ -45,6 +45,7 @@ pub(crate) const CAPABILITIES: [&str; 13] = [
     "total_deadline",
     "upstream_health",
     "managed",
+    "managed_staleness",
 ];
 
 /// Access log queue length; entries beyond it are dropped and counted.
@@ -538,6 +539,16 @@ pub(crate) fn serve_generation(first: FirstGeneration, run: GenerationRun) -> u8
         "Configuration generation serving new requests.",
         move || generation.load().generation() as f64,
     );
+    // Listener TLS changes need a restart, so the first generation's files
+    // stay the active ones: read once here (C3 spec §10.6).
+    let not_after =
+        gateway_runtime::listener_certificate_not_after(&store.load().config().listeners);
+    metrics.register_labelled_gauge(
+        "listener_certificate_not_after_seconds",
+        "Expiry of each HTTPS listener's certificate, in Unix seconds.",
+        "listener",
+        move || not_after.clone(),
+    );
     // Read from the store at scrape time, so a reload that publishes a new
     // snapshot is followed without re-registering.
     let jwks_store = Arc::clone(&store);
```

Patch for `apps/gatewayd/src/managed.rs` (apply with `git apply`):

```diff
diff --git a/apps/gatewayd/src/managed.rs b/apps/gatewayd/src/managed.rs
--- a/apps/gatewayd/src/managed.rs
+++ b/apps/gatewayd/src/managed.rs
@@ -19,19 +19,21 @@ use std::time::Duration;
 
 use gateway_config::{CompiledConfig, Problem};
 use gateway_distribution::bootstrap::{self, Bootstrap, BootstrapError};
+use gateway_distribution::cache::{self, Cache};
 use gateway_distribution::client::{self, ClientConfig, ClientHandle, Startup};
 use gateway_distribution::clock::SystemClock;
 use gateway_distribution::identity::{self, IdentityError, now_ms};
 use gateway_distribution::paths::PathPolicy;
-use gateway_distribution::staleness::Staleness;
+use gateway_distribution::staleness::{MONITOR_TICK, Monitor, Persist, Persisted, Staleness};
+use gateway_distribution::status::Settings;
 use gateway_distribution::{
     Apply, ApplyFailure, ApplyOutcome, EventLevel, Events, ManagedStatus, VerifiedSnapshot,
 };
 use gateway_runtime::{
     AccessLog, Level, Loaded, METRICS_EXPOSED, PREPARE_TIMEOUT, ReloadOutcome, Reloader, Trigger,
-    emit, emit_lifecycle, set_level, startup_warnings, unavailable_capabilities,
+    emit, emit_lifecycle, serve_gate, set_level, startup_warnings, unavailable_capabilities,
 };
-use gateway_telemetry::Metrics;
+use gateway_telemetry::{Handler, HttpServer, Metrics, Reply};
 use serde_json::json;
 use tokio::signal::unix::{SignalKind, signal};
 
@@ -48,6 +50,11 @@ const WAIT_TICK: Duration = Duration::from_millis(50);
 /// Bootstrap fields named in startup problems.
 const BOOTSTRAP_ADMIN_POINTER: &str = "/admin/socket_path";
 const BOOTSTRAP_METRICS_POINTER: &str = "/telemetry/metrics_address";
+const BOOTSTRAP_HEALTH_POINTER: &str = "/health/address";
+/// `health.address` cannot be bound: exit 3 (C3 spec §10.1).
+pub(crate) const HEALTH_ENDPOINT_UNAVAILABLE: &str = "HEALTH_ENDPOINT_UNAVAILABLE";
+/// The readiness endpoint's thread.
+const HEALTH_THREAD: &str = "health";
 
 fn bootstrap_exit(error: &BootstrapError) -> u8 {
     match error {
@@ -81,12 +88,19 @@ fn load_all(path: &Path, output: Output) -> Result<(Bootstrap, identity::Identit
     Ok((bootstrap, identity))
 }
 
-/// `gatewayd check --managed FILE`: no network access.
+/// `gatewayd check --managed FILE`: no network access, nothing created or
+/// bound; the cache directory is checked as startup checks it.
 pub fn check(path: &Path, output: Output) -> u8 {
     let (bootstrap, identity) = match load_all(path, output) {
         Ok(loaded) => loaded,
         Err(code) => return code,
     };
+    if bootstrap.cache.enabled
+        && let Err(problem) = cache::check_directory(&bootstrap.cache.directory, false)
+    {
+        output::problems(output, &[problem]);
+        return exit::CONFIG;
+    }
     match output {
         Output::Json => output::json(&json!({
             "valid": true,
@@ -124,8 +138,91 @@ fn events() -> Events {
     })
 }
 
-/// Gauges `managed_connected`, `managed_epoch`, `managed_generation`;
-/// counters `managed_apply_total{result}` and `managed_reconnects_total`.
+/// The capability list a managed node enforces and sends in `Hello`.
+fn capabilities() -> Vec<String> {
+    CAPABILITIES.iter().map(|c| c.to_string()).collect()
+}
+
+/// The cache, or `None` with `cache.enabled: false`. The directory is
+/// checked (and created when its parent exists) before anything binds.
+fn open_cache(bootstrap: &Bootstrap, node_id: &str) -> Result<Option<Arc<Cache>>, Problem> {
+    if !bootstrap.cache.enabled {
+        return Ok(None);
+    }
+    Cache::open(
+        &bootstrap.cache.directory,
+        node_id,
+        env!("CARGO_PKG_VERSION"),
+        capabilities(),
+        SystemClock::shared(),
+        events(),
+    )
+    .map(|cache| Some(Arc::new(cache)))
+}
+
+/// C3 spec §10.4 step 1: what the cache gives startup. The persisted last
+/// contact becomes the staleness anchor (clamped to now when in the future).
+fn load_startup(
+    cache: Option<&Cache>,
+    status: &ManagedStatus,
+    staleness: &Staleness,
+    wait: Duration,
+) -> Startup {
+    let Some(cache) = cache else {
+        return Startup::default();
+    };
+    let load = cache.load();
+    status.cache_loaded(&load);
+    if let Some(contact) = load.last_contact_ms {
+        staleness.restore(contact);
+    }
+    Startup {
+        floor: load.revision,
+        cached: load.snapshot,
+        wait,
+    }
+}
+
+/// `contact.v1` for the serving revision's source; nothing while nothing
+/// serves (C3 spec §10.2, plan decision 7). The `managed-contact` monitor is
+/// the only writer of `contact.v1`. Only `Failed` holds the next write off
+/// for 60 s: a `Skipped` write is tried again on the next tick, so the first
+/// one after a revision starts serving is not delayed.
+fn persist_contact(cache: Option<Arc<Cache>>, status: Arc<ManagedStatus>) -> Persist {
+    Box::new(move |wall_ms| match (&cache, status.active_source()) {
+        (Some(cache), Some(source)) => match cache.store_contact(&source, wall_ms) {
+            Ok(()) => Persisted::Written,
+            Err(_) => Persisted::Failed,
+        },
+        _ => Persisted::Skipped, // nothing serves (plan decision 7), or no cache
+    })
+}
+
+/// `GET /health/ready` and `/health/live` on `health.address`, with the
+/// admin socket's codes and bodies (C3 spec §10.7).
+fn start_health(address: SocketAddr, admin: Arc<admin::AdminState>) -> Result<HttpServer, Problem> {
+    let handler: Handler = Arc::new(move |path| {
+        admin::health(&admin, path).map(|(status, body)| Reply {
+            status,
+            content_type: "application/json",
+            body: body.to_string(),
+        })
+    });
+    HttpServer::start(address, HEALTH_THREAD, handler).map_err(|error| {
+        Problem::new(
+            HEALTH_ENDPOINT_UNAVAILABLE,
+            BOOTSTRAP_HEALTH_POINTER,
+            format!("cannot bind the readiness endpoint: {}", error.kind()),
+        )
+    })
+}
+
+/// Gauges `managed_connected`, `managed_epoch`, `managed_generation`,
+/// `managed_stale`, `managed_last_contact_age_seconds`,
+/// `managed_max_stale_seconds`, `managed_serving_from_cache`,
+/// `managed_identity_not_after_seconds`; counters
+/// `managed_apply_total{result}`, `managed_reconnects_total` and
+/// `managed_cache_writes_total{result}`.
 fn register_metrics(metrics: &Metrics, status: &Arc<ManagedStatus>) {
     let s = Arc::clone(status);
     metrics.register_gauge(
@@ -163,6 +260,58 @@ fn register_metrics(metrics: &Metrics, status: &Arc<ManagedStatus>) {
         "Connection attempts after the first.",
         move || s.reconnects.load(Ordering::Relaxed) as f64,
     );
+    let s = Arc::clone(status);
+    metrics.register_gauge(
+        "managed_stale",
+        "1 while the set's staleness limit has passed since the last control-plane message.",
+        move || f64::from(u8::from(s.staleness().is_some_and(|st| st.is_stale()))),
+    );
+    let s = Arc::clone(status);
+    metrics.register_gauge(
+        "managed_last_contact_age_seconds",
+        "Seconds since the last control-plane message (NaN before one).",
+        move || {
+            s.staleness()
+                .and_then(|st| st.age_ms())
+                .map_or(f64::NAN, |ms| ms as f64 / 1000.0)
+        },
+    );
+    let s = Arc::clone(status);
+    metrics.register_gauge(
+        "managed_max_stale_seconds",
+        "Staleness limit of the serving revision (0: none).",
+        move || s.staleness().map_or(0.0, |st| st.limit_seconds() as f64),
+    );
+    let s = Arc::clone(status);
+    metrics.register_gauge(
+        "managed_serving_from_cache",
+        "1 while the revision applied from the disk cache is not yet confirmed by the control plane.",
+        move || f64::from(u8::from(s.serving_from_cache())),
+    );
+    let s = Arc::clone(status);
+    metrics.register_labelled_counter(
+        "managed_cache_writes_total",
+        "Writes of the snapshot cache file, by result.",
+        "result",
+        move || {
+            vec![
+                (
+                    "ok".into(),
+                    s.cache_writes_ok.load(Ordering::Relaxed) as f64,
+                ),
+                (
+                    "error".into(),
+                    s.cache_writes_error.load(Ordering::Relaxed) as f64,
+                ),
+            ]
+        },
+    );
+    let s = Arc::clone(status);
+    metrics.register_gauge(
+        "managed_identity_not_after_seconds",
+        "Expiry of the node certificate, in Unix seconds.",
+        move || s.identity_not_after_ms() as f64 / 1000.0,
+    );
 }
 
 /// Compiles snapshot bytes like a configuration file, then confines the
@@ -510,6 +659,11 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
                     "message": "the metrics endpoint is reachable from other hosts and has no authentication" }),
         );
     }
+    // The cache directory is checked (and created) before anything binds.
+    let cache = match open_cache(&bootstrap, &identity.node_id) {
+        Ok(cache) => cache,
+        Err(problem) => return serve::fail(args.output, problem),
+    };
     // A panic before the first generation serves is fatal, as in standalone,
     // except while the `managed-apply` thread prepares a first snapshot:
     // that panic is contained and NACKed `INTERNAL` (`serve::contained`).
@@ -545,6 +699,20 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
         identity.not_after_ms,
         identity.loaded_at_ms,
     );
+    // The staleness deadline closes the process-wide serve gate (C3 §10.6).
+    let staleness = Arc::new(Staleness::new(
+        SystemClock::shared(),
+        Box::new(|at| serve_gate().set_deadline(at)),
+    ));
+    status.configure(
+        Settings {
+            cache_enabled: bootstrap.cache.enabled,
+            cache_directory: bootstrap.cache.directory.display().to_string(),
+            wait_seconds: bootstrap.cache.startup_wait.as_secs(),
+            health_address: bootstrap.health_address.map(|a| a.to_string()),
+        },
+        Arc::clone(&staleness),
+    );
     register_metrics(telemetry.metrics(), &status);
     let admin = Arc::new(admin::AdminState::new(
         CAPABILITIES.to_vec(),
@@ -564,6 +732,41 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
         }
     };
 
+    // The readiness endpoint, bound with the admin socket and metrics, so a
+    // load balancer sees 503 before the first snapshot (C3 spec §10.7).
+    let _health = match bootstrap.health_address {
+        Some(address) => match start_health(address, Arc::clone(&admin)) {
+            Ok(server) => {
+                emit(
+                    Level::Info,
+                    "health_listening",
+                    json!({ "address": server.address().to_string() }),
+                );
+                Some(server)
+            }
+            Err(problem) => {
+                output::problems(args.output, &[problem]);
+                return exit::IO;
+            }
+        },
+        None => None,
+    };
+    let startup = load_startup(
+        cache.as_deref(),
+        &status,
+        &staleness,
+        bootstrap.cache.startup_wait,
+    );
+    let monitor = match Monitor::spawn(
+        Arc::clone(&staleness),
+        persist_contact(cache.clone(), Arc::clone(&status)),
+        events(),
+        MONITOR_TICK,
+    ) {
+        Ok(monitor) => monitor,
+        Err(_) => return signal_unavailable(args.output, "cannot start the contact monitor"),
+    };
+
     // 3. The distribution client, then READY=1: "started" means the process
     // and the admin socket are up; traffic readiness is /health/ready.
     let (first_tx, first_rx) = mpsc::channel::<FirstSnapshot>();
@@ -584,11 +787,10 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
         bootstrap: bootstrap.clone(),
         identity,
         runtime_version: env!("CARGO_PKG_VERSION").to_string(),
-        capabilities: CAPABILITIES.iter().map(|c| c.to_string()).collect(),
-        // Wired to the cache and the serve gate in a later task.
-        staleness: Arc::new(Staleness::new(SystemClock::shared(), Box::new(|_| {}))),
-        cache: None,
-        startup: Startup::default(),
+        capabilities: capabilities(),
+        staleness,
+        cache,
+        startup,
     };
     let client: Arc<ClientHandle> = match client::spawn(
         config,
@@ -614,6 +816,7 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
     let Some(handed) = wait_for_first(&first_rx, &stop) else {
         admin.shutting_down.store(true, Ordering::SeqCst);
         let _ = client.shutdown(STOP_WITHIN);
+        monitor.shutdown();
         // `_admin_server` drops here and unlinks the socket.
         return exit::OK;
     };
@@ -654,6 +857,7 @@ pub fn run(args: &ServeArgs, path: &Path) -> u8 {
         },
     );
     let _ = client.shutdown(STOP_WITHIN);
+    monitor.shutdown();
     code
 }
 
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gatewayd` and `cargo test --locked -p gateway-runtime --lib tls::`

Expected (counts measured on C2 at 60629f5; a later C2 may add tests, but every line must say `0 failed`):

`cargo test --locked -p gatewayd` → exit 0:

```text
test result: ok. 52 passed; 0 failed; 8 ignored; 0 measured; 0 filtered out
test result: ok. 7 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 12 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 10 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
test result: ok. 15 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out
```

`cargo test --locked -p gateway-runtime --lib tls::` → exit 0:

```text
test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 141 filtered out
```

Then the whole workspace and the guards:

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked 2>&1 | grep -E "^test result|FAILED" | grep -v " 0 failed" || echo "all green"
scripts/check-tls-backend.sh
cargo build --release --locked -p gatewayd
```

Expected: no output from fmt and clippy, `all green`, the guard passes, a release binary in `target/release/gatewayd`.

- [ ] **Step 5: Commit**

```bash
git add apps/gatewayd/src/managed.rs apps/gatewayd/src/admin.rs apps/gatewayd/src/serve.rs apps/gatewayd/tests/managed_cli.rs \
  crates/gateway-distribution/src/status.rs crates/gateway-runtime/src/tls.rs crates/gateway-runtime/src/lib.rs
git commit -m "feat(gatewayd): managed disk cache, staleness gate, readiness endpoint and C3 metrics"
```

---

### Task 12: E2E harness and plan checkbox 3 (`test_secret_bootstrap.py`)

The harness gains the C3 defaults of spec §16 (a private 0700 cache directory, `startup_wait_seconds: 2`, a readiness endpoint on a free loopback port, allowed roots), a fixed-port fake control plane that can go down and up, and `managed_cache.py`, which reads and writes cache files with a valid header. `test_secret_bootstrap.py` covers every row of spec §16.3. These tests run against the binary from Task 11, so they pass on the first run; Step 2 is the run.

**Files:**
- Modify: `tests/integration/control_plane.py` (`ManagedNode` kwargs `startup_wait`, `bootstrap`, `env`, `start`; attributes `cache_dir`, `health_address`; `managed()`, `ready()`, `edit_bootstrap()`; `ControlPlane.halt()`, `ControlPlane.start_api()`), `tests/integration/fake_control_plane.py` (`snapshot(..., max_stale_seconds=0)`, `FakeControlPlane(ca, server, port=0)`)
- Create: `tests/integration/managed_cache.py`, `tests/integration/test_secret_bootstrap.py`

**Interfaces:**
- Consumes: the Task 11 binary; C2's `ControlPlane`, `ManagedNode`, `FakeControlPlane`, `pki.TestCa`, `conftest.make_config`.
- Produces:
  - `fake_control_plane.snapshot(..., max_stale_seconds: int = 0)` (adds `managed_staleness` to `required_capabilities` when > 0); `FakeControlPlane(ca, server, port=0)`.
  - `ManagedNode(ca, node_id, endpoint_port, *, issued=None, startup_wait: int | None = 2, bootstrap=None, env=None, start=True)`; `.cache_dir`, `.health_address`, `.managed() -> dict`, `.ready() -> tuple[int, dict]` (the readiness endpoint), `.edit_bootstrap(change)`.
  - `ControlPlane.halt()` (SIGTERM to the distributor and the Admin API; PostgreSQL stays), `ControlPlane.start_api()`.
  - `managed_cache`: `SNAPSHOT`, `CONTACT`, `encode(body) -> bytes`, `read(path) -> dict`, `write(path, body)`, `now_ms()`, `set_contact(cache_dir, age_seconds)`, `Plane` (a fake control plane on a fixed port with `up()`/`down()`), fixtures `plane` and `nodes`, `apply(..)`, `served_and_cached(..)`, `accepts(..)`, `ACK`.

- [ ] **Step 1: Write the harness and the tests**

Patch for `tests/integration/control_plane.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/control_plane.py b/tests/integration/control_plane.py
--- a/tests/integration/control_plane.py
+++ b/tests/integration/control_plane.py
@@ -186,6 +186,19 @@ class ControlPlane:
             self.settings["distributor"]["listen"]["address"] = f"127.0.0.1:{port}"
             self.config.write_text(json.dumps(self.settings))
 
+    def start_api(self) -> None:
+        """The Admin API again after `halt()`, on the same port."""
+        self.api = self._spawn("serve", "api.stderr")
+        wait_for(self._api_ready, 30, "the Admin API")
+
+    def halt(self) -> None:
+        """The control plane goes down: the distributor and the Admin API stop (SIGTERM). The
+        database stays; nodes never talk to it."""
+        for process in (self.distributor, self.api):
+            if process is not None and process.poll() is None:
+                process.send_signal(signal.SIGTERM)
+                process.wait(10)
+
     def kill_distributor(self) -> None:
         assert self.distributor is not None
         self.distributor.kill()
@@ -248,25 +261,52 @@ class ManagedNode:
     """`gatewayd serve --managed`; the identity files live in the node's own directory so tests can
     rotate them by rename."""
 
-    def __init__(self, ca: TestCa, node_id: str, endpoint_port: int, *, issued: Issued | None = None) -> None:
+    def __init__(
+        self,
+        ca: TestCa,
+        node_id: str,
+        endpoint_port: int,
+        *,
+        issued: Issued | None = None,
+        startup_wait: int | None = 2,
+        bootstrap: dict[str, Any] | None = None,
+        env: dict[str, str] | None = None,
+        start: bool = True,
+    ) -> None:
+        """C3 defaults (spec §16): a private 0700 cache directory, `startup_wait_seconds: 2`
+        (`None`: the default 15 s), a readiness endpoint on a free loopback port, and the node and
+        test-CA directories and the repository's `plugins/` as allowed roots. `bootstrap` entries replace top-level sections; `env`
+        is added to the process environment (`SSL_CERT_FILE` for a JWKS server, for example)."""
         self.ca = ca
+        self.env = env or {}
         self.node_id = node_id
         self.dir = private_dir("zgn-")
         self.cert_file, self.key_file = self.dir / "node.crt", self.dir / "node.key"
         self.install(issued or ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"]))
         self.socket = str(self.dir / "admin.sock")
-        self.bootstrap = self.dir / "bootstrap.json"
-        self.bootstrap.write_text(json.dumps({
+        self.cache_dir = self.dir / "cache"
+        self.health_address = f"127.0.0.1:{free_port()}"
+        cache: dict[str, Any] = {"directory": str(self.cache_dir)}
+        if startup_wait is not None:
+            cache["startup_wait_seconds"] = startup_wait
+        doc: dict[str, Any] = {
             "apiVersion": "gateway.example.org/v1alpha1",
             "kind": "ManagedBootstrap",
             "control_plane": {"endpoint": f"https://127.0.0.1:{endpoint_port}"},
             "identity": {"certificate_file": str(self.cert_file), "private_key_file": str(self.key_file), "ca_file": str(ca.ca_file)},
             "admin": {"socket_path": self.socket},
             "telemetry": {"metrics_address": "127.0.0.1:0"},
-        }))
+            "cache": cache,
+            "files": {"allowed_roots": [str(self.dir), str(ca.directory), str(REPO / "plugins")]},
+            "health": {"address": self.health_address},
+        }
+        doc.update(bootstrap or {})
+        self.bootstrap = self.dir / "bootstrap.json"
+        self.bootstrap.write_text(json.dumps(doc))
         self.log_path = self.dir / "gatewayd.stderr"
         keep_log(f"node-{node_id}", self.log_path)
-        self.start()
+        if start:
+            self.start()
 
     def install(self, issued: Issued) -> None:
         """Replaces the identity files by rename, as an operator rotating them would."""
@@ -278,7 +318,11 @@ class ManagedNode:
 
     def start(self) -> None:
         with open(self.log_path, "ab") as stderr:
-            self.proc = subprocess.Popen([str(gatewayd_bin()), "serve", "--managed", str(self.bootstrap)], stderr=stderr)
+            self.proc = subprocess.Popen(
+                [str(gatewayd_bin()), "serve", "--managed", str(self.bootstrap)],
+                stderr=stderr,
+                env={**os.environ, **self.env},
+            )
         try:
             wait_for(lambda: self.request("GET", "/health/live")[0] == 200, 30, "the admin socket")
         except BaseException:
@@ -295,6 +339,22 @@ class ManagedNode:
     def status(self) -> dict[str, Any]:
         return self.request("GET", "/v1/status")[1]
 
+    def managed(self) -> dict[str, Any]:
+        return self.status().get("managed") or {}
+
+    def ready(self) -> tuple[int, dict[str, Any]]:
+        """`GET /health/ready` on the plain-HTTP readiness endpoint (C3 spec §10.7)."""
+        try:
+            response = httpx.get(f"http://{self.health_address}/health/ready", timeout=5)
+        except httpx.HTTPError:
+            return 0, {}
+        return response.status_code, response.json()
+
+    def edit_bootstrap(self, change: Callable[[dict[str, Any]], None]) -> None:
+        doc = json.loads(self.bootstrap.read_text())
+        change(doc)
+        self.bootstrap.write_text(json.dumps(doc))
+
     def lines(self) -> list[dict[str, Any]]:
         return json_lines(self.log_path.read_text())
 
```

Patch for `tests/integration/fake_control_plane.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/fake_control_plane.py b/tests/integration/fake_control_plane.py
--- a/tests/integration/fake_control_plane.py
+++ b/tests/integration/fake_control_plane.py
@@ -35,9 +35,13 @@ def snapshot(
     sha256: bytes | None = None,
     required: tuple[str, ...] = ("routing", "managed"),
     secrets: tuple[pb.SecretMaterial, ...] = (),
+    max_stale_seconds: int = 0,
 ) -> pb.Snapshot:
     """A snapshot of `document` that passes every envelope check unless an
-    argument says otherwise."""
+    argument says otherwise. A staleness limit also requires
+    `managed_staleness`, as the C3 distributor sends it."""
+    if max_stale_seconds and "managed_staleness" not in required:
+        required = (*required, "managed_staleness")
     revision = pb.Revision(
         source_id=source_id or f"control-plane:{set_id}",
         epoch=str(epoch),
@@ -52,6 +56,7 @@ def snapshot(
         runtime_config_json=document,
         required_capabilities=list(required),
         secrets=list(secrets),
+        max_stale_seconds=max_stale_seconds,
     )
 
 
@@ -88,9 +93,12 @@ class _Servicer(rpc.ConfigurationServiceServicer):
 
 
 class FakeControlPlane:
-    """Listens on 127.0.0.1:`port`; trusts client certificates from `ca`."""
+    """Listens on 127.0.0.1:`port` (a free one when 0, so a stopped fake can be
+    started again on the port its nodes know); trusts client certificates
+    from `ca`."""
 
-    def __init__(self, ca: TestCa, server: Issued) -> None:
+    def __init__(self, ca: TestCa, server: Issued, port: int = 0) -> None:
+        self._port = port
         self.hellos: queue.Queue[pb.Hello] = queue.Queue()
         self.results: queue.Queue[pb.ApplyResult] = queue.Queue()
         self._outbound: asyncio.Queue | None = None
@@ -116,7 +124,7 @@ class FakeControlPlane:
             root_certificates=ca.ca_file.read_bytes(),
             require_client_auth=True,
         )
-        self.port = self._server.add_secure_port("127.0.0.1:0", credentials)
+        self.port = self._server.add_secure_port(f"127.0.0.1:{self._port}", credentials)
         await self._server.start()
 
     def _call(self, coroutine, timeout: float = 10):
```

Create `tests/integration/managed_cache.py`:

```python
"""Helpers for the C3 offline tests. Reads and crafts a managed node's disk cache (spec §10.2):
each file is one header line `zaaf-managed-cache 1 sha256=<hex>` (the SHA-256 of the body) and a
JSON body; tests move the persisted last contact into the past, as `gatewayd` has no test-clock
hook. Also the fake control plane on a fixed port (`Plane`), so it can go down and come back where
its nodes look for it."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from control_plane import ManagedNode, wait_for
from fake_control_plane import FakeControlPlane, pb, snapshot
from pki import TestCa

ACK = pb.APPLY_STATUS_ACK

HEADER = "zaaf-managed-cache 1 sha256="
SNAPSHOT, CONTACT = "snapshot.v1", "contact.v1"


def encode(body: dict[str, Any]) -> bytes:
    data = json.dumps(body, separators=(",", ":")).encode()
    return f"{HEADER}{hashlib.sha256(data).hexdigest()}\n".encode() + data


def read(path: Path) -> dict[str, Any]:
    """The body of a cache file whose header matches it."""
    header, _, data = path.read_bytes().partition(b"\n")
    assert header.decode() == f"{HEADER}{hashlib.sha256(data).hexdigest()}", f"bad header in {path}"
    return json.loads(data)


def write(path: Path, body: dict[str, Any]) -> None:
    """Replaces `path` atomically with a valid header, mode 0600, as the node writes it."""
    staged = path.with_name(f"{path.name}.test")
    staged.write_bytes(encode(body))
    staged.chmod(0o600)
    os.replace(staged, path)


def now_ms() -> int:
    return int(time.time() * 1000)


def set_contact(cache_dir: Path, seconds_ago: float) -> None:
    """Moves the persisted last contact `seconds_ago` into the past, for the snapshot's source, and
    the snapshot's `stored_at_ms` with it (it stands in when `contact.v1` is missing)."""
    snapshot = read(cache_dir / SNAPSHOT)
    at = now_ms() - int(seconds_ago * 1000)
    snapshot["stored_at_ms"] = min(snapshot["stored_at_ms"], at)
    write(cache_dir / SNAPSHOT, snapshot)
    write(cache_dir / CONTACT, {
        "kind": "contact",
        "node_id": snapshot["node_id"],
        "source_id": snapshot["revision"]["source_id"],
        "last_contact_at_ms": at,
    })


class Plane:
    """The fake control plane on one fixed port: `down()` stops it, `up()` starts a new one there."""

    def __init__(self, ca: TestCa) -> None:
        self.ca = ca
        self.issued = ca.issue("fake-cp", ["127.0.0.1"])
        self.fake: FakeControlPlane | None = FakeControlPlane(ca, self.issued)
        self.port = self.fake.port

    def __call__(self) -> FakeControlPlane:
        assert self.fake is not None, "the control plane is down"
        return self.fake

    def down(self) -> None:
        if self.fake is not None:
            self.fake.stop()
            self.fake = None

    def up(self) -> FakeControlPlane:
        self.down()
        self.fake = FakeControlPlane(self.ca, self.issued, self.port)
        return self.fake


@pytest.fixture
def plane(ca: TestCa) -> Iterator[Plane]:
    holder = Plane(ca)
    yield holder
    holder.down()


@pytest.fixture
def nodes() -> Iterator[list[ManagedNode]]:
    started: list[ManagedNode] = []
    yield started
    for node in started:
        node.stop()


def apply(fake: FakeControlPlane, data: bytes, generation: int, **kwargs: Any) -> pb.ApplyResult:
    fake.send(snapshot(data, epoch=1, generation=generation, **kwargs))
    return fake.result()


def served_and_cached(node: ManagedNode, plane: Plane, data: bytes, generation: int = 3, **kwargs: Any) -> None:
    assert plane().hello().node_id == node.node_id
    assert apply(plane(), data, generation, **kwargs).status == ACK
    wait_for(lambda: (node.cache_dir / SNAPSHOT).exists(), 10, "snapshot.v1")
    assert read(node.cache_dir / SNAPSHOT)["revision"]["generation"] == generation


def accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False
```

Create `tests/integration/test_secret_bootstrap.py`:

```python
"""C3 plan checkbox 3 (spec §16.3): a managed node restarted while the control plane is down
serves its disk cache, with and without the mounted TLS files, and keeps its fencing state; the
paths a snapshot names stay inside `files.allowed_roots`; the first prepare has a deadline. A real
`gatewayd --managed` against the fake control plane, which is stopped and started again on the
port the node knows."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import ssl
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

import managed_cache
from conftest import backend, gatewayd_bin
from control_plane import ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import SET_ID, pb
from managed_cache import Plane, accepts, apply, nodes, plane, served_and_cached
from pki import Issued, TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
OTHER_SET = "0b7c2f61-2f5e-4c0a-8a0e-5e1b9d7f3c42"
CANARY = "zcanary-secret-c3b-cache"


def http_doc(node: ManagedNode, port: int, echo: Any, **spec: Any) -> bytes:
    return json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)], **spec)).encode()


def https_doc(node: ManagedNode, port: int, echo: Any, tls: Issued) -> bytes:
    doc = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    doc["spec"]["listeners"][0].update(
        protocol="HTTPS", tls={"certificate_file": str(tls.cert_file), "private_key_file": str(tls.key_file)}
    )
    return json.dumps(doc).encode()


def get(port: int, scheme: str = "http", verify: Any = False) -> httpx.Response:
    return httpx.get(f"{scheme}://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5, verify=verify)


def last_load(node: ManagedNode) -> dict[str, Any]:
    return node.managed()["cache"]["last_load"]


def restart_offline(node: ManagedNode, plane: Plane) -> None:
    node.stop()
    plane.down()
    node.start()


def test_cache_with_mounted_tls_serves_after_the_wait_then_the_control_plane_confirms_it(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    tls = ca.issue("listener", ["127.0.0.1"])
    data = https_doc(node, port, echo, tls)
    served_and_cached(node, plane, data)
    restart_offline(node, plane)
    started = time.monotonic()
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert time.monotonic() - started >= 1.5, "the 2 s startup wait was skipped"
    managed = node.managed()
    assert (managed["state"], managed["startup"]["source"]) == ("active_from_cache", "cache")
    assert managed["cache"]["last_load"]["result"] == "servable"
    assert node.events("startup_wait_expired") and node.events("cache_applied")
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    assert get(port, "https", context).status_code == 200
    reloads = re.findall(r'gatewayd_reload_total\{result="ok"\} (\d+)', node.metrics())
    fake = plane.up()
    assert fake.hello().active_revision.generation == 3
    assert apply(fake, data, 3).status == ACK  # a duplicate: no re-apply
    wait_for(lambda: node.managed()["state"] == "active", 10, "state active")
    assert re.findall(r'gatewayd_reload_total\{result="ok"\} (\d+)', node.metrics()) == reloads
    assert "gatewayd_managed_serving_from_cache 0" in node.metrics()


def test_the_default_wait_applies_the_cache_no_earlier_than_15_s(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=None)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, http_doc(node, port, echo))
    node.stop()
    plane.down()
    started = time.monotonic()
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 40, "ready from the cache")
    assert time.monotonic() - started >= 15
    assert node.managed()["startup"]["wait_seconds"] == 15


def test_a_missing_listener_key_binds_nothing_until_restored_and_sighup(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    tls = ca.issue("listener", ["127.0.0.1"])
    served_and_cached(node, plane, https_doc(node, port, echo, tls))
    node.stop()
    plane.down()
    hidden = tls.key_file.with_suffix(".hidden")
    tls.key_file.rename(hidden)
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 20, "cache_apply_failed")
    assert node.events("cache_apply_failed")[-1]["error_codes"] == ["TLS_UNAVAILABLE"]
    assert last_load(node)["result"] == "servable"
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    assert not accepts(port), "a listener was bound without its key"
    hidden.rename(tls.key_file)
    node.signal(signal.SIGHUP)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready after SIGHUP")
    assert node.managed()["state"] == "active_from_cache"


def test_http_only_without_tls_files_is_ready_from_the_cache(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, http_doc(node, port, echo))
    restart_offline(node, plane)
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert get(port).status_code == 200


def test_a_missing_upstream_ca_file_binds_nothing(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    upstream_ca = Path(ca.directory) / "upstream-ca.pem"
    shutil.copy(ca.ca_file, upstream_ca)
    tls = {"enabled": True, "server_name": "echo.internal", "ca_file": str(upstream_ca)}
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address, tls=tls)])).encode()
    served_and_cached(node, plane, data)
    node.stop()
    plane.down()
    upstream_ca.unlink()
    node.start()
    wait_for(lambda: node.events("cache_apply_failed"), 20, "cache_apply_failed")
    assert not accepts(port)
    assert node.ready()[0] == 503


def test_without_a_cache_the_node_waits_as_in_c2(ca: TestCa, plane: Plane, nodes: list[ManagedNode]) -> None:
    plane.down()
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    time.sleep(3)
    assert node.ready() == (503, {"ready": False, "reasons": ["no_snapshot"]})
    assert last_load(node)["result"] == "absent"


@pytest.mark.parametrize("damage, reason", [
    ("header", "checksum"),
    ("truncate", "checksum"),
    ("node", "node_mismatch"),
    ("mode", "permissions"),
    ("symlink", "permissions"),
])
def test_a_corrupt_cache_is_set_aside_and_not_served(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, damage: str, reason: str
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    served_and_cached(node, plane, http_doc(node, free_port(), echo))
    node.stop()
    plane.down()
    path = node.cache_dir / managed_cache.SNAPSHOT
    raw = path.read_bytes()
    if damage == "header":
        at = len(managed_cache.HEADER)  # the first hex digit of the digest
        path.write_bytes(raw[:at] + (b"1" if raw[at:at + 1] == b"0" else b"0") + raw[at + 1:])
    elif damage == "truncate":
        path.write_bytes(raw[: len(raw) // 2])
    elif damage == "node":
        body = managed_cache.read(path)
        body["node_id"] = "edge-2"
        managed_cache.write(path, body)
    elif damage == "mode":
        path.chmod(0o644)
    else:
        real = node.dir / "elsewhere.v1"
        path.rename(real)
        path.symlink_to(real)
    node.start()
    wait_for(lambda: node.managed().get("cache", {}).get("last_load"), 10, "the cache load")
    assert (last_load(node)["result"], last_load(node)["reason"]) == ("rejected", reason)
    assert (node.cache_dir / "snapshot.v1.rejected").exists()
    rejected = node.events("cache_rejected")[-1]
    assert (rejected["file"], rejected["reason"]) == ("snapshot.v1", reason)
    time.sleep(3)
    assert node.ready()[0] == 503


def test_an_open_cache_directory_exits_1(ca: TestCa, plane: Plane) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, start=False)
    node.cache_dir.mkdir(mode=0o755)
    node.cache_dir.chmod(0o755)
    out = subprocess.run(
        [str(gatewayd_bin()), "serve", "--managed", str(node.bootstrap), "--output", "json"],
        capture_output=True, timeout=30,
    )
    assert out.returncode == 1
    error = json.loads(out.stdout)["errors"][0]
    assert (error["code"], error["pointer"]) == ("CACHE_DIRECTORY_INVALID", "/cache/directory")


def test_missing_identity_files_exit_3(ca: TestCa, plane: Plane) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, start=False)
    node.key_file.unlink()
    out = subprocess.run(
        [str(gatewayd_bin()), "serve", "--managed", str(node.bootstrap), "--output", "json"],
        capture_output=True, timeout=30,
    )
    assert out.returncode == 3
    assert json.loads(out.stdout)["errors"][0]["code"] == "IDENTITY_UNAVAILABLE"


def test_with_the_control_plane_up_its_snapshot_is_first_and_new_listeners_bind(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=5)
    nodes.append(node)
    old_port, new_port = free_port(), free_port()
    served_and_cached(node, plane, http_doc(node, old_port, echo))
    node.stop()
    node.start()
    assert plane().hello().active_revision.generation == 0
    assert apply(plane(), http_doc(node, new_port, echo), 4).status == ACK
    wait_for(lambda: node.ready()[0] == 200, 20, "ready")
    assert get(new_port).status_code == 200
    assert not accepts(old_port)
    assert node.managed()["startup"]["source"] == "control_plane"
    assert node.events("cache_applied") == []


def test_a_restored_older_generation_is_refused_after_a_restart_and_the_cache_serves(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=30)
    nodes.append(node)
    port = free_port()
    data = http_doc(node, port, echo)
    served_and_cached(node, plane, data, generation=7)
    node.stop()
    node.start()
    plane().hello()
    result = apply(plane(), data, 6)
    assert (result.status, result.errors[0].code) == (NACK, "GENERATION_STALE")
    wait_for(lambda: node.ready()[0] == 200, 10, "the cache, long before the 30 s wait")
    assert node.managed()["active"]["generation"] == 7
    assert plane().hello().active_revision.generation == 7, "the reconnect reports the cached revision"


def test_a_moved_node_takes_the_new_set_and_never_falls_back_to_the_old_cache(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port, startup_wait=3)
    nodes.append(node)
    port = free_port()
    data = http_doc(node, port, echo)
    served_and_cached(node, plane, data)
    node.stop()
    node.start()
    plane().hello()
    bad = json.loads(data)
    bad["spec"]["backends"][0]["tls"] = {"enabled": True, "server_name": "x", "ca_file": str(node.dir / "absent.pem")}
    moved = apply(plane(), json.dumps(bad).encode(), 1, set_id=OTHER_SET)
    assert moved.status == NACK
    assert node.events("source_changed")
    time.sleep(5)
    assert node.ready()[0] == 503, "the old set's cache was served"
    assert apply(plane(), data, 1, set_id=OTHER_SET).status == ACK
    wait_for(lambda: managed_cache.read(node.cache_dir / managed_cache.SNAPSHOT)["deployment_set_id"] == OTHER_SET, 10, "the new set's cache")


def test_paths_outside_the_allowed_roots_are_refused(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, tmp_path_factory: pytest.TempPathFactory
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    plane().hello()
    port = free_port()
    outside = tmp_path_factory.mktemp("outside")
    tls = ca.issue("listener", ["127.0.0.1"])
    foreign = Issued(outside / "l.crt", outside / "l.key")
    shutil.copy(tls.cert_file, foreign.cert_file)
    shutil.copy(tls.key_file, foreign.key_file)
    escape = Path(str(node.dir) + "/../" + outside.name + "/l.key")
    link = node.dir / "link.key"
    link.symlink_to(foreign.key_file)

    def code(cert: Path, key: Path) -> tuple[str, str]:
        doc = json.loads(http_doc(node, port, echo))
        doc["spec"]["listeners"][0].update(
            protocol="HTTPS", tls={"certificate_file": str(cert), "private_key_file": str(key)}
        )
        result = apply(plane(), json.dumps(doc).encode(), 1)
        assert result.status == NACK
        return result.errors[0].code, result.errors[0].pointer

    key = "/spec/listeners/0/tls/private_key_file"
    assert code(tls.cert_file, foreign.key_file) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, escape) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, link) == ("PATH_NOT_ALLOWED", key)
    assert code(tls.cert_file, node.key_file) == ("PATH_NOT_ALLOWED", key)
    assert not accepts(port)


def test_a_first_prepare_held_by_a_fifo_times_out_then_is_busy_then_acks(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    plane().hello()
    fifo = node.dir / "held-ca.pem"
    os.mkfifo(fifo, 0o600)
    tls = {"enabled": True, "server_name": "echo.internal", "ca_file": str(fifo)}
    port = free_port()
    data = json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address, tls=tls)])).encode()
    started = time.monotonic()
    first = apply(plane(), data, 1)
    assert (first.status, first.errors[0].code) == (NACK, "PREPARE_TIMEOUT")
    assert 29 <= time.monotonic() - started < 40
    busy = apply(plane(), data, 2)
    assert (busy.status, busy.errors[0].code) == (NACK, "RELOAD_BUSY")
    writer = threading.Thread(target=lambda: fifo.write_bytes(ca.ca_file.read_bytes()))
    writer.start()
    writer.join(10)
    time.sleep(1)  # the held prepare finishes and drops its probes
    fifo.unlink()
    shutil.copy(ca.ca_file, fifo)
    assert apply(plane(), data, 3).status == ACK


def test_the_cache_directory_never_holds_keys_or_secrets(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    tls = ca.issue("listener", ["127.0.0.1"])
    data = https_doc(node, free_port(), echo, tls)
    served_and_cached(node, plane, data)
    secret = pb.SecretMaterial(secret_id="s", version="1", media_type="text/plain", value=CANARY.encode())
    assert apply(plane(), data, 4, secrets=(secret,)).errors[0].code == "SECRETS_UNSUPPORTED"
    node.stop()
    blobs = b"".join(p.read_bytes() for p in node.cache_dir.iterdir() if p.is_file())
    for key in (tls.key_file, node.key_file):
        body = b"".join(key.read_bytes().splitlines()[1:-1])
        assert body not in blobs.replace(b"\n", b"")
    assert CANARY.encode() not in blobs
    assert SET_ID.encode() in blobs, "the cache holds the published document"
```

- [ ] **Step 2: Run the tests**

Use the venv of "Common commands" and the release binary from Task 11:

```bash
.venv-c3/bin/python -m pytest -q tests/integration/test_secret_bootstrap.py
.venv-c3/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
uvx ruff check --select F,E9 tests/integration/control_plane.py tests/integration/fake_control_plane.py \
  tests/integration/managed_cache.py tests/integration/test_secret_bootstrap.py
```

Expected: `19 passed` (about 95 s; the default-wait case takes 15 s and the first-prepare case 30 s), then C2's two files all passed (the harness changes must not break them), then `All checks passed!`. A failing E2E test copies the node's stderr to `$ZAAF_E2E_LOGS` when that is set.

- [ ] **Step 3: Commit**

```bash
git add tests/integration/control_plane.py tests/integration/fake_control_plane.py tests/integration/managed_cache.py \
  tests/integration/test_secret_bootstrap.py
git commit -m "test(e2e): restart with the control plane down, with and without mounted TLS files" \
  -m "C3 plan checkbox 3 (spec §16.3)."
```

---

### Task 13: Plan checkbox 2 (`test_cp_outage.py`, `test_cp_outage_30min.py`) and CI

Routes and credentials during an outage, separately (spec §16.2): a node without a limit keeps serving through a real outage; crafted contact times stand in for 30 minutes on both sides of a 1800 s limit; JWKS refreshes keep going to the identity provider; an identity that expires during the outage does not stop traffic. The real 30-minute run is a nightly workflow; it needs C3a's policy endpoint and runs green for the first time in Task 15. The integration requirements get a hash-pinned lock (review A5).

**Files:**
- Create: `tests/integration/test_cp_outage.py`, `tests/integration/test_cp_outage_30min.py`, `tests/integration/requirements.lock` (generated), `.github/workflows/nightly.yml`
- Modify: `.github/workflows/control-plane.yml`, `.github/workflows/rust.yml`, `.github/workflows/package.yml`

**Interfaces:**
- Consumes: Task 12's harness and `managed_cache`; `jwks_server.{JwksServer, SigningKey, ISSUER, AUDIENCE}`; `pgcluster.postgres_17`; C3a's `GET/PUT /deployment-sets/{id}/policy` (30-minute file only).
- Produces: the environment variable `ZAAF_E2E_TIMELINE` (path of the JSON timeline the 30-minute test writes; default `outage-timeline.json`); the workflow `nightly` with job `outage-30min` and artifact `nightly-outage-timeline`.

- [ ] **Step 1: Write the tests**

Create `tests/integration/test_cp_outage.py`:

```python
"""C3 plan checkbox 2 (spec §16.2): a control-plane outage, routes and credentials separately. A
node with no staleness limit keeps serving; a node whose revision has a limit turns stale exactly
when the limit passes after its last control-plane message (crafted cache timestamps stand in for
a 30-minute wait; the real-time run is `test_cp_outage_30min.py`, nightly). JWKS freshness and
the node identity keep their own rules."""

from __future__ import annotations

import copy
import datetime as dt
import json
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

import managed_cache
from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from fake_control_plane import pb
from jwks_server import AUDIENCE, ISSUER, JwksServer, SigningKey
from pgcluster import PgServer, postgres_17
from managed_cache import Plane, accepts, apply, nodes, plane, served_and_cached
from pki import TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure", "nodes", "plane"]  # fixtures

ACK, NACK = pb.APPLY_STATUS_ACK, pb.APPLY_STATUS_NACK
LIMIT = 1800
HOST = {"host": "api.localhost"}


def get(port: int, path: str = "/api/x", token: str | None = None) -> httpx.Response:
    headers = dict(HOST)
    if token:
        headers["authorization"] = f"Bearer {token}"
    return httpx.get(f"http://127.0.0.1:{port}{path}", headers=headers, timeout=5)


def static_doc(node: ManagedNode, port: int, echo: Any) -> bytes:
    return json.dumps(document(port, node.socket, [backend("echo-a", echo("echo-a").address)])).encode()


def jwt_doc(node: ManagedNode, port: int, echo: Any, jwks: JwksServer) -> bytes:
    """`/api` behind a JWT policy (refresh 1 s, keys usable for 3 s), `/static` without one."""
    doc = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
    doc["spec"]["policies"] = [{
        "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": ISSUER, "audience": AUDIENCE,
        "jwks_url": jwks.url, "refresh_seconds": 1, "max_stale_seconds": 3, "clock_skew_seconds": 5,
    }]
    doc["spec"]["routes"][0]["policy_ids"] = ["jwt"]
    static = copy.deepcopy(doc["spec"]["routes"][0])
    static.update(id="static", policy_ids=[])
    static["matches"][0]["path"]["value"] = "/static"
    doc["spec"]["routes"].append(static)
    return json.dumps(doc).encode()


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
def signing_key() -> SigningKey:
    return SigningKey("k1")


@pytest.fixture
def jwks(ca: TestCa, signing_key: SigningKey) -> Iterator[JwksServer]:
    issued = ca.issue("jwks", ["localhost"])
    server = JwksServer(issued.cert_file, issued.key_file, [signing_key])
    yield server
    server.stop()


# ---- Routes ------------------------------------------------------------------------------------


def test_without_a_limit_the_node_keeps_serving_through_an_outage(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    set_id = cp.create_set("outage")
    cp.register("edge-1", set_id)
    node = ManagedNode(ca, "edge-1", cp.port)
    try:
        port = free_port()
        cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
        wait_for(lambda: node.ready()[0] == 200, 30, "ready")
        cp.halt()
        wait_for(lambda: "gatewayd_managed_connected 0" in node.metrics(), 60, "disconnected")
        for _ in range(5):
            assert get(port).status_code == 200
            assert node.ready()[0] == 200
            time.sleep(1)
        staleness = node.managed()["staleness"]
        assert (staleness["max_stale_seconds"], staleness["stale"], staleness["stale_at_ms"]) == (0, False, None)
    finally:
        node.stop()


def test_a_limit_counts_from_the_last_contact_across_a_restart(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, static_doc(node, port, echo), max_stale_seconds=LIMIT)
    assert managed_cache.read(node.cache_dir / managed_cache.SNAPSHOT)["max_stale_seconds"] == LIMIT
    node.stop()
    plane.down()
    managed_cache.set_contact(node.cache_dir, LIMIT - 10)
    node.start()
    wait_for(lambda: node.ready()[0] == 200, 20, "ready from the cache")
    assert get(port).status_code == 200
    started = time.monotonic()
    wait_for(lambda: get(port).status_code == 503, 20, "503 config_stale")
    assert 6 <= time.monotonic() - started <= 15
    stale = get(port)
    assert stale.json()["code"] == "config_stale" and stale.json()["request_id"]
    assert node.ready() == (503, {"ready": False, "reasons": ["snapshot_stale"]})
    # The monitor thread logs the transition on its next 1 s tick.
    wait_for(lambda: node.events("config_stale"), 3, "the config_stale event")
    assert node.events("config_stale")[-1]["max_stale_seconds"] == LIMIT
    assert "gatewayd_managed_stale 1" in node.metrics()
    fake = plane.up()
    wait_for(lambda: node.ready()[0] == 200, 70, "fresh within the reconnect backoff bound")
    assert get(port).status_code == 200
    wait_for(lambda: node.events("config_fresh"), 3, "the config_fresh event")
    assert fake.hello().active_revision.generation == 3


def test_a_cache_past_its_limit_does_not_serve_but_still_fences(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    node = ManagedNode(ca, "edge-1", plane.port)
    nodes.append(node)
    port = free_port()
    data = static_doc(node, port, echo)
    served_and_cached(node, plane, data, generation=5, max_stale_seconds=LIMIT)
    node.stop()
    plane.down()
    managed_cache.set_contact(node.cache_dir, LIMIT + 1)
    node.start()
    wait_for(lambda: node.managed().get("cache", {}).get("last_load"), 10, "the cache load")
    load = node.managed()["cache"]["last_load"]
    assert (load["result"], load["reason"]) == ("intact", "stale")
    time.sleep(4)
    assert not accepts(port)
    fake = plane.up()
    fake.hello()
    result = apply(fake, data, 4, max_stale_seconds=LIMIT)
    assert (result.status, result.errors[0].code) == (NACK, "GENERATION_STALE")


# ---- Credentials -------------------------------------------------------------------------------


def jwt_node(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer
) -> tuple[ManagedNode, int]:
    node = ManagedNode(ca, "edge-1", plane.port, env={"SSL_CERT_FILE": str(ca.ca_file)})
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, jwt_doc(node, port, echo, jwks))
    return node, port


def test_jwks_keeps_refreshing_from_the_idp_while_the_control_plane_is_down(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer, signing_key: SigningKey
) -> None:
    node, port = jwt_node(ca, plane, nodes, echo, jwks)
    token = signing_key.token()
    wait_for(lambda: get(port, token=token).status_code == 200, 10, "the first JWKS fetch")
    plane.down()
    fetches = jwks.fetches
    time.sleep(6)  # twice the 3 s limit
    assert get(port, token=token).status_code == 200
    assert jwks.fetches > fetches


def test_a_jwks_outage_fails_jwt_routes_closed_while_static_routes_serve(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer, signing_key: SigningKey
) -> None:
    node, port = jwt_node(ca, plane, nodes, echo, jwks)
    token = signing_key.token()
    wait_for(lambda: get(port, token=token).status_code == 200, 10, "the first JWKS fetch")
    jwks.stop()
    wait_for(lambda: get(port, token=token).status_code == 503, 10, "jwks_unavailable")
    assert get(port, token=token).json()["code"] == "jwks_unavailable"
    assert get(port, "/static/x").status_code == 200
    assert node.ready()[0] == 200


def test_both_outages_at_once_keep_their_own_rules(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any, jwks: JwksServer, signing_key: SigningKey
) -> None:
    node, port = jwt_node(ca, plane, nodes, echo, jwks)
    token = signing_key.token()
    wait_for(lambda: get(port, token=token).status_code == 200, 10, "the first JWKS fetch")
    plane.down()
    jwks.stop()
    wait_for(lambda: get(port, token=token).status_code == 503, 10, "jwks_unavailable")
    assert get(port, "/static/x").status_code == 200
    assert node.managed()["staleness"]["stale"] is False


def test_an_identity_expiring_during_the_outage_does_not_stop_traffic(
    ca: TestCa, plane: Plane, nodes: list[ManagedNode], echo: Any
) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    short = ca.issue_client("short", ["zaaf://node/edge-1"], not_before=now - dt.timedelta(minutes=1), not_after=now + dt.timedelta(seconds=20))
    node = ManagedNode(ca, "edge-1", plane.port, issued=short)
    nodes.append(node)
    port = free_port()
    served_and_cached(node, plane, static_doc(node, port, echo))
    plane.down()
    time.sleep(22)
    assert get(port).status_code == 200
    node.install(ca.issue_client("renewed", ["zaaf://node/edge-1"]))
    fake = plane.up()
    node.signal(signal.SIGHUP)
    assert fake.hello(timeout=30).node_id == "edge-1"
    wait_for(lambda: node.managed()["control_plane"]["connected"], 30, "reconnected")
    assert get(port).status_code == 200
```

Create `tests/integration/test_cp_outage_30min.py`:

```python
"""C3 nightly (spec §16.2, NFR-13 C3 part): a real 30-minute control-plane outage. Node A (no
limit, a JWT route whose JWKS server stays up) and node B (limit 1800 s) each serve a set of the
real control plane; the distributor and the Admin API stop for 30 min 30 s while every route is
sampled every 5 s. A: no gateway error and ready throughout, the JWT route keeps working. B: no
error until 1790 s after its last contact, 503 `config_stale` from 1800 s + 15 s at the latest.
After the restart both converge. The raw timeline is written to `ZAAF_E2E_TIMELINE` (an artifact).

Runs only in `.github/workflows/nightly.yml` (and by hand): it takes 35 minutes."""

from __future__ import annotations

import copy
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, wait_for
from jwks_server import AUDIENCE, ISSUER, JwksServer, SigningKey
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]

OUTAGE_SECONDS = 30 * 60 + 30
SAMPLE_SECONDS = 5
LIMIT = 1800


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


def sample(port: int, path: str, token: str | None = None) -> int:
    headers = {"host": "api.localhost"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    try:
        return httpx.get(f"http://127.0.0.1:{port}{path}", headers=headers, timeout=4).status_code
    except httpx.HTTPError:
        return 0


def test_a_thirty_minute_outage(cp: ControlPlane, ca: TestCa, echo: Any) -> None:
    key = SigningKey("k1")
    issued = ca.issue("jwks", ["localhost"])
    jwks = JwksServer(issued.cert_file, issued.key_file, [key])
    set_a, set_b = cp.create_set("outage-a"), cp.create_set("outage-b")
    # C3a's set policy (spec §7.1): both fields are required; the limit is stored on the next revision.
    policy = cp.call("GET", f"/deployment-sets/{set_b}/policy").json()
    updated = cp.call(
        "PUT", f"/deployment-sets/{set_b}/policy",
        json={"canary_soak_seconds": policy["canary_soak_seconds"], "max_stale_seconds": LIMIT},
        headers={"If-Match": f'"{policy["version"]}"'},
    )
    assert updated.status_code == 200, updated.text
    cp.register("edge-a", set_a)
    cp.register("edge-b", set_b)
    a = ManagedNode(ca, "edge-a", cp.port, env={"SSL_CERT_FILE": str(ca.ca_file)})
    b = ManagedNode(ca, "edge-b", cp.port)
    timeline: list[dict[str, Any]] = []
    try:
        port_a, port_b = free_port(), free_port()
        doc_a = document(port_a, a.socket, [backend("echo-a", echo("echo-a").address)])
        doc_a["spec"]["policies"] = [{
            "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": ISSUER, "audience": AUDIENCE,
            "jwks_url": jwks.url, "refresh_seconds": 60, "max_stale_seconds": 300, "clock_skew_seconds": 5,
        }]
        jwt_route = copy.deepcopy(doc_a["spec"]["routes"][0])
        jwt_route.update(id="jwt", policy_ids=["jwt"])
        jwt_route["matches"][0]["path"]["value"] = "/secure"
        doc_a["spec"]["routes"].append(jwt_route)
        cp.publish(set_a, doc_a)
        cp.publish(set_b, document(port_b, b.socket, [backend("echo-b", echo("echo-b").address)]))
        wait_for(lambda: a.ready()[0] == 200 and b.ready()[0] == 200, 60, "both nodes ready")
        assert b.managed()["staleness"]["max_stale_seconds"] == LIMIT
        token = key.token(exp=int(time.time()) + OUTAGE_SECONDS + 600)
        contact_b = b.managed()["staleness"]["last_contact_at_ms"] / 1000
        cp.halt()
        down_at = time.time()
        while time.time() - down_at < OUTAGE_SECONDS:
            now = time.time()
            timeline.append({
                "t": round(now - down_at, 1),
                "a_static": sample(port_a, "/api/x"),
                "a_jwt": sample(port_a, "/secure/x", token),
                "a_ready": a.ready()[0],
                "b_static": sample(port_b, "/api/x"),
                "b_ready": b.ready()[0],
                "b_since_contact": round(now - contact_b, 1),
            })
            time.sleep(max(0.0, SAMPLE_SECONDS - (time.time() - now)))
        cp.start_api()
        cp.start_distributor()
        wait_for(lambda: a.managed()["control_plane"]["connected"] and b.ready()[0] == 200, 180, "both reconnected")
        timeline.append({"t": round(time.time() - down_at, 1), "event": "converged"})
    finally:
        out = Path(os.environ.get("ZAAF_E2E_TIMELINE", "outage-timeline.json"))
        out.write_text(json.dumps({"events_a": a.lines(), "events_b": b.lines(), "samples": timeline}))
        a.stop()
        b.stop()
        jwks.stop()
    samples = [s for s in timeline if "a_static" in s]
    assert all(s["a_static"] == 200 and s["a_jwt"] == 200 and s["a_ready"] == 200 for s in samples)
    before = [s for s in samples if s["b_since_contact"] < LIMIT - 10]
    after = [s for s in samples if s["b_since_contact"] >= LIMIT + 15]
    assert before and all(s["b_static"] == 200 and s["b_ready"] == 200 for s in before)
    assert after and all(s["b_static"] == 503 and s["b_ready"] == 503 for s in after)
```

- [ ] **Step 2: Run the outage tests**

```bash
.venv-c3/bin/python -m pytest -q tests/integration/test_cp_outage.py
uvx ruff check --select F,E9 tests/integration/test_cp_outage.py tests/integration/test_cp_outage_30min.py
```

Expected: `7 passed` (about 75 s), then `All checks passed!`. Do not run `test_cp_outage_30min.py` yet: before C3a it fails at the policy call with 404.

- [ ] **Step 3: Hash-pin the integration requirements**

```bash
uv pip compile tests/integration/requirements.txt --universal --python-version 3.12 --generate-hashes \
  --exclude-newer 2026-11-30 --output-file tests/integration/requirements.lock
grep -E '^[a-z0-9-]+==' tests/integration/requirements.lock | cut -d' ' -f1
```

Expected pins (21): `anyio==4.16.0`, `certifi==2026.11.20`, `cffi==2.1.1`, `colorama==0.4.6`, `cryptography==50.0.2`, `grpcio==1.85.4`, `h11==0.16.0`, `h2==4.4.1`, `hpack==4.2.0`, `httpcore==1.0.9`, `httpx==0.29.0`, `hyperframe==6.1.0`, `idna==3.20`, `iniconfig==2.3.1`, `packaging==26.4`, `pluggy==1.7.0`, `pycparser==3.12`, `pygments==2.21.0`, `pytest==9.2.0`, `typing-extensions==4.16.0`, `websockets==17.4`. None differs from `python/control-plane/requirements.lock`, so both locks install into one venv. Check that the lock installs with hashes:

```bash
.venv-c3/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
```

Expected: `Requirement already satisfied` lines (or installs), no hash error.

- [ ] **Step 4: CI**

Create `.github/workflows/nightly.yml`:

```yaml
name: nightly

# The real-time part of C3's outage proof (spec §16.2, NFR-13): a 30-minute control-plane outage
# against a real gatewayd --managed, Admin API and distributor. Too long for every pull request; it
# runs once a day and by hand, and uploads the raw timeline as its evidence. A pull request that
# changes this workflow or the test runs it too: GitHub offers workflow_dispatch only for workflows
# already on the default branch, so this is how the first green run happens before the merge.
on:
  schedule:
    - cron: "0 2 * * *"
  workflow_dispatch:
  pull_request:
    paths:
      - ".github/workflows/nightly.yml"
      - "tests/integration/test_cp_outage_30min.py"

concurrency:
  group: nightly-${{ github.ref }}
  cancel-in-progress: false

permissions:
  contents: read

env:
  RUST_TOOLCHAIN: "1.99.1"
  OPENSSL_NO_VENDOR: "1"
  CARGO_TERM_COLOR: always

jobs:
  outage-30min:
    name: 30-minute control-plane outage (Linux amd64, PostgreSQL 17)
    runs-on: ubuntu-24.04
    timeout-minutes: 45
    services:
      postgres:
        # Same image as control-plane.yml: postgres:17 (17.12), digest of the multi-arch index.
        image: postgres:17@sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9
        env:
          POSTGRES_PASSWORD: CI_DB_PASSWORD
        ports:
          - 5432:5432
        options: >-
          --health-cmd "pg_isready -U postgres"
          --health-interval 2s
          --health-timeout 5s
          --health-retries 30
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Install native build dependencies
        run: |
          sudo apt-get update
          sudo apt-get install --no-install-recommends -y build-essential cmake libssl-dev pkg-config python3-venv
      - name: Install Rust
        run: |
          rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal
          rustc "+$RUST_TOOLCHAIN" -Vv
      # The same key as control-plane.yml: a scheduled run on main restores the release build that
      # control-plane.yml cached on main, so the 45 minutes go to the test, not to a cold build.
      - name: Cache cargo registry and target
        uses: actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9 # v6.1.0
        with:
          path: |
            ~/.cargo/registry/index/
            ~/.cargo/registry/cache/
            ~/.cargo/git/db/
            target/
          key: control-plane-cargo-${{ runner.os }}-${{ runner.arch }}-${{ env.RUST_TOOLCHAIN }}-${{ hashFiles('Cargo.lock', 'rust-toolchain.toml') }}
          restore-keys: |
            control-plane-cargo-${{ runner.os }}-${{ runner.arch }}-${{ env.RUST_TOOLCHAIN }}-
      - name: Build gatewayd
        run: cargo "+$RUST_TOOLCHAIN" build --release --locked -p gatewayd
      - name: Install the control plane and the test dependencies (hash-checked)
        working-directory: python/control-plane
        run: |
          python3 -m venv .venv
          .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r requirements.lock
          .venv/bin/python -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e .
          .venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r ../../tests/integration/requirements.lock
      - name: 30-minute control-plane outage
        env:
          GATEWAY_CONTROL_TEST_DSN: "host=127.0.0.1 port=5432 user=postgres password=CI_DB_PASSWORD dbname=postgres"
          GATEWAYD_BIN: ${{ github.workspace }}/target/release/gatewayd
          # A failed test copies its node, Admin API and distributor logs here (control_plane.py).
          ZAAF_E2E_LOGS: ${{ runner.temp }}/e2e-logs
          ZAAF_E2E_TIMELINE: ${{ runner.temp }}/e2e-logs/outage-timeline.json
        run: |
          mkdir -p "$ZAAF_E2E_LOGS"
          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_cp_outage_30min.py
      - name: Upload the timeline and logs
        if: always()
        uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
        with:
          name: nightly-outage-timeline
          path: ${{ runner.temp }}/e2e-logs/
          if-no-files-found: warn
          retention-days: 30
```

Patch for `.github/workflows/control-plane.yml` (apply with `git apply`):

```diff
diff --git a/.github/workflows/control-plane.yml b/.github/workflows/control-plane.yml
--- a/.github/workflows/control-plane.yml
+++ b/.github/workflows/control-plane.yml
@@ -15,6 +15,7 @@ on:
       - "contracts/config/**"
       - "examples/standalone/**"
       - "tests/integration/**"
+      - "deploy/vm/**"
       - ".github/workflows/control-plane.yml"
   pull_request:
     paths:
@@ -29,6 +30,7 @@ on:
       - "contracts/config/**"
       - "examples/standalone/**"
       - "tests/integration/**"
+      - "deploy/vm/**"
       - ".github/workflows/control-plane.yml"
   workflow_dispatch:
 
@@ -114,15 +116,16 @@ jobs:
           GATEWAY_CONTROL_TEST_DSN: "host=127.0.0.1 port=5432 user=postgres password=CI_DB_PASSWORD dbname=postgres"
           ZAAF_GATEWAYD: ${{ github.workspace }}/target/release/gatewayd
         run: .venv/bin/python -m pytest -q
-      - name: End-to-end distribution tests (real gatewayd --managed, Admin API, distributor)
+      - name: End-to-end managed-mode tests (real gatewayd --managed, Admin API, distributor)
         env:
           GATEWAY_CONTROL_TEST_DSN: "host=127.0.0.1 port=5432 user=postgres password=CI_DB_PASSWORD dbname=postgres"
           GATEWAYD_BIN: ${{ github.workspace }}/target/release/gatewayd
           # A failed test copies its node, Admin API and distributor logs here (control_plane.py).
           ZAAF_E2E_LOGS: ${{ runner.temp }}/e2e-logs
         run: |
-          python/control-plane/.venv/bin/python -m pip install --disable-pip-version-check -r tests/integration/requirements.txt
-          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
+          python/control-plane/.venv/bin/python -m pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
+          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
+            tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py
       - name: Upload end-to-end logs
         if: failure()
         uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
```

Patch for `.github/workflows/rust.yml` (apply with `git apply`):

```diff
diff --git a/.github/workflows/rust.yml b/.github/workflows/rust.yml
--- a/.github/workflows/rust.yml
+++ b/.github/workflows/rust.yml
@@ -95,8 +95,11 @@ jobs:
       - name: End-to-end proxy tests
         run: |
           python3 -m venv .venv-e2e
-          .venv-e2e/bin/pip install -r tests/integration/requirements.txt
+          .venv-e2e/bin/pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
           ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo "+$RUST_TOOLCHAIN" test --locked -p gateway-distribution --test interop -- --ignored
-          # The two distribution files need PostgreSQL and run in control-plane.yml.
+          # The managed-mode files need PostgreSQL or the control plane and run in control-plane.yml;
+          # the 30-minute outage runs in nightly.yml.
           .venv-e2e/bin/python -m pytest tests/integration -q \
-            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
+            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py \
+            --ignore=tests/integration/test_cp_outage.py --ignore=tests/integration/test_cp_outage_30min.py \
+            --ignore=tests/integration/test_secret_bootstrap.py
```

Patch for `.github/workflows/package.yml` (apply with `git apply`):

```diff
diff --git a/.github/workflows/package.yml b/.github/workflows/package.yml
--- a/.github/workflows/package.yml
+++ b/.github/workflows/package.yml
@@ -108,10 +108,13 @@ jobs:
       - name: End-to-end proxy tests
         run: |
           python3 -m venv .venv-e2e
-          .venv-e2e/bin/pip install -r tests/integration/requirements.txt
-          # The two distribution files need PostgreSQL and run in control-plane.yml.
+          .venv-e2e/bin/pip install --disable-pip-version-check --require-hashes --only-binary=:all: -r tests/integration/requirements.lock
+          # The managed-mode files need PostgreSQL or the control plane and run in control-plane.yml;
+          # the 30-minute outage runs in nightly.yml.
           .venv-e2e/bin/python -m pytest tests/integration -q \
-            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
+            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py \
+            --ignore=tests/integration/test_cp_outage.py --ignore=tests/integration/test_cp_outage_30min.py \
+            --ignore=tests/integration/test_secret_bootstrap.py
       - name: Short soak
         id: soak
         env:
```

Validate the YAML: `uvx --from pyyaml python -c "import yaml,sys; [yaml.safe_load(open(f)) for f in sys.argv[1:]]" .github/workflows/{nightly,control-plane,rust,package}.yml` (no output).

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_cp_outage.py tests/integration/test_cp_outage_30min.py tests/integration/requirements.lock \
  .github/workflows/nightly.yml .github/workflows/control-plane.yml .github/workflows/rust.yml .github/workflows/package.yml
git commit -m "test(e2e): control-plane outage, routes and credentials; nightly 30-minute run; hashed test deps" \
  -m "C3 plan checkbox 2 (spec §16.2); closes C2 review A5."
```

---

### Task 14: Managed systemd unit, runbook and documentation

`deploy/vm/gatewayd-managed.service` (shipped in the tarball), `docs/runbooks/managed.md` with the 15 sections of spec §18, and the §19 wording changes that belong to C3b: OPERATIONS §Managed mode and Known limitations, TD §8/§11/§22, IMPLEMENTATION_PLAN C3 checkbox 3, E2 and U4, PROJECT_STRUCTURE, DOCUMENTATION_CHANGELOG and README. (TD §10, the C3 `Files` line, E9 and `python/control-plane/README.md` are C3a's.)

**Files:**
- Create: `deploy/vm/gatewayd-managed.service`, `docs/runbooks/managed.md`
- Modify: `deploy/package.sh`, `docs/OPERATIONS.md`, `docs/TECHNICAL_DESIGN.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/PROJECT_STRUCTURE.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `README.md`

**Interfaces:**
- Consumes: every name above; C3a's endpoints as listed in "Interface expected from C3a".
- Produces: the anchor `docs/OPERATIONS.md#managed-mode-c2` (unchanged), `docs/runbooks/managed.md` sections 1–15.

- [ ] **Step 1: Write the unit, the runbook and the wording changes**

Create `deploy/vm/gatewayd-managed.service`:

```ini
# ZAAF Gracia gateway in managed mode: systemd unit for a node that takes its configuration
# from the control plane (docs/runbooks/managed.md). Install it in place of gatewayd.service,
# never next to it: both use the same admin socket and state directory.
[Unit]
Description=ZAAF Gracia API gateway (managed node)
Documentation=https://github.com/rifqifitriady/ZAAFGracia/blob/main/docs/runbooks/managed.md
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
NotifyAccess=main
User=gateway
Group=gateway
# Validates the bootstrap, loads the identity and checks the cache directory, with no network
# access and without creating anything (exit 1: invalid, exit 3: unreadable).
ExecStartPre=/opt/zaaf-gracia/current/gatewayd check --managed /etc/gateway/bootstrap.json
ExecStart=/opt/zaaf-gracia/current/gatewayd serve --managed /etc/gateway/bootstrap.json
# A managed node refuses `gatewayd reload` (MANAGED_MODE). SIGHUP re-reads the node identity,
# reconnects at once, and retries the disk cache while nothing serves.
ExecReload=/bin/kill -HUP $MAINPID
KillSignal=SIGTERM
# READY=1 is sent once the admin socket is up, before any snapshot: "started" means the process
# is up. Traffic readiness is GET /health/ready (admin socket, or health.address).
TimeoutStartSec=60
# SIGTERM: Pingora waits its 55 s grace period, then up to 5 s to stop; 15 s margin.
TimeoutStopSec=75
Restart=on-failure
RestartSec=2
# Exit 1 (invalid bootstrap or identity, CACHE_DIRECTORY_INVALID) and 2 (usage) do not fix
# themselves on restart.
RestartPreventExitStatus=1 2
# /run/gateway holds the admin socket (/run/gateway/admin.sock).
RuntimeDirectory=gateway
RuntimeDirectoryMode=0750
# /var/lib/gateway holds the disk cache: gatewayd creates /var/lib/gateway/managed with mode 0700
# (bootstrap cache.directory, the default). Its snapshot.v1 and contact.v1 are mode 0600.
StateDirectory=gateway
StateDirectoryMode=0750
LimitNOFILE=65536
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
# Listener ports >= 1024 need no capability. For 80/443 see docs/runbooks/vm.md.
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
```

Patch for `deploy/package.sh` (apply with `git apply`):

```diff
diff --git a/deploy/package.sh b/deploy/package.sh
--- a/deploy/package.sh
+++ b/deploy/package.sh
@@ -25,7 +25,7 @@ mkdir -p "$dir/bin" "$dir/deploy/vm" "$dir/examples" "$dir/docs"
 
 install -m 0755 "$binary" "$dir/bin/gatewayd"
 install -m 0755 "$repo/deploy/vm/install.sh" "$repo/deploy/vm/uninstall.sh" "$dir/deploy/vm/"
-install -m 0644 "$repo/deploy/vm/gatewayd.service" "$dir/deploy/vm/"
+install -m 0644 "$repo/deploy/vm/gatewayd.service" "$repo/deploy/vm/gatewayd-managed.service" "$dir/deploy/vm/"
 cp -R "$repo/examples/standalone" "$dir/examples/standalone"
 cp -R "$repo/docs/runbooks" "$dir/docs/runbooks"
 [[ -d "$repo/plugins/lua/add-header" ]] || { echo "missing plugins/lua/add-header (V5)" >&2; exit 2; }
```

Create `docs/runbooks/managed.md`:

````markdown
# Runbook: operate managed nodes

A managed node runs `gatewayd serve --managed BOOTSTRAP` and takes its routes and listeners from the control plane. This runbook covers installing such a node, rollouts and rollback, control-plane outages, restarts without the control plane, certificates, moving and fencing nodes, the disk cache and health checks. The reference for every field is [docs/OPERATIONS.md, Managed mode](../OPERATIONS.md#managed-mode-c2); the Admin API is described in [python/control-plane/README.md](../../python/control-plane/README.md).

## 1. Scope and prerequisites

- **Control plane.** The Admin API (`gateway-control serve`) and the distributor (`gateway-control distributor`) of the same release, on PostgreSQL 17, with the schema at the latest migration (`gateway-control migrate --check` exits 0).
- **Two CAs.** One CA issues node certificates (the distributor's `client_ca_file`), another issues the distributor's server certificate (each node's `identity.ca_file`). A node certificate must never be usable as a server certificate for the distributor, and the reverse; separate CAs guarantee that while the code does not check extended key usage (review I3, deferred to E9).
- **Node certificates of at most 30 days**, with exactly one URI SAN `zaaf://node/<node-id>` (`^[a-z0-9][a-z0-9-]{0,62}$`). There is no revocation list: deleting a registration closes the node's stream, and a stolen certificate works until it expires.
- **Roles.** Registering a node needs a global admin; marking canaries, the set policy, rollback, forced promotion and `immediate` publishes need an admin of the set; publish and halt need a publisher; every read needs a viewer.
- The examples below use:

  ```bash
  API=https://control.example.internal/api/v1   # the Admin API
  TOKEN=...                                     # an OIDC access token with the right role
  SET=...                                       # a deployment set id
  auth=(-H "Authorization: Bearer $TOKEN")
  ```

## 2. Install a managed node

1. Install the release as for a standalone VM ([vm.md](vm.md), steps 1–3) with `install.sh --no-start`, then replace the unit and stop the standalone service for good:

   ```bash
   sudo systemctl disable --now gatewayd.service
   sudo install -m 0644 ./zaaf-gracia-<version>-linux-<arch>/deploy/vm/gatewayd-managed.service /etc/systemd/system/
   sudo systemctl daemon-reload
   ```

   `gatewayd-managed.service` runs `ExecStartPre=… check --managed /etc/gateway/bootstrap.json`, `ExecStart=… serve --managed /etc/gateway/bootstrap.json`, `ExecReload=/bin/kill -HUP $MAINPID` and `StateDirectory=gateway`. Never run both units on one host: they share the admin socket and the state directory.

2. Install the identity (owner `root:gateway`):

   ```bash
   sudo install -m 0644 -o root -g gateway node.crt /etc/gateway/node.crt
   sudo install -m 0640 -o root -g gateway node.key /etc/gateway/node.key
   sudo install -m 0644 -o root -g gateway control-plane-ca.pem /etc/gateway/control-plane-ca.pem
   ```

   The key must give other users no access (`mode & 0o007 == 0`); the certificate, the CA file and the bootstrap file must not be writable by group or others (`mode & 0o022 == 0`). Otherwise the node exits 1 with `IDENTITY_INVALID` or `BOOTSTRAP_INVALID`.

3. Mount the listener and upstream TLS files **inside an allowed root**, for example `/etc/gateway/tls` (directory 0750 `root:gateway`, keys 0640, certificates 0644). The node never receives these files from the control plane: the published document only names their paths.

4. Write `/etc/gateway/bootstrap.json` (0640 `root:gateway`):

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
     "telemetry": { "metrics_address": "127.0.0.1:9090" },
     "cache": { "directory": "/var/lib/gateway/managed", "startup_wait_seconds": 15 },
     "files": { "allowed_roots": ["/etc/gateway/tls", "/opt/zaaf-gracia/current/plugins"] },
     "health": { "address": "10.0.0.5:8080" }
   }
   ```

   - `cache.enabled` (default `true`), `cache.directory` (default `/var/lib/gateway/managed`) and `cache.startup_wait_seconds` (0–120, default 15) control the disk cache (section 8). `systemd` creates `/var/lib/gateway`; the node creates `managed/` inside it with mode 0700. A cache directory owned by another user, or with any group or world bit, stops the start with exit 1 `CACHE_DIRECTORY_INVALID`.
   - `files.allowed_roots` (1–16 existing directories; default: the bootstrap file's directory) confines every certificate, key, CA and `plugin_root` path a published document may name. The identity files, the bootstrap file and the cache directory are refused even inside a root. A path outside is NACKed `PATH_NOT_ALLOWED` with its JSON pointer.
   - `health.address` is optional: a plain-HTTP readiness endpoint for a load balancer (section 13). An address that cannot be bound stops the start with exit 3 `HEALTH_ENDPOINT_UNAVAILABLE`.

5. Check and start:

   ```bash
   sudo -u gateway /opt/zaaf-gracia/current/gatewayd check --managed /etc/gateway/bootstrap.json --output json
   sudo systemctl enable --now gatewayd-managed.service
   journalctl -u gatewayd-managed -n 20 | grep -E '"event":"(managed_started|health_listening|managed_connected)"'
   ```

   `check --managed` reads the bootstrap and identity and checks the cache directory without network access and without creating anything. Until the node is registered (section 3) it logs `managed_disconnected` with `PERMISSION_DENIED node_not_registered` and retries.

## 3. Register and mark canaries

```bash
# Global admin: register the node to its set; canary nodes receive each publish first.
curl -sS "${auth[@]}" -X POST "$API/node-identities" \
  -H 'Content-Type: application/json' \
  -d '{"node_id": "edge-1", "set_id": "'"$SET"'", "description": "rack 1", "canary": true}'

# Set admin: change the canary flag later (it applies from the next rollout on). PUT also
# replaces the description: send the current one.
curl -sS "${auth[@]}" -X PUT "$API/node-identities/edge-1" \
  -H 'Content-Type: application/json' -d '{"set_id": "'"$SET"'", "description": "rack 1", "canary": false}'

curl -sS "${auth[@]}" "$API/node-identities?set_id=$SET"
curl -sS "${auth[@]}" "$API/node-identities/edge-1"
```

Choose one canary node per failure domain (rack, zone), each carrying representative traffic. A set with no canary node rolls out every publish to every node at once.

## 4. Publish and watch a rollout

The set policy holds the soak time (0–86,400 s, default 300) and the optional staleness limit (`null`, or 1800–31,536,000 s). Both are copied at the next publish or rollback.

```bash
etag=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/policy" | jq -r .version)
curl -sS "${auth[@]}" -X PUT "$API/deployment-sets/$SET/policy" -H "If-Match: \"$etag\"" \
  -H 'Content-Type: application/json' -d '{"canary_soak_seconds": 600, "max_stale_seconds": 7200}'
```

Publish as in C1; the 201 body now carries the rollout:

```bash
generation=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET" | jq -r .generation)
draft=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/draft" | jq -r .version)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"draft_version": '"$draft"'}' | jq .rollout
```

Watch it:

```bash
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts?limit=10"
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT" | jq '{state, gate_since, promote_after, cohort, counts}'
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/nodes" | jq '{rollout, summary}'
```

Automatic promotion waits until every cohort node is connected, has ACKed the target and has stayed so for the soak time; a disconnect, a NACK or a fence restarts the soak. Promotion follows at most 5 s after the soak ends, and every node receives the target within seconds. During the soak, watch the canary nodes' traffic (5xx share, latency): an ACK only proves the node accepted the configuration.

Stop an automatic promotion during the soak (publisher):

```bash
version=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT" | jq -r .version)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/halt" -H "If-Match: \"$version\""
```

Emergency publish to every node at once, skipping the canary (admin only, audited):

```bash
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"draft_version": '"$draft"', "rollout": {"mode": "immediate"}}'
```

## 5. Handle a halted or blocked rollout

- **`halted`**: a cohort node NACKed the target permanently, a cohort node is `incompatible`, or someone halted it. `halt_reason` lists `{node_id, code, pointer}`; the node's `last_result.errors` in `/nodes` has the messages. Nothing is reverted: cohort nodes that ACKed keep the target, the others keep the baseline. Then either fix the draft and publish again (the new rollout supersedes the halted one), roll back (section 6), or, when the NACK was specific to that node, force the promotion (admin):

  ```bash
  version=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT" | jq -r .version)
  curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/promote" -H "If-Match: \"$version\""
  ```

  A halt whose node shows the target as its active revision with an `INTERNAL` NACK is a panic after the new configuration was published (review A21): check the node's journal for `managed_apply_panic`, then force-promote or roll back.
- **`blocked`**: a cohort node NACKed `RESTART_REQUIRED` (a listener change). Restart the cohort nodes one at a time **with the control plane up**: each binds the new listeners and ACKs, and the rollout returns to `canary`. After promotion the other nodes NACK `RESTART_REQUIRED` in turn; restart them one at a time.

## 6. Roll back

Rollback republishes the content of an earlier generation as a new generation, to every node at once (no canary):

```bash
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/revisions" | jq '.items[] | {generation, kind, rollback_of, created_at}'
generation=$(curl -sS "${auth[@]}" "$API/deployment-sets/$SET" | jq -r .generation)
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"generation": 12}'
# Also reset the draft to that content (send the draft version you reviewed):
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H "If-Match: \"$generation\"" \
  -H 'Content-Type: application/json' -d '{"generation": 12, "reset_draft": true, "draft_version": 31}'
```

The old content is validated again with the `gatewayd` the control plane runs now. A 422 `revision_invalid` lists the errors: choose another generation, or fix the draft and publish. 409 `no_changes` means that content is already current; 412 means someone published meanwhile (read the generation again). The new revision takes the current policy's staleness limit, not the old one's.

## 7. Control-plane outage

- **What keeps working.** Every node keeps serving its active configuration and stays ready. JWT policies keep fetching their JWKS from the identity provider directly, so a control-plane outage alone does not age them; each policy's own `max_stale_seconds` still applies to its JWKS. Listener and upstream certificates are files and keep working until they expire. Publishes, rollouts and rollbacks wait for the control plane.
- **Staleness limit.** Without a limit (the default) a disconnected node serves its configuration indefinitely. A set that sets `max_stale_seconds` (at least 1800) makes its nodes answer 503 `{"code":"config_stale",…}` to every new request, and report not ready with `snapshot_stale`, once that many seconds passed since the last message from the control plane. The next message makes them fresh again. Running streams (WebSocket, gRPC) are not cut. Use a limit for sets whose route removals are security decisions.
- **Alerts** (Prometheus, from each node's `/metrics`):

  ```yaml
  - alert: GatewayManagedDisconnected
    expr: gatewayd_managed_connected == 0
    for: 5m
  - alert: GatewayConfigAgeing
    expr: gatewayd_managed_max_stale_seconds > 0 and gatewayd_managed_last_contact_age_seconds > 0.5 * gatewayd_managed_max_stale_seconds
  - alert: GatewayConfigStale
    expr: gatewayd_managed_stale == 1
  - alert: GatewayListenerCertificateExpiring
    expr: gatewayd_listener_certificate_not_after_seconds - time() < 14 * 86400
  - alert: GatewayNodeIdentityExpiring
    expr: gatewayd_managed_identity_not_after_seconds - time() < 7 * 86400
  ```

  `gatewayd_managed_last_contact_age_seconds` is NaN until the node first hears from the control plane.

## 8. Restart a node during an outage

On start the node loads its disk cache, then waits up to `startup_wait_seconds` (15 s by default) for a snapshot from the control plane. If none arrives, it applies the cached snapshot: `/v1/status` shows `managed.state: "active_from_cache"` and `managed.startup.source: "cache"`, and `gatewayd_managed_serving_from_cache` is 1. When the control plane answers later, the node reconnects, the control plane's resend is acknowledged without a reload, and the state becomes `active`.

- **Mounted files.** The cache holds only the published document. Every listener and upstream TLS file it names must be mounted when the node starts; a missing key file fails the cached apply (`cache_apply_failed` with `TLS_UNAVAILABLE`), and the node binds no listener and stays `no_snapshot`. Restore the files, then `sudo systemctl reload gatewayd-managed` (SIGHUP) to retry the cache.
- **Stale cache.** A cache whose age is already past its revision's limit is not served (`managed.cache.last_load.reason: "stale"`); the node waits for the control plane.
- **Listener changes.** A node that applies its cache first binds the cached listeners. If the control plane then sends a revision with other listeners, it is NACKed `RESTART_REQUIRED`: restart the node again once the control plane is up. The same holds with `startup_wait_seconds: 0`, or when the control plane answers after the wait.

```bash
sudo -u gateway /opt/zaaf-gracia/current/gatewayd status --socket /run/gateway/admin.sock --output json | jq '.managed | {state, startup, cache, staleness}'
```

## 9. Rotate certificates

- **Node identity.** Write the new certificate and key next to the old ones and rename them into place, then `sudo systemctl reload gatewayd-managed` (SIGHUP): the node re-reads them and reconnects at once. Without SIGHUP the node picks them up at its next connection attempt. Traffic is never affected by the identity.
- **Listener certificates.** Replace the files inside the allowed root, then `sudo systemctl restart gatewayd-managed`: listener TLS files are read only when the listeners are bound.
- **Upstream CA files** are read at each apply; replace the file, then publish (or wait for the next publish).
- Expiry: `gatewayd_listener_certificate_not_after_seconds{listener}` and `gatewayd_managed_identity_not_after_seconds` (Unix seconds).

## 10. Move a node to another set

```bash
curl -sS "${auth[@]}" -X DELETE "$API/node-identities/edge-1"
curl -sS "${auth[@]}" -X POST "$API/node-identities" -H 'Content-Type: application/json' \
  -d '{"node_id": "edge-1", "set_id": "'"$NEW_SET"'"}'
sudo systemctl restart gatewayd-managed   # on the node, with the control plane up
```

After the restart the node accepts the new set's snapshot even though its cache belongs to the old set (it logs `source_changed`), and replaces the cache. Until the restart, the running node refuses the new set's snapshots with `SOURCE_CHANGED`. If the new set's first snapshot fails, the node does not fall back to the old set's cache.

## 11. Database restore and fence

Each node remembers the newest revision it accepted, across restarts (the cache's fencing state). After restoring a database backup that lost revisions, the control plane would re-use generation numbers the nodes already saw, and the nodes refuse them (`GENERATION_STALE` or `GENERATION_CONFLICT`). Raise the set's epoch once after the restore:

```bash
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/fence"
```

Nodes accept a higher epoch at any generation, so the restored history is delivered under the new epoch.

## 12. Inspect, clear or recover the cache

- Files: `/var/lib/gateway/managed/snapshot.v1` (the last ACKed snapshot) and `contact.v1` (the last control-plane contact, written at most every 60 s and at clean shutdown). Each starts with a line `zaaf-managed-cache 1 sha256=<hex>` followed by JSON. They contain no private key and no secret value, but they hold the published document: keep the directory 0700 and owned by `gateway`.
- A file that fails a check at startup (permissions, size, checksum, format, another node's id) is renamed `<name>.rejected` and logged `cache_rejected{file, reason}`; the node then behaves as if it had no cache. Look at it, then delete it.
- To clear the cache (for example before re-using a disk image for another node):

  ```bash
  sudo systemctl stop gatewayd-managed
  sudo rm -f /var/lib/gateway/managed/snapshot.v1* /var/lib/gateway/managed/contact.v1*
  sudo systemctl start gatewayd-managed
  ```

  Without a cache the node also forgets its fencing state, and accepts any valid snapshot from its set.
- `cache.enabled: false` turns the cache off entirely: no files, no persisted fencing, and a restart while the control plane is down leaves the node at `no_snapshot`.

## 13. Load balancer and DNS health checks

With `health.address` set, the node answers plain HTTP `GET /health/ready` (200 `{"ready":true,"reasons":[]}`, or 503 with `reasons` from `no_snapshot`, `listeners_not_accepting`, `snapshot_stale`, `shutting_down`) and `GET /health/live` (200). It is bound at startup, so a load balancer sees 503 until the first snapshot serves, during drain, and while the node is stale. Point the load balancer's health check at it:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' http://10.0.0.5:8080/health/ready
```

The endpoint exposes nothing but readiness, uses one thread with a 2 s budget per connection, and has no authentication: bind it to an address only the load balancer's network reaches, or restrict it with a firewall.

## 14. Troubleshooting

| Symptom | Check | Action |
|---|---|---|
| No listener on the traffic port | `managed.state` and `managed.cache.last_load` in `/v1/status`; journal `cache_apply_failed`, `managed_apply` | `waiting_for_snapshot` with no cache: wait for the control plane (or check registration). A failed cached apply: mount the files it names, then SIGHUP. A NACKed first snapshot: read `last_result.errors` in `/nodes`. |
| 503 `config_stale` on every request | `managed.staleness` (`last_contact_at_ms`, `stale_at_ms`); `gatewayd_managed_connected` | Restore connectivity to the distributor; the next message clears it. To serve longer, raise or remove the set's limit and publish once the control plane is back. |
| NACK `PATH_NOT_ALLOWED` | The pointer in `last_result.errors` | Move the file under a root in `files.allowed_roots`, or add the directory to the bootstrap and restart. Never name the identity files or the cache directory. |
| Node `incompatible` in `/nodes` | `missing_capabilities` | Upgrade the node's `gatewayd`; `managed_staleness` is missing on a pre-C3 node when the set has a staleness limit. |
| Rollout stays in `canary` | `/rollouts/{id}` `cohort[]`: `connected`, `on_target`, `last_result` | A disconnected cohort node holds the gate: bring it back, unflag it for future rollouts, or force-promote. |
| Exit 1 `CACHE_DIRECTORY_INVALID` | `ls -ld /var/lib/gateway/managed` | `sudo chown gateway:gateway` and `sudo chmod 0700` it. |
| Exit 3 `HEALTH_ENDPOINT_UNAVAILABLE` | `ss -ltnp` on `health.address` | Free the port or change the address. |

## 15. curl reference

Node-local (on the node):

```bash
curl --unix-socket /run/gateway/admin.sock http://gatewayd/health/ready
curl --unix-socket /run/gateway/admin.sock http://gatewayd/v1/status | jq .managed
curl http://10.0.0.5:8080/health/ready          # health.address
curl http://10.0.0.5:8080/health/live
curl -s http://127.0.0.1:9090/metrics | grep -E '^gatewayd_(managed|listener_certificate)'
```

Admin API (role in brackets):

```bash
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/policy"                                     # viewer
curl -sS "${auth[@]}" -X PUT "$API/deployment-sets/$SET/policy" -H 'If-Match: "3"' \
  -H 'Content-Type: application/json' -d '{"canary_soak_seconds": 300, "max_stale_seconds": null}'  # admin
curl -sS "${auth[@]}" -X POST "$API/node-identities" -H 'Content-Type: application/json' \
  -d '{"node_id": "edge-2", "set_id": "'"$SET"'", "canary": false}'                        # global admin
curl -sS "${auth[@]}" -X PUT "$API/node-identities/edge-2" -H 'Content-Type: application/json' \
  -d '{"set_id": "'"$SET"'", "description": null, "canary": true}'                          # admin
curl -sS "${auth[@]}" "$API/node-identities?set_id=$SET&limit=100"                          # admin
curl -sS "${auth[@]}" -X DELETE "$API/node-identities/edge-2"                               # admin
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/publish" -H 'If-Match: "12"' \
  -H 'Content-Type: application/json' -d '{"draft_version": 31}'                            # publisher
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/revisions"                                 # viewer
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts?limit=50"                         # viewer
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/rollouts/$ROLLOUT"                         # viewer
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/halt" -H 'If-Match: "1"'     # publisher
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollouts/$ROLLOUT/promote" -H 'If-Match: "2"'  # admin
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/rollback" -H 'If-Match: "13"' \
  -H 'Content-Type: application/json' -d '{"generation": 12}'                              # publisher
curl -sS "${auth[@]}" "$API/deployment-sets/$SET/nodes"                                     # viewer
curl -sS "${auth[@]}" -X POST "$API/deployment-sets/$SET/fence"                             # admin
```
````

Patch for `docs/OPERATIONS.md` (apply with `git apply`):

````diff
diff --git a/docs/OPERATIONS.md b/docs/OPERATIONS.md
--- a/docs/OPERATIONS.md
+++ b/docs/OPERATIONS.md
@@ -215,16 +215,16 @@ A backend may have an optional `health` block. A backend without one behaves exa
 - **Shutdown.** At SIGTERM or SIGQUIT `/health/ready` turns 503 with `reasons: ["shutting_down"]` and stays so for the 55 s grace period. SIGINT also turns it 503, but the process exits at once, so there is no grace period. Reloads are refused with 503 `shutting_down` from then on (and with 503 `not_ready` until the startup readiness line).
 - **Admin socket.** `admin.socket_path` is a Unix socket opened by `serve` on its own threads (not a Pingora service).
   - The parent directory must exist and must not be writable by every user. A stale socket file (nothing accepts connections on it) is replaced. A live socket, or any other file at the path, stops startup with `ADMIN_UNAVAILABLE` at `/spec/admin/socket_path` (exit 3). The socket is created with mode 0660 and the process's group; membership of that group is the access control. It is removed on a normal exit. After a fatal exit (`LISTENER_UNAVAILABLE` from the readiness check, or a panic before readiness) the file stays; the stale-socket check replaces it on the next start.
-  - Endpoints: `GET /health/live` (200), `GET /health/ready` (200, or 503 with `reasons`: `listeners_not_accepting`, `shutting_down`, and `no_snapshot` on a [managed](#managed-mode-c2) node), `GET /v1/status` (version, generation, `config_sha256`, `activated_at_ms`, readiness, listeners, retained generations with `pinned` and `draining`, the last reload, enforced capabilities, and `upstream_health`: per backend with `health`, `endpoints`, `healthy`, `half_open`, `ejected` and `excluded`, never addresses) and `POST /v1/reload` (200 with `generation`, `previous`, `changed` and `warnings`). An unknown path is 404; a wrong method is 405 with `Allow`. Errors are `application/problem+json` with `type`, `title`, `status`, `code`, `request_id` and `errors[]`.
+  - Endpoints: `GET /health/live` (200), `GET /health/ready` (200, or 503 with `reasons`: `listeners_not_accepting`, `shutting_down`, and `no_snapshot` and `snapshot_stale` on a [managed](#managed-mode-c2) node), `GET /v1/status` (version, generation, `config_sha256`, `activated_at_ms`, readiness, listeners, retained generations with `pinned` and `draining`, the last reload, enforced capabilities, and `upstream_health`: per backend with `health`, `endpoints`, `healthy`, `half_open`, `ejected` and `excluded`, never addresses) and `POST /v1/reload` (200 with `generation`, `previous`, `changed` and `warnings`). An unknown path is 404; a wrong method is 405 with `Allow`. Errors are `application/problem+json` with `type`, `title`, `status`, `code`, `request_id` and `errors[]`.
   - Limits: HTTP/1.1 with `Connection: close` (only the first request of a connection is answered), a request head of at most 8 KiB that must arrive completely within 5 s, no request body, and 8 connections at once (more get 503 `busy`).
 - **CLI.** `gatewayd reload --socket PATH` and `gatewayd status --socket PATH` accept `--output text|json`. The client waits up to 45 s for an answer (30 s prepare, 5 s JWKS, and a margin). Exit codes: 0 success; 1 the reload was rejected (HTTP 409 or 422); 2 invalid arguments; 3 the socket cannot be reached (a permission error hints at the group), or any other answer (503, 504, 500, a malformed reply, no answer in time).
 - **Logs.** Each reload logs a `reload` event with `trigger` (`admin` or `sighup`), `result`, `generation`, `previous`, `changed` and the problem codes and pointers (`info` when applied, `warn` otherwise); after the new generation is published, each reset state logs one `{"level":"info","event":"state_reset","kind":"rate_limit"|"jwks"|"lua_pool"|"upstream_health","id":...}` line (`id` is the policy id, `lua_executor` for the Lua executor, or the backend id for `upstream_health`, whose line also has `endpoint`, the configured address; a reload that resets nothing logs none); `generation_drained` (`info`) is logged when a retired generation is dropped, and `reload_ignored` (`warn`) for a SIGHUP that arrives before the reloader exists. These lines go through the access-log queue and follow `telemetry.log_level` like every other event line: at `warn` or `error` successful reloads, resets and drains are not logged. An applied reload's own `reload` and `state_reset` lines already follow the level it applies. Resets have no metric: the `state_reset` line is their only record. The metrics `gatewayd_reload_total` and `gatewayd_retained_generations` are not filtered.
 
 ## Managed mode (C2)
 
-`gatewayd serve --managed /etc/gateway/bootstrap.json` takes its routes and listeners from the control plane instead of a file. `serve` takes exactly one of `--config` and `--managed`; both or neither is exit 2. `gatewayd check --managed FILE [--output json]` validates the bootstrap and loads the identity without any network access. The control-plane side (the distributor, node registration, fencing and the nodes view) is described in [python/control-plane/README.md](../python/control-plane/README.md).
+`gatewayd serve --managed /etc/gateway/bootstrap.json` takes its routes and listeners from the control plane instead of a file. Installing, rolling out, outages and recovery are in the [managed runbook](runbooks/managed.md). `serve` takes exactly one of `--config` and `--managed`; both or neither is exit 2. `gatewayd check --managed FILE [--output json]` validates the bootstrap and loads the identity without any network access. The control-plane side (the distributor, node registration, fencing and the nodes view) is described in [python/control-plane/README.md](../python/control-plane/README.md).
 
-The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../contracts/config/managed-bootstrap-v1alpha1.schema.json), at most 64 KiB) holds only the control-plane endpoint, the identity files, the admin socket and the metrics address:
+The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../contracts/config/managed-bootstrap-v1alpha1.schema.json), at most 64 KiB) holds the control-plane endpoint, the identity files, the admin socket and the metrics address, and optionally the disk cache, the allowed roots and the readiness endpoint (C3):
 
 ```json
 {
@@ -237,28 +237,42 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
     "ca_file": "/etc/gateway/control-plane-ca.pem"
   },
   "admin": { "socket_path": "/run/gateway/admin.sock" },
-  "telemetry": { "metrics_address": "127.0.0.1:9090" }
+  "telemetry": { "metrics_address": "127.0.0.1:9090" },
+  "cache": { "enabled": true, "directory": "/var/lib/gateway/managed", "startup_wait_seconds": 15 },
+  "files": { "allowed_roots": ["/etc/gateway/tls"] },
+  "health": { "address": "10.0.0.5:8080" }
 }
 ```
 
-- **Identity.** The operator's CA issues the node certificate. Its single URI SAN `zaaf://node/<node-id>` (`^[a-z0-9][a-z0-9-]{0,62}$`) is the node id. The key file must give other users no access at all (`mode & 0o007 == 0`, for example 0600 or 0640). `control_plane.server_name` (default: the endpoint host) is verified in the distributor's certificate against `ca_file`, the only trust store. An admin registers the node id to a deployment set ([Node registration](../python/control-plane/README.md#node-registration)); an unregistered node is refused with `PERMISSION_DENIED node_not_registered` and keeps retrying on the reconnect schedule below.
-- **Exit codes at startup.** Unreadable bootstrap 3. Invalid bootstrap 1, `BOOTSTRAP_INVALID` with JSON pointers. Unreadable identity file 3, `IDENTITY_UNAVAILABLE`. Unusable identity 1, `IDENTITY_INVALID`: unparseable, key and certificate do not match, a key file other users can access, or not exactly one `zaaf://node/` SAN. An admin socket or metrics address that cannot be used 3. An expired or not-yet-valid certificate only logs `identity_expired` at `warn`.
+- **Identity.** The operator's CA issues the node certificate. Its single URI SAN `zaaf://node/<node-id>` (`^[a-z0-9][a-z0-9-]{0,62}$`) is the node id. The key file must give other users no access at all (`mode & 0o007 == 0`, for example 0600 or 0640); the certificate, the `ca_file` and the bootstrap file must not be writable by group or others (`mode & 0o022 == 0`). `control_plane.server_name` (default: the endpoint host) is verified in the distributor's certificate against `ca_file`, the only trust store. An admin registers the node id to a deployment set ([Node registration](../python/control-plane/README.md#node-registration)); an unregistered node is refused with `PERMISSION_DENIED node_not_registered` and keeps retrying on the reconnect schedule below.
+- **Exit codes at startup.** Unreadable bootstrap 3. Invalid bootstrap 1, `BOOTSTRAP_INVALID` with JSON pointers (also a bootstrap file writable by group or others, and an allowed root that does not exist or is not a directory). Unreadable identity file 3, `IDENTITY_UNAVAILABLE`. Unusable identity 1, `IDENTITY_INVALID`: unparseable, key and certificate do not match, a key file other users can access, a certificate or CA file others can write, or not exactly one `zaaf://node/` SAN. A cache directory that cannot be created, is not a directory, belongs to another user or has any group or world bit 1, `CACHE_DIRECTORY_INVALID` (`/cache/directory`). An admin socket, metrics address or `health.address` that cannot be used 3 (`HEALTH_ENDPOINT_UNAVAILABLE` at `/health/address` for the last). An expired or not-yet-valid certificate only logs `identity_expired` at `warn`. `check --managed` applies the same checks without binding or creating anything.
 - **Rotation without restart.** Replace the certificate and key files (write new files, then rename them into place). The node re-reads them at every connection attempt. SIGHUP re-reads them at once and reconnects, with the backoff reset. At the latest, the distributor closes the stream (`UNAUTHENTICATED certificate_expired`) when the old certificate's `notAfter` passes, and the reconnect picks up the new pair. A re-read that fails, or that names another node id (`IDENTITY_CHANGED`), logs `identity_reload_failed` and keeps the old pair. SIGHUP never reloads configuration in managed mode.
-- **systemd.** No managed unit is shipped. The shipped `deploy/vm/gatewayd.service` runs `ExecReload=gatewayd reload --socket ...`, which a managed node refuses (`MANAGED_MODE`, exit 1). A managed unit needs `--managed` in `ExecStart` and `ExecReload=/bin/kill -HUP $MAINPID`, so `systemctl reload` re-reads the identity.
+- **systemd.** Use `deploy/vm/gatewayd-managed.service` (shipped in the release tarball) instead of `gatewayd.service`: `ExecStartPre=… check --managed`, `ExecStart=… serve --managed`, `ExecReload=/bin/kill -HUP $MAINPID` (so `systemctl reload` re-reads the identity and retries the cache), and `StateDirectory=gateway` for the cache. The standalone unit's `ExecReload=gatewayd reload --socket ...` is refused by a managed node (`MANAGED_MODE`, exit 1).
 - **Startup and readiness.** systemd `READY=1` is sent once the admin socket is up, so "started" means the process is up. Traffic readiness is `GET /health/ready`, which answers 503 `{"ready":false,"reasons":["no_snapshot"]}` until the first snapshot is serving. No listener is bound before that, and `/v1/status` shows `generation: 0`, `config_sha256: null`, `upstream_health: []` and `managed.state: "waiting_for_snapshot"`.
-  - The first snapshot goes through the standalone startup steps on the `managed-apply` thread. A first snapshot that fails (an invalid document, an unbindable listener, a missing `ca_file`) is NACKed and the node keeps waiting instead of exiting.
+  - The first snapshot goes through the standalone startup steps on the `managed-apply` thread. A first snapshot that fails (an invalid document, an unbindable listener, a missing `ca_file`) is NACKed and the node keeps waiting instead of exiting. Its preparation runs on a `first-prepare` thread with a 30 s deadline: past it the snapshot is NACKed `PREPARE_TIMEOUT` and, while that preparation still runs, another first snapshot is NACKed `RELOAD_BUSY`.
+  - With a disk cache (below), the node waits up to `cache.startup_wait_seconds` (default 15 s) for a snapshot from the control plane before it serves the cache.
+  - With `health.address`, the same `GET /health/ready` and `GET /health/live` answers are served over plain HTTP on that address (other paths 404, other methods 405), bound at startup next to the admin socket, one connection at a time with a 2 s budget. It exposes nothing beyond readiness and its reasons.
   - The node sends the ACK only once every listener accepts. If they do not within 35 s, it exits 3 with `LISTENER_UNAVAILABLE` and sends no ACK.
   - SIGTERM or SIGINT before the first snapshot serves, even while it is being prepared, exits 0 within 1 s. Once serving, the signals behave as in standalone mode (SIGTERM drains for 55 s).
 - **Snapshots.** Later snapshots (at most 4 MiB) go through the same reload pipeline as `POST /v1/reload`. A managed node refuses that endpoint with 409 `MANAGED_MODE`, and `gatewayd reload --socket` exits 1. The bootstrap owns `spec.admin.socket_path` and `spec.telemetry.metrics_address`: different snapshot values are ignored, with one `managed_field_ignored` warning per pointer and per apply. The snapshot's `telemetry.log_level` applies.
 - **ACK and NACK.** Every snapshot gets one answer. A NACK carries at most 200 errors, each with a code, a JSON pointer and a message, never configuration values. The codes:
   - envelope: `ENVELOPE_INVALID`, `PAYLOAD_FORMAT_UNSUPPORTED`, `PAYLOAD_TOO_LARGE` (over 4,194,304 bytes), `PAYLOAD_DIGEST_MISMATCH`, `SECRETS_UNSUPPORTED`, `RUNTIME_TOO_OLD`, and `CAPABILITY_MISSING` (one per missing name);
+  - paths: `PATH_NOT_ALLOWED`, one per certificate, key, CA or `plugin_root` path outside `files.allowed_roots`, with its pointer;
   - fencing: `SOURCE_CHANGED`, `EPOCH_STALE`, `GENERATION_STALE`, `GENERATION_CONFLICT`;
   - apply: the configuration's own problems, with the codes and pointers that `gatewayd check` and a reload report, plus `RESTART_REQUIRED`, `PREPARE_TIMEOUT`, `RELOAD_BUSY`, `NOT_READY`, `SHUTTING_DOWN` and `INTERNAL`.
 
   `RELOAD_BUSY`, `PREPARE_TIMEOUT` and `NOT_READY` are temporary. The distributor sends such a snapshot again on the same stream after 1 s, doubling to 60 s, until it gets an ACK, a newer revision replaces it, or the stream ends. Every other code is permanent and is not resent. Today's node never answers `NOT_READY`; the code is reserved.
 - **Restart-required changes.** A change in the number of listeners, or of any listener's id, address, protocol, `http2` or TLS certificate or key path, is always NACKed `RESTART_REQUIRED`, and the active configuration keeps serving. The deployment set's nodes view lists it in `last_result.errors`. Restart the node to apply it: the node then receives the newest snapshot as its first and binds the new listeners.
-- **Fencing.** A node refuses a snapshot from another deployment set (`SOURCE_CHANGED`), an older epoch (`EPOCH_STALE`), an older generation within the same epoch (`GENERATION_STALE`), or the same generation with other content (`GENERATION_CONFLICT`, also logged as `generation_conflict` at `error` with both hashes). A higher epoch is accepted at any generation. The same revision again is acknowledged without a reload. The active revision is held in memory only, so after a restart any valid snapshot is accepted.
-- **Control-plane outage.** The node keeps serving its active configuration with no time limit and stays ready. Heartbeats go both ways every 10 s, and 30 s without a message ends the stream. The node reconnects with exponential backoff: 1 s doubling to 60 s, with each wait drawn between half and the full step. The backoff resets after a stream stayed open for 60 s, and on SIGHUP. Refusals (`PERMISSION_DENIED`, `UNAUTHENTICATED`) follow the same schedule and are logged at `error`. A restart while the control plane is down leaves the node at `no_snapshot` until it connects (a disk cache is C3).
+- **Fencing.** A node refuses a snapshot from another deployment set (`SOURCE_CHANGED`), an older epoch (`EPOCH_STALE`), an older generation within the same epoch (`GENERATION_STALE`), or the same generation with other content (`GENERATION_CONFLICT`, also logged as `generation_conflict` at `error` with both hashes). A higher epoch is accepted at any generation. The same revision again is acknowledged without a reload. With the disk cache the newest accepted revision survives a restart, so a restarted node refuses older generations exactly as a running one does. Before anything serves, a snapshot from another deployment set is accepted (a moved node; logged `source_changed`) and the cached revision itself is applied, not acknowledged as a duplicate. With `cache.enabled: false` the revision is held in memory only and any valid snapshot is accepted after a restart.
+- **Control-plane outage.** The node keeps serving its active configuration and stays ready, with no time limit unless the deployment set has a staleness limit (below). Heartbeats go both ways every 10 s, and 30 s without a message ends the stream. The node reconnects with exponential backoff: 1 s doubling to 60 s, with each wait drawn between half and the full step. The backoff resets after a stream stayed open for 60 s, and on SIGHUP. Refusals (`PERMISSION_DENIED`, `UNAUTHENTICATED`) follow the same schedule and are logged at `error`. A restart while the control plane is down serves the disk cache after the startup wait.
+- **Disk cache.** `cache.directory` (default `/var/lib/gateway/managed`, created with mode 0700) holds `snapshot.v1`, the last acknowledged snapshot, written before its ACK on the `managed-apply` thread, and `contact.v1`, the time of the last control-plane message, written at most every 60 s and at clean shutdown. Each file is a header line `zaaf-managed-cache 1 sha256=<hex>` followed by JSON, written atomically (temporary file, `fsync`, rename) with mode 0600. They hold the published document only, never a private key or secret value.
+  - At startup each file is checked: opened without following links, owned by the process user with no group or world bits, within its size cap, checksum, exact format, this node's id, payload digest, then the envelope and capability checks of a control-plane snapshot, then staleness. A file that fails one of the first checks is renamed `<name>.rejected` (`cache_rejected{file, reason}`); one that fails the envelope or staleness check is kept and still fences.
+  - The node then waits up to `cache.startup_wait_seconds` (0–120, default 15) for a snapshot from the control plane. If none arrives, or if one from the cache's own set is refused with a permanent code before anything serves, the cached snapshot is applied through the first-snapshot path, without an ACK: `managed.state` is `active_from_cache` and the node reconnects so its Hello reports the revision it serves. The control plane's resend is then acknowledged without a reload and the state becomes `active`. A snapshot from another set rules the cache out.
+  - A cached apply that fails (for example `TLS_UNAVAILABLE` for a key file that is not mounted) leaves the node at `no_snapshot` with no listener and logs `cache_apply_failed{error_codes}`. SIGHUP retries it while nothing serves.
+  - A listener change waiting in the control plane needs a second restart when the cache was applied first, because the cache binds the old listeners (also with `startup_wait_seconds: 0`).
+  - `cache.enabled: false` turns all of this off.
+- **Staleness limit.** A deployment set may set `max_stale_seconds` (at least 1800; none by default). The node counts from the last message it received from the control plane, restored across restarts from `contact.v1` (a time in the future is clamped to now and logged `cache_clock_skew`). When the limit passes, every new request gets 503 `{"code":"config_stale","request_id":…}` before route selection, readiness reports `snapshot_stale`, and `config_stale` is logged once (`warn`); running streams are not cut. The next control-plane message reopens it and logs `config_fresh`. A cache already past its limit at startup is not served. JWKS keep their own `max_stale_seconds`, fetched from the identity provider, and certificate expiry is only reported (`gatewayd_listener_certificate_not_after_seconds`, `gatewayd_managed_identity_not_after_seconds`).
+- **Allowed roots.** Every snapshot (from the control plane or the cache) is checked before it is prepared: `/spec/plugin_root` (relative to the bootstrap file's directory), each listener's `tls/certificate_file` and `tls/private_key_file`, and each backend's `tls/ca_file` must lie inside one of `files.allowed_roots` (default: the bootstrap file's directory), first as written with `.` and `..` resolved, then, when the file exists, with symbolic links resolved. The identity files, the bootstrap file and anything in the cache directory are refused even inside a root. A refused path is NACKed `PATH_NOT_ALLOWED` with its pointer. Standalone mode does not check roots.
 - **Client failure.** Before the first snapshot serves, a panic on the `managed-client` thread is fatal (exit 3). After that, the panic is contained:
   - the node keeps serving and traffic is never interrupted;
   - the process logs `managed_client_panic` (with the source location), then `managed_client_failed` at `error` with `reason: "panic"` and `retry_in_ms`;
@@ -267,9 +281,9 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
 
   If the restarted client cannot get a runtime, it logs `managed_client_failed` with `reason: "runtime"` and stays disconnected. A panic while a later snapshot is applied, on the `managed-apply` thread, logs `managed_apply_panic`, and that snapshot is NACKed `INTERNAL`.
 - **Status and metrics.**
-  - `/v1/status` adds `managed`, which is `null` in standalone mode. Its fields are `node_id`, `deployment_set_id`, `state`, `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active`, `last_apply` and `identity{serial, not_after_ms, loaded_at_ms}`.
-  - The capability list includes `managed` and `upstream_health` (13 names). The distributor requires `upstream_health` from a node only when a backend of the document has `health`.
-  - Metrics: `gatewayd_managed_connected`, `gatewayd_managed_epoch`, `gatewayd_managed_generation`, `gatewayd_managed_apply_total{result="ack|nack"}` and `gatewayd_managed_reconnects_total`.
+  - `/v1/status` adds `managed`, which is `null` in standalone mode. Its fields are `node_id`, `deployment_set_id`, `state` (`waiting_for_snapshot`, `active` or `active_from_cache`), `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active`, `last_apply`, `identity{serial, not_after_ms, loaded_at_ms}`, `staleness{max_stale_seconds, last_contact_at_ms, stale_at_ms, stale}`, `cache{enabled, directory, stored{generation, stored_at_ms}, last_write_at_ms, last_write_error, last_load{at_ms, result, reason}}` (`result`: `servable`, `intact`, `rejected` or `absent`), `startup{wait_seconds, source}` (`control_plane`, `cache` or `null`) and `health_address`.
+  - The capability list includes `managed`, `upstream_health` and `managed_staleness` (18 names after the Task 15 merges, 14 when this was written). The distributor requires `upstream_health` from a node only when a backend of the document has `health`, and `managed_staleness` only when the revision has a staleness limit.
+  - Metrics: `gatewayd_managed_connected`, `gatewayd_managed_epoch`, `gatewayd_managed_generation`, `gatewayd_managed_apply_total{result="ack|nack"}`, `gatewayd_managed_reconnects_total`, `gatewayd_managed_stale` (0/1), `gatewayd_managed_last_contact_age_seconds` (NaN before the first contact), `gatewayd_managed_max_stale_seconds` (0: none), `gatewayd_managed_serving_from_cache` (0/1), `gatewayd_managed_cache_writes_total{result="ok|error"}` and `gatewayd_managed_identity_not_after_seconds`; `gatewayd_listener_certificate_not_after_seconds{listener}` is exported in standalone mode too.
 - **Logs.** Besides the standalone lines, a managed node writes these events:
   - `managed_started` (`node_id`, `endpoint`, `metrics_address`);
   - `managed_connected`;
@@ -280,7 +294,9 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
   - `generation_conflict`;
   - `identity_expired`;
   - `identity_reload_failed` (`code`, `pointer`);
-  - `managed_client_failed`, `managed_client_panic` and `managed_apply_panic`.
+  - `managed_client_failed`, `managed_client_panic` and `managed_apply_panic`;
+  - the disk cache: `cache_written` (`debug`), `cache_write_failed` (`error`, with the `io` kind; the ACK is still sent), `cache_loaded{generation, stored_at_ms}`, `cache_rejected{file, reason}`, `cache_applied`, `cache_apply_failed{error_codes}`, `cache_clock_skew`;
+  - startup and staleness: `startup_wait_expired`, `source_changed`, `config_stale`, `config_fresh`, `health_listening{address}`.
 
   None of them carries a payload, a key or a certificate.
 - **One TLS library.** The control-plane client uses OpenSSL like the data plane. `scripts/check-tls-backend.sh` fails CI if another TLS stack enters the dependency tree of `gatewayd` or `gateway-distribution`.
@@ -337,6 +353,6 @@ The bootstrap ([contracts/config/managed-bootstrap-v1alpha1.schema.json](../cont
   - an outcome that arrives after its endpoint was ejected, or recovered, belongs to an ended period and is not counted;
   - two reloads published within one janitor pass can drop the probe and ejection samples of a backend that the first one added, until it is published again.
 - Health checks use HTTP or TCP/TLS; the gRPC health-checking protocol (`grpc.health.v1`) is not supported. Balancing is weighted round-robin only, and there is no retry to another endpoint.
-- [Managed mode](#managed-mode-c2) keeps the active revision in memory only: a node that restarts while the control plane is unreachable binds no listener and stays at `no_snapshot` until it connects. A disk cache, canary rollout, rollback and secret bundles are C3.
+- A [managed](#managed-mode-c2) node that restarts while the control plane is unreachable serves its disk cache only after the startup wait (15 s by default), and only when every TLS file the cached document names is mounted. Snapshots carry no secrets: listener and upstream TLS material is always operator-mounted files (control-plane secret bundles are E2). The cache's SHA-256 detects corruption, not forgery; snapshots are not signed.
 - Managed nodes have no certificate revocation (no CRL or OCSP). Deleting a node's registration closes its stream within a second; issue node certificates valid for at most 30 days.
 - A managed node applies a listener change only after a restart: the snapshot is NACKed `RESTART_REQUIRED` and the old listeners keep serving.
````

Patch for `docs/TECHNICAL_DESIGN.md` (apply with `git apply`):

```diff
diff --git a/docs/TECHNICAL_DESIGN.md b/docs/TECHNICAL_DESIGN.md
--- a/docs/TECHNICAL_DESIGN.md
+++ b/docs/TECHNICAL_DESIGN.md
@@ -113,7 +113,7 @@ Snapshot dipublish atomik per node; request pin Arc hingga selesai. Maksimal 3 g
 
 Native file di-reload hanya dari path yang ditetapkan saat startup. Admin API tidak menerima path filesystem arbitrer. Plugin bundle wajib berada di plugin root; resolve/canonicalize dan tolak symlink/path yang keluar dari root.
 
-Metadata snapshot disk mencakup schema/generation/hash. Secret lokal memakai file credential yang dibatasi. Managed secret bundle dikirim melalui mTLS, disimpan in-memory secara default; disk cache konfigurasi tidak menyimpan private key plaintext. Cold restart tanpa secret bootstrap atau CP yang tersedia tidak ready untuk listener TLS. Mode offline restart dengan secret memerlukan mount credential persisten yang diprovisikan operator; itu dicatat eksplisit dan diuji, bukan dijanjikan otomatis.
+Metadata snapshot disk mencakup schema/generation/hash. Secret lokal memakai file credential yang dibatasi. Managed mode v0.2 (C3) tidak mengirim secret lewat control plane: listener dan upstream TLS memakai file yang di-mount operator, dan path-nya harus berada di `files.allowed_roots` bootstrap; secret bundle dari CP adalah E2. Disk cache node menyimpan snapshot terakhir yang di-ACK beserta state fencing, tanpa private key, untuk offline restart. Cold restart tanpa file TLS yang di-mount tidak ready dan tidak membuka listener apa pun.
 
 ## 9. CLI dan admin lokal
 
@@ -149,9 +149,9 @@ Entity tag dan If-Match memakai precondition HTTP: kegagalan If-Match menghasilk
 
 `control.proto` mendefinisikan bidirectional stream. DP mengirim Hello dengan node identity, deployment set, schema/capability dan active generation. CP mengirim satu full snapshot aktif terbaru; reconnect tidak memerlukan replay seluruh history.
 
-Envelope memuat `source_id`, `epoch`, `generation`, `snapshot_id`, format payload, SHA-256 payload, secret bundle dan expiry. Runtime payload mengikat setiap secret reference pada versi dan SHA-256 material; secret ID/version tidak boleh dipakai ulang untuk konten berbeda. Gateway memverifikasi digest bundle sebelum aktivasi, sehingga perubahan secret tidak tersembunyi di balik hash config yang sama. Generation monoton di dalam epoch; epoch baru hanya diterima lewat enrollment/administrative fencing, bukan karena string epoch berbeda. Rollback tidak menurunkan generation. Pengiriman duplikat generation+hash di-ACK idempotent setelah konsistensi envelope diperiksa; generation sama dengan hash berbeda ditolak.
+Envelope memuat `source_id`, `epoch`, `generation`, `snapshot_id`, format payload, SHA-256 payload, secret bundle (dicadangkan untuk E2; node C3 menolak bundle tidak kosong dengan `SECRETS_UNSUPPORTED`) dan batas staleness `max_stale_seconds`. Runtime payload mengikat setiap secret reference pada versi dan SHA-256 material; secret ID/version tidak boleh dipakai ulang untuk konten berbeda. Gateway memverifikasi digest bundle sebelum aktivasi, sehingga perubahan secret tidak tersembunyi di balik hash config yang sama. Generation monoton di dalam epoch; epoch baru hanya diterima lewat enrollment/administrative fencing, bukan karena string epoch berbeda. Rollback tidak menurunkan generation. Pengiriman duplikat generation+hash di-ACK idempotent setelah konsistensi envelope diperiksa; generation sama dengan hash berbeda ditolak.
 
-DP mempersiapkan lalu mengaktifkan candidate sebelum ACK. NACK tetap melaporkan revision aktif terdahulu. Tidak ada klaim all-node atomicity. Canary rollout mengaktifkan subset node dahulu; node baru tidak menerima trafik sampai snapshot dan secret tersedia. CP outage default memperbolehkan static route maksimal 24 jam sejak snapshot received; operator dapat memperketat atau menonaktifkan TTL route secara eksplisit. Freshness JWT/secret tetap lebih ketat dan terpisah.
+DP mempersiapkan lalu mengaktifkan candidate sebelum ACK. NACK tetap melaporkan revision aktif terdahulu. Tidak ada klaim all-node atomicity. Canary rollout mengaktifkan subset node dahulu; node baru tidak menerima trafik sampai snapshot dan secret tersedia. CP outage secara default tidak membatasi static route: node tetap menyajikan config aktif tanpa batas waktu. Deployment set dapat memilih batas staleness minimal 1800 detik yang disimpan pada revision; jamnya dihitung sejak pesan terakhir yang diterima dari CP, dan sesudah batas node menjawab 503 `config_stale` dan tidak ready. Freshness JWT/secret tetap terpisah.
 
 ## 12. Plugin Python eksternal
 
@@ -313,7 +313,7 @@ Shared consumer bucket E8 disimpan bersama authority transaction/ledger; refill
 
 ## 22. HA dan autoscaling — E9
 
-Data plane HA: minimal dua instance di failure domain yang tersedia dan external LB/service. Invariant readiness: bootstrapped identity, prepared+active snapshot, secret valid, source lease freshness dan quota-policy availability bila diperlukan. New instance warm-up dahulu; LB baru memasukkan ready instance. Deregister/unready mendahului drain bounded 60 detik; termination grace mencakup margin. Existing WebSocket/SSE/gRPC bisa terputus pada failure/deadline dan tidak dimigrasikan otomatis. Health probes, retry client dan reconnect contract diuji; gateway tidak replay POST atau menjamin zero lost connection.
+Data plane HA: minimal dua instance di failure domain yang tersedia dan external LB/service. Invariant readiness: bootstrapped identity, prepared+active snapshot, secret valid, freshness snapshot bila deployment set memilih batas staleness dan quota-policy availability bila diperlukan. New instance warm-up dahulu; LB baru memasukkan ready instance. Deregister/unready mendahului drain bounded 60 detik; termination grace mencakup margin. Existing WebSocket/SSE/gRPC bisa terputus pada failure/deadline dan tidak dimigrasikan otomatis. Health probes, retry client dan reconnect contract diuji; gateway tidak replay POST atau menjamin zero lost connection.
 
 CP API dapat active-active, tetapi generation/audit/outbox tetap transaksi dan satu authority per deployment set. Distributor leader memperoleh lease+fencing token/epoch yang dipersisten; old owner tidak boleh publish setelah lease/epoch berganti. Controller K8s-native memakai K8s leader/source fencing dan tidak membutuhkan CP PostgreSQL. K8s-native yang memilih cluster quota secara eksplisit tetap memerlukan quota store terpisah; optional quota tidak mengubah kebutuhan dasar controller menjadi database wajib.
 
```

Patch for `docs/IMPLEMENTATION_PLAN.md` (apply with `git apply`):

```diff
diff --git a/docs/IMPLEMENTATION_PLAN.md b/docs/IMPLEMENTATION_PLAN.md
--- a/docs/IMPLEMENTATION_PLAN.md
+++ b/docs/IMPLEMENTATION_PLAN.md
@@ -213,7 +213,7 @@ fn path_prefix_obeys_segment_boundary() {
 
 - [ ] Uji canary NACK tidak lanjut ke semua node; node yang belum siap tidak masuk trafik.
 - [ ] Matikan CP 30 menit; uji static route dan credential freshness secara terpisah dengan clock-controlled tests.
-- [ ] Restart DP ketika CP putus, dengan dan tanpa mounted secret bootstrap; readiness harus sesuai kontrak, tidak menyajikan listener TLS palsu.
+- [ ] Restart DP ketika CP putus, dengan dan tanpa mounted secret bootstrap (identity dan file TLS); readiness harus sesuai kontrak, tidak menyajikan listener TLS palsu.
 - [ ] Uji rollback konten lama memakai generation baru; jalankan E2E dan breakpoint `feat: harden managed rollout and offline behavior`.
 
 ### C4 — Python external plugin opt-in
@@ -325,6 +325,7 @@ Semua checkbox di sini belum selesai. Acuan wajib: [spesifikasi UI/UX](ui/WEB_CO
 **Depends:** U3+C2/C3; view K8s memerlukan K2/K3. **Produces:** node inventory, source provenance dan telemetry yang nyata.
 
 - [ ] Tampilkan observed/active revision, ACK/NACK, source owner, freshness, granularity telemetry dan no-data.
+- [ ] View node lintas deployment set (fleet-wide `/nodes`); C3 hanya menyediakan `GET /deployment-sets/{id}/nodes` per set.
 - [ ] Resource Kubernetes read-only; jangan mengubah source of truth melalui form CP. Tampilkan namespace/name/UID/generation dan conditions yang benar.
 - [ ] Uji no permission, deleted resource, stale event, multi-node partial apply, telemetry outage dan responsive/a11y pada view tersebut.
 
@@ -346,6 +347,7 @@ Semua task berikut **planned**, terpisah dari scope M1. Capability flags membuat
 **Target:** M2-extension. **Depends:** V3/V4/V6+ C1–C3 untuk managed lifecycle. **Files target:** gateway-policy credential/introspection/authz, runtime client-TLS, CP credential metadata/secret provider dan tests.
 
 - [ ] Threat model dan kontrak secret terpisah dari config publik; raw API key hanya creation response, verifier/storage aman, scope/expiry/overlap rotate/revoke dengan propagasi terukur.
+- [ ] CP secret bundle (dipindah dari C3): `Snapshot.secrets` terisi, digest per secret, tanpa secret di disk cache node; sampai saat itu node menolak bundle tidak kosong dengan `SECRETS_UNSUPPORTED`.
 - [ ] JWT access-token verification tetap V4; opaque token introspection memakai TLS/trusted endpoint, credentials terpisah, bounded cache+deadline/singleflight dan fail-closed. Uji inactive/expired/outage/cache eviction serta ID/refresh token rejection.
 - [ ] Coarse scopes/claims/roles berasal identity tervalidasi; buang identity header client dan uji cross-tenant deny. Admin role bukan role pengguna API.
 - [ ] Uji client mTLS chain/expiry/wrong CA, mapping identity, cert rotation dan revocation/freshness; long-lived connection handling eksplisit.
```

Patch for `docs/PROJECT_STRUCTURE.md` (apply with `git apply`):

```diff
diff --git a/docs/PROJECT_STRUCTURE.md b/docs/PROJECT_STRUCTURE.md
--- a/docs/PROJECT_STRUCTURE.md
+++ b/docs/PROJECT_STRUCTURE.md
@@ -72,6 +72,7 @@ Semua path berikut relatif terhadap root project. Path ini adalah peta target ke
 | Policy | `crates/gateway-policy/Cargo.toml`, `crates/gateway-policy/src/{lib,identity,jwt,jwks,rate_limit,decision}.rs` | Native policy dan state; JWT fetcher terpisah dari pure evaluation |
 | Runtime | `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/{lib,proxy,context,snapshot,upstream,tls,distribution,python_plugin}.rs` | Adapter Pingora, resource registry dan bounded I/O |
 | Distribution | `crates/gateway-distribution/src/{bootstrap,identity,connector,client,envelope,fence,backoff,status}.rs`, `apps/gatewayd/src/managed.rs` | C2: managed node; tonic over the OpenSSL connector, no Pingora; applies snapshots through the `Apply` trait |
+| Offline and staleness | `crates/gateway-distribution/src/{cache,clock,staleness,paths}.rs`, `crates/gateway-runtime/src/serve_gate.rs`, `crates/gateway-telemetry/src/server.rs` | C3b: disk cache and persisted fencing, startup wait and cache fallback, staleness limit and 503 `config_stale`, allowed roots, readiness endpoint on the metrics server's handler |
 | Lua | `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/{lib,manifest,executor,capability,output}.rs` | Executor, budget, SDK output; tanpa route mutation |
 | Telemetry | `crates/gateway-telemetry/Cargo.toml`, `crates/gateway-telemetry/src/{lib,metrics,logs,redaction}.rs` | Observability dan redaction; tidak menyimpan credential |
 | Web console | `apps/web-console/{package.json,src/,tests/}` | U1–U4; browser UI, design tokens/DT Flow mapping, forms, diff dan capability-aware state; source belum dibuat |
@@ -87,7 +88,7 @@ Semua path berikut relatif terhadap root project. Path ini adalah peta target ke
 | Controller | `python/controller/pyproject.toml`, `python/controller/src/gateway_controller/{main,watch,queue,leader,reconcile,translate,permissions,status,distribution}.py` | Adapter Kubernetes, tanpa PostgreSQL wajib |
 | Plugin server | `python/plugin-server/pyproject.toml`, `python/plugin-server/src/gateway_plugin_server/{main,server,limits,loader}.py` | Runtime plugin terpisah, tanpa DB/admin credential |
 | Generated contracts | `crates/gateway-distribution/src/proto/gateway.control.v1.rs` (`cargo run -p proto-gen`), `python/control-plane/src/gateway_control/proto/` (`scripts/gen_proto.sh`) | Dihasilkan dari `contracts/proto`, di-commit, diperiksa drift di CI |
-| Linux packaging | `deploy/vm/{gatewayd.service,install.sh,uninstall.sh}` | User, directories, permissions, lifecycle; uninstall tidak menghapus config tanpa opsi eksplisit |
+| Linux packaging | `deploy/vm/{gatewayd.service,gatewayd-managed.service,install.sh,uninstall.sh}` | User, directories, permissions, lifecycle; uninstall tidak menghapus config tanpa opsi eksplisit; `gatewayd-managed.service` untuk node managed (C3, `docs/runbooks/managed.md`) |
 | Container | `deploy/Dockerfile.gatewayd`, `deploy/Dockerfile.control-plane`, `deploy/Dockerfile.controller` | Non-root multi-stage build dengan base image terpin |
 | Kubernetes | `deploy/kubernetes/base/{deployment,service,rbac,controller}.yaml`, `deploy/helm/` | Preview pre-provisioned, kemudian packaging setelah uji |
 | CI | `.github/workflows/{rust,python,contracts,protocol,kubernetes,release}.yml` | Pemeriksaan sesuai scope, tidak melewati gate konformansi |
```

Patch for `docs/DOCUMENTATION_CHANGELOG.md` (apply with `git apply`):

```diff
diff --git a/docs/DOCUMENTATION_CHANGELOG.md b/docs/DOCUMENTATION_CHANGELOG.md
--- a/docs/DOCUMENTATION_CHANGELOG.md
+++ b/docs/DOCUMENTATION_CHANGELOG.md
@@ -1,5 +1,12 @@
 # Changelog dokumentasi
 
+## C3b — 15 Desember 2026
+
+- Node managed (C3b): disk cache snapshot terakhir yang di-ACK beserta state fencing, tunggu CP 15 detik saat start lalu cache, batas staleness opsional per deployment set (503 `config_stale`, readiness `snapshot_stale`), `files.allowed_roots` (`PATH_NOT_ALLOWED`), endpoint readiness HTTP opsional dan unit `deploy/vm/gatewayd-managed.service`.
+- Runbook baru `docs/runbooks/managed.md` (instalasi node, rollout dan rollback, outage CP, restart tanpa CP, rotasi sertifikat, pindah set, restore dan fence, cache, health check LB, troubleshooting, contoh curl).
+- `docs/OPERATIONS.md` §Managed mode dan Known limitations; TECHNICAL_DESIGN §8/§11/§22: tanpa TTL route default, secret hanya file yang di-mount (bundle CP pindah ke E2); IMPLEMENTATION_PLAN C3 checkbox 3, E2 dan U4.
+- CI: `nightly.yml` (outage CP 30 menit, timeline sebagai artifact); dependency E2E terkunci dengan hash di `tests/integration/requirements.lock`.
+
 ## v0.4 — 12 Desember 2026
 
 - Review empat vendor Kong/Tyk/Apigee/Traefik menggunakan primary docs, membedakan product families/OSS/commercial/add-ons; tidak mengklaim benchmark atau feature parity.
```

Patch for `README.md` (apply with `git apply`):

```diff
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -241,7 +241,8 @@ The operator reference for `serve` is in **[docs/OPERATIONS.md](docs/OPERATIONS.
 - [Upstream retries](docs/OPERATIONS.md#upstream-retries): the one stale-connection retry and everything that is never retried.
 - [Upstream health](docs/OPERATIONS.md#upstream-health): the `health` block, active probes, passive ejection, selection, reload behaviour, events and status.
 - [Reload and admin socket](docs/OPERATIONS.md#reload-and-admin-socket): triggers, the pipeline, restart-only changes, generations, state carried over, drain, shutdown and the admin API.
-- [Managed mode (C2)](docs/OPERATIONS.md#managed-mode-c2): `serve --managed`, the bootstrap, node identity and rotation, readiness, ACK and NACK codes, fencing, reconnects and status.
+- [Managed mode (C2)](docs/OPERATIONS.md#managed-mode-c2): `serve --managed`, the bootstrap, node identity and rotation, readiness, ACK and NACK codes, fencing, reconnects and status; the disk cache, staleness limit, allowed roots and readiness endpoint (C3b).
+- [Managed runbook](docs/runbooks/managed.md): installing a managed node, rollouts and rollback, control-plane outages, restarts without the control plane, certificates and troubleshooting.
 - [Known limitations](docs/OPERATIONS.md#known-limitations): the full list.
 
 ## Limits
@@ -254,7 +255,7 @@ The main limits of v0.1.0; the full list with the reasons is in [Known limitatio
 - The access log records `client_ip`, which is personal data, and paths as sent (without the query): set log retention and access accordingly.
 - `timeouts.total_ms` is best effort on Pingora 0.9.1, and WebSocket works over HTTP/1.1 `Upgrade` only (no WebSocket over HTTP/2).
 - Certificate rotation, listener changes, `admin.socket_path` and `telemetry.metrics_address` need a restart, and a reload does not follow a swapped symlink (such as a Kubernetes ConfigMap volume).
-- A managed node (C2) holds its active revision in memory only: restarted while the control plane is unreachable, it serves nothing until it connects. A managed node applies a listener change only after a restart, and node certificates have no revocation list (keep them short-lived). Rollout, rollback, secrets and a disk cache are C3.
+- A managed node restarted while the control plane is unreachable serves its disk cache after a 15 s wait, and only when the TLS files the cached document names are mounted (snapshots carry no secrets). A managed node applies a listener change only after a restart, and node certificates have no revocation list (keep them short-lived).
 
 ## Test
 
```

- [ ] **Step 2: Check**

```bash
grep -c '^## ' docs/runbooks/managed.md
grep -n 'source lease freshness\|maksimal 24 jam\|held in memory only\|No managed unit is shipped' docs/TECHNICAL_DESIGN.md docs/OPERATIONS.md README.md || echo "old wording gone"
bash -n deploy/package.sh
```

Expected: `15`, `old wording gone`, no syntax error. On Linux also run `systemd-analyze verify deploy/vm/gatewayd-managed.service` (it may warn that `/opt/zaaf-gracia/current/gatewayd` does not exist on the build host; no other warning).

- [ ] **Step 3: Commit**

```bash
git add deploy/vm/gatewayd-managed.service deploy/package.sh docs/runbooks/managed.md docs/OPERATIONS.md docs/TECHNICAL_DESIGN.md \
  docs/IMPLEMENTATION_PLAN.md docs/PROJECT_STRUCTURE.md docs/DOCUMENTATION_CHANGELOG.md README.md
git commit -m "docs: managed runbook, managed systemd unit, and C3 offline and staleness wording"
```

---

### Task 15: After C3a merges — real-control-plane cases, the nightly run and the breakpoint

C3b merges second (spec §20). Once C3a is on `main`, merge it, add the two cases that need the real C3a control plane (the readiness-endpoint assertions of spec §16.1 in `test_rollout.py`, and spec §16.2's `incompatible` node for a revision with a limit), run every §16 file, get the 30-minute run green once, and make the breakpoint commit.

**Files:**
- Modify: `tests/integration/test_rollout.py` (C3a's file: one test appended), `tests/integration/test_cp_outage.py` (one test appended), `python/control-plane/tests/fake_node.py` (`GATEWAYD_CAPABILITIES`), `.github/workflows/{control-plane,rust,package}.yml` (only if the merge left `test_rollout.py` out), `docs/IMPLEMENTATION_PLAN.md`, `README.md`

**Interfaces:**
- Consumes: everything in "Interface expected from C3a"; Task 12's `ManagedNode.ready()` and `health_address`; `python/control-plane/tests/fake_node.py` (`FakeNode(port, ca_file, cert_file, key_file, first)`, `hello(node_id, *, capabilities=...)`, `apply_result(node_id, snapshot, *, ack=True)`, `FakeNode.snapshot()`, `FakeNode.no_snapshot(seconds)`, `FakeNode.close()`); C2's `ControlPlane.{create_set, register, publish, nodes, node, call}`.
- Produces: the breakpoint commit `feat: harden managed rollout and offline behavior`.

- [ ] **Step 1: Merge `main` with C3a**

```bash
git fetch --all --prune
git merge --no-ff -m "Merge origin/main (C3a) into feat/managed-rollout-c3" origin/main
```

Expected conflicts and their resolution (`git add` each resolved file by name, then `git commit --no-edit`):
- `.github/workflows/control-plane.yml`: the pytest line must run `test_distribution.py test_fencing.py test_rollout.py test_cp_outage.py test_secret_bootstrap.py`, and the install line must use `--require-hashes --only-binary=:all: -r tests/integration/requirements.lock`.
- `.github/workflows/rust.yml`, `.github/workflows/package.yml`: the `--ignore` list must hold `test_distribution.py`, `test_fencing.py`, `test_rollout.py`, `test_cp_outage.py`, `test_cp_outage_30min.py` and `test_secret_bootstrap.py`.
- `docs/IMPLEMENTATION_PLAN.md`, `docs/TECHNICAL_DESIGN.md`: keep both sides' sentences (C3a changes the C3 `Files` line, E9 and TD §10; C3b the C3 checkbox 3, E2, U4 and TD §8/§11/§22).

- [ ] **Step 2: Check the C3a interface**

```bash
grep -n '"managed_staleness"' python/control-plane/src/gateway_control/distributor/capabilities.py
grep -rn "max_stale_seconds" python/control-plane/src/gateway_control/distributor/*.py | head -5
grep -rn '"/deployment-sets/{set_id}/policy"\|/policy"' python/control-plane/src/gateway_control/*.py | head -3
grep -n "canary" python/control-plane/src/gateway_control/nodes.py | head -3
```

Expected: `managed_staleness` in `NAMES`; the snapshot builder sets `max_stale_seconds`; the policy route exists; registrations take `canary`. If one is missing, stop and report BLOCKED: C3a does not provide what C3b's last cases need.

- [ ] **Step 3: The Python fake node lists 18 capabilities**

In `python/control-plane/tests/fake_node.py`, unless C3a already did it, make the tuple match `apps/gatewayd/src/serve.rs` `CAPABILITIES`:

```python
# What gatewayd 0.2 lists in /v1/status (apps/gatewayd/src/serve.rs CAPABILITIES).
GATEWAYD_CAPABILITIES = (
    "routing", "https_listeners", "upstream_tls", "streams", "jwt", "local_rate_limit",
    "lua_plugins", "reload", "metrics", "log_level", "total_deadline", "upstream_health", "managed",
    "client_ip", "ip_access", "cors", "route_filters", "managed_staleness",
)
```

- [ ] **Step 4: A node without `managed_staleness` is `incompatible` for a revision with a limit**

Append to `tests/integration/test_cp_outage.py`, and add `from fake_node import GATEWAYD_CAPABILITIES, FakeNode, hello` to its imports:

```python
def test_a_node_without_managed_staleness_is_incompatible_for_a_limit(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    """Spec §16.2: a C2 node (13 capabilities) would ignore the limit, so the control plane shows it
    `incompatible` and sends it nothing."""
    set_id = cp.create_set("limited")
    policy = cp.call("GET", f"/deployment-sets/{set_id}/policy").json()
    updated = cp.call(
        "PUT", f"/deployment-sets/{set_id}/policy",
        json={"canary_soak_seconds": policy["canary_soak_seconds"], "max_stale_seconds": LIMIT},
        headers={"If-Match": f'"{policy["version"]}"'},
    )
    assert updated.status_code == 200, updated.text
    cp.register("edge-1", set_id)
    c2 = tuple(name for name in GATEWAYD_CAPABILITIES if name != "managed_staleness")
    cert = ca.issue_client(f"edge-1-{time.monotonic_ns()}", ["zaaf://node/edge-1"])
    fake = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello("edge-1", capabilities=c2))
    try:
        wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 1, 15, "the C2 node connected")
        cp.publish(set_id, document(free_port(), "/run/gateway/admin.sock", [backend("echo-a", echo("echo-a").address)]))
        fake.no_snapshot(3.0)
        node = cp.node(set_id, "edge-1")
        assert (node["compatibility"], node["missing_capabilities"]) == ("incompatible", ["managed_staleness"])
    finally:
        fake.close()
```

- [ ] **Step 5: Readiness-endpoint assertions in `test_rollout.py` (spec §16.1)**

C3a's `test_rollout.py` checks that default nodes take no traffic before promotion through the admin socket; C3b adds the same check on the readiness endpoint. Append this test to `tests/integration/test_rollout.py`, adding any of these imports the file does not have yet: `import httpx`, `import pytest`, `import time`, `from typing import Any`, `from conftest import backend`, `from control_plane import ControlPlane, ManagedNode, document, wait_for`, `from fake_node import FakeNode, apply_result, hello`, `from pki import TestCa`, `from upstreams import free_port`. It uses the file's `cp` fixture (C3a's, as in `test_distribution.py`).

```python
def test_default_nodes_are_unready_on_the_readiness_endpoint_until_promotion(
    cp: ControlPlane, ca: TestCa, echo: Any
) -> None:
    """First publish on a fresh set with a canary: a default node binds no traffic listener and its
    admin socket and readiness endpoint both answer 503 `no_snapshot` until the promotion; then both
    turn ready and the listener serves (C3 spec §16.1, §10.7)."""
    set_id = cp.create_set("first-canary")
    policy = cp.call("GET", f"/deployment-sets/{set_id}/policy").json()
    updated = cp.call(
        "PUT", f"/deployment-sets/{set_id}/policy",
        json={"canary_soak_seconds": 3, "max_stale_seconds": None},
        headers={"If-Match": f'"{policy["version"]}"'},
    )
    assert updated.status_code == 200, updated.text
    created = cp.call("POST", "/node-identities", json={"node_id": "edge-c", "set_id": set_id, "canary": True})
    assert created.status_code == 201, created.text
    cp.register("edge-1", set_id)
    cert = ca.issue_client(f"edge-c-{time.monotonic_ns()}", ["zaaf://node/edge-c"])
    canary = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello("edge-c"))
    node = ManagedNode(ca, "edge-1", cp.port)
    try:
        wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "both nodes connected")
        port = free_port()
        cp.publish(set_id, document(port, node.socket, [backend("echo-a", echo("echo-a").address)]))
        target = canary.snapshot()
        unready = (503, {"ready": False, "reasons": ["no_snapshot"]})
        assert node.ready() == unready
        assert node.request("GET", "/health/ready") == unready
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=2)
        canary.send(apply_result("edge-c", target))
        # Soak 3 s, the monitor's 5 s tick, delivery, then the first prepare and listener readiness.
        wait_for(lambda: node.ready()[0] == 200, 3 + 5 + 7 + 35, "promoted and ready")
        assert node.request("GET", "/health/ready")[0] == 200
        assert httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5).status_code == 200
    finally:
        canary.close()
        node.stop()
```

- [ ] **Step 6: Run every C3 test**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked 2>&1 | grep -E "^test result|FAILED" | grep -v " 0 failed" || echo "all green"
cargo build --release --locked -p gatewayd
.venv-c3/bin/python -m pip install --require-hashes --only-binary=:all: -r python/control-plane/requirements.lock
.venv-c3/bin/python -m pip install --no-deps --no-build-isolation -e python/control-plane
(cd python/control-plane && ../../.venv-c3/bin/python -m pytest -q)
.venv-c3/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
  tests/integration/test_rollout.py tests/integration/test_cp_outage.py tests/integration/test_secret_bootstrap.py
.venv-c3/bin/python -m pytest -q tests/integration \
  --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py \
  --ignore=tests/integration/test_rollout.py --ignore=tests/integration/test_cp_outage.py \
  --ignore=tests/integration/test_cp_outage_30min.py --ignore=tests/integration/test_secret_bootstrap.py
```

Expected: fmt and clippy silent, `all green`, then every Python and E2E run with `0 failed` and no `skipped`. The full E2E run is the one the IMPLEMENTATION_PLAN line asks for.

- [ ] **Step 7: The 30-minute run, once, before the merge**

Locally (about 35 minutes):

```bash
ZAAF_E2E_TIMELINE="$PWD/outage-timeline.json" .venv-c3/bin/python -m pytest -q tests/integration/test_cp_outage_30min.py
```

Expected: `1 passed`; `outage-timeline.json` holds the samples (do not commit it). In CI, the pull request for this branch runs `nightly.yml` because it adds that workflow and the test (its `pull_request` paths): its job `outage-30min` must be green, with the artifact `nightly-outage-timeline`, before the pull request merges.

- [ ] **Step 8: The breakpoint**

In `docs/IMPLEMENTATION_PLAN.md`, tick the four C3 boxes (`- [ ]` → `- [x]`): "Uji canary NACK…", "Matikan CP 30 menit…", "Restart DP ketika CP putus…" and "Uji rollback konten lama…". In `README.md`'s roadmap table, make the C3 and next rows read (whatever C3a left there):

```markdown
| Rollout and offline | C3 canary rollout, rollback, control-plane outage, offline restart from the disk cache, staleness limit | Implemented (C3): see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) |
| Next | E1 CORS, transforms and IP policy | Planned in [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) |
```

```bash
git add tests/integration/test_rollout.py tests/integration/test_cp_outage.py python/control-plane/tests/fake_node.py \
  docs/IMPLEMENTATION_PLAN.md README.md
git commit -m "feat: harden managed rollout and offline behavior" \
  -m "C3 breakpoint: canary rollout and rollback (C3a), disk cache, offline restart, staleness limit, allowed roots and readiness endpoint (C3b); every spec §16 case passes."
```

If Step 1 also touched workflow files by hand, add them by name to this commit.

## Spec coverage

| Spec | Task |
|---|---|
| §10.1 bootstrap additions, new startup failures, L4 | 4 (schema, loader, modes), 5 (`check_directory`), 11 (exit codes, `check --managed`) |
| §10.2 cache files, atomic write, when, load checks | 5 (format, checks), 8 (`snapshot.v1` before the ACK), 2 and 11 (`contact.v1` via the monitor) |
| §10.3 fencing with persisted state | 7 |
| §10.4 startup wait, cache use, cache failure, SIGHUP retry | 8 (client), 11 (wiring) |
| §10.5 first-prepare deadline (N-2) | 10 |
| §10.6 staleness, clock, credentials' own rules | 2, 11 (gate wiring, gauges); 13 (E2E) |
| §10.7 readiness reasons and endpoint | 9, 11; 15 (`test_rollout.py`) |
| §10.8 allowed roots (L3) | 3, 4 |
| §10.9 status, metrics, events, N-7, A20 | 6, 7, 10, 11 |
| §12 node error codes | 4, 5, 11 |
| §13 threat model rows for the node | 3–5, 11; 12 (no secrets in the cache) |
| §14 A3/L4, A11/N-7, A20, A23, A24 (first-snapshot path), N-2, L3 | 4, 7, 10, 3–4 |
| §16.2 routes and credentials, nightly | 13, 15 (`incompatible`, nightly green) |
| §16.3 every row, Rust units | 12; 2–11 |
| §16.1 readiness-endpoint assertions | 15 |
| §17 CI, A5 lock | 13, 15 |
| §18 runbook | 14 |
| §19 C3b wording (TD §8/§11/§22, OPERATIONS, IMPLEMENTATION_PLAN checkbox 3/E2/U4, PROJECT_STRUCTURE, DOCUMENTATION_CHANGELOG, README) | 14 |
| §22 definition of done, breakpoint | 15 |
