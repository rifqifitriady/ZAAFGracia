# ZAAF Gracia — Core gateway V6 (atomic reload + admin socket), V7 (observability + resource protection) and V8 (packaging + v0.1)

Date: 2026-12-13. Status: decisions taken by the owner (2026-12-13) and controller; reviewed by the controller.
Builds on: `main` at 68a521c (V3 merged). V4/V5 are specced in `2026-12-13-core-v4-and-v5-design.md` and being built; U2 (local console) is in flight. Sources: `docs/IMPLEMENTATION_PLAN.md` V6/V7/V8, `docs/TECHNICAL_DESIGN.md` §8, §9, §14, §15, §17, ADR-002/005/006, `docs/PRD.md` FR-09/10/13/30/38, NFR-01..08, 10, `contracts/config/native-v1alpha1.schema.json`.
Scope: V6 and V7 are built in parallel after a small seam change (own plan, worktree and PR each); V8 follows both. U3 (console apply, needs V6), OTel export, `.deb` and E/R tranches are out of scope.

## 1. Decisions

| Decision | Choice |
|---|---|
| Order | V4/V5 merge → seam PR 0 on `main` → V6a ∥ V7 (both branch from the seam) → V6b → V8. Plans may be written earlier; building starts from the seam so V4/V5 never conflict with it. |
| Contract | No schema change. `admin.socket_path`, `telemetry.{metrics_address,log_level}`, `limits.*`, `timeouts.*` and route `total_timeout_ms` already exist. No console contract regeneration. |
| `total_ms` | Applies to normal requests only. WebSocket/SSE/gRPC are exempt and keep `stream_idle_ms`. Best-effort on Pingora 0.9.1: it can overshoot by up to `upstream_header_ms`. README documents this. |
| Access log | Includes `client_ip`. README documents it as personal data (NFR-08) so operators set retention. No schema knob in v0.1. |
| Packaging | Linux amd64/arm64 tarballs with a systemd unit (`Type=notify`) and `install.sh`; Dockerfile built and smoke-tested in CI, not pushed. Ubuntu 24.04 supported. `.deb` deferred. |
| Evidence | The 5-user usability test (NFR-01) and 24-hour soak (NFR-10) are "not measured" in the v0.1 release notes. A short automated soak in CI is allowed. |
| Rate-limit state | A changed policy (different fingerprint) starts with a fresh bucket and emits `state_reset`; same id and fingerprint carries over. |
| JWKS on reload | A new JWKS URL whose first fetch fails is still published; its requests fail closed with 503 `jwks_unavailable`. |
| Admin/metrics bind | Failure is fatal at startup (exit 3). A dev example config with user-writable paths ships. |
| Deferred | Certificate hot rotation and the Pingora `ListenFds` hand-off stay out of v0.1; both documented as deferred. |
| SIGHUP | Gets a handler (unhandled in Pingora 0.9.1, today it kills the process). |
| Admin socket bind | Bound by us via a temp name, then `chmod`, then `rename`, because Pingora's UDS bind deletes whatever file the path names. |
| V6 split | V6a: reloader, admin socket, CLI, drain. V6b: carry-over of V4/V5 state (JWKS caches, buckets, Lua pools) using the V4/V5 `prepare`/publish shape. |

## 2. Shared integration contract

**Seam PR 0** (no behaviour change; merged before V6 and V7 fork):
- `proxy.rs`: empty `RequestCtx` stubs `lifecycle` (V6) and `deadline` (V7), plus `ctx.lifecycle.check_chunk()?` and `ctx.deadline.check()?` calls in the body filters. Implementations live in new `lifecycle.rs` and `deadline.rs`.
- `serve.rs` and `server.rs`: `start_admin()` and `start_telemetry()` stubs called from one place; `build_server` takes an extra-services parameter.
- `capability.rs`: warnings split into `admin_warnings()` and `telemetry_warnings()`.
- `events.rs`: `emit(level, event, fields)`, the one helper for V6 events and V7 level filtering. A `Telemetry` trait object with no-op methods (`reload_result`, `state_reset`, `generation_drained`) lets V6 report without depending on V7.
- `tests/integration/conftest.py`: replace the hard-coded `/tmp/zaaf-e2e-admin.sock` and `127.0.0.1:9090` (lines 57-58) with per-test fixtures: a unique tmp socket path and a free metrics port, no fixed ports or paths.

**Ownership.** V6 owns `/health/*`, `/v1/*`, readiness and shutdown flags, `Snapshot` metadata. V7 owns `/metrics`, the logger and `Observation`. V7 reads the generation through `store.load().generation()`. V4/V5 keep `request_filter` order (route → policy → plugins); V6/V7 add calls only outside that block.

**Merge rules.** Each branch adds its own `Cargo.toml` lines; on merge, resolve `Cargo.toml` by hand and regenerate `Cargo.lock`, never textual-merge it. README status rows and Known limitations are resolved at merge. Rebase the later of V6a/V7 on the earlier; conflicts should be wiring lines only. Collision files: `proxy.rs`, `server.rs`, `serve.rs`, `capability.rs`, `limits.rs`, `lib.rs`, `conftest.py`, `README.md`.

**V4/V5 requests (already sent to their plan writers).** Per-config state (JWKS caches and refreshers, rate-limit bucket tables, Lua bundles and pools) is built in a prepare step from the compiled config before publish, held behind the snapshot rather than in process globals, keyed by id plus a settings fingerprint or content hash, and stops cleanly (refresher cancelled, pool drained) when its last `Arc` drops. The exact type and function names are whatever the merged V4/V5 code defines; V6b adapts to them.

## 3. V6 — atomic reload and admin socket

### 3.1 V6a: reloader, admin socket, drain

Files: `crates/gateway-runtime/src/{snapshot,lifecycle,reload}.rs`, `apps/gatewayd/src/admin.rs`, `tests/integration/{test_reload,test_admin,test_drain}.py`.

**Triggers.** One `Reloader::reload(trigger)`, serialised by a mutex; a second caller gets 409 `reload_in_progress`, and SIGHUP coalesces into one pending re-run. Entry points: `POST /v1/reload` and SIGHUP (handler on a dedicated thread; it only logs its result). `ExecReload=gatewayd reload --socket ...` so `systemctl reload` reports failure. The config path is canonicalised once at startup; reload never takes a path (TD §8).

**Pipeline** (on a reload thread, never a Pingora worker; prepare does blocking DNS and file I/O): load (4 MiB cap, reuse `config_file::load`) → capability gate → `restart_required(active, candidate)` → `Snapshot::prepare(config, generation + 1, &mut staged_registry)` with a 30 s deadline → `SnapshotStore::publish` (existing ArcSwap, strictly increasing) → registry commit and GC → event.
- Generation is process-local and monotonic (a restart resets it to 1; documented). An identical file still publishes a new generation (re-resolves DNS and `ca_file`); `/v1/status` reports `changed:false` from `config_sha256`.
- Failure keeps the old snapshot: every error before `publish` leaves the store untouched and drops staged resources. Prepare runs under `catch_unwind`; a panic is outcome `internal`. Problems carry code, JSON pointer and message only, never values. The last result is kept as `last_apply_error`.
- `RESTART_REQUIRED` rejects the whole reload for any change to listener id, address, protocol, `http2` or TLS cert/key path, and to `admin.socket_path` and `telemetry.metrics_address`. Everything else is hot: routes, backends (including `ca_file`), policies, plugins, `limits`, `timeouts`, `lua_executor`, `log_level`. Replacing certificate contents at an unchanged path is not detected: restart (deferred, see §6).
- `max_in_flight` is frozen at startup today (`server.rs:42`). Keep the process-wide counter and compare against the pinned snapshot's limit in `request_filter`, so reload changes it.
- In-flight requests are never aborted: `new_ctx` pins one `Arc<Snapshot>` per request (keep-alive connections re-pin per request); an upgraded WebSocket keeps its handshake policy (ADR-005, TD §8).

**Retention and drain.** A `GenerationTracker` holds `Weak<Snapshot>` of old generations; `strong_count - 1` approximates pinned requests. With more than 3 old generations live, the oldest gets `drain_deadline = now + 60 s`; after it, `request_body_filter` and `response_body_filter` return an error on the next chunk, closing the stream (idle ones end at `stream_idle_ms`). Event `generation_drained` is emitted.

**Admin socket** (own thread and `httparse`, not a Pingora service):
- Startup: parent directory must exist and not be world-writable. Unlink the path only if it is a stale socket (connect gives `ECONNREFUSED`); if connect succeeds, exit 3 with `ADMIN_UNAVAILABLE`. Bind `path.tmp.<pid>`, `chmod 0660`, `rename` into place; unlink on exit. Group is the process group (`gateway`). Access control is filesystem permissions only (TD §9).
- HTTP/1.1, `Connection: close`, head at most 8 KiB, no request body, 5 s read timeout, at most 8 concurrent connections.
- `GET /health/live` 200. `GET /health/ready` 200 or 503 with `reasons[]`: ready = listeners accepting and snapshot active and not shutting down. The flag flips to 503 at SIGTERM (inside the existing `NoUpgradeShutdown` wrapper), so a load balancer drains during the 55 s grace.
- `GET /v1/status`: version, generation, `config_sha256`, `activated_at`, ready, `shutting_down`, listeners, `retained_generations[{generation,pinned,draining}]`, `last_reload{at,trigger,result,problems[]}`, enforced capabilities. No config values or secrets.
- `POST /v1/reload`: 200 `{generation,previous,changed,warnings}`; 422 `CONFIG_INVALID`; 409 `RESTART_REQUIRED` or `reload_in_progress`; 503 shutting down; 504 prepare timeout. Errors are `application/problem+json` with `code`, `request_id`, `errors[]` pointers (TD §17).
- CLI: `gatewayd reload|status --socket PATH [--output json]`. Exit 0 ok, 1 rejected, 2 usage, 3 unreachable or permission (hint: group membership).
- Admin bind failure is fatal at startup and is part of the readiness probe.

**Testing.** `test_reload.py`: 100 reloads at 100 req/s (NFR-04); configs alternate backend markers, and every access-log line must have `generation`, `route_id` and `backend_id` that agree. `test_admin.py`: endpoints, mode 0660, stale socket reused, non-socket path refused, live socket refused, concurrent reload 409, invalid and restart-required reloads keep the generation, oversize head, slow client, pipelining. `test_drain.py`: 4 reloads with a live WebSocket, then one real 60 s drain; SIGTERM turns readiness 503. Unit tests: `restart_required` diff, tracker with an injected clock.

### 3.2 V6b: state carry-over (after V4/V5 merge)

State lives in a `ResourceRegistry` outside the snapshot, keyed by id plus fingerprint or content hash, and is shared by `Arc` between old and new generations (no double budget during overlap).

| State | On reload |
|---|---|
| Rate-limit buckets (V4) | Kept per policy id when rate, burst and key kind are identical. Changed fingerprint: fresh buckets and `state_reset` (TD §7 explicit rule). Removed policy: dropped after its last pin. |
| JWKS caches (V4) | One cache and refresher per (`jwks_url`, trust fingerprint); keys, fetch time and backoff carry over. A new URL gets a new cache with a bounded 5 s prefetch in prepare; on failure it is still published and fails closed 503. The refresher holds a `Weak` and ends with its cache. |
| Lua pools (V5) | Keyed by bundle id, manifest hash, script hash and executor config. Same key: same pool. Changed: new pool; the old one serves its pinned requests and stops when its last `Arc` drops. Peak threads may exceed `threads` while generations overlap. |
| Round-robin cursors | Reset per snapshot. |
| Pingora upstream pool | Process-global, survives; a changed CA gives a new pool key. |
| Listeners, TLS, access-log queue, metrics | Process lifetime, untouched. |

**Testing.** Bucket survives an unchanged-policy reload and resets on a changed one; JWKS cache survives and a failing new URL yields 503 without rejecting the reload; Lua pool reuse and old-pool shutdown. E2E extends `test_reload.py`.

## 4. V7 — observability and resource protection

Files: `crates/gateway-telemetry/src/{lib,metrics,logs,redaction}.rs` (leaf crate, no Pingora dependency; runtime maps `Decision` and `PluginError` outcomes to metrics), `tests/integration/{test_telemetry,test_overload}.py`, `tests/performance/baseline.py`.

**Observation.** One `Observation` is built in `logging()`; metrics and the access log both consume it. A per-request `StageTimer` stamps start, routed, policy, plugin and `upstream_peer` returned.

**Metrics** (Prometheus text 0.0.4, in-house registry with atomics and fixed buckets, no new dependency). Served by a Pingora `ServeHttp` service on `telemetry.metrics_address`: plain HTTP, `GET /metrics` only (405 otherwise), no auth; a non-loopback address logs a `METRICS_EXPOSED` warning. Bind failure is fatal (exit 3, `METRICS_UNAVAILABLE`) and part of the readiness probe.
- Request count by route, status class, error; request duration by route; stage duration with sub-ms buckets (`pre_upstream` = start to `upstream_peer` returned, the NFR-02 internal p99 definition, TD §15); upstream response time by backend.
- `in_flight`, `overload_rejections_total`, `active_streams`, `generation`, `retained_generations`, `reload_total{result}`, `last_reload_timestamp_seconds`, `access_log_dropped_total`, `build_info`, `process_resident_memory_bytes`, `process_open_fds` (read from `/proc` at scrape).
- V4/V5 series: auth rejections by route and reason, rate-limited by route, plugin failures by route and code, executor queue depth, JWKS age by policy.
- Cardinality: labels are config ids or closed enums only; unmatched route is `_none`; cap 1024 series with overflow to `_other`; removed-route series pruned after retention. Never path, query, IP, token or subject.

**Access log.** Keeps today's fields (`ts_ms`, `request_id`, `generation`, `listener_id`, `method`, `path`, `route_id`, `backend_id`, `upstream`, `status`, `error`, `duration_ms`) and adds `schema:1`, `protocol`, `tls`, `client_ip`, `bytes_in`, `bytes_out`, `upstream_status`, `upstream_ms`, `stage_ms.pre_upstream`, `policy` and `plugin` outcomes, `deadline_exceeded`. `path` is cut at 512 bytes; no query, headers or body. `log_level`: `error` = gateway-generated 5xx only; `warn` = also non-2xx/3xx and events; `info` = every request (default); `debug` = adds diagnostics, never secrets. `redaction.rs` is the single place that builds loggable strings. A small JSON `log` sink captures Pingora's own output and must not emit `request_summary` (it prints method and path).

**`total_ms`** (best-effort, no Pingora patch). Effective deadline = route `total_timeout_ms`, else `timeouts.total_ms`; 0 = off; non-stream requests only. In `request_filter` store `ctx.deadline` and set the downstream write timeout to the remaining time; in `upstream_peer` set connect, total-connection and read timeouts to `min(configured, remaining)`; check the deadline in `request_body_filter`, in `response_filter` (before headers: 504 `deadline_exceeded`) and in `response_body_filter` (after commit: error, connection closed, logged). Overshoot: a stall after the first response chunk lasts up to `upstream_header_ms`, because the peer read timeout is fixed before the request is sent. Remove the `total_ms`, `log_level`, `metrics_address` `NOT_ENFORCED` warnings.

**Resource protection.** `max_in_flight` 503 `overloaded`, reload-aware (§3.1) and counted; header and body caps unchanged, now counted; slow client bounded by the write timeout and, where Pingora supports it, `min_send_rate`; slow upstream bounded by `total_ms` plus existing timeouts; every queue bounded (access log 4096, Lua queue from V5, series cap, V4 keyed-state cap); scrape safe (one connection at a time, 2 s timeout, cost O(series)); log or collector failure never changes readiness (TD §15).

**Testing.** `test_telemetry.py`: canary credential in header, query and body must not appear in stderr, `/metrics`, `/v1/status` or any apply error; metric names, label sets and cardinality cap; level filtering. `test_overload.py`: `max_in_flight`, slow client, slow upstream, `total_ms` 504 and overshoot bound, unread stderr pipe (drops counted, still ready), low `ulimit -n`. `baseline.py`: constant-rate generator (default `oha -q 1000`, 1000 req/s for 15 min, 100 routes, 4 vCPU/4 GiB lab) writes raw JSON, versions and an RSS/fd trend; results are compared against NFR-02/03 and failures are published, not hidden.

## 5. V8 — packaging and release v0.1

Files: `deploy/vm/{install.sh,uninstall.sh,gatewayd.service}`, `deploy/Dockerfile.gatewayd`, `.github/workflows/release.yml`, `docs/runbooks/{vm,upgrade,rollback,release}.md`, a dev example config with user-writable paths.

**Artifacts** (built natively per arch on the existing runners): `zaaf-gracia-0.1.0-linux-{amd64,arm64}.tar.gz` (`bin/gatewayd`, `deploy/vm/*`, `examples/standalone/*`, `plugins/lua/add-header`, LICENSE, runbooks), `SHA256SUMS`, a CycloneDX SBOM per arch, a build attestation. The Dockerfile runs non-root with a read-only filesystem, a `gatewayd status` healthcheck and the 60 s drain (TD §14); CI builds and smoke-tests it and does not push it. Support matrix: Ubuntu 24.04 (OpenSSL 3, glibc 2.39); older glibc needs the container.

**VM layout.** `install.sh` (root, idempotent): system user and group `gateway` (nologin); `/opt/zaaf-gracia/releases/<ver>/gatewayd` with a `current` symlink (binary rollback = flip symlink and restart); `/etc/gateway` 0750 `root:gateway`, config 0640 and never overwritten (seeded only if missing); `/var/lib/gateway`; `gatewayd check` before enable and start. `uninstall.sh` keeps `/etc/gateway`, `/var/lib/gateway` and the user unless `--purge`. The gateway never runs as root.

**Unit.** `User/Group=gateway`; `ExecStartPre=gatewayd check`; `ExecReload=gatewayd reload --socket /run/gateway/admin.sock`; `KillSignal=SIGTERM`, `TimeoutStopSec=75`; `Restart=on-failure`, `RestartPreventExitStatus=1 2`; `RuntimeDirectory=gateway` mode 0750, `StateDirectory=gateway`; `LimitNOFILE=65536`; `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, empty `CapabilityBoundingSet`. `Type=notify`: the readiness thread sends `READY=1` to `NOTIFY_SOCKET` itself (no new dependency), so `systemctl start` returns when listeners accept. Cert and CA paths must be absolute (README).

**Release.** `docs/runbooks/release.md` checklist: `main` green on both arches; V4-V7 merged; README status and Known limitations re-verified against code; changelog; the V7 baseline and the 100-reload run archived; clean-VM run on both arches by someone who did not write it; security review of admin socket, `install.sh` and unit; known limits and performance envelope stated as measured; usability test and 24 h soak listed as "not measured". Steps: release PR → merge → signed tag `v0.1.0` → `release.yml` (same fmt, clippy, test and e2e as `rust.yml`, then package, checksum, SBOM, attest, `gh release create --draft`; `contents: write` only in the publish job; actions pinned by SHA) → owner verifies on clean VMs → owner publishes. A bad release is deleted before publish; after publish, ship v0.1.1, never retag. Workspace version is already `0.1.0`.

**Testing** (scripted, both arches): clean install, restart, reload via `systemctl reload`, SIGTERM drain at most 60 s within the 75 s margin, binary rollback, uninstall keeps data, `--purge` removes it, plus the protocol and integration suites (NFR-07).

## 6. Out of scope and risks

- Out of scope: certificate hot rotation (`TlsAccept` callback, separate capability); `ListenFds` hand-off (Pingora keeps `listen_fds()` private, its upgrade path chmods the receiving socket 0666 and is Linux-only; today a bind race ends in `LISTENER_UNAVAILABLE`, exit 3; revisit with zero-downtime upgrade); OTel export; `.deb`/`.rpm`; registry push; U3; managed-mode (C/K) features; JWT/Lua changes beyond carry-over.
- Source-document notes: IMPLEMENTATION_PLAN V8 and ACCEPTANCE_MATRIX NFR-01 call for a recorded 5-user test, and PRD §9 wants repeatable evidence for a stable release. The owner decision overrides for v0.1: it is a pre-1.0 release with those items "not measured", and NFR-01 stays open in the matrix. NFR-10 is mapped to H1, not V8. PRD FR-13 lists a total timeout without a stream rule; streams are exempt by owner decision. TD §9 says `status` shows "revision"; v0.1 reports the local generation (ADR-005).
- Risk: prepare can block on DNS; mitigated by the reload thread and 30 s deadline, but a hung resolver thread leaks until it returns.
- Risk: overlapping generations hold two Lua pools or refreshers; peak memory counts against NFR-03.
- Risk: a drain bites only at the next chunk; an idle upgraded WebSocket outlives 60 s until `stream_idle_ms`. `Weak`/`strong_count` pin counts are approximate.
- Risk: SIGHUP used to kill the process; release note.
- Risk: hand-written admin HTTP parser; kept to `httparse` with oversize, slow-loris and pipelining tests.
- Risk: `total_ms` is best-effort; the README must state the overshoot to avoid repeating the `NOT_ENFORCED` problem.
- Risk: `client_ip` in logs is personal data; README states retention is the operator's job.
- Verify before coding in Pingora 0.9.1: SIGHUP is default-fatal; body filters fire for upgraded WebSocket frames and an `Err` from `response_body_filter` closes cleanly; the peer `read_timeout` is per read; `set_min_send_rate` support per protocol; accept-loop behaviour on `EMFILE`; `ServeHttp` works for `/metrics`; `Server::run` returns after shutdown (so the socket can be unlinked); `ldd` of the release binary per arch.
- Risk: V8 tests only run after V4-V7; V6b slipping delays the release.

## 7. Definition of done

Per sub-project (V6a, V6b, V7): unit and e2e tests pass locally and on Linux amd64/arm64 CI; README status rows and Known limitations state exactly what is enforced; no new `NOT_ENFORCED` claim left behind; final whole-branch review clean. V8: the release checklist is complete with every unmeasured item listed as "not measured"; clean-VM runs pass on both arches; owner verifies the draft release before publishing.
