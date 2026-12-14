# ZAAF Gracia — E3: upstream health, ejection and circuit breaker (M1.1, v0.2)

Date: 2026-12-14. Status: design approved by the owner in conversation (2026-12-14); spec written from that design.
Builds on: `main` at cc734e6 (v0.1 + ADR-019 stale-connection retry). Sources: `docs/IMPLEMENTATION_PLAN.md` §8 E3, `docs/PRD.md` FR-36 (and FR-80 for retry), `docs/TECHNICAL_DESIGN.md` §5 and §18, ADR-004/005/010/019, `contracts/config/native-v1alpha1.schema.json` (`$defs/backend`), `crates/gateway-runtime/src/{snapshot,weighted,proxy,generation,reload,jwks_refresh}.rs`, `crates/gateway-policy/src/policy_set.rs` (carry-over), `crates/gateway-telemetry/src/metrics.rs`.
Scope: one sub-project with its own plan, worktree and PR. v0.2 runs two tracks: C1 (control plane, separate spec) and M1.1; within M1.1, E3 ships first and E1 (CORS, transforms, IP policy) follows in its own spec.

## 1. Decisions

| Decision | Choice |
|---|---|
| Detection | Active probes **and** passive outlier detection, each optional per backend. A backend without `health` behaves exactly as today. |
| Contract | Schema change: optional `health` object on `$defs/backend`. `apps/web-console/src/contract/native-config.ts` is regenerated using `pnpm gen:types`; `pnpm check:types` (the console drift check) stays green. No console form changes. |
| Initial state | A new endpoint (startup, new endpoint, or reset by reload) starts **healthy**. A reload or restart never opens a 503 window while the first probes run. |
| All excluded | 503 `no_healthy_upstream`, decided in `upstream_peer` before any upstream I/O, only when **every** backend of the route has no usable endpoint. No retry after a request was sent. |
| Route backend weights | Owner decision 2026-12-14: the weighted backend pick skips a backend with no usable endpoint and picks among the route's remaining backends, with weights renormalised over those that have a usable endpoint. This is selection before any upstream I/O, not a retry, so it is safe for every method. A backend without `health` always counts as usable. A route that lists the same backend more than once is refused at compile time with `DUPLICATE_REFERENCE` (as duplicate policy and plugin refs already are). |
| Retry | E3 adds none. ADR-019 stays exactly as it is. A try that ends with the stale-connection signal is neutral for passive detection (§5). |
| Probe threads | One process-wide `upstream-health` thread with a current-thread tokio runtime (same shape as `jwks-refresh`), never a Pingora worker. At most 64 probes in flight. |
| Reload | V6b carry-over: endpoint state is kept when its key (§6) is unchanged, else reset with a `state_reset` event of the new kind `upstream_health`. |
| Probe metric | Histogram `gatewayd_upstream_probe_duration_seconds{backend}` plus counter `gatewayd_upstream_probes_total{backend,result}` (justification in §7). |
| `/v1/status` | In scope, minimally: per-backend counts only, no addresses (§7). |
| Readiness | Upstream health never changes `/health/ready`. |

## 2. Configuration schema

`$defs/backend` gains an optional `health` property. Every sub-object is `additionalProperties: false`; defaults are applied by `compile_config` and written as `default` annotations in the schema (annotation only; Ajv keeps `useDefaults` off). `health` must contain `active`, `passive` or both (`anyOf` of two `required` clauses).

```json
"health": {
  "active":  { "interval_ms": 5000, "timeout_ms": 1000, "healthy_threshold": 2, "unhealthy_threshold": 3,
               "path": "/healthz", "expected_status": { "min": 200, "max": 399 }, "host": "api.internal" },
  "passive": { "consecutive_failures": 5, "ejection_ms": 30000, "max_ejection_ms": 300000, "half_open_requests": 1 },
  "max_ejected_percent": 100
}
```

| Field (under `/spec/backends/{i}/health`) | Type | Min | Max | Default | Meaning |
|---|---|---|---|---|---|
| `active.interval_ms` | integer | 1000 | 300000 | 5000 | Pause between the end of one probe and the start of the next, before jitter. |
| `active.timeout_ms` | integer | 100 | 60000 | 1000 | Bound on one whole probe: connect, TLS, request, response head. Must be `<= interval_ms`. |
| `active.healthy_threshold` | integer | 1 | 10 | 2 | Consecutive probe successes that turn an unhealthy endpoint healthy. |
| `active.unhealthy_threshold` | integer | 1 | 10 | 3 | Consecutive probe failures that turn a healthy endpoint unhealthy. |
| `active.path` | string | len 1 | len 256 | absent | Present: HTTP probe `GET path`. Absent: TCP connect probe (plus the TLS handshake on a TLS backend). Pattern `^/[!-"$-~]{0,255}$`: starts with `/`, visible ASCII, no space, no `#`. |
| `active.expected_status.min` / `.max` | integer | 100 | 599 | 200 / 399 | Inclusive range of statuses that count as success. `min <= max`. Only meaningful with `path`; allowed but ignored without it (no warning). |
| `active.host` | string | len 1 | len 255 | see §4 | `Host` header of the HTTP probe. Pattern `^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$` (DNS name or IPv4 literal, optional port). Never changes SNI or the verified name. |
| `passive.consecutive_failures` | integer | 1 | 100 | 5 | Consecutive real-traffic failures (§5) that eject the endpoint. |
| `passive.ejection_ms` | integer | 1000 | 3600000 | 30000 | Base ejection time. Must be `<= max_ejection_ms`. |
| `passive.max_ejection_ms` | integer | 1000 | 3600000 | 300000 | Cap of the doubled ejection time. |
| `passive.half_open_requests` | integer | 1 | 100 | 1 | Real requests admitted to an endpoint whose ejection time has elapsed. |
| `max_ejected_percent` | integer | 0 | 100 | 100 | Cap on the share of endpoints excluded from selection (§4.3). 0: state is tracked and reported but traffic never avoids an endpoint. |

**Validation errors** (`{code, pointer, message}`, messages never echo values; pointers below are relative to `/spec/backends/{i}/health`):

| Case | Code | Pointer | Message |
|---|---|---|---|
| Unknown key anywhere in `health` | `UNKNOWN_FIELD` | the key | existing parser message |
| Wrong JSON type | `INVALID_VALUE` | the field | existing parser message |
| `health` with neither `active` nor `passive` | `SCHEMA_VIOLATION` | `/spec/backends/{i}/health` itself | `must set active, passive or both` |
| Integer out of range | `SCHEMA_VIOLATION` | the field | `must be between {min} and {max}` (existing `Checker::range`) |
| `path`/`host` length or pattern | `SCHEMA_VIOLATION` | the field | `length must be between 1 and 256` / `must start with / and contain only visible ASCII characters other than #` / `must be a DNS name or IPv4 address with an optional port` |
| `timeout_ms > interval_ms` | `INVALID_VALUE` | `/active/timeout_ms` | `timeout_ms must not exceed interval_ms` |
| `expected_status.min > max` | `INVALID_VALUE` | `/active/expected_status/min` | `min must not exceed max` |
| `ejection_ms > max_ejection_ms` | `INVALID_VALUE` | `/passive/ejection_ms` | `ejection_ms must not exceed max_ejection_ms` |
| `host` port 0 or above 65535 | `INVALID_VALUE` | `/active/host` | `port must be between 1 and 65535` |

Range, length and pattern checks live in `structure.rs` (so the console's Ajv check and Rust agree); the four cross-field checks live in `compile.rs`, as `jwks_url` does, and reach the console through local Rust validation. `CompiledBackend` gains `health: Option<CompiledHealth>` with every default resolved and `host` lowercased.

## 3. Probe scheduler

Files: `crates/gateway-runtime/src/health/{mod,state,select,probe,registry}.rs`.

- **Thread.** `HealthProbes::start()` at `serve` startup, unconditionally (idle when no backend probes), like `JwksRefreshers::start()`. Failure to build the thread or runtime is fatal: exit 3, code `HEALTH_UNAVAILABLE`. Nothing on the request path waits for a probe.
- **Tasks.** One task per endpoint with `active` health. An endpoint state shared by several generations (carried over) has exactly one task. A task holds its endpoint state by `Weak` and a cancellation receiver whose sender lives in the state; when the last generation holding the state is dropped (on the janitor), the task ends within 1 s, aborting a probe in flight and closing its connection.
- **Bound.** A semaphore of `MAX_PROBES_IN_FLIGHT = 64` permits. A probe takes a permit before connecting; `timeout_ms` starts after the permit is held. A task that cannot get a permit within its `interval_ms` skips that round: no outcome is recorded (a skip never changes health) and `probes_total{result="skipped"}` counts it.
- **Jitter.** The first probe starts at a uniform random offset in `[0, interval_ms)` after the task starts; each later probe starts `interval_ms × U[0.9, 1.1]` after the previous one finished. One probe per endpoint at a time; probes never overlap.
- **Isolation.** Each probe runs under its own `timeout_ms`; a slow or hanging endpoint holds one permit for at most `timeout_ms` and never delays another task beyond the permit bound.
- **Address.** The probe uses the socket address the generation resolved at prepare (the same one requests use); no DNS on the probe path.
- **Connection.** A fresh connection per probe through Pingora's connectors (as `jwks_refresh.rs`), never taken from or returned to the proxy's upstream pool. HTTP probe: `GET {path}`, `Host` per §4, `User-Agent: zaaf-gracia-health/{version}`, no body; HTTP/1.1 with `Connection: close` for `HTTP1` backends, HTTP/2 (ALPN `h2` over TLS, prior-knowledge h2c in plaintext) for `HTTP2` backends. The response head is read (8 KiB cap), the body is never read, the connection is closed.
- **TLS.** A probe on a TLS backend uses the backend's `server_name` as SNI and verified name and its `ca_file` bundle (or the system store); certificate and hostname verification are always on — there is no field to turn them off.
- **Outcome.** Success: TCP probe connected (and, on a TLS backend, completed a verified handshake) within `timeout_ms`; HTTP probe received a head whose status is within `expected_status`. Anything else is a failure with `cause` `connect`, `timeout`, `tls` or `status`. Probes bypass policies, Lua, `max_in_flight`, the access log and `requests_total`.

## 4. Endpoint state and selection

### 4.1 State machine (pure, injected clock and jitter source)

Per endpoint: `active` = `healthy | unhealthy` (only with `active`), `passive` = `healthy | ejected{until} | half_open{budget}` (only with `passive`), a consecutive-failure counter, an ejection count `n`, `ejected_at` and `recovered_at`. All transitions take `now: Instant` and a jitter source so unit tests drive them without sleeping.

- **Active.** `healthy → unhealthy` after `unhealthy_threshold` consecutive probe failures (counter `ejections_total{reason="active"}`, event `endpoint_ejected`). `unhealthy → healthy` after `healthy_threshold` consecutive successes (event `endpoint_recovered`). A success resets the failure streak and vice versa.
- **Passive.** In `healthy`, each failure increments the counter and each success resets it to 0; reaching `consecutive_failures` ejects. Ejection: if `now − recovered_at >= max_ejection_ms`, `n` resets to 0 first; then `n += 1`, `d = min(ejection_ms × 2^(n−1), max_ejection_ms)`, `until = now + min(round(d × U[0.9, 1.1]), max_ejection_ms)`. When `now >= until` the endpoint becomes `half_open{budget = half_open_requests}` (evaluated lazily by the next selection, so no timer is needed). In half-open the **first** recorded outcome decides: success → `healthy` (counter 0, `recovered_at = now`, event `endpoint_recovered`); failure → ejected again with `n + 1`. Outcomes of other half-open requests that complete after the decision are ignored.
- **`ejected_at`** is set to `now` on every transition into active `unhealthy` or passive `ejected`; it orders endpoints for the cap (§4.3).
- **Usable.** An endpoint is usable when `active` is healthy (or absent) and `passive` is healthy (or absent). A half-open endpoint with budget left is admittable; one with no budget left is excluded. Half-open admission requires `active` healthy.

### 4.2 Selection (`Snapshot::pick`)

Backends without `health` keep today's `WeightedCursor` path unchanged. For a backend with `health`, after the route's weighted backend pick:

1. Compute the excluded set `E` = endpoints that are `active` unhealthy, passively ejected, or half-open without budget; apply the cap (§4.3).
2. If some admittable half-open endpoint exists, the request goes to the one with the lowest index and takes one budget unit (atomic decrement; a failed decrement moves on).
3. Otherwise pick by weighted round-robin over the usable endpoints, keeping their configured weights.
4. If there is no usable endpoint and no admittable half-open one, that backend is skipped and the route's weighted pick is repeated over the remaining backends (each backend tried at most once per request, before any upstream I/O). Only when no backend of the route has a usable endpoint does `upstream_peer` return 503 `no_healthy_upstream`, with retry off.

Performance: endpoint state is shared `Arc` state; each change bumps an atomic version. A backend's selection view (usable list plus its own `WeightedCursor`) is cached per generation and rebuilt under a per-backend `Mutex` when a member's version changed; the rotation restarts at each rebuild, as it does at a reload. The lock is held only for O(endpoints) bookkeeping, never across I/O or `.await`; with nothing ejected the path is a few atomic loads. A state change is visible to the next selection in every generation holding the endpoint.

### 4.3 `max_ejected_percent` and "all excluded"

- `cap = floor(N × max_ejected_percent / 100)`, where `N` is the backend's endpoint count in the selecting generation. With the default 100, `cap = N`.
- If `|E| > cap`, the endpoints of `E` with the **oldest** `ejected_at` (ties: lowest index) are returned to the usable set until `|E| = cap`. They receive normal traffic; their state is unchanged and their outcomes are not recorded (their own timers and probes still run). No endpoint is ever counted as excluded beyond the cap.
- Therefore 503 `no_healthy_upstream` happens only when `cap = N` (in practice `max_ejected_percent: 100`, or a percentage whose floor reaches N) and every endpoint is excluded. With any `cap < N` at least `N − cap` endpoints always take traffic.
- 503 `no_healthy_upstream` never sends a byte upstream; the access log has the backend id, `upstream: null`, `status: 503`, `error: "no_healthy_upstream"`.

### 4.4 Host header of the HTTP probe

`active.host` if set; else the backend's `tls.server_name` on a TLS backend; else the endpoint's `host:port` as written in `address`.

## 5. Passive outcomes and the ADR-019 retry

One outcome per request, for its **final** try, recorded only for requests that reached `upstream_peer` on a backend with `passive` health. `RequestCtx` holds a `HealthTicket` (endpoint plus whether it took a half-open unit); dropping it without an outcome returns the half-open unit.

| Result of the final try | Passive outcome | `cause` |
|---|---|---|
| Final response head with status 101 or 200–499 | success, recorded in `upstream_response_filter` | — |
| Interim head (100–199 except 101, e.g. `100 Continue`, `103 Early Hints`) | ignored: the ticket stays with the request until the final head or an error (controller decision 2026-12-14) | — |
| Response head with status 500–599 | failure | `status_5xx` |
| `upstream_unavailable` (refused, no route, connect error, reset or close before the head) | failure | `connect` |
| `upstream_tls` | failure | `tls` |
| `upstream_timeout` (connect, TLS handshake, `upstream_header_ms`) | failure | `timeout` |
| `deadline_exceeded` (the request's total deadline, not the endpoint) | neutral | — |
| A failure **after the upstream connection was established** (including a 504 `upstream_timeout`) while the client's request body was not yet fully received by the gateway | neutral: the client, not the endpoint, stalled the exchange; prevents a slow uploader from ejecting healthy endpoints. Connect, TLS-handshake and connect-timeout failures still count, whatever the body state, since no client can cause them (controller decision 2026-12-14, E3 final review) | — |
| An HTTP/2 stream reset by the upstream before the final head (mapped to `upstream_invalid` in the access log) | failure for passive health only; the access-log `error` is unchanged (controller decision 2026-12-14) | `connect` |
| Other `upstream_invalid`, client gone before the head, errors after the head was received | neutral | — |
| A try ending with the ADR-019 stale signal (reused connection, `ReusedOnly`, no head byte) | neutral; if it is retried, only the retry's outcome counts | — |

So a stale-connection close that is retried and succeeds records one success and no failure; one that is retried and fails records one failure, not two; one that is not eligible for the retry (a `POST`, say) is answered 502 `upstream_unavailable` as today and records nothing. The outcome is fixed at the response head, so a slow client or a long stream never holds a half-open unit past the head. The retry keeps using the same peer (`retry_peer`) even if the endpoint was ejected in between: ADR-019 is not changed. E3 adds no retry, no new `set_retry(true)` path and no change to `ServerConf.max_retries`.

## 6. Reload (V6) and carry-over

- **Key.** `(backend id, address as written, ordinal of that address among the backend's equal addresses, resolved socket address, protocol, tls block, health block)`, hashed like `policy_fingerprint`. The weight is not part of the key. Two entries with the same address are separate endpoints.
- **Carry-over.** `UpstreamHealth::carry_over(config, previous)` follows `PolicySet::carry_over`: a matching key shares the previous `Arc<EndpointState>` (counters, ejection, `n`, probe task); otherwise fresh healthy state. It runs inside `Snapshot::prepare_after`; `Reset.kind` gains `upstream_health`.
- **Reset event.** One `state_reset` line per endpoint of the new configuration that has `health`, whose backend id also had `health` in the previous generation, and whose key matched nothing: `{"kind":"upstream_health","id":"<backend id>","endpoint":"<address>"}`. A new backend id, a backend that gains `health`, or one that loses it is not a reset.
- **Probes.** New tasks are registered only after the generation is published; a rejected reload drops its staged state and no probe ever runs for it. A task ends when no live generation holds its state (§3); the final drop of state happens on the janitor thread with its generation, never on a worker.
- Health config is hot (`restart_required` is unchanged). `/v1/status` reports the active generation only.

## 7. Observability (V7)

| Metric | Type | Labels | Notes |
|---|---|---|---|
| `gatewayd_upstream_endpoint_healthy` | gauge | `backend`, `endpoint` | 1 when the endpoint's state is usable (§4.1), else 0 (unhealthy, ejected or half-open; an endpoint returned to traffic only by the cap still reports 0); endpoints of backends with `health` in the active generation only. `endpoint` is the configured `address`. Read at scrape; the labelled-source API is extended to two labels. |
| `gatewayd_upstream_ejections_total` | counter | `backend`, `reason` | `reason` = `active` or `passive`; every transition into unhealthy/ejected, re-ejection from half-open included. |
| `gatewayd_upstream_probe_duration_seconds` | histogram | `backend` | Every probe that ran (a timed-out one is observed at its timeout); existing `DURATION_BUCKETS`. |
| `gatewayd_upstream_probes_total` | counter | `backend`, `result` | `result` = `success`, `failure`, `skipped`. |

**Histogram justification.** One label set per backend, bounded by configuration; it reuses the in-house fixed-bucket `Histogram` (no new dependency, no allocation at scrape); probe latency is the early signal before a threshold trips. The `probes_total` counter carries the result instead of a label on the histogram, which would double its series; `skipped` makes saturation of the 64-probe bound visible.

**Cardinality.** Counters and the histogram use the shared `slot` budget with `backend="_other"` overflow and are pruned by `retain_backends`. The gauge is rendered after the stored families: it emits at most `MAX_SERIES − (series already rendered) − 1` endpoint series, in backend-id then configuration order, and folds the rest into one `{backend="_other",endpoint="_other"}` series whose value is the number of usable endpoints among them. The whole scrape stays within `MAX_SERIES` (1024).

**Events** (through the existing bounded event queue): `endpoint_ejected` at `warn` with `backend`, `endpoint`, `reason`, `cause` and, for passive, `ejection_ms` (the jittered time) and `ejections` (`n`); `endpoint_recovered` at `info` with `backend`, `endpoint`, `reason`. No event on entering half-open. Probe outcomes that change nothing log nothing.

**Access log and request metrics.** `error="no_healthy_upstream"` with status 503; `requests_total{error="no_healthy_upstream"}`; no `upstream_responses_total` sample (nothing was contacted).

**`/v1/status`.** New array `upstream_health`: `[{"backend","endpoints","healthy","half_open","ejected","excluded"}]` for each backend with `health` in the active generation (empty array when none). `ejected` counts endpoints whose state is unhealthy or ejected, `excluded` those currently given no traffic (after the cap). No addresses. `gatewayd status --output text` prints one line per backend.

## 8. Testing

**Unit (injected clock and jitter):** thresholds in both directions; passive ejection at exactly `consecutive_failures`; doubling sequence 30 s, 60 s, 120 s, 240 s, 300 s, 300 s with jitter bounds and the cap; `n` reset after `max_ejection_ms` healthy; half-open admits exactly `half_open_requests`, first outcome decides, late outcomes ignored, dropped ticket returns its unit; `max_ejected_percent` cap with oldest-first return and ties; 503 only when `cap = N`; flapping (alternating outcomes never exceed the doubled schedule); the §5 table, including the stale-signal cases; scheduler with a fake prober of 200 hanging endpoints never exceeds 64 concurrent probes and records `skipped`, never a failure, for starved rounds; carry-over keys and resets; config bounds and every error row of §2.

**E2E** (`tests/integration/test_upstream_health.py`; `upstreams.py` gains a `ControlledServer` built on `EchoServer`, switchable at runtime between `ok`, `status(code)`, `reset`, `hang` and `down`, counting requests per method and path, plus reuse of `ResetServer` and the `pki.py` certificates):
- Partial failure: 3 endpoints, one `down` with active probes → after detection all traffic 200 on the other two; with passive only → at most `consecutive_failures` failed requests, then none.
- Total failure: every endpoint `down` → 503 `no_healthy_upstream`, the upstreams receive zero requests, access log and metrics as §7.
- Recovery and flapping: `down` → `ok` restores after `healthy_threshold` probes; an endpoint toggling every 1.5 s shows growing `ejection_ms` in `endpoint_ejected` events.
- Slow probes: an endpoint in `hang` with `timeout_ms` 1000 is marked unhealthy; another backend's probes and recovery stay on schedule.
- Scheduler bound: 100 backends of one endpoint each pointing at one `hang` server with `timeout_ms` 5000 → the server never sees more than 64 concurrent probe connections.
- Half-open storm: one ejected endpoint, 50 concurrent requests at ejection expiry → the endpoint receives exactly `half_open_requests`; with a second healthy endpoint all others succeed there, with none they get 503.
- Slow client in half-open: the unit is released at the response head (a second request after recovery is not refused).
- `max_ejected_percent: 50` with 4 endpoints and 3 `down` → exactly 2 excluded; the oldest-ejected takes traffic.
- No starvation: route A on a healthy backend and route B on a fully ejected backend with 64 hanging probes → route A stays 100 % 200 and its p99 within 2× its baseline.
- No replay: `POST` and `PATCH` with a body to an endpoint that resets the connection, a second endpoint healthy → each request reaches the resetting endpoint exactly once and the healthy one never; after ejection they go to the healthy one; with all ejected they get 503 and no upstream receives anything. The existing `test_upstream_retry.py` stays green unchanged.
- Probe TLS: a TLS backend whose endpoint presents a certificate from an untrusted CA, or for the wrong name, with no request traffic → gauge 0, `endpoint_ejected` with `cause: "tls"`.
- Reload: an ejected endpoint stays ejected across a reload that changes only a route or a weight (no `state_reset`); changing its `health.passive` resets it (`state_reset` `upstream_health`) and it takes traffic; removing the backend stops its probes within 1 s after the old generation drains (the upstream sees no more probe requests).

## 9. Documentation and files

`contracts/config/native-v1alpha1.schema.json`; regenerated `apps/web-console/src/contract/native-config.ts`; `crates/gateway-config/src/{model,structure,compile}.rs`; `crates/gateway-runtime/src/health/*`, `snapshot.rs`, `proxy.rs` (ticket, `NO_HEALTHY_UPSTREAM` in `classify`), `generation.rs`, `reload.rs`, `server.rs`; `crates/gateway-telemetry/src/metrics.rs`; `apps/gatewayd/src/{admin,serve,output}.rs`; `tests/integration/{upstreams,test_upstream_health}.py`; `examples/standalone/gateway-health.json`. README: status row, Metrics table, access-log error codes, `/v1/status` fields, a new "Upstream health" section, the carry-over table row, Known limitations (per-node health, optimistic start, probe load). `IMPLEMENTATION_PLAN.md` E3 boxes and `ACCEPTANCE_MATRIX.md` FR-36 row updated with evidence.

## 10. Out of scope and risks

- **Out of scope, explicitly:** retries to another endpoint (FR-80/R4, needs its own ADR and replay gate); weighted-least-request, least-connections, consistent-hash or any balancing other than weighted round-robin; the gRPC health-checking protocol (`grpc.health.v1`); control-plane-driven or shared cluster health (C/E9); skipping unhealthy backends at route level; console forms for `health`.
- Risk: optimistic start sends traffic to a dead new endpoint until passive or active detection trips (at most `unhealthy_threshold × (interval_ms + timeout_ms)` with active only). Documented.
- Risk: health is per node; N gateway nodes send N times the probe load and may disagree briefly.
- Risk: `upstream_invalid` and post-head errors are neutral, so an endpoint that answers garbage is not ejected passively; active HTTP probes catch it.
- Risk: probes of an endpoint behind a load balancer test the balancer, not the instance.
- Verify before coding in Pingora 0.9.1: per-connect CA and SNI on the connector used for probes; prior-knowledge h2c with the HTTP connector; that dropping a probe future closes its connection; that `upstream_response_filter` runs before `error_while_proxy` can see a later failure; which callback sees `TLSHandshakeFailure` for a new connection.

## 11. Definition of done

Unit and E2E tests of §8 pass locally and on Linux amd64/arm64 CI; `pnpm check:types` is green with the regenerated contract; `test_upstream_retry.py` passes unchanged; README states exactly what is enforced, with no new `NOT_ENFORCED` claim; every metric name, label, event and status field matches §7; a final whole-branch review is clean.
