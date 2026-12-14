# E3: upstream health, ejection and circuit breaker — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A backend may carry an optional `health` block. Active probes and passive outlier detection then take a failing endpoint out of traffic and bring it back through a bounded half-open phase. A route skips a backend with no usable endpoint, and answers 503 `no_healthy_upstream` only when every one of its backends is down. No retry is added.

**Architecture:**
- **Config.** `gateway-config` gains the schema-driven `BackendHealth` model, range and pattern checks, and a resolved `CompiledHealth` with every default applied.
- **State.** A new `gateway-runtime/src/health/` module holds a pure per-endpoint state machine (`EndpointState`, injected clock and jitter). The state is shared by `Arc` across generations and carried over by a hashed endpoint key, as `PolicySet::carry_over` does for policy state.
- **Selection.** A per-backend `HealthSelector` keeps a cached, versioned selection view: usable endpoints, half-open admission and the `max_ejected_percent` cap. `Snapshot::pick` skips a backend without a usable endpoint and renormalises the route weights over the rest.
- **Probes.** One process-wide `upstream-health` thread runs one probe task per endpoint with `active` health, under a 64-permit semaphore. It mirrors `JwksRefreshers`: a task holds its endpoint state by `Weak` and ends when the state is dropped.
- **Request path.** `RequestCtx` carries a `HealthTicket`. The final try's outcome is recorded at the response head or in `fail_to_proxy`. The ADR-019 stale-connection signal stays neutral.
- **Observability.** Metrics, events, `/v1/status` and `gatewayd status` report the result.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (OpenSSL), tokio 1.54.2 (`net`, `rt`, `sync`, `time`, plus `io-util` for `gateway-runtime`, already in the lock), `arc-swap`, `async-trait`. Python 3 pytest E2E with `httpx` (venv `/private/tmp/claude-501/-Users-dwicompany-Github-rifqifitriady-ZAAF-Gracia/63ae39c6-e544-4024-9422-5359c97ea759/scratchpad/venv-e2e-v3`). Console contract: `json-schema-to-typescript` through `pnpm gen:types`, Ajv 8.20.

**Base:** `main` at `4d8a3d0` (the spec's owner amendment), work on branch `e3-upstream-health`. Spec: `docs/superpowers/specs/2026-12-14-upstream-health-e3-design.md`.

## Global Constraints

- **Toolchain:** Rust `1.99.1`, `pingora = "=0.9.1"` (OpenSSL), `Cargo.lock` committed, every command uses `--locked`. No new package enters `Cargo.lock`. The only manifest change is the tokio feature `io-util` on `gateway-runtime`'s normal dependency; features are not recorded in the lock, and tokio's `io-util` adds only `bytes`, which is already locked.
- **macOS build environment** (every `cargo` command): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake`.
- **Detection:** active probes **and** passive outlier detection, each optional per backend. A backend without `health` behaves exactly as today.
- **Contract:** schema change: optional `health` object on `$defs/backend`. Every sub-object is `additionalProperties: false`. Defaults are applied by `compile_config` and written as `default` annotations in the schema (annotation only; Ajv keeps `useDefaults` off). `health` must contain `active`, `passive` or both (`anyOf` of two `required` clauses). `apps/web-console/src/contract/native-config.ts` is regenerated with `pnpm gen:types`, and `pnpm check:types` (the console drift check) stays green. No console form changes.
- **Fields** (under `/spec/backends/{i}/health`; type, min, max, default):
  - `active.interval_ms` integer 1000–300000, default 5000.
  - `active.timeout_ms` integer 100–60000, default 1000, and `<= interval_ms`.
  - `active.healthy_threshold` integer 1–10, default 2.
  - `active.unhealthy_threshold` integer 1–10, default 3.
  - `active.path` string, length 1–256, pattern `^/[!-"$-~]{0,255}$`. Absent means a TCP connect probe (plus the TLS handshake on a TLS backend).
  - `active.expected_status.min` / `.max` integer 100–599, defaults 200 / 399, `min <= max`.
  - `active.host` string, length 1–255, pattern `^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$`. It never changes SNI or the verified name.
  - `passive.consecutive_failures` integer 1–100, default 5.
  - `passive.ejection_ms` integer 1000–3600000, default 30000, `<= max_ejection_ms`.
  - `passive.max_ejection_ms` integer 1000–3600000, default 300000.
  - `passive.half_open_requests` integer 1–100, default 1.
  - `max_ejected_percent` integer 0–100, default 100.
- **Validation errors** (`{code, pointer, message}`, messages never echo values; pointers relative to `/spec/backends/{i}/health`):
  - Unknown key: `UNKNOWN_FIELD`, at the key, with the existing parser message.
  - Wrong JSON type: `INVALID_VALUE`, at the field, with the existing parser message.
  - Neither `active` nor `passive`: `SCHEMA_VIOLATION` at `/spec/backends/{i}/health` itself, `must set active, passive or both`.
  - Integer out of range: `SCHEMA_VIOLATION` at the field, `must be between {min} and {max}`.
  - `path`/`host` length or pattern: `SCHEMA_VIOLATION` at the field, with one of `length must be between 1 and 256` (or `1 and 255`), `must start with / and contain only visible ASCII characters other than #`, `must be a DNS name or IPv4 address with an optional port`.
  - `timeout_ms > interval_ms`: `INVALID_VALUE` at `/active/timeout_ms`, `timeout_ms must not exceed interval_ms`.
  - `expected_status.min > max`: `INVALID_VALUE` at `/active/expected_status/min`, `min must not exceed max`.
  - `ejection_ms > max_ejection_ms`: `INVALID_VALUE` at `/passive/ejection_ms`, `ejection_ms must not exceed max_ejection_ms`.
  - `host` port 0 or above 65535: `INVALID_VALUE` at `/active/host`, `port must be between 1 and 65535`.
  - Range, length and pattern checks live in `structure.rs`; the four cross-field checks live in `compile.rs`.
- **Initial state:** a new endpoint (startup, new endpoint, or reset by reload) starts **healthy**. A reload or restart never opens a 503 window while the first probes run.
- **All excluded:** 503 `no_healthy_upstream` is decided in `upstream_peer` before any upstream I/O, only when **every** backend of the route has no usable endpoint. No retry after a request was sent.
- **Route backend weights** (owner decision 2026-12-14): the weighted backend pick skips a backend with no usable endpoint and picks among the route's remaining backends, with weights renormalised over those that have a usable endpoint. This is selection before any upstream I/O, not a retry, so it is safe for every method. A backend without `health` always counts as usable. Each backend is tried at most once per request.
- **Retry:** E3 adds none. ADR-019 stays exactly as it is. A try that ends with the stale-connection signal is neutral for passive detection. There is no new `set_retry(true)` path and no change to `ServerConf.max_retries`. The retry keeps using `retry_peer` even if the endpoint was ejected in between.
- **Probe thread:** one process-wide `upstream-health` thread with a current-thread tokio runtime (same shape as `jwks-refresh`), never a Pingora worker. `HealthProbes::start()` runs at `serve` startup unconditionally (idle without probes). Failure to build the thread or runtime is fatal: exit 3, code `HEALTH_UNAVAILABLE`.
- **Probe bound and timing:**
  - A semaphore of `MAX_PROBES_IN_FLIGHT = 64` permits. A probe takes a permit before connecting, and `timeout_ms` starts after the permit is held.
  - A task that cannot get a permit within its `interval_ms` skips that round. No outcome is recorded (a skip never changes health), and `probes_total{result="skipped"}` counts it.
  - The first probe starts at a uniform random offset in `[0, interval_ms)`. Each later probe starts `interval_ms × U[0.9, 1.1]` after the previous one finished. Probes of one endpoint never overlap.
  - One task per endpoint with `active` health. A state carried over into several generations has exactly one task. When the last generation holding the state is dropped (on the janitor), the task ends within 1 s, aborting a probe in flight and closing its connection.
- **Probe connection:**
  - The address is the socket address resolved at prepare (no DNS on the probe path).
  - Each probe opens a fresh connection through Pingora's connectors, never taken from or returned to the proxy's pool.
  - HTTP probe: `GET {path}`, `Host` per §4.4, `User-Agent: zaaf-gracia-health/{version}`, no body. HTTP/1.1 with `Connection: close` for `HTTP1` backends; HTTP/2 (ALPN `h2` over TLS, prior-knowledge h2c in plaintext) for `HTTP2` backends. The response head is read (8 KiB cap), the body is never read, and the connection is closed.
  - `Host` (§4.4): `active.host`; else the backend's `tls.server_name` on a TLS backend; else the endpoint's `host:port` as written in `address`.
  - TLS: SNI and verified name are `server_name`, trust is the `ca_file` bundle or the system store, and verification is always on.
  - Success: a TCP probe connected (plus a verified handshake on TLS) within `timeout_ms`, or an HTTP probe got a head whose status is within `expected_status`. Anything else is a failure with `cause` `connect`, `timeout`, `tls` or `status`.
  - Probes bypass policies, Lua, `max_in_flight`, the access log and `requests_total`.
- **State machine** (pure, injected clock and jitter):
  - **Active.** `healthy → unhealthy` after `unhealthy_threshold` consecutive probe failures. `unhealthy → healthy` after `healthy_threshold` consecutive successes. A success resets the failure streak and vice versa.
  - **Passive.** In `healthy`, a failure counts and a success resets the count to 0; reaching `consecutive_failures` ejects.
  - **Ejection.** If `now − recovered_at >= max_ejection_ms`, `n` resets to 0 first. Then `n += 1`, `d = min(ejection_ms × 2^(n−1), max_ejection_ms)` and `until = now + min(round(d × U[0.9, 1.1]), max_ejection_ms)`.
  - **Half-open.** At `now >= until` the endpoint becomes `half_open{budget = half_open_requests}`, evaluated lazily by the next selection. The **first** recorded outcome decides: success → `healthy` (counter 0, `recovered_at = now`); failure → ejected again with `n + 1`. Later half-open outcomes are ignored.
  - **`ejected_at`** is set on every transition into active `unhealthy` or passive `ejected`.
  - **Usable** means `active` healthy (or absent) and `passive` healthy (or absent). A half-open endpoint with budget is admittable; one without is excluded. Half-open admission requires `active` healthy.
- **Selection** (backend with `health`, after the route's weighted backend pick):
  - The excluded set `E` is the endpoints that are unhealthy, ejected, or half-open without budget.
  - `cap = floor(N × max_ejected_percent / 100)`. If `|E| > cap`, the oldest `ejected_at` (ties: lowest index) return to the usable set until `|E| = cap`. They get normal traffic, but their outcomes are not recorded.
  - An admittable half-open endpoint (lowest index) gets the request and one budget unit. Otherwise weighted round-robin runs over the usable endpoints with their configured weights. With neither, the backend is skipped.
  - `NO_HEALTHY_UPSTREAM` never sends a byte. Its access-log line has the backend id, `upstream: null`, `status: 503` and `error: "no_healthy_upstream"`.
- **Passive outcome per request**, for its **final** try, recorded only when the request reached `upstream_peer` on a backend with `passive`:
  - A head with status 100–499 is a success, recorded in `upstream_response_filter`.
  - 500–599 is a failure, `status_5xx`.
  - `upstream_unavailable` is a failure, `connect`; `upstream_tls` is `tls`; `upstream_timeout` is `timeout`.
  - Neutral: `deadline_exceeded`, `upstream_invalid`, a client gone before the head, errors after the head, and a try ending with the ADR-019 stale signal. Dropping the ticket without an outcome returns its half-open unit.
- **Reload:**
  - The key is `(backend id, address as written, ordinal among equal addresses, resolved socket address, protocol, tls block, health block)`, hashed. The weight is not part of it. A matching key shares the previous `Arc<EndpointState>`; otherwise the endpoint starts fresh and healthy.
  - A reset is reported as one `state_reset` per endpoint of the new configuration that has `health`, whose backend id had `health` before, and whose key matched nothing: `{"kind":"upstream_health","id":"<backend id>","endpoint":"<address>"}`. A new backend, or one gaining or losing `health`, is not a reset.
  - Probe tasks are registered only after publish. Health config is hot. `/v1/status` reports the active generation only.
- **Metrics:**
  - `gatewayd_upstream_endpoint_healthy{backend,endpoint}` gauge: 1 when usable, else 0 (a cap-returned endpoint reports 0). Read at scrape, active generation, backends with `health` only. It is rendered after the stored families: at most `MAX_SERIES − (series already rendered) − 1` endpoint series in backend-id then configuration order, and the rest fold into one `{backend="_other",endpoint="_other"}` series holding the number of usable endpoints among them.
  - `gatewayd_upstream_ejections_total{backend,reason}` counter, `reason` `active`|`passive`; a re-ejection from half-open counts.
  - `gatewayd_upstream_probe_duration_seconds{backend}` histogram over `DURATION_BUCKETS`; a timed-out probe is observed at its timeout.
  - `gatewayd_upstream_probes_total{backend,result}` counter, `result` `success`|`failure`|`skipped`.
  - The counters and the histogram use the shared `slot` budget (`backend="_other"` overflow, pruned by `retain_backends`). The whole scrape stays within `MAX_SERIES` (1024).
  - `no_healthy_upstream` gives `requests_total{error="no_healthy_upstream"}` and no `upstream_responses_total` sample.
- **Events** (bounded event queue):
  - `endpoint_ejected` at `warn` with `backend`, `endpoint`, `reason` and `cause`; for passive also `ejection_ms` (jittered) and `ejections` (`n`).
  - `endpoint_recovered` at `info` with `backend`, `endpoint` and `reason`.
  - No event on entering half-open; a probe outcome that changes nothing logs nothing.
- **`/v1/status`:**
  - New array `upstream_health: [{"backend","endpoints","healthy","half_open","ejected","excluded"}]` for each backend with `health` in the active generation, empty when none. `ejected` counts unhealthy or ejected endpoints; `excluded` counts those given no traffic after the cap. No addresses.
  - `gatewayd status --output text` prints one line per backend.
  - Upstream health never changes `/health/ready`.
- **Test hygiene:**
  - Unit tests drive the state machine with an injected clock and jitter, never sleeping.
  - E2E tests poll instead of sleeping fixed times wherever an outcome can be polled, and assert with generous upper bounds; they must stay robust on slow Linux arm64 CI. Upstreams bind port 0 and `metrics_address` is `127.0.0.1:0`.
  - `tests/integration/test_upstream_retry.py` stays green **unchanged**.
- **Commits** end with exactly `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Each commit adds only the files its task names; never `git add -A`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/`.

## Pingora 0.9.1 facts this plan relies on

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/`. These answer the spec's §10 "verify before coding" list.

- **Upstream I/O starts after `upstream_peer`.** `proxy_to_upstream` calls `upstream_peer` first, and an `Err` returns at once (`pingora-proxy-0.9.1/src/lib.rs:410-413`). The retry loop (`lib.rs:1280-1311`) stops on `!error.retry()` and hands the final error to `fail_to_proxy` (`lib.rs:1347`). A 503 decided there sends nothing upstream. `Error::explain` creates errors with retry decided false; the plan still calls `set_retry(false)`.
- **Which callback sees what.**
  - A failure to get a connection reaches `fail_to_connect` (`lib.rs:479-483`), not `error_while_proxy`. That covers a refused connect, a connect timeout and a TLS handshake or verification failure of a new connection (`TLSHandshakeFailure`, `InvalidCert`).
  - A failure on an established session goes to `error_while_proxy` (`lib.rs:470-477`).
  - Either way the final error reaches `fail_to_proxy`. The plan records failures there, from `classify`'s code, so it does not matter which callback saw the error first.
- **The head is seen before later failures.** `upstream_response_filter` runs from `upstream_filter` on `HttpTask::Header` (`lib.rs:486-500`), when the response head arrives. A body error after it reaches `error_while_proxy`/`fail_to_proxy` later, so recording the outcome at the head and taking the ticket makes post-head errors neutral.
- **Fresh connections for probes.**
  - `TransportConnector::new_stream` says "No connection is reused" (`pingora-core-0.9.1/src/connectors/mod.rs:216-219`); it performs TLS with the peer's SNI and `options.ca` when the peer is TLS.
  - `connectors::http::Connector::get_http_session` with an h2-only ALPN reuses only sessions released back into its own pool (`connectors/http/mod.rs:106-131`). The prober never releases one, and Pingora's default `max_h2_streams` is 1 (see `proxy.rs`'s `RetryFacts` comment). The probe connector is never the proxy's.
- **Per-connect CA and SNI.** `HttpPeer::new(addr, tls, sni)` with a non-empty SNI turns verification on, and `peer.options.ca` sets the trust roots per connect. This is what `proxy.rs` does today, and `jwks_refresh.rs` does it for its own fetches.
- **h2c and HTTP/2 heads.**
  - A plaintext `HttpPeer` with `ALPN::H2` speaks prior-knowledge h2c (comment in `proxy.rs` `upstream_peer`).
  - `Http2Session::sanitize_request_header` fills `:authority` from the `Host` header (`protocols/http/v2/client.rs:101-125`).
  - The h2 connection is driven by a task spawned on the current runtime (`connectors/http/v2.rs:650-659`), which ends when the session's `SendRequest` handles are dropped. Dropping a probe future therefore closes its connection: for a raw stream directly, for h2 through the driver task.
- **HTTP/1 head cap.** Pingora's HTTP/1 client accepts response heads up to 1 MiB (`MAX_HEADER_SIZE = 1048575`, `protocols/http/v1/common.rs:30`). The HTTP/1.1 probe therefore writes its request and reads the head itself on the raw stream to enforce 8 KiB.
- **TLS error types.** A handshake or verification failure is `TLSHandshakeFailure`, `InvalidCert`, `HandshakeError` or `TLSWantX509Lookup`; a slow handshake is `TLSHandshakeTimedout`. `proxy.rs` `classify` and `jwks_refresh.rs` `fetch_from` map them the same way.

## Plan decisions beyond the spec text

Reviewers should check these against the spec rather than treat them as defects:

1. **The owner amendment supersedes §10's out-of-scope bullet** "skipping unhealthy backends at route level". The route pick skips a backend without a usable endpoint (§1, §4.2 step 4).
   - The fallback draws from a **separate counter** in `WeightedCursor` (`next_index_among`). Re-using the main counter would make the fallback pick alias with the main rotation: a simulation of refs a(down,1)/b(1)/c(2) gave b:c = 33:267 instead of 1:2. With its own counter, 300 picks give exactly 100:200.
   - The 503's access-log `backend_id` is the backend the route's weighted pick chose first.
2. **The carry-over key includes the backend's connection-pool key**: the hash of backend id and the CA certificates of `ca_file`, as `snapshot.rs` `pool_keys`. A `ca_file` whose contents changed at the same path then resets the endpoint, so its probe never keeps verifying against the old trust roots. §6 says "tls block"; this reads it as the TLS settings including the loaded trust roots.
3. **The HTTP/1.1 probe uses a raw `TransportConnector` stream** to enforce the 8 KiB head cap (see the Pingora facts). The HTTP/2 probe uses Pingora's h2 client, so its head is bounded by h2's header-list limit, not by 8 KiB. The README says so.
4. **Registration claims a one-shot cancel receiver.**
   - `HealthProbes::add` receives `Weak` states. A task starts only if it can take the state's cancel receiver (`EndpointState::take_probe_cancel`), so a carried state registered again by a later generation is ignored. This replaces the pointer-keyed dedup set of `JwksRefreshers`.
   - The receiver's sender lives in the state: dropping the state wakes and ends the task at once.
   - The state's final drop normally runs on the janitor with its generation. It can run on the health thread if the last generation is dropped exactly while the scheduler holds a temporary `Arc` (claiming the receiver or recording a probe). That drop joins nothing and does no I/O.
5. **A skipped round asks for a permit again at once**: the wait for the permit was that round's interval. After a probe that ran, the next one starts `interval × U[0.9, 1.1]` after it finished.
6. **Half-open bookkeeping uses an epoch per half-open period under the endpoint's mutex**, not a bare atomic. Taking a unit, returning one and the first-outcome-decides rule are O(1) under that mutex (no I/O, no `.await`), as §4.2 requires of the lock. A ticket carries the epoch; an outcome or a returned unit from an earlier period is ignored.
7. **Selection view.** `HealthSelector` keeps the view in an `ArcSwap`, so the common path is one atomic load plus one version load per endpoint. A view is stale when a member's version changed or the earliest ejection expiry passed (`recheck_at`), because half-open is entered lazily (§4.1). It is rebuilt under a per-backend `Mutex`.
8. **A passive ticket exists only for a backend with `passive`.** A backend with only `active` never records request outcomes. An endpoint returned to traffic only by the cap gets no ticket.
9. **`gatewayd status` text** lives in `admin_client.rs` (new `status_lines`), where the existing status printer is. §9 names `output.rs`, which only prints problems.
10. **Console type generation.**
    - `scripts/gen-types.mjs` gives the health sub-objects stable titles (`BackendHealth`, `ActiveHealth`, `ExpectedStatus`, `PassiveHealth`).
    - It deletes `health.anyOf` before generating. Kept, it turns `BackendHealth` into `{[k: string]: unknown} & {...}`, which was checked with the repo's generator. Ajv and Rust still enforce the `anyOf`.
    - A Vitest case proves Ajv accepts the block and reports its pattern errors.
11. **Metrics API.**
    - The two-label source is `Metrics::register_pair_gauge(name, help, (label, label), read)`.
    - "Series already rendered" is the stored label sets (`Metrics::series()`) plus the rows of the one-label scrape-time gauges rendered before it.
    - The fold row's value is the sum of the folded values, which for a 0/1 gauge is the number of usable endpoints among them.
12. **`python/local-console/tests/test_apply_real_gateway.py` pins the exact `/v1/status` key set** and runs against the real `gatewayd` in the `local-console` CI workflow, whose paths include `apps/gatewayd/**` and `crates/**`. It gains `upstream_health`. The console itself relays only its listed `STATUS_FIELDS`, so nothing else changes there.
13. **E2E measurement choices.**
    - The 64-probe bound is measured with a new single-threaded `HangServer`, which handles closed connections before accepting new ones in each pass. A thread-per-connection server notices a close up to one poll late and could count 65.
    - The no-starvation p99 is compared in the same process, before and after a reload adds the hanging backend, with a 5 ms absolute slack on top of 2× baseline for scheduler noise on CI.
14. **`ExpectedStatus` is the serde struct name** of `active.expected_status`, matching the generated TypeScript title.
15. **Equal addresses share one gauge series.** §7 makes `endpoint` the configured `address`, and §6 allows two endpoints with the same address. Emitting both would repeat a label set, which makes Prometheus reject the whole scrape. Such endpoints share one row whose value is the number of usable ones among them, the same rule as the `_other` fold.
16. **The probe peer has no read or write timeout,** only connect and TLS timeouts of `timeout_ms`. The scheduler's `timeout_ms` bounds the whole probe, so a hanging head is always `cause: "timeout"` and is observed at exactly `timeout_ms`; a Pingora read timeout racing it could report `connect` instead.
17. **`ControlledServer` in `down` also resets requests on connections it accepted earlier.** Closing a listening socket does not close accepted keep-alive connections.

## File map

| File | Responsibility | Task |
|---|---|---|
| `contracts/config/native-v1alpha1.schema.json` | `$defs/backend/properties/health` | 1 |
| `apps/web-console/scripts/gen-types.mjs`, `apps/web-console/src/contract/native-config.ts` (regenerated), `apps/web-console/src/schema/schemaCheck.test.ts` | Contract types and Ajv check | 1 |
| `crates/gateway-config/src/{model,structure,compile,lib}.rs` | `BackendHealth` model, checks, `CompiledHealth`, `CompiledEndpoint::address` | 1 |
| `crates/gateway-config/tests/{parse,compile}.rs` | Every §2 bound and error row | 1 |
| `examples/standalone/gateway-health.json` (new), `crates/gateway-runtime/tests/runtime.rs` | Example, servable | 1 |
| `crates/gateway-runtime/src/health/mod.rs` (new) | Shared types, `UpstreamHealth` carry-over, `report`, `NO_HEALTHY_UPSTREAM`, test helpers | 2, 4, 5, 7 |
| `crates/gateway-runtime/src/health/state.rs` (new) | `EndpointState` state machine, `Jitter`, `SplitMix` | 2 |
| `crates/gateway-runtime/src/health/select.rs` (new) | `HealthSelector`, cap, half-open, `HealthTicket` | 3 |
| `crates/gateway-runtime/src/weighted.rs` | `next_index_among` | 4 |
| `crates/gateway-runtime/src/snapshot.rs` | `health()`, `pick` → `Result`, `NoHealthyUpstream`, `prepare_after` health resets; `probe_targets` | 4, 9 |
| `crates/gateway-runtime/src/{generation,reload}.rs` | `Reset::endpoint`, `upstream_health` reset lines; registration after publish | 4, 9 |
| `crates/gateway-runtime/tests/health.rs` (new), `tests/{runtime,tls,reload}.rs` | Snapshot, failover, carry-over, probe targets, reload | 4, 9 |
| `crates/gateway-runtime/src/health/registry.rs` (new), `events.rs` | `HealthProbes`, `ProbeTarget`, `Prober`; `Telemetry::upstream_ejection/upstream_probe` | 5 |
| `crates/gateway-runtime/src/health/probe.rs` (new), `crates/gateway-runtime/Cargo.toml` | `PingoraProber`; tokio `io-util` | 6 |
| `crates/gateway-runtime/src/proxy.rs` | Ticket, passive outcomes, stale signal, 503 | 7 |
| `crates/gateway-telemetry/src/metrics.rs`, `crates/gateway-runtime/src/telemetry.rs` | Families, pair gauge, `GatewayTelemetry` hooks | 8 |
| `apps/gatewayd/src/{serve,admin,admin_client,sighup}.rs`, `python/local-console/tests/test_apply_real_gateway.py` | Startup, gauge, `/v1/status`, status text | 9 |
| `tests/integration/upstreams.py`, `tests/integration/test_upstream_health.py` (new) | `ControlledServer`, `HangServer`, E2E | 10, 11 |
| `README.md`, `examples/standalone/README.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/ACCEPTANCE_MATRIX.md` | Docs and evidence | 12 |

## Common commands

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
PY=/private/tmp/claude-501/-Users-dwicompany-Github-rifqifitriady-ZAAF-Gracia/63ae39c6-e544-4024-9422-5359c97ea759/scratchpad/venv-e2e-v3/bin/python

cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_upstream_health.py -q
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm test)
```

Every task ends with `cargo fmt --all -- --check` and `cargo clippy --locked --workspace --all-targets -- -D warnings` clean, before its commit.

---

### Task 1: Configuration contract (schema, model, checks, compile, console types)

**Files:**
- Modify: `contracts/config/native-v1alpha1.schema.json` (`$defs.backend.properties`)
- Modify: `crates/gateway-config/src/model.rs` (`Backend`, new health structs)
- Modify: `crates/gateway-config/src/structure.rs` (backend loop, `Checker`)
- Modify: `crates/gateway-config/src/compile.rs` (`CompiledBackend`, `CompiledEndpoint`, backend loop, new `compile_health`)
- Modify: `crates/gateway-config/src/lib.rs` (exports)
- Modify: `crates/gateway-config/tests/parse.rs`, `crates/gateway-config/tests/compile.rs`
- Create: `examples/standalone/gateway-health.json`
- Modify: `crates/gateway-runtime/tests/runtime.rs` (`every_example_is_servable` list)
- Modify: `apps/web-console/scripts/gen-types.mjs`, `apps/web-console/src/schema/schemaCheck.test.ts`
- Regenerate: `apps/web-console/src/contract/native-config.ts`

**Interfaces:**
- Consumes: nothing new.
- Produces (later tasks rely on these exact names):
  - `gateway_config::{BackendHealth, ActiveHealth, ExpectedStatus, PassiveHealth}` (serde model; all fields `Option`).
  - `Backend::health: Option<BackendHealth>`.
  - `gateway_config::{CompiledHealth, CompiledActiveHealth, CompiledPassiveHealth}`, all `#[derive(Debug, Clone, PartialEq, Eq, Hash)]`:
    - `CompiledHealth { active: Option<CompiledActiveHealth>, passive: Option<CompiledPassiveHealth>, max_ejected_percent: u8 }`;
    - `CompiledActiveHealth { interval_ms: u64, timeout_ms: u64, healthy_threshold: u32, unhealthy_threshold: u32, path: Option<String>, status_min: u16, status_max: u16, host: Option<String> }`;
    - `CompiledPassiveHealth { consecutive_failures: u32, ejection_ms: u64, max_ejection_ms: u64, half_open_requests: u32 }`.
  - `CompiledBackend::health: Option<CompiledHealth>`.
  - `CompiledEndpoint::address: String` (as written in the document).

- [ ] **Step 1: Write the failing parse tests**

In `crates/gateway-config/tests/parse.rs`, change the `serde_json` import to `use serde_json::{Value, json};`. Add `"gateway-health.json"` to the list in `all_shipped_examples_parse`:

```rust
    for name in [
        "gateway.json",
        "gateway-jwt.json",
        "gateway-lua.json",
        "gateway-health.json",
    ] {
```

Append:

```rust
/// The minimal document with `health` on its only backend.
fn with_health(health: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["health"] = health;
    doc
}

fn health_problem(health: Value) -> (String, String, String) {
    only_problem(parse_config(&common::bytes(&with_health(health))).unwrap_err())
}

const PATH_MESSAGE: &str =
    "must start with / and contain only visible ASCII characters other than #";
const HOST_MESSAGE: &str = "must be a DNS name or IPv4 address with an optional port";

#[test]
fn health_is_optional_and_accepts_active_passive_or_both() {
    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
    assert_eq!(config.spec.backends[0].health, None);
    for health in [
        json!({ "active": {} }),
        json!({ "passive": {} }),
        json!({
            "active": {
                "interval_ms": 1000, "timeout_ms": 100, "healthy_threshold": 10,
                "unhealthy_threshold": 1, "path": "/healthz?full=1",
                "expected_status": { "min": 200, "max": 299 }, "host": "10.0.0.1:8080"
            },
            "passive": {
                "consecutive_failures": 100, "ejection_ms": 1000,
                "max_ejection_ms": 3600000, "half_open_requests": 100
            },
            "max_ejected_percent": 0
        }),
    ] {
        parse_config(&common::bytes(&with_health(health.clone())))
            .unwrap_or_else(|e| panic!("{health}: {e}"));
    }
}

#[test]
fn health_without_active_or_passive_is_a_schema_violation() {
    let (code, pointer, message) = health_problem(json!({ "max_ejected_percent": 50 }));
    assert_eq!(code, codes::SCHEMA_VIOLATION);
    assert_eq!(pointer, "/spec/backends/0/health");
    assert_eq!(message, "must set active, passive or both");
}

#[test]
fn unknown_fields_and_wrong_types_in_health_point_at_the_field() {
    let (code, pointer, message) = health_problem(json!({ "passive": { "colour": 1 } }));
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(pointer, "/spec/backends/0/health/passive/colour");
    assert_eq!(message, "unknown field `colour`");

    let (code, pointer, _) = health_problem(json!({ "active": { "interval_ms": "5s" } }));
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/backends/0/health/active/interval_ms");

    let (code, pointer, _) = health_problem(json!({ "active": { "expected_status": { "min": "200" } } }));
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/backends/0/health/active/expected_status/min");
}

#[test]
fn health_integers_out_of_range_are_schema_violations() {
    let cases: [(&str, &str, u64, &str); 20] = [
        ("active", "interval_ms", 999, "must be between 1000 and 300000"),
        ("active", "interval_ms", 300_001, "must be between 1000 and 300000"),
        ("active", "timeout_ms", 99, "must be between 100 and 60000"),
        ("active", "timeout_ms", 60_001, "must be between 100 and 60000"),
        ("active", "healthy_threshold", 0, "must be between 1 and 10"),
        ("active", "healthy_threshold", 11, "must be between 1 and 10"),
        ("active", "unhealthy_threshold", 0, "must be between 1 and 10"),
        ("active", "unhealthy_threshold", 11, "must be between 1 and 10"),
        ("passive", "consecutive_failures", 0, "must be between 1 and 100"),
        ("passive", "consecutive_failures", 101, "must be between 1 and 100"),
        ("passive", "ejection_ms", 999, "must be between 1000 and 3600000"),
        ("passive", "ejection_ms", 3_600_001, "must be between 1000 and 3600000"),
        ("passive", "max_ejection_ms", 999, "must be between 1000 and 3600000"),
        ("passive", "max_ejection_ms", 3_600_001, "must be between 1000 and 3600000"),
        ("passive", "half_open_requests", 0, "must be between 1 and 100"),
        ("passive", "half_open_requests", 101, "must be between 1 and 100"),
        ("expected_status", "min", 99, "must be between 100 and 599"),
        ("expected_status", "max", 600, "must be between 100 and 599"),
        ("top", "max_ejected_percent", 101, "must be between 0 and 100"),
        ("top", "max_ejected_percent", 1_000, "must be between 0 and 100"),
    ];
    for (block, field, value, expected) in cases {
        let (health, pointer) = match block {
            "top" => (
                json!({ "passive": {}, field: value }),
                format!("/spec/backends/0/health/{field}"),
            ),
            "expected_status" => (
                json!({ "active": { "expected_status": { field: value } } }),
                format!("/spec/backends/0/health/active/expected_status/{field}"),
            ),
            _ => (
                json!({ block: { field: value } }),
                format!("/spec/backends/0/health/{block}/{field}"),
            ),
        };
        let (code, got_pointer, message) = health_problem(health);
        assert_eq!(code, codes::SCHEMA_VIOLATION, "{block}.{field}={value}");
        assert_eq!(got_pointer, pointer);
        assert_eq!(message, expected, "{block}.{field}={value}");
    }
}

#[test]
fn probe_path_and_host_must_match_their_patterns() {
    let long_path = format!("/{}", "a".repeat(256));
    let long_name = "a".repeat(254);
    let cases: [(&str, &str, &str); 10] = [
        ("path", "healthz", PATH_MESSAGE),
        ("path", "/a b", PATH_MESSAGE),
        ("path", "/a#b", PATH_MESSAGE),
        ("path", "/é", PATH_MESSAGE),
        ("path", &long_path, "length must be between 1 and 256"),
        ("host", "api_internal", HOST_MESSAGE),
        ("host", "api.internal:", HOST_MESSAGE),
        ("host", "api.internal:123456", HOST_MESSAGE),
        ("host", "[::1]:80", HOST_MESSAGE),
        ("host", &long_name, HOST_MESSAGE),
    ];
    for (field, value, expected) in cases {
        let (code, pointer, message) = health_problem(json!({ "active": { field: value } }));
        assert_eq!(code, codes::SCHEMA_VIOLATION, "{field}={value}");
        assert_eq!(pointer, format!("/spec/backends/0/health/active/{field}"));
        assert_eq!(message, expected, "{field}={value}");
    }
    // `?`, `%` and other visible ASCII are fine; so is a 256-character path.
    let longest = format!("/{}", "a".repeat(255));
    for path in ["/", "/healthz?x=1&y=%20", longest.as_str()] {
        parse_config(&common::bytes(&with_health(json!({ "active": { "path": path } }))))
            .unwrap_or_else(|e| panic!("{path}: {e}"));
    }
}
```

- [ ] **Step 2: Write the failing compile tests**

Append to `crates/gateway-config/tests/compile.rs`:

```rust
fn with_health(health: Value) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["health"] = health;
    doc
}

#[test]
fn health_defaults_are_resolved_and_the_probe_host_lowercased() {
    let compiled = compile(&with_health(json!({
        "active": { "path": "/healthz", "host": "API.Internal:8443" },
        "passive": {}
    })))
    .unwrap();
    let health = compiled.backends[0].health.as_ref().unwrap();
    let active = health.active.as_ref().unwrap();
    assert_eq!(
        (active.interval_ms, active.timeout_ms, active.healthy_threshold, active.unhealthy_threshold),
        (5_000, 1_000, 2, 3)
    );
    assert_eq!((active.status_min, active.status_max), (200, 399));
    assert_eq!(active.path.as_deref(), Some("/healthz"));
    assert_eq!(active.host.as_deref(), Some("api.internal:8443"));
    let passive = health.passive.as_ref().unwrap();
    assert_eq!(
        (passive.consecutive_failures, passive.ejection_ms, passive.max_ejection_ms, passive.half_open_requests),
        (5, 30_000, 300_000, 1)
    );
    assert_eq!(health.max_ejected_percent, 100);

    let passive_only = compile(&with_health(json!({ "passive": {} }))).unwrap();
    assert_eq!(passive_only.backends[0].health.as_ref().unwrap().active, None);
    assert!(compile(&common::minimal()).unwrap().backends[0].health.is_none());
}

#[test]
fn endpoints_keep_their_address_as_written() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("Echo.Internal:9000");
    let compiled = compile(&doc).unwrap();
    let endpoint = &compiled.backends[0].endpoints[0];
    assert_eq!(endpoint.address, "Echo.Internal:9000");
    assert_eq!(endpoint.host, "echo.internal");
}

#[test]
fn health_cross_field_errors() {
    let cases = [
        (json!({ "active": { "timeout_ms": 6000 } }), "/spec/backends/0/health/active/timeout_ms", "timeout_ms must not exceed interval_ms"),
        (json!({ "active": { "interval_ms": 1000, "timeout_ms": 1001 } }), "/spec/backends/0/health/active/timeout_ms", "timeout_ms must not exceed interval_ms"),
        (json!({ "active": { "expected_status": { "max": 199 } } }), "/spec/backends/0/health/active/expected_status/min", "min must not exceed max"),
        (json!({ "passive": { "ejection_ms": 300001 } }), "/spec/backends/0/health/passive/ejection_ms", "ejection_ms must not exceed max_ejection_ms"),
        (json!({ "passive": { "ejection_ms": 2000, "max_ejection_ms": 1000 } }), "/spec/backends/0/health/passive/ejection_ms", "ejection_ms must not exceed max_ejection_ms"),
        (json!({ "active": { "host": "api.internal:0" } }), "/spec/backends/0/health/active/host", "port must be between 1 and 65535"),
        (json!({ "active": { "host": "api.internal:65536" } }), "/spec/backends/0/health/active/host", "port must be between 1 and 65535"),
    ];
    for (health, pointer, message) in cases {
        let err = compile(&with_health(health.clone())).unwrap_err();
        assert_eq!(err.problems.len(), 1, "{health}: {err}");
        let problem = &err.problems[0];
        assert_eq!(
            (problem.code, problem.pointer.as_str(), problem.message.as_str()),
            (codes::INVALID_VALUE, pointer, message),
            "{health}"
        );
    }
    // Equal values are allowed.
    compile(&with_health(json!({
        "active": {
            "interval_ms": 1000, "timeout_ms": 1000,
            "expected_status": { "min": 204, "max": 204 }, "host": "10.0.0.1:65535"
        },
        "passive": { "ejection_ms": 1000, "max_ejection_ms": 1000 }
    })))
    .unwrap();
}
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-config`
Expected: compile errors: no field `health` on `Backend`/`CompiledBackend`, no field `address` on `CompiledEndpoint`. The file `gateway-health.json` is also missing.

- [ ] **Step 4: Add the serde model**

In `crates/gateway-config/src/model.rs`, replace the `Backend` struct with:

```rust
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    pub id: String,
    pub protocol: BackendProtocol,
    pub load_balancing: LoadBalancing,
    pub endpoints: Vec<Endpoint>,
    pub tls: BackendTls,
    /// Active probes and passive outlier detection (E3). Absent: the
    /// backend behaves as before E3.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub health: Option<BackendHealth>,
}

/// `backends[].health`. Every field is optional; `compile_config` resolves
/// the defaults (`CompiledHealth`). `structure.rs` requires `active`,
/// `passive` or both.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BackendHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active: Option<ActiveHealth>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub passive: Option<PassiveHealth>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_ejected_percent: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ActiveHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub interval_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub healthy_threshold: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unhealthy_threshold: Option<u64>,
    /// Present: HTTP probe `GET path`. Absent: TCP (and TLS) connect probe.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_status: Option<ExpectedStatus>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<String>,
}

/// Inclusive range of probe statuses that count as success.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ExpectedStatus {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PassiveHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub consecutive_failures: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ejection_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_ejection_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub half_open_requests: Option<u64>,
}
```

- [ ] **Step 5: Add the range, length and pattern checks**

In `crates/gateway-config/src/structure.rs`, inside the backends loop, directly after the `ca_file` check:

```rust
        if let Some(ca) = &b.tls.ca_file {
            c.length(&format!("{p}/tls/ca_file"), ca, 1, 512);
        }
        if let Some(health) = &b.health {
            check_health(&mut c, &format!("{p}/health"), health);
        }
```

Add these functions after `check` (before `struct Checker`):

```rust
/// `backends[].health` (E3): ranges, lengths and patterns. The four
/// cross-field rules live in `compile.rs`.
fn check_health(c: &mut Checker, p: &str, health: &BackendHealth) {
    if health.active.is_none() && health.passive.is_none() {
        c.problem(p, "must set active, passive or both");
    }
    if let Some(a) = &health.active {
        let ap = format!("{p}/active");
        c.opt_range(&format!("{ap}/interval_ms"), a.interval_ms, 1000, 300_000);
        c.opt_range(&format!("{ap}/timeout_ms"), a.timeout_ms, 100, 60_000);
        c.opt_range(&format!("{ap}/healthy_threshold"), a.healthy_threshold, 1, 10);
        c.opt_range(&format!("{ap}/unhealthy_threshold"), a.unhealthy_threshold, 1, 10);
        if let Some(path) = &a.path {
            let pointer = format!("{ap}/path");
            c.length(&pointer, path, 1, 256);
            if !probe_path_ok(path) {
                c.problem(
                    &pointer,
                    "must start with / and contain only visible ASCII characters other than #",
                );
            }
        }
        if let Some(status) = &a.expected_status {
            c.opt_range(&format!("{ap}/expected_status/min"), status.min, 100, 599);
            c.opt_range(&format!("{ap}/expected_status/max"), status.max, 100, 599);
        }
        if let Some(host) = &a.host {
            let pointer = format!("{ap}/host");
            c.length(&pointer, host, 1, 255);
            if !probe_host_ok(host) {
                c.problem(
                    &pointer,
                    "must be a DNS name or IPv4 address with an optional port",
                );
            }
        }
    }
    if let Some(q) = &health.passive {
        let qp = format!("{p}/passive");
        c.opt_range(&format!("{qp}/consecutive_failures"), q.consecutive_failures, 1, 100);
        c.opt_range(&format!("{qp}/ejection_ms"), q.ejection_ms, 1000, 3_600_000);
        c.opt_range(&format!("{qp}/max_ejection_ms"), q.max_ejection_ms, 1000, 3_600_000);
        c.opt_range(&format!("{qp}/half_open_requests"), q.half_open_requests, 1, 100);
    }
    c.opt_range(&format!("{p}/max_ejected_percent"), health.max_ejected_percent, 0, 100);
}

/// `^/[!-"$-~]{0,255}$` without the length: `/`, then visible ASCII other
/// than `#`.
fn probe_path_ok(path: &str) -> bool {
    path.starts_with('/')
        && path
            .bytes()
            .all(|b| (b'!'..=b'~').contains(&b) && b != b'#')
}

/// `^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$`.
fn probe_host_ok(host: &str) -> bool {
    let (name, port) = match host.split_once(':') {
        Some((name, port)) => (name, Some(port)),
        None => (host, None),
    };
    let name_ok = (1..=253).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-');
    let port_ok = port.is_none_or(|p| (1..=5).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_digit()));
    name_ok && port_ok
}
```

Add to `impl Checker`, after `range`:

```rust
    fn opt_range(&mut self, pointer: &str, value: Option<u64>, min: u64, max: u64) {
        if let Some(value) = value {
            self.range(pointer, value, min, max);
        }
    }
```

- [ ] **Step 6: Compile `health` and keep the endpoint address**

In `crates/gateway-config/src/compile.rs`:

Add `health` to `CompiledBackend` and `address` to `CompiledEndpoint`:

```rust
#[derive(Debug, Clone)]
pub struct CompiledBackend {
    pub id: String,
    pub protocol: BackendProtocol,
    /// `Some` when `tls.enabled` is true.
    pub tls: Option<CompiledBackendTls>,
    pub endpoints: Vec<CompiledEndpoint>,
    /// `health` with every default resolved (E3); `None` without it.
    pub health: Option<CompiledHealth>,
}
```

```rust
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledEndpoint {
    /// `address` exactly as written in the document (E3 keys, metric
    /// labels and the default probe `Host` use it).
    pub address: String,
    /// Hostname, IPv4 literal, or IPv6 literal without brackets.
    pub host: String,
    pub port: u16,
    pub weight: u64,
}
```

Add the compiled health types after `CompiledEndpoint`'s `impl`:

```rust
/// Resolved `backends[].health` (E3): every default applied, `host`
/// lowercased. Part of the endpoint key that carries health state across
/// reloads, hence `Hash`.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledHealth {
    pub active: Option<CompiledActiveHealth>,
    pub passive: Option<CompiledPassiveHealth>,
    /// 0 to 100.
    pub max_ejected_percent: u8,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledActiveHealth {
    pub interval_ms: u64,
    pub timeout_ms: u64,
    pub healthy_threshold: u32,
    pub unhealthy_threshold: u32,
    /// `Some`: HTTP probe `GET path`; `None`: TCP (and TLS) connect probe.
    pub path: Option<String>,
    pub status_min: u16,
    pub status_max: u16,
    /// Lowercased `active.host`; `None` uses the default `Host` (spec §4.4).
    pub host: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledPassiveHealth {
    pub consecutive_failures: u32,
    pub ejection_ms: u64,
    pub max_ejection_ms: u64,
    pub half_open_requests: u32,
}
```

In `compile_config`'s backend loop, replace the endpoint push and the `backends.push` with:

```rust
            match parse_host_port(&e.address) {
                Some((host, port)) => endpoints.push(CompiledEndpoint {
                    address: e.address.clone(),
                    host,
                    port,
                    weight: e.weight,
                }),
```

```rust
        let health = b
            .health
            .as_ref()
            .map(|h| compile_health(h, &format!("/spec/backends/{i}/health"), &mut problems));
        backends.push(CompiledBackend {
            id: b.id.clone(),
            protocol: b.protocol,
            tls,
            endpoints,
            health,
        });
```

Add after `check_policy_binding`:

```rust
/// Resolves `health` defaults and checks the cross-field rules of spec §2
/// (ranges, lengths and patterns were checked by `parse_config`, so the
/// narrowing casts cannot truncate).
fn compile_health(health: &BackendHealth, p: &str, problems: &mut Vec<Problem>) -> CompiledHealth {
    let active = health.active.as_ref().map(|a| {
        let interval_ms = a.interval_ms.unwrap_or(5_000);
        let timeout_ms = a.timeout_ms.unwrap_or(1_000);
        if timeout_ms > interval_ms {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/active/timeout_ms"),
                "timeout_ms must not exceed interval_ms",
            ));
        }
        let status = a.expected_status.as_ref();
        let status_min = status.and_then(|s| s.min).unwrap_or(200);
        let status_max = status.and_then(|s| s.max).unwrap_or(399);
        if status_min > status_max {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/active/expected_status/min"),
                "min must not exceed max",
            ));
        }
        if let Some(host) = &a.host
            && !probe_port_ok(host)
        {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/active/host"),
                "port must be between 1 and 65535",
            ));
        }
        CompiledActiveHealth {
            interval_ms,
            timeout_ms,
            healthy_threshold: a.healthy_threshold.unwrap_or(2) as u32,
            unhealthy_threshold: a.unhealthy_threshold.unwrap_or(3) as u32,
            path: a.path.clone(),
            status_min: status_min as u16,
            status_max: status_max as u16,
            host: a.host.as_ref().map(|h| h.to_ascii_lowercase()),
        }
    });
    let passive = health.passive.as_ref().map(|q| {
        let ejection_ms = q.ejection_ms.unwrap_or(30_000);
        let max_ejection_ms = q.max_ejection_ms.unwrap_or(300_000);
        if ejection_ms > max_ejection_ms {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/passive/ejection_ms"),
                "ejection_ms must not exceed max_ejection_ms",
            ));
        }
        CompiledPassiveHealth {
            consecutive_failures: q.consecutive_failures.unwrap_or(5) as u32,
            ejection_ms,
            max_ejection_ms,
            half_open_requests: q.half_open_requests.unwrap_or(1) as u32,
        }
    });
    CompiledHealth {
        active,
        passive,
        max_ejected_percent: health.max_ejected_percent.unwrap_or(100) as u8,
    }
}

/// The optional `:port` of a probe `host` is 1 to 65535.
fn probe_port_ok(host: &str) -> bool {
    match host.split_once(':') {
        None => true,
        Some((_, port)) => port.parse::<u32>().is_ok_and(|p| (1..=65_535).contains(&p)),
    }
}
```

In `crates/gateway-config/src/lib.rs`, extend the `compile` export:

```rust
pub use compile::{
    CompileContext, CompiledActiveHealth, CompiledBackend, CompiledBackendRef, CompiledBackendTls,
    CompiledConfig, CompiledEndpoint, CompiledHealth, CompiledListener, CompiledMatch,
    CompiledPassiveHealth, CompiledRoute, JwksUrl, PathRule, compile_config, parse_jwks_url,
};
```

- [ ] **Step 7: Add the schema property**

In `contracts/config/native-v1alpha1.schema.json`, inside `$defs.backend.properties`, add `health` after the `tls` property (put a comma after `tls`'s closing brace). Do **not** add it to `required`:

```json
        "health": {
          "type": "object",
          "properties": {
            "active": {
              "type": "object",
              "properties": {
                "interval_ms": { "type": "integer", "minimum": 1000, "maximum": 300000, "default": 5000 },
                "timeout_ms": { "type": "integer", "minimum": 100, "maximum": 60000, "default": 1000 },
                "healthy_threshold": { "type": "integer", "minimum": 1, "maximum": 10, "default": 2 },
                "unhealthy_threshold": { "type": "integer", "minimum": 1, "maximum": 10, "default": 3 },
                "path": { "type": "string", "minLength": 1, "maxLength": 256, "pattern": "^/[!-\"$-~]{0,255}$" },
                "expected_status": {
                  "type": "object",
                  "properties": {
                    "min": { "type": "integer", "minimum": 100, "maximum": 599, "default": 200 },
                    "max": { "type": "integer", "minimum": 100, "maximum": 599, "default": 399 }
                  },
                  "additionalProperties": false
                },
                "host": { "type": "string", "minLength": 1, "maxLength": 255, "pattern": "^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$" }
              },
              "additionalProperties": false
            },
            "passive": {
              "type": "object",
              "properties": {
                "consecutive_failures": { "type": "integer", "minimum": 1, "maximum": 100, "default": 5 },
                "ejection_ms": { "type": "integer", "minimum": 1000, "maximum": 3600000, "default": 30000 },
                "max_ejection_ms": { "type": "integer", "minimum": 1000, "maximum": 3600000, "default": 300000 },
                "half_open_requests": { "type": "integer", "minimum": 1, "maximum": 100, "default": 1 }
              },
              "additionalProperties": false
            },
            "max_ejected_percent": { "type": "integer", "minimum": 0, "maximum": 100, "default": 100 }
          },
          "anyOf": [{ "required": ["active"] }, { "required": ["passive"] }],
          "additionalProperties": false
        }
```

Check that the file is still JSON: `python3 -m json.tool contracts/config/native-v1alpha1.schema.json > /dev/null && echo ok` prints `ok`.

- [ ] **Step 8: Add the example and list it as servable**

Create `examples/standalone/gateway-health.json`:

```json
{
  "apiVersion": "gateway.example.org/v1alpha1",
  "kind": "GatewayConfig",
  "metadata": {
    "name": "standalone-health"
  },
  "spec": {
    "listeners": [
      {
        "id": "http",
        "address": "127.0.0.1:8080",
        "protocol": "HTTP",
        "http2": false
      }
    ],
    "admin": {
      "socket_path": "/run/gateway/admin.sock"
    },
    "telemetry": {
      "metrics_address": "127.0.0.1:9090",
      "log_level": "info"
    },
    "limits": {
      "max_in_flight": 1024,
      "max_header_bytes": 32768,
      "max_body_bytes": 16777216
    },
    "timeouts": {
      "connect_ms": 1000,
      "upstream_header_ms": 5000,
      "idle_ms": 60000,
      "total_ms": 0
    },
    "backends": [
      {
        "id": "echo",
        "protocol": "HTTP1",
        "load_balancing": "round_robin",
        "endpoints": [
          {
            "address": "127.0.0.1:9000",
            "weight": 1
          },
          {
            "address": "127.0.0.1:9001",
            "weight": 1
          }
        ],
        "tls": {
          "enabled": false
        },
        "health": {
          "active": {
            "interval_ms": 5000,
            "timeout_ms": 1000,
            "healthy_threshold": 2,
            "unhealthy_threshold": 3,
            "path": "/healthz",
            "expected_status": {
              "min": 200,
              "max": 399
            }
          },
          "passive": {
            "consecutive_failures": 5,
            "ejection_ms": 30000,
            "max_ejection_ms": 300000,
            "half_open_requests": 1
          },
          "max_ejected_percent": 50
        }
      }
    ],
    "routes": [
      {
        "id": "echo-route",
        "listener_id": "http",
        "hostnames": [
          "api.localhost"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/api"
            },
            "methods": [
              "GET",
              "POST"
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "echo",
              "weight": 1
            }
          ]
        },
        "policy_ids": [],
        "plugin_ids": []
      }
    ],
    "policies": [],
    "plugins": []
  }
}
```

In `crates/gateway-runtime/tests/runtime.rs` `every_example_is_servable`, add `"gateway-health.json",` after `"gateway-lua.json",`.

- [ ] **Step 9: Run the Rust tests**

Run: `cargo test --locked -p gateway-config && cargo test --locked -p gateway-runtime --test runtime every_example_is_servable`
Expected: all `gateway-config` tests pass, including `health_is_optional_and_accepts_active_passive_or_both`, `health_without_active_or_passive_is_a_schema_violation`, `unknown_fields_and_wrong_types_in_health_point_at_the_field`, `health_integers_out_of_range_are_schema_violations`, `probe_path_and_host_must_match_their_patterns`, `health_defaults_are_resolved_and_the_probe_host_lowercased`, `endpoints_keep_their_address_as_written`, `health_cross_field_errors` and `all_shipped_examples_parse`; `every_example_is_servable ... ok`.

- [ ] **Step 10: Give the generator stable titles and write the console test**

In `apps/web-console/scripts/gen-types.mjs`, after `defs.backend.properties.tls.title = 'BackendTls';`, add:

```js
defs.backend.properties.health.title = 'BackendHealth';
defs.backend.properties.health.properties.active.title = 'ActiveHealth';
defs.backend.properties.health.properties.active.properties.expected_status.title = 'ExpectedStatus';
defs.backend.properties.health.properties.passive.title = 'PassiveHealth';
// "active, passive or both" is an anyOf of two required clauses. Ajv (schemaCheck.ts)
// and the Rust parser enforce it; generated from it, BackendHealth would become an
// intersection with an index signature, so it is left out of the types only.
delete defs.backend.properties.health.anyOf;
```

Append inside the `describe('checkSchema', ...)` block of `apps/web-console/src/schema/schemaCheck.test.ts`:

```ts
  it('accepts a backend health block and reports its pattern errors', () => {
    const config = loadExampleConfig();
    config.spec.backends[0]!.health = {
      active: { path: '/healthz', host: 'api.internal:8080', expected_status: { min: 200, max: 299 } },
      passive: {},
      max_ejected_percent: 50,
    };
    expect(checkSchema(config)).toEqual([]);
    config.spec.backends[0]!.health = { active: { path: '/a#b' } };
    const pointers = checkSchema(config).map((issue) => `${issue.code} ${issue.pointer}`);
    expect(pointers).toContain('schema.pattern /spec/backends/0/health/active/path');
  });
```

- [ ] **Step 11: Regenerate the contract types and run the console checks**

Run:
```bash
cd apps/web-console
pnpm gen:types
pnpm check:types && pnpm typecheck && pnpm test
cd ../..
git diff --stat apps/web-console/src/contract/native-config.ts
```
Expected: `pnpm gen:types` prints `Wrote …/src/contract/native-config.ts`, and `check:types` prints `Contract types are up to date.`. Typecheck and Vitest pass, including the new case. The diff of `native-config.ts` is exactly `health?: BackendHealth;` added at the end of `interface Backend`, plus these interfaces after `Endpoint`:

```ts
export interface BackendHealth {
  active?: ActiveHealth;
  passive?: PassiveHealth;
  max_ejected_percent?: number;
}
export interface ActiveHealth {
  interval_ms?: number;
  timeout_ms?: number;
  healthy_threshold?: number;
  unhealthy_threshold?: number;
  path?: string;
  expected_status?: ExpectedStatus;
  host?: string;
}
export interface ExpectedStatus {
  min?: number;
  max?: number;
}
export interface PassiveHealth {
  consecutive_failures?: number;
  ejection_ms?: number;
  max_ejection_ms?: number;
  half_open_requests?: number;
}
```

- [ ] **Step 12: Workspace check and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace`
Expected: no warnings; every test passes (the runtime crate still compiles: it reads `CompiledEndpoint` fields by name and never constructs one).

```bash
git add contracts/config/native-v1alpha1.schema.json \
  crates/gateway-config/src/model.rs crates/gateway-config/src/structure.rs \
  crates/gateway-config/src/compile.rs crates/gateway-config/src/lib.rs \
  crates/gateway-config/tests/parse.rs crates/gateway-config/tests/compile.rs \
  examples/standalone/gateway-health.json crates/gateway-runtime/tests/runtime.rs \
  apps/web-console/scripts/gen-types.mjs apps/web-console/src/schema/schemaCheck.test.ts \
  apps/web-console/src/contract/native-config.ts
git commit -m "Add the backend health block to the configuration contract

Optional health.active/passive/max_ejected_percent with schema defaults,
range and pattern checks in structure.rs and the four cross-field rules
in compile.rs; CompiledHealth resolves every default. Regenerated console
contract types.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Endpoint state machine with an injected clock and jitter

**Files:**
- Create: `crates/gateway-runtime/src/health/mod.rs`
- Create: `crates/gateway-runtime/src/health/state.rs`
- Modify: `crates/gateway-runtime/src/lib.rs`

**Interfaces:**
- Consumes: `gateway_config::{CompiledHealth, CompiledActiveHealth, CompiledPassiveHealth}` (Task 1).
- Produces (in `crate::health`, re-exported from `gateway_runtime`):
  - `enum Reason { Active, Passive }` with `as_str()` (`"active"`, `"passive"`).
  - `enum Cause { Connect, Timeout, Tls, Status, Status5xx }` with `as_str()` (`"connect"`, `"timeout"`, `"tls"`, `"status"`, `"status_5xx"`).
  - `enum PassiveOutcome { Success, Failure(Cause) }`.
  - `enum Transition { Ejected { reason: Reason, cause: Cause, ejection_ms: Option<u64>, ejections: Option<u32> }, Recovered { reason: Reason } }`.
  - `trait Jitter: Send { fn unit(&mut self) -> f64 }` (uniform in `[0, 1)`) and `struct SplitMix` (`SplitMix::new()`, `Default`).
  - `enum Admission { Usable, HalfOpen, Excluded }`, `enum EndpointStatus { Healthy, HalfOpen, Ejected }`, `struct EndpointView { admission, status, ejected_at: Option<Instant>, until: Option<Instant> }`.
  - `struct EndpointState` with:
    - `new(backend: &str, endpoint: &str, health: CompiledHealth, jitter: Box<dyn Jitter>) -> Self`;
    - `backend() -> &str`, `endpoint() -> &str`, `health() -> &CompiledHealth`, `version() -> u64`;
    - `admission(now) -> Admission`, `status(now) -> EndpointStatus`, `view(now) -> EndpointView`, `ejected_at() -> Option<Instant>`;
    - `take_half_open(now) -> Option<u64>` (returns the half-open epoch), `return_half_open(epoch: u64)`;
    - `record_probe(result: Result<(), Cause>, now) -> Option<Transition>`;
    - `record_passive(outcome: PassiveOutcome, half_open: Option<u64>, now) -> Option<Transition>`;
    - `take_probe_cancel() -> Option<tokio::sync::oneshot::Receiver<()>>` (the cancel receiver of the probe task, Task 5).
  - `#[cfg(test)] crate::health::testing::{Fixed, active, passive, health}`: test helpers used by Tasks 3 and 5.

- [ ] **Step 1: Create the module skeleton with the shared types and test helpers**

Create `crates/gateway-runtime/src/health/mod.rs`:

```rust
//! Upstream health (E3): per-endpoint state shared across generations,
//! selection that leaves excluded endpoints out, the probe scheduler and the
//! Pingora prober. Spec: docs/superpowers/specs/2026-12-14-upstream-health-e3-design.md.

mod state;

pub use state::{
    Admission, EndpointState, EndpointStatus, EndpointView, Jitter, SplitMix,
};

/// Why an endpoint left or rejoined traffic.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reason {
    Active,
    Passive,
}

impl Reason {
    pub fn as_str(self) -> &'static str {
        match self {
            Reason::Active => "active",
            Reason::Passive => "passive",
        }
    }
}

/// What made a probe or a request a failure (event field `cause`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Cause {
    Connect,
    Timeout,
    Tls,
    /// A probe head outside `expected_status`.
    Status,
    /// A real response head with status 500 to 599.
    Status5xx,
}

impl Cause {
    pub fn as_str(self) -> &'static str {
        match self {
            Cause::Connect => "connect",
            Cause::Timeout => "timeout",
            Cause::Tls => "tls",
            Cause::Status => "status",
            Cause::Status5xx => "status_5xx",
        }
    }
}

/// One real-traffic outcome for passive detection (spec §5).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PassiveOutcome {
    Success,
    Failure(Cause),
}

/// A change of an endpoint's usability, reported as an event and a metric.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Transition {
    /// Into active `unhealthy` or passive `ejected` (also from half-open).
    /// `ejection_ms` (jittered) and `ejections` (`n`) are set for passive.
    Ejected {
        reason: Reason,
        cause: Cause,
        ejection_ms: Option<u64>,
        ejections: Option<u32>,
    },
    Recovered {
        reason: Reason,
    },
}

#[cfg(test)]
pub(crate) mod testing {
    //! Builders shared by the health unit tests.

    use gateway_config::{CompiledActiveHealth, CompiledHealth, CompiledPassiveHealth};

    use super::Jitter;

    /// Replays `values` in a loop. `Fixed::mid()` makes every jitter factor
    /// exactly 1.0 (`0.9 + 0.2 × 0.5`).
    pub struct Fixed {
        values: Vec<f64>,
        next: usize,
    }

    impl Fixed {
        pub fn new(values: &[f64]) -> Box<Self> {
            Box::new(Self {
                values: values.to_vec(),
                next: 0,
            })
        }

        pub fn mid() -> Box<Self> {
            Self::new(&[0.5])
        }
    }

    impl Jitter for Fixed {
        fn unit(&mut self) -> f64 {
            let value = self.values[self.next % self.values.len()];
            self.next += 1;
            value
        }
    }

    pub fn active(unhealthy: u32, healthy: u32) -> CompiledActiveHealth {
        CompiledActiveHealth {
            interval_ms: 1_000,
            timeout_ms: 500,
            healthy_threshold: healthy,
            unhealthy_threshold: unhealthy,
            path: Some("/healthz".into()),
            status_min: 200,
            status_max: 399,
            host: None,
        }
    }

    pub fn passive(
        failures: u32,
        ejection_ms: u64,
        max_ejection_ms: u64,
        half_open: u32,
    ) -> CompiledPassiveHealth {
        CompiledPassiveHealth {
            consecutive_failures: failures,
            ejection_ms,
            max_ejection_ms,
            half_open_requests: half_open,
        }
    }

    pub fn health(
        active: Option<CompiledActiveHealth>,
        passive: Option<CompiledPassiveHealth>,
        max_ejected_percent: u8,
    ) -> CompiledHealth {
        CompiledHealth {
            active,
            passive,
            max_ejected_percent,
        }
    }
}
```

In `crates/gateway-runtime/src/lib.rs`, add `mod health;` after `mod generation;` and this export after the `generation` export:

```rust
pub use health::{
    Admission, Cause, EndpointState, EndpointStatus, EndpointView, Jitter, PassiveOutcome, Reason,
    SplitMix, Transition,
};
```

- [ ] **Step 2: Write the failing state tests**

Create `crates/gateway-runtime/src/health/state.rs` with only the tests first:

```rust
#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use gateway_config::CompiledHealth;

    use super::*;
    use crate::health::testing::{Fixed, active, health, passive};
    use crate::health::{Cause, PassiveOutcome, Reason, Transition};

    const FAIL: PassiveOutcome = PassiveOutcome::Failure(Cause::Connect);
    const OK: PassiveOutcome = PassiveOutcome::Success;

    fn ms(n: u64) -> Duration {
        Duration::from_millis(n)
    }

    fn endpoint(h: CompiledHealth) -> EndpointState {
        EndpointState::new("api", "10.0.0.1:80", h, Fixed::mid())
    }

    /// Records one failure (from half-open when `half_open` is that unit's
    /// epoch) and returns the ejection time it caused.
    fn eject(e: &EndpointState, half_open: Option<u64>, now: Instant) -> u64 {
        match e.record_passive(FAIL, half_open, now) {
            Some(Transition::Ejected {
                ejection_ms: Some(ms),
                ..
            }) => ms,
            other => panic!("not a passive ejection: {other:?}"),
        }
    }

    #[test]
    fn a_new_endpoint_starts_healthy() {
        let e = endpoint(health(Some(active(1, 1)), Some(passive(1, 1_000, 10_000, 1)), 100));
        assert_eq!(e.admission(Instant::now()), Admission::Usable);
        assert_eq!(e.status(Instant::now()), EndpointStatus::Healthy);
        assert_eq!(e.ejected_at(), None);
    }

    #[test]
    fn active_thresholds_in_both_directions() {
        let e = endpoint(health(Some(active(3, 2)), None, 100));
        let t0 = Instant::now();
        assert_eq!(e.record_probe(Err(Cause::Timeout), t0), None);
        assert_eq!(e.record_probe(Err(Cause::Timeout), t0), None);
        assert_eq!(e.admission(t0), Admission::Usable);
        assert_eq!(
            e.record_probe(Err(Cause::Timeout), t0),
            Some(Transition::Ejected {
                reason: Reason::Active,
                cause: Cause::Timeout,
                ejection_ms: None,
                ejections: None,
            })
        );
        assert_eq!(e.admission(t0), Admission::Excluded);
        assert_eq!(e.status(t0), EndpointStatus::Ejected);
        assert_eq!(e.ejected_at(), Some(t0));
        assert_eq!(e.record_probe(Ok(()), t0), None);
        assert_eq!(
            e.record_probe(Err(Cause::Connect), t0),
            None,
            "a failure resets the success streak"
        );
        assert_eq!(e.record_probe(Ok(()), t0), None);
        assert_eq!(
            e.record_probe(Ok(()), t0),
            Some(Transition::Recovered {
                reason: Reason::Active
            })
        );
        assert_eq!(e.admission(t0), Admission::Usable);
    }

    #[test]
    fn a_probe_success_resets_the_failure_streak() {
        let e = endpoint(health(Some(active(2, 1)), None, 100));
        let t0 = Instant::now();
        assert_eq!(e.record_probe(Err(Cause::Status), t0), None);
        assert_eq!(e.record_probe(Ok(()), t0), None);
        assert_eq!(e.record_probe(Err(Cause::Status), t0), None);
        assert!(e.record_probe(Err(Cause::Status), t0).is_some());
    }

    #[test]
    fn passive_ejects_at_exactly_consecutive_failures() {
        let e = endpoint(health(None, Some(passive(5, 30_000, 300_000, 1)), 100));
        let t0 = Instant::now();
        for _ in 0..4 {
            assert_eq!(e.record_passive(FAIL, None, t0), None);
        }
        assert_eq!(e.record_passive(OK, None, t0), None, "a success resets the count");
        for _ in 0..4 {
            assert_eq!(e.record_passive(FAIL, None, t0), None);
        }
        assert_eq!(e.admission(t0), Admission::Usable);
        assert_eq!(
            e.record_passive(PassiveOutcome::Failure(Cause::Status5xx), None, t0),
            Some(Transition::Ejected {
                reason: Reason::Passive,
                cause: Cause::Status5xx,
                ejection_ms: Some(30_000),
                ejections: Some(1),
            })
        );
        assert_eq!(e.ejected_at(), Some(t0));
        assert_eq!(e.admission(t0 + ms(29_999)), Admission::Excluded);
        assert_eq!(e.admission(t0 + ms(30_000)), Admission::HalfOpen);
    }

    #[test]
    fn ejection_time_doubles_up_to_the_cap() {
        let e = endpoint(health(None, Some(passive(1, 30_000, 300_000, 1)), 100));
        let mut now = Instant::now();
        let mut times = vec![eject(&e, None, now)];
        for _ in 0..5 {
            now += ms(*times.last().unwrap());
            let epoch = e.take_half_open(now).expect("half-open at expiry");
            times.push(eject(&e, Some(epoch), now));
        }
        assert_eq!(times, [30_000, 60_000, 120_000, 240_000, 300_000, 300_000]);
    }

    #[test]
    fn jitter_stays_within_ten_percent_and_never_passes_the_cap() {
        for (unit, base, max, expected) in [
            (0.0, 30_000, 300_000, 27_000),
            (0.999_999, 30_000, 300_000, 33_000),
            (0.999_999, 300_000, 300_000, 300_000),
            (0.0, 300_000, 300_000, 270_000),
        ] {
            let e = EndpointState::new(
                "api",
                "10.0.0.1:80",
                health(None, Some(passive(1, base, max, 1)), 100),
                Fixed::new(&[unit]),
            );
            assert_eq!(eject(&e, None, Instant::now()), expected, "unit {unit}, base {base}");
        }
    }

    #[test]
    fn the_ejection_count_resets_after_max_ejection_ms_healthy() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        assert_eq!(eject(&e, None, t0), 1_000);
        let t1 = t0 + ms(1_000);
        let epoch = e.take_half_open(t1).unwrap();
        assert_eq!(
            e.record_passive(OK, Some(epoch), t1),
            Some(Transition::Recovered {
                reason: Reason::Passive
            })
        );
        // Healthy for less than max_ejection_ms: the next ejection doubles.
        let t2 = t1 + ms(9_999);
        assert_eq!(eject(&e, None, t2), 2_000);
        let t3 = t2 + ms(2_000);
        let epoch = e.take_half_open(t3).unwrap();
        assert!(e.record_passive(OK, Some(epoch), t3).is_some());
        // Healthy for max_ejection_ms: n starts over.
        let t4 = t3 + ms(10_000);
        assert_eq!(
            e.record_passive(FAIL, None, t4),
            Some(Transition::Ejected {
                reason: Reason::Passive,
                cause: Cause::Connect,
                ejection_ms: Some(1_000),
                ejections: Some(1),
            })
        );
    }

    #[test]
    fn half_open_admits_exactly_half_open_requests() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 3)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        assert_eq!(e.admission(t1), Admission::HalfOpen);
        let units: Vec<_> = (0..4).map(|_| e.take_half_open(t1)).collect();
        assert!(units[..3].iter().all(Option::is_some));
        assert_eq!(units[3], None);
        assert_eq!(e.admission(t1), Admission::Excluded);
        assert_eq!(e.status(t1), EndpointStatus::HalfOpen);
    }

    #[test]
    fn the_first_half_open_outcome_decides_and_late_ones_are_ignored() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 2)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        let a = e.take_half_open(t1).unwrap();
        let b = e.take_half_open(t1).unwrap();
        assert!(e.record_passive(OK, Some(a), t1).is_some());
        assert_eq!(e.record_passive(FAIL, Some(b), t1), None, "decided already");
        assert_eq!(e.admission(t1), Admission::Usable);

        // A failure decides the other way: ejected again with n + 1.
        assert_eq!(eject(&e, None, t1), 2_000);
        let t2 = t1 + ms(2_000);
        let a = e.take_half_open(t2).unwrap();
        let b = e.take_half_open(t2).unwrap();
        assert_eq!(eject(&e, Some(a), t2), 4_000);
        assert_eq!(e.record_passive(OK, Some(b), t2), None, "decided already");
        assert_eq!(e.admission(t2), Admission::Excluded);
    }

    #[test]
    fn a_returned_half_open_unit_can_be_taken_again() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        let t1 = t0 + ms(1_000);
        let unit = e.take_half_open(t1).unwrap();
        assert_eq!(e.take_half_open(t1), None);
        e.return_half_open(unit);
        assert_eq!(e.admission(t1), Admission::HalfOpen);
        let again = e.take_half_open(t1).unwrap();
        // A unit of an earlier half-open period is never returned into a later one.
        assert_eq!(eject(&e, Some(again), t1), 2_000);
        let t2 = t1 + ms(2_000);
        let fresh = e.take_half_open(t2).unwrap();
        e.return_half_open(unit);
        assert_eq!(e.take_half_open(t2), None);
        e.return_half_open(fresh);
        assert!(e.take_half_open(t2).is_some());
    }

    #[test]
    fn half_open_admission_requires_active_healthy() {
        let e = endpoint(health(Some(active(1, 1)), Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        assert!(e.record_probe(Err(Cause::Connect), t0).is_some());
        let t1 = t0 + ms(1_000);
        assert_eq!(e.admission(t1), Admission::Excluded);
        assert_eq!(e.take_half_open(t1), None);
        assert_eq!(e.status(t1), EndpointStatus::Ejected);
        assert!(e.record_probe(Ok(()), t1).is_some());
        assert_eq!(e.admission(t1), Admission::HalfOpen);
    }

    #[test]
    fn outcomes_while_ejected_or_without_a_half_open_unit_are_ignored() {
        let e = endpoint(health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&e, None, t0);
        assert_eq!(e.record_passive(OK, None, t0), None);
        assert_eq!(e.admission(t0), Admission::Excluded);
        let t1 = t0 + ms(1_000);
        assert_eq!(e.record_passive(OK, None, t1), None, "only half-open units decide");
        assert_eq!(e.admission(t1), Admission::HalfOpen);
    }

    #[test]
    fn flapping_never_exceeds_the_doubled_schedule() {
        let e = EndpointState::new(
            "api",
            "10.0.0.1:80",
            health(None, Some(passive(1, 1_000, 8_000, 1)), 100),
            Box::new(SplitMix::new()),
        );
        let mut now = Instant::now();
        for k in 1..=12u32 {
            let ejected = eject(&e, None, now);
            let schedule = (1_000u64 << (k - 1)).min(8_000);
            let low = (schedule as f64 * 0.9).round() as u64;
            let high = ((schedule as f64 * 1.1).round() as u64).min(8_000);
            assert!((low..=high).contains(&ejected), "ejection {k}: {ejected} ms, schedule {schedule}");
            // Recovers at expiry, then fails again half a second later.
            now += ms(ejected);
            let epoch = e.take_half_open(now).unwrap();
            assert!(e.record_passive(OK, Some(epoch), now).is_some());
            now += ms(500);
        }
    }

    #[test]
    fn the_version_changes_when_admission_can_change() {
        let e = endpoint(health(None, Some(passive(2, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        let v0 = e.version();
        assert_eq!(e.record_passive(FAIL, None, t0), None);
        assert_eq!(e.version(), v0, "a failure below the threshold changes nothing visible");
        assert!(e.record_passive(FAIL, None, t0).is_some());
        let v1 = e.version();
        assert!(v1 > v0);
        assert_eq!(e.admission(t0 + ms(1_000)), Admission::HalfOpen);
        let v2 = e.version();
        assert!(v2 > v1, "entering half-open is a change");
        assert!(e.take_half_open(t0 + ms(1_000)).is_some());
        assert!(e.version() > v2, "the last unit excludes the endpoint");
    }

    #[test]
    fn split_mix_is_uniform_in_the_unit_interval() {
        let mut g = SplitMix::new();
        let draws: Vec<f64> = (0..10_000).map(|_| g.unit()).collect();
        assert!(draws.iter().all(|u| (0.0..1.0).contains(u)));
        let mean = draws.iter().sum::<f64>() / draws.len() as f64;
        assert!((0.47..0.53).contains(&mean), "{mean}");
    }

    #[test]
    fn the_probe_cancel_receiver_is_taken_once_and_fires_on_drop() {
        let e = endpoint(health(Some(active(1, 1)), None, 100));
        let mut cancel = e.take_probe_cancel().expect("first claim");
        assert!(e.take_probe_cancel().is_none(), "one probe task per state");
        assert!(cancel.try_recv().is_err());
        drop(e);
        assert!(matches!(
            cancel.try_recv(),
            Err(tokio::sync::oneshot::error::TryRecvError::Closed)
        ));
    }
}
```

In `crates/gateway-runtime/src/health/mod.rs`, the `mod state;` line already exists.

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-runtime health::state`
Expected: compile errors: `cannot find type EndpointState in this scope`, and the same for `Admission`, `SplitMix` and the other state types.

- [ ] **Step 4: Implement the state machine**

Put this above the test module in `crates/gateway-runtime/src/health/state.rs`:

```rust
//! Per-endpoint health state (spec §4.1). Pure: every transition takes
//! `now`, and jitter comes from an injected source, so tests drive it
//! without sleeping. Shared by `Arc` across generations; a `Mutex` guards
//! the state (held only for O(1) bookkeeping, never across I/O or
//! `.await`) and an atomic version tells selection views when to rebuild.

use std::sync::Mutex;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use gateway_config::{CompiledHealth, CompiledPassiveHealth};
use tokio::sync::oneshot;

use super::{Cause, PassiveOutcome, Reason, Transition};

/// Uniform random numbers in [0, 1) for jitter. Injected so tests choose
/// them.
pub trait Jitter: Send {
    fn unit(&mut self) -> f64;
}

/// SplitMix64, seeded from std's per-process random hash keys and the
/// clock. Jitter needs no stronger randomness and no new dependency.
pub struct SplitMix(u64);

impl SplitMix {
    pub fn new() -> Self {
        use std::hash::{BuildHasher, Hasher};
        let mut hasher = std::collections::hash_map::RandomState::new().build_hasher();
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |d| d.as_nanos() as u64);
        hasher.write_u64(nanos);
        Self(hasher.finish())
    }
}

impl Default for SplitMix {
    fn default() -> Self {
        Self::new()
    }
}

impl Jitter for SplitMix {
    fn unit(&mut self) -> f64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^= z >> 31;
        (z >> 11) as f64 / (1u64 << 53) as f64
    }
}

/// `value × U[0.9, 1.1]`, rounded.
fn jittered(value: u64, unit: f64) -> u64 {
    (value as f64 * (0.9 + 0.2 * unit)).round() as u64
}

/// How selection may use an endpoint right now.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Admission {
    /// Normal traffic.
    Usable,
    /// Half-open with budget left and `active` healthy: one request may
    /// take a unit.
    HalfOpen,
    /// Unhealthy, ejected, or half-open without budget.
    Excluded,
}

/// What `/v1/status` and the gauge report (spec §7).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EndpointStatus {
    /// Usable: the gauge reports 1.
    Healthy,
    /// Passive half-open (budget or not), `active` healthy or absent.
    HalfOpen,
    /// Active unhealthy or passive ejected.
    Ejected,
}

/// One consistent read of an endpoint for selection.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EndpointView {
    pub admission: Admission,
    pub status: EndpointStatus,
    /// Last transition into unhealthy or ejected; orders the cap.
    pub ejected_at: Option<Instant>,
    /// When a passive ejection ends (the view must be rebuilt then).
    pub until: Option<Instant>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Passive {
    Healthy { failures: u32 },
    Ejected { until: Instant },
    HalfOpen { budget: u32 },
}

struct ActiveState {
    healthy: bool,
    /// Consecutive results that argue against the current state.
    streak: u32,
}

struct PassiveState {
    settings: CompiledPassiveHealth,
    mode: Passive,
    /// The ejection count `n` (spec §4.1).
    ejections: u32,
    recovered_at: Option<Instant>,
    /// Bumped at every entry into half-open. A half-open ticket carries it,
    /// so only the first outcome of that period decides and a unit is only
    /// ever returned into the period it came from.
    epoch: u64,
}

struct Inner {
    active: Option<ActiveState>,
    passive: Option<PassiveState>,
    ejected_at: Option<Instant>,
    jitter: Box<dyn Jitter>,
}

/// The health state of one endpoint, shared by every generation whose
/// endpoint key matches (spec §6).
pub struct EndpointState {
    backend: String,
    endpoint: String,
    health: CompiledHealth,
    version: AtomicU64,
    inner: Mutex<Inner>,
    /// Closed when this state is dropped; the probe task waits on the
    /// receiver and ends at once (spec §3).
    _cancel: oneshot::Sender<()>,
    probe_cancel: Mutex<Option<oneshot::Receiver<()>>>,
}

impl EndpointState {
    /// A healthy endpoint (spec §1: a new endpoint starts healthy).
    pub fn new(backend: &str, endpoint: &str, health: CompiledHealth, jitter: Box<dyn Jitter>) -> Self {
        let (cancel, probe_cancel) = oneshot::channel();
        let inner = Inner {
            active: health.active.as_ref().map(|_| ActiveState {
                healthy: true,
                streak: 0,
            }),
            passive: health.passive.clone().map(|settings| PassiveState {
                settings,
                mode: Passive::Healthy { failures: 0 },
                ejections: 0,
                recovered_at: None,
                epoch: 0,
            }),
            ejected_at: None,
            jitter,
        };
        Self {
            backend: backend.to_string(),
            endpoint: endpoint.to_string(),
            health,
            version: AtomicU64::new(0),
            inner: Mutex::new(inner),
            _cancel: cancel,
            probe_cancel: Mutex::new(Some(probe_cancel)),
        }
    }

    pub fn backend(&self) -> &str {
        &self.backend
    }

    /// The endpoint's `address` as written in the configuration.
    pub fn endpoint(&self) -> &str {
        &self.endpoint
    }

    pub fn health(&self) -> &CompiledHealth {
        &self.health
    }

    /// Changes whenever the admission of this endpoint may have changed.
    pub fn version(&self) -> u64 {
        self.version.load(Ordering::Acquire)
    }

    fn bump(&self) {
        self.version.fetch_add(1, Ordering::Release);
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// An ejection whose time is up becomes half-open (lazily, spec §4.1).
    fn refresh(&self, inner: &mut Inner, now: Instant) {
        if let Some(p) = inner.passive.as_mut()
            && let Passive::Ejected { until } = p.mode
            && now >= until
        {
            p.mode = Passive::HalfOpen {
                budget: p.settings.half_open_requests,
            };
            p.epoch += 1;
            self.bump();
        }
    }

    pub fn view(&self, now: Instant) -> EndpointView {
        let mut guard = self.lock();
        let inner = &mut *guard;
        self.refresh(inner, now);
        let active_ok = inner.active.as_ref().is_none_or(|a| a.healthy);
        let mode = inner.passive.as_ref().map(|p| p.mode);
        let admission = match mode {
            None | Some(Passive::Healthy { .. }) if active_ok => Admission::Usable,
            Some(Passive::HalfOpen { budget }) if active_ok && budget > 0 => Admission::HalfOpen,
            _ => Admission::Excluded,
        };
        let status = match mode {
            _ if !active_ok => EndpointStatus::Ejected,
            Some(Passive::Ejected { .. }) => EndpointStatus::Ejected,
            Some(Passive::HalfOpen { .. }) => EndpointStatus::HalfOpen,
            _ => EndpointStatus::Healthy,
        };
        let until = match mode {
            Some(Passive::Ejected { until }) => Some(until),
            _ => None,
        };
        EndpointView {
            admission,
            status,
            ejected_at: inner.ejected_at,
            until,
        }
    }

    pub fn admission(&self, now: Instant) -> Admission {
        self.view(now).admission
    }

    pub fn status(&self, now: Instant) -> EndpointStatus {
        self.view(now).status
    }

    pub fn ejected_at(&self) -> Option<Instant> {
        self.lock().ejected_at
    }

    /// Takes one half-open unit; returns the period's epoch for the ticket.
    pub fn take_half_open(&self, now: Instant) -> Option<u64> {
        let mut guard = self.lock();
        let inner = &mut *guard;
        self.refresh(inner, now);
        let active_ok = inner.active.as_ref().is_none_or(|a| a.healthy);
        let p = inner.passive.as_mut()?;
        match &mut p.mode {
            Passive::HalfOpen { budget } if *budget > 0 && active_ok => {
                *budget -= 1;
                if *budget == 0 {
                    self.bump();
                }
                Some(p.epoch)
            }
            _ => None,
        }
    }

    /// Gives back a unit whose request ended with no outcome (spec §5).
    /// Ignored once that half-open period has been decided.
    pub fn return_half_open(&self, epoch: u64) {
        let mut guard = self.lock();
        if let Some(p) = guard.passive.as_mut()
            && p.epoch == epoch
            && let Passive::HalfOpen { budget } = &mut p.mode
        {
            if *budget == 0 {
                self.bump();
            }
            *budget += 1;
        }
    }

    /// One active probe result (spec §4.1 "Active").
    pub fn record_probe(&self, result: Result<(), Cause>, now: Instant) -> Option<Transition> {
        let settings = self.health.active.as_ref()?;
        let mut guard = self.lock();
        let inner = &mut *guard;
        let active = inner.active.as_mut()?;
        match (active.healthy, result) {
            (true, Ok(())) | (false, Err(_)) => {
                active.streak = 0;
                None
            }
            (true, Err(cause)) => {
                active.streak += 1;
                if active.streak < settings.unhealthy_threshold {
                    return None;
                }
                active.healthy = false;
                active.streak = 0;
                inner.ejected_at = Some(now);
                self.bump();
                Some(Transition::Ejected {
                    reason: Reason::Active,
                    cause,
                    ejection_ms: None,
                    ejections: None,
                })
            }
            (false, Ok(())) => {
                active.streak += 1;
                if active.streak < settings.healthy_threshold {
                    return None;
                }
                active.healthy = true;
                active.streak = 0;
                self.bump();
                Some(Transition::Recovered {
                    reason: Reason::Active,
                })
            }
        }
    }

    /// One real-traffic outcome (spec §4.1 "Passive"). `half_open` is the
    /// epoch of the half-open unit the request took, if any.
    pub fn record_passive(
        &self,
        outcome: PassiveOutcome,
        half_open: Option<u64>,
        now: Instant,
    ) -> Option<Transition> {
        let mut guard = self.lock();
        let inner = &mut *guard;
        self.refresh(inner, now);
        let p = inner.passive.as_mut()?;
        match (p.mode, half_open) {
            (Passive::Healthy { failures }, None) => match outcome {
                PassiveOutcome::Success => {
                    p.mode = Passive::Healthy { failures: 0 };
                    None
                }
                PassiveOutcome::Failure(cause) => {
                    let failures = failures + 1;
                    if failures < p.settings.consecutive_failures {
                        p.mode = Passive::Healthy { failures };
                        return None;
                    }
                    let max = Duration::from_millis(p.settings.max_ejection_ms);
                    if p
                        .recovered_at
                        .is_none_or(|at| now.saturating_duration_since(at) >= max)
                    {
                        p.ejections = 0;
                    }
                    Some(self.eject(p, &mut inner.ejected_at, &mut *inner.jitter, cause, now))
                }
            },
            (Passive::HalfOpen { .. }, Some(epoch)) if epoch == p.epoch => match outcome {
                PassiveOutcome::Success => {
                    p.mode = Passive::Healthy { failures: 0 };
                    p.recovered_at = Some(now);
                    self.bump();
                    Some(Transition::Recovered {
                        reason: Reason::Passive,
                    })
                }
                PassiveOutcome::Failure(cause) => {
                    Some(self.eject(p, &mut inner.ejected_at, &mut *inner.jitter, cause, now))
                }
            },
            // Ejected, a decided half-open period, or a request admitted
            // before the ejection: nothing to decide.
            _ => None,
        }
    }

    /// `n += 1`, `d = min(ejection_ms × 2^(n−1), max_ejection_ms)`,
    /// `until = now + min(round(d × U[0.9, 1.1]), max_ejection_ms)`.
    fn eject(
        &self,
        p: &mut PassiveState,
        ejected_at: &mut Option<Instant>,
        jitter: &mut dyn Jitter,
        cause: Cause,
        now: Instant,
    ) -> Transition {
        p.ejections += 1;
        let factor = 2u64.saturating_pow(p.ejections - 1);
        let d = p
            .settings
            .ejection_ms
            .saturating_mul(factor)
            .min(p.settings.max_ejection_ms);
        let ms = jittered(d, jitter.unit()).min(p.settings.max_ejection_ms);
        p.mode = Passive::Ejected {
            until: now + Duration::from_millis(ms),
        };
        *ejected_at = Some(now);
        self.bump();
        Transition::Ejected {
            reason: Reason::Passive,
            cause,
            ejection_ms: Some(ms),
            ejections: Some(p.ejections),
        }
    }

    /// The probe task's cancel receiver; `None` once a task claimed it, so a
    /// state carried into several generations gets one task (spec §3).
    pub fn take_probe_cancel(&self) -> Option<oneshot::Receiver<()>> {
        self.probe_cancel
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .take()
    }
}
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-runtime health::state`
Expected: `test result: ok. 16 passed`. The passing tests:
- `a_new_endpoint_starts_healthy`, `active_thresholds_in_both_directions`, `a_probe_success_resets_the_failure_streak`;
- `passive_ejects_at_exactly_consecutive_failures`, `ejection_time_doubles_up_to_the_cap`, `jitter_stays_within_ten_percent_and_never_passes_the_cap`, `the_ejection_count_resets_after_max_ejection_ms_healthy`;
- `half_open_admits_exactly_half_open_requests`, `the_first_half_open_outcome_decides_and_late_ones_are_ignored`, `a_returned_half_open_unit_can_be_taken_again`, `half_open_admission_requires_active_healthy`, `outcomes_while_ejected_or_without_a_half_open_unit_are_ignored`;
- `flapping_never_exceeds_the_doubled_schedule`, `the_version_changes_when_admission_can_change`, `split_mix_is_uniform_in_the_unit_interval`, `the_probe_cancel_receiver_is_taken_once_and_fires_on_drop`.

- [ ] **Step 6: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings`
Expected: no warnings. Everything in `state.rs` is `pub` on exported types, so nothing is dead code before later tasks use it.

```bash
git add crates/gateway-runtime/src/health/mod.rs crates/gateway-runtime/src/health/state.rs \
  crates/gateway-runtime/src/lib.rs
git commit -m "Add the endpoint health state machine

Active thresholds, passive ejection with doubling, jitter and the
max_ejection_ms reset, half-open with a budget and first-outcome-decides,
all driven by an injected clock and jitter source.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Endpoint selection: cached view, `max_ejected_percent` cap, half-open admission, ticket

**Files:**
- Create: `crates/gateway-runtime/src/health/select.rs`
- Modify: `crates/gateway-runtime/src/health/mod.rs` (module and exports)
- Modify: `crates/gateway-runtime/src/lib.rs` (exports)

**Interfaces:**
- Consumes: from Task 2, `EndpointState::{view, version, take_half_open, return_half_open, record_passive, endpoint}`, `Admission`, `EndpointStatus`, `PassiveOutcome`, `Transition`, and `testing::{Fixed, active, passive, health}`. Also `crate::weighted::WeightedCursor::{new, next_index}`.
- Produces:
  - `HealthSelector::new(states: Vec<Arc<EndpointState>>, weights: Vec<u64>, health: &CompiledHealth) -> HealthSelector`.
  - `HealthSelector::states(&self) -> &[Arc<EndpointState>]`.
  - `HealthSelector::pick(&self, now: Instant) -> Option<Chosen>`: `None` means the backend has no usable or admittable endpoint.
  - `HealthSelector::status(&self, now: Instant) -> BackendHealthStatus`.
  - `HealthSelector::gauge(&self, now: Instant) -> Vec<(String, f64)>`: (endpoint address, 1.0 or 0.0) in configuration order; endpoints with the same address share one row counting the usable ones.
  - `struct Chosen { pub index: usize, pub ticket: Option<HealthTicket> }`.
  - `#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)] struct BackendHealthStatus { pub endpoints: usize, pub healthy: usize, pub half_open: usize, pub ejected: usize, pub excluded: usize }`.
  - `HealthTicket::is_half_open(&self) -> bool`.
  - `HealthTicket::record(self, outcome: PassiveOutcome, now: Instant) -> Option<(Arc<EndpointState>, Transition)>`.
  - A `HealthTicket` dropped without `record` returns its half-open unit.

- [ ] **Step 1: Write the failing selection tests**

Create `crates/gateway-runtime/src/health/select.rs` with only the tests:

```rust
#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;
    use crate::health::testing::{Fixed, active, health, passive};
    use crate::health::{Cause, PassiveOutcome};

    const FAIL: PassiveOutcome = PassiveOutcome::Failure(Cause::Connect);

    fn selector_with(weights: &[u64], h: CompiledHealth) -> HealthSelector {
        let states = (0..weights.len())
            .map(|i| {
                Arc::new(EndpointState::new(
                    "api",
                    &format!("10.0.0.{i}:80"),
                    h.clone(),
                    Fixed::mid(),
                ))
            })
            .collect();
        HealthSelector::new(states, weights.to_vec(), &h)
    }

    /// Passive health that ejects at the first failure for a minute.
    fn selector(weights: &[u64], max_ejected_percent: u8) -> HealthSelector {
        selector_with(
            weights,
            health(None, Some(passive(1, 60_000, 300_000, 1)), max_ejected_percent),
        )
    }

    fn eject(s: &HealthSelector, i: usize, at: Instant) {
        assert!(s.states()[i].record_passive(FAIL, None, at).is_some());
    }

    fn picks(s: &HealthSelector, n: usize, now: Instant) -> Vec<usize> {
        (0..n).map(|_| s.pick(now).expect("an endpoint").index).collect()
    }

    fn distinct(mut v: Vec<usize>) -> Vec<usize> {
        v.sort_unstable();
        v.dedup();
        v
    }

    #[test]
    fn without_exclusions_traffic_follows_the_weights() {
        let s = selector(&[3, 1], 100);
        let now = Instant::now();
        assert_eq!(picks(&s, 8, now), [0, 0, 0, 1, 0, 0, 0, 1]);
        assert!(s.pick(now).unwrap().ticket.is_some(), "passive health records outcomes");
    }

    #[test]
    fn an_ejected_endpoint_gets_no_traffic_until_its_half_open_request_succeeds() {
        let s = selector(&[1, 1, 1], 100);
        let now = Instant::now();
        eject(&s, 1, now);
        assert!(!picks(&s, 9, now).contains(&1));
        let later = now + Duration::from_secs(60);
        let probe = s.pick(later).unwrap();
        assert_eq!(probe.index, 1, "the half-open endpoint goes first");
        let ticket = probe.ticket.expect("a ticket");
        assert!(ticket.is_half_open());
        assert!(ticket.record(PassiveOutcome::Success, later).is_some());
        assert!(picks(&s, 9, later).contains(&1));
    }

    #[test]
    fn the_cap_returns_the_oldest_ejected_first() {
        let s = selector(&[1, 1, 1, 1], 50);
        let t0 = Instant::now();
        eject(&s, 3, t0);
        eject(&s, 1, t0 + Duration::from_secs(1));
        eject(&s, 2, t0 + Duration::from_secs(2));
        let now = t0 + Duration::from_secs(3);
        assert_eq!(distinct(picks(&s, 12, now)), [0, 3]);
        let status = s.status(now);
        assert_eq!((status.ejected, status.excluded), (3, 2));
    }

    #[test]
    fn ties_in_ejection_time_return_the_lowest_index() {
        let s = selector(&[1, 1, 1, 1], 50);
        let t0 = Instant::now();
        eject(&s, 2, t0);
        eject(&s, 1, t0);
        eject(&s, 3, t0 + Duration::from_secs(1));
        assert_eq!(distinct(picks(&s, 12, t0 + Duration::from_secs(2))), [0, 1]);
    }

    #[test]
    fn an_endpoint_returned_by_the_cap_gets_no_ticket_and_reports_unhealthy() {
        let s = selector(&[1, 1], 50);
        let now = Instant::now();
        eject(&s, 0, now);
        eject(&s, 1, now + Duration::from_secs(1));
        let later = now + Duration::from_secs(2);
        let chosen = s.pick(later).unwrap();
        assert_eq!(chosen.index, 0, "cap 1: the oldest ejected takes traffic again");
        assert!(chosen.ticket.is_none(), "its outcomes are not recorded");
        assert_eq!(
            s.gauge(later),
            [("10.0.0.0:80".to_string(), 0.0), ("10.0.0.1:80".to_string(), 0.0)]
        );
    }

    #[test]
    fn no_endpoint_only_when_the_cap_is_every_endpoint() {
        for (pct, some) in [(100, false), (99, true), (50, true), (0, true)] {
            let s = selector(&[1, 1], pct);
            let now = Instant::now();
            eject(&s, 0, now);
            eject(&s, 1, now);
            assert_eq!(s.pick(now).is_some(), some, "max_ejected_percent {pct}");
        }
    }

    #[test]
    fn a_half_open_endpoint_takes_exactly_its_budget_before_the_others() {
        let s = selector_with(&[1, 1], health(None, Some(passive(1, 1_000, 10_000, 2)), 100));
        let t0 = Instant::now();
        eject(&s, 1, t0);
        let t1 = t0 + Duration::from_secs(1);
        let first = s.pick(t1).unwrap();
        let second = s.pick(t1).unwrap();
        assert_eq!((first.index, second.index), (1, 1));
        assert!(picks(&s, 6, t1).iter().all(|&i| i == 0), "budget spent: endpoint 1 is excluded");
        drop((first, second));
    }

    #[test]
    fn a_dropped_ticket_returns_its_half_open_unit() {
        let s = selector_with(&[1], health(None, Some(passive(1, 1_000, 10_000, 1)), 100));
        let t0 = Instant::now();
        eject(&s, 0, t0);
        assert!(s.pick(t0).is_none(), "every endpoint excluded and cap = N");
        let t1 = t0 + Duration::from_secs(1);
        let probe = s.pick(t1).expect("half-open");
        assert!(s.pick(t1).is_none(), "the only unit is taken");
        drop(probe);
        assert_eq!(s.pick(t1).map(|c| c.index), Some(0));
    }

    #[test]
    fn active_only_health_gives_no_ticket_and_follows_probes() {
        let s = selector_with(&[1, 1], health(Some(active(1, 1)), None, 100));
        let now = Instant::now();
        assert!(s.pick(now).unwrap().ticket.is_none());
        assert!(s.states()[0].record_probe(Err(Cause::Connect), now).is_some());
        assert!(picks(&s, 4, now).iter().all(|&i| i == 1));
        assert!(s.states()[0].record_probe(Ok(()), now).is_some());
        assert_eq!(distinct(picks(&s, 4, now)), [0, 1]);
        assert!(s.states()[0].record_probe(Err(Cause::Connect), now).is_some());
        assert!(s.states()[1].record_probe(Err(Cause::Connect), now).is_some());
        assert!(s.pick(now).is_none());
    }

    #[test]
    fn equal_addresses_share_one_gauge_row_counting_the_usable_ones() {
        let h = health(None, Some(passive(1, 60_000, 300_000, 1)), 100);
        let states = (0..3)
            .map(|_| Arc::new(EndpointState::new("api", "10.0.0.9:80", h.clone(), Fixed::mid())))
            .collect();
        let s = HealthSelector::new(states, vec![1, 1, 1], &h);
        let now = Instant::now();
        eject(&s, 1, now);
        assert_eq!(s.gauge(now), [("10.0.0.9:80".to_string(), 2.0)]);
    }

    #[test]
    fn status_partitions_the_endpoints() {
        let s = selector_with(
            &[1, 1, 1, 1],
            health(Some(active(1, 1)), Some(passive(1, 1_000, 10_000, 1)), 100),
        );
        let t0 = Instant::now();
        eject(&s, 2, t0); // half-open from t0 + 1 s
        eject(&s, 1, t0 + Duration::from_millis(500)); // ejected until t0 + 1.5 s
        assert!(s.states()[3].record_probe(Err(Cause::Connect), t0).is_some());
        assert_eq!(
            s.status(t0 + Duration::from_secs(1)),
            BackendHealthStatus {
                endpoints: 4,
                healthy: 1,
                half_open: 1,
                ejected: 2,
                excluded: 2,
            }
        );
    }
}
```

- [ ] **Step 2: Register the module and run the tests to verify they fail**

In `crates/gateway-runtime/src/health/mod.rs`, below `mod state;`, add `mod select;` and:

```rust
pub use select::{BackendHealthStatus, Chosen, HealthSelector, HealthTicket};
```

Run: `cargo test --locked -p gateway-runtime health::select`
Expected: compile errors: `cannot find type HealthSelector`, `BackendHealthStatus`, `CompiledHealth`, `Instant`, and so on.

- [ ] **Step 3: Implement the selector and the ticket**

Put this above the test module in `crates/gateway-runtime/src/health/select.rs`:

```rust
//! Endpoint selection for one backend with `health` (spec §4.2, §4.3).
//! The view (usable endpoints with their own `WeightedCursor`, half-open
//! candidates) is cached in an `ArcSwap` and rebuilt under a per-backend
//! mutex when a member's version changed or an ejection expired. With
//! nothing changing, a pick is one atomic load of the view plus one version
//! load per endpoint.

use std::sync::{Arc, Mutex};
use std::time::Instant;

use arc_swap::ArcSwap;
use gateway_config::CompiledHealth;

use super::state::{Admission, EndpointState, EndpointStatus};
use super::{PassiveOutcome, Transition};
use crate::weighted::WeightedCursor;

/// The endpoints of one backend with `health` in one generation.
pub struct HealthSelector {
    states: Vec<Arc<EndpointState>>,
    weights: Vec<u64>,
    max_ejected_percent: u8,
    /// The backend has `passive`: requests record their outcome.
    passive: bool,
    view: ArcSwap<View>,
    rebuild: Mutex<()>,
}

struct View {
    versions: Vec<u64>,
    /// The earliest end of a member's ejection: the view is stale from then
    /// (half-open is entered lazily, spec §4.1).
    recheck_at: Option<Instant>,
    /// Endpoints given normal traffic and whether their outcomes are
    /// recorded (`false` for one returned only by the cap).
    usable: Vec<(usize, bool)>,
    cursor: Option<WeightedCursor>,
    /// Half-open endpoints with budget left, lowest index first.
    half_open: Vec<usize>,
}

/// The endpoint chosen for one request.
#[derive(Debug)]
pub struct Chosen {
    pub index: usize,
    /// `Some` when the backend has `passive` and the endpoint's outcome is
    /// recorded.
    pub ticket: Option<HealthTicket>,
}

/// Counts for `/v1/status` (spec §7). `healthy + half_open + ejected ==
/// endpoints`; `excluded` is how many get no traffic after the cap.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct BackendHealthStatus {
    pub endpoints: usize,
    pub healthy: usize,
    pub half_open: usize,
    pub ejected: usize,
    pub excluded: usize,
}

fn cap(endpoints: usize, max_ejected_percent: u8) -> usize {
    endpoints * usize::from(max_ejected_percent) / 100
}

fn build(
    states: &[Arc<EndpointState>],
    weights: &[u64],
    max_ejected_percent: u8,
    now: Instant,
) -> View {
    let mut versions = Vec::with_capacity(states.len());
    let mut recheck_at: Option<Instant> = None;
    let mut usable = Vec::with_capacity(states.len());
    let mut half_open = Vec::new();
    let mut excluded: Vec<(Instant, usize)> = Vec::new();
    for (i, state) in states.iter().enumerate() {
        // Version before the read: a change racing with this build makes
        // the view stale next time instead of being lost.
        versions.push(state.version());
        let view = state.view(now);
        if let Some(until) = view.until {
            recheck_at = Some(recheck_at.map_or(until, |at| at.min(until)));
        }
        match view.admission {
            Admission::Usable => usable.push((i, true)),
            Admission::HalfOpen => half_open.push(i),
            Admission::Excluded => excluded.push((view.ejected_at.unwrap_or(now), i)),
        }
    }
    let cap = cap(states.len(), max_ejected_percent);
    if excluded.len() > cap {
        // Oldest `ejected_at` first, ties by lowest index (spec §4.3).
        excluded.sort_unstable();
        let back = excluded.len() - cap;
        usable.extend(excluded[..back].iter().map(|&(_, i)| (i, false)));
        usable.sort_unstable_by_key(|&(i, _)| i);
    }
    let cursor = (!usable.is_empty())
        .then(|| WeightedCursor::new(usable.iter().map(|&(i, _)| weights[i])));
    View {
        versions,
        recheck_at,
        usable,
        cursor,
        half_open,
    }
}

impl HealthSelector {
    pub fn new(states: Vec<Arc<EndpointState>>, weights: Vec<u64>, health: &CompiledHealth) -> Self {
        assert_eq!(states.len(), weights.len(), "one weight per endpoint");
        let view = build(&states, &weights, health.max_ejected_percent, Instant::now());
        Self {
            states,
            weights,
            max_ejected_percent: health.max_ejected_percent,
            passive: health.passive.is_some(),
            view: ArcSwap::from_pointee(view),
            rebuild: Mutex::new(()),
        }
    }

    pub fn states(&self) -> &[Arc<EndpointState>] {
        &self.states
    }

    fn fresh(&self, view: &View, now: Instant) -> bool {
        view.recheck_at.is_none_or(|at| now < at)
            && self
                .states
                .iter()
                .zip(&view.versions)
                .all(|(state, version)| state.version() == *version)
    }

    fn current(&self, now: Instant) -> Arc<View> {
        let view = self.view.load_full();
        if self.fresh(&view, now) {
            return view;
        }
        let _rebuilding = self.rebuild.lock().unwrap_or_else(|e| e.into_inner());
        let view = self.view.load_full();
        if self.fresh(&view, now) {
            return view;
        }
        // The rotation restarts at each rebuild, as at a reload.
        let next = Arc::new(build(&self.states, &self.weights, self.max_ejected_percent, now));
        self.view.store(Arc::clone(&next));
        next
    }

    /// Spec §4.2 steps 1 to 3: a half-open endpoint with budget (lowest
    /// index) first, else weighted round-robin over the usable endpoints.
    /// `None`: nothing usable or admittable, the route skips this backend.
    pub fn pick(&self, now: Instant) -> Option<Chosen> {
        let view = self.current(now);
        for &i in &view.half_open {
            if let Some(epoch) = self.states[i].take_half_open(now) {
                return Some(Chosen {
                    index: i,
                    ticket: Some(HealthTicket::new(&self.states[i], Some(epoch))),
                });
            }
        }
        let cursor = view.cursor.as_ref()?;
        let (index, recorded) = view.usable[cursor.next_index()];
        let ticket = (self.passive && recorded).then(|| HealthTicket::new(&self.states[index], None));
        Some(Chosen { index, ticket })
    }

    pub fn status(&self, now: Instant) -> BackendHealthStatus {
        let mut status = BackendHealthStatus {
            endpoints: self.states.len(),
            ..BackendHealthStatus::default()
        };
        let mut excluded = 0;
        for state in &self.states {
            let view = state.view(now);
            match view.status {
                EndpointStatus::Healthy => status.healthy += 1,
                EndpointStatus::HalfOpen => status.half_open += 1,
                EndpointStatus::Ejected => status.ejected += 1,
            }
            if view.admission == Admission::Excluded {
                excluded += 1;
            }
        }
        status.excluded = excluded.min(cap(self.states.len(), self.max_ejected_percent));
        status
    }

    /// `(endpoint address, 1.0 when usable else 0.0)` in configuration
    /// order. Endpoints written with the same address share one row (one
    /// label set) whose value is the number of usable ones among them.
    pub fn gauge(&self, now: Instant) -> Vec<(String, f64)> {
        let mut rows: Vec<(String, f64)> = Vec::with_capacity(self.states.len());
        for state in &self.states {
            let value = if state.status(now) == EndpointStatus::Healthy {
                1.0
            } else {
                0.0
            };
            match rows.iter_mut().find(|(endpoint, _)| endpoint == state.endpoint()) {
                Some(row) => row.1 += value,
                None => rows.push((state.endpoint().to_string(), value)),
            }
        }
        rows
    }
}

/// The passive-health bookkeeping of one request (spec §5): which endpoint,
/// and the half-open unit it took. Recording consumes it; dropping it
/// without an outcome returns the unit.
pub struct HealthTicket {
    state: Arc<EndpointState>,
    half_open: Option<u64>,
    recorded: bool,
}

impl HealthTicket {
    fn new(state: &Arc<EndpointState>, half_open: Option<u64>) -> Self {
        Self {
            state: Arc::clone(state),
            half_open,
            recorded: false,
        }
    }

    /// True when the request took a half-open unit.
    pub fn is_half_open(&self) -> bool {
        self.half_open.is_some()
    }

    /// Records the request's final outcome; returns the endpoint and its
    /// transition when the outcome changed its usability.
    pub fn record(
        mut self,
        outcome: PassiveOutcome,
        now: Instant,
    ) -> Option<(Arc<EndpointState>, Transition)> {
        self.recorded = true;
        let transition = self.state.record_passive(outcome, self.half_open, now)?;
        Some((Arc::clone(&self.state), transition))
    }
}

impl Drop for HealthTicket {
    fn drop(&mut self) {
        if !self.recorded
            && let Some(epoch) = self.half_open
        {
            self.state.return_half_open(epoch);
        }
    }
}

impl std::fmt::Debug for HealthTicket {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HealthTicket")
            .field("endpoint", &self.state.endpoint())
            .field("half_open", &self.half_open.is_some())
            .finish()
    }
}
```

In `crates/gateway-runtime/src/lib.rs`, extend the `health` export:

```rust
pub use health::{
    Admission, BackendHealthStatus, Cause, Chosen, EndpointState, EndpointStatus, EndpointView,
    HealthSelector, HealthTicket, Jitter, PassiveOutcome, Reason, SplitMix, Transition,
};
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-runtime health::`
Expected: `test result: ok. 27 passed` (16 state tests from Task 2 and these 11 selection tests). The selection tests:
- `without_exclusions_traffic_follows_the_weights`, `an_ejected_endpoint_gets_no_traffic_until_its_half_open_request_succeeds`;
- `the_cap_returns_the_oldest_ejected_first`, `ties_in_ejection_time_return_the_lowest_index`, `an_endpoint_returned_by_the_cap_gets_no_ticket_and_reports_unhealthy`, `no_endpoint_only_when_the_cap_is_every_endpoint`;
- `a_half_open_endpoint_takes_exactly_its_budget_before_the_others`, `a_dropped_ticket_returns_its_half_open_unit`;
- `active_only_health_gives_no_ticket_and_follows_probes`, `equal_addresses_share_one_gauge_row_counting_the_usable_ones`, `status_partitions_the_endpoints`.

- [ ] **Step 5: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings`
Expected: no warnings.

```bash
git add crates/gateway-runtime/src/health/select.rs crates/gateway-runtime/src/health/mod.rs \
  crates/gateway-runtime/src/lib.rs
git commit -m "Select endpoints by health with a cached view and the ejection cap

Half-open endpoints take their budget first, then weighted round-robin
over usable endpoints; max_ejected_percent returns the oldest ejected.
A HealthTicket records the outcome or returns its half-open unit.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Snapshot integration: carry-over by endpoint key, route failover, reset events

**Files:**
- Modify: `crates/gateway-runtime/src/health/mod.rs` (`UpstreamHealth`, `HealthReset`, key)
- Modify: `crates/gateway-runtime/src/weighted.rs` (`next_index_among`)
- Modify: `crates/gateway-runtime/src/snapshot.rs` (`health` field, `Upstream::ticket`, `pick` → `Result`, `NoHealthyUpstream`, `prepare_after`)
- Modify: `crates/gateway-runtime/src/generation.rs` (`Reset::endpoint`, `prepare_generation`)
- Modify: `crates/gateway-runtime/src/reload.rs` (`state_reset` line carries `endpoint`)
- Modify: `crates/gateway-runtime/src/lib.rs` (exports)
- Create: `crates/gateway-runtime/tests/health.rs`
- Modify: `crates/gateway-runtime/tests/runtime.rs`, `crates/gateway-runtime/tests/tls.rs` (`pick(..).unwrap()`), `crates/gateway-runtime/tests/reload.rs` (reset test)

**Interfaces:**
- Consumes: Task 1's `CompiledBackend::health` and `CompiledEndpoint::address`; Task 3's `HealthSelector`, `HealthTicket`, `BackendHealthStatus`.
- Produces:
  - `UpstreamHealth::carry_over(config: &CompiledConfig, addresses: &[Vec<SocketAddr>], pool_keys: &[u64], previous: Option<&UpstreamHealth>) -> (UpstreamHealth, Vec<HealthReset>)`.
  - `UpstreamHealth::backend(&self, index: usize) -> Option<&HealthSelector>`.
  - `UpstreamHealth::status(&self, now) -> Vec<(String, BackendHealthStatus)>` (backends with `health`, configuration order).
  - `UpstreamHealth::gauge(&self, now) -> Vec<((String, String), f64)>` (backend id, then configuration order).
  - `#[derive(Debug, Clone, PartialEq, Eq)] struct HealthReset { pub backend: String, pub endpoint: String }`.
  - `WeightedCursor::next_index_among(&self, allowed: &[bool]) -> Option<usize>`.
  - `Snapshot::health(&self) -> &UpstreamHealth`.
  - `Snapshot::pick(&self, route) -> Result<Upstream<'_>, NoHealthyUpstream<'_>>`.
  - `Upstream` gains `pub ticket: Option<HealthTicket>` and is no longer `Copy`.
  - `pub struct NoHealthyUpstream<'a> { pub backend: &'a CompiledBackend }`.
  - `Snapshot::prepare_after(..) -> Result<(Snapshot, Vec<StateReset>, Vec<HealthReset>), Problem>`.
  - `Reset { kind, id, endpoint: Option<String> }`.
  - `state_reset` event lines for `upstream_health` carry `endpoint`.

- [ ] **Step 1: Write the failing weighted-cursor test**

Append inside `mod tests` of `crates/gateway-runtime/src/weighted.rs`:

```rust
    #[test]
    fn among_skips_disallowed_items_and_renormalises_on_its_own_counter() {
        let cursor = WeightedCursor::new([1, 1, 2]);
        let picks: Vec<_> = (0..6)
            .map(|_| cursor.next_index_among(&[false, true, true]).unwrap())
            .collect();
        assert_eq!(picks, [1, 2, 2, 1, 2, 2]);
        assert_eq!(cursor.next_index_among(&[false, false, false]), None);
        // The main rotation did not move.
        assert_eq!(take(&cursor, 4), [0, 1, 2, 2]);
    }
```

- [ ] **Step 2: Write the failing snapshot and carry-over tests**

Create `crates/gateway-runtime/tests/health.rs`:

```rust
//! Snapshot selection with upstream health (E3): failover across a route's
//! backends, renormalised weights, the 503 condition, and endpoint state
//! carried across reloads by key.

use std::sync::Arc;
use std::time::Instant;

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{Cause, EndpointState, HealthReset, PassiveOutcome, Snapshot};
use serde_json::{Value, json};

const FAIL: PassiveOutcome = PassiveOutcome::Failure(Cause::Connect);

fn minimal() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../examples/standalone/gateway-minimal.json"
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// Backend `id` over 127.0.0.1 `ports`, with `health` when given.
fn backend(id: &str, ports: &[u16], health: Option<Value>) -> Value {
    let endpoints: Vec<Value> = ports
        .iter()
        .map(|p| json!({ "address": format!("127.0.0.1:{p}"), "weight": 1 }))
        .collect();
    let mut b = json!({
        "id": id, "protocol": "HTTP1", "load_balancing": "round_robin",
        "endpoints": endpoints, "tls": { "enabled": false }
    });
    if let Some(health) = health {
        b["health"] = health;
    }
    b
}

/// Ejects at the first failure, for a minute.
fn passive() -> Value {
    json!({ "passive": { "consecutive_failures": 1, "ejection_ms": 60000 } })
}

/// The minimal example with `backends` and its route over `refs`.
fn doc(backends: Vec<Value>, refs: &[(&str, u64)]) -> Value {
    let mut doc = minimal();
    doc["spec"]["backends"] = json!(backends);
    let refs: Vec<Value> = refs
        .iter()
        .map(|(id, weight)| json!({ "backend_id": id, "weight": weight }))
        .collect();
    doc["spec"]["routes"][0]["action"]["backend_refs"] = json!(refs);
    doc
}

fn state(snapshot: &Snapshot, backend: usize, endpoint: usize) -> Arc<EndpointState> {
    Arc::clone(&snapshot.health().backend(backend).expect("health").states()[endpoint])
}

fn eject_all(snapshot: &Snapshot, backend: usize) {
    for s in snapshot.health().backend(backend).unwrap().states() {
        assert!(s.record_passive(FAIL, None, Instant::now()).is_some());
    }
}

fn picked(snapshot: &Snapshot, n: usize) -> Vec<String> {
    let route = &snapshot.config().routes[0];
    (0..n)
        .map(|_| snapshot.pick(route).expect("a usable upstream").backend.id.clone())
        .collect()
}

fn next(previous: &Snapshot, doc: &Value) -> (Snapshot, Vec<HealthReset>) {
    let (snapshot, _, resets) =
        Snapshot::prepare_after(compile(doc), previous.generation() + 1, previous).unwrap();
    (snapshot, resets)
}

fn reset(backend: &str, port: u16) -> HealthReset {
    HealthReset {
        backend: backend.into(),
        endpoint: format!("127.0.0.1:{port}"),
    }
}

#[test]
fn a_backend_without_health_has_no_selector_and_keeps_its_rotation() {
    let s = Snapshot::prepare(compile(&doc(vec![backend("plain", &[9000, 9001], None)], &[("plain", 1)])), 1).unwrap();
    assert!(s.health().backend(0).is_none());
    let route = &s.config().routes[0];
    let ports: Vec<u16> = (0..4).map(|_| s.pick(route).unwrap().address.port()).collect();
    assert_eq!(ports, [9000, 9001, 9000, 9001]);
    assert!(s.pick(route).unwrap().ticket.is_none());
}

#[test]
fn a_backend_without_a_usable_endpoint_is_skipped_by_the_route() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("primary", &[9000, 9001], Some(passive())),
                backend("secondary", &[9002], None),
            ],
            &[("primary", 1), ("secondary", 1)],
        )),
        1,
    )
    .unwrap();
    assert!(picked(&s, 4).contains(&"primary".to_string()));
    eject_all(&s, 0);
    assert!(picked(&s, 20).iter().all(|b| b == "secondary"));
}

#[test]
fn weights_are_renormalised_over_backends_with_a_usable_endpoint() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("a", &[9000], Some(passive())),
                backend("b", &[9001], None),
                backend("c", &[9002], None),
            ],
            &[("a", 1), ("b", 1), ("c", 2)],
        )),
        1,
    )
    .unwrap();
    eject_all(&s, 0);
    let picks = picked(&s, 300);
    let count = |id: &str| picks.iter().filter(|b| *b == id).count();
    assert_eq!((count("a"), count("b"), count("c")), (0, 100, 200));
}

#[test]
fn no_healthy_upstream_only_when_every_backend_of_the_route_is_down() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("primary", &[9000], Some(passive())),
                backend("secondary", &[9001], Some(passive())),
            ],
            &[("primary", 1), ("secondary", 1)],
        )),
        1,
    )
    .unwrap();
    let route = &s.config().routes[0];
    eject_all(&s, 0);
    assert_eq!(s.pick(route).unwrap().backend.id, "secondary");
    eject_all(&s, 1);
    let refused = s.pick(route).unwrap_err();
    assert!(["primary", "secondary"].contains(&refused.backend.id.as_str()));
}

#[test]
fn an_unchanged_key_carries_the_endpoint_state_across_a_reload() {
    let first_doc = doc(vec![backend("pool", &[9000, 9001], Some(passive()))], &[("pool", 1)]);
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    assert!(state(&first, 0, 0).record_passive(FAIL, None, Instant::now()).is_some());
    // An endpoint weight and a route path are not part of the key.
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["endpoints"][1]["weight"] = json!(5);
    changed["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
    let (second, resets) = next(&first, &changed);
    assert!(resets.is_empty());
    assert!(Arc::ptr_eq(&state(&first, 0, 0), &state(&second, 0, 0)));
    assert!(Arc::ptr_eq(&state(&first, 0, 1), &state(&second, 0, 1)));
    assert_eq!(second.health().backend(0).unwrap().status(Instant::now()).ejected, 1);
    assert!(picked(&second, 6).iter().all(|b| b == "pool"));
}

#[test]
fn a_changed_health_block_resets_every_endpoint_of_the_backend() {
    let first_doc = doc(vec![backend("pool", &[9000, 9001], Some(passive()))], &[("pool", 1)]);
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    assert!(state(&first, 0, 0).record_passive(FAIL, None, Instant::now()).is_some());
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["health"]["passive"]["ejection_ms"] = json!(59000);
    let (second, resets) = next(&first, &changed);
    assert_eq!(resets, [reset("pool", 9000), reset("pool", 9001)]);
    assert!(!Arc::ptr_eq(&state(&first, 0, 0), &state(&second, 0, 0)));
    assert_eq!(second.health().backend(0).unwrap().status(Instant::now()).healthy, 2);
}

#[test]
fn a_changed_address_is_a_new_endpoint_and_a_reset() {
    let first_doc = doc(vec![backend("pool", &[9000, 9001], Some(passive()))], &[("pool", 1)]);
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    let mut changed = first_doc.clone();
    changed["spec"]["backends"][0]["endpoints"][1]["address"] = json!("127.0.0.1:9005");
    let (second, resets) = next(&first, &changed);
    assert_eq!(resets, [reset("pool", 9005)]);
    assert!(Arc::ptr_eq(&state(&first, 0, 0), &state(&second, 0, 0)));
}

#[test]
fn new_backends_and_gained_or_lost_health_are_not_resets() {
    let first = Snapshot::prepare(
        compile(&doc(
            vec![backend("gains", &[9000], None), backend("loses", &[9001], Some(passive()))],
            &[("gains", 1)],
        )),
        1,
    )
    .unwrap();
    let (second, resets) = next(
        &first,
        &doc(
            vec![
                backend("gains", &[9000], Some(passive())),
                backend("loses", &[9001], None),
                backend("fresh", &[9002], Some(passive())),
            ],
            &[("gains", 1)],
        ),
    );
    assert!(resets.is_empty(), "{resets:?}");
    assert!(second.health().backend(0).is_some());
    assert!(second.health().backend(1).is_none());
}

#[test]
fn equal_addresses_are_separate_endpoints_matched_by_ordinal() {
    let first_doc = doc(vec![backend("pool", &[9000, 9000, 9001], Some(passive()))], &[("pool", 1)]);
    let first = Snapshot::prepare(compile(&first_doc), 1).unwrap();
    assert!(!Arc::ptr_eq(&state(&first, 0, 0), &state(&first, 0, 1)));
    assert!(state(&first, 0, 1).record_passive(FAIL, None, Instant::now()).is_some());
    assert_eq!(first.health().backend(0).unwrap().status(Instant::now()).ejected, 1);
    let (second, resets) = next(&first, &first_doc);
    assert!(resets.is_empty());
    for j in 0..3 {
        assert!(Arc::ptr_eq(&state(&first, 0, j), &state(&second, 0, j)), "endpoint {j}");
    }
}

#[test]
fn status_and_gauge_list_only_backends_with_health() {
    let s = Snapshot::prepare(
        compile(&doc(
            vec![
                backend("zeta", &[9000], Some(passive())),
                backend("plain", &[9001], None),
                backend("alpha", &[9002, 9003], Some(passive())),
            ],
            &[("zeta", 1)],
        )),
        1,
    )
    .unwrap();
    assert!(state(&s, 2, 1).record_passive(FAIL, None, Instant::now()).is_some());
    let now = Instant::now();
    let names: Vec<String> = s.health().status(now).into_iter().map(|(id, _)| id).collect();
    assert_eq!(names, ["zeta", "alpha"], "configuration order");
    let rows = s.health().gauge(now);
    let expected = [
        (("alpha".to_string(), "127.0.0.1:9002".to_string()), 1.0),
        (("alpha".to_string(), "127.0.0.1:9003".to_string()), 0.0),
        (("zeta".to_string(), "127.0.0.1:9000".to_string()), 1.0),
    ];
    assert_eq!(rows, expected, "backend id, then configuration order");
}
```

Append to `crates/gateway-runtime/tests/reload.rs` (add `Cause, PassiveOutcome` to the `gateway_runtime` import list):

```rust
/// `doc()` with passive health on its backend; `ejection_ms` tells the
/// versions apart.
fn doc_with_health(ejection_ms: u64) -> Value {
    let mut doc = doc();
    doc["spec"]["backends"][0]["health"] =
        json!({ "passive": { "consecutive_failures": 1, "ejection_ms": ejection_ms } });
    doc
}

#[test]
fn a_reload_keeps_endpoint_health_unless_the_health_block_changed() {
    let log = Arc::new(ResetLog::default());
    let sink = Arc::clone(&log);
    let f = fixture_full(
        Box::new(prepare_generation),
        Duration::from_secs(30),
        move |_| sink,
    );
    *f.next.lock().unwrap() = Ok(doc_with_health(60_000));
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert!(log.0.lock().unwrap().is_empty(), "gaining health is not a reset");
    let state = Arc::clone(&f.store.load().health().backend(0).unwrap().states()[0]);
    assert!(state
        .record_passive(PassiveOutcome::Failure(Cause::Connect), None, Instant::now())
        .is_some());

    // Same health block, another route path: the ejection is carried over.
    let mut moved = doc_with_health(60_000);
    moved["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
    *f.next.lock().unwrap() = Ok(moved);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    let kept = f.store.load();
    assert!(Arc::ptr_eq(&state, &kept.health().backend(0).unwrap().states()[0]));
    assert!(log.0.lock().unwrap().is_empty());

    // A changed passive block resets the endpoint, with one state_reset.
    *f.next.lock().unwrap() = Ok(doc_with_health(59_000));
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    let fresh = f.store.load();
    assert!(!Arc::ptr_eq(&state, &fresh.health().backend(0).unwrap().states()[0]));
    assert_eq!(fresh.health().backend(0).unwrap().status(Instant::now()).healthy, 1);
    assert_eq!(
        *log.0.lock().unwrap(),
        [("upstream_health".to_string(), "echo".to_string())]
    );
}
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-runtime --lib --test health --test reload`
Expected: compile errors: no method `health` on `Snapshot`, `HealthReset` not found, `prepare_after` returns two values, `pick(..)` has no `unwrap`, no method `next_index_among`.

- [ ] **Step 4: Add `next_index_among`**

In `crates/gateway-runtime/src/weighted.rs`, give the cursor a second counter:

```rust
#[derive(Debug)]
pub struct WeightedCursor {
    cumulative: Vec<u64>,
    next: AtomicU64,
    /// Counter of `next_index_among`, kept apart so fallback picks neither
    /// shift nor alias the main rotation.
    among: AtomicU64,
}
```

In `new`, initialise it with `among: AtomicU64::new(0),` next to `next`. Add after `next_index`:

```rust
    /// Like `next_index`, over only the items whose `allowed` flag is set
    /// (same length as the weights), with the weights renormalised over
    /// them; `None` when none is allowed. E3: a route skipping a backend
    /// that has no usable endpoint.
    pub fn next_index_among(&self, allowed: &[bool]) -> Option<usize> {
        // Allocates, but only on the fallback path (a backend was skipped).
        let weights: Vec<(usize, u64)> = self
            .cumulative
            .iter()
            .enumerate()
            .filter(|&(i, _)| allowed[i])
            .map(|(i, &c)| (i, c - if i == 0 { 0 } else { self.cumulative[i - 1] }))
            .collect();
        let total: u64 = weights.iter().map(|&(_, w)| w).sum();
        if total == 0 {
            return None;
        }
        let mut n = self.among.fetch_add(1, Ordering::Relaxed) % total;
        for (i, w) in weights {
            if n < w {
                return Some(i);
            }
            n -= w;
        }
        None
    }
```

- [ ] **Step 5: Add `UpstreamHealth` and the endpoint key**

In `crates/gateway-runtime/src/health/mod.rs`, add at the top (after the module doc comment and before `mod state;`):

```rust
use std::collections::hash_map::DefaultHasher;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Instant;

use gateway_config::{BackendProtocol, CompiledBackend, CompiledConfig, CompiledHealth};
```

And after the `Transition` enum:

```rust
/// One generation's health state: a selector per backend with `health`.
/// Endpoint states are shared with other generations by key (spec §6).
pub struct UpstreamHealth {
    /// By backend index; `None` for a backend without `health`.
    backends: Vec<Option<HealthSet>>,
}

struct HealthSet {
    id: String,
    /// Endpoint keys, by endpoint index.
    keys: Vec<u64>,
    selector: HealthSelector,
}

/// An endpoint state a reload replaced (spec §6), reported as `state_reset`
/// with kind `upstream_health`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HealthReset {
    pub backend: String,
    /// The endpoint's `address` as written.
    pub endpoint: String,
}

/// `(backend id, address as written, ordinal among the backend's equal
/// addresses, resolved socket address, protocol, tls block, pool key,
/// health block)`, hashed like `policy_fingerprint`. The weight is not part
/// of it. The pool key hashes the backend id with its CA certificates, so a
/// `ca_file` whose contents changed is a new key too.
fn endpoint_key(
    backend: &CompiledBackend,
    index: usize,
    address: SocketAddr,
    pool_key: u64,
    health: &CompiledHealth,
) -> u64 {
    let written = &backend.endpoints[index].address;
    let ordinal = backend.endpoints[..index]
        .iter()
        .filter(|e| e.address == *written)
        .count();
    let mut hasher = DefaultHasher::new();
    backend.id.hash(&mut hasher);
    written.hash(&mut hasher);
    ordinal.hash(&mut hasher);
    address.hash(&mut hasher);
    (backend.protocol == BackendProtocol::Http2).hash(&mut hasher);
    backend
        .tls
        .as_ref()
        .map(|t| (&t.server_name, &t.ca_file))
        .hash(&mut hasher);
    pool_key.hash(&mut hasher);
    health.hash(&mut hasher);
    hasher.finish()
}

impl UpstreamHealth {
    /// Builds the health state of `config`: an endpoint whose key matches one
    /// in `previous` shares its state (counters, ejection, `n`, probe task);
    /// any other starts healthy. Returns one `HealthReset` per endpoint of a
    /// backend that already had `health` whose key matched nothing; a new
    /// backend, or one gaining or losing `health`, is not a reset.
    /// `addresses` and `pool_keys` are the snapshot's, by backend index.
    pub fn carry_over(
        config: &CompiledConfig,
        addresses: &[Vec<SocketAddr>],
        pool_keys: &[u64],
        previous: Option<&UpstreamHealth>,
    ) -> (Self, Vec<HealthReset>) {
        let mut known: HashMap<u64, &Arc<EndpointState>> = HashMap::new();
        let mut had_health: HashSet<&str> = HashSet::new();
        for set in previous.into_iter().flat_map(|p| p.backends.iter().flatten()) {
            had_health.insert(set.id.as_str());
            for (key, state) in set.keys.iter().zip(set.selector.states()) {
                known.insert(*key, state);
            }
        }
        let mut resets = Vec::new();
        let backends = config
            .backends
            .iter()
            .enumerate()
            .map(|(b, backend)| {
                let health = backend.health.as_ref()?;
                let mut keys = Vec::with_capacity(backend.endpoints.len());
                let mut states = Vec::with_capacity(backend.endpoints.len());
                for (j, endpoint) in backend.endpoints.iter().enumerate() {
                    let key = endpoint_key(backend, j, addresses[b][j], pool_keys[b], health);
                    let state = match known.get(&key) {
                        Some(state) => Arc::clone(state),
                        None => {
                            if had_health.contains(backend.id.as_str()) {
                                resets.push(HealthReset {
                                    backend: backend.id.clone(),
                                    endpoint: endpoint.address.clone(),
                                });
                            }
                            Arc::new(EndpointState::new(
                                &backend.id,
                                &endpoint.address,
                                health.clone(),
                                Box::new(SplitMix::new()),
                            ))
                        }
                    };
                    keys.push(key);
                    states.push(state);
                }
                let weights = backend.endpoints.iter().map(|e| e.weight).collect();
                Some(HealthSet {
                    id: backend.id.clone(),
                    keys,
                    selector: HealthSelector::new(states, weights, health),
                })
            })
            .collect();
        (Self { backends }, resets)
    }

    pub fn backend(&self, index: usize) -> Option<&HealthSelector> {
        self.backends.get(index)?.as_ref().map(|set| &set.selector)
    }

    /// `(backend id, counts)` per backend with `health`, configuration order.
    pub fn status(&self, now: Instant) -> Vec<(String, BackendHealthStatus)> {
        self.backends
            .iter()
            .flatten()
            .map(|set| (set.id.clone(), set.selector.status(now)))
            .collect()
    }

    /// Rows of `gatewayd_upstream_endpoint_healthy`: `((backend id, endpoint
    /// address), 1.0 or 0.0)`, by backend id, then configuration order.
    pub fn gauge(&self, now: Instant) -> Vec<((String, String), f64)> {
        let mut sets: Vec<&HealthSet> = self.backends.iter().flatten().collect();
        sets.sort_by(|a, b| a.id.cmp(&b.id));
        sets.into_iter()
            .flat_map(|set| {
                set.selector
                    .gauge(now)
                    .into_iter()
                    .map(move |(endpoint, value)| ((set.id.clone(), endpoint), value))
            })
            .collect()
    }
}

impl std::fmt::Debug for UpstreamHealth {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let ids: Vec<&str> = self.backends.iter().flatten().map(|s| s.id.as_str()).collect();
        f.debug_struct("UpstreamHealth").field("backends", &ids).finish()
    }
}
```

- [ ] **Step 6: Integrate into the snapshot**

In `crates/gateway-runtime/src/snapshot.rs`:

Add to the imports:

```rust
use std::time::Instant;

use crate::health::{HealthReset, HealthTicket, UpstreamHealth};
```

Add the field to `Snapshot`, after `policies`:

```rust
    /// Upstream health of every backend with `health` (E3); endpoint states
    /// are shared with other generations by key.
    health: UpstreamHealth,
```

Replace `Upstream` and add `NoHealthyUpstream`:

```rust
/// The upstream chosen for one request.
#[derive(Debug)]
pub struct Upstream<'a> {
    pub backend: &'a CompiledBackend,
    pub address: SocketAddr,
    /// The backend's `ca_file` bundle; `None` means the system trust store.
    pub ca: Option<&'a CaBundle>,
    /// Splits Pingora's upstream connection pool per backend and trust root
    /// (`HttpPeer::group_key`). Pingora's pool key ignores `options.ca`, so
    /// without this a connection verified against one backend's CA could be
    /// reused by another backend with the same address and SNI.
    pub pool_key: u64,
    /// Passive-health bookkeeping of the chosen endpoint (E3); `None` when
    /// the backend has no `passive` health.
    pub ticket: Option<HealthTicket>,
}

/// No backend of the route has a usable endpoint (spec §4.2 step 4).
#[derive(Debug)]
pub struct NoHealthyUpstream<'a> {
    /// The backend the route's weighted pick chose first (access log).
    pub backend: &'a CompiledBackend,
}
```

Replace `prepare`, `prepare_after` and the signature and end of `build`:

```rust
    pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
        let policies = PolicySet::new(&bound_policies(&config));
        Self::build(config, generation, policies, None).map(|(snapshot, _)| snapshot)
    }

    /// Like `prepare`, carrying over the state of unchanged policies from
    /// `previous` (rate-limit buckets, JWKS caches, V6b) and of endpoints
    /// whose health key is unchanged (E3). Returns one `StateReset` per
    /// policy whose settings changed and one `HealthReset` per endpoint
    /// state replaced.
    pub fn prepare_after(
        config: CompiledConfig,
        generation: u64,
        previous: &Snapshot,
    ) -> Result<(Self, Vec<StateReset>, Vec<HealthReset>), Problem> {
        let (policies, resets) =
            PolicySet::carry_over(&bound_policies(&config), Some(previous.policies()));
        let (snapshot, health_resets) =
            Self::build(config, generation, policies, Some(previous.health()))?;
        Ok((snapshot, resets, health_resets))
    }

    fn build(
        config: CompiledConfig,
        generation: u64,
        policies: PolicySet,
        previous_health: Option<&UpstreamHealth>,
    ) -> Result<(Self, Vec<HealthReset>), Problem> {
```

The body of `build` stays the same up to and including `backend_cursors`. Replace its final `Ok(Self { .. })` with:

```rust
        let (health, health_resets) =
            UpstreamHealth::carry_over(&config, &addresses, &pool_keys, previous_health);
        Ok((
            Self {
                generation,
                config,
                route_cursors,
                backend_cursors,
                addresses,
                cas,
                pool_keys,
                plugins: None,
                policies,
                health,
                drain: Arc::new(Drain::default()),
            },
            health_resets,
        ))
    }
```

Add the accessor after `policies()`:

```rust
    pub fn health(&self) -> &UpstreamHealth {
        &self.health
    }
```

Replace `pick` with:

```rust
    /// Picks a backend by the route's weights, then an endpoint of it. A
    /// backend whose `health` leaves no usable or admittable endpoint is
    /// skipped, and the pick is repeated over the route's other backends
    /// with weights renormalised over them, each backend tried at most once
    /// (spec §4.2; selection before any upstream I/O, not a retry). `Err`
    /// only when no backend of the route has one. `route` must belong to
    /// this snapshot.
    pub fn pick(&self, route: &CompiledRoute) -> Result<Upstream<'_>, NoHealthyUpstream<'_>> {
        let now = Instant::now();
        let cursor = &self.route_cursors[&route.id];
        let first = cursor.next_index();
        if let Some(upstream) = self.pick_backend(route.backend_refs[first].backend_index, now) {
            return Ok(upstream);
        }
        let mut untried = vec![true; route.backend_refs.len()];
        untried[first] = false;
        while let Some(i) = cursor.next_index_among(&untried) {
            untried[i] = false;
            if let Some(upstream) = self.pick_backend(route.backend_refs[i].backend_index, now) {
                return Ok(upstream);
            }
        }
        Err(NoHealthyUpstream {
            backend: &self.config.backends[route.backend_refs[first].backend_index],
        })
    }

    /// An endpoint of backend `index`: by its weights without `health`, or
    /// through its `HealthSelector`.
    fn pick_backend(&self, index: usize, now: Instant) -> Option<Upstream<'_>> {
        let (endpoint, ticket) = match self.health.backend(index) {
            None => (self.backend_cursors[index].next_index(), None),
            Some(selector) => {
                let chosen = selector.pick(now)?;
                (chosen.index, chosen.ticket)
            }
        };
        Some(Upstream {
            backend: &self.config.backends[index],
            address: self.addresses[index][endpoint],
            ca: self.cas[index].as_ref(),
            pool_key: self.pool_keys[index],
            ticket,
        })
    }
```

- [ ] **Step 7: Report health resets through the reload**

In `crates/gateway-runtime/src/generation.rs`, replace `Reset` with:

```rust
/// Per-config state a reload replaced instead of carrying it over (V6b, E3).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Reset {
    /// `rate_limit`, `jwks`, `lua_pool` or `upstream_health`.
    pub kind: &'static str,
    /// The policy id, `lua_executor`, or the backend id.
    pub id: String,
    /// The endpoint's configured address; `upstream_health` only.
    pub endpoint: Option<String>,
}
```

In `prepare_generation`, replace everything from `let (snapshot, policy_resets) = ...` to the end of the `if lua_replaced` block with:

```rust
    let (snapshot, policy_resets, health_resets) =
        Snapshot::prepare_after(config, generation, previous)?;
    let snapshot = snapshot.with_plugins(plugins.map(Arc::new));
    let mut resets: Vec<Reset> = policy_resets
        .into_iter()
        .map(|r| Reset {
            kind: r.kind,
            id: r.policy_id,
            endpoint: None,
        })
        .collect();
    if lua_replaced {
        resets.push(Reset {
            kind: "lua_pool",
            id: "lua_executor".into(),
            endpoint: None,
        });
    }
    resets.extend(health_resets.into_iter().map(|r| Reset {
        kind: "upstream_health",
        id: r.backend,
        endpoint: Some(r.endpoint),
    }));
```

Add to its doc comment: `Endpoint health state is carried over by endpoint key (E3); a replaced one is an upstream_health reset.`

In `crates/gateway-runtime/src/reload.rs` `run`, replace the `emit(Level::Info, "state_reset", ...)` call inside `for reset in &prepared.resets` with:

```rust
            let mut fields = json!({ "kind": reset.kind, "id": reset.id });
            if let Some(endpoint) = &reset.endpoint {
                fields["endpoint"] = json!(endpoint);
            }
            emit(Level::Info, "state_reset", fields);
```

In `crates/gateway-runtime/src/lib.rs`, extend the exports:

```rust
pub use health::{
    Admission, BackendHealthStatus, Cause, Chosen, EndpointState, EndpointStatus, EndpointView,
    HealthReset, HealthSelector, HealthTicket, Jitter, PassiveOutcome, Reason, SplitMix,
    Transition, UpstreamHealth,
};
pub use snapshot::{
    ENDPOINT_UNRESOLVED, NoHealthyUpstream, Snapshot, SnapshotStore, StaleGeneration, Upstream,
};
```

(the second line replaces the existing `snapshot` export).

- [ ] **Step 8: Adapt the existing `pick` callers**

`pick` now returns a `Result`; the existing tests unwrap it.

In `crates/gateway-runtime/tests/runtime.rs`:
- `.map(|_| snapshot.pick(route).address.port())` becomes `.map(|_| snapshot.pick(route).unwrap().address.port())`.
- `assert_eq!(snapshot.pick(route).backend.id, "echo");` becomes `assert_eq!(snapshot.pick(route).unwrap().backend.id, "echo");`.
- `.map(|_| snapshot.pick(route).backend.id.as_str())` becomes `.map(|_| snapshot.pick(route).unwrap().backend.id.as_str())`.

In `crates/gateway-runtime/tests/tls.rs`: `snapshot.pick(route).ca.map(|ca| ca.len())` becomes `snapshot.pick(route).unwrap().ca.map(|ca| ca.len())`.

`proxy.rs` still calls `snapshot.pick(..)` as a value, so update that one call site now, minimally (Task 7 replaces it). In `upstream_peer`:

```rust
        let upstream = snapshot
            .pick(&snapshot.config().routes[index])
            .map_err(|_| Error::explain(ErrorType::InternalError, "no healthy upstream"))?;
```

- [ ] **Step 9: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-runtime`
Expected: every test passes, including:
- `weighted::tests::among_skips_disallowed_items_and_renormalises_on_its_own_counter`;
- in `health.rs` (10 tests): `a_backend_without_health_has_no_selector_and_keeps_its_rotation`, `a_backend_without_a_usable_endpoint_is_skipped_by_the_route`, `weights_are_renormalised_over_backends_with_a_usable_endpoint`, `no_healthy_upstream_only_when_every_backend_of_the_route_is_down`, `an_unchanged_key_carries_the_endpoint_state_across_a_reload`, `a_changed_health_block_resets_every_endpoint_of_the_backend`, `a_changed_address_is_a_new_endpoint_and_a_reset`, `new_backends_and_gained_or_lost_health_are_not_resets`, `equal_addresses_are_separate_endpoints_matched_by_ordinal`, `status_and_gauge_list_only_backends_with_health`;
- `reload::a_reload_keeps_endpoint_health_unless_the_health_block_changed`.

Every existing test is unchanged in outcome.

- [ ] **Step 10: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace`
Expected: clean, all green.

```bash
git add crates/gateway-runtime/src/health/mod.rs crates/gateway-runtime/src/weighted.rs \
  crates/gateway-runtime/src/snapshot.rs crates/gateway-runtime/src/generation.rs \
  crates/gateway-runtime/src/reload.rs crates/gateway-runtime/src/lib.rs \
  crates/gateway-runtime/src/proxy.rs crates/gateway-runtime/tests/health.rs \
  crates/gateway-runtime/tests/runtime.rs crates/gateway-runtime/tests/tls.rs \
  crates/gateway-runtime/tests/reload.rs
git commit -m "Carry endpoint health across reloads and skip backends with no usable endpoint

Snapshots own an UpstreamHealth built by endpoint key from the previous
generation; a replaced state is an upstream_health state_reset with its
endpoint. The route pick skips a backend without a usable endpoint and
renormalises the weights on a separate counter.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Probe scheduler on one `upstream-health` thread, at most 64 probes in flight

**Files:**
- Create: `crates/gateway-runtime/src/health/registry.rs`
- Modify: `crates/gateway-runtime/src/health/mod.rs` (module, exports, `report`)
- Modify: `crates/gateway-runtime/src/events.rs` (two `Telemetry` hooks)
- Modify: `crates/gateway-runtime/src/lib.rs` (exports)

**Interfaces:**
- Consumes: Task 2's `EndpointState::{record_probe, take_probe_cancel, backend, endpoint}`, `SplitMix`, `Jitter`, `Transition`, `Cause`; `crate::generation::guarded`; `crate::events::{emit, Level, Telemetry}`; `crate::tls::CaBundle`.
- Produces:
  - `pub const HEALTH_THREAD: &str = "upstream-health"` and `pub const MAX_PROBES_IN_FLIGHT: usize = 64`.
  - `#[derive(Clone)] pub struct ProbeTarget { pub backend: String, pub address: SocketAddr, pub server_name: Option<String>, pub ca: Option<CaBundle>, pub http2: bool, pub path: Option<String>, pub host: String, pub status: (u16, u16), pub interval: Duration, pub timeout: Duration }`.
  - `#[async_trait] pub trait Prober: Send + Sync + 'static { async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause>; }`.
  - `HealthProbes::start_with(prober: Arc<dyn Prober>, telemetry: Arc<dyn Telemetry>) -> std::io::Result<Arc<HealthProbes>>` (Task 6 adds `start(telemetry)`).
  - `HealthProbes::add(&self, endpoints: Vec<(Weak<EndpointState>, ProbeTarget)>)` and `HealthProbes::live(&self) -> usize`.
  - `Telemetry::upstream_ejection(&self, backend: &str, reason: &'static str)` and `Telemetry::upstream_probe(&self, backend: &str, result: &'static str, duration: Option<Duration>)`, both default no-ops.
  - `crate::health::report(telemetry: &dyn Telemetry, state: &EndpointState, transition: &Transition)`: writes `endpoint_ejected`/`endpoint_recovered` and calls `upstream_ejection`.

- [ ] **Step 1: Add the telemetry hooks and `report`**

In `crates/gateway-runtime/src/events.rs`, add `use std::time::Duration;` to the imports and these two methods to `trait Telemetry`, after `stream_started`:

```rust
    /// An endpoint of `backend` left traffic (E3); `reason` is `active` or
    /// `passive`. A re-ejection from half-open counts.
    fn upstream_ejection(&self, _backend: &str, _reason: &'static str) {}
    /// One active probe of `backend` ended (E3): `result` is `success`,
    /// `failure` or `skipped`; `duration` is `None` for a skipped round.
    fn upstream_probe(&self, _backend: &str, _result: &'static str, _duration: Option<Duration>) {}
```

In `crates/gateway-runtime/src/health/mod.rs`, add `mod registry;` after `mod select;`, this export after the `select` export:

```rust
pub use registry::{HEALTH_THREAD, HealthProbes, MAX_PROBES_IN_FLIGHT, ProbeTarget, Prober};
```

these imports next to the others:

```rust
use serde_json::json;

use crate::events::{Level, Telemetry, emit};
use crate::generation::guarded;
```

and this function after `impl std::fmt::Debug for UpstreamHealth`:

```rust
/// Writes the event of a transition and counts an ejection (spec §7):
/// `endpoint_ejected` at `warn` (`ejection_ms` and `ejections` for passive),
/// `endpoint_recovered` at `info`. Never the configuration's other values.
pub fn report(telemetry: &dyn Telemetry, state: &EndpointState, transition: &Transition) {
    match transition {
        Transition::Ejected {
            reason,
            cause,
            ejection_ms,
            ejections,
        } => {
            let mut fields = json!({
                "backend": state.backend(),
                "endpoint": state.endpoint(),
                "reason": reason.as_str(),
                "cause": cause.as_str(),
            });
            if let (Some(ms), Some(n)) = (ejection_ms, ejections) {
                fields["ejection_ms"] = json!(ms);
                fields["ejections"] = json!(n);
            }
            emit(Level::Warn, "endpoint_ejected", fields);
            guarded("upstream_ejection", || {
                telemetry.upstream_ejection(state.backend(), reason.as_str())
            });
        }
        Transition::Recovered { reason } => emit(
            Level::Info,
            "endpoint_recovered",
            json!({
                "backend": state.backend(),
                "endpoint": state.endpoint(),
                "reason": reason.as_str(),
            }),
        ),
    }
}
```

Extend the `health` export in `crates/gateway-runtime/src/lib.rs` with `HEALTH_THREAD, HealthProbes, MAX_PROBES_IN_FLIGHT, ProbeTarget, Prober` (keep the list sorted as rustfmt orders it).

- [ ] **Step 2: Write the failing scheduler tests**

Create `crates/gateway-runtime/src/health/registry.rs` with only the tests:

```rust
#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::sync::Mutex;
    use std::sync::atomic::AtomicBool;

    use super::*;
    use crate::events::NoTelemetry;
    use crate::health::Admission;
    use crate::health::testing::{active, health};

    fn target(backend: &str, interval_ms: u64, timeout_ms: u64) -> ProbeTarget {
        ProbeTarget {
            backend: backend.into(),
            address: "127.0.0.1:9".parse().unwrap(),
            server_name: None,
            ca: None,
            http2: false,
            path: Some("/healthz".into()),
            host: "127.0.0.1:9".into(),
            status: (200, 399),
            interval: Duration::from_millis(interval_ms),
            timeout: Duration::from_millis(timeout_ms),
        }
    }

    fn endpoint(backend: &str, unhealthy: u32) -> Arc<EndpointState> {
        Arc::new(EndpointState::new(
            backend,
            "127.0.0.1:9",
            health(Some(active(unhealthy, 1)), None, 100),
            Box::new(SplitMix::new()),
        ))
    }

    fn wait_until(mut done: impl FnMut() -> bool) -> bool {
        let deadline = Instant::now() + Duration::from_secs(10);
        while !done() {
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        true
    }

    /// Runs its closure when dropped (a probe future being cancelled).
    struct OnDrop<F: FnMut()>(F);

    impl<F: FnMut()> Drop for OnDrop<F> {
        fn drop(&mut self) {
            (self.0)()
        }
    }

    /// Counts probe results per (backend, result).
    #[derive(Default)]
    struct Recorder(Mutex<HashMap<(String, &'static str), usize>>);

    impl Recorder {
        fn count(&self, backend: &str, result: &str) -> usize {
            self.0
                .lock()
                .unwrap()
                .iter()
                .filter(|((b, r), _)| b == backend && *r == result)
                .map(|(_, n)| *n)
                .sum()
        }

        fn total(&self, result: &str) -> usize {
            self.0
                .lock()
                .unwrap()
                .iter()
                .filter(|((_, r), _)| *r == result)
                .map(|(_, n)| *n)
                .sum()
        }
    }

    impl Telemetry for Recorder {
        fn upstream_probe(&self, backend: &str, result: &'static str, _duration: Option<Duration>) {
            *self
                .0
                .lock()
                .unwrap()
                .entry((backend.to_string(), result))
                .or_default() += 1;
        }
    }

    /// Never answers. Counts the probes running now, the most at once, and
    /// the probes started per backend.
    #[derive(Default)]
    struct Hanging {
        now: AtomicUsize,
        most: AtomicUsize,
        started: Mutex<HashMap<String, usize>>,
    }

    #[async_trait]
    impl Prober for Hanging {
        async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause> {
            *self
                .started
                .lock()
                .unwrap()
                .entry(target.backend.clone())
                .or_default() += 1;
            let running = self.now.fetch_add(1, Ordering::SeqCst) + 1;
            self.most.fetch_max(running, Ordering::SeqCst);
            let _leave = OnDrop(|| {
                self.now.fetch_sub(1, Ordering::SeqCst);
            });
            std::future::pending::<()>().await;
            Ok(())
        }
    }

    /// Answers at once with whatever the test set.
    struct Answer(Mutex<Result<(), Cause>>);

    #[async_trait]
    impl Prober for Answer {
        async fn probe(&self, _target: &ProbeTarget) -> Result<(), Cause> {
            *self.0.lock().unwrap()
        }
    }

    /// Hangs until cancelled and says so.
    #[derive(Default)]
    struct HangUntilDropped {
        started: AtomicBool,
        aborted: AtomicBool,
    }

    #[async_trait]
    impl Prober for HangUntilDropped {
        async fn probe(&self, _target: &ProbeTarget) -> Result<(), Cause> {
            self.started.store(true, Ordering::SeqCst);
            let _aborted = OnDrop(|| self.aborted.store(true, Ordering::SeqCst));
            std::future::pending::<()>().await;
            Ok(())
        }
    }

    #[test]
    fn at_most_64_probes_run_at_once_and_starved_rounds_are_skipped_not_failed() {
        let prober = Arc::new(Hanging::default());
        let recorder = Arc::new(Recorder::default());
        let probes = HealthProbes::start_with(prober.clone(), recorder.clone()).unwrap();
        // 200 hanging endpoints with interval = timeout: demand is about
        // 100 probe slots, so rounds are starved.
        let endpoints: Vec<_> = (0..200).map(|i| endpoint(&format!("b{i}"), 10)).collect();
        probes.add(
            endpoints
                .iter()
                .map(|e| (Arc::downgrade(e), target(e.backend(), 300, 300)))
                .collect(),
        );
        assert!(wait_until(|| recorder.total("skipped") > 0
            && recorder.total("failure") >= 2 * MAX_PROBES_IN_FLIGHT));
        // Stop the scheduler first, so the counts below no longer move.
        drop(probes);
        assert_eq!(prober.most.load(Ordering::SeqCst), MAX_PROBES_IN_FLIGHT);
        assert_eq!(recorder.total("success"), 0);
        let started = prober.started.lock().unwrap().clone();
        for e in &endpoints {
            let ran = started.get(e.backend()).copied().unwrap_or(0);
            let failed = recorder.count(e.backend(), "failure");
            // Every failure is a probe that ran and timed out; a starved
            // round is `skipped` and never a failure. At most one probe per
            // endpoint was cut short by the shutdown.
            assert!(failed <= ran && ran - failed <= 1, "{}: ran {ran}, failed {failed}", e.backend());
        }
    }

    #[test]
    fn one_task_per_endpoint_state_ending_within_a_second_of_its_drop() {
        let probes = HealthProbes::start_with(
            Arc::new(Answer(Mutex::new(Ok(())))),
            Arc::new(NoTelemetry),
        )
        .unwrap();
        let e = endpoint("api", 1);
        let t = target("api", 100, 50);
        probes.add(vec![(Arc::downgrade(&e), t.clone()), (Arc::downgrade(&e), t.clone())]);
        probes.add(vec![(Arc::downgrade(&e), t)]);
        assert!(wait_until(|| probes.live() == 1));
        std::thread::sleep(Duration::from_millis(300));
        assert_eq!(probes.live(), 1, "a state carried by several generations has one task");
        let dropped = Instant::now();
        drop(e);
        assert!(wait_until(|| probes.live() == 0));
        assert!(dropped.elapsed() < Duration::from_secs(1));
    }

    #[test]
    fn dropping_the_endpoint_state_aborts_its_probe_in_flight() {
        let prober = Arc::new(HangUntilDropped::default());
        let probes = HealthProbes::start_with(prober.clone(), Arc::new(NoTelemetry)).unwrap();
        let e = endpoint("api", 1);
        probes.add(vec![(Arc::downgrade(&e), target("api", 100, 60_000))]);
        assert!(wait_until(|| prober.started.load(Ordering::SeqCst)));
        let dropped = Instant::now();
        drop(e);
        assert!(wait_until(|| prober.aborted.load(Ordering::SeqCst)));
        assert!(dropped.elapsed() < Duration::from_secs(1));
        assert!(wait_until(|| probes.live() == 0));
    }

    #[test]
    fn probe_results_drive_the_endpoint_state() {
        let answer = Arc::new(Answer(Mutex::new(Err(Cause::Status))));
        let probes = HealthProbes::start_with(answer.clone(), Arc::new(NoTelemetry)).unwrap();
        let e = endpoint("api", 1);
        probes.add(vec![(Arc::downgrade(&e), target("api", 100, 50))]);
        assert!(wait_until(|| e.admission(Instant::now()) == Admission::Excluded));
        *answer.0.lock().unwrap() = Ok(());
        assert!(wait_until(|| e.admission(Instant::now()) == Admission::Usable));
        drop(probes);
    }

    #[test]
    fn the_thread_stops_when_the_registry_is_dropped() {
        let probes = HealthProbes::start_with(
            Arc::new(Answer(Mutex::new(Ok(())))),
            Arc::new(NoTelemetry),
        )
        .unwrap();
        let e = endpoint("api", 1);
        probes.add(vec![(Arc::downgrade(&e), target("api", 100, 50))]);
        assert!(wait_until(|| probes.live() == 1));
        let started = Instant::now();
        drop(probes);
        assert!(started.elapsed() < Duration::from_secs(3));
    }
}
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-runtime health::registry`
Expected: compile errors: `cannot find type ProbeTarget`, `HealthProbes`, `Prober`, macro `async_trait` not found.

- [ ] **Step 4: Implement the scheduler**

Put this above the test module in `crates/gateway-runtime/src/health/registry.rs`:

```rust
//! The probe scheduler (spec §3). One process-wide `upstream-health` thread
//! runs a current-thread tokio runtime, never a Pingora worker. Each
//! endpoint with `active` health has one task, which holds its state by
//! `Weak` plus the state's cancel receiver: when the last generation holding
//! the state is dropped, the task ends at once, aborting a probe in flight
//! (dropping the probe future closes its connection). At most
//! `MAX_PROBES_IN_FLIGHT` probes run at once; `timeout_ms` starts once a
//! permit is held, and a task that waits a whole interval for one skips that
//! round without changing health.

use std::future::Future;
use std::net::SocketAddr;
use std::pin::Pin;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Weak};
use std::task::Poll;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use async_trait::async_trait;
use serde_json::json;
use tokio::sync::{Semaphore, mpsc, oneshot};

use super::state::{EndpointState, Jitter, SplitMix};
use super::{Cause, report};
use crate::events::{Level, Telemetry, emit};
use crate::generation::guarded;
use crate::tls::CaBundle;

/// Name of the probe thread.
pub const HEALTH_THREAD: &str = "upstream-health";
/// Probes in flight at once, process-wide.
pub const MAX_PROBES_IN_FLIGHT: usize = 64;

/// What one endpoint's probe task needs, copied out of its generation.
#[derive(Clone)]
pub struct ProbeTarget {
    pub backend: String,
    /// Resolved at prepare, as for requests: no DNS on the probe path.
    pub address: SocketAddr,
    /// SNI and verified name; `Some` exactly on a TLS backend.
    pub server_name: Option<String>,
    /// The backend's `ca_file` bundle; `None` means the system trust store.
    pub ca: Option<CaBundle>,
    /// `HTTP2` backend: h2 over TLS, prior-knowledge h2c in plaintext.
    pub http2: bool,
    /// `Some`: HTTP `GET path`; `None`: TCP (and TLS) connect probe.
    pub path: Option<String>,
    /// `Host` of the HTTP probe (spec §4.4).
    pub host: String,
    /// Inclusive `expected_status` range.
    pub status: (u16, u16),
    pub interval: Duration,
    pub timeout: Duration,
}

/// Runs one probe. The scheduler bounds it by `target.timeout` and drops it
/// when it overruns or the endpoint goes away.
#[async_trait]
pub trait Prober: Send + Sync + 'static {
    async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause>;
}

type Registration = (Weak<EndpointState>, ProbeTarget);

/// The process-wide probe scheduler. Dropping it closes the channel, which
/// ends the thread and every task, and joins the thread.
pub struct HealthProbes {
    sender: Option<mpsc::UnboundedSender<Registration>>,
    running: Arc<AtomicUsize>,
    thread: Option<JoinHandle<()>>,
}

impl HealthProbes {
    /// Starts the thread with `prober`. Fails if the thread or its runtime
    /// cannot be built (`serve` exits 3 `HEALTH_UNAVAILABLE`).
    pub fn start_with(
        prober: Arc<dyn Prober>,
        telemetry: Arc<dyn Telemetry>,
    ) -> std::io::Result<Arc<Self>> {
        // Unbounded so `add` never blocks: a reload thread or a SIGHUP reload
        // inside `block_on` may call it. Volume is one entry per endpoint.
        let (sender, mut receiver) = mpsc::unbounded_channel::<Registration>();
        let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel::<Result<(), String>>(1);
        let running: Arc<AtomicUsize> = Arc::default();
        let counter = Arc::clone(&running);
        let thread = std::thread::Builder::new()
            .name(HEALTH_THREAD.into())
            .spawn(move || {
                let runtime = match tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                {
                    Ok(runtime) => runtime,
                    Err(error) => {
                        let _ = ready_tx.send(Err(error.to_string()));
                        return;
                    }
                };
                let _ = ready_tx.send(Ok(()));
                runtime.block_on(async move {
                    let permits = Arc::new(Semaphore::new(MAX_PROBES_IN_FLIGHT));
                    while let Some((endpoint, target)) = receiver.recv().await {
                        // Claiming the cancel receiver gives a state carried
                        // into several generations exactly one task.
                        let Some(cancel) = endpoint
                            .upgrade()
                            .and_then(|state| state.take_probe_cancel())
                        else {
                            continue;
                        };
                        tokio::spawn(probe_loop(
                            endpoint,
                            target,
                            cancel,
                            Arc::clone(&prober),
                            Arc::clone(&permits),
                            Arc::clone(&telemetry),
                            Running::new(&counter),
                        ));
                    }
                });
            })?;
        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(error)) => {
                let _ = thread.join();
                return Err(std::io::Error::other(format!(
                    "build upstream health runtime: {error}"
                )));
            }
            Err(_) => {
                let _ = thread.join();
                return Err(std::io::Error::other(
                    "upstream health thread ended at startup",
                ));
            }
        }
        Ok(Arc::new(Self {
            sender: Some(sender),
            running,
            thread: Some(thread),
        }))
    }

    /// Starts probing every endpoint whose state has no task yet. Never
    /// blocks. Called only once a generation is published (spec §6).
    pub fn add(&self, endpoints: Vec<(Weak<EndpointState>, ProbeTarget)>) {
        let Some(sender) = &self.sender else { return };
        for registration in endpoints {
            if let Err(rejected) = sender.send(registration) {
                emit(
                    Level::Error,
                    "upstream_health_unavailable",
                    json!({ "backend": rejected.0.1.backend }),
                );
            }
        }
    }

    /// Number of running probe tasks.
    pub fn live(&self) -> usize {
        self.running.load(Ordering::SeqCst)
    }
}

impl Drop for HealthProbes {
    fn drop(&mut self) {
        self.sender = None;
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

/// Counts a running task until it ends (return, panic or abort).
struct Running(Arc<AtomicUsize>);

impl Running {
    fn new(counter: &Arc<AtomicUsize>) -> Self {
        counter.fetch_add(1, Ordering::SeqCst);
        Self(Arc::clone(counter))
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::SeqCst);
    }
}

/// Runs `work` unless `cancel` resolves first (its sender lives in the
/// endpoint state and is dropped with it). `None` when cancelled; `work` is
/// dropped either way before this returns.
async fn until_cancelled<F: Future>(
    cancel: &mut oneshot::Receiver<()>,
    work: F,
) -> Option<F::Output> {
    let mut work = std::pin::pin!(work);
    std::future::poll_fn(|cx| {
        if let Poll::Ready(output) = work.as_mut().poll(cx) {
            return Poll::Ready(Some(output));
        }
        match Pin::new(&mut *cancel).poll(cx) {
            Poll::Ready(_) => Poll::Ready(None),
            Poll::Pending => Poll::Pending,
        }
    })
    .await
}

/// One endpoint's probe task (spec §3): first probe at `U[0, interval)`,
/// then `interval × U[0.9, 1.1]` after each probe finished.
async fn probe_loop(
    endpoint: Weak<EndpointState>,
    target: ProbeTarget,
    mut cancel: oneshot::Receiver<()>,
    prober: Arc<dyn Prober>,
    permits: Arc<Semaphore>,
    telemetry: Arc<dyn Telemetry>,
    _running: Running,
) {
    let mut jitter = SplitMix::new();
    let first = target.interval.mul_f64(jitter.unit());
    if until_cancelled(&mut cancel, tokio::time::sleep(first)).await.is_none() {
        return;
    }
    loop {
        let acquire = tokio::time::timeout(target.interval, Arc::clone(&permits).acquire_owned());
        let permit = match until_cancelled(&mut cancel, acquire).await {
            None | Some(Ok(Err(_))) => return,
            Some(Ok(Ok(permit))) => permit,
            Some(Err(_)) => {
                // No permit within one interval: skip the round. The wait
                // was the round's interval, so ask again at once.
                guarded("upstream_probe", || {
                    telemetry.upstream_probe(&target.backend, "skipped", None)
                });
                continue;
            }
        };
        let started = Instant::now();
        let probe = tokio::time::timeout(target.timeout, prober.probe(&target));
        let Some(outcome) = until_cancelled(&mut cancel, probe).await else {
            return;
        };
        drop(permit);
        let (result, duration) = match outcome {
            Ok(result) => (result, started.elapsed()),
            // A timed-out probe is observed at its timeout (spec §7).
            Err(_) => (Err(Cause::Timeout), target.timeout),
        };
        let label = if result.is_ok() { "success" } else { "failure" };
        guarded("upstream_probe", || {
            telemetry.upstream_probe(&target.backend, label, Some(duration))
        });
        let Some(state) = endpoint.upgrade() else {
            return;
        };
        if let Some(transition) = state.record_probe(result, Instant::now()) {
            report(&*telemetry, &state, &transition);
        }
        // Never keep the state alive across a sleep.
        drop(state);
        let pause = target.interval.mul_f64(0.9 + 0.2 * jitter.unit());
        if until_cancelled(&mut cancel, tokio::time::sleep(pause)).await.is_none() {
            return;
        }
    }
}
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-runtime health::registry`
Expected: `test result: ok. 5 passed`:
- `at_most_64_probes_run_at_once_and_starved_rounds_are_skipped_not_failed`;
- `one_task_per_endpoint_state_ending_within_a_second_of_its_drop`;
- `dropping_the_endpoint_state_aborts_its_probe_in_flight`;
- `probe_results_drive_the_endpoint_state`;
- `the_thread_stops_when_the_registry_is_dropped`.

The first takes a few seconds. Run it three times to check it is stable: `for i in 1 2 3; do cargo test --locked -p gateway-runtime health::registry -- --test-threads=1 || break; done`.

- [ ] **Step 6: Mutation check**

Temporarily change `Semaphore::new(MAX_PROBES_IN_FLIGHT)` to `Semaphore::new(MAX_PROBES_IN_FLIGHT + 1)` and run `cargo test --locked -p gateway-runtime health::registry::tests::at_most_64`. Expected: FAIL with `left: 65, right: 64`. Then temporarily make the skip branch record `"failure"` instead of `"skipped"`. Expected: FAIL with `ran N, failed M` (M > N). Revert both changes.

- [ ] **Step 7: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings`
Expected: no warnings.

```bash
git add crates/gateway-runtime/src/health/registry.rs crates/gateway-runtime/src/health/mod.rs \
  crates/gateway-runtime/src/events.rs crates/gateway-runtime/src/lib.rs
git commit -m "Run active health probes on one upstream-health thread

One task per endpoint state holding it weakly, at most 64 probes in
flight, jittered intervals, starved rounds counted as skipped; a task
ends and aborts its probe as soon as its state is dropped.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: The Pingora prober (TCP/TLS connect, HTTP/1.1 with an 8 KiB head cap, HTTP/2)

**Files:**
- Create: `crates/gateway-runtime/src/health/probe.rs`
- Modify: `crates/gateway-runtime/src/health/mod.rs` (module, export)
- Modify: `crates/gateway-runtime/src/health/registry.rs` (`HealthProbes::start`)
- Modify: `crates/gateway-runtime/Cargo.toml` (tokio `io-util` for the normal dependency)
- Modify: `crates/gateway-runtime/src/lib.rs` (exports)

**Interfaces:**
- Consumes: Task 5's `ProbeTarget`, `Prober`, `HealthProbes::start_with`; `Cause`.
- Produces:
  - `pub struct PingoraProber` with `PingoraProber::new()` and `Default`, implementing `Prober`.
  - `pub const MAX_PROBE_HEAD_BYTES: usize = 8192`.
  - `HealthProbes::start(telemetry: Arc<dyn Telemetry>) -> std::io::Result<Arc<HealthProbes>>` (with a `PingoraProber`).

- [ ] **Step 1: Enable tokio's `io-util` for the runtime crate**

In `crates/gateway-runtime/Cargo.toml`, replace the `tokio.workspace = true` line under `[dependencies]` with:

```toml
tokio = { workspace = true, features = ["io-util"] }
```

Run: `cargo metadata --locked --format-version 1 > /dev/null && git diff --stat Cargo.lock`
Expected: succeeds, and `Cargo.lock` is unchanged (no diff): `io-util` needs only `bytes`, which is already locked.

- [ ] **Step 2: Write the failing prober tests**

Create `crates/gateway-runtime/src/health/probe.rs` with only the tests:

```rust
#[cfg(test)]
mod tests {
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpListener};
    use std::time::Duration;

    use super::*;

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
    }

    fn target(address: SocketAddr, path: Option<&str>, status: (u16, u16)) -> ProbeTarget {
        ProbeTarget {
            backend: "api".into(),
            address,
            server_name: None,
            ca: None,
            http2: false,
            path: path.map(str::to_string),
            host: "api.internal".into(),
            status,
            interval: Duration::from_secs(1),
            timeout: Duration::from_secs(2),
        }
    }

    fn probe(target: ProbeTarget) -> Result<(), Cause> {
        runtime().block_on(async move { PingoraProber::new().probe(&target).await })
    }

    /// Accepts one connection, reads a request head, answers `reply`, then
    /// checks that the client closes the connection. Returns the request.
    fn serve_once(reply: &'static [u8]) -> (SocketAddr, std::thread::JoinHandle<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            conn.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            while !seen.windows(4).any(|w| w == b"\r\n\r\n") {
                let n = conn.read(&mut buf).unwrap();
                assert!(n > 0, "the probe closed before sending its request");
                seen.extend_from_slice(&buf[..n]);
            }
            conn.write_all(reply).unwrap();
            match conn.read(&mut buf) {
                Ok(0) | Err(_) => {}
                Ok(n) => panic!("unexpected {n} more bytes from the probe"),
            }
            String::from_utf8(seen).unwrap()
        });
        (address, server)
    }

    #[test]
    fn status_lines_are_parsed_strictly() {
        assert_eq!(parse_status_line(b"HTTP/1.1 204 No Content"), Some(204));
        assert_eq!(parse_status_line(b"HTTP/1.0 503"), Some(503));
        for bad in [
            &b"HTTP/2 200 OK"[..],
            b"HTTP/1.1 20 OK",
            b"HTTP/1.1 2000 OK",
            b"HTTP/1.1 600 Nope",
            b"HTTP/1.1 099 Nope",
            b"ICY 200 OK",
            b"",
            b"HTTP/1.1 abc",
        ] {
            assert_eq!(parse_status_line(bad), None, "{:?}", String::from_utf8_lossy(bad));
        }
    }

    #[test]
    fn a_response_head_is_read_up_to_8_kib() {
        runtime().block_on(async {
            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server.write_all(b"HTTP/1.1 200 OK\r\nx: y\r\n").await.unwrap();
            server.write_all(b"\r\nbody never read").await.unwrap();
            assert_eq!(read_status(&mut client).await, Ok(200));

            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            let mut exact = b"HTTP/1.1 200 OK\r\n".to_vec();
            exact.resize(MAX_PROBE_HEAD_BYTES - 4, b'a');
            exact.extend_from_slice(b"\r\n\r\n");
            server.write_all(&exact).await.unwrap();
            assert_eq!(read_status(&mut client).await, Ok(200), "exactly 8 KiB is fine");

            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            let mut big = b"HTTP/1.1 200 OK\r\n".to_vec();
            big.resize(MAX_PROBE_HEAD_BYTES + 10, b'a');
            server.write_all(&big).await.unwrap();
            assert_eq!(read_status(&mut client).await, Err(Cause::Status));

            let (mut client, server) = tokio::io::duplex(1024);
            drop(server);
            assert_eq!(read_status(&mut client).await, Err(Cause::Connect));
        });
    }

    #[test]
    fn an_http1_probe_sends_get_with_host_and_user_agent_and_checks_the_status() {
        let reply: &'static [u8] = b"HTTP/1.1 503 Service Unavailable\r\ncontent-length: 0\r\n\r\n";
        let (address, server) = serve_once(reply);
        assert_eq!(
            probe(target(address, Some("/healthz?full=1"), (200, 399))),
            Err(Cause::Status)
        );
        let request = server.join().unwrap();
        assert!(request.starts_with("GET /healthz?full=1 HTTP/1.1\r\n"), "{request}");
        assert!(request.contains("\r\nHost: api.internal\r\n"), "{request}");
        assert!(
            request.contains(&format!(
                "\r\nUser-Agent: zaaf-gracia-health/{}\r\n",
                env!("CARGO_PKG_VERSION")
            )),
            "{request}"
        );
        assert!(request.contains("\r\nConnection: close\r\n"), "{request}");

        let (address, server) = serve_once(reply);
        assert_eq!(probe(target(address, Some("/healthz"), (500, 599))), Ok(()));
        server.join().unwrap();
    }

    #[test]
    fn a_tcp_probe_succeeds_on_connect_and_fails_on_refusal() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let open = listener.local_addr().unwrap();
        assert_eq!(probe(target(open, None, (200, 399))), Ok(()));
        drop(listener);
        assert_eq!(probe(target(open, None, (200, 399))), Err(Cause::Connect));
    }
}
```

In `crates/gateway-runtime/src/health/mod.rs`, add `mod probe;` after `mod registry;`.

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-runtime health::probe`
Expected: compile errors: `cannot find type PingoraProber`, `cannot find function parse_status_line` / `read_status`, `MAX_PROBE_HEAD_BYTES` not found.

- [ ] **Step 4: Implement the prober**

Put this above the test module in `crates/gateway-runtime/src/health/probe.rs`:

```rust
//! The real prober (spec §3): one fresh connection per probe through
//! Pingora's connectors, never the proxy's upstream pool, never DNS.
//! - TCP probe: connect, plus a verified TLS handshake on a TLS backend.
//! - HTTP/1.1 probe: the request is written and the head read on the raw
//!   stream, so the 8 KiB head cap holds (Pingora's HTTP/1 client accepts
//!   1 MiB); `Connection: close`, body never read.
//! - HTTP/2 probe: Pingora's h2 client (ALPN h2 over TLS, prior-knowledge
//!   h2c in plaintext); the head is bounded by h2's header-list limit.
//!
//! Certificate and hostname verification are always on: a non-empty SNI
//! turns them on, and `ca` sets the trust roots for this connect.

use async_trait::async_trait;
use pingora::connectors::TransportConnector;
use pingora::connectors::http::Connector;
use pingora::http::RequestHeader;
use pingora::protocols::ALPN;
use pingora::upstreams::peer::HttpPeer;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};

use super::Cause;
use super::registry::{ProbeTarget, Prober};

/// Most response-head bytes an HTTP/1.1 probe reads.
pub const MAX_PROBE_HEAD_BYTES: usize = 8 * 1024;
const USER_AGENT: &str = concat!("zaaf-gracia-health/", env!("CARGO_PKG_VERSION"));

/// Probes over Pingora's connectors, owned by the `upstream-health` thread.
pub struct PingoraProber {
    transport: TransportConnector,
    http: Connector,
}

impl PingoraProber {
    pub fn new() -> Self {
        Self {
            transport: TransportConnector::new(None),
            http: Connector::new(None),
        }
    }

    async fn http1(&self, peer: &HttpPeer, target: &ProbeTarget, path: &str) -> Result<(), Cause> {
        let mut stream = self.transport.new_stream(peer).await.map_err(|e| connect_cause(&e))?;
        let request = format!(
            "GET {path} HTTP/1.1\r\nHost: {}\r\nUser-Agent: {USER_AGENT}\r\nConnection: close\r\n\r\n",
            target.host
        );
        stream.write_all(request.as_bytes()).await.map_err(|_| Cause::Connect)?;
        stream.flush().await.map_err(|_| Cause::Connect)?;
        let status = read_status(&mut stream).await?;
        in_range(status, target.status)
    }

    async fn http2(&self, peer: &HttpPeer, target: &ProbeTarget, path: &str) -> Result<(), Cause> {
        let (mut session, _) = self
            .http
            .get_http_session(peer)
            .await
            .map_err(|e| connect_cause(&e))?;
        let mut request =
            RequestHeader::build("GET", path.as_bytes(), None).map_err(|_| Cause::Status)?;
        // h2: the `Host` header becomes `:authority`.
        request
            .insert_header("host", target.host.as_str())
            .map_err(|_| Cause::Status)?;
        request
            .insert_header("user-agent", USER_AGENT)
            .map_err(|_| Cause::Status)?;
        session
            .write_request_header(Box::new(request))
            .await
            .map_err(|_| Cause::Connect)?;
        session.finish_request_body().await.map_err(|_| Cause::Connect)?;
        session.read_response_header().await.map_err(|_| Cause::Connect)?;
        let status = session
            .response_header()
            .map(|r| r.status.as_u16())
            .ok_or(Cause::Status)?;
        in_range(status, target.status)
    }
}

impl Default for PingoraProber {
    fn default() -> Self {
        Self::new()
    }
}

#[async_trait]
impl Prober for PingoraProber {
    async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause> {
        let peer = peer(target);
        match (&target.path, target.http2) {
            (None, _) => self
                .transport
                .new_stream(&peer)
                .await
                .map(drop)
                .map_err(|e| connect_cause(&e)),
            (Some(path), false) => self.http1(&peer, target, path).await,
            (Some(path), true) => self.http2(&peer, target, path).await,
        }
    }
}

fn peer(target: &ProbeTarget) -> HttpPeer {
    let sni = target.server_name.clone().unwrap_or_default();
    let mut peer = HttpPeer::new(target.address, target.server_name.is_some(), sni);
    // Connect and TLS time out as `timeout` (cause `timeout` either way).
    // No read or write timeout: the scheduler's `timeout_ms` bounds the
    // whole probe, so a hanging head is `timeout`, never a read error.
    peer.options.connection_timeout = Some(target.timeout);
    peer.options.total_connection_timeout = Some(target.timeout);
    peer.options.ca = target.ca.clone();
    peer.options.alpn = if target.http2 { ALPN::H2 } else { ALPN::H1 };
    peer
}

/// The probe `cause` of a failure to get a connection.
fn connect_cause(error: &pingora::Error) -> Cause {
    use pingora::ErrorType::*;
    match error.etype() {
        TLSHandshakeFailure | InvalidCert | HandshakeError | TLSWantX509Lookup => Cause::Tls,
        TLSHandshakeTimedout | ConnectTimedout => Cause::Timeout,
        _ => Cause::Connect,
    }
}

fn in_range(status: u16, (min, max): (u16, u16)) -> Result<(), Cause> {
    if (min..=max).contains(&status) {
        Ok(())
    } else {
        Err(Cause::Status)
    }
}

/// Reads an HTTP/1.x response head of at most `MAX_PROBE_HEAD_BYTES` and
/// returns its status. A head that does not end within the cap, or a bad
/// status line, is `Status`; a connection that ends first is `Connect`.
async fn read_status<R: AsyncRead + Unpin>(reader: &mut R) -> Result<u16, Cause> {
    let mut head = Vec::with_capacity(1024);
    let mut buf = [0u8; 1024];
    loop {
        if let Some(end) = head.windows(4).position(|w| w == b"\r\n\r\n") {
            return parse_status_line(&head[..end]).ok_or(Cause::Status);
        }
        if head.len() >= MAX_PROBE_HEAD_BYTES {
            return Err(Cause::Status);
        }
        let room = (MAX_PROBE_HEAD_BYTES - head.len()).min(buf.len());
        let read = reader.read(&mut buf[..room]).await.map_err(|_| Cause::Connect)?;
        if read == 0 {
            return Err(Cause::Connect);
        }
        head.extend_from_slice(&buf[..read]);
    }
}

/// `HTTP/1.x SSS ...` to `SSS` (100 to 599).
fn parse_status_line(head: &[u8]) -> Option<u16> {
    let line = head.split(|&b| b == b'\r').next()?;
    let line = std::str::from_utf8(line).ok()?;
    let mut parts = line.splitn(3, ' ');
    let version = parts.next()?;
    if version != "HTTP/1.1" && version != "HTTP/1.0" {
        return None;
    }
    let code = parts.next()?;
    if code.len() != 3 {
        return None;
    }
    code.parse::<u16>().ok().filter(|c| (100..=599).contains(c))
}
```

In `crates/gateway-runtime/src/health/mod.rs`, add `pub use probe::{MAX_PROBE_HEAD_BYTES, PingoraProber};`.

In `crates/gateway-runtime/src/health/registry.rs`, add to `impl HealthProbes`, before `start_with`:

```rust
    /// Starts the `upstream-health` thread with the Pingora prober.
    pub fn start(telemetry: Arc<dyn Telemetry>) -> std::io::Result<Arc<Self>> {
        Self::start_with(Arc::new(super::probe::PingoraProber::new()), telemetry)
    }
```

Extend the `health` export in `crates/gateway-runtime/src/lib.rs` with `MAX_PROBE_HEAD_BYTES, PingoraProber`.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-runtime health::probe`
Expected: `test result: ok. 4 passed`:
- `status_lines_are_parsed_strictly`;
- `a_response_head_is_read_up_to_8_kib`;
- `an_http1_probe_sends_get_with_host_and_user_agent_and_checks_the_status`, where the server thread's final read sees the probe close its connection;
- `a_tcp_probe_succeeds_on_connect_and_fails_on_refusal`.

TLS verification, `cause: "tls"` and HTTP/2 (h2c) are proved end to end in Task 11 against real TLS and h2c upstreams.

- [ ] **Step 6: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked -p gateway-runtime`
Expected: clean, all green; `git diff Cargo.lock` is empty.

```bash
git add crates/gateway-runtime/src/health/probe.rs crates/gateway-runtime/src/health/mod.rs \
  crates/gateway-runtime/src/health/registry.rs crates/gateway-runtime/Cargo.toml \
  crates/gateway-runtime/src/lib.rs
git commit -m "Probe upstream endpoints over Pingora connectors

TCP and TLS connect probes, HTTP/1.1 GET with Connection: close and an
8 KiB response-head cap on the raw stream, and HTTP/2 through Pingora's
h2 client; a fresh connection per probe with verification always on.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Request path: 503 `no_healthy_upstream`, passive outcomes, the stale signal stays neutral

**Files:**
- Modify: `crates/gateway-runtime/src/health/mod.rs` (`NO_HEALTHY_UPSTREAM`)
- Modify: `crates/gateway-runtime/src/proxy.rs` (`RequestCtx`, `upstream_peer`, `upstream_response_filter`, `error_while_proxy`, `fail_to_proxy`, `classify`, new helpers, tests)
- Modify: `crates/gateway-runtime/src/lib.rs` (export `NO_HEALTHY_UPSTREAM`)

**Interfaces:**
- Consumes: Task 4's `Snapshot::pick -> Result<Upstream, NoHealthyUpstream>` and `Upstream::ticket`; Task 3's `HealthTicket::record`; Task 5's `health::report`; `Cause`, `PassiveOutcome`.
- Produces:
  - `pub const NO_HEALTHY_UPSTREAM: &str = "no_healthy_upstream"` (in `crate::health`, re-exported).
  - `classify` maps `ErrorType::Custom(NO_HEALTHY_UPSTREAM)` to `(503, "no_healthy_upstream")`.
  - Private helpers in `proxy.rs`: `fn stale_signal(&RetryFacts) -> bool`, `fn head_outcome(u16) -> PassiveOutcome`, `fn failure_outcome(&str, bool) -> Option<PassiveOutcome>`.

- [ ] **Step 1: Write the failing tests**

In the `tests` module of `crates/gateway-runtime/src/proxy.rs`, extend the `use super::{...}` list with `failure_outcome, head_outcome, stale_signal` and add `use crate::health::{Cause, PassiveOutcome};`. Append:

```rust
    #[test]
    fn no_healthy_upstream_is_503() {
        let e = Error::explain(
            ErrorType::Custom(crate::health::NO_HEALTHY_UPSTREAM),
            "none",
        );
        assert_eq!(classify(&e), (503, "no_healthy_upstream"));
    }

    #[test]
    fn a_response_head_is_a_passive_success_below_500() {
        for status in [100, 101, 200, 304, 404, 499] {
            assert_eq!(head_outcome(status), PassiveOutcome::Success, "{status}");
        }
        for status in [500, 503, 599] {
            assert_eq!(
                head_outcome(status),
                PassiveOutcome::Failure(Cause::Status5xx),
                "{status}"
            );
        }
    }

    #[test]
    fn final_failures_map_to_passive_outcomes() {
        assert_eq!(
            failure_outcome("upstream_unavailable", false),
            Some(PassiveOutcome::Failure(Cause::Connect))
        );
        assert_eq!(
            failure_outcome("upstream_tls", false),
            Some(PassiveOutcome::Failure(Cause::Tls))
        );
        assert_eq!(
            failure_outcome("upstream_timeout", false),
            Some(PassiveOutcome::Failure(Cause::Timeout))
        );
        for neutral in [
            "deadline_exceeded",
            "upstream_invalid",
            "client_closed",
            "generation_drained",
            "body_too_large",
            "internal_error",
            "no_healthy_upstream",
        ] {
            assert_eq!(failure_outcome(neutral, false), None, "{neutral}");
        }
        for code in ["upstream_unavailable", "upstream_tls", "upstream_timeout"] {
            assert_eq!(failure_outcome(code, true), None, "a stale try is neutral: {code}");
        }
    }

    #[test]
    fn the_stale_signal_does_not_depend_on_whether_the_request_is_retried() {
        assert!(stale_signal(&stale_get()));
        // A POST on a stale pooled connection is not retried (ADR-019) and
        // answered 502, but it says nothing about the endpoint either.
        assert!(stale_signal(&RetryFacts {
            replayable: false,
            body_bytes_read: 12,
            ..stale_get()
        }));
        assert!(!stale_signal(&RetryFacts {
            client_reused: false,
            ..stale_get()
        }));
        assert!(!stale_signal(&RetryFacts {
            reused_only: false,
            ..stale_get()
        }));
        assert!(!stale_signal(&RetryFacts {
            no_head_bytes: false,
            ..stale_get()
        }));
    }
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-runtime --lib proxy::tests`
Expected: compile errors: `cannot find function head_outcome`, `failure_outcome`, `stale_signal`, `NO_HEALTHY_UPSTREAM`.

- [ ] **Step 3: Add the constant**

In `crates/gateway-runtime/src/health/mod.rs`, after the imports:

```rust
/// Gateway error code when no backend of the route has a usable endpoint
/// (503, decided before any upstream I/O, never retried).
pub const NO_HEALTHY_UPSTREAM: &str = "no_healthy_upstream";
```

Add `NO_HEALTHY_UPSTREAM` to the `health` export in `crates/gateway-runtime/src/lib.rs`.

- [ ] **Step 4: Wire the ticket, the 503 and the outcomes into the proxy**

In `crates/gateway-runtime/src/proxy.rs`, add the import:

```rust
use crate::health::{self, Cause, HealthTicket, NO_HEALTHY_UPSTREAM, PassiveOutcome};
```

Add two fields to `RequestCtx`, after `retry_peer`:

```rust
    /// Passive-health bookkeeping of the chosen endpoint (E3). Taken when
    /// the final outcome is recorded; dropped otherwise, which returns a
    /// half-open unit. Kept across the stale-connection retry, which reuses
    /// the same endpoint.
    health: Option<HealthTicket>,
    /// The current try ended with the ADR-019 stale-connection signal
    /// (`stale_signal`): neutral for passive health.
    stale_try: bool,
```

and initialise them in `RequestCtx::new`, after `retry_peer: None,`:

```rust
            health: None,
            stale_try: false,
```

Replace the start of `upstream_peer` up to and including the `let upstream = ...` line (the temporary `map_err` from Task 4) with:

```rust
        let snapshot = Arc::clone(&ctx.snapshot);
        let timeouts = snapshot.config().native.spec.timeouts;
        // A new try; `error_while_proxy` says whether it ends with the
        // stale-connection signal.
        ctx.stale_try = false;
        // The stale-connection retry: same endpoint, no new pick, timeouts
        // capped again to what is left of the total deadline. The timings
        // keep the first try's start, so `upstream_ms` covers both tries.
        // `ctx.health` stays: the retry's outcome is the one recorded.
        if let Some(mut peer) = ctx.retry_peer.take() {
            set_peer_timeouts(&mut peer, &ctx.deadline, ctx.stream, &timeouts);
            return Ok(peer);
        }
        let index = ctx.route_index.ok_or_else(|| {
            Error::explain(ErrorType::InternalError, "upstream_peer without a route")
        })?;
        let upstream = match snapshot.pick(&snapshot.config().routes[index]) {
            Ok(upstream) => upstream,
            Err(none) => {
                // No backend of the route has a usable endpoint: refused
                // before any upstream I/O, never retried (spec §4.3).
                ctx.backend_id = Some(none.backend.id.clone());
                ctx.pre_upstream = Some(ctx.started.elapsed());
                let mut e = Error::explain(
                    ErrorType::Custom(NO_HEALTHY_UPSTREAM),
                    "no backend of the route has a usable endpoint",
                );
                e.set_retry(false);
                return Err(e);
            }
        };
```

At the end of `upstream_peer`, directly before `Ok(Box::new(peer))`, add:

```rust
        ctx.health = upstream.ticket;
```

Replace the body of `upstream_response_filter` with:

```rust
        ctx.upstream_status = Some(upstream_response.status.as_u16());
        ctx.upstream_time = ctx.upstream_started.map(|t| t.elapsed());
        // The outcome is fixed at the head (spec §5): a slow client or a long
        // stream never holds a half-open unit past it.
        if let Some(ticket) = ctx.health.take()
            && let Some((state, transition)) =
                ticket.record(head_outcome(upstream_response.status.as_u16()), Instant::now())
        {
            health::report(&*self.telemetry, &state, &transition);
        }
        Ok(())
```

In `error_while_proxy`, replace the `let retry = stale_reuse_retry(&RetryFacts { ... });` statement with:

```rust
        let facts = RetryFacts {
            reused_only: e.retry == RetryType::ReusedOnly,
            client_reused,
            replayable: replayable_request(session.req_header(), body_empty),
            retry_buffer_truncated: session.as_ref().retry_buffer_truncated(),
            body_bytes_read: session.body_bytes_read(),
            no_head_bytes: no_response_head_bytes(e.context.as_ref().map(|c| c.as_str())),
            response_started: ctx.upstream_status.is_some() || session.response_written().is_some(),
            stream: ctx.stream || session.was_upgraded(),
            already_retried: ctx.retried,
            deadline_expired: ctx.deadline.expired(),
        };
        let retry = stale_reuse_retry(&facts);
        // Retried or not, a try that ended with the stale signal is neutral
        // for passive health (spec §5).
        ctx.stale_try = stale_signal(&facts);
```

In `fail_to_proxy`, after `ctx.error = Some(code);`, add:

```rust
        // The final try's failure (spec §5). Neutral codes drop the ticket,
        // which returns a half-open unit.
        if let Some(ticket) = ctx.health.take()
            && let Some(outcome) = failure_outcome(code, ctx.stale_try)
            && let Some((state, transition)) = ticket.record(outcome, Instant::now())
        {
            health::report(&*self.telemetry, &state, &transition);
        }
```

In `classify`, add this arm directly after the `GENERATION_DRAINED` arm:

```rust
        Custom(code) if *code == NO_HEALTHY_UPSTREAM => (503, NO_HEALTHY_UPSTREAM),
```

Add the helpers after `stale_reuse_retry`:

```rust
/// The ADR-019 stale-connection signal: a reused pooled connection that
/// Pingora marked `ReusedOnly` and that closed before any byte of the
/// response head. It says nothing about the endpoint, whether or not the
/// request is retried, so passive health ignores the try (spec §5).
fn stale_signal(f: &RetryFacts) -> bool {
    f.reused_only && f.client_reused && f.no_head_bytes
}

/// Passive outcome of an upstream response head: 5xx is a failure.
fn head_outcome(status: u16) -> PassiveOutcome {
    if (500..=599).contains(&status) {
        PassiveOutcome::Failure(Cause::Status5xx)
    } else {
        PassiveOutcome::Success
    }
}

/// Passive outcome of a final try that failed with gateway code `code`;
/// `None` is neutral: the total deadline, `upstream_invalid`, a client gone,
/// or a try that ended with the stale signal.
fn failure_outcome(code: &str, stale_try: bool) -> Option<PassiveOutcome> {
    if stale_try {
        return None;
    }
    match code {
        "upstream_unavailable" => Some(PassiveOutcome::Failure(Cause::Connect)),
        "upstream_tls" => Some(PassiveOutcome::Failure(Cause::Tls)),
        "upstream_timeout" => Some(PassiveOutcome::Failure(Cause::Timeout)),
        _ => None,
    }
}
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-runtime --lib proxy::tests`
Expected: every proxy test passes, including `no_healthy_upstream_is_503`, `a_response_head_is_a_passive_success_below_500`, `final_failures_map_to_passive_outcomes`, `the_stale_signal_does_not_depend_on_whether_the_request_is_retried`, and the unchanged ADR-019 tests (`a_stale_reused_connection_is_retried`, `every_other_failure_is_not_retried`, the `pingora_context_*` tests).

- [ ] **Step 6: Check that the retry is untouched and run the E2E retry suite**

Run: `git diff --stat HEAD -- crates/gateway-runtime/src/proxy.rs` and read the diff. `stale_reuse_retry`, `replayable_request`, `no_response_head_bytes`, `fail_to_connect` and every `set_retry` call except the new `set_retry(false)` on the 503 must be unchanged.

Then:
```bash
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_upstream_retry.py tests/integration/test_proxy.py -q
```
Expected: all pass (no backend there has `health`, so behaviour is exactly as before).

- [ ] **Step 7: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace`
Expected: clean, all green.

```bash
git add crates/gateway-runtime/src/health/mod.rs crates/gateway-runtime/src/proxy.rs \
  crates/gateway-runtime/src/lib.rs
git commit -m "Record passive health outcomes and refuse with 503 no_healthy_upstream

The final try's outcome is recorded at the response head or in
fail_to_proxy; the ADR-019 stale-connection signal is neutral, and the
retry itself is unchanged. With no usable endpoint on any backend of the
route, upstream_peer refuses before any upstream I/O.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Metrics: ejection and probe families, the two-label endpoint gauge with its fold

**Files:**
- Modify: `crates/gateway-telemetry/src/metrics.rs`
- Modify: `crates/gateway-runtime/src/telemetry.rs` (`GatewayTelemetry` hooks)

**Interfaces:**
- Consumes: Task 5's `Telemetry::upstream_ejection` / `upstream_probe`.
- Produces:
  - `Metrics::upstream_ejection(&self, backend: &str, reason: &'static str)`.
  - `Metrics::upstream_probe(&self, backend: &str, result: &'static str, duration: Option<Duration>)`.
  - `Metrics::register_pair_gauge(&self, name: &'static str, help: &'static str, labels: (&'static str, &'static str), read: impl Fn() -> Vec<((String, String), f64)> + Send + Sync + 'static) -> bool`.
  - Families `gatewayd_upstream_ejections_total{backend,reason}`, `gatewayd_upstream_probes_total{backend,result}` and `gatewayd_upstream_probe_duration_seconds{backend}` (`DURATION_BUCKETS`), pruned by `retain_backends`.

- [ ] **Step 1: Write the failing metrics tests**

Append inside `mod tests` of `crates/gateway-telemetry/src/metrics.rs`:

```rust
    #[test]
    fn upstream_health_families_count_by_backend_and_reason_or_result() {
        let m = Metrics::new("t");
        m.upstream_ejection("api", "active");
        m.upstream_ejection("api", "passive");
        m.upstream_ejection("api", "passive");
        m.upstream_probe("api", "success", Some(Duration::from_millis(20)));
        m.upstream_probe("api", "failure", Some(Duration::from_secs(1)));
        m.upstream_probe("api", "skipped", None);
        let text = m.render();
        for line in [
            "# TYPE gatewayd_upstream_ejections_total counter",
            "gatewayd_upstream_ejections_total{backend=\"api\",reason=\"active\"} 1",
            "gatewayd_upstream_ejections_total{backend=\"api\",reason=\"passive\"} 2",
            "# TYPE gatewayd_upstream_probes_total counter",
            "gatewayd_upstream_probes_total{backend=\"api\",result=\"success\"} 1",
            "gatewayd_upstream_probes_total{backend=\"api\",result=\"failure\"} 1",
            "gatewayd_upstream_probes_total{backend=\"api\",result=\"skipped\"} 1",
            "# TYPE gatewayd_upstream_probe_duration_seconds histogram",
            "gatewayd_upstream_probe_duration_seconds_bucket{backend=\"api\",le=\"0.025\"} 1",
            "gatewayd_upstream_probe_duration_seconds_bucket{backend=\"api\",le=\"1\"} 2",
            "gatewayd_upstream_probe_duration_seconds_count{backend=\"api\"} 2",
        ] {
            assert!(text.contains(&format!("{line}\n")), "missing {line}\n{text}");
        }
    }

    #[test]
    fn health_series_are_pruned_with_their_backend() {
        let m = Metrics::new("t");
        for backend in ["keep", "gone"] {
            m.upstream_ejection(backend, "active");
            m.upstream_probe(backend, "success", Some(Duration::from_millis(5)));
        }
        assert_eq!(m.series(), 6);
        m.retain_backends(&|b| b == "keep");
        assert_eq!(m.series(), 3);
        let text = m.render();
        assert!(text.contains("backend=\"keep\""));
        assert!(!text.contains("backend=\"gone\""));
    }

    #[test]
    fn health_series_share_the_cap_and_overflow_to_other() {
        let m = Metrics::new("t");
        for i in 0..2 * MAX_SERIES {
            m.upstream_probe(leak(format!("b{i}")), "failure", Some(Duration::from_millis(1)));
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        assert!(m.render().contains("gatewayd_upstream_probes_total{backend=\"_other\",result=\"failure\"}"));
    }

    #[test]
    fn the_endpoint_gauge_has_two_labels_and_folds_past_the_series_cap() {
        let m = Metrics::new("t");
        for i in 0..5 {
            m.observe(&obs(Some(leak(format!("r{i}"))), 200));
        }
        assert_eq!(m.series(), 10);
        assert!(m.register_pair_gauge(
            "upstream_endpoint_healthy",
            "Test.",
            ("backend", "endpoint"),
            || {
                (0..2000)
                    .map(|i| ((format!("b{:04}", i / 2), format!("10.0.0.{}:{i}", i % 2)), 1.0))
                    .collect()
            },
        ));
        let text = m.render();
        let rows: Vec<&str> = text
            .lines()
            .filter(|l| l.starts_with("gatewayd_upstream_endpoint_healthy{"))
            .collect();
        // 1024 - 10 stored series - 1 = 1013 rows keep their labels; the
        // other 987 fold into one series holding their sum.
        assert_eq!(rows.len(), MAX_SERIES - 10);
        assert_eq!(
            rows[0],
            "gatewayd_upstream_endpoint_healthy{backend=\"b0000\",endpoint=\"10.0.0.0:0\"} 1"
        );
        assert_eq!(
            *rows.last().unwrap(),
            "gatewayd_upstream_endpoint_healthy{backend=\"_other\",endpoint=\"_other\"} 987"
        );
    }

    #[test]
    fn a_few_endpoints_are_not_folded() {
        let m = Metrics::new("t");
        m.register_pair_gauge("upstream_endpoint_healthy", "Test.", ("backend", "endpoint"), || {
            vec![
                (("api".into(), "10.0.0.1:80".into()), 1.0),
                (("api".into(), "10.0.0.2:80".into()), 0.0),
            ]
        });
        let text = m.render();
        assert!(text.contains("# TYPE gatewayd_upstream_endpoint_healthy gauge\n"));
        assert!(text.contains(
            "gatewayd_upstream_endpoint_healthy{backend=\"api\",endpoint=\"10.0.0.1:80\"} 1\n"
        ));
        assert!(text.contains(
            "gatewayd_upstream_endpoint_healthy{backend=\"api\",endpoint=\"10.0.0.2:80\"} 0\n"
        ));
        assert!(!text.contains("_other"));
    }

    #[test]
    fn pair_gauges_share_the_name_space() {
        let m = Metrics::new("t");
        assert!(m.register_gauge("in_flight", "x", || 1.0));
        assert!(!m.register_pair_gauge("in_flight", "x", ("a", "b"), Vec::new));
        assert!(!m.register_pair_gauge("upstream_probes_total", "x", ("a", "b"), Vec::new));
        assert!(m.register_pair_gauge("upstream_endpoint_healthy", "x", ("a", "b"), Vec::new));
        assert!(!m.register_gauge("upstream_endpoint_healthy", "x", || 1.0));
    }
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-telemetry metrics`
Expected: compile errors: no method `upstream_ejection`, `upstream_probe`, `register_pair_gauge`.

- [ ] **Step 3: Implement the families and the pair gauge**

In `crates/gateway-telemetry/src/metrics.rs`:

Add after `type LabelledGauge = ...`:

```rust
type PairGauge = Arc<dyn Fn() -> Vec<((String, String), f64)> + Send + Sync>;

#[derive(Clone)]
struct PairSource {
    name: &'static str,
    help: &'static str,
    labels: (&'static str, &'static str),
    read: PairGauge,
}
```

Add three fields at the end of `Inner`:

```rust
    upstream_ejections: BTreeMap<(String, &'static str), u64>,
    upstream_probes: BTreeMap<(String, &'static str), u64>,
    probe_duration: BTreeMap<String, Histogram>,
```

Replace `BUILT_IN` with an 18-entry list:

```rust
const BUILT_IN: [&str; 18] = [
    "build_info",
    "requests_total",
    "request_duration_seconds",
    "stage_duration_seconds",
    "upstream_response_seconds",
    "upstream_responses_total",
    "upstream_retries_total",
    "upstream_ejections_total",
    "upstream_probes_total",
    "upstream_probe_duration_seconds",
    "overload_rejections_total",
    "active_streams",
    "reload_total",
    "last_reload_timestamp_seconds",
    "retained_generations",
    "auth_rejections_total",
    "rate_limited_total",
    "plugin_failures_total",
];
```

Give `Sources` the pair list and check it in `taken`:

```rust
#[derive(Default, Clone)]
struct Sources {
    plain: Vec<Source>,
    labelled: Vec<LabelledSource>,
    pairs: Vec<PairSource>,
}

impl Sources {
    fn taken(&self, name: &str) -> bool {
        BUILT_IN.contains(&name)
            || self.plain.iter().any(|s| s.name == name)
            || self.labelled.iter().any(|s| s.name == name)
            || self.pairs.iter().any(|s| s.name == name)
    }
}
```

Add these methods to `impl Metrics`, after `set_retained_generations`:

```rust
    /// One endpoint of `backend` left traffic (E3); `reason` is `active` or
    /// `passive`.
    pub fn upstream_ejection(&self, backend: &str, reason: &'static str) {
        let backend = backend.to_string();
        let mut inner = self.lock();
        let Inner {
            series,
            upstream_ejections,
            ..
        } = &mut *inner;
        if let Some(count) = slot(
            upstream_ejections,
            (backend, reason),
            || (OTHER.to_string(), reason),
            series,
            || 0,
        ) {
            *count += 1;
        }
    }

    /// One active probe of `backend` ended (E3): `result` is `success`,
    /// `failure` or `skipped`; `duration`, absent for `skipped`, feeds the
    /// probe histogram.
    pub fn upstream_probe(&self, backend: &str, result: &'static str, duration: Option<Duration>) {
        let backend = backend.to_string();
        let mut inner = self.lock();
        let Inner {
            series,
            upstream_probes,
            probe_duration,
            ..
        } = &mut *inner;
        if let Some(count) = slot(
            upstream_probes,
            (backend.clone(), result),
            || (OTHER.to_string(), result),
            series,
            || 0,
        ) {
            *count += 1;
        }
        if let Some(duration) = duration
            && let Some(h) = slot(probe_duration, backend, || OTHER.to_string(), series, || {
                Histogram::new(&DURATION_BUCKETS)
            })
        {
            h.observe(duration);
        }
    }
```

Extend `retain_backends` to the three maps:

```rust
    pub fn retain_backends(&self, keep: &dyn Fn(&str) -> bool) {
        let mut inner = self.lock();
        let count = |inner: &Inner| {
            inner.upstream_time.len()
                + inner.upstream_responses.len()
                + inner.upstream_retries.len()
                + inner.upstream_ejections.len()
                + inner.upstream_probes.len()
                + inner.probe_duration.len()
        };
        let before = count(&inner);
        inner.upstream_time.retain(|b, _| b == OTHER || keep(b));
        inner
            .upstream_responses
            .retain(|(b, _), _| b == OTHER || keep(b));
        inner.upstream_retries.retain(|b, _| b == OTHER || keep(b));
        inner
            .upstream_ejections
            .retain(|(b, _), _| b == OTHER || keep(b));
        inner
            .upstream_probes
            .retain(|(b, _), _| b == OTHER || keep(b));
        inner.probe_duration.retain(|b, _| b == OTHER || keep(b));
        let after = count(&inner);
        inner.series -= before - after;
    }
```

Update its doc comment's family list to include the three new families.

Add after `register_labelled_gauge`:

```rust
    /// Adds a gauge with two labels read at scrape time (E3's
    /// `upstream_endpoint_healthy`). It is rendered after every other
    /// labelled family. Once the scrape would pass `MAX_SERIES`, the
    /// remaining rows fold into one `{_other,_other}` series holding their
    /// sum, so the whole scrape stays within the cap. Returns `false`, and
    /// adds nothing, when `name` is already taken (see `register`).
    pub fn register_pair_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        labels: (&'static str, &'static str),
        read: impl Fn() -> Vec<((String, String), f64)> + Send + Sync + 'static,
    ) -> bool {
        let mut sources = self.sources();
        if sources.taken(name) {
            return false;
        }
        sources.pairs.push(PairSource {
            name,
            help,
            labels,
            read: Arc::new(read),
        });
        true
    }
```

In `render`, after the `upstream_retries_total` block, add:

```rust
        labelled_counters(
            &mut out,
            "upstream_ejections_total",
            "Endpoints taken out of traffic by upstream health, by backend and reason (active probes or passive outlier detection; a re-ejection from half-open counts).",
            &inner
                .upstream_ejections
                .iter()
                .map(|((b, reason), v)| {
                    (
                        format!("backend=\"{}\",reason=\"{reason}\"", label_value(b)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "upstream_probes_total",
            "Active health probes by backend and result (success, failure, or skipped when no probe slot was free within the interval).",
            &inner
                .upstream_probes
                .iter()
                .map(|((b, result), v)| {
                    (
                        format!("backend=\"{}\",result=\"{result}\"", label_value(b)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        histograms(
            &mut out,
            "upstream_probe_duration_seconds",
            "Duration of each active health probe that ran, by backend; a timed-out probe is observed at its timeout.",
            "backend",
            &inner.probe_duration,
        );
```

Replace the `for source in &sources.labelled { ... }` loop with the counted version followed by the pair sources:

```rust
        // Labelled series written so far: the stored label sets plus the
        // rows of the one-label scrape-time gauges.
        let mut rendered = inner.series;
        for source in &sources.labelled {
            header(&mut out, source.name, source.help, "gauge");
            for (label, value) in (source.read)() {
                rendered += 1;
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{}=\"{}\"}} {}",
                    source.name,
                    source.label,
                    label_value(&label),
                    Number(value)
                );
            }
        }
        for source in &sources.pairs {
            header(&mut out, source.name, source.help, "gauge");
            let rows = (source.read)();
            // At most MAX_SERIES - rendered - 1 rows keep their labels; the
            // rest fold into one `_other` series (spec E3 §7).
            let keep = rows.len().min(MAX_SERIES.saturating_sub(rendered + 1));
            let (first, second) = source.labels;
            for ((a, b), value) in &rows[..keep] {
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{first}=\"{}\",{second}=\"{}\"}} {}",
                    source.name,
                    label_value(a),
                    label_value(b),
                    Number(*value)
                );
            }
            rendered += keep;
            if keep < rows.len() {
                let folded: f64 = rows[keep..].iter().map(|(_, v)| *v).sum();
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{first}=\"{OTHER}\",{second}=\"{OTHER}\"}} {}",
                    source.name,
                    Number(folded)
                );
                rendered += 1;
            }
        }
```

In `crates/gateway-runtime/src/telemetry.rs`, add `use std::time::Duration;` and these methods to `impl Telemetry for GatewayTelemetry`:

```rust
    fn upstream_ejection(&self, backend: &str, reason: &'static str) {
        self.metrics.upstream_ejection(backend, reason);
    }

    fn upstream_probe(&self, backend: &str, result: &'static str, duration: Option<Duration>) {
        self.metrics.upstream_probe(backend, result, duration);
    }
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `cargo test --locked -p gateway-telemetry && cargo test --locked -p gateway-runtime`
Expected: all pass, including:
- `upstream_health_families_count_by_backend_and_reason_or_result`;
- `health_series_are_pruned_with_their_backend`, `health_series_share_the_cap_and_overflow_to_other`;
- `the_endpoint_gauge_has_two_labels_and_folds_past_the_series_cap`, `a_few_endpoints_are_not_folded`, `pair_gauges_share_the_name_space`;
- the unchanged `every_series_line_belongs_to_a_declared_family`, `the_series_cap_is_a_hard_bound` and `duplicate_metric_names_are_rejected`.

- [ ] **Step 5: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings`
Expected: no warnings.

```bash
git add crates/gateway-telemetry/src/metrics.rs crates/gateway-runtime/src/telemetry.rs
git commit -m "Add upstream health metrics and a two-label scrape-time gauge

Ejections and probes by backend, a probe duration histogram on the shared
series budget, and a pair gauge that folds rows past MAX_SERIES into one
_other series.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: Lifecycle: probes after publish, `serve` startup, the gauge, `/v1/status` and `gatewayd status`

**Files:**
- Modify: `crates/gateway-runtime/src/snapshot.rs` (`probe_targets`)
- Modify: `crates/gateway-runtime/src/reload.rs` (`ReloaderParts::health`, registration after publish)
- Modify: `crates/gateway-runtime/tests/reload.rs` (fixtures, registration tests)
- Modify: `crates/gateway-runtime/tests/health.rs` (probe targets)
- Modify: `apps/gatewayd/src/serve.rs` (start `HealthProbes`, `HEALTH_UNAVAILABLE`, capability, gauge)
- Modify: `apps/gatewayd/src/admin.rs` (`upstream_health` in `/v1/status`, test rig)
- Modify: `apps/gatewayd/src/admin_client.rs` (`status_lines`)
- Modify: `apps/gatewayd/src/sighup.rs` (test `ReloaderParts`)
- Modify: `python/local-console/tests/test_apply_real_gateway.py` (status key set)

**Interfaces:**
- Consumes:
  - Task 4: `Snapshot::health()`, `UpstreamHealth::{status, gauge}`, `HealthSelector::states()`;
  - Task 5/6: `HealthProbes::{start, add, live}`, `ProbeTarget`;
  - Task 8: `Metrics::register_pair_gauge`.
- Produces:
  - `Snapshot::probe_targets(&self) -> Vec<(Weak<EndpointState>, ProbeTarget)>`.
  - `ReloaderParts::health: Arc<HealthProbes>`.
  - `serve` exit 3 with `HEALTH_UNAVAILABLE` when the thread cannot start.
  - Capability `upstream_health`.
  - `/v1/status` `upstream_health` array.
  - `admin_client::status_lines(&Value) -> Vec<String>`.

- [ ] **Step 1: Write the failing reload registration tests**

In `crates/gateway-runtime/tests/reload.rs`:
- add `HealthProbes` to the `gateway_runtime` import list;
- add a `health: Arc<HealthProbes>` field to `Fixture`;
- in `fixture_full`, create `let health = HealthProbes::start(Arc::new(NoTelemetry)).unwrap();` before the `Reloader`, pass `health: Arc::clone(&health),` in its `ReloaderParts` (after `jwks`), and return `health` in the `Fixture`;
- in `a_panic_outside_prepare_is_internal_and_the_next_reload_runs`, add `health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),` after `jwks: ...` in its `ReloaderParts`.

Append:

```rust
fn wait_until(mut done: impl FnMut() -> bool) -> bool {
    let deadline = Instant::now() + Duration::from_secs(10);
    while !done() {
        if Instant::now() >= deadline {
            return false;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    true
}

/// `doc()` with active TCP probes on its backend (nothing listens on
/// 127.0.0.1:9000; a slow interval keeps the probes quiet).
fn doc_with_active_health() -> Value {
    let mut doc = doc();
    doc["spec"]["backends"][0]["health"] =
        json!({ "active": { "interval_ms": 300000, "timeout_ms": 100 } });
    doc
}

#[test]
fn probes_start_only_for_a_published_generation_and_end_with_the_last_holder() {
    let f = fixture();
    assert_eq!(f.health.live(), 0);
    *f.next.lock().unwrap() = Ok(doc_with_active_health());
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert!(wait_until(|| f.health.live() == 1));
    // A reload that keeps the endpoint's key keeps its one task.
    let mut moved = doc_with_active_health();
    moved["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/v2");
    *f.next.lock().unwrap() = Ok(moved);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    std::thread::sleep(Duration::from_millis(200));
    assert_eq!(f.health.live(), 1);
    // Without health: the task ends once no held generation has the state.
    *f.next.lock().unwrap() = Ok(doc());
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "ok");
    assert_eq!(f.health.live(), 1, "retired generations still hold it");
    drop(f.reloader.tracker().sweep());
    assert!(wait_until(|| f.health.live() == 0));
}

#[test]
fn a_candidate_refused_after_prepare_never_probes() {
    let f = fixture_with(
        Box::new(
            |config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
                // Prepared (health state built), then refused: dropped unpublished.
                drop(prepare_generation(config, generation, dir, previous)?);
                Err(Problem::new("STAGED", "", "refused after prepare"))
            },
        ),
        Duration::from_secs(30),
    );
    *f.next.lock().unwrap() = Ok(doc_with_active_health());
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "invalid");
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(f.health.live(), 0);
}
```

Append to `crates/gateway-runtime/tests/health.rs` (add `use std::time::Duration;` to its imports):

```rust
#[test]
fn probe_targets_follow_the_host_rule_and_use_resolved_addresses() {
    let plain = backend("plain", &[9000], Some(json!({ "active": { "path": "/healthz" } })));
    let named = backend(
        "named",
        &[9001],
        Some(json!({ "active": { "path": "/healthz", "host": "API.Internal:8080" } })),
    );
    let mut tls = backend("tls", &[9002], Some(json!({ "active": {} })));
    tls["tls"] = json!({ "enabled": true, "server_name": "secure.internal" });
    let passive_only = backend("quiet", &[9003], Some(passive()));
    let s = Snapshot::prepare(
        compile(&doc(vec![plain, named, tls, passive_only], &[("plain", 1)])),
        1,
    )
    .unwrap();
    let targets = s.probe_targets();
    let summary: Vec<(String, String, Option<String>)> = targets
        .iter()
        .map(|(_, t)| (t.backend.clone(), t.host.clone(), t.path.clone()))
        .collect();
    assert_eq!(
        summary,
        [
            ("plain".to_string(), "127.0.0.1:9000".to_string(), Some("/healthz".to_string())),
            ("named".to_string(), "api.internal:8080".to_string(), Some("/healthz".to_string())),
            ("tls".to_string(), "secure.internal".to_string(), None),
        ],
        "only backends with active health; Host is active.host, else server_name, else the address"
    );
    let plain = &targets[0].1;
    assert_eq!(plain.address.port(), 9000);
    assert_eq!((plain.interval, plain.timeout), (Duration::from_secs(5), Duration::from_secs(1)));
    assert_eq!(plain.status, (200, 399));
    assert!(!plain.http2 && plain.server_name.is_none());
    assert_eq!(targets[2].1.server_name.as_deref(), Some("secure.internal"));
    assert!(targets.iter().all(|(state, _)| state.upgrade().is_some()));
}
```

- [ ] **Step 2: Write the failing admin and status-text tests**

In `apps/gatewayd/src/admin.rs` tests:
- add `HealthProbes` to the `use gateway_runtime::{...}` list of the end-to-end section;
- in `rig()`, add `health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),` after `jwks: ...`;
- in `health_and_status_report_the_running_gateway`, add `assert_eq!(status.body["upstream_health"], json!([]));` after the `retained_generations` assertion.

Append:

```rust
    #[test]
    fn status_reports_upstream_health_per_backend_without_addresses() {
        let rig = rig();
        let mut doc: Value = serde_json::from_str(MINIMAL).unwrap();
        doc["spec"]["backends"][0]["health"] = json!({ "passive": {} });
        std::fs::write(&rig.config, doc.to_string()).unwrap();
        assert_eq!(post(&rig.socket, "/v1/reload").status, 200);
        let status = get(&rig.socket, "/v1/status");
        assert_eq!(
            status.body["upstream_health"],
            json!([{
                "backend": "echo", "endpoints": 1, "healthy": 1,
                "half_open": 0, "ejected": 0, "excluded": 0
            }])
        );
        assert!(!status.body["upstream_health"].to_string().contains("127.0.0.1"));
    }
```

In `apps/gatewayd/src/sighup.rs` tests, add `HealthProbes` to its `use gateway_runtime::{...}` list and `health: HealthProbes::start(Arc::new(NoTelemetry)).unwrap(),` after `jwks: ...` in `slow_rejecting_reloader`.

In `apps/gatewayd/src/admin_client.rs` tests, append:

```rust
    #[test]
    fn status_text_has_one_line_per_backend_with_health() {
        let body = serde_json::json!({
            "generation": 3, "ready": true, "shutting_down": false, "config_sha256": "ab",
            "last_reload": { "result": "ok", "trigger": "admin" },
            "upstream_health": [
                { "backend": "pool", "endpoints": 4, "healthy": 1, "half_open": 0, "ejected": 3, "excluded": 2 }
            ]
        });
        assert_eq!(
            status_lines(&body),
            [
                "generation 3, ready true, shutting down false, config sha256 ab",
                "last reload: ok (admin)",
                "upstream pool: 1 of 4 endpoints healthy, 0 half-open, 3 ejected, 2 excluded",
            ]
        );
    }
```

- [ ] **Step 3: Run the tests to verify they fail**

Run: `cargo test --locked -p gateway-runtime --test reload --test health && cargo test --locked -p gatewayd --bins`
Expected: compile errors: no field `health` in `ReloaderParts`, no method `probe_targets`, no function `status_lines`.

- [ ] **Step 4: Build probe targets and register them after publish**

In `crates/gateway-runtime/src/snapshot.rs`, replace the `std::sync`, `std::time` (added in Task 4), `gateway_config` and `crate::health` (added in Task 4) import lines with:

```rust
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

use gateway_config::{
    BackendProtocol, CompiledActiveHealth, CompiledBackend, CompiledConfig, CompiledEndpoint,
    CompiledRoute, Policy, Problem,
};

use crate::health::{EndpointState, HealthReset, HealthTicket, ProbeTarget, UpstreamHealth};
```

Add to `impl Snapshot`, after `health()`:

```rust
    /// The probe target of every endpoint with `active` health, its state
    /// held weakly, for `HealthProbes::add` once this generation is
    /// published (spec §3, §6). A carried-over state already has its task
    /// and is ignored there.
    pub fn probe_targets(&self) -> Vec<(Weak<EndpointState>, ProbeTarget)> {
        let mut targets = Vec::new();
        for (b, backend) in self.config.backends.iter().enumerate() {
            let (Some(active), Some(selector)) = (
                backend.health.as_ref().and_then(|h| h.active.as_ref()),
                self.health.backend(b),
            ) else {
                continue;
            };
            for (j, state) in selector.states().iter().enumerate() {
                targets.push((
                    Arc::downgrade(state),
                    ProbeTarget {
                        backend: backend.id.clone(),
                        address: self.addresses[b][j],
                        server_name: backend.tls.as_ref().map(|t| t.server_name.clone()),
                        ca: self.cas[b].clone(),
                        http2: backend.protocol == BackendProtocol::Http2,
                        path: active.path.clone(),
                        host: probe_host(active, backend, &backend.endpoints[j]),
                        status: (active.status_min, active.status_max),
                        interval: Duration::from_millis(active.interval_ms),
                        timeout: Duration::from_millis(active.timeout_ms),
                    },
                ));
            }
        }
        targets
    }
```

Add as a free function after `bound_policies`:

```rust
/// `Host` of an HTTP probe (spec §4.4): `active.host`, else the TLS
/// `server_name`, else the endpoint's `host:port` as written.
fn probe_host(
    active: &CompiledActiveHealth,
    backend: &CompiledBackend,
    endpoint: &CompiledEndpoint,
) -> String {
    active
        .host
        .clone()
        .or_else(|| backend.tls.as_ref().map(|t| t.server_name.clone()))
        .unwrap_or_else(|| endpoint.address.clone())
}
```

In `crates/gateway-runtime/src/reload.rs`:
- import `use crate::health::HealthProbes;`;
- add to `ReloaderParts`, after `jwks`:

```rust
    /// The process-wide probe scheduler (E3). Every published generation's
    /// endpoints with `active` health are registered with it; a
    /// carried-over endpoint already has its task.
    pub health: Arc<HealthProbes>,
```

- add the field `health: Arc<HealthProbes>,` to `Reloader` and `health: parts.health,` in `Reloader::new`;
- in `run`, directly after `self.tracker.activate(prepared.generation, Instant::now());`, add:

```rust
        // Only now, once published: a candidate refused earlier never probes.
        self.health.add(snapshot.probe_targets());
```

- [ ] **Step 5: Start the scheduler in `serve`, register the gauge, list the capability**

In `apps/gatewayd/src/serve.rs`:
- add `HealthProbes` to the `gateway_runtime` import list;
- add the constant `const HEALTH_UNAVAILABLE: &str = "HEALTH_UNAVAILABLE";` after `SIGNAL_UNAVAILABLE`;
- make `CAPABILITIES` a `[&str; 12]` with `"upstream_health",` added after `"total_deadline",`.

After the `JwksRefreshers::start()` block, add:

```rust
    // One process-wide `upstream-health` thread runs every active probe
    // (E3), idle when no backend has `active` health. Like the JWKS
    // refresher, its event lines go through the event queue.
    let health = match HealthProbes::start(telemetry.clone()) {
        Ok(health) => health,
        Err(_) => {
            output::problems(
                args.output,
                &[Problem::new(
                    HEALTH_UNAVAILABLE,
                    "",
                    "cannot start the upstream health thread",
                )],
            );
            return exit::IO;
        }
    };
```

After `jwks.add(first.snapshot.policies().jwks_sources());`, add:

```rust
    health.add(first.snapshot.probe_targets());
```

In the `ReloaderParts { ... }` of `serve`, add `health: Arc::clone(&health),` after `jwks: Arc::clone(&jwks),`.

After the `jwks_age_seconds` registration, add:

```rust
    // Read from the active generation at scrape time (E3 §7).
    let health_store = Arc::clone(&store);
    metrics.register_pair_gauge(
        "upstream_endpoint_healthy",
        "1 when an endpoint of a backend with health is usable, else 0 (unhealthy, ejected or half-open), in the active generation.",
        ("backend", "endpoint"),
        move || health_store.load().health().gauge(Instant::now()),
    );
```

- [ ] **Step 6: Report `upstream_health` in `/v1/status` and `gatewayd status`**

In `apps/gatewayd/src/admin.rs` `status`, add before the `json!` result:

```rust
    // Active generation only; counts, never addresses (E3 §7).
    let upstream_health: Vec<Value> = state
        .reloader
        .tracker()
        .active_snapshot()
        .health()
        .status(Instant::now())
        .into_iter()
        .map(|(backend, s)| {
            json!({
                "backend": backend,
                "endpoints": s.endpoints,
                "healthy": s.healthy,
                "half_open": s.half_open,
                "ejected": s.ejected,
                "excluded": s.excluded,
            })
        })
        .collect();
```

and add `"upstream_health": upstream_health,` after `"capabilities": state.capabilities,` in the returned object.

In `apps/gatewayd/src/admin_client.rs`, replace the `else { ... }` (status) branch of `print_text` with:

```rust
    } else {
        for line in status_lines(body) {
            println!("{line}");
        }
    }
```

and add:

```rust
/// The text form of `GET /v1/status`: a summary line, the last reload, and
/// one line per backend with upstream health.
fn status_lines(body: &Value) -> Vec<String> {
    let mut lines = vec![format!(
        "generation {}, ready {}, shutting down {}, config sha256 {}",
        body["generation"],
        body["ready"],
        body["shutting_down"],
        body["config_sha256"].as_str().unwrap_or("")
    )];
    if let Some(last) = body["last_reload"].as_object() {
        lines.push(format!(
            "last reload: {} ({})",
            last["result"].as_str().unwrap_or(""),
            last["trigger"].as_str().unwrap_or("")
        ));
    }
    for b in body["upstream_health"].as_array().into_iter().flatten() {
        lines.push(format!(
            "upstream {}: {} of {} endpoints healthy, {} half-open, {} ejected, {} excluded",
            b["backend"].as_str().unwrap_or(""),
            b["healthy"],
            b["endpoints"],
            b["half_open"],
            b["ejected"],
            b["excluded"]
        ));
    }
    lines
}
```

- [ ] **Step 7: Keep the console's pinned status key set current**

In `python/local-console/tests/test_apply_real_gateway.py`, `test_the_status_and_reload_field_names_are_the_ones_the_console_reads`, add `"upstream_health"` to the expected set:

```python
    assert set(status) == {
        "version", "generation", "config_sha256", "activated_at_ms", "ready", "shutting_down", "listeners",
        "retained_generations", "last_reload", "capabilities", "upstream_health",
    }  # fmt: skip
```

- [ ] **Step 8: Run the tests to verify they pass**

Run:
```bash
cargo test --locked -p gateway-runtime --test reload --test health
cargo test --locked -p gatewayd
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_admin.py tests/integration/test_reload.py tests/integration/test_telemetry.py -q
```
Expected: all pass, including `probe_targets_follow_the_host_rule_and_use_resolved_addresses`, `probes_start_only_for_a_published_generation_and_end_with_the_last_holder`, `a_candidate_refused_after_prepare_never_probes`, `status_reports_upstream_health_per_backend_without_addresses` and `status_text_has_one_line_per_backend_with_health`.

If `python/local-console/.venv` exists, also run `(cd python/local-console && .venv/bin/python -m pytest -q tests/test_apply_real_gateway.py)`; expected: pass. Otherwise the `local-console` CI workflow runs it, because its paths include `apps/gatewayd/**`.

- [ ] **Step 9: Check the startup failure path by reading it**

There is no portable way to make thread creation fail in a test. Read `serve.rs` and check two things: the `HEALTH_UNAVAILABLE` problem goes through `output::problems` with `exit::IO` (3), as `SIGNAL_UNAVAILABLE` does; and `HealthProbes::start` runs after telemetry (so its event lines use the queue) and before the first `health.add`.

- [ ] **Step 10: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace`
Expected: clean, all green.

```bash
git add crates/gateway-runtime/src/snapshot.rs crates/gateway-runtime/src/reload.rs \
  crates/gateway-runtime/tests/reload.rs crates/gateway-runtime/tests/health.rs apps/gatewayd/src/serve.rs apps/gatewayd/src/admin.rs \
  apps/gatewayd/src/admin_client.rs apps/gatewayd/src/sighup.rs \
  python/local-console/tests/test_apply_real_gateway.py
git commit -m "Start upstream health probes after publish and report them

serve starts the upstream-health thread (exit 3 HEALTH_UNAVAILABLE),
registers probe targets of each published generation, exports the
endpoint gauge, and /v1/status and gatewayd status show per-backend
counts without addresses.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 10: E2E part 1: failure, failover, recovery, half-open, the cap, no replay

**Files:**
- Modify: `tests/integration/upstreams.py` (`ControlledServer`)
- Create: `tests/integration/test_upstream_health.py`

**Interfaces:**
- Consumes: the release `gatewayd` built from Tasks 1–9; `conftest.{backend, make_config, start_gateway, port}`; `test_telemetry.{sample, scrape_until}`; `Gateway.{lines, admin, metrics, access_log, write_config}`.
- Produces (Task 11 reuses them):
  - `upstreams.ControlledServer(name)` with `.address`, `.name`, `.set(mode, code=200, delay=0.0)`, `.requests(method=None, path=None, prefix="")`, `.max_hangs` and `.close()`. Modes: `ok`, `status`, `reset`, `hang`, `down`.
  - In `test_upstream_health.py`: the fixture `controlled`, the constant `FAST_PROBE`, and the helpers `with_health`, `wait_for`, `events`, `gauge`, `get`, `eject_passively`.

- [ ] **Step 1: Add `ControlledServer`**

In `tests/integration/upstreams.py`, add `import select` to the imports, and append after `class ResetServer`:

```python
class _ControlledHandler(_EchoHandler):
    """Answers as its server's `controller` (a `ControlledServer`) says."""

    def _handle(self) -> None:
        controller = self.server.controller
        mode, code, delay = controller.mode, controller.code, controller.delay
        controller._count(self.command, urlsplit(self.path).path)
        if mode == "ok":
            time.sleep(delay)
            super()._handle()
            return
        body = self._read_body()
        if mode in ("reset", "down"):
            # `down` here: a request on a connection opened before the switch.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.close_connection = True
            self.connection.close()
            return
        if mode == "hang":
            controller._hang(self.connection)
            self.close_connection = True
            return
        time.sleep(delay)
        payload = json.dumps({"upstream": self.server.name, "status": code, "body_len": len(body)}).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


class ControlledServer:
    """An `EchoServer` whose behaviour a test switches at runtime with `set`:

    - `ok`: answers as `EchoServer` (every `/api/...` path it knows), after `delay` seconds;
    - `status`: answers every request with status `code`, after `delay` seconds;
    - `reset`: reads the whole request (head and body), then resets the connection (TCP RST);
    - `hang`: reads the request and never answers, until the client closes the connection;
    - `down`: the listening socket is closed, so new connections are refused (a request on a
      connection opened earlier is reset).

    `requests(method, path, prefix)` counts the requests read in any mode but `down`, by method and
    path (without the query); `max_hangs` is the most connections held in `hang` at once."""

    def __init__(self, name: str):
        self.name = name
        self.port = free_port()
        self.mode = "ok"
        self.code = 200
        self.delay = 0.0
        self.open_hangs = 0
        self.max_hangs = 0
        self._counts: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()
        self._closed = False
        self.httpd: _QuietServer | None = None
        self._start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _start(self) -> None:
        httpd = _QuietServer(("127.0.0.1", self.port), _ControlledHandler)
        httpd.daemon_threads = True
        httpd.name = self.name
        httpd.controller = self
        self.httpd = httpd
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def _stop(self) -> None:
        httpd, self.httpd = self.httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    def set(self, mode: str, code: int = 200, delay: float = 0.0) -> None:
        assert mode in ("ok", "status", "reset", "hang", "down"), mode
        self.code, self.delay = code, delay
        self.mode = mode
        if mode == "down":
            self._stop()
        elif self.httpd is None:
            self._start()

    def _count(self, method: str, path: str) -> None:
        with self._lock:
            self._counts[(method, path)] = self._counts.get((method, path), 0) + 1

    def requests(self, method: str | None = None, path: str | None = None, prefix: str = "") -> int:
        with self._lock:
            return sum(
                n
                for (m, p), n in self._counts.items()
                if (method is None or m == method) and (path is None or p == path) and p.startswith(prefix)
            )

    def _hang(self, conn: socket.socket) -> None:
        with self._lock:
            self.open_hangs += 1
            self.max_hangs = max(self.max_hangs, self.open_hangs)
        try:
            while not self._closed:
                readable, _, _ = select.select([conn], [], [], 0.05)
                if not readable:
                    continue
                try:
                    if not conn.recv(1, socket.MSG_PEEK):
                        return  # the client closed the connection
                except OSError:
                    return
                time.sleep(0.05)
        finally:
            with self._lock:
                self.open_hangs -= 1

    def close(self) -> None:
        self._closed = True
        self._stop()
```

- [ ] **Step 2: Write the E2E tests**

Create `tests/integration/test_upstream_health.py`:

```python
"""Upstream health, ejection and circuit breaker (E3) end to end: passive
outlier detection, active probes, half-open admission, max_ejected_percent,
failover across a route's backends, 503 no_healthy_upstream, reloads, and
that no request is ever replayed (README "Upstream health")."""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from conftest import backend, make_config
from test_telemetry import sample, scrape_until
from upstreams import ControlledServer

HOST = {"host": "api.localhost"}

# Fast active probes: every second, and one result flips the state.
FAST_PROBE = {"interval_ms": 1000, "timeout_ms": 500, "unhealthy_threshold": 1, "healthy_threshold": 1, "path": "/healthz"}


@pytest.fixture
def controlled():
    servers: list[ControlledServer] = []

    def make(name: str) -> ControlledServer:
        server = ControlledServer(name)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


def with_health(b: dict, *, active: dict | None = None, passive: dict | None = None, max_ejected_percent: int | None = None) -> dict:
    """`b` (a `conftest.backend`) with a `health` block."""
    health: dict = {}
    if active is not None:
        health["active"] = active
    if passive is not None:
        health["passive"] = passive
    if max_ejected_percent is not None:
        health["max_ejected_percent"] = max_ejected_percent
    b["health"] = health
    return b


def wait_for(predicate, timeout: float = 20.0):
    """Polls `predicate()` until it is truthy or `timeout` passes; returns its last value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(0.05)


def events(gw, name: str, **match) -> list[dict]:
    """Event lines `name` whose fields equal `match`, in log order."""
    return [line for line in gw.lines() if line.get("event") == name and all(line.get(k) == v for k, v in match.items())]


def gauge(text: str, backend_id: str, endpoint: str) -> float | None:
    return sample(text, f'gatewayd_upstream_endpoint_healthy{{backend="{backend_id}",endpoint="{endpoint}"}}')


def get(client: httpx.Client, gw, path: str) -> httpx.Response:
    return client.get(f"{gw.url}{path}", headers=HOST)


def eject_passively(gw, client: httpx.Client, server: ControlledServer, attempts: int = 40) -> dict:
    """Resets every request `server` gets until an `endpoint_ejected` event names it, then puts it
    back to `ok`; returns that event."""
    before = len(events(gw, "endpoint_ejected", endpoint=server.address))
    server.set("reset")
    for i in range(attempts):
        get(client, gw, f"/api/eject/{i}")
        if wait_for(lambda: len(events(gw, "endpoint_ejected", endpoint=server.address)) > before, timeout=0.3):
            break
    server.set("ok")
    ejected = events(gw, "endpoint_ejected", endpoint=server.address)
    assert len(ejected) > before, f"{server.address} was not ejected"
    return ejected[-1]


def test_partial_failure_with_active_probes_moves_all_traffic_to_the_healthy_endpoints(start_gateway, controlled, port):
    a, b, c = controlled("a"), controlled("b"), controlled("c")
    c.set("down")
    pool = with_health(backend("pool", a.address, b.address, c.address), active=FAST_PROBE)
    gw = start_gateway(make_config(port, [pool]))
    text = scrape_until(gw, lambda t: gauge(t, "pool", c.address) == 0.0)
    assert (gauge(text, "pool", a.address), gauge(text, "pool", b.address), gauge(text, "pool", c.address)) == (1.0, 1.0, 0.0)
    ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=c.address))
    assert ejected[0]["level"] == "warn"
    assert {k: ejected[0][k] for k in ("backend", "reason", "cause")} == {"backend": "pool", "reason": "active", "cause": "connect"}
    assert "ejection_ms" not in ejected[0] and "ejections" not in ejected[0]
    with httpx.Client(timeout=10) as client:
        responses = [get(client, gw, f"/api/{i}") for i in range(30)]
    assert [r.status_code for r in responses] == [200] * 30
    assert {r.json()["upstream"] for r in responses} == {"a", "b"}
    text = scrape_until(gw, lambda t: (sample(t, 'gatewayd_upstream_ejections_total{backend="pool",reason="active"}') or 0) >= 1)
    assert sample(text, 'gatewayd_upstream_ejections_total{backend="pool",reason="active"}') >= 1
    # Probes are not requests: they never show up in the access log or requests_total.
    assert all(line.get("path") != "/healthz" for line in gw.access_log(until=lambda e: len(e) >= 30))
    assert a.requests("GET", "/healthz") >= 1


def test_partial_failure_with_passive_detection_costs_at_most_consecutive_failures(start_gateway, controlled, port):
    a, b, c = controlled("a"), controlled("b"), controlled("c")
    c.set("down")
    pool = with_health(backend("pool", a.address, b.address, c.address), passive={"consecutive_failures": 3, "ejection_ms": 60000})
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        statuses = [get(client, gw, f"/api/{i}").status_code for i in range(30)]
    # Round-robin a, b, c: c fails on requests 3, 6 and 9, and the third failure ejects it.
    assert statuses.count(502) == 3, statuses
    assert statuses[9:] == [200] * 21, statuses
    event = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=c.address))[0]
    assert (event["backend"], event["reason"], event["cause"], event["ejections"]) == ("pool", "passive", "connect", 1)
    assert 54000 <= event["ejection_ms"] <= 66000


def test_a_route_fails_over_to_another_backend_and_answers_503_only_when_all_are_down(start_gateway, controlled, port):
    p1, p2, s1 = controlled("p1"), controlled("p2"), controlled("s1")
    primary = with_health(backend("primary", p1.address, p2.address), active=FAST_PROBE)
    secondary = with_health(backend("secondary", s1.address), active=FAST_PROBE)
    gw = start_gateway(make_config(port, [primary, secondary], route_backends=[("primary", 1), ("secondary", 1)]))
    # The primary's probes now get 500: both its endpoints become unhealthy.
    p1.set("status", 500)
    p2.set("status", 500)
    scrape_until(gw, lambda t: gauge(t, "primary", p1.address) == 0.0 and gauge(t, "primary", p2.address) == 0.0)
    with httpx.Client(timeout=10) as client:
        responses = [get(client, gw, f"/api/f{i}") for i in range(20)]
        assert [r.status_code for r in responses] == [200] * 20
        assert {r.json()["upstream"] for r in responses} == {"s1"}
        assert p1.requests(prefix="/api") == 0 and p2.requests(prefix="/api") == 0
        # Now the secondary fails too: every backend of the route is down.
        s1.set("status", 500)
        scrape_until(gw, lambda t: gauge(t, "secondary", s1.address) == 0.0)
        before = s1.requests(prefix="/api")
        refused = [get(client, gw, f"/api/x{i}") for i in range(5)]
    assert [r.status_code for r in refused] == [503] * 5
    assert {r.json()["code"] for r in refused} == {"no_healthy_upstream"}
    # Nothing was sent upstream.
    assert (p1.requests(prefix="/api"), p2.requests(prefix="/api"), s1.requests(prefix="/api")) == (0, 0, before)
    lines = gw.access_log(until=lambda e: sum(1 for line in e if line["error"] == "no_healthy_upstream") >= 5)
    refusals = [line for line in lines if line["error"] == "no_healthy_upstream"]
    assert len(refusals) == 5
    for line in refusals:
        assert line["status"] == 503 and line["upstream"] is None and line["upstream_status"] is None
        assert line["backend_id"] in ("primary", "secondary")
    series = 'gatewayd_requests_total{route="api",status_class="5xx",error="no_healthy_upstream"}'
    text = scrape_until(gw, lambda t: sample(t, series) == 5)
    assert sample(text, series) == 5
    assert sample(text, 'gatewayd_upstream_responses_total{backend="primary",status_class="error"}') is None
    assert sample(text, 'gatewayd_upstream_responses_total{backend="secondary",status_class="error"}') is None


def test_an_unhealthy_endpoint_recovers_after_healthy_threshold_probes(start_gateway, controlled, port):
    a, b = controlled("a"), controlled("b")
    b.set("down")
    probe = {**FAST_PROBE, "healthy_threshold": 2}
    gw = start_gateway(make_config(port, [with_health(backend("pool", a.address, b.address), active=probe)]))
    scrape_until(gw, lambda t: gauge(t, "pool", b.address) == 0.0)
    b.set("ok")
    started = time.monotonic()
    text = scrape_until(gw, lambda t: gauge(t, "pool", b.address) == 1.0)
    assert gauge(text, "pool", b.address) == 1.0
    # Two successful probes about a second apart (interval x U[0.9, 1.1]), plus scheduling slack.
    assert time.monotonic() - started <= 6.0
    recovered = wait_for(lambda: events(gw, "endpoint_recovered", endpoint=b.address))
    assert recovered[0]["level"] == "info"
    assert (recovered[0]["backend"], recovered[0]["reason"]) == ("pool", "active")
    with httpx.Client(timeout=10) as client:
        assert {get(client, gw, f"/api/{i}").json()["upstream"] for i in range(6)} == {"a", "b"}


def test_a_flapping_endpoint_is_ejected_for_longer_each_time(start_gateway, controlled, port):
    steady, flappy = controlled("steady"), controlled("flappy")
    pool = with_health(
        backend("pool", steady.address, flappy.address),
        passive={"consecutive_failures": 1, "ejection_ms": 1000, "max_ejection_ms": 8000},
    )
    gw = start_gateway(make_config(port, [pool]))
    deadline = time.monotonic() + 20
    toggle_at = time.monotonic()
    broken = False
    with httpx.Client(timeout=10) as client:
        while time.monotonic() < deadline and len(events(gw, "endpoint_ejected", endpoint=flappy.address)) < 3:
            if time.monotonic() >= toggle_at:
                broken = not broken
                flappy.set("reset" if broken else "ok")
                toggle_at += 1.5
            get(client, gw, "/api/flap")
            time.sleep(0.02)
    ejected = events(gw, "endpoint_ejected", endpoint=flappy.address)[:3]
    # Each ejection comes less than max_ejection_ms after the last recovery, so n keeps growing.
    assert [e["ejections"] for e in ejected] == [1, 2, 3], ejected
    for k, e in enumerate(ejected):
        schedule = min(1000 * 2**k, 8000)
        assert round(schedule * 0.9) <= e["ejection_ms"] <= min(round(schedule * 1.1), 8000), ejected


@pytest.mark.parametrize("with_healthy", [True, False])
def test_a_half_open_endpoint_admits_exactly_half_open_requests(start_gateway, controlled, port, with_healthy):
    flaky = controlled("flaky")
    others = [controlled("steady")] if with_healthy else []
    pool = with_health(
        backend("pool", flaky.address, *(s.address for s in others)),
        passive={"consecutive_failures": 1, "ejection_ms": 2000, "half_open_requests": 1},
    )
    gw = start_gateway(make_config(port, [pool], limits={"max_in_flight": 128}))
    with httpx.Client(timeout=10) as client:
        event = eject_passively(gw, client, flaky)
    # A slow answer keeps the half-open request in flight while the storm arrives.
    flaky.set("ok", delay=2.0)
    time.sleep(event["ejection_ms"] / 1000 + 0.3)
    with httpx.Client(timeout=15, limits=httpx.Limits(max_connections=64)) as client, ThreadPoolExecutor(50) as pool_:
        responses = list(pool_.map(lambda i: get(client, gw, f"/api/storm/{i}"), range(50)))
    assert flaky.requests(prefix="/api/storm") == 1
    statuses = sorted(r.status_code for r in responses)
    if with_healthy:
        assert statuses == [200] * 50
        assert others[0].requests(prefix="/api/storm") == 49
    else:
        assert statuses == [200] + [503] * 49
        assert {r.json()["code"] for r in responses if r.status_code == 503} == {"no_healthy_upstream"}


def test_a_half_open_unit_is_released_at_the_response_head(start_gateway, controlled, port):
    only = controlled("only")
    pool = with_health(backend("pool", only.address), passive={"consecutive_failures": 1, "ejection_ms": 1000, "half_open_requests": 1})
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        event = eject_passively(gw, client, only)
        time.sleep(event["ejection_ms"] / 1000 + 0.3)
        # The half-open request streams its body slowly and the client reads only the head.
        with client.stream("GET", f"{gw.url}/api/drip?chunks=5&gap_ms=600", headers=HOST) as slow:
            assert slow.status_code == 200
            second = get(client, gw, "/api/after")
            assert second.status_code == 200, second.text
            slow.read()
    assert wait_for(lambda: events(gw, "endpoint_recovered", endpoint=only.address, reason="passive"))


def test_max_ejected_percent_keeps_the_oldest_ejected_endpoint_in_traffic(start_gateway, controlled, port):
    servers = [controlled(f"e{i}") for i in range(4)]
    pool = with_health(
        backend("pool", *(s.address for s in servers)),
        passive={"consecutive_failures": 1, "ejection_ms": 60000},
        max_ejected_percent=50,
    )
    gw = start_gateway(make_config(port, [pool]))
    with httpx.Client(timeout=10) as client:
        for server in servers[1:]:
            eject_passively(gw, client, server)
        responses = [get(client, gw, f"/api/after/{i}") for i in range(20)]
    # cap = floor(4 x 50 / 100) = 2: of e1, e2, e3 the oldest ejected (e1) takes traffic again.
    assert [r.status_code for r in responses] == [200] * 20
    assert {r.json()["upstream"] for r in responses} == {"e0", "e1"}
    assert servers[2].requests(prefix="/api/after") == 0 and servers[3].requests(prefix="/api/after") == 0
    status, body = gw.admin("GET", "/v1/status")
    assert status == 200
    assert body["upstream_health"] == [{"backend": "pool", "endpoints": 4, "healthy": 1, "half_open": 0, "ejected": 3, "excluded": 2}]
    text = gw.metrics()
    assert gauge(text, "pool", servers[1].address) == 0.0, "returned by the cap, still reported unhealthy"
    assert gauge(text, "pool", servers[0].address) == 1.0


def test_post_and_patch_are_never_replayed(start_gateway, controlled, port):
    broken, healthy = controlled("broken"), controlled("healthy")
    broken.set("reset")
    config = make_config(port, [with_health(backend("pool", broken.address, healthy.address), passive={"consecutive_failures": 3, "ejection_ms": 60000})])
    config["spec"]["routes"][0]["matches"][0]["methods"].append("PATCH")
    gw = start_gateway(config)
    results = []
    with httpx.Client(timeout=10) as client:
        for i in range(12):
            # POST, POST, PATCH, PATCH, ...: round-robin sends both methods to the resetting endpoint.
            method = "POST" if (i // 2) % 2 == 0 else "PATCH"
            response = client.request(method, f"{gw.url}/api/w{i}", headers=HOST, content=b"x" * 100)
            results.append((method, f"/api/w{i}", response.status_code))
    failed = [(m, p) for m, p, s in results if s == 502]
    assert len(failed) == 3 and {m for m, _ in failed} == {"POST", "PATCH"}, results
    for method, path, status in results:
        if status == 502:
            # Reached the resetting endpoint once, and never the healthy one.
            assert (broken.requests(method, path), healthy.requests(method, path)) == (1, 0), path
        else:
            assert status == 200
            assert (broken.requests(method, path), healthy.requests(method, path)) == (0, 1), path
    last_failure = max(i for i, (_, _, s) in enumerate(results) if s == 502)
    assert all(s == 200 for _, _, s in results[last_failure + 1:]), results
    # Both ejected: refused before anything is sent. A request that meets a pooled connection
    # the reset kills is the stale-connection case: 502, neutral, so allow a few extra.
    healthy.set("reset")
    with httpx.Client(timeout=10) as client:
        for i in range(8):
            client.post(f"{gw.url}/api/h{i}", headers=HOST, content=b"y")
        assert wait_for(lambda: events(gw, "endpoint_ejected", endpoint=healthy.address))
        before = (broken.requests(), healthy.requests())
        refused = [client.request(m, f"{gw.url}/api/z{i}", headers=HOST, content=b"z") for i, m in enumerate(["POST", "PATCH"] * 2)]
    assert [r.status_code for r in refused] == [503] * 4
    assert {r.json()["code"] for r in refused} == {"no_healthy_upstream"}
    assert (broken.requests(), healthy.requests()) == before
```

- [ ] **Step 3: Run the E2E tests**

Run:
```bash
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_upstream_health.py -q
```
Expected: `10 passed` (`test_a_half_open_endpoint_admits_exactly_half_open_requests` runs twice).

- [ ] **Step 4: Mutation check**

Make each change below on its own, rebuild with `cargo build --release --locked -p gatewayd`, run the named test, and revert:
- In `select.rs` `pick`, iterate `view.usable` instead of returning the half-open endpoint first (delete the `for &i in &view.half_open` loop). Expected: `test_a_half_open_endpoint_admits_exactly_half_open_requests[False]` fails (every storm request gets 503). Revert.
- In `snapshot.rs` `pick`, return `Err(NoHealthyUpstream { .. })` right after the first backend's `pick_backend` returns `None`. Expected: `test_a_route_fails_over_to_another_backend_and_answers_503_only_when_all_are_down` fails with 503s on the first 20 requests. Revert.

- [ ] **Step 5: Stability and commit**

Run: `for i in 1 2 3; do $PY -m pytest tests/integration/test_upstream_health.py -q || break; done`
Expected: three green runs.

```bash
git add tests/integration/upstreams.py tests/integration/test_upstream_health.py
git commit -m "Test upstream health end to end: failures, failover, half-open, no replay

A ControlledServer upstream switches between ok, status, reset, hang and
down; the tests cover partial and total failure, recovery, flapping, the
half-open storm and slow client, max_ejected_percent, failover across a
route, and that POST and PATCH are never replayed.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 11: E2E part 2: slow probes, the 64-probe bound, no starvation, probe TLS, h2c, reload

**Files:**
- Modify: `tests/integration/upstreams.py` (`HangServer`)
- Modify: `tests/integration/test_upstream_health.py` (append tests)

**Interfaces:**
- Consumes: Task 10's `ControlledServer` and the helpers in `test_upstream_health.py`; `conftest` fixtures `echo`, `h2c_server`, `ca`; `pki.TestCa`.
- Produces: `upstreams.HangServer()` with `.address`, `.max_open` and `.close()`.

- [ ] **Step 1: Add `HangServer`**

Append to `tests/integration/upstreams.py`:

```python
class HangServer:
    """Accepts connections and never answers, all on one thread: it reads and discards what arrives
    and closes a connection only when its client does. `max_open` is the most connections open at
    once. Each pass handles closed connections before accepting new ones, so a client that closes
    one connection and then opens another is never counted twice (a thread per connection would
    notice the close up to one poll late)."""

    def __init__(self):
        self.port = free_port()
        self.max_open = 0
        self._conns: list[socket.socket] = []
        self._closed = False
        self._sock = socket.socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", self.port))
        self._sock.listen(256)
        self._sock.setblocking(False)
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _run(self) -> None:
        while not self._closed:
            try:
                readable, _, _ = select.select([self._sock, *self._conns], [], [], 0.05)
            except (OSError, ValueError):
                return
            for conn in [c for c in readable if c is not self._sock]:
                try:
                    data = conn.recv(65536)
                except BlockingIOError:
                    continue
                except OSError:
                    data = b""
                if not data:
                    self._conns.remove(conn)
                    conn.close()
            if self._sock in readable:
                while True:
                    try:
                        conn, _ = self._sock.accept()
                    except OSError:
                        break
                    conn.setblocking(False)
                    self._conns.append(conn)
            self.max_open = max(self.max_open, len(self._conns))

    def close(self) -> None:
        self._closed = True
        self._sock.close()
        for conn in self._conns:
            conn.close()
```

- [ ] **Step 2: Append the probe, starvation, TLS, h2c and reload tests**

In `tests/integration/test_upstream_health.py`, extend the imports:

```python
import threading

from pki import TestCa
from upstreams import ControlledServer, HangServer
```

(the second line replaces `from upstreams import ControlledServer`). Append:

```python
def test_a_hanging_endpoint_is_marked_unhealthy_without_delaying_other_probes(start_gateway, controlled, port):
    slow, steady = controlled("slow"), controlled("steady")
    slow.set("hang")
    steady.set("down")
    probe = {"interval_ms": 1000, "timeout_ms": 1000, "unhealthy_threshold": 1, "healthy_threshold": 1, "path": "/healthz"}
    gw = start_gateway(
        make_config(
            port,
            [with_health(backend("slow", slow.address), active=probe), with_health(backend("steady", steady.address), active=probe)],
        )
    )
    scrape_until(gw, lambda t: gauge(t, "slow", slow.address) == 0.0 and gauge(t, "steady", steady.address) == 0.0)
    ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=slow.address))
    assert ejected[0]["cause"] == "timeout"
    steady.set("ok")
    started = time.monotonic()
    scrape_until(gw, lambda t: gauge(t, "steady", steady.address) == 1.0)
    assert time.monotonic() - started <= 3.5, "the hanging probes did not delay the other backend's schedule"
    count_series = 'gatewayd_upstream_probe_duration_seconds_count{backend="slow"}'
    text = scrape_until(gw, lambda t: (sample(t, count_series) or 0) >= 2)
    count = sample(text, count_series)
    total = sample(text, 'gatewayd_upstream_probe_duration_seconds_sum{backend="slow"}')
    assert total / count == pytest.approx(1.0, abs=0.01), "a timed-out probe is observed at its timeout"
    assert sample(text, 'gatewayd_upstream_probes_total{backend="slow",result="failure"}') >= 2
    assert slow.max_hangs <= 1, "probes of one endpoint never overlap"


def test_at_most_64_probes_run_at_once(start_gateway, echo, port):
    hang = HangServer()
    try:
        probe = {"interval_ms": 5000, "timeout_ms": 5000, "unhealthy_threshold": 1, "path": "/healthz"}
        many = [with_health(backend(f"b{i}", hang.address), active=probe) for i in range(100)]
        gw = start_gateway(make_config(port, [backend("good", echo().address), *many]))
        # The first probes start within 5 s and each holds its slot for 5 s, so the bound is
        # reached in the first round; a second round follows.
        assert wait_for(lambda: hang.max_open >= 64, timeout=20)
        time.sleep(6)
        assert hang.max_open == 64, hang.max_open
        # The gateway keeps serving while every probe slot is taken.
        with httpx.Client(timeout=10) as client:
            assert get(client, gw, "/api/x").status_code == 200
    finally:
        hang.close()


def p99(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[max(0, int(len(ordered) * 0.99) - 1)]


def route_latencies(gw, n: int = 300) -> list[float]:
    latencies = []
    with httpx.Client(timeout=10) as client:
        get(client, gw, "/api/warm")
        for i in range(n):
            started = time.perf_counter()
            response = get(client, gw, f"/api/{i}")
            latencies.append(time.perf_counter() - started)
            assert response.status_code == 200, response.text
    return latencies


def test_a_fully_ejected_backend_with_hanging_probes_does_not_starve_a_healthy_route(start_gateway, echo, port):
    up = echo()
    hang = HangServer()
    try:
        gw = start_gateway(make_config(port, [backend("good", up.address)]))
        baseline = p99(route_latencies(gw))
        # Route B on a backend of 64 endpoints that all hang: their probes hold every probe slot.
        probe = {"interval_ms": 5000, "timeout_ms": 5000, "unhealthy_threshold": 1, "path": "/healthz"}
        config = make_config(port, [backend("good", up.address), with_health(backend("bad", *([hang.address] * 64)), active=probe)])
        route_b = json.loads(json.dumps(config["spec"]["routes"][0]))
        route_b["id"] = "b"
        route_b["matches"][0]["path"]["value"] = "/b"
        route_b["action"]["backend_refs"] = [{"backend_id": "bad", "weight": 1}]
        config["spec"]["routes"].append(route_b)
        gw.write_config(config)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        assert wait_for(lambda: gw.admin("GET", "/v1/status")[1]["upstream_health"] == [
            {"backend": "bad", "endpoints": 64, "healthy": 0, "half_open": 0, "ejected": 64, "excluded": 64}
        ], timeout=30)
        # Equal addresses share one gauge row: the number of usable endpoints among them.
        assert gauge(gw.metrics(), "bad", hang.address) == 0.0
        stop = threading.Event()
        refused: list[int] = []

        def hammer() -> None:
            with httpx.Client(timeout=10) as client:
                while not stop.is_set():
                    refused.append(client.get(f"{gw.url}/b/x", headers=HOST).status_code)

        thread = threading.Thread(target=hammer, daemon=True)
        thread.start()
        try:
            after = p99(route_latencies(gw))
        finally:
            stop.set()
            thread.join(timeout=10)
        assert refused and set(refused) == {503}
        # 2x the baseline, plus 5 ms for scheduler noise on CI.
        assert after <= 2 * baseline + 0.005, f"p99 {after * 1000:.1f} ms, baseline {baseline * 1000:.1f} ms"
        assert hang.max_open <= 64
    finally:
        hang.close()


@pytest.mark.parametrize("case", ["untrusted_ca", "wrong_name", "trusted"])
def test_probes_verify_the_upstream_certificate_and_name(start_gateway, echo, ca, tmp_path, port, case):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    trust = TestCa(tmp_path, name="Other CA").ca_file if case == "untrusted_ca" else ca.ca_file
    name = "other.upstream.test" if case == "wrong_name" else "echo.upstream.test"
    tls = {"enabled": True, "server_name": name, "ca_file": str(trust)}
    # A TCP+TLS probe for the failing cases, an HTTP probe over TLS for the trusted one.
    probe = {"interval_ms": 1000, "timeout_ms": 1000, "unhealthy_threshold": 1, **({"path": "/healthz"} if case == "trusted" else {})}
    gw = start_gateway(make_config(port, [with_health(backend("secure", up.address, tls=tls), active=probe)]))
    # No request traffic at all: only the probes see the certificate.
    if case == "trusted":
        text = scrape_until(gw, lambda t: (sample(t, 'gatewayd_upstream_probes_total{backend="secure",result="success"}') or 0) >= 2)
        assert gauge(text, "secure", up.address) == 1.0
        assert not events(gw, "endpoint_ejected")
    else:
        text = scrape_until(gw, lambda t: gauge(t, "secure", up.address) == 0.0)
        assert gauge(text, "secure", up.address) == 0.0
        ejected = wait_for(lambda: events(gw, "endpoint_ejected", endpoint=up.address))
        assert (ejected[0]["reason"], ejected[0]["cause"]) == ("active", "tls")
    assert gw.access_log(until=lambda e: False, timeout=0.5) == []


def test_an_http2_backend_is_probed_over_h2c(start_gateway, h2c_server, port):
    pool = with_health(backend("h2", h2c_server.address, protocol="HTTP2"), active=FAST_PROBE)
    gw = start_gateway(make_config(port, [pool]))
    text = scrape_until(gw, lambda t: (sample(t, 'gatewayd_upstream_probes_total{backend="h2",result="success"}') or 0) >= 2)
    assert gauge(text, "h2", h2c_server.address) == 1.0


def test_reload_keeps_ejection_state_unless_the_health_block_changes(start_gateway, controlled, port):
    a, b = controlled("a"), controlled("b")
    config = make_config(port, [with_health(backend("pool", a.address, b.address), passive={"consecutive_failures": 1, "ejection_ms": 60000})])
    gw = start_gateway(config)
    with httpx.Client(timeout=10) as client:
        eject_passively(gw, client, b)
        # Only a weight and a route change: the ejection survives, with no state_reset.
        changed = json.loads(json.dumps(config))
        changed["spec"]["backends"][0]["endpoints"][0]["weight"] = 3
        changed["spec"]["routes"][0]["matches"][0]["methods"].append("DELETE")
        gw.write_config(changed)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        assert {get(client, gw, f"/api/k{i}").json()["upstream"] for i in range(8)} == {"a"}
        assert not events(gw, "state_reset", kind="upstream_health")
        assert gw.admin("GET", "/v1/status")[1]["upstream_health"][0]["ejected"] == 1
        # A changed passive block resets both endpoints of the backend; b takes traffic again.
        reset = json.loads(json.dumps(changed))
        reset["spec"]["backends"][0]["health"]["passive"]["ejection_ms"] = 59000
        gw.write_config(reset)
        assert gw.admin("POST", "/v1/reload")[0] == 200
        assert wait_for(lambda: len(events(gw, "state_reset", kind="upstream_health")) >= 2)
        lines = events(gw, "state_reset", kind="upstream_health")
        assert sorted(line["endpoint"] for line in lines) == sorted([a.address, b.address])
        assert {line["id"] for line in lines} == {"pool"} and {line["level"] for line in lines} == {"info"}
        assert "b" in {get(client, gw, f"/api/r{i}").json()["upstream"] for i in range(8)}


def test_removing_a_backend_stops_its_probes_once_the_old_generation_drained(start_gateway, echo, controlled, port):
    up, watched = echo(), controlled("watched")
    gw = start_gateway(make_config(port, [backend("good", up.address), with_health(backend("watched", watched.address), active=FAST_PROBE)]))
    assert wait_for(lambda: watched.requests("GET", "/healthz") >= 2)
    gw.write_config(make_config(port, [backend("good", up.address)]))
    assert gw.admin("POST", "/v1/reload")[0] == 200
    # Generation 1 is pinned by nothing, so the janitor drops it within a tick.
    assert wait_for(lambda: events(gw, "generation_drained", generation=1))
    time.sleep(1.0)
    count = watched.requests("GET", "/healthz")
    time.sleep(3.0)
    assert watched.requests("GET", "/healthz") == count, "probes stopped within 1 s of the drain"
```

- [ ] **Step 3: Run the E2E suite**

Run:
```bash
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration/test_upstream_health.py -q
```
Expected: `19 passed`: the 10 from Task 10, plus `test_a_hanging_endpoint_is_marked_unhealthy_without_delaying_other_probes`, `test_at_most_64_probes_run_at_once`, `test_a_fully_ejected_backend_with_hanging_probes_does_not_starve_a_healthy_route`, `test_probes_verify_the_upstream_certificate_and_name` ×3, `test_an_http2_backend_is_probed_over_h2c`, `test_reload_keeps_ejection_state_unless_the_health_block_changes` and `test_removing_a_backend_stops_its_probes_once_the_old_generation_drained`.

- [ ] **Step 4: Mutation check**

Make each change below on its own, rebuild, run the named test, and revert:
- `MAX_PROBES_IN_FLIGHT = 65` in `registry.rs`. Expected: `test_at_most_64_probes_run_at_once` fails (`65`).
- In `probe.rs` `peer`, pass `String::new()` as the SNI. That makes Pingora skip verification. Expected: `test_probes_verify_the_upstream_certificate_and_name[untrusted_ca]` and `[wrong_name]` fail (the gauge stays 1).
- In `reload.rs`, delete `self.health.add(snapshot.probe_targets());`. Expected: `test_a_fully_ejected_backend_with_hanging_probes_does_not_starve_a_healthy_route` fails (the new backend is never probed, so `ejected` stays 0).

- [ ] **Step 5: Whole suite, stability, commit**

Run:
```bash
$PY -m pytest tests/integration -q
for i in 1 2 3; do $PY -m pytest tests/integration/test_upstream_health.py -q || break; done
```
Expected: the whole E2E suite passes, `test_upstream_retry.py` included and unchanged, and three green runs of the health suite.

```bash
git add tests/integration/upstreams.py tests/integration/test_upstream_health.py
git commit -m "Test upstream health probes end to end: timeouts, the 64 bound, TLS, reload

Slow probes, the 64-probe bound against a single-threaded hanging
upstream, no starvation of a healthy route, probe TLS verification, h2c
probes, carry-over and reset across reloads, and probes ending once a
removed backend's generation drained.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 12: README, example notes, plan boxes and acceptance evidence; final verification

**Files:**
- Modify: `README.md`
- Modify: `examples/standalone/README.md`
- Modify: `docs/IMPLEMENTATION_PLAN.md` (E3 boxes)
- Modify: `docs/ACCEPTANCE_MATRIX.md` (FR-36 row)

**Interfaces:**
- Consumes: everything above.
- Produces: documentation that states exactly what is enforced, with no new `NOT_ENFORCED` claim.

- [ ] **Step 1: Status table**

In `README.md`, insert this row directly after the `| Upstream retries: off, with one exception: ...` row:

```markdown
| Upstream health: optional `backends[].health` with active probes (TCP or TLS connect, or HTTP `GET` with an `expected_status` range; healthy and unhealthy thresholds; one `upstream-health` thread, at most 64 probes at once) and passive outlier detection (consecutive real-traffic failures, ejection doubling up to `max_ejection_ms` with ±10 % jitter, a half-open budget), and `max_ejected_percent`. A route skips a backend with no usable endpoint and answers 503 `no_healthy_upstream` only when every backend is down. No retry is added. See [Upstream health](#upstream-health) | Implemented (E3) |
```

In the `| Gateway errors ...` row, replace

```text
503 `overloaded`, 504;
```

with

```text
503 `overloaded` and `no_healthy_upstream` (E3), 504;
```

In the `| Metrics: ...` row, replace `access-log drops, upstream retries, JWT/rate-limit/Lua outcomes` with `access-log drops, upstream retries, upstream health (ejections, probes, endpoint gauge), JWT/rate-limit/Lua outcomes`.

- [ ] **Step 2: Metrics table and access log**

Insert after the row that starts with ``| `gatewayd_upstream_retries_total` |``:

```markdown
| `gatewayd_upstream_endpoint_healthy` | gauge | `backend`, `endpoint` | 1 when an endpoint of a backend with `health` is usable, 0 when it is unhealthy, ejected or half-open; an endpoint given traffic only because of `max_ejected_percent` still reports 0. `endpoint` is the configured `address`; endpoints written with the same address share one series whose value is the number of usable ones among them. Read from the active generation at scrape time. Past the 1024-series cap, the remaining endpoints fold into one `{backend="_other",endpoint="_other"}` series counting the usable ones. |
| `gatewayd_upstream_ejections_total` | counter | `backend`, `reason` | Endpoints taken out of traffic: `reason` is `active` (probe failures reached `unhealthy_threshold`) or `passive` (real-traffic failures reached `consecutive_failures`, or a half-open request failed). |
| `gatewayd_upstream_probe_duration_seconds` | histogram | `backend` | Duration of each active probe that ran; a timed-out probe is observed at `timeout_ms`. Buckets 5 ms to 30 s. |
| `gatewayd_upstream_probes_total` | counter | `backend`, `result` | Active probes by `result`: `success`, `failure`, or `skipped` when none of the 64 probe slots was free within `interval_ms`. A skipped round never changes health. |
```

Replace the access-log row

```text
| `error` | Gateway error code, or null when the upstream answered normally. |
```

with:

```markdown
| `error` | Gateway error code, or null when the upstream answered normally. `no_healthy_upstream` (503) means no backend of the route had a usable endpoint: nothing was sent upstream, `backend_id` is the backend the route's weighted pick chose first, and `upstream` is null. |
```

- [ ] **Step 3: The "Upstream health" section**

Insert before `### Reload and admin socket`:

````markdown
### Upstream health

A backend may have an optional `health` block. A backend without one behaves exactly as before. `health` needs `active`, `passive` or both:

```json
"health": {
  "active":  { "interval_ms": 5000, "timeout_ms": 1000, "healthy_threshold": 2, "unhealthy_threshold": 3,
               "path": "/healthz", "expected_status": { "min": 200, "max": 399 }, "host": "api.internal" },
  "passive": { "consecutive_failures": 5, "ejection_ms": 30000, "max_ejection_ms": 300000, "half_open_requests": 1 },
  "max_ejected_percent": 100
}
```

| Field | Range | Default | Meaning |
|---|---|---|---|
| `active.interval_ms` | 1000–300000 | 5000 | Pause between the end of one probe and the start of the next, before jitter. |
| `active.timeout_ms` | 100–60000, at most `interval_ms` | 1000 | Bound on one whole probe: connect, TLS, request, response head. |
| `active.healthy_threshold` / `unhealthy_threshold` | 1–10 | 2 / 3 | Consecutive probe successes that make an unhealthy endpoint healthy, and failures that make a healthy one unhealthy. |
| `active.path` | `/` then visible ASCII except `#`, at most 256 characters | absent | Present: HTTP probe `GET path`. Absent: TCP connect probe (plus the TLS handshake on a TLS backend). |
| `active.expected_status.min` / `.max` | 100–599, `min <= max` | 200 / 399 | Statuses that count as success; ignored without `path`. |
| `active.host` | DNS name or IPv4 address, optional port | see below | `Host` of the HTTP probe. It never changes SNI or the verified name. |
| `passive.consecutive_failures` | 1–100 | 5 | Consecutive real-traffic failures that eject the endpoint. |
| `passive.ejection_ms` / `max_ejection_ms` | 1000–3600000, `ejection_ms <= max_ejection_ms` | 30000 / 300000 | Base ejection time, and the cap of the doubled time. |
| `passive.half_open_requests` | 1–100 | 1 | Real requests admitted once an ejection has expired. |
| `max_ejected_percent` | 0–100 | 100 | Most endpoints, as a percentage rounded down, that may be left out of traffic at once. 0: state is tracked and reported but traffic never avoids an endpoint. |

- **Start.** A new endpoint starts healthy: at startup, when a reload adds it, and when a reload resets it. A reload or restart therefore never answers 503 while the first probes run.
- **Active probes.**
  - One process-wide `upstream-health` thread probes every endpoint of every backend with `active`, at most 64 at once. The first probe of an endpoint starts at a random point within its first `interval_ms`; each next one starts `interval_ms` × 0.9 to 1.1 after the previous one finished.
  - A probe uses the address resolved when the configuration was loaded (no DNS) and a fresh connection that is never shared with requests. It bypasses policies, plugins, `max_in_flight`, the access log and `requests_total`.
  - An HTTP probe sends `GET path` with `User-Agent: zaaf-gracia-health/<version>` and no body: HTTP/1.1 with `Connection: close` for an `HTTP1` backend, HTTP/2 (h2 over TLS, h2c in plaintext) for an `HTTP2` backend. It reads the response head and never the body; an HTTP/1.1 head may be at most 8 KiB.
  - `Host` is `active.host`, else the backend's `tls.server_name`, else the endpoint's `address` as written.
  - On a TLS backend the probe verifies the certificate chain (`ca_file` or the system store) and the name `server_name`, always.
  - A probe that cannot get one of the 64 slots within `interval_ms` is skipped (counted as `skipped`; health does not change).
- **Passive detection.**
  - Each request on a backend with `passive` records one outcome, for its final try:
    - success: a response head with status 100 to 499;
    - failure: a 5xx head, or `upstream_unavailable`, `upstream_tls` or `upstream_timeout`;
    - neither: `deadline_exceeded`, `upstream_invalid`, a client that went away, an error after the head, and a try that ended with the stale pooled-connection signal (see [Upstream retries](#upstream-retries)).
  - `consecutive_failures` failures in a row eject the endpoint for `min(ejection_ms × 2^(n−1), max_ejection_ms)` × 0.9 to 1.1, never more than `max_ejection_ms`. `n` counts the ejections, and starts over once the endpoint has stayed healthy for `max_ejection_ms`.
  - When the time is up, the endpoint is half-open: the next `half_open_requests` requests go to it (before any other endpoint), and the first outcome decides. A success makes it healthy; a failure ejects it again with `n + 1`. The outcome is fixed at the response head, so a slow client or a long stream never holds a half-open slot.
- **Selection.**
  - Traffic avoids an endpoint that is unhealthy, ejected, or half-open with no slot left, and is shared by weighted round-robin among the rest.
  - If more endpoints than `max_ejected_percent` allows are out, the ones out the longest take normal traffic again. Their health state does not change, and their outcomes are not recorded.
  - A backend with no endpoint left is skipped by the route, whose weights are then shared among its other backends. Only when every backend of the route is down does the request get 503 `no_healthy_upstream`, before anything is sent upstream.
  - None of this is a retry: E3 adds no retry, and the only retry stays the one in [Upstream retries](#upstream-retries).
- **Reload.**
  - Health settings are hot. An endpoint keeps its state (counters, ejection, `n`, probe) across a reload when all of these are unchanged: its backend id, its `address` as written (two equal addresses are told apart by their order), its resolved address, the backend's protocol and TLS settings including the contents of `ca_file`, and the backend's `health` block. The weight is not part of it.
  - Otherwise the endpoint starts healthy and, if its backend had `health` before, one `{"event":"state_reset","kind":"upstream_health","id":"<backend>","endpoint":"<address>"}` line is logged. A new backend, or one that gains or loses `health`, is not a reset.
  - Probes of a removed endpoint stop within a second of the last generation that had it being dropped.
- **Events.**
  - `endpoint_ejected` (`warn`) carries `backend`, `endpoint`, `reason` (`active` or `passive`) and `cause` (`connect`, `timeout`, `tls`, `status` for a probe, `status_5xx` for a request). A passive ejection adds `ejection_ms` (after jitter) and `ejections` (`n`).
  - `endpoint_recovered` (`info`) carries `backend`, `endpoint` and `reason`.
  - Entering half-open, and a probe that changes nothing, log nothing.
- **Status.** `/v1/status` has `upstream_health`: per backend with `health`, the counts `endpoints`, `healthy`, `half_open`, `ejected` (unhealthy or ejected) and `excluded` (given no traffic after `max_ejected_percent`), without addresses. `gatewayd status` prints one line per backend. Upstream health never changes `/health/ready`.

`examples/standalone/gateway-health.json` is a servable example.
````

- [ ] **Step 4: Startup, reload, logs and limitations**

Append to the bullet list under `### Startup, readiness and failure behaviour`, after the JWT bullet:

```markdown
- One process-wide `upstream-health` thread starts with `serve`, idle when no backend has `health.active`. If it cannot be created, `serve` exits 3 with `HEALTH_UNAVAILABLE`.
```

In the "State carried over (V6b)" table, insert this row before `| Round-robin positions and resolved DNS addresses | ...`, with the same two-space indent as the other rows:

```markdown
  | Upstream health of an endpoint (E3) | the same backend id, `address` as written and position among equal addresses, resolved address, backend protocol, TLS settings (including the `ca_file` contents) and `health` block; a weight change keeps it | the endpoint starts healthy and logs `state_reset` with `kind` `upstream_health`, `id` the backend id and `endpoint` its address, when its backend already had `health` |
```

Replace

```text
The first three rows are reported with a `state_reset` event (see Logs); the last row is not.
```

with

```text
The first four rows are reported with a `state_reset` event (see Logs); the last row is not.
```

In the **Logs.** bullet, replace

```text
"kind":"rate_limit"|"jwks"|"lua_pool","id":...}` line (`id` is the policy id, or `lua_executor` for the Lua executor;
```

with

```text
"kind":"rate_limit"|"jwks"|"lua_pool"|"upstream_health","id":...}` line (`id` is the policy id, `lua_executor` for the Lua executor, or the backend id for `upstream_health`, whose line also has `endpoint`, the configured address;
```

In the admin socket **Endpoints** bullet, replace

```text
the last reload, enforced capabilities)
```

with

```text
the last reload, enforced capabilities, and `upstream_health`: per backend with `health`, `endpoints`, `healthy`, `half_open`, `ejected` and `excluded`, never addresses)
```

Append to `### Known limitations`, after the last bullet:

```markdown
- Upstream health is per node. N gateway nodes send N times the probe load, and may briefly disagree about an endpoint. Probes of an endpoint behind a load balancer test the balancer, not an instance.
- A new or reset endpoint starts healthy (optimistic start), so a dead one gets traffic until detection trips: with active probes only, for at most `unhealthy_threshold × (interval_ms + timeout_ms)`; with passive detection, for `consecutive_failures` failed requests.
- Passive detection treats `upstream_invalid` and errors after the response head as neither success nor failure, so an endpoint that answers garbage is ejected only by active HTTP probes.
- The 8 KiB probe head cap applies to HTTP/1.1 probes. An HTTP/2 probe's head is bounded by HTTP/2's header-list limit instead.
- Health checks use HTTP or TCP/TLS; the gRPC health-checking protocol (`grpc.health.v1`) is not supported. Balancing is weighted round-robin only, and there is no retry to another endpoint.
```

- [ ] **Step 5: Example notes, plan boxes and acceptance evidence**

Append to `examples/standalone/README.md`:

```markdown
## gateway-health.json — upstream health (E3)

`gateway-health.json` menambahkan blok `health` pada backend `echo` dengan dua endpoint (127.0.0.1:9000 dan 127.0.0.1:9001):
- probe aktif `GET /healthz` setiap 5 detik (timeout 1 detik; tidak sehat setelah 3 kegagalan, sehat kembali setelah 2 keberhasilan);
- deteksi pasif: eject setelah 5 kegagalan berturut-turut, selama 30 detik yang berlipat ganda hingga 300 detik, dengan 1 request half-open;
- `max_ejected_percent: 50`, sehingga paling sedikit satu endpoint selalu menerima trafik.

Endpoint yang tidak menjawab `/healthz` dengan status 200–399 dianggap tidak sehat. Lihat bagian "Upstream health" di [README utama](../../README.md).
```

In `docs/IMPLEMENTATION_PLAN.md`, section `### E3 — upstream health, ejection dan circuit breaker`, change the three `- [ ]` to `- [x]` and add after the third bullet:

```markdown
Bukti (E3, Desember 2026): spec `docs/superpowers/specs/2026-12-14-upstream-health-e3-design.md`, plan `docs/superpowers/plans/2026-12-14-upstream-health-e3.md`. Unit test `crates/gateway-runtime/src/health/{state,select,registry,probe}.rs` (state machine dengan clock dan jitter injeksi, cap, half-open, scheduler 64 probe) dan `crates/gateway-runtime/tests/health.rs` (failover backend, carry-over). E2E `tests/integration/test_upstream_health.py`. `tests/integration/test_upstream_retry.py` lulus tanpa perubahan.
```

In `docs/ACCEPTANCE_MATRIX.md`, replace the FR-36 row with:

```markdown
| FR-36 | E3 | Probe/half-open cap, fail/eject/recover, flapping/slow backend, all unavailable 503 dan zero implicit POST replay. **Bukti E3:** unit `crates/gateway-runtime/src/health/{state,select,registry,probe}.rs`, `crates/gateway-runtime/tests/health.rs`; E2E `tests/integration/test_upstream_health.py` (half-open storm, flapping, slow probe, batas 64 probe, failover backend, 503 `no_healthy_upstream`, tanpa replay POST/PATCH) |
```

- [ ] **Step 6: Final verification**

Run:
```bash
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
$PY -m pytest tests/integration -q
git diff main -- tests/integration/test_upstream_retry.py
(cd apps/web-console && pnpm check:types && pnpm typecheck && pnpm lint && pnpm test)
./target/release/gatewayd check --config examples/standalone/gateway-health.json
```
Expected:
- every command passes;
- `git diff main -- tests/integration/test_upstream_retry.py` prints nothing;
- `gatewayd check` reports the example valid (exit 0).

Check each README claim against the code: `MAX_PROBES_IN_FLIGHT` (64), `MAX_PROBE_HEAD_BYTES` (8192), the default values in `compile_health`, the event field names in `health::report`, the metric names and HELP strings in `metrics.rs`, and the `/v1/status` keys in `admin.rs`.

- [ ] **Step 7: Commit**

```bash
git add README.md examples/standalone/README.md docs/IMPLEMENTATION_PLAN.md docs/ACCEPTANCE_MATRIX.md
git commit -m "Document upstream health: configuration, behaviour, metrics and limits

Status row, the Upstream health section, metrics and access-log rows,
carry-over and state_reset, /v1/status fields, known limitations, the
example notes, E3 plan boxes and FR-36 evidence.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## Self-review against the spec

**Spec coverage** (spec section → task):

- **§1 Decisions.**
  - Detection: Tasks 2, 3, 5, 6 and 7. Contract and console types: Task 1.
  - Initial state healthy: Task 2 (`a_new_endpoint_starts_healthy`) and Task 4 (new or reset states built healthy).
  - All excluded → 503 before any I/O: Tasks 4 and 7, and Task 10 (`..._answers_503_only_when_all_are_down`).
  - Route backend weights (owner amendment): Task 4 (`weights_are_renormalised_...`, `a_backend_without_a_usable_endpoint_is_skipped_...`) and Task 10.
  - Retry unchanged: Task 7 Step 6, Task 10 (`test_post_and_patch_are_never_replayed`), Task 11 Step 5 and Task 12 Step 6.
  - Probe thread and the 64 bound: Tasks 5, 9 and 11. Reload: Tasks 4, 9 and 11. Probe metric: Task 8. `/v1/status`: Task 9.
  - Readiness: untouched. Task 9 changes nothing in `ready`, and the README says so (Task 12).
- **§2 Schema.** Every field, bound, default and error row is in Task 1. Range, length and pattern are in `structure.rs`, the four cross-field rules in `compile.rs`, defaults resolved in `CompiledHealth`, and `host` lowercased.
- **§3 Scheduler.**
  - Thread, fatal start: Tasks 5 and 9. Tasks, `Weak`, cancel and end within 1 s: Task 2 (cancel receiver) and Task 5 (two tests), and E2E Task 11 (`test_removing_a_backend_...`).
  - Bound and skip: Task 5 (unit) and Task 11 (E2E). Jitter: Task 5 (`probe_loop`) and Task 2 (`SplitMix`). Isolation per probe: Task 5, and Task 11 (`test_a_hanging_endpoint_...`).
  - Resolved address and Host rule: Task 9 (`probe_targets_follow_the_host_rule_...`).
  - Connection, HTTP/1.1, 8 KiB, HTTP/2: Task 6, and Task 11 (h2c). TLS: Task 6 and Task 11. Outcome causes: Task 6 (`connect_cause`) and Task 2 (`Cause`).
- **§4.1 State machine:** Task 2, with every rule unit-tested on an injected clock and jitter.
- **§4.2 Selection:** Task 3 (half-open first, weighted round-robin, cached view) and Task 4 (route skip).
- **§4.3 Cap and 503:** Task 3 (oldest first, ties, returned endpoints not recorded, 503 only at cap = N) and Task 10.
- **§4.4 Host:** Task 9.
- **§5 Passive outcomes:** Task 7, with the table and the stale-signal cases unit-tested. Tickets: Task 3. E2E: Task 10, including the slow client, and the reset-on-pooled-connection case inside `test_post_and_patch_are_never_replayed`.
- **§6 Reload:** key, carry-over and resets in Task 4. Event line with `endpoint`: Task 4. Registration only after publish, and a refused candidate never probing: Task 9. E2E: Task 11.
- **§7 Observability:** families, gauge fold and cardinality in Task 8. Events in Task 5 (`report`). Gauge registration and `/v1/status` in Task 9. Access log and metrics for the 503 in Task 10.
- **§8 Testing.**
  - Unit list: Tasks 1, 2, 3, 4, 5 and 7.
  - E2E list: partial failure active and passive (Task 10); total failure (Task 10, failover test); recovery and flapping (Task 10); slow probes (Task 11); scheduler bound (Task 11); half-open storm both ways (Task 10); slow client (Task 10); `max_ejected_percent: 50` (Task 10); no starvation (Task 11); no replay (Task 10); probe TLS (Task 11); reload, all three cases (Task 11).
- **§9 Files.**
  - All are covered. `server.rs` needs no change: the thread starts in `serve.rs` like `JwksRefreshers`. The status text lives in `admin_client.rs` (decision 9).
  - `IMPLEMENTATION_PLAN.md` and `ACCEPTANCE_MATRIX.md`: Task 12.
- **§10 Risks and verifications.** The risks are README limitations in Task 12. The "verify before coding" items are answered under "Pingora 0.9.1 facts" above. The out-of-scope list is respected: no new retry, weighted round-robin only, no `grpc.health.v1`, no console forms.
- **§11 Definition of done:**
  - Task 12 Step 6 runs fmt, clippy, every Rust test, the whole E2E suite, the console checks, the `test_upstream_retry.py` no-diff check and the example.
  - CI's `rust.yml` already runs `tests/integration`.
  - The `local-console` workflow runs the updated real-gateway status test.

**Placeholder scan.** No step says "TBD", "add appropriate error handling", "similar to Task N" or "write tests for the above". Every code step shows its code. Every run step gives the command and the expected result.

**Type consistency.** Checked across tasks:
- `EndpointState::{record_probe, record_passive, take_half_open, return_half_open, take_probe_cancel, view, status, admission}` (Task 2), as used in Tasks 3, 4, 5 and 9.
- `HealthSelector::{new, states, pick, status, gauge}` and `HealthTicket::record -> Option<(Arc<EndpointState>, Transition)>` (Task 3), as used in Tasks 4 and 7.
- `UpstreamHealth::{carry_over, backend, status, gauge}` (Task 4), as used in Task 9.
- `Snapshot::pick -> Result<Upstream, NoHealthyUpstream>` (Task 4), as used in Task 7.
- `Snapshot::prepare_after` returning three values (Task 4), as used in `generation.rs` and `tests/health.rs`.
- `ProbeTarget` fields (Task 5), as built in Task 9 and read in Task 6.
- `HealthProbes::{start_with, start, add, live}` (Tasks 5 and 6), as used in Task 9.
- `Telemetry::{upstream_ejection, upstream_probe}` (Task 5), with the matching `Metrics` methods (Task 8).
- `register_pair_gauge`'s row type `Vec<((String, String), f64)>` (Task 8) equals `UpstreamHealth::gauge`'s (Task 4).
- `Reset::endpoint` (Task 4).
- `NO_HEALTHY_UPSTREAM` (Task 7).

