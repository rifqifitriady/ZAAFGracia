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
| Gateway errors 400 `bad_request`, 404 `no_route`, 413, 431, 502 (`upstream_unavailable`, `upstream_invalid`, `upstream_tls`), 503 `overloaded`, 504; JSON access log on stderr (including `jwt_policy`: the id of the JWT policy that validated the request's token, otherwise null; null when the JWT policy or a rate limit refused the request (401, 429, 503 `jwks_unavailable`), even when the token was valid, and set on plugin failures (500 `plugin_failed`, 503 `plugin_overloaded`) after an accepted token; never the subject) | Implemented (V2, `upstream_tls` V3) |
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and `X-Forwarded-For` set to the peer IP | Implemented (V2, `;` forms V3) |
| HTTPS listeners: certificate chain and key loaded and checked at startup (`TLS_UNAVAILABLE` exit 3, `TLS_INVALID` exit 1, before binding); ALPN `h2` + `http/1.1` when `http2` is true | Implemented (V3) |
| Upstream TLS: SNI = `server_name`, chain and hostname always verified, `ca_file` or the system trust store, ALPN from `backend.protocol`; failures are 502 `upstream_tls` | Implemented (V3) |
| gRPC (unary, client, server and bidi streaming; status, trailers, `grpc-timeout` and cancellation forwarded), WebSocket, SSE; `timeouts.stream_idle_ms` (default 300000) for streams. gRPC needs an `http2: true` listener (h2c, or h2 via ALPN on HTTPS) and an `HTTP2` backend. WebSocket is HTTP/1.1 `Upgrade: websocket` only: Pingora 0.9.1 forwards no other upgrade (no RFC 8441 WebSocket over HTTP/2) | Implemented (V3) |
| JWT (RS256): `Authorization: Bearer` (exactly one header, visible ASCII only, token at most 8192 bytes) validated against the policy's JWKS (`kid` lookup, `iss`, `aud`, `exp`/`nbf`/`iat` with `clock_skew_seconds`, `sub` required, non-empty, at most 256 bytes, no control characters); 401 `unauthorized` with `WWW-Authenticate`, 503 `jwks_unavailable` until the JWKS is fetched or once it is older than `max_stale_seconds` | Implemented (V4) |
| Local rate limit: per-node token bucket per `client_ip` or `jwt_subject` (`rate_per_second`, `burst`); 429 `rate_limited` with `Retry-After` | Implemented (V4) |
| Lua header plugins (SDK `gateway.lua/v1`): bundles under `plugin_root` loaded and compiled at startup (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1, before binding); `before_upstream` set/append/remove of non-protected request headers on a bounded executor (`lua_executor`); 503 `plugin_overloaded`, 500 `plugin_failed` | Implemented (V5) |
| Atomic reload (`POST /v1/reload`, `gatewayd reload`, SIGHUP), admin socket (`/health/live`, `/health/ready`, `/v1/status`), drain of retired generations | Implemented (V6a, state carry-over V6b) |
| Total request deadline (`timeouts.total_ms`) | Not yet; reported as `NOT_ENFORCED` when greater than 0 |
| Metrics endpoint, log levels | Not yet (V7); `telemetry.metrics_address` and `log_level` are reported as `NOT_ENFORCED` |
| Web console (`apps/web-console`) | U1 example mode when opened alone (`pnpm dev`): one in-memory draft of the example config with a structure-only schema check. See [apps/web-console/README.md](apps/web-console/README.md). |
| Local console U2 (`python/local-console`) | Implemented: `zaaf-console` serves the console on 127.0.0.1 with an `admin` sign-in (default `admin123`, must be changed at first sign-in), keeps one versioned draft of a `--config` file, and validates and explains it with the real `gatewayd check`/`explain` (static only). Apply is not available (U3). See [python/local-console/README.md](python/local-console/README.md). |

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

## Use

```sh
target/release/gatewayd check --config examples/standalone/gateway.json --output json
target/release/gatewayd explain --config examples/standalone/gateway.json \
  --host api.localhost --method GET --path /api/orders --output json
target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
```

`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, which `serve` enforces; `gateway-jwt.json` binds a JWT policy too: a request with a Bearer token gets 503 `jwks_unavailable` because its `jwks_url` (`issuer.example.test`) cannot be fetched, and a request without one gets 401 first; `gateway-lua.json` binds a rate-limit policy and a Lua plugin, and `serve` runs both: the plugin adds `x-gateway` to requests the policy lets through. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM is graceful: Pingora always waits the full 55 s grace period, then up to 5 s to stop, so shutdown takes about 60 s even when idle (a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first). SIGINT stops immediately. SIGQUIT is treated like SIGTERM; listening sockets are never handed to an upgrade socket.

### Startup, readiness and failure behaviour

- Listener certificates and keys and upstream `ca_file` bundles are read once at startup. A missing or unreadable file fails with `TLS_UNAVAILABLE` (exit 3); a file that is not PEM, a key that does not match its certificate, or an expired listener certificate fails with `TLS_INVALID` (exit 1). Expiry is checked for listener certificates only: certificates in a `ca_file` are not checked at startup, so an expired CA fails later at handshake time as 502 `upstream_tls`. Use absolute paths for `certificate_file`, `private_key_file` and `ca_file`: relative paths are resolved against gatewayd's working directory (not the config file's directory), and under systemd that is `/`, so a relative path fails with `TLS_UNAVAILABLE`. Listener files are loaded before any socket is bound. Private keys must be unencrypted PEM: a passphrase-protected key is not supported and fails with `TLS_INVALID`. `check` validates their shape only and never reads them. Replacing a listener certificate or key requires a restart; a reload does not notice changed contents at an unchanged path (an upstream `ca_file` is re-read on every reload, see [Reload and admin socket](#reload-and-admin-socket)).
- Plugins bound by a route are loaded at startup, before any socket is bound, and again on every reload: `plugin_root` (relative paths resolve against the configuration file's directory) must be a directory; each bundle is `plugin_root/<bundle>/manifest.json` plus `plugin.lua`, with no symbolic links inside the root. A missing or unreadable file fails with `PLUGIN_UNAVAILABLE` (exit 3); an invalid manifest, a script that does not compile (bytecode is refused), or a plugin `config` that does not match the bundle's `config_schema` fails with `PLUGIN_INVALID` (exit 1, pointer into `/spec/plugins/N`). Unbound plugins are not loaded and are reported as `NOT_ENFORCED`. Replacing a bundle takes effect on the next reload.
- Listener ports are probed and held until just before Pingora binds. A busy or overlapping listener address (for example `0.0.0.0:P` together with `127.0.0.1:P`) fails with `LISTENER_UNAVAILABLE` and exit 3.
- Once every listener accepts TCP connections, the gateway logs one `{"event":"ready"}` line. If that does not happen within 35 s it fails with `LISTENER_UNAVAILABLE` and exit 3.
- A panic is fatal (exit 3, one safe log line) only before readiness and on the access-log thread. After readiness a panic drops only its own connection.
- JWT policies bound to a route fetch their `jwks_url` in the background from startup (one `jwks-refresh` thread; a JWT policy bound to no route is not loaded and fetches nothing): HTTPS with certificate and hostname verification against the system trust store (OpenSSL's `SSL_CERT_FILE`/`SSL_CERT_DIR` apply), 256 KiB body limit, connect 3 s, read and write 5 s, 10 s per fetch. `jwks_url` must be an `https://` URL with a DNS host name: IP literals, numeric hosts (a last label that is all digits or `0x` hex), user info, fragments and non-ASCII characters are rejected at compile time (`INVALID_VALUE`). Until the first fetch succeeds those routes answer 503 `jwks_unavailable` to requests that carry a Bearer token (requests without one get 401 first). Each fetch logs `jwks_refreshed` or `jwks_refresh_failed` with the policy id and a short reason, never the URL or keys.

### Reload and admin socket

`serve` applies a new configuration without restarting and without dropping connections.

- **Triggers.** All four read the same file, the path given to `serve --config`, which is canonicalised once at startup; a caller never supplies a path.
  - `SIGHUP`. Signals that arrive while a reload runs coalesce into one more reload. A SIGHUP before the startup readiness line is logged as `reload_ignored` and dropped.
  - `POST /v1/reload` on the admin socket.
  - `gatewayd reload --socket PATH`, a client for the same endpoint.
  - `systemctl reload`, once a unit runs `ExecReload=gatewayd reload --socket PATH` (the unit file ships with V8; this repository has none yet).
- **Pipeline.** Reloads run one at a time, never on a Pingora worker. The file is read (at most 4 MiB), parsed and compiled like `check`; it is compared with the running configuration (restart-only changes are refused); the candidate is prepared on a `reload-prepare` thread (DNS, `ca_file`, Lua bundles, policies) with a 30 s deadline; every JWKS cache that has no keys yet (a new or changed JWT policy) gets up to 5 s to fetch them (a JWT route without keys answers 503 until they arrive); then the new generation is published atomically. Each request uses the generation that was current when it started.
- **A failed reload keeps the running configuration.** An unreadable or invalid file (422 `CONFIG_INVALID`), a restart-only change (409 `RESTART_REQUIRED`), a prepare error, a prepare that exceeds 30 s (504 `prepare_timeout`) or a panic (500 `internal`) leave the running generation untouched. Errors carry a code, a JSON pointer and a message, never configuration values. While a timed-out prepare thread is still running, every reload answers 409 `reload_in_progress` (busy); the thread finishes in the background and its result is discarded. An admin reload that finds another one running also answers 409 `reload_in_progress`.
- **What needs a restart.** A reload that changes any of these is refused as a whole with `RESTART_REQUIRED`:
  - the number of listeners, or a listener's `id`, `address`, `protocol`, `http2` or certificate and key paths (the contents of a certificate file at an unchanged path are not compared; restart to pick up a rotated certificate);
  - `admin.socket_path`;
  - `telemetry.metrics_address`.

  Everything else is hot: routes, backends and their endpoints (DNS is resolved again), `ca_file`, policies, plugins and Lua bundles, `limits` and `timeouts`. New requests see the new values; a request already running keeps the generation it started with. `limits.max_in_flight` is one process-wide counter, and each request compares it with the limit of the generation it uses, so a lower or higher limit applies to the next requests at once.
- **Generations.** Every published configuration gets a generation number: 1 at startup, then strictly increasing. Numbers are process-local; a restart starts again at 1. A file identical to the active one still publishes a new generation (DNS and `ca_file` are read again) and answers `changed: false`; `changed` compares `config_sha256`, the SHA-256 of the raw file bytes, with that of the active generation.
- **State carried over (V6b).** A reload keeps the runtime state of every definition that did not change and starts the rest fresh. The first three rows are reported with a `state_reset` log event (see Logs); the last row is not.

  | State | Kept when | Otherwise |
  |---|---|---|
  | Rate-limit buckets | a policy with the same `id` and exactly the same settings (the whole policy object: `rate_per_second`, `burst`, `key`) | a changed policy starts with a full bucket and logs `state_reset` with `kind` `rate_limit`. A new or a removed policy is not a reset (nothing existed to lose). Which routes bind the policy is not part of it: rebinding keeps the bucket |
  | JWKS caches | a JWT policy with the same `id` and exactly the same settings: its keys carry over with no refetch and no 503 window. One process-wide refresher keeps every live cache fresh, so a carried cache is fetched once per refresh period, not once per reload | a changed JWT policy (any field, for example `audience`) gets an empty cache and logs `state_reset` with `kind` `jwks`. Every cache without keys, including a new policy's, is fetched for up to 5 s before the generation is published; if that fails the generation is published anyway and the policy's routes answer 503 `jwks_unavailable` (fail closed) until keys arrive |
  | Lua executor | the ordered list of bound bundles (id and content fingerprint of manifest and script) and `lua_executor` (`threads`, `queue_capacity`, `queue_timeout_ms`) are unchanged. A change of only a plugin's `config` keeps the executor; the new generation passes its own `config` per call | a changed or reordered bundle, a changed bundle script or manifest, a changed `lua_executor`, or removing every plugin binding starts a new executor (or none) and logs `state_reset` with `kind` `lua_pool` and `id` `lua_executor`. While generations overlap the old executor keeps running for the requests that use it, so the number of Lua threads can briefly exceed `lua_executor.threads`; it stops when its generation is dropped (no request uses it any more). A first executor, where none ran before, is not a reset |
  | Round-robin positions and resolved DNS addresses | never: they belong to one generation | they start over with every reload, and this is not reported |

  Bundles are loaded, compiled and checked against their `config_schema` on every reload, even when the executor is shared, so an invalid bundle or plugin `config` still rejects the reload. Old state ends when the last request using its generation finishes.
- **Retention and drain.** A retired generation is kept while any request still uses it. Of the retired generations that are still in use, the newest 3 are kept without a limit. Each older one gets a 60 s drain deadline; after it, the next request or response body chunk of a request still running on that generation (a WebSocket frame included) fails with `generation_drained` and the connection is closed. An idle upgraded WebSocket sends no chunks, so it lives until `timeouts.stream_idle_ms`, not until the drain ends. A janitor thread checks once a second, drops retired generations that nothing uses any more, and logs `generation_drained`.
- **Shutdown.** At SIGTERM, SIGQUIT or SIGINT `/health/ready` turns 503 with `reasons: ["shutting_down"]` and stays so for the 55 s grace period. Reloads are refused with 503 `shutting_down` from then on (and with 503 `not_ready` until the startup readiness line).
- **Admin socket.** `admin.socket_path` is a Unix socket opened by `serve` on its own threads (not a Pingora service).
  - The parent directory must exist and must not be writable by every user. A stale socket file (nothing accepts connections on it) is replaced. A live socket, or any other file at the path, stops startup with `ADMIN_UNAVAILABLE` at `/spec/admin/socket_path` (exit 3). The socket is created with mode 0660 and the process's group; membership of that group is the access control. It is removed on exit.
  - Endpoints: `GET /health/live` (200), `GET /health/ready` (200, or 503 with `reasons`: `listeners_not_accepting`, `shutting_down`), `GET /v1/status` (version, generation, `config_sha256`, `activated_at_ms`, readiness, listeners, retained generations with `pinned` and `draining`, the last reload, enforced capabilities) and `POST /v1/reload` (200 with `generation`, `previous`, `changed` and `warnings`). An unknown path is 404; a wrong method is 405 with `Allow`. Errors are `application/problem+json` with `type`, `title`, `status`, `code`, `request_id` and `errors[]`.
  - Limits: HTTP/1.1 with `Connection: close` (only the first request of a connection is answered), a request head of at most 8 KiB that must arrive completely within 5 s, no request body, and 8 connections at once (more get 503 `busy`).
- **CLI.** `gatewayd reload --socket PATH` and `gatewayd status --socket PATH` accept `--output text|json`. The client waits up to 45 s for an answer (30 s prepare, 5 s JWKS, and a margin). Exit codes: 0 success; 1 the reload was rejected (HTTP 409 or 422); 2 invalid arguments; 3 the socket cannot be reached (a permission error hints at the group), or any other answer (503, 504, 500, a malformed reply, no answer in time).
- **Logs.** Each reload logs a `reload` event with `trigger` (`admin` or `sighup`), `result`, `generation`, `previous`, `changed` and the problem codes and pointers; `generation_drained` is logged when a retired generation is dropped. After the new generation is published, each reset state logs `{"level":"info","event":"state_reset","kind":"rate_limit"|"jwks"|"lua_pool","id":...}`: `id` is the policy id, or `lua_executor` for the Lua executor. A reload that resets nothing logs no `state_reset`. `gatewayd` has no metric for it yet.

### Known limitations

- `timeouts.total_ms` is `NOT_ENFORCED`: Pingora 0.9.1 has no per-request deadline.
- Stream timeouts are chosen from the request, because Pingora 0.9.1 fixes the upstream read timeout before the request is sent. A request with `Upgrade: websocket`, `content-type: application/grpc*` or `Accept: text/event-stream` uses `timeouts.stream_idle_ms` (default 300000) as the upstream read timeout for the wait for the response head and for every upstream read, and as the HTTP/1 downstream read timeout. Idle is enforced per direction. Every other request uses `upstream_header_ms` for the head and between upstream body chunks, so a streaming response to a request without those signals is cut after `upstream_header_ms` of silence.
- Any client can opt into the long timeout by sending any of the three signals (`Upgrade: websocket`, `content-type: application/grpc*`, `Accept: text/event-stream`), on any route. Such a request (or each such HTTP/2 stream) can therefore hold an in-flight permit for up to `stream_idle_ms` against a hung upstream. An upgraded WebSocket connection holds one `max_in_flight` permit for its whole lifetime.
- WebSocket bytes after a 101 are not counted against `max_body_bytes`. A gRPC request stream is a request body and still is: the limit is `limits.max_body_bytes` (at most 1 GiB, 1073741824, per call), and a route's `max_body_bytes` can only lower it, never raise it. Raise `limits.max_body_bytes` for long client or bidi streams. A stream that exceeds the limit fails with 413 `body_too_large`, so no gRPC call can carry more than 1 GiB of request bytes in total.
- HTTP/1 response trailers are not forwarded (Pingora 0.9.1). gRPC trailers travel over HTTP/2 and are forwarded.
- Upstream TLS verification cannot be disabled. `tls.server_name` must be a DNS name (no IP literal or numeric host, port, wildcard or underscore), because an empty or odd SNI would weaken verification. Connection pools are kept separate per backend (keyed by backend id and its `ca_file` certificates), so one backend's trust roots never serve another. A handshake or verification failure is 502 `upstream_tls`; a handshake timeout is 504 `upstream_timeout`.
- SIGINT stops immediately without draining; only SIGTERM drains.
- **Restart-only changes:** certificate rotation and listener changes need a restart.
- **Prepare timeout:** a reload whose prepare exceeds 30 s reports `prepare_timeout` and keeps the old configuration; the stuck prepare thread finishes in the background, and reloads answer `reload_in_progress` until it does.
- **Pinned count:** pinned-request counts in `/v1/status` are approximate.
- **Idle WebSocket:** an idle upgraded WebSocket on a drained generation ends at `stream_idle_ms`, not at the 60 s drain.
- **Example socket path:** `examples/standalone` configs use `/run/gateway/admin.sock`, which needs a root-created directory; for local runs point `admin.socket_path` at a private directory (V8 ships a dev example).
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
- The client is still answered within `queue_timeout_ms` + the invocation's `max_execution_ms` (at most 10 ms) + 100 ms: 500 if the call started, 503 if it was still queued. Requests waiting for a plugin hold an in-flight slot, so keep `max_in_flight` well above `threads + queue_capacity`, or a saturated executor can starve routes without plugins. On shutdown the gateway waits at most `queue_timeout_ms` + the longest `max_execution_ms` + 1 s for the Lua threads, then detaches any that are still busy and prints a plain-text warning on stderr.
- Plugins see the method, the path without its query, the route and request ids, and every request header except `authorization`, `proxy-authorization` and `cookie`; headers whose value is not visible ASCII are not shown. They can only set, append or remove non-protected request headers (not `host`, framing or hop-by-hop headers, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip` or `x-request-id`), with visible-ASCII values. A route's plugins run in `plugin_ids` order after routing and the route's policies, so a request refused by a policy (401, 429 or 503) never runs a plugin, and each plugin sees the original request. A failing plugin answers 500 `plugin_failed` and the upstream is not called; a full executor queue, or a call that waited longer than `queue_timeout_ms`, answers 503 `plugin_overloaded`.
- Each executor thread keeps one Lua state per loaded bundle, so Lua memory is bounded by `threads × bundles × max_memory_bytes`.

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

CI runs the same steps on Linux amd64 and arm64. Upstream h2c is verified there and on macOS arm64.

Web console: see [apps/web-console/README.md](apps/web-console/README.md) (`pnpm test`, `pnpm test:e2e`). Local console: see [python/local-console/README.md](python/local-console/README.md) (`pytest`, `pnpm test:e2e:local`).


## Layout

| Path | Contents |
|---|---|
| `apps/gatewayd/` | CLI and process lifecycle |
| `apps/web-console/` | Browser console: U1 example mode alone, U2 local console when served by `zaaf-console` |
| `python/local-console/` | `zaaf-console`: local console backend (FastAPI, 127.0.0.1 only) |
| `crates/gateway-config/` | Native config parser, compiler and route matcher (no I/O) |
| `crates/gateway-lua/` | Lua plugin bundles, sandbox and bounded executor (no Pingora) |
| `crates/gateway-policy/` | JWT (RS256) validation, JWKS parsing and freshness, per-node token buckets (no Pingora, no I/O) |
| `crates/gateway-runtime/` | Snapshots, capability gate, Pingora request path |
| `tests/integration/` | End-to-end tests against the release binary |
| `docs/` | PRD, technical design, ADRs, implementation plan, acceptance matrix, UI and brand specs |
| `contracts/` | Native config JSON Schema, Lua plugin manifest schema, control/plugin proto |
| `examples/` | Standalone and Kubernetes example configurations |
| `plugins/lua/` | Example Lua plugin bundles (`add-header`) |
| `assets/brand/` | Logo |

Start with [docs/PRD.md](docs/PRD.md), then [docs/TECHNICAL_DESIGN.md](docs/TECHNICAL_DESIGN.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
