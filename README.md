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
| Lua plugins | Not yet (V5); `serve` refuses routes that bind plugins |
| Reload and admin socket | Not yet (V6); `admin.socket_path` is reported as a `NOT_ENFORCED` warning at startup |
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

## Install on a VM

Release tarballs for Ubuntu 24.04 (amd64, arm64) are attached to each GitHub release with `SHA256SUMS`, CycloneDX SBOMs and a build-provenance attestation. Extract one and run `sudo ./deploy/vm/install.sh`; see [docs/runbooks/vm.md](docs/runbooks/vm.md), [upgrade.md](docs/runbooks/upgrade.md) and [rollback.md](docs/runbooks/rollback.md). For local development without root use `examples/standalone/gateway-dev.json`. The container recipe is `deploy/Dockerfile.gatewayd` (no image is published).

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
| `crates/gateway-runtime/` | Snapshots, capability gate, Pingora request path |
| `tests/integration/` | End-to-end tests against the release binary |
| `deploy/` | VM install scripts, systemd unit, container recipe, packaging and install tests |
| `docs/runbooks/` | Operator runbooks: VM install, upgrade, rollback, release |
| `docs/` | PRD, technical design, ADRs, implementation plan, acceptance matrix, UI and brand specs |
| `contracts/` | Native config JSON Schema, Lua plugin manifest schema, control/plugin proto |
| `examples/` | Standalone and Kubernetes example configurations |
| `assets/brand/` | Logo |

Start with [docs/PRD.md](docs/PRD.md), then [docs/TECHNICAL_DESIGN.md](docs/TECHNICAL_DESIGN.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
