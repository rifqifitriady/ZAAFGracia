# ZAAF Gracia API Gateway

![ZAAF Gracia](assets/brand/zaaf-gracia-logo.png)

Open-source API Gateway for VM and Kubernetes: a Rust/Pingora data plane, bounded Lua plugins, and optional Python management components.

## Status

The repository started from the **v0.4 documentation baseline** in `docs/`. The documents describe F0/F1/V1 as "tested locally": that evidence belongs to an earlier prototype. This table is the source of truth for what the code here does.

| Capability | State |
|---|---|
| `gatewayd check`: strict parse, schema constraints, semantic compile, JSON pointer errors | Implemented (V1) |
| `gatewayd explain`: static route selection (host, method, Exact/PathPrefix, headers, query) | Implemented (V1) |
| `gatewayd serve`: HTTP/1.1 and h2c downstream, HTTP/1.1 and h2c upstream, weighted round-robin, connection reuse | Implemented (V2) |
| Gateway errors 400 `bad_request`, 404 `no_route`, 413, 431, 502 (`upstream_unavailable`, `upstream_invalid`, `upstream_tls`), 503 `overloaded` and `no_healthy_upstream` (E3), 504; JSON access log on stderr (including `jwt_policy`: the id of the JWT policy that validated the request's token, otherwise null; null when the JWT policy or a rate limit refused the request (401, 429, 503 `jwks_unavailable`), even when the token was valid, and set on plugin failures (500 `plugin_failed`, 503 `plugin_overloaded`) after an accepted token; never the subject) | Implemented (V2, `upstream_tls` V3) |
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and `X-Forwarded-For` set to the peer IP | Implemented (V2, `;` forms V3) |
| Upstream retries: off, with one exception: a `GET`, `HEAD` or `OPTIONS` that declares no body is sent once more, on a new try, when the reused pooled upstream connection it went out on was closed before any byte of a response arrived. See [Upstream retries](#upstream-retries) | Implemented (v0.1.0) |
| Upstream health: optional `backends[].health` with active probes (TCP or TLS connect, or HTTP `GET` with an `expected_status` range; healthy and unhealthy thresholds; one `upstream-health` thread, at most 64 probes at once) and passive outlier detection (consecutive real-traffic failures, ejection doubling up to `max_ejection_ms` with ±10 % jitter, a half-open budget), and `max_ejected_percent`. A route skips a backend with no usable endpoint and answers 503 `no_healthy_upstream` only when every backend is down. No retry is added. See [Upstream health](#upstream-health) | Implemented (E3) |
| HTTPS listeners: certificate chain and key loaded and checked at startup (`TLS_UNAVAILABLE` exit 3, `TLS_INVALID` exit 1, before binding); ALPN `h2` + `http/1.1` when `http2` is true | Implemented (V3) |
| Upstream TLS: SNI = `server_name`, chain and hostname always verified, `ca_file` or the system trust store, ALPN from `backend.protocol`; failures are 502 `upstream_tls` | Implemented (V3) |
| gRPC (unary, client, server and bidi streaming; status, trailers, `grpc-timeout` and cancellation forwarded), WebSocket, SSE; `timeouts.stream_idle_ms` (default 300000) for streams. gRPC needs an `http2: true` listener (h2c, or h2 via ALPN on HTTPS) and an `HTTP2` backend. WebSocket is HTTP/1.1 `Upgrade: websocket` only: Pingora 0.9.1 forwards no other upgrade (no RFC 8441 WebSocket over HTTP/2) | Implemented (V3) |
| JWT (RS256): `Authorization: Bearer` (exactly one header, visible ASCII only, token at most 8192 bytes) validated against the policy's JWKS (`kid` lookup, `iss`, `aud`, `exp`/`nbf`/`iat` with `clock_skew_seconds`, `sub` required, non-empty, at most 256 bytes, no control characters); 401 `unauthorized` with `WWW-Authenticate`, 503 `jwks_unavailable` until the JWKS is fetched or once it is older than `max_stale_seconds` | Implemented (V4) |
| Local rate limit: per-node token bucket per `client_ip` or `jwt_subject` (`rate_per_second`, `burst`); 429 `rate_limited` with `Retry-After` | Implemented (V4) |
| Lua header plugins (SDK `gateway.lua/v1`): bundles under `plugin_root` loaded and compiled at startup (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1, before binding); `before_upstream` set/append/remove of non-protected request headers on a bounded executor (`lua_executor`); 503 `plugin_overloaded`, 500 `plugin_failed` | Implemented (V5) |
| Atomic reload (`POST /v1/reload`, `gatewayd reload`, SIGHUP), admin socket (`/health/live`, `/health/ready`, `/v1/status`), drain of retired generations | Implemented (V6a); unchanged rate-limit buckets, JWKS caches and the Lua executor are carried across reloads (V6b). See [Reload and admin socket](#reload-and-admin-socket) |
| Metrics: Prometheus text 0.0.4 on `telemetry.metrics_address` (`GET /metrics`, no auth; a non-loopback address logs `METRICS_EXPOSED`; bind failure exits 3 `METRICS_UNAVAILABLE`); requests, durations, internal `pre_upstream` stage, upstream time and responses, in-flight, overload, streams, generation, access-log drops, upstream retries, upstream health (ejections, probes, endpoint gauge), JWT/rate-limit/Lua outcomes, JWKS age, Lua queue depth; at most 1024 labelled series (`_other` beyond). See [Metrics](#metrics) | Implemented (V7) |
| Access log schema 1 (one JSON line per request on stderr, queue 4096, drops counted) filtered by `telemetry.log_level`. See [Access log](#access-log) | Implemented (V7) |
| Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`): best effort, non-stream requests only. See [Total deadline](#total-deadline-and-resource-protection) | Implemented (V7) |
| Packaging: Linux amd64/arm64 tarballs, `install.sh`/`uninstall.sh`, hardened systemd unit (`Type=notify`), container recipe (built and tested in CI, not pushed), SBOM, SHA-256 checksums, provenance attestation when the repository is public, draft GitHub release | Implemented (V8) |
| Web console (`apps/web-console`) | U1 example mode when opened alone (`pnpm dev`): one in-memory draft of the example config with a structure-only schema check. Served by `zaaf-console` it is the local console (U2), with `--admin-socket` it applies to a running gateway (U3b), and it shows live traffic from gatewayd's metrics (U3c). See [apps/web-console/README.md](apps/web-console/README.md). |
| Local console U2, U3a, U3b and U3c (`python/local-console`) | Implemented: `zaaf-console` serves the console on 127.0.0.1 with an `admin` sign-in (default `admin123`, must be changed at first sign-in), keeps one versioned draft of a `--config` file, and validates and explains it with the real `gatewayd check`/`explain` (static only). U3 (local mode, needs gatewayd V6a or newer, which `main` has): with `--admin-socket`, Apply, Rollback, Adopt live file, runtime status and an audit log are implemented in the backend (U3a) and tested against the real gatewayd, and the web console has the Review & apply, History, Gateways and Activity pages, with re-authentication and no success shown before the gateway confirms it (U3b); both are tested end to end against a real gatewayd (`ZAAF_E2E_APPLY=1 pnpm test:e2e:apply`). The V8 installer option for `/etc/gateway/managed/` is a follow-up. Live traffic (U3c): when the `telemetry.metrics_address` of the configuration gatewayd runs is a loopback IP with a fixed port, the console reads gatewayd's `/metrics` every 5 s while someone looks and shows req/s, p95, 4xx and 5xx share per route and per upstream, plus upstream failures (no answer from the upstream) apart from 5xx, as charts with data tables on the Overview and route detail and as numbers on the Traffic map. Rates come from real scrapes only: gaps stay gaps, and otherwise it says why there are no numbers. See [python/local-console/README.md](python/local-console/README.md). |

## Build

Requires Rust 1.99.1 (pinned in `rust-toolchain.toml`), a C toolchain, CMake, pkg-config and OpenSSL 3 development files.

On Ubuntu 24.04: `sudo apt-get install build-essential cmake libssl-dev pkg-config python3-venv` (`python3-venv` is for the end-to-end tests).

On macOS with Homebrew:

```sh
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1
# Only if `cmake` is not on PATH:
export CMAKE=/path/to/cmake
```

```sh
cargo build --release --locked -p gatewayd
```

## Install on a VM

Release tarballs for Ubuntu 24.04 (amd64, arm64) are attached to each GitHub release with `SHA256SUMS` (SHA-256 checksums) and CycloneDX SBOMs, which are always published; a build-provenance attestation is added when the repository is public. To verify a download, put the tarball and `SHA256SUMS` in one directory and run `sha256sum --check --ignore-missing SHA256SUMS` (details in [docs/runbooks/vm.md](docs/runbooks/vm.md)). Extract one and run `sudo ./deploy/vm/install.sh`; see [docs/runbooks/vm.md](docs/runbooks/vm.md), [upgrade.md](docs/runbooks/upgrade.md) and [rollback.md](docs/runbooks/rollback.md). For local development without root use `examples/standalone/gateway-dev.json`. The unit is `Type=notify` (ready after the `ready` line), `systemctl reload` applies a config change without a restart, and `/etc/gateway/gateway.json` is never overwritten by an upgrade. The admin socket is `/run/gateway/admin.sock`; metrics are on `127.0.0.1:9090` and logs go to journald. A restart takes about 55 s because of the shutdown grace period. The container recipe is `deploy/Dockerfile.gatewayd` (no image is published; see the header of the file for the read-only run flags, the 75 s stop timeout, the admin socket and the metrics port).

## Use

```sh
target/release/gatewayd check --config examples/standalone/gateway.json --output json
target/release/gatewayd explain --config examples/standalone/gateway.json \
  --host api.localhost --method GET --path /api/orders --output json
target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
```

`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, which `serve` enforces; `gateway-jwt.json` binds a JWT policy too: a request with a Bearer token gets 503 `jwks_unavailable` because its `jwks_url` (`issuer.example.test`) cannot be fetched, and a request without one gets 401 first; `gateway-lua.json` binds a rate-limit policy and a Lua plugin, and `serve` runs both: the plugin adds `x-gateway` to requests the policy lets through. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM is graceful: Pingora always waits the full 55 s grace period, then up to 5 s to stop, so shutdown takes 55 s even when idle (at most 60 s) (a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first). SIGINT stops immediately. SIGQUIT is treated like SIGTERM; listening sockets are never handed to an upgrade socket.

### Startup, readiness and failure behaviour

- Listener certificates and keys and upstream `ca_file` bundles are read once at startup. A missing or unreadable file fails with `TLS_UNAVAILABLE` (exit 3); a file that is not PEM, a key that does not match its certificate, or an expired listener certificate fails with `TLS_INVALID` (exit 1). Expiry is checked for listener certificates only: certificates in a `ca_file` are not checked at startup, so an expired CA fails later at handshake time as 502 `upstream_tls`. Use absolute paths for `certificate_file`, `private_key_file` and `ca_file`: relative paths are resolved against gatewayd's working directory (not the config file's directory), and under systemd that is `/`, so a relative path fails with `TLS_UNAVAILABLE`. Listener files are loaded before any socket is bound. Private keys must be unencrypted PEM: a passphrase-protected key is not supported and fails with `TLS_INVALID`. `check` validates their shape only and never reads them. Replacing a listener certificate or key requires a restart; a reload does not notice changed contents at an unchanged path (an upstream `ca_file` is re-read on every reload, see [Reload and admin socket](#reload-and-admin-socket)).
- Plugins bound by a route are loaded at startup, before any socket is bound, and again on every reload: `plugin_root` (relative paths resolve against the configuration file's directory) must be a directory; each bundle is `plugin_root/<bundle>/manifest.json` plus `plugin.lua`, with no symbolic links inside the root. A missing or unreadable file fails with `PLUGIN_UNAVAILABLE` (exit 3); an invalid manifest, a script that does not compile (bytecode is refused), or a plugin `config` that does not match the bundle's `config_schema` fails with `PLUGIN_INVALID` (exit 1, pointer into `/spec/plugins/N`). Unbound plugins are not loaded and are reported as `NOT_ENFORCED`. Replacing a bundle takes effect on the next reload.
- Listener ports are probed and held until just before Pingora binds. A busy or overlapping listener address (for example `0.0.0.0:P` together with `127.0.0.1:P`) fails with `LISTENER_UNAVAILABLE` and exit 3.
- The metrics endpoint is bound at startup, after the configuration is prepared and before the listeners are released; a busy address fails with `METRICS_UNAVAILABLE` (exit 3), an unparsable one with `INVALID_ADDRESS` (exit 1; `check` does not parse `metrics_address`, it only checks its length). Port 0 picks a free port; the `starting` event reports the bound `metrics_address`, and the readiness probe waits for it together with the listeners. The endpoint serves one scrape at a time with a 2 s timeout.
- `starting` and `ready` are always written, and some other lines ignore `telemetry.log_level` too: the `warn` lines for problems found at startup (the level is applied only afterwards) and the fatal lines (`LISTENER_UNAVAILABLE`, `runtime_panic`). Every other event line (reload events included) and access-log line follows `telemetry.log_level`, which a reload can change (`error`: gateway-generated 5xx; `warn`: also every non-2xx/3xx response; `info`: every request; `debug`: adds the `stream` field and Pingora's own warnings/errors as `{"event":"pingora"}` lines without their message text).
- Once every listener accepts TCP connections, the gateway logs one `{"event":"ready"}` line. If that does not happen within 35 s it fails with `LISTENER_UNAVAILABLE` and exit 3.
- A panic is fatal (exit 3, one safe log line) only before readiness and on the access-log thread. After readiness a panic drops only its own connection.
- JWT policies bound to a route fetch their `jwks_url` in the background from startup (one process-wide `jwks-refresh` thread serves every JWKS cache of every generation, one task per cache; a JWT policy bound to no route is not loaded and fetches nothing): HTTPS with certificate and hostname verification against the system trust store (OpenSSL's `SSL_CERT_FILE`/`SSL_CERT_DIR` apply), 256 KiB body limit, connect 3 s, read and write 5 s, 10 s per fetch. `jwks_url` must be an `https://` URL with a DNS host name: IP literals, numeric hosts (a last label that is all digits or `0x` hex), user info, fragments and non-ASCII characters are rejected at compile time (`INVALID_VALUE`). Until the first fetch succeeds those routes answer 503 `jwks_unavailable` to requests that carry a Bearer token (requests without one get 401 first). Each fetch logs `jwks_refreshed` (`info`) or `jwks_refresh_failed` (`warn`) with the policy id and a short reason, never the URL or keys; `telemetry.log_level` filters them like every other line.
- One process-wide `upstream-health` thread starts with `serve`, idle when no backend has `health.active`. If it cannot be created, `serve` exits 3 with `HEALTH_UNAVAILABLE`.

### Metrics

`telemetry.metrics_address` (for example `127.0.0.1:9090`) serves `GET /metrics` in the Prometheus text format 0.0.4. It is plain HTTP with no authentication, so keep it on loopback or behind a network boundary: a non-loopback address logs a `METRICS_EXPOSED` warning at startup. If the address cannot be bound, the gateway exits 3 with `METRICS_UNAVAILABLE`; port 0 is allowed (the `starting` event reports the port chosen). `metrics_address` is restart-only: a reload that changes it is refused with `RESTART_REQUIRED` (see [Reload and admin socket](#reload-and-admin-socket)).

The endpoint runs on its own thread and handles one connection at a time. Only `GET /metrics` answers 200 (other paths 404, other methods 405 with `Allow: GET`). A request head may be at most 8 KiB (larger: 431). Each connection has one 2 s deadline that covers reading the head and writing the reply together, followed by a separate bounded drain (at most 64 KiB and 2 s) so the client can read the reply before the connection closes. A slow or stuck scraper therefore cannot hold the endpoint for more than a few seconds, and it never touches the request path: a scrape copies the counters under a short lock and formats them after releasing it.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `gatewayd_build_info` | gauge | `version` | Always 1. |
| `gatewayd_requests_total` | counter | `route`, `status_class`, `error` | Finished requests. `status_class` is `1xx` to `5xx` or `none` (no response written); `error` is the gateway error code (`no_route`, `overloaded`, `deadline_exceeded`, ...) or `none`. |
| `gatewayd_request_duration_seconds` | histogram | `route` | Time from the start of the request to its end. Buckets 5 ms to 30 s. |
| `gatewayd_stage_duration_seconds` | histogram | `stage` (only `pre_upstream`) | The gateway's own processing time before the upstream is chosen (NFR-02). Buckets 0.1 ms to 100 ms. |
| `gatewayd_upstream_response_seconds` | histogram | `backend` | Time from choosing the upstream to its response head (for a retried request, from the first try). |
| `gatewayd_upstream_responses_total` | counter | `backend`, `status_class` | What each backend answered: `2xx` (including a 101 upgrade), `3xx`, `4xx`, `5xx`, or `error` when it gave no response because of an upstream failure (error codes `upstream_unavailable`, `upstream_timeout`, `upstream_tls`, `upstream_invalid`) or because the total deadline ended the request (`deadline_exceeded`). A request that ended for another reason without an upstream response (a client that disconnected, `body_too_large`, `bad_request`) adds no sample. Each request adds at most one sample, for its final outcome: a [retried](#upstream-retries) request does not count its failed first try. |
| `gatewayd_upstream_retries_total` | counter | `backend` | Requests sent a second time because the reused pooled connection of the first try was closed by the upstream before any byte of a response arrived (see [Upstream retries](#upstream-retries)). A steadily rising count means the backend closes idle connections sooner than `timeouts.idle_ms`. |
| `gatewayd_upstream_endpoint_healthy` | gauge | `backend`, `endpoint` | 1 when an endpoint of a backend with `health` is usable, 0 when it is unhealthy, ejected or half-open; an endpoint given traffic only because of `max_ejected_percent` still reports 0. `endpoint` is the configured `address`; endpoints written with the same address share one series whose value is the number of usable ones among them. Read from the active generation at scrape time. Past the 1024-series cap, the remaining endpoints fold into one `{backend="_other",endpoint="_other"}` series counting the usable ones. |
| `gatewayd_upstream_ejections_total` | counter | `backend`, `reason` | Endpoints taken out of traffic: `reason` is `active` (probe failures reached `unhealthy_threshold`) or `passive` (real-traffic failures reached `consecutive_failures`, or a half-open request failed). |
| `gatewayd_upstream_probe_duration_seconds` | histogram | `backend` | Duration of each active probe that ran; a timed-out probe is observed at `timeout_ms`. Buckets 5 ms to 30 s. |
| `gatewayd_upstream_probes_total` | counter | `backend`, `result` | Active probes by `result`: `success`, `failure`, or `skipped` when none of the 64 probe slots was free within `interval_ms`. A skipped round never changes health. |
| `gatewayd_overload_rejections_total` | counter | none | Requests refused with 503 `overloaded` because `limits.max_in_flight` was reached. |
| `gatewayd_in_flight` | gauge | none | Requests being handled. |
| `gatewayd_active_streams` | gauge | none | Open WebSocket, SSE and gRPC requests. |
| `gatewayd_generation` | gauge | none | Configuration generation serving new requests. |
| `gatewayd_access_log_dropped_total` | counter | none | Access-log and event lines dropped because the queue was full. |
| `gatewayd_auth_rejections_total` | counter | `route`, `reason` | Requests refused by a JWT policy with 401; `reason` is `missing` or `invalid`. A 503 `jwks_unavailable` is not counted here. |
| `gatewayd_rate_limited_total` | counter | `route` | Requests refused by a local rate limit (429). |
| `gatewayd_plugin_failures_total` | counter | `route`, `code` | Lua plugin failures; `code` is `plugin_failed` (500) or `plugin_overloaded` (503). |
| `gatewayd_jwks_age_seconds` | gauge | `policy` | Seconds since each bound JWT policy's JWKS was last fetched successfully, read from the active generation at scrape time; absent for a policy until its first fetch. A cache carried over by a reload keeps its age (it is not refetched); a changed policy's new cache is absent until its first fetch. |
| `gatewayd_plugin_queue_depth` | gauge | none | Lua invocations waiting for a thread of the active generation's executor (0 without plugins). An executor shared across generations has one queue and is counted once, including calls queued by requests on retired generations; a replaced executor that is still draining is not counted. |
| `gatewayd_reload_total`, `gatewayd_last_reload_timestamp_seconds`, `gatewayd_retained_generations` | counter, gauge, gauge | `result` on the first | Fed by the reloads. `reload_total` counts each reload that ran by `result` (`ok`, `invalid`, `restart_required`, `not_ready`, `shutting_down`, `timeout`, `internal`; a `reload_in_progress` answer is not counted); `last_reload_timestamp_seconds` is the Unix time of the last one. Both are absent until the first reload. `retained_generations` counts the retired generations still held (still in use, draining, or waiting for the janitor), not the active one; it is set at each reload and by the janitor once a second, so it appears about a second after startup. |
| `process_resident_memory_bytes`, `process_open_fds` | gauge | none | Read from `/proc` at scrape time; present on Linux only. |

Cardinality is bounded by design:

- Labels are configuration ids (route, backend, JWT policy) or closed enums (status class, error code, reason, plugin code). A path, query, IP address, token or subject is never a label.
- A request that matched no route is reported under the route `_none`. So is a request refused before routing: 503 `overloaded`, 431 `header_too_large` and a 400 `bad_request` that happens before a route is chosen.
- At most 1024 labelled series are kept across all families (`MAX_SERIES`). The first 960 label sets are kept as they come; the last 64 are reserved for `_other`. Once the 960 are used, a new route or backend is counted under `_other`, and so is a new status class or error code of a route that already has series, so `requests_total` and `request_duration_seconds` for such a route can disagree. Observations that would need a 1025th series are left out of that metric; the access log still has the request. A route or backend that a reload removes keeps its series until no held generation has it any more: once the janitor drops the last generation that still had it (after its last request ended, see [Reload and admin socket](#reload-and-admin-socket)), its series are pruned, which frees room under the cap. Nothing is pruned when a reload publishes, because requests still running on the old generation would recreate the series.
- Secrets never appear in `/metrics`; an end-to-end canary test checks `authorization`, `x-api-key`, `cookie`, query and body.

### Access log

Every request that reaches the gateway's request handling writes one JSON line on stderr (schema 1); requests Pingora refuses while parsing the head write none (see Known limitations), through a bounded queue of 4096 lines and a single writer thread, so a slow log reader never slows traffic: when the queue is full the line is dropped and counted in `gatewayd_access_log_dropped_total`. Event lines (JWKS refresh, reload and drain events, and other background events) go through the same queue and share its drop counter; only `starting`, `ready`, the startup `warn` problems and the fatal and `runtime_panic` lines are written to stderr directly. A log failure never changes readiness.

Schema 1 may gain optional fields (such as `path_truncated` and `retried`) without a schema change: a consumer must ignore fields it does not know and must not reject a line for having them. Removing or renaming a field, or changing a field's meaning or type, would raise the schema number.

| Field | Meaning |
|---|---|
| `schema` | Always 1. Optional fields may be added under it (see above). |
| `ts_ms` | Unix time in milliseconds when the line was written. |
| `request_id` | The id also sent as `x-request-id`. |
| `generation` | Configuration generation that served the request. |
| `listener_id`, `protocol`, `tls` | Listener id, `http/1.0`, `http/1.1` or `h2`, and whether the connection used TLS. |
| `client_ip` | Peer address. Personal data: see below. |
| `method`, `path` | Request method and path. |
| `route_id`, `backend_id`, `upstream` | Matched route and chosen backend ids (null when none) and the upstream address. |
| `status`, `upstream_status` | Status sent to the client (null if no response head was written) and status the upstream answered with. |
| `error` | Gateway error code, or null when the upstream answered normally. `no_healthy_upstream` (503) means no backend of the route had a usable endpoint: nothing was sent upstream, `backend_id` is the backend the route's weighted pick chose first, and `upstream` is null. |
| `duration_ms`, `upstream_ms`, `stage_ms.pre_upstream` | Total time, time to the upstream response head, and the gateway's own time before the upstream was chosen. |
| `bytes_in`, `bytes_out` | Request and response body bytes. |
| `jwt_policy` | Id of the JWT policy that validated the token (see the status table); never the subject. |
| `policy` | Outcome of the route's policies: `allowed`, `auth_rejected`, `rate_limited` or `unavailable`; null without policies. |
| `plugin` | Outcome of the route's plugins: `applied`, `failed` or `overloaded`; null without plugins. |
| `deadline_exceeded` | True when the total deadline ended the request. |
| `path_truncated` | Present, and true, only when `path` was cut. |
| `retried` | Present, and true, only when the request was [retried](#upstream-retries) once on a new try. The other fields describe the final try; `upstream_ms` counts from the first. Optional like `path_truncated`, so the schema stays 1. |
| `stream` | Present at `debug` only: whether the request was a stream request. |

- `client_ip` is personal data (PRD NFR-08). The gateway does not rotate, anonymise or expire logs: retention and access control for the log are the operator's job.
- `path` is the request path without the query, logged as sent, and is cut at 512 bytes (on a character boundary; `path_truncated` is then true). The query, headers and bodies are never logged. Because the path is logged as sent, a secret embedded in a path segment or matrix parameter (`/reset/<token>`, `;jsessionid=`) lands in the log: do not put credentials in paths, or treat the access log as sensitive.
- `telemetry.log_level` decides which lines are written: `error` keeps gateway-generated 5xx only; `warn` also keeps every response outside 2xx/3xx and requests without a response; `info` (the default) keeps every request; `debug` keeps every request, adds the `stream` field and writes Pingora's own warnings and errors as `{"level","event":"pingora","target"}` lines without message text (Pingora's messages contain request paths and peer addresses). Event lines, including the JWKS lines `jwks_refreshed` (`info`) and `jwks_refresh_failed` (`warn`), follow the same level. `starting` and `ready` are never filtered, and neither are the startup `warn` problems and the fatal lines (`LISTENER_UNAVAILABLE`, `runtime_panic`). A reload applies a new `log_level` as it publishes. A WebSocket `101` counts as a response outside 2xx/3xx, so it is logged at `warn`.
- A line that does not fit the queue is dropped, not the request: the counter is the only trace of it.

### Total deadline and resource protection

- **Total deadline.** The effective deadline is the route's `total_timeout_ms`, which takes precedence, else `timeouts.total_ms`; 0 means off. It is best effort on Pingora 0.9.1 (no patch): connect, upstream read and downstream write timeouts are shortened to the time left, and the deadline is checked before the request body is forwarded, before the response head, and before every response body chunk. Before the response head is sent, an expired deadline answers 504 `deadline_exceeded`; after it, the connection is closed and the access-log line has `deadline_exceeded: true`. The deadline can overshoot by up to `upstream_header_ms`: see Known limitations. WebSocket, SSE and gRPC requests are exempt and keep `stream_idle_ms`.
- **Retry and the in-flight slot.** A [retried](#upstream-retries) request keeps its one `max_in_flight` slot across both tries. With a deadline set, the retry only gets what is left of it. With no deadline (`total_ms: 0` and no route `total_timeout_ms`), the retry gets the full `connect_ms` and `upstream_header_ms` again, so in the worst case (an upstream that keeps the reused connection silent until just before `upstream_header_ms` and then closes it) the request holds its slot about twice as long as without the retry.
- **Slow client.** Every downstream write has a timeout: `idle_ms`, shortened to the time left in the total deadline, or `stream_idle_ms` for stream requests. A client that stops reading is cut instead of holding its in-flight slot.
- **Overload.** `limits.max_in_flight` is a process-wide cap. A request over the cap is answered 503 `overloaded` and counted in `gatewayd_overload_rejections_total` and `requests_total{error="overloaded"}`. Header and body caps (431, 413) are unchanged and are counted through `requests_total{error}`.
- **Bounded queues.** The access-log queue (4096 lines, drops counted) and the Lua executor queue (503 `plugin_overloaded`) are bounded; a log or metrics failure never changes readiness.
- **Out of file descriptors.** When accept fails with `EMFILE`/`ENFILE`, the gateway stays up and does not crash: Pingora backs off for about 1 s and the listeners serve again once descriptors are freed (the metrics endpoint backs off for 100 ms). An end-to-end test runs the gateway with a low `ulimit -n` and checks that it recovers.

### Upstream retries

Retries are off, with one exception. A request is sent once more, at most once, when all of these hold:

- the method is `GET`, `HEAD` or `OPTIONS`, and the request declares no body in any way: no `Content-Length` (not even `0`), no `Transfer-Encoding`, no `Expect` header (such as `100-continue`), and over HTTP/2 a HEADERS frame that ended the stream. `PUT`, `DELETE`, `TRACE`, `POST` and `PATCH` are never retried, with or without a body, although RFC 9110 calls `PUT` and `DELETE` idempotent (see ADR-019 in [docs/adr/DECISIONS.md](docs/adr/DECISIONS.md));
- the try used a **reused** pooled connection, not a new one;
- the upstream closed or reset that connection before sending **any byte** of a response head: reading the head hit end-of-stream or an OS socket error (such as `ECONNRESET`, or an OS-level `ETIMEDOUT`), which Pingora 0.9.1 marks `ReusedOnly`, and Pingora's error reports `bytes already read: 0`. An upstream that sent part of a response head and then closed is not retried;
- no request body byte had been read from the client, and Pingora's request-body retry buffer is not truncated;
- the request is not a WebSocket, gRPC or SSE request and was not upgraded, and the total deadline has not ended.

This is the race of an upstream whose keep-alive timeout is shorter than the gateway's pool idle time (`timeouts.idle_ms`, default 60 s; Node.js closes idle connections after 5 s, nginx after `keepalive_timeout`): the upstream closes an idle connection just as the gateway reuses it, so the request never got an answer. The retry goes to the same backend endpoint, on another pooled connection or a new one, without a new load-balancing pick. Policies and Lua plugins are not run again: they ran once, before the first try. Its connect and read timeouts are cut to what is left of the total deadline.

Everything else is answered at once and never retried: a refused connection, the gateway's own `connect_ms` and `upstream_header_ms` timeouts, a TLS failure, any failure of a new connection, a write error, a close after any byte of the response head arrived, any request that declares a body, every method other than `GET`, `HEAD` and `OPTIONS`, and streams. For an `HTTP2` backend the same rules apply to an IO error while waiting for the response HEADERS; `REFUSED_STREAM` and `GOAWAY(NO_ERROR)`, which Pingora would retry, are not retried. The access log marks a retried request with `retried: true` on its single line, `gatewayd_upstream_retries_total{backend}` counts retries, and `gatewayd_upstream_responses_total` counts only the final outcome. Setting `timeouts.idle_ms` below the upstream's keep-alive timeout avoids the race altogether.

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
  - A probe that panics counts as a failed probe with cause `connect`, logs `upstream_probe_panicked` (`error`) and probing goes on.
  - A probe uses the address resolved when the configuration was loaded (no DNS) and a fresh connection that is never shared with requests. It bypasses policies, plugins, `max_in_flight`, the access log and `requests_total`.
  - An HTTP probe sends `GET path` with `User-Agent: zaaf-gracia-health/<version>` and no body: HTTP/1.1 with `Connection: close` for an `HTTP1` backend, HTTP/2 (h2 over TLS, h2c in plaintext) for an `HTTP2` backend. It reads the final response head and never the body. Interim `1xx` heads (other than `101`) are skipped, and an HTTP/1.1 head, interim ones included, may be at most 8 KiB: a larger one is a `status` failure.
  - `Host` is `active.host`, else the backend's `tls.server_name`, else the endpoint's `address` as written.
  - On a TLS backend the probe verifies the certificate chain (`ca_file` or the system store) and the name `server_name`, always.
  - A probe that cannot get one of the 64 slots within `interval_ms` is skipped (counted as `skipped`; health does not change).
- **Passive detection.**
  - Each request on a backend with `passive` records one outcome, for its final try:
    - success: a final response head with status below 500. An interim `1xx` head other than `101` (such as `100 Continue` or `103 Early Hints`) decides nothing: the request waits for the final head;
    - failure: a 5xx head; `upstream_unavailable`, `upstream_tls` or `upstream_timeout`; and, on an `HTTP2` backend, a stream the upstream reset (`RST_STREAM`, any code) before the final head, which counts as `connect` although the access log says `upstream_invalid`;
    - neither: `deadline_exceeded`, any other `upstream_invalid`, a client that went away, an error after the head (a `GOAWAY`, a reset after the head), and a try that ended with the stale pooled-connection signal (see [Upstream retries](#upstream-retries)).
  - The decision is made on the status line, so a gRPC call that answers HTTP 200 with `grpc-status: 14` in trailers counts as a success.
  - `consecutive_failures` failures in a row eject the endpoint for `min(ejection_ms × 2^(n−1), max_ejection_ms)` × 0.9 to 1.1, never more than `max_ejection_ms`. `n` counts the ejections, and starts over once the endpoint has stayed healthy for `max_ejection_ms`.
  - When the time is up, the endpoint is half-open: the next `half_open_requests` requests go to it (before any other endpoint), and the first outcome decides. A success makes it healthy; a failure ejects it again with `n + 1`. The outcome is fixed at the response head, so a slow client or a long stream never holds a half-open slot.
- **Selection.**
  - Traffic avoids an endpoint that is unhealthy, ejected, or half-open with no slot left, and is shared by weighted round-robin among the rest.
  - If more endpoints than `max_ejected_percent` allows are out, the ones out the longest take normal traffic again. Their health state does not change, and their outcomes are not recorded.
  - A backend with no endpoint left is skipped by the route, whose weights are then shared among its other backends. Only when every backend of the route is down does the request get 503 `no_healthy_upstream`, before anything is sent upstream.
  - A backend listed twice in one route's `backend_refs` is refused at compile time with `DUPLICATE_REFERENCE`.
  - None of this is a retry: the choice is made before anything is sent, and it is safe for every method, `POST` and `PATCH` included.
- **Retry.** E3 adds no retry. The only retry stays the stale-connection one in [Upstream retries](#upstream-retries) (ADR-019): it goes to the same endpoint it first used, even if that endpoint was ejected in between, and no request is ever sent to another endpoint after a byte went out. A try that ends with the stale-connection signal says nothing about the endpoint, so passive detection ignores it, whether or not the request is retried; the outcome recorded for a retried request is that of its second try.
- **Reload.**
  - Health settings are hot. An endpoint keeps its state (counters, ejection, `n`, probe) across a reload when all of these are unchanged: its backend id, its `address` as written (two equal addresses are told apart by their order), its resolved address, the backend's protocol and TLS settings including the contents of `ca_file`, and the backend's `health` block. The weight is not part of it.
  - Otherwise the endpoint starts healthy and, if its backend had `health` before, one `{"event":"state_reset","kind":"upstream_health","id":"<backend>","endpoint":"<address>"}` line is logged. A new backend, or one that gains or loses `health`, is not a reset.
  - Probes of a removed endpoint stop within a second of the last generation that had it being dropped.
- **Events.**
  - `endpoint_ejected` (`warn`) carries `backend`, `endpoint`, `reason` (`active` or `passive`) and `cause` (`connect`, `timeout`, `tls`, `status` for a probe, `status_5xx` for a request). A passive ejection adds `ejection_ms` (after jitter) and `ejections` (`n`).
  - `endpoint_recovered` (`info`) carries `backend`, `endpoint` and `reason`. Active and passive state are tracked apart, so it means that one kind of detection cleared the endpoint, not that the endpoint is back in traffic.
  - Entering half-open, and a probe that changes nothing, log nothing.
- **Status.** `/v1/status` has `upstream_health`: per backend with `health`, the counts `endpoints`, `healthy`, `half_open`, `ejected` (unhealthy or ejected) and `excluded` (given no traffic after `max_ejected_percent`), without addresses. `gatewayd status` prints one line per backend. Upstream health never changes `/health/ready`.

`examples/standalone/gateway-health.json` is a servable example.

### Reload and admin socket

`serve` applies a new configuration without restarting and without dropping connections.

- **Triggers.** All four read the same file, the path given to `serve --config`, which is canonicalised once at startup; a caller never supplies a path.
  - `SIGHUP`. Signals that arrive while a reload runs coalesce into one more reload. A SIGHUP that arrives before the reloader is attached (the first moments of startup) is logged as `reload_ignored` and dropped. From then until the startup readiness line, which can take up to 35 s, it is refused and logs a `reload` event with `result: not_ready`.
  - `POST /v1/reload` on the admin socket.
  - `gatewayd reload --socket PATH`, a client for the same endpoint.
  - `systemctl reload`: the unit in `deploy/vm/gatewayd.service` runs `ExecReload=gatewayd reload --socket /run/gateway/admin.sock` as user `gateway` (V8).
- **Pipeline.** Reloads run one at a time, never on a Pingora worker. The file is read (at most 4 MiB), parsed and compiled like `check`; it is compared with the running configuration (restart-only changes are refused); the candidate is prepared on a `reload-prepare` thread (DNS, `ca_file`, Lua bundles, policies) with a 30 s deadline; the reload waits up to 5 s until every JWKS cache has usable keys (a new or changed JWT policy's empty cache, or a carried cache whose keys are older than `max_stale_seconds`; see State carried over), and a JWT route without keys answers 503 until they arrive; then the new generation is published atomically. Each request uses the generation that was current when it started.
- **A failed reload keeps the running configuration.** An unreadable or invalid file (422 `CONFIG_INVALID`), a restart-only change (409 `RESTART_REQUIRED`), a prepare error, a prepare that exceeds 30 s (504 `prepare_timeout`) or a panic (500 `internal`) leave the running generation untouched. Errors carry a code, a JSON pointer and a message, never configuration values. While a timed-out prepare thread is still running, every reload answers 409 `reload_in_progress` (busy); the thread finishes in the background and its result is discarded. An admin reload that finds another one running also answers 409 `reload_in_progress`.
- **What needs a restart.** A reload that changes any of these is refused as a whole with `RESTART_REQUIRED`:
  - the number of listeners, or a listener's `id`, `address`, `protocol`, `http2` or certificate and key paths (the contents of a certificate file at an unchanged path are not compared; restart to pick up a rotated certificate);
  - `admin.socket_path`;
  - `telemetry.metrics_address`.

  Everything else is hot: routes, backends and their endpoints (DNS is resolved again), `ca_file`, policies, plugins and Lua bundles, `limits`, `timeouts` and `telemetry.log_level`. New requests see the new values; a request already running keeps the generation it started with. `limits.max_in_flight` is one process-wide counter, and each request compares it with the limit of the generation it uses, so a lower or higher limit applies to the next requests at once.
- **Generations.** Every published configuration gets a generation number: 1 at startup, then strictly increasing. Numbers are process-local; a restart starts again at 1. A file identical to the active one still publishes a new generation (DNS and `ca_file` are read again) and answers `changed: false`; `changed` compares `config_sha256`, the SHA-256 of the raw file bytes, with that of the active generation.
- **State carried over (V6b).** A reload keeps the runtime state of every definition that did not change and starts the rest fresh. The first four rows are reported with a `state_reset` event (see Logs); the last row is not.

  | State | Kept when | Otherwise |
  |---|---|---|
  | Rate-limit buckets | a policy with the same `id` and exactly the same settings (the whole policy object: `rate_per_second`, `burst`, `key`) that some route still binds. Which routes bind it does not matter: moving the policy to other routes keeps the bucket | a changed policy starts with a full bucket and logs `state_reset` with `kind` `rate_limit`. A new or a removed policy is not a reset (nothing existed to lose). Neither is a policy that no route binds any more: it is not built, so its buckets end without a `state_reset`, and binding it again later starts fresh |
  | JWKS caches | a JWT policy with the same `id` and exactly the same settings that some route still binds: its keys carry over with no refetch and no 503 window. One process-wide refresher keeps every live cache fresh, so a carried cache is fetched once per refresh period, not once per reload, and `gatewayd_jwks_age_seconds` keeps counting from its last successful fetch | a changed JWT policy (any field, for example `audience` or `jwks_url`) gets an empty cache and logs `state_reset` with `kind` `jwks`. Before the generation is published, the reload waits up to 5 s until every JWT policy's cache has usable keys: a new or changed policy's empty cache, and also a carried cache whose keys are older than `max_stale_seconds` (that cache delays the reload by the full 5 s if its refetch keeps failing). If keys are still missing, the generation is published anyway and the policy's routes answer 503 `jwks_unavailable` (fail closed) until keys arrive. A policy no route binds any more is not built: its cache ends without a `state_reset` |
  | Lua executor | the ordered list of bound bundles (id and content fingerprint of manifest and script) and `lua_executor` (`threads`, `queue_capacity`, `queue_timeout_ms`) are unchanged. A change of only a plugin's `config` keeps the executor; the new generation passes its own `config` per call | a changed or reordered bundle, a changed bundle script or manifest, a changed `lua_executor`, or removing every plugin binding starts a new executor (or none) and logs `state_reset` with `kind` `lua_pool` and `id` `lua_executor`. The replaced executor keeps running for the retired generations that use it, so the number of Lua threads can exceed `lua_executor.threads` for as long as those generations are retained (see Retention and drain); its threads stop when the last generation holding it is dropped. A first executor, where none ran before, is not a reset |
  | Upstream health of an endpoint (E3) | the same backend id, `address` as written and position among equal addresses, resolved address, backend protocol, TLS settings (including the `ca_file` contents) and `health` block; a weight change keeps it | the endpoint starts healthy and logs `state_reset` with `kind` `upstream_health`, `id` the backend id and `endpoint` its address, when its backend already had `health` |
  | Round-robin positions and resolved DNS addresses | never: they belong to one generation | they start over with every reload, and this is not reported |

  Bundles are loaded, compiled and checked against their `config_schema` on every reload, even when the executor is shared, so an invalid bundle or plugin `config` still rejects the reload. Shared state ends only when the last generation holding it is dropped (a Lua executor's threads are then joined on the janitor thread); dropping one generation never ends state that a newer one still uses. Pruning metric series at the drain (see [Metrics](#metrics)) removes route and backend series only and never touches buckets, caches or the executor.
- **Retention and drain.** A retired generation is kept while any request still uses it. Of the retired generations that are still in use, the newest 3 are kept without a limit. Each older one gets a 60 s drain deadline; after it, the next request or response body chunk of a request still running on that generation (a WebSocket frame included) fails with `generation_drained` and the connection is closed. An idle upgraded WebSocket sends no chunks, so it lives until `timeouts.stream_idle_ms`, not until the drain ends. Retired generations share the Lua executor with the active one unless a reload replaced it; a replaced executor's threads live until the last generation holding it is dropped, which an idle upgraded stream can delay by up to `stream_idle_ms` (at most 24 h). JWKS caches need no thread of their own: the single `jwks-refresh` thread refreshes every live cache, one task per cache, and a cache's task ends within 250 ms of its last generation being dropped, or once a fetch in flight ends (at most 10 s). During a reload storm many generations can stay alive: the limit of 3 is not a hard bound on retained generations, and the drain bounds only requests that are actively sending or receiving chunks. A janitor thread checks once a second, drops retired generations that nothing uses any more, and logs `generation_drained`.
- **Shutdown.** At SIGTERM or SIGQUIT `/health/ready` turns 503 with `reasons: ["shutting_down"]` and stays so for the 55 s grace period. SIGINT also turns it 503, but the process exits at once, so there is no grace period. Reloads are refused with 503 `shutting_down` from then on (and with 503 `not_ready` until the startup readiness line).
- **Admin socket.** `admin.socket_path` is a Unix socket opened by `serve` on its own threads (not a Pingora service).
  - The parent directory must exist and must not be writable by every user. A stale socket file (nothing accepts connections on it) is replaced. A live socket, or any other file at the path, stops startup with `ADMIN_UNAVAILABLE` at `/spec/admin/socket_path` (exit 3). The socket is created with mode 0660 and the process's group; membership of that group is the access control. It is removed on a normal exit. After a fatal exit (`LISTENER_UNAVAILABLE` from the readiness check, or a panic before readiness) the file stays; the stale-socket check replaces it on the next start.
  - Endpoints: `GET /health/live` (200), `GET /health/ready` (200, or 503 with `reasons`: `listeners_not_accepting`, `shutting_down`), `GET /v1/status` (version, generation, `config_sha256`, `activated_at_ms`, readiness, listeners, retained generations with `pinned` and `draining`, the last reload, enforced capabilities, and `upstream_health`: per backend with `health`, `endpoints`, `healthy`, `half_open`, `ejected` and `excluded`, never addresses) and `POST /v1/reload` (200 with `generation`, `previous`, `changed` and `warnings`). An unknown path is 404; a wrong method is 405 with `Allow`. Errors are `application/problem+json` with `type`, `title`, `status`, `code`, `request_id` and `errors[]`.
  - Limits: HTTP/1.1 with `Connection: close` (only the first request of a connection is answered), a request head of at most 8 KiB that must arrive completely within 5 s, no request body, and 8 connections at once (more get 503 `busy`).
- **CLI.** `gatewayd reload --socket PATH` and `gatewayd status --socket PATH` accept `--output text|json`. The client waits up to 45 s for an answer (30 s prepare, 5 s JWKS, and a margin). Exit codes: 0 success; 1 the reload was rejected (HTTP 409 or 422); 2 invalid arguments; 3 the socket cannot be reached (a permission error hints at the group), or any other answer (503, 504, 500, a malformed reply, no answer in time).
- **Logs.** Each reload logs a `reload` event with `trigger` (`admin` or `sighup`), `result`, `generation`, `previous`, `changed` and the problem codes and pointers (`info` when applied, `warn` otherwise); after the new generation is published, each reset state logs one `{"level":"info","event":"state_reset","kind":"rate_limit"|"jwks"|"lua_pool"|"upstream_health","id":...}` line (`id` is the policy id, `lua_executor` for the Lua executor, or the backend id for `upstream_health`, whose line also has `endpoint`, the configured address; a reload that resets nothing logs none); `generation_drained` (`info`) is logged when a retired generation is dropped, and `reload_ignored` (`warn`) for a SIGHUP that arrives before the reloader exists. These lines go through the access-log queue and follow `telemetry.log_level` like every other event line: at `warn` or `error` successful reloads, resets and drains are not logged. An applied reload's own `reload` and `state_reset` lines already follow the level it applies. Resets have no metric: the `state_reset` line is their only record. The metrics `gatewayd_reload_total` and `gatewayd_retained_generations` are not filtered.

### Known limitations

- Release v0.1.0 was not checked with the 5-user usability test (NFR-01), a 24-hour soak (NFR-10) or the 1,000 req/s performance baseline (NFR-02/03; `tests/performance/baseline.py` was not run on the lab VM). A 10-minute soak per architecture runs in CI and its reports are attached to the release.
- `timeouts.total_ms` (and route `total_timeout_ms`, which takes precedence) is best effort on Pingora 0.9.1: it shortens the connect, upstream read and downstream write timeouts and is checked before the response head (504 `deadline_exceeded`) and before every body chunk (connection closed, logged with `deadline_exceeded: true`). The upstream read timeout is fixed before the request is sent, so a stall after the first response chunk can overshoot the deadline by up to `upstream_header_ms`. WebSocket, SSE and gRPC requests are exempt and keep `stream_idle_ms`.
- The only upstream retry is the stale-connection retry described in [Upstream retries](#upstream-retries). Its signal is "a reused connection closed before any byte of a response head arrived", which cannot prove the upstream never read the request: an upstream that reads a bodiless `GET`, `HEAD` or `OPTIONS` and then closes the connection without answering receives it twice (these are safe methods, RFC 9110 §9.2.1). An upstream that sends part of a response head and then closes is not retried. Pingora 0.9.1 marks both cases `ReusedOnly`, so the gateway tells them apart by Pingora's error text (`bytes already read: N`); a unit test runs Pingora's own response-head reader and pins that text, so a Pingora upgrade that rewords it fails the tests, and until the guard is updated the retry stays off (it never widens). Every write method and every request that declares a body still gets 502 `upstream_unavailable` in that race: keep `timeouts.idle_ms` below the upstream's keep-alive timeout. The `HTTP2` backend case has no end-to-end test yet.
- A request that Pingora 0.9.1 refuses while parsing the head (a malformed header, an absolute-form URI with user info, a head over Pingora's own size limit) gets an error response from Pingora but no access-log line and no metric, because the gateway's `logging` hook is never called for it. There is no hook to change this.
- The access log records `client_ip`, which is personal data (NFR-08): set retention and access for gateway logs accordingly. Paths are logged as sent (so path-embedded secrets are logged), without the query and cut at 512 bytes; headers and bodies are never logged.
- `/metrics` has no authentication; keep `metrics_address` on loopback or behind a network boundary. Process metrics (`process_resident_memory_bytes`, `process_open_fds`) exist on Linux only.
- A client that stops reading is cut after `idle_ms` per stalled write (`stream_idle_ms` for streams); Pingora's `min_send_rate` is not used.
- When the access-log reader is slow, lines are dropped and counted in `gatewayd_access_log_dropped_total`; traffic is not slowed and readiness does not change.
- Stream timeouts are chosen from the request, because Pingora 0.9.1 fixes the upstream read timeout before the request is sent. A request with `Upgrade: websocket`, `content-type: application/grpc*` or `Accept: text/event-stream` uses `timeouts.stream_idle_ms` (default 300000) as the upstream read timeout for the wait for the response head and for every upstream read, and as the HTTP/1 downstream read timeout. Idle is enforced per direction. Every other request uses `upstream_header_ms` for the head and between upstream body chunks, so a streaming response to a request without those signals is cut after `upstream_header_ms` of silence.
- Any client can opt into the long timeout by sending any of the three signals (`Upgrade: websocket`, `content-type: application/grpc*`, `Accept: text/event-stream`), on any route. Such a request (or each such HTTP/2 stream) can therefore hold an in-flight permit for up to `stream_idle_ms` against a hung upstream. An upgraded WebSocket connection holds one `max_in_flight` permit for its whole lifetime.
- WebSocket bytes after a 101 are not counted against `max_body_bytes`. A gRPC request stream is a request body and still is: the limit is `limits.max_body_bytes` (at most 1 GiB, 1073741824, per call), and a route's `max_body_bytes` can only lower it, never raise it. Raise `limits.max_body_bytes` for long client or bidi streams. A stream that exceeds the limit fails with 413 `body_too_large`, so no gRPC call can carry more than 1 GiB of request bytes in total.
- HTTP/1 response trailers are not forwarded (Pingora 0.9.1). gRPC trailers travel over HTTP/2 and are forwarded.
- Upstream TLS verification cannot be disabled. `tls.server_name` must be a DNS name (no IP literal or numeric host, port, wildcard or underscore), because an empty or odd SNI would weaken verification. Connection pools are kept separate per backend (keyed by backend id and its `ca_file` certificates), so one backend's trust roots never serve another. A handshake or verification failure is 502 `upstream_tls`; a handshake timeout is 504 `upstream_timeout`.
- SIGINT stops immediately without draining; only SIGTERM drains.
- **Reload and symlinked configuration paths:** `serve` canonicalises the `--config` path once at startup, and every reload (SIGHUP, admin socket, `gatewayd reload`) re-reads the file that path pointed to at that moment. Deployments that swap a symlink, such as a Kubernetes ConfigMap volume (`gateway.json -> ..data/gateway.json`) or `current -> releases/N`, need a restart to pick up the new target: the reload keeps reading the old one. The symptom is `changed: false` after an edit (the old release directory still exists) or a `CONFIG_INVALID` I/O error (it was deleted). Edit the file in place, or restart.
- **Restart-only changes:** certificate rotation, listener changes, `admin.socket_path` and `telemetry.metrics_address` need a restart.
- **Prepare timeout:** a reload whose prepare exceeds 30 s reports `prepare_timeout` and keeps the old configuration; the stuck prepare thread finishes in the background, and reloads answer `reload_in_progress` until it does.
- **Pinned count:** pinned-request counts in `/v1/status` are approximate.
- **Idle WebSocket:** an idle upgraded WebSocket on a drained generation ends at `stream_idle_ms`, not at the 60 s drain.
- **Example socket path:** `examples/standalone` configs use `/run/gateway/admin.sock`, which needs a root-created directory; for local runs use `examples/standalone/gateway-dev.json`, whose socket is under `/tmp/zaaf-gracia-dev` (V8).
- A microsecond race remains between releasing the probe sockets and Pingora's bind. Follow-up: hand the probed file descriptors to Pingora through its `ListenFds` API.
- Pingora 0.9.1 has no read timeout on HTTP/2 downstream request bodies (h2c, or h2 over TLS); a trickling body holds an in-flight slot until the upstream read timeout fires (`upstream_header_ms`, or `stream_idle_ms` for stream requests).
- JWT: the token comes only from exactly one `Authorization: Bearer <token>` header; several `Authorization` headers, or a value that is not visible ASCII, give 401. The token is at most 8192 bytes (larger tokens, for example with many group claims, give 401). `sub` must be a non-empty string of at most 256 bytes without control characters, otherwise 401. Only RS256 with a `kid` from the configured JWKS; `alg: none`, HMAC and other algorithms, `crit` headers and `typ` other than `JWT`/`at+jwt` are refused. Issuer and keys come only from the policy, never from the token. A route binds at most one JWT policy (`CONFLICTING_POLICIES`). There are no authorization rules yet, so V4 never answers 403. A duplicated member name in a token's JSON header or claims resolves to its last value; the signature covers the exact bytes, so only the issuer can produce such a token.
- JWKS keys: only RSA public keys with a `kid` are used, with an odd public exponent of at least 65537, an odd modulus of 2048 to 8192 bits, `use` absent or `sig`, `alg` absent or `RS256`, and `key_ops` (if present) containing `verify`. A key carrying any private member (`d`, `p`, `q`, `dp`, `dq`, `qi`, `oth`) is ignored, as are other key types and a `kid` listed twice with different keys. A document needs at most 64 keys and at least one usable key, or the fetch counts as failed.
- JWKS freshness: the first fetch happens at startup; the next one is due at `min(refresh_seconds, 3/4 of max_stale_seconds)` (whole seconds, at least 1 s) after the last success, so it is under way before the keys go stale. A failed fetch is retried after `min(refresh_seconds, 5 s)` and the last good keys stay usable until `max_stale_seconds` after they were fetched, then the route fails closed with 503. A token with an unknown `kid` is refused at once (401) and triggers at most one early refetch per 10 s; the request never waits for it. Revocation is limited to this: a key removed from the JWKS stays trusted until the next successful fetch.
- Rate limits are per node, not a cluster quota: N gateway nodes allow up to N times the configured rate. Each policy has its own buckets, and `jwt_subject` buckets are per policy and subject, so equal `sub` values from different issuers never share a bucket. The JWT policy runs before rate limits, so refused tokens never spend a bucket, and a `jwt_subject` limit needs a JWT policy on the same route (`MISSING_DEPENDENCY`). When a route lists several rate limits they are checked in the order listed and each spends its token before the next is checked, so a request refused by a later limit has still spent the tokens of the earlier ones (fail closed). About 100 000 keys are tracked per policy: the bound is per shard (16 shards of 6 250 keys, by key hash), so a new key can be answered 429 while its shard is full even though the policy tracks fewer than 100 000 keys in total. `client_ip` keys are the full peer address (an IPv6 address is not grouped by /64, so one client can use many keys). When a shard is full, only buckets that have refilled completely are evicted, and a new key that finds no room is answered 429 with a `Retry-After` for the earliest time room can appear, rather than let through.
- Path hygiene models one level of percent-decoding: `%2e` forms and `;`/`%3b` parameter forms of dot segments are rejected with 400, but double-encoded forms such as `%252e` and backslashes are forwarded raw.
- Lua plugins are trusted administrator code (ADR-003). Each call runs in a fresh environment without `pcall`/`xpcall`, coroutines, `io`, `os`, `package`, `debug`, `require`, `load`, `print`, `collectgarbage`, `getmetatable`/`setmetatable` (string methods still work), `string.dump`, `string.pack`, `string.packsize` or `string.unpack`. It runs under the bundle manifest's `limits` (at most 10 ms, 100 000 VM instructions and 8 MiB). The instruction count and the deadline are checked every 100 instructions.
- Lua library calls are bounded before they run, and check the deadline themselves:
  - string arguments (and the results of `string.rep` and `table.concat`) are at most 64 KiB;
  - `table.move`, `table.unpack`, `table.concat`, `table.sort`, and `table.insert`/`table.remove` with a position touch at most 16 384 items;
  - library calls nest at most 8 deep;
  - a pattern search (`find`, `match`, `gmatch`, `gsub`) is refused when its estimated worst case is too high. The estimate depends on the content of the value as well as its length (the longest run of bytes each repeated class can match), and `gsub` replacements are charged per match. In practice, realistic anchored patterns work on header-sized values (8 KiB); values with long runs of the repeated class (for example trimming a value that is mostly spaces) are refused; an unanchored pattern that starts with `.-` or `.*` is estimated pessimistically, so anchor it with `^`.
  - A refused call ends the invocation as a budget failure, 500 `plugin_failed`.
- Two residual overshoots remain, both in code only the trusted plugin can write. A single VM instruction cannot be interrupted: comparing multi-MiB strings that are mostly NUL bytes (which only the plugin's own code can build) keeps a worker busy for 0.6 to 1.75 s per call on a fast machine (Apple M4, release build), longer on a slower one. And the iterator returned by `string.gmatch` is not checked per call, so passing it as a `gsub` replacement runs without a deadline check for at most one `gsub` (about 3 ms measured in a release build). The base and `math` functions, which can also be used as `gsub` replacements or `table.sort` comparators, check the deadline on every call.
- The client is still answered within `queue_timeout_ms` + the invocation's `max_execution_ms` (at most 10 ms) + 100 ms: 500 if the call started, 503 if it was still queued. Requests waiting for a plugin hold an in-flight slot, so keep `max_in_flight` well above `threads + queue_capacity`, or a saturated executor can starve routes without plugins. When a Lua executor is dropped (on the janitor thread, when the last generation holding it is dropped, since generations can share one) or a new one is discarded by a reload that did not publish it, the gateway waits at most `queue_timeout_ms` + the longest `max_execution_ms` + 1 s for its threads, then detaches any that are still busy and logs `lua_worker_detached` (`warn`, with the thread name) through the access-log queue, so a stderr nobody reads cannot block that thread. Executors still held when the process exits are not joined.
- Plugins see the method, the path without its query, the route and request ids, and every request header except `authorization`, `proxy-authorization` and `cookie`; headers whose value is not visible ASCII are not shown. They can only set, append or remove non-protected request headers (not `host`, framing or hop-by-hop headers, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip` or `x-request-id`), with visible-ASCII values. A route's plugins run in `plugin_ids` order after routing and the route's policies, so a request refused by a policy (401, 429 or 503) never runs a plugin, and each plugin sees the original request. A failing plugin answers 500 `plugin_failed` and the upstream is not called; a full executor queue, or a call that waited longer than `queue_timeout_ms`, answers 503 `plugin_overloaded`.
- Each executor thread keeps one Lua state per loaded bundle, so Lua memory is bounded by `threads × bundles × max_memory_bytes`.
- Upstream health is per node. N gateway nodes send N times the probe load, and may briefly disagree about an endpoint. Probes of an endpoint behind a load balancer test the balancer, not an instance.
- A new or reset endpoint starts healthy (optimistic start), so a dead one gets traffic until detection trips: with active probes only, for at most `unhealthy_threshold × (interval_ms + timeout_ms)`; with passive detection, for `consecutive_failures` failed requests.
- Passive detection treats `upstream_invalid` and errors after the response head as neither success nor failure, so an endpoint that answers garbage is ejected only by active HTTP probes.
- The 8 KiB probe head cap applies to HTTP/1.1 probes. An HTTP/2 probe's head is bounded by HTTP/2's header-list limit instead.
- Detecting an HTTP/2 stream reset by the upstream relies on the text of h2's error (`stream error received: ...`), because `h2` is not a direct dependency. A future h2 release that rewords it would make such resets neutral again; an end-to-end test (`tests/integration/test_passive_outcomes.py`) fails if that happens.
- Narrow windows, each lasting a few instructions up to one janitor pass (1 s). None of them can send a request twice:
  - a request that picks an endpoint just as another request ejects it still goes to that endpoint (its outcome is then ignored);
  - a request that finds the last usable endpoint or half-open unit of its backend taken in that same instant is drawn again among the route's other backends, which is one pick outside their usual rotation;
  - an outcome that arrives after its endpoint was ejected, or recovered, belongs to an ended period and is not counted;
  - two reloads published within one janitor pass can drop the probe and ejection samples of a backend that the first one added, until it is published again.
- Health checks use HTTP or TCP/TLS; the gRPC health-checking protocol (`grpc.health.v1`) is not supported. Balancing is weighted round-robin only, and there is no retry to another endpoint.

## Test

```sh
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
python3 -m venv .venv-e2e
.venv-e2e/bin/pip install -r tests/integration/requirements.txt
.venv-e2e/bin/python -m pytest tests/integration -q
```

`tests/performance/baseline.py` runs the NFR-02/03 profile: a constant request rate (default 1000 requests/s for 900 s over 100 routes) against one local echo upstream through `gatewayd serve`. It needs the release binary, the packages in `tests/integration/requirements.txt` and the load generator [`oha`](https://github.com/hatoo/oha) on `PATH` (or `--oha PATH`):

```sh
python3 tests/performance/baseline.py --output baseline.json [--rate 1000] [--duration 900] [--routes 100]
```

It samples `/metrics` every 10 s and writes one JSON file with the raw `oha` output, tool versions, the RSS and open-descriptor trend and the internal `pre_upstream` p99. It is not part of CI. Results are published as measured, pass or fail, and compared against NFR-02/03; nothing is hidden.

CI runs the same steps on Linux amd64 and arm64. Upstream h2c is verified there and on macOS arm64.

Web console: see [apps/web-console/README.md](apps/web-console/README.md) (`pnpm test`, `pnpm test:e2e`). Local console: see [python/local-console/README.md](python/local-console/README.md) (`pytest`, `pnpm test:e2e:local`; live traffic against a real gatewayd: `pnpm test:e2e:traffic`).


## Layout

| Path | Contents |
|---|---|
| `apps/gatewayd/` | CLI and process lifecycle |
| `apps/web-console/` | Browser console: U1 example mode alone, U2 local console when served by `zaaf-console` |
| `python/local-console/` | `zaaf-console`: local console backend (FastAPI, 127.0.0.1 only) |
| `crates/gateway-config/` | Native config parser, compiler and route matcher (no I/O) |
| `crates/gateway-lua/` | Lua plugin bundles, sandbox and bounded executor (no Pingora) |
| `crates/gateway-policy/` | JWT (RS256) validation, JWKS parsing and freshness, per-node token buckets (no Pingora, no I/O) |
| `crates/gateway-runtime/` | Snapshots, capability gate, Pingora request path, deadline |
| `crates/gateway-telemetry/` | Metrics registry and `/metrics` endpoint, access-log line and redaction (no Pingora) |
| `tests/performance/` | NFR-02/03 baseline load script (not in CI) |
| `tests/integration/` | End-to-end tests against the release binary |
| `deploy/` | VM install scripts, systemd unit, container recipe, packaging and install tests |
| `docs/runbooks/` | Operator runbooks: VM install, upgrade, rollback, release |
| `docs/` | PRD, technical design, ADRs, implementation plan, acceptance matrix, UI and brand specs |
| `contracts/` | Native config JSON Schema, Lua plugin manifest schema, control/plugin proto |
| `examples/` | Standalone and Kubernetes example configurations |
| `plugins/lua/` | Example Lua plugin bundles (`add-header`) |
| `assets/brand/` | Logo |

Start with [docs/PRD.md](docs/PRD.md), then [docs/TECHNICAL_DESIGN.md](docs/TECHNICAL_DESIGN.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
