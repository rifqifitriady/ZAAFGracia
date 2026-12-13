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
| Gateway errors 400 `bad_request`, 404 `no_route`, 413, 431, 502 (`upstream_unavailable`, `upstream_invalid`, `upstream_tls`), 503 `overloaded`, 504; JSON access log on stderr | Implemented (V2, `upstream_tls` V3) |
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and `X-Forwarded-For` set to the peer IP | Implemented (V2, `;` forms V3) |
| HTTPS listeners: certificate chain and key loaded and checked at startup (`TLS_UNAVAILABLE` exit 3, `TLS_INVALID` exit 1, before binding); ALPN `h2` + `http/1.1` when `http2` is true | Implemented (V3) |
| Upstream TLS: SNI = `server_name`, chain and hostname always verified, `ca_file` or the system trust store, ALPN from `backend.protocol`; failures are 502 `upstream_tls` | Implemented (V3) |
| gRPC (unary, client, server and bidi streaming; status, trailers, `grpc-timeout` and cancellation forwarded), WebSocket, SSE; `timeouts.stream_idle_ms` (default 300000) for streams. gRPC needs an `http2: true` listener (h2c, or h2 via ALPN on HTTPS) and an `HTTP2` backend. WebSocket is HTTP/1.1 `Upgrade: websocket` only: Pingora 0.9.1 forwards no other upgrade (no RFC 8441 WebSocket over HTTP/2) | Implemented (V3) |
| JWT and local rate limit | Not yet (V4); `serve` refuses routes that bind policies |
| Lua header plugins (SDK `gateway.lua/v1`): bundles under `plugin_root` loaded and compiled at startup (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1, before binding); `before_upstream` set/append/remove of non-protected request headers on a bounded executor (`lua_executor`); 503 `plugin_overloaded`, 500 `plugin_failed` | Implemented (V5) |
| Reload and admin socket | Not yet (V6); `admin.socket_path` is reported as a `NOT_ENFORCED` warning at startup |
| Total request deadline (`timeouts.total_ms`) | Not yet; reported as `NOT_ENFORCED` when greater than 0 |
| Metrics endpoint, log levels | Not yet (V7); `telemetry.metrics_address` and `log_level` are reported as `NOT_ENFORCED` |
| Web console U1 (`apps/web-console`) | Prototype: edits one in-memory draft of the example config with a structure-only schema check; not connected to a gateway. Validate/Explain/Apply are disabled (need U2/U3). See [apps/web-console/README.md](apps/web-console/README.md). |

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

`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, so `serve` rejects it with `CAPABILITY_UNAVAILABLE` until V4. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM is graceful: Pingora always waits the full 55 s grace period, then up to 5 s to stop, so shutdown takes about 60 s even when idle (a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first). SIGINT stops immediately. SIGQUIT is treated like SIGTERM; listening sockets are never handed to an upgrade socket.

### Startup, readiness and failure behaviour

- Listener certificates and keys and upstream `ca_file` bundles are read once at startup. A missing or unreadable file fails with `TLS_UNAVAILABLE` (exit 3); a file that is not PEM, a key that does not match its certificate, or an expired listener certificate fails with `TLS_INVALID` (exit 1). Expiry is checked for listener certificates only: certificates in a `ca_file` are not checked at startup, so an expired CA fails later at handshake time as 502 `upstream_tls`. Use absolute paths for `certificate_file`, `private_key_file` and `ca_file`: relative paths are resolved against gatewayd's working directory (not the config file's directory), and under systemd that is `/`, so a relative path fails with `TLS_UNAVAILABLE`. Listener files are loaded before any socket is bound. Private keys must be unencrypted PEM: a passphrase-protected key is not supported and fails with `TLS_INVALID`. `check` validates their shape only and never reads them. Replacing a certificate requires a restart (hot reload is planned for V6).
- Plugins bound by a route are loaded once at startup, before any socket is bound: `plugin_root` (relative paths resolve against the configuration file's directory) must be a directory; each bundle is `plugin_root/<bundle>/manifest.json` plus `plugin.lua`, with no symbolic links inside the root. A missing or unreadable file fails with `PLUGIN_UNAVAILABLE` (exit 3); an invalid manifest, a script that does not compile (bytecode is refused), or a plugin `config` that does not match the bundle's `config_schema` fails with `PLUGIN_INVALID` (exit 1, pointer into `/spec/plugins/N`). Unbound plugins are not loaded and are reported as `NOT_ENFORCED`. Replacing a bundle requires a restart (hot reload is planned for V6).
- Listener ports are probed and held until just before Pingora binds. A busy or overlapping listener address (for example `0.0.0.0:P` together with `127.0.0.1:P`) fails with `LISTENER_UNAVAILABLE` and exit 3.
- Once every listener accepts TCP connections, the gateway logs one `{"event":"ready"}` line. If that does not happen within 35 s it fails with `LISTENER_UNAVAILABLE` and exit 3.
- A panic is fatal (exit 3, one safe log line) only before readiness and on the access-log thread. After readiness a panic drops only its own connection.

### Known limitations

- `timeouts.total_ms` is `NOT_ENFORCED`: Pingora 0.9.1 has no per-request deadline.
- Stream timeouts are chosen from the request, because Pingora 0.9.1 fixes the upstream read timeout before the request is sent. A request with `Upgrade: websocket`, `content-type: application/grpc*` or `Accept: text/event-stream` uses `timeouts.stream_idle_ms` (default 300000) as the upstream read timeout for the wait for the response head and for every upstream read, and as the HTTP/1 downstream read timeout. Idle is enforced per direction. Every other request uses `upstream_header_ms` for the head and between upstream body chunks, so a streaming response to a request without those signals is cut after `upstream_header_ms` of silence.
- Any client can opt into the long timeout by sending any of the three signals (`Upgrade: websocket`, `content-type: application/grpc*`, `Accept: text/event-stream`), on any route. Such a request (or each such HTTP/2 stream) can therefore hold an in-flight permit for up to `stream_idle_ms` against a hung upstream. An upgraded WebSocket connection holds one `max_in_flight` permit for its whole lifetime.
- WebSocket bytes after a 101 are not counted against `max_body_bytes`. A gRPC request stream is a request body and still is: the limit is `limits.max_body_bytes` (at most 1 GiB, 1073741824, per call), and a route's `max_body_bytes` can only lower it, never raise it. Raise `limits.max_body_bytes` for long client or bidi streams. A stream that exceeds the limit fails with 413 `body_too_large`, so no gRPC call can carry more than 1 GiB of request bytes in total.
- HTTP/1 response trailers are not forwarded (Pingora 0.9.1). gRPC trailers travel over HTTP/2 and are forwarded.
- Upstream TLS verification cannot be disabled. `tls.server_name` must be a DNS name (no IP literal, port, wildcard or underscore), because an empty or odd SNI would weaken verification. Connection pools are kept separate per backend (keyed by backend id and its `ca_file` certificates), so one backend's trust roots never serve another. A handshake or verification failure is 502 `upstream_tls`; a handshake timeout is 504 `upstream_timeout`.
- SIGINT stops immediately without draining; only SIGTERM drains.
- A microsecond race remains between releasing the probe sockets and Pingora's bind. Follow-up: hand the probed file descriptors to Pingora through its `ListenFds` API.
- Pingora 0.9.1 has no read timeout on HTTP/2 downstream request bodies (h2c, or h2 over TLS); a trickling body holds an in-flight slot until the upstream read timeout fires (`upstream_header_ms`, or `stream_idle_ms` for stream requests).
- Path hygiene models one level of percent-decoding: `%2e` forms and `;`/`%3b` parameter forms of dot segments are rejected with 400, but double-encoded forms such as `%252e` and backslashes are forwarded raw.
- Lua plugins are trusted administrator code (ADR-003). Each call runs in a fresh environment without `pcall`/`xpcall`, coroutines, `io`, `os`, `package`, `debug`, `require`, `load`, `print`, `collectgarbage` or `string.dump`, under the bundle manifest's `limits` (at most 10 ms, 100 000 VM instructions and 8 MiB). `getmetatable`/`setmetatable` are not available; string methods still work. Budgets are checked every 1 000 instructions, so one long native library call (for example a pathological string pattern) can overrun the deadline; the memory limit still bounds it.
- Plugins see the method, the path without its query, the route and request ids, and every request header except `authorization`, `proxy-authorization` and `cookie`. They can only set, append or remove non-protected request headers (not `host`, framing or hop-by-hop headers, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip` or `x-request-id`), with visible-ASCII values. A route's plugins run in `plugin_ids` order after routing, and each sees the original request. A failing plugin answers 500 `plugin_failed` and the upstream is not called; a full executor queue, or a call that waited longer than `queue_timeout_ms`, answers 503 `plugin_overloaded`.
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

Web console: see [apps/web-console/README.md](apps/web-console/README.md) (`pnpm test`, `pnpm test:e2e`).


## Layout

| Path | Contents |
|---|---|
| `apps/gatewayd/` | CLI and process lifecycle |
| `apps/web-console/` | Browser console prototype (U1) |
| `crates/gateway-config/` | Native config parser, compiler and route matcher (no I/O) |
| `crates/gateway-lua/` | Lua plugin bundles, sandbox and bounded executor (no Pingora) |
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
