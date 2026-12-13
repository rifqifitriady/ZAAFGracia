# Core Gateway V3 (TLS + Streaming) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `gatewayd serve` terminate TLS on HTTPS listeners, speak verified TLS to upstreams, and carry gRPC, WebSocket and SSE streams without cutting them, as specified in `docs/superpowers/specs/2026-12-13-core-v3-and-console-u2-design.md` sections 2 and 3.

**Architecture:** `gateway-config` gains `timeouts.stream_idle_ms` and compiled TLS fields (no I/O). A new `gateway-runtime/src/tls.rs` reads certificates, keys and CA bundles once at startup and turns them into Pingora `TlsSettings` and peer CA lists. The proxy classifies each request as a stream or not (WebSocket upgrade, gRPC content type, SSE `Accept`) before choosing the upstream read timeout, builds TLS peers with SNI and verification, and maps handshake failures to 502 `upstream_tls`. A pytest suite drives the release binary against throwaway certificates and local TLS, gRPC, WebSocket and SSE upstreams.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (`openssl` + `proxy`), `openssl` 0.10 (already in `Cargo.lock` through Pingora); Python 3.12+ E2E with pytest 9.2.0, httpx 0.29.0, h2 4.4.1, plus `cryptography==50.0.2`, `websockets==17.4`, `grpcio==1.85.4`; the console type generator (`pnpm gen:types`, Node 24, pnpm 12).

## Global Constraints

- Toolchain and dependency pins stay as in V2: Rust `1.99.1`, `pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }`, `Cargo.lock` committed, CI uses `--locked`. The only new Rust dependency is `openssl = "0.10"` (same crate Pingora already links; needed for `openssl::asn1`, which `pingora::tls` does not re-export).
- Build prerequisites (every `cargo` command below assumes them): on macOS `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1`, and `export CMAKE=/path/to/cmake` if `cmake` is not on `PATH`.
- Contract: `contracts/config/native-v1alpha1.schema.json` gains `spec.timeouts.stream_idle_ms` (integer, 1000–86400000, optional). Default when absent: `300000`. No other schema change. This branch regenerates `apps/web-console/src/contract/native-config.ts` with the console's own generator; no console form exposes the field.
- Errors stay `{code, pointer, message}` with RFC 6901 pointers. Messages never contain values from the document, file paths, file contents or key material.
- TLS startup errors: missing or unreadable file → `TLS_UNAVAILABLE`, exit 3. Key that does not match the certificate, unparsable PEM, or a certificate already expired at startup → `TLS_INVALID`, exit 1. Listener problems point at `/spec/listeners/N/tls/certificate_file` or `/spec/listeners/N/tls/private_key_file`; upstream CA problems at `/spec/backends/N/tls/ca_file`. Listener TLS is loaded before any listener socket is bound.
- `check` keeps validating shape only; it never reads TLS files. Certificate rotation = restart (hot reload is V6).
- Downstream ALPN: `h2` and `http/1.1` when `listener.http2` is true, otherwise only `http/1.1`.
- Upstream TLS: SNI = `tls.server_name`; certificate chain and hostname are verified against `server_name`; trust roots are `tls.ca_file` when set, otherwise the system store. Verification can never be disabled (no insecure option exists or is added). Handshake or verification failure → 502 `upstream_tls`. Retries stay off. ALPN follows `backend.protocol`: `HTTP1` → `http/1.1`, `HTTP2` → `h2`.
- Streams: WebSocket (`Upgrade: websocket` over HTTP/1.1), gRPC (all four call types; status and trailers forwarded unchanged; `grpc-timeout` forwarded; client cancellation cancels the upstream stream), SSE (`text/event-stream` streamed chunk by chunk). An upgraded connection holds its in-flight permit for its lifetime (documented).
- Stream timeout mechanism (decided by Task 1, see "Pingora 0.9.1 facts"): a request is a stream when it carries `Upgrade: websocket`, `content-type: application/grpc*` or `Accept: text/event-stream`. For such requests the upstream read timeout (response head and every read) and the HTTP/1 downstream read timeout are `timeouts.stream_idle_ms`; every other request keeps `upstream_header_ms`. The README records this.
- The capability gate stops refusing HTTPS listeners and upstream TLS; it still refuses policies (V4) and plugins (V5).
- Request hygiene: a path segment whose part before `;` (or `%3b`) is `.` or `..`, including `%2e` forms, gets 400 `bad_request`, like plain dot segments.
- HTTP/1 response trailers remain unsupported (Pingora 0.9.1); documented, not claimed.
- Test certificates are generated at test time; nothing secret is committed.
- Python test dependencies are pinned exactly in `tests/integration/requirements.txt`.
- Commit messages end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/` (the old prototype).

## Pingora 0.9.1 facts this plan relies on (read from the crate source)

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/`.

- **The upstream read timeout cannot change after the request is sent.** `pingora-proxy-0.9.1/src/proxy_h1.rs:43` (`client_session.read_timeout = peer.options.read_timeout;`) and `proxy_h2.rs:271` copy `peer.options.read_timeout` into the upstream session once, before the request head is written. No `ProxyHttp` hook receives the upstream session afterwards: `upstream_response_filter` (`proxy_trait.rs:374`) gets `&mut ResponseHeader`, `upstream_response_body_filter` (`:451`) and `response_body_filter` (`:472`) get body bytes and return `Option<Duration>`, which is a **delay** before forwarding (`proxy_h1.rs:869-871`, `:974-979`), not a timeout; `connected_to_upstream` (`:695`) gets the peer and digest only.
- **One read timeout covers the head and every read.** HTTP/1: `pingora-core-0.9.1/src/protocols/http/v1/client.rs:391` (response head) and `:480` (body). HTTP/2: `protocols/http/v2/client.rs:202-207` (head), `:277-281` (body), `:384-389` (trailers).
- **Decision (Task 1 confirms the lines above):** the spec's preferred mechanism ("switch to `stream_idle_ms` once the response is a stream") is not possible in 0.9.1. The plan classifies the *request* in `request_filter` (WebSocket `Upgrade`, gRPC `content-type`, SSE `Accept`) and sets `peer.options.read_timeout` to `stream_idle_ms` for stream requests in `upstream_peer`. This is narrower than the spec's route-level fallback: only stream requests get the long timeout. Consequence, documented in the README: for a stream request the wait for the response head is also `stream_idle_ms` (gRPC servers may legitimately send headers only with the first message), and a stream response to a request without those signals keeps `upstream_header_ms` between reads.
- **Downstream HTTP/1 read timeout defaults to 60 s** (`protocols/http/v1/server.rs:189`, used for body reads at `:607`), which would end a quiet WebSocket client early. `Session::set_read_timeout` (`protocols/http/server.rs:379`) changes it; it is a no-op for HTTP/2 downstreams.
- **Upgraded WebSocket bytes pass through `request_body_filter`** (`proxy_h1.rs:1042-1069`, marked `UpgradedBody` afterwards), so the body-size limit must skip them (`session.was_upgraded()`), or `max_body_bytes` would cap a WebSocket session's total traffic.
- **Downstream TLS:** `TlsSettings` (`pingora-core-0.9.1/src/listeners/tls/boringssl_openssl/mod.rs`) implements `From<SslAcceptorBuilder>` (`:48`) and `set_alpn(ALPN::H2H1 | ALPN::H1)` (`:149`). `TlsSettings::intermediate` (`:76-92`) sets the key and then the certificate without checking that they match (OpenSSL silently drops a non-matching key), so the plan builds the acceptor itself from parsed PEM, checks the key, and wraps it. `service.add_tls_with_settings(addr, None, settings)` is at `listeners/mod.rs:411`. Paths: `pingora::listeners::tls::TlsSettings`, `pingora::protocols::ALPN`, `pingora::protocols::tls::CaType` (= `Box<[X509]>`).
- **Upstream TLS:** `HttpPeer::new(addr, tls, sni)`. `PeerOptions::new` defaults `verify_cert: true`, `verify_hostname: true` (`upstreams/peer.rs:582-583`). In `connectors/tls/boringssl_openssl/mod.rs`: `peer.options.ca` replaces the trust store (`:164-170`); without it the system default paths are used (`:115`, `:139`); an **empty SNI disables verification** (`:200-206`), so TLS peers must always have a non-empty `server_name` (the schema requires it and compile validates it as a DNS name); with SNI, `add_host(sni)` enforces the hostname (`:207-225`); ALPN comes from `peer.options.alpn` (`:239-241`).
- **Handshake errors:** `protocols/tls/boringssl_openssl/client.rs:72-78` returns `InvalidCert` when certificate verification failed and `TLSHandshakeFailure` otherwise; connector errors reach `fail_to_proxy` with `ErrorSource::Upstream`.

## Plan decisions beyond the spec text

These follow from the facts above or close gaps the spec leaves open. Reviewers should check them against the spec, not treat them as defects:

1. Stream detection by request signals (see facts). For stream requests `upstream_header_ms` no longer guards the response head; `stream_idle_ms` does.
2. `TLSHandshakeTimedout` from an upstream maps to 504 `upstream_timeout` (a timeout, like `ConnectTimedout`); every other handshake or verification failure maps to 502 `upstream_tls`.
3. `ca_file` errors use the spec's TLS codes: unreadable → `TLS_UNAVAILABLE` (exit 3), not a PEM bundle → `TLS_INVALID` (exit 1).
4. `tls.server_name` must be a DNS name (no port, wildcard or underscore): `INVALID_HOSTNAME` at compile, because an empty or odd SNI weakens Pingora's verification.
5. `%3b` ends a segment like `;` for the dot-segment check.
6. WebSocket bytes after a 101 are not counted against `max_body_bytes`; a gRPC request stream is a request body and still is (documented: raise the route's `max_body_bytes` for long client streams).
7. A `tls` block on a `protocol: HTTP` listener is reported as a `NOT_ENFORCED` warning at startup.

## File map

| File | Responsibility | Task |
|---|---|---|
| `contracts/config/native-v1alpha1.schema.json` | `spec.timeouts.stream_idle_ms` | 1 |
| `apps/web-console/src/contract/native-config.ts` | Regenerated, never hand-edited | 1 |
| `crates/gateway-config/src/{model,structure}.rs` | `Timeouts.stream_idle_ms`, `DEFAULT_STREAM_IDLE_MS`, `Timeouts::stream_idle()`, range check | 1 |
| `crates/gateway-config/src/{compile,lib}.rs` | `CompiledListener.tls`, `CompiledBackend.tls: Option<CompiledBackendTls>` | 2 |
| `crates/gateway-runtime/src/tls.rs` (new) | `listener_tls`, `backend_cas`, `TLS_UNAVAILABLE`, `TLS_INVALID`, `CaBundle` | 3 |
| `crates/gateway-runtime/src/snapshot.rs` | CA bundles per backend, `Upstream.ca` | 3 |
| `crates/gateway-runtime/src/capability.rs` | Gate lifted for HTTPS (4) and upstream TLS (5); HTTP+tls warning | 2, 4, 5 |
| `crates/gateway-runtime/src/server.rs` | `build_server(store, log, tls)`; `add_tls_with_settings` | 4 |
| `apps/gatewayd/src/serve.rs` | Loads listener TLS before binding; startup exit codes | 4 |
| `crates/gateway-runtime/src/proxy.rs` | TLS peers + `upstream_tls` (5); stream detection and timeouts (6); `..;` (8) | 5, 6, 8 |
| `tests/integration/pki.py` (new) | Throwaway CA and certificates | 4 |
| `tests/integration/upstreams.py` | `EchoServer(tls=...)` reporting ALPN (5); `/api/events` SSE (6) | 5, 6 |
| `tests/integration/stream_upstreams.py` (new) | `WebSocketUpstream` (6), `GrpcUpstream` (7) | 6, 7 |
| `tests/integration/conftest.py` | `make_config(tls=, path_prefix=)`, `backend(tls=)`, https URLs, fixtures, `STREAM_TIMEOUTS` | 4–7 |
| `tests/integration/test_tls.py` (new) | HTTPS listener and upstream TLS E2E | 4, 5 |
| `tests/integration/test_streams.py` (new) | WebSocket and SSE E2E | 6 |
| `tests/integration/test_grpc.py` (new) | gRPC E2E | 7 |
| `tests/integration/requirements.txt` | Pinned new test dependencies | 4, 6, 7 |
| `README.md`, `examples/standalone/README.md` | Status table, mechanism, limitations | 9 |

---

### Task 1: Timeout spike and the `stream_idle_ms` contract field

The spike confirms, from the Pingora source on disk, the facts the stream design depends on. If any check below does not show the expected text, stop and report BLOCKED with the output: Tasks 6 and 7 assume these facts.

**Files:**
- Modify: `contracts/config/native-v1alpha1.schema.json`, `crates/gateway-config/src/model.rs`, `crates/gateway-config/src/structure.rs`, `apps/web-console/src/contract/native-config.ts` (regenerated)
- Test: `crates/gateway-config/tests/parse.rs`

**Interfaces:**
- Consumes: nothing new.
- Produces: `gateway_config::Timeouts { …, pub stream_idle_ms: Option<u64> }`, `gateway_config::DEFAULT_STREAM_IDLE_MS: u64 = 300_000`, `Timeouts::stream_idle(&self) -> u64` (value or default). `Timeouts` stays `Copy`.

- [ ] **Step 1: Confirm the upstream read timeout is fixed before the request is sent**

```bash
PX=$(ls -d ~/.cargo/registry/src/*/pingora-proxy-0.9.1 | head -1)
sed -n 43p "$PX/src/proxy_h1.rs"; sed -n 271p "$PX/src/proxy_h2.rs"
grep -n "read_timeout" "$PX/src/proxy_trait.rs" | wc -l
sed -n 869,871p "$PX/src/proxy_h1.rs"
```

Expected: the two `sed` lines each print `client_session.read_timeout = peer.options.read_timeout;`; the `grep | wc -l` prints `0` (no hook exposes a read timeout); the last command prints three lines containing `self.upstream_filter(session, &mut task, ctx)`, `delaying upstream response` and `time::sleep(duration).await;` (the `Option<Duration>` a filter returns is a delay, not a timeout).

- [ ] **Step 2: Confirm one timeout covers head, body and trailers, and the downstream default**

```bash
P=$(ls -d ~/.cargo/registry/src/*/pingora-core-0.9.1 | head -1)
grep -c "match self.read_timeout" "$P/src/protocols/http/v1/client.rs"
grep -n "while reading h2 response header\|while reading h2 response body\|while reading h2 trailer" "$P/src/protocols/http/v2/client.rs"
sed -n 189p "$P/src/protocols/http/v1/server.rs"
grep -n "This is a noop for h2" "$P/src/protocols/http/server.rs" | head -1
```

Expected: `2` (head and body reads); `ReadTimedout` lines for `while reading h2 response header` (206), `while reading h2 response body` (280) and `while reading h2 trailer` (387), plus a `ReadError` line for `while reading h2 trailers` (412); `            read_timeout: Some(Duration::from_secs(60)),`; `378:    /// This is a noop for h2.` These confirm the decision recorded in "Pingora 0.9.1 facts": classify the request, then choose the peer read timeout.

- [ ] **Step 3: Write the failing parse tests**

Append to `crates/gateway-config/tests/parse.rs`:

```rust
#[test]
fn stream_idle_ms_is_optional_and_defaults_to_five_minutes() {
    let config = parse_config(&common::bytes(&common::minimal())).unwrap();
    assert_eq!(config.spec.timeouts.stream_idle_ms, None);
    assert_eq!(config.spec.timeouts.stream_idle(), 300_000);
    assert_eq!(gateway_config::DEFAULT_STREAM_IDLE_MS, 300_000);

    let mut doc = common::minimal();
    doc["spec"]["timeouts"]["stream_idle_ms"] = json!(1000);
    let config = parse_config(&common::bytes(&doc)).unwrap();
    assert_eq!(config.spec.timeouts.stream_idle(), 1000);
}

#[test]
fn stream_idle_ms_out_of_range_is_a_schema_violation() {
    for value in [999, 86_400_001] {
        let mut doc = common::minimal();
        doc["spec"]["timeouts"]["stream_idle_ms"] = json!(value);
        let (code, pointer, message) =
            only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
        assert_eq!(code, codes::SCHEMA_VIOLATION);
        assert_eq!(pointer, "/spec/timeouts/stream_idle_ms");
        assert_eq!(message, "must be between 1000 and 86400000");
    }
}
```

- [ ] **Step 4: Run them to verify they fail**

Run: `cargo test -p gateway-config --test parse stream_idle`
Expected: compile error `no field stream_idle_ms on type Timeouts` (and `DEFAULT_STREAM_IDLE_MS` not found).

- [ ] **Step 5: Add the field to the model**

In `crates/gateway-config/src/model.rs` replace the `Timeouts` struct with:

```rust
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Timeouts {
    pub connect_ms: u64,
    pub upstream_header_ms: u64,
    pub idle_ms: u64,
    pub total_ms: u64,
    /// Longest silence allowed between reads once a request is a stream
    /// (WebSocket, gRPC, SSE). `None` means [`DEFAULT_STREAM_IDLE_MS`].
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stream_idle_ms: Option<u64>,
}

/// `timeouts.stream_idle_ms` when the field is absent.
pub const DEFAULT_STREAM_IDLE_MS: u64 = 300_000;

impl Timeouts {
    /// `stream_idle_ms`, or its default when absent.
    pub fn stream_idle(&self) -> u64 {
        self.stream_idle_ms.unwrap_or(DEFAULT_STREAM_IDLE_MS)
    }
}
```

`lib.rs` already re-exports `model::*`, so `DEFAULT_STREAM_IDLE_MS` is public.

- [ ] **Step 6: Add the range check**

In `crates/gateway-config/src/structure.rs`, directly after the existing `c.range("/spec/timeouts/total_ms", …);` call, add:

```rust
    if let Some(v) = spec.timeouts.stream_idle_ms {
        c.range("/spec/timeouts/stream_idle_ms", v, 1000, 86_400_000);
    }
```

- [ ] **Step 7: Add the field to the schema**

In `contracts/config/native-v1alpha1.schema.json`, inside `spec.properties.timeouts.properties`, replace

```json
            "total_ms": {
              "type": "integer",
              "minimum": 0,
              "maximum": 86400000
            }
          },
```

with

```json
            "total_ms": {
              "type": "integer",
              "minimum": 0,
              "maximum": 86400000
            },
            "stream_idle_ms": {
              "type": "integer",
              "minimum": 1000,
              "maximum": 86400000
            }
          },
```

Do not add it to `required`.

- [ ] **Step 8: Run the Rust tests**

Run: `cargo test -p gateway-config`
Expected: all pass, including `stream_idle_ms_is_optional_and_defaults_to_five_minutes` and `stream_idle_ms_out_of_range_is_a_schema_violation`.

- [ ] **Step 9: Regenerate the console contract type**

```bash
cd apps/web-console
pnpm install --frozen-lockfile
pnpm gen:types
pnpm check:types && pnpm typecheck && pnpm test
cd ../..
git diff --stat apps/web-console
```

Expected: `pnpm gen:types` prints `Wrote …/src/contract/native-config.ts`; `check:types` prints `Contract types are up to date.`; typecheck and Vitest pass; the only console change is `src/contract/native-config.ts`, gaining exactly this line inside `timeouts`:

```ts
      stream_idle_ms?: number;
```

If anything else in the console changes, stop and report it: the console is sub-project B's area.

- [ ] **Step 10: Commit**

```bash
cargo fmt --all
git add contracts/config/native-v1alpha1.schema.json crates/gateway-config apps/web-console/src/contract/native-config.ts
git commit -m "Add timeouts.stream_idle_ms to the config contract

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Compile listener and upstream TLS settings

**Files:**
- Modify: `crates/gateway-config/src/compile.rs`, `crates/gateway-config/src/lib.rs`, `crates/gateway-runtime/src/capability.rs`
- Test: `crates/gateway-config/tests/compile.rs`

**Interfaces:**
- Consumes: model types `ListenerTls { certificate_file, private_key_file }`, `BackendTls { enabled, server_name, ca_file }`.
- Produces: `CompiledListener.tls: Option<ListenerTls>` (`Some` exactly when `protocol` is HTTPS); `CompiledBackend.tls: Option<CompiledBackendTls>` replacing `tls_enabled: bool`; `pub struct CompiledBackendTls { pub server_name: String /* lowercase DNS name */, pub ca_file: Option<String> }` (derives `Debug, Clone, PartialEq, Eq`), re-exported from `gateway_config`. Compile error `INVALID_HOSTNAME` at `/spec/backends/N/tls/server_name` with message `server_name must be a DNS name without a port or wildcard`.

- [ ] **Step 1: Write the failing compile tests**

Append to `crates/gateway-config/tests/compile.rs`:

```rust
#[test]
fn https_listener_keeps_its_tls_files() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "/etc/gw/cert.pem", "private_key_file": "/etc/gw/key.pem" });
    let compiled = compile(&doc).unwrap();
    let tls = compiled.listeners[0].tls.as_ref().unwrap();
    assert_eq!(tls.certificate_file, "/etc/gw/cert.pem");
    assert_eq!(tls.private_key_file, "/etc/gw/key.pem");
}

#[test]
fn http_listener_has_no_tls_even_with_a_tls_block() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    assert!(compile(&doc).unwrap().listeners[0].tls.is_none());
}

#[test]
fn backend_tls_compiles_lowercase_server_name_and_ca_file() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["tls"] =
        json!({ "enabled": true, "server_name": "Echo.Internal", "ca_file": "/etc/gw/ca.pem" });
    let compiled = compile(&doc).unwrap();
    assert_eq!(
        compiled.backends[0].tls,
        Some(gateway_config::CompiledBackendTls {
            server_name: "echo.internal".into(),
            ca_file: Some("/etc/gw/ca.pem".into()),
        })
    );
}

#[test]
fn disabled_backend_tls_compiles_to_none() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": false, "server_name": "echo.internal" });
    assert_eq!(compile(&doc).unwrap().backends[0].tls, None);
}

#[test]
fn backend_server_name_must_be_a_dns_name() {
    for name in [
        "echo.internal:443",
        "*.internal",
        "bad_name.internal",
        "[::1]",
    ] {
        let mut doc = common::minimal();
        doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true, "server_name": name });
        let err = compile(&doc).unwrap_err();
        assert_eq!(
            codes_and_pointers(err.clone()),
            [(
                codes::INVALID_HOSTNAME,
                "/spec/backends/0/tls/server_name".to_string()
            )],
            "{name}"
        );
        assert!(!err.problems[0].message.contains(name), "{name}");
    }
}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-config --test compile`
Expected: compile errors (`no field tls on CompiledListener`, `CompiledBackendTls` not found).

- [ ] **Step 3: Add the compiled types**

In `crates/gateway-config/src/compile.rs` replace the `CompiledListener` and `CompiledBackend` structs with:

```rust
#[derive(Debug, Clone)]
pub struct CompiledListener {
    pub id: String,
    pub address: SocketAddr,
    pub protocol: ListenerProtocol,
    pub http2: bool,
    /// Certificate and key file paths; `Some` exactly when `protocol` is HTTPS.
    pub tls: Option<ListenerTls>,
}

#[derive(Debug, Clone)]
pub struct CompiledBackend {
    pub id: String,
    pub protocol: BackendProtocol,
    /// `Some` when `tls.enabled` is true.
    pub tls: Option<CompiledBackendTls>,
    pub endpoints: Vec<CompiledEndpoint>,
}

/// How to reach a backend over TLS. Certificate and hostname verification
/// are always on; there is no way to turn them off.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledBackendTls {
    /// SNI and the name the certificate must match. Lowercase DNS name.
    pub server_name: String,
    /// PEM bundle of trusted CAs; `None` means the system trust store.
    pub ca_file: Option<String>,
}
```

- [ ] **Step 4: Fill them in `compile_config`**

Replace the `listeners.push(CompiledListener { … });` call with:

```rust
                listeners.push(CompiledListener {
                    id: l.id.clone(),
                    address,
                    protocol: l.protocol,
                    http2: l.http2,
                    tls: match l.protocol {
                        ListenerProtocol::Https => l.tls.clone(),
                        ListenerProtocol::Http => None,
                    },
                });
```

Replace the `backends.push(CompiledBackend { … tls_enabled: b.tls.enabled, … });` call with:

```rust
        let tls = match b.tls.server_name.as_deref() {
            Some(name) if b.tls.enabled => match normalise_route_hostname(name) {
                Ok(server_name) => Some(CompiledBackendTls {
                    server_name,
                    ca_file: b.tls.ca_file.clone(),
                }),
                Err(_) => {
                    problems.push(Problem::new(
                        codes::INVALID_HOSTNAME,
                        format!("/spec/backends/{i}/tls/server_name"),
                        "server_name must be a DNS name without a port or wildcard",
                    ));
                    None
                }
            },
            // `parse_config` already requires server_name when TLS is enabled.
            _ => None,
        };
        backends.push(CompiledBackend {
            id: b.id.clone(),
            protocol: b.protocol,
            tls,
            endpoints,
        });
```

In `crates/gateway-config/src/lib.rs` replace the `pub use compile::{…};` block with:

```rust
pub use compile::{
    CompileContext, CompiledBackend, CompiledBackendRef, CompiledBackendTls, CompiledConfig,
    CompiledEndpoint, CompiledListener, CompiledMatch, CompiledRoute, PathRule, compile_config,
};
```

- [ ] **Step 5: Keep the capability gate compiling (behaviour unchanged)**

In `crates/gateway-runtime/src/capability.rs` change `if b.tls_enabled {` to `if b.tls.is_some() {`. Upstream TLS is still refused until Task 5.

- [ ] **Step 6: Run the tests**

Run: `cargo test --workspace`
Expected: all pass, including the five new compile tests and the unchanged `tls_is_refused_until_v3` runtime test.

- [ ] **Step 7: Commit**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets -- -D warnings
git add crates/gateway-config crates/gateway-runtime/src/capability.rs
git commit -m "Compile listener and upstream TLS settings

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Load TLS material at startup

**Files:**
- Create: `crates/gateway-runtime/src/tls.rs`, `crates/gateway-runtime/tests/tls.rs`
- Modify: `Cargo.toml`, `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/snapshot.rs`, `Cargo.lock`

**Interfaces:**
- Consumes: `CompiledListener.tls`, `CompiledBackend.tls` (Task 2).
- Produces (all re-exported from `gateway_runtime`): `pub const TLS_UNAVAILABLE: &str = "TLS_UNAVAILABLE"`, `pub const TLS_INVALID: &str = "TLS_INVALID"`, `pub type CaBundle = Arc<CaType>`, `pub fn listener_tls(&[CompiledListener]) -> Result<Vec<Option<TlsSettings>>, Problem>` (listener order; `None` for HTTP). Crate-internal: `backend_cas(&[CompiledBackend]) -> Result<Vec<Option<CaBundle>>, Problem>`. `Snapshot::prepare` now also loads CA bundles and can fail with `TLS_UNAVAILABLE`/`TLS_INVALID` (before `ENDPOINT_UNRESOLVED`). `Upstream` gains `pub ca: Option<&'a CaBundle>`.

- [ ] **Step 1: Add the `openssl` dependency**

In the root `Cargo.toml` `[workspace.dependencies]`, after the `gateway-runtime` line, add `openssl = "0.10"`. In `crates/gateway-runtime/Cargo.toml` `[dependencies]`, after `gateway-config.workspace = true`, add `openssl.workspace = true`.

Run: `cargo build -p gateway-runtime`
Expected: builds; `git diff Cargo.lock` shows only `"openssl",` added to the `gateway-runtime` dependency list (version 0.10.82 is already locked through Pingora).

- [ ] **Step 2: Write the failing tests**

Create `crates/gateway-runtime/tests/tls.rs`:

```rust
//! Startup loading of listener certificates and upstream CA bundles.

use std::path::Path;

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{Snapshot, TLS_INVALID, TLS_UNAVAILABLE, listener_tls};
use openssl::asn1::Asn1Time;
use openssl::ec::{EcGroup, EcKey};
use openssl::hash::MessageDigest;
use openssl::nid::Nid;
use openssl::pkey::{PKey, Private};
use openssl::x509::{X509, X509NameBuilder};
use serde_json::{Value, json};

fn key() -> PKey<Private> {
    let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
    PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
}

/// Self-signed certificate for `api.localhost`, valid from `from` to `to`
/// (seconds relative to now).
fn certificate(key: &PKey<Private>, from: i64, to: i64) -> X509 {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let mut name = X509NameBuilder::new().unwrap();
    name.append_entry_by_text("CN", "api.localhost").unwrap();
    let name = name.build();
    let mut builder = X509::builder().unwrap();
    builder.set_version(2).unwrap();
    builder.set_subject_name(&name).unwrap();
    builder.set_issuer_name(&name).unwrap();
    builder.set_pubkey(key).unwrap();
    builder
        .set_not_before(&Asn1Time::from_unix(now + from).unwrap())
        .unwrap();
    builder
        .set_not_after(&Asn1Time::from_unix(now + to).unwrap())
        .unwrap();
    builder.sign(key, MessageDigest::sha256()).unwrap();
    builder.build()
}

fn write(dir: &Path, name: &str, bytes: &[u8]) -> String {
    let path = dir.join(name);
    std::fs::write(&path, bytes).unwrap();
    path.to_str().unwrap().to_string()
}

fn temp_dir(test: &str) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("gw-tls-{}-{test}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn minimal() -> Value {
    let path = format!(
        "{}/../../examples/standalone/gateway-minimal.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

fn https_config(cert: &str, key: &str) -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": cert, "private_key_file": key });
    compile(&doc)
}

fn listener_problem(cert: &str, key: &str) -> gateway_config::Problem {
    match listener_tls(&https_config(cert, key).listeners) {
        Ok(_) => panic!("expected a TLS problem"),
        Err(problem) => problem,
    }
}

#[test]
fn valid_certificate_and_key_load() {
    let dir = temp_dir("valid");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -60, 86_400).to_pem().unwrap(),
    );
    let key = write(&dir, "key.pem", &k.private_key_to_pem_pkcs8().unwrap());
    let settings = listener_tls(&https_config(&cert, &key).listeners).unwrap();
    assert_eq!(settings.len(), 1);
    assert!(settings[0].is_some());
}

#[test]
fn plaintext_listeners_have_no_tls_settings() {
    let settings = listener_tls(&compile(&minimal()).listeners).unwrap();
    assert!(settings[0].is_none());
}

#[test]
fn missing_certificate_is_unavailable_without_echoing_the_path() {
    let dir = temp_dir("missing");
    let missing = dir.join("secret-name.pem");
    let problem = listener_problem(missing.to_str().unwrap(), missing.to_str().unwrap());
    assert_eq!(problem.code, TLS_UNAVAILABLE);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_file");
    assert!(
        !problem.message.contains("secret-name"),
        "{}",
        problem.message
    );
}

#[test]
fn garbage_certificate_is_invalid() {
    let dir = temp_dir("garbage");
    let cert = write(&dir, "cert.pem", b"not a certificate");
    let key = write(&dir, "key.pem", &key().private_key_to_pem_pkcs8().unwrap());
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_file");
}

#[test]
fn garbage_key_is_invalid_and_never_echoed() {
    let dir = temp_dir("garbage-key");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -60, 86_400).to_pem().unwrap(),
    );
    let key = write(&dir, "key.pem", b"-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n");
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_file");
    assert!(!problem.message.contains("c2VjcmV0"));
}

#[test]
fn expired_certificate_is_invalid() {
    let dir = temp_dir("expired");
    let k = key();
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&k, -172_800, -86_400).to_pem().unwrap(),
    );
    let key = write(&dir, "key.pem", &k.private_key_to_pem_pkcs8().unwrap());
    let problem = listener_problem(&cert, &key);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/certificate_file");
    assert_eq!(problem.message, "certificate has expired");
}

#[test]
fn key_that_does_not_match_the_certificate_is_invalid() {
    let dir = temp_dir("mismatch");
    let cert = write(
        &dir,
        "cert.pem",
        &certificate(&key(), -60, 86_400).to_pem().unwrap(),
    );
    let other = write(&dir, "key.pem", &key().private_key_to_pem_pkcs8().unwrap());
    let problem = listener_problem(&cert, &other);
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/listeners/0/tls/private_key_file");
    assert_eq!(
        problem.message,
        "private key does not match the certificate"
    );
}

fn backend_ca_config(ca_file: &str) -> CompiledConfig {
    let mut doc = minimal();
    doc["spec"]["backends"][0]["tls"] =
        json!({ "enabled": true, "server_name": "echo.internal", "ca_file": ca_file });
    compile(&doc)
}

#[test]
fn backend_ca_bundle_is_loaded_into_the_snapshot() {
    let dir = temp_dir("ca");
    let ca = write(
        &dir,
        "ca.pem",
        &certificate(&key(), -60, 86_400).to_pem().unwrap(),
    );
    let snapshot = Snapshot::prepare(backend_ca_config(&ca), 1).unwrap();
    let route = &snapshot.config().routes[0];
    assert_eq!(snapshot.pick(route).ca.map(|ca| ca.len()), Some(1));
}

#[test]
fn missing_or_garbage_ca_file_fails_prepare() {
    let dir = temp_dir("bad-ca");
    let missing = dir.join("missing.pem");
    let problem = Snapshot::prepare(backend_ca_config(missing.to_str().unwrap()), 1).unwrap_err();
    assert_eq!(problem.code, TLS_UNAVAILABLE);
    assert_eq!(problem.pointer, "/spec/backends/0/tls/ca_file");

    let garbage = write(&dir, "garbage.pem", b"not a bundle");
    let problem = Snapshot::prepare(backend_ca_config(&garbage), 1).unwrap_err();
    assert_eq!(problem.code, TLS_INVALID);
    assert_eq!(problem.pointer, "/spec/backends/0/tls/ca_file");
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-runtime --test tls`
Expected: compile errors (`listener_tls`, `TLS_INVALID`, `TLS_UNAVAILABLE` not found in `gateway_runtime`; no field `ca` on `Upstream`).

- [ ] **Step 4: Implement `tls.rs`**

Create `crates/gateway-runtime/src/tls.rs`:

```rust
//! TLS material for `serve`: listener certificates and keys, and upstream CA
//! bundles. Everything is read once at startup; nothing here runs on the
//! request path. Messages never contain file paths, file contents or key
//! material.

use std::sync::Arc;

use gateway_config::{CompiledBackend, CompiledListener, ListenerTls, Problem};
use openssl::asn1::Asn1Time;
use openssl::pkey::{PKey, Private};
use openssl::ssl::{SslAcceptor, SslMethod};
use openssl::x509::X509;
use pingora::listeners::tls::TlsSettings;
use pingora::protocols::ALPN;
use pingora::protocols::tls::CaType;

/// A TLS file is missing or cannot be read. `serve` exits 3.
pub const TLS_UNAVAILABLE: &str = "TLS_UNAVAILABLE";
/// A TLS file was read but cannot be used (bad PEM, key does not match the
/// certificate, certificate expired). `serve` exits 1.
pub const TLS_INVALID: &str = "TLS_INVALID";

/// Trusted CA certificates for one upstream, shared with every peer.
pub type CaBundle = Arc<CaType>;

/// Builds the TLS settings of every HTTPS listener, in listener order
/// (`None` for plaintext listeners). ALPN offers `h2` and `http/1.1` when the
/// listener has `http2: true`, otherwise only `http/1.1`.
pub fn listener_tls(listeners: &[CompiledListener]) -> Result<Vec<Option<TlsSettings>>, Problem> {
    listeners
        .iter()
        .enumerate()
        .map(|(i, listener)| match &listener.tls {
            Some(tls) => listener_settings(i, tls, listener.http2).map(Some),
            None => Ok(None),
        })
        .collect()
}

/// Loads the `ca_file` of every TLS backend, in backend order (`None` when
/// the backend is plaintext or uses the system trust store).
pub fn backend_cas(backends: &[CompiledBackend]) -> Result<Vec<Option<CaBundle>>, Problem> {
    backends
        .iter()
        .enumerate()
        .map(|(i, backend)| {
            let Some(ca_file) = backend.tls.as_ref().and_then(|t| t.ca_file.as_deref()) else {
                return Ok(None);
            };
            let pointer = format!("/spec/backends/{i}/tls/ca_file");
            let pem = read(ca_file, &pointer, "CA file")?;
            match X509::stack_from_pem(&pem) {
                Ok(certs) if !certs.is_empty() => Ok(Some(Arc::new(certs.into_boxed_slice()))),
                _ => Err(Problem::new(
                    TLS_INVALID,
                    pointer,
                    "CA file is not a PEM certificate bundle",
                )),
            }
        })
        .collect()
}

fn listener_settings(index: usize, tls: &ListenerTls, http2: bool) -> Result<TlsSettings, Problem> {
    let cert_pointer = format!("/spec/listeners/{index}/tls/certificate_file");
    let key_pointer = format!("/spec/listeners/{index}/tls/private_key_file");
    let cert_pem = read(&tls.certificate_file, &cert_pointer, "certificate file")?;
    let key_pem = read(&tls.private_key_file, &key_pointer, "private key file")?;

    let chain = match X509::stack_from_pem(&cert_pem) {
        Ok(chain) if !chain.is_empty() => chain,
        _ => {
            return Err(Problem::new(
                TLS_INVALID,
                cert_pointer,
                "certificate file is not a PEM certificate chain",
            ));
        }
    };
    let key: PKey<Private> = PKey::private_key_from_pem(&key_pem).map_err(|_| {
        Problem::new(
            TLS_INVALID,
            key_pointer.clone(),
            "private key file is not an unencrypted PEM private key",
        )
    })?;
    let leaf = &chain[0];
    let now = Asn1Time::days_from_now(0).map_err(|_| internal(&cert_pointer))?;
    if leaf.not_after() < now {
        return Err(Problem::new(
            TLS_INVALID,
            cert_pointer,
            "certificate has expired",
        ));
    }
    let matches = leaf
        .public_key()
        .map(|public| public.public_eq(&key))
        .unwrap_or(false);
    if !matches {
        return Err(Problem::new(
            TLS_INVALID,
            key_pointer,
            "private key does not match the certificate",
        ));
    }

    let mut builder = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
        .map_err(|_| internal(&cert_pointer))?;
    builder
        .set_certificate(leaf)
        .map_err(|_| invalid_chain(&cert_pointer))?;
    for intermediate in &chain[1..] {
        builder
            .add_extra_chain_cert(intermediate.clone())
            .map_err(|_| invalid_chain(&cert_pointer))?;
    }
    builder
        .set_private_key(&key)
        .and_then(|()| builder.check_private_key())
        .map_err(|_| {
            Problem::new(
                TLS_INVALID,
                key_pointer.clone(),
                "private key does not match the certificate",
            )
        })?;
    let mut settings = TlsSettings::from(builder);
    settings.set_alpn(if http2 { ALPN::H2H1 } else { ALPN::H1 });
    Ok(settings)
}

fn read(path: &str, pointer: &str, what: &str) -> Result<Vec<u8>, Problem> {
    std::fs::read(path).map_err(|error| {
        Problem::new(
            TLS_UNAVAILABLE,
            pointer,
            format!("cannot read {what}: {}", error.kind()),
        )
    })
}

fn invalid_chain(pointer: &str) -> Problem {
    Problem::new(
        TLS_INVALID,
        pointer,
        "certificate chain cannot be used by the TLS library",
    )
}

fn internal(pointer: &str) -> Problem {
    Problem::new(
        TLS_INVALID,
        pointer,
        "the TLS library could not prepare this certificate",
    )
}
```

In `crates/gateway-runtime/src/lib.rs` add `mod tls;` after `mod snapshot;` and, after the `pub use snapshot::…;` line:

```rust
pub use tls::{CaBundle, TLS_INVALID, TLS_UNAVAILABLE, listener_tls};
```

- [ ] **Step 5: Load CA bundles into snapshots**

In `crates/gateway-runtime/src/snapshot.rs`:

1. Add `use crate::tls::{CaBundle, backend_cas};` above `use crate::weighted::WeightedCursor;`.
2. Add a field to `Snapshot`, after `addresses`:

```rust
    /// Trusted CAs per backend (`None`: plaintext or system trust store).
    cas: Vec<Option<CaBundle>>,
```

3. Add a field to `Upstream`, after `address`:

```rust
    /// The backend's `ca_file` bundle; `None` means the system trust store.
    pub ca: Option<&'a CaBundle>,
```

4. Replace the doc comment and first line of `prepare`'s body:

```rust
    /// Loads every backend CA bundle and resolves every endpoint once, before
    /// traffic, so the request path never reads files or performs DNS
    /// lookups. Blocking: call at startup only. Errors carry
    /// `TLS_UNAVAILABLE`, `TLS_INVALID` or `ENDPOINT_UNRESOLVED`.
    pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
        let cas = backend_cas(&config.backends)?;
        let mut addresses = Vec::new();
```

5. Add `cas,` after `addresses,` in the `Ok(Self { … })` at the end of `prepare`, and `ca: self.cas[index].as_ref(),` after `address: …,` in `pick`'s `Upstream { … }`.

- [ ] **Step 6: Run the tests**

Run: `cargo test -p gateway-runtime`
Expected: all pass (9 new tests in `tests/tls.rs`).

- [ ] **Step 7: Commit**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets -- -D warnings
git add Cargo.toml Cargo.lock crates/gateway-runtime
git commit -m "Load listener certificates and upstream CA bundles at startup

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---
### Task 4: HTTPS listeners in `serve`

**Files:**
- Modify: `crates/gateway-runtime/src/capability.rs`, `crates/gateway-runtime/src/server.rs`, `apps/gatewayd/src/serve.rs`, `tests/integration/conftest.py`, `tests/integration/requirements.txt`
- Create: `tests/integration/pki.py`, `tests/integration/test_tls.py`
- Test: `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs`, `tests/integration/test_tls.py`

**Interfaces:**
- Consumes: `listener_tls`, `TLS_UNAVAILABLE` (Task 3); `ENDPOINT_UNRESOLVED` (V2).
- Produces: `build_server(store: Arc<SnapshotStore>, log: AccessLog, tls: Vec<Option<TlsSettings>>) -> Server`. In Python: `make_config(..., tls: dict | None = None)` (listener `certificate_file`/`private_key_file`; makes the listener HTTPS), `Gateway.url` uses `https://` for HTTPS listeners, fixture `ca` → `pki.TestCa` with `.ca_file`, `.issue(label, hostnames, *, expired=False) -> Issued(cert_file, key_file)`, `.other_key(label) -> Path`.

- [ ] **Step 1: Write the failing Rust tests**

In `crates/gateway-runtime/tests/runtime.rs` replace the whole `tls_is_refused_until_v3` test with:

```rust
#[test]
fn https_listeners_are_servable() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    assert!(unavailable_capabilities(&compile(&doc)).is_empty());
}

#[test]
fn upstream_tls_is_still_refused() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true, "server_name": "echo.internal" });
    assert_eq!(
        pointers(&unavailable_capabilities(&compile(&doc))),
        ["/spec/backends/0/tls/enabled"]
    );
}

#[test]
fn tls_block_on_an_http_listener_is_reported_not_enforced() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    let warnings = startup_warnings(&compile(&doc));
    assert!(pointers(&warnings).contains(&"/spec/listeners/0/tls"));
}
```

Append to `apps/gatewayd/tests/serve_cli.rs`:

```rust
/// The minimal example with a free listener port and an HTTPS listener whose
/// certificate and key files are `cert` and `key`.
fn https_doc(cert: &Path, key: &Path) -> Value {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] = json!({
        "certificate_file": cert.to_str().unwrap(),
        "private_key_file": key.to_str().unwrap(),
    });
    doc
}

#[test]
fn serve_reports_missing_listener_certificate_with_exit_3() {
    let missing = Path::new(env!("CARGO_TARGET_TMPDIR")).join("no-such-cert.pem");
    let path = temp_config("tls-missing.json", &https_doc(&missing, &missing));
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "TLS_UNAVAILABLE");
    assert_eq!(error["pointer"], "/spec/listeners/0/tls/certificate_file");
    assert!(!String::from_utf8_lossy(&out.stdout).contains("no-such-cert"));
}

#[test]
fn serve_reports_unusable_listener_certificate_with_exit_1() {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let garbage = dir.join("garbage.pem");
    std::fs::write(&garbage, "not a certificate").unwrap();
    let path = temp_config("tls-garbage.json", &https_doc(&garbage, &garbage));
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "TLS_INVALID");
    assert_eq!(error["pointer"], "/spec/listeners/0/tls/certificate_file");
}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-runtime --test runtime && cargo test -p gatewayd --test serve_cli`
Expected: `https_listeners_are_servable` and `tls_block_on_an_http_listener_is_reported_not_enforced` fail; the two `serve_reports_*_listener_certificate_*` tests fail (serve answers `CAPABILITY_UNAVAILABLE`, exit 1, for the first; the second expects `TLS_INVALID`).

- [ ] **Step 3: Lift the HTTPS refusal and warn about ignored `tls` blocks**

In `crates/gateway-runtime/src/capability.rs`, delete the `for (i, l) in config.listeners.iter().enumerate() { … }` loop in `unavailable_capabilities` (the HTTPS refusal). Keep the backend loop for now. In `startup_warnings`, insert before `if spec.timeouts.total_ms > 0 {`:

```rust
    for (i, l) in spec.listeners.iter().enumerate() {
        if l.protocol == ListenerProtocol::Http && l.tls.is_some() {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/listeners/{i}/tls"),
                "tls is ignored because the listener protocol is HTTP",
            ));
        }
    }
```

- [ ] **Step 4: Bind HTTPS listeners with their TLS settings**

In `crates/gateway-runtime/src/server.rs`, add `use pingora::listeners::tls::TlsSettings;` after `use pingora::apps::HttpServerOptions;`, then change `build_server`:

```rust
/// Builds a Pingora server with one proxy service per configured listener.
/// `tls` comes from `listener_tls` (same order as the listeners; `Some` for
/// HTTPS listeners). Sockets are bound when the server runs.
pub fn build_server(
    store: Arc<SnapshotStore>,
    log: AccessLog,
    tls: Vec<Option<TlsSettings>>,
) -> Server {
```

Replace the loop header `for listener in &snapshot.config().listeners {` with:

```rust
    assert_eq!(
        tls.len(),
        snapshot.config().listeners.len(),
        "one TLS entry per listener"
    );
    for (listener, tls) in snapshot.config().listeners.iter().zip(tls) {
```

Replace `options.h2c = listener.http2;` with:

```rust
        // HTTPS listeners negotiate h2 through ALPN instead.
        options.h2c = listener.http2 && tls.is_none();
```

Replace `service.add_tcp(&listener.address.to_string());` with:

```rust
        let address = listener.address.to_string();
        match tls {
            Some(settings) => service.add_tls_with_settings(&address, None, settings),
            None => service.add_tcp(&address),
        }
```

- [ ] **Step 5: Load listener TLS in `serve` before binding**

In `apps/gatewayd/src/serve.rs` replace the `use gateway_runtime::{…};` block with:

```rust
use gateway_runtime::{
    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, Snapshot, SnapshotStore, TLS_UNAVAILABLE,
    build_server, listener_tls, run_args, startup_warnings, unavailable_capabilities,
};
```

Add these two functions directly above `pub fn run`:

```rust
/// Exit code for a startup problem: unreadable files and unresolvable
/// endpoints are I/O (3); unusable TLS material is configuration (1).
fn exit_code(problem: &Problem) -> u8 {
    match problem.code {
        TLS_UNAVAILABLE | ENDPOINT_UNRESOLVED => exit::IO,
        _ => exit::CONFIG,
    }
}

fn fail(args: &ServeArgs, problem: Problem) -> u8 {
    let code = exit_code(&problem);
    output::problems(args.output, &[problem]);
    code
}
```

In `run`, insert directly before `install_panic_hook();`:

```rust
    // Certificates and keys are checked before any socket is bound.
    let tls = match listener_tls(&config.listeners) {
        Ok(tls) => tls,
        Err(problem) => return fail(args, problem),
    };
```

Replace the `Snapshot::prepare` match and the `build_server` call with:

```rust
    let snapshot = match Snapshot::prepare(config, 1) {
        Ok(snapshot) => snapshot,
        Err(problem) => return fail(args, problem),
    };
    let store = Arc::new(SnapshotStore::new(snapshot));
    let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY), tls);
```

- [ ] **Step 6: Run the Rust tests**

Run: `cargo test --workspace`
Expected: all pass.

- [ ] **Step 7: Add the E2E certificate helper and harness support**

Add `cryptography==50.0.2` as a new last line of `tests/integration/requirements.txt`.

Create `tests/integration/pki.py`:

```python
"""Throwaway certificates for the TLS end-to-end tests.

Everything is generated in memory per test session and written to pytest's
temporary directory. Nothing here is committed or reused outside the tests.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def _key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


@dataclass
class Issued:
    cert_file: Path
    key_file: Path


class TestCa:
    """A private CA that issues leaf certificates into `directory`."""

    __test__ = False  # not a pytest test class

    def __init__(self, directory: Path, name: str = "ZAAF Gracia test CA"):
        self.directory = directory
        self.name = name
        self.key = _key()
        now = dt.datetime.now(dt.timezone.utc)
        self.cert = (
            x509.CertificateBuilder()
            .subject_name(_name(name))
            .issuer_name(_name(name))
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=True,
                    crl_sign=True, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False)
            .sign(self.key, hashes.SHA256())
        )
        safe = name.replace(" ", "-").lower()
        self.ca_file = directory / f"{safe}.pem"
        self.ca_file.write_bytes(self.cert.public_bytes(serialization.Encoding.PEM))

    def issue(self, label: str, hostnames: list[str], *, expired: bool = False) -> Issued:
        """A server certificate for `hostnames` (DNS names or IP literals)."""
        key = _key()
        now = dt.datetime.now(dt.timezone.utc)
        if expired:
            not_before, not_after = now - dt.timedelta(days=2), now - dt.timedelta(days=1)
        else:
            not_before, not_after = now - dt.timedelta(minutes=5), now + dt.timedelta(days=1)
        sans: list[x509.GeneralName] = []
        for host in hostnames:
            try:
                sans.append(x509.IPAddress(ipaddress.ip_address(host)))
            except ValueError:
                sans.append(x509.DNSName(host))
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name(hostnames[0]))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before)
            .not_valid_after(not_after)
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            # Python 3.13+ verifies strictly (VERIFY_X509_STRICT) and requires these.
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False
            )
            .sign(self.key, hashes.SHA256())
        )
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        issued.key_file.write_bytes(_key_pem(key))
        return issued

    def other_key(self, label: str) -> Path:
        """A fresh private key that matches no certificate."""
        path = self.directory / f"{label}.key"
        path.write_bytes(_key_pem(_key()))
        return path
```

In `tests/integration/conftest.py`:

1. Add `from pki import TestCa` above `from upstreams import …`.
2. Replace the signature line `    route_backends: list[tuple[str, int]] | None = None,\n) -> dict:` and the docstring with:

```python
    route_backends: list[tuple[str, int]] | None = None,
    tls: dict | None = None,
) -> dict:
    """A servable config: one listener, one `/api` route on host api.localhost.
    `tls` (certificate_file, private_key_file) makes the listener HTTPS."""
    listener = {"id": "http", "address": f"127.0.0.1:{port}", "protocol": "HTTP", "http2": http2}
    if tls:
        listener.update(protocol="HTTPS", tls=tls)
```

3. Replace the `"listeners": [{…}],` line inside the returned dict with `"listeners": [listener],`.
4. In `Gateway.__init__` replace the two lines that set `self.port` and `self.url` with:

```python
        listener = config["spec"]["listeners"][0]
        self.port = int(listener["address"].rsplit(":", 1)[1])
        scheme = "https" if listener["protocol"] == "HTTPS" else "http"
        self.url = f"{scheme}://127.0.0.1:{self.port}"
```

5. Append the fixture:

```python


@pytest.fixture
def ca(tmp_path) -> TestCa:
    return TestCa(tmp_path)
```

- [ ] **Step 8: Write the HTTPS listener E2E tests**

Create `tests/integration/test_tls.py`:

```python
"""HTTPS listeners and upstream TLS (spec section 3.1, 3.2 and 3.5)."""

from __future__ import annotations

import json
import socket
import ssl
import subprocess

import httpx
import pytest

from conftest import backend, gatewayd_bin, make_config
from pki import TestCa

HOST = {"host": "api.localhost"}


def listener_tls(issued) -> dict:
    return {"certificate_file": str(issued.cert_file), "private_key_file": str(issued.key_file)}


def https_client(ca: TestCa, *, http2: bool = False) -> httpx.Client:
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    return httpx.Client(verify=context, http2=http2, timeout=10)


@pytest.mark.parametrize("http2", [False, True])
def test_https_listener_serves_http1_and_negotiates_h2_only_when_enabled(start_gateway, echo, ca, port, http2):
    server = ca.issue("gateway", ["api.localhost", "127.0.0.1"])
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], http2=http2, tls=listener_tls(server)))
    assert gw.url.startswith("https://")
    with https_client(ca) as c:
        r = c.get(f"{gw.url}/api/h1", headers=HOST)
    assert r.status_code == 200 and r.http_version == "HTTP/1.1"
    assert r.json()["path"] == "/api/h1"
    with https_client(ca, http2=True) as c:
        r = c.get(f"{gw.url}/api/h2", headers=HOST)
    assert r.status_code == 200
    assert r.http_version == ("HTTP/2" if http2 else "HTTP/1.1")


def test_https_listener_presents_the_configured_certificate(start_gateway, echo, ca, port):
    server = ca.issue("gateway", ["api.localhost", "127.0.0.1"])
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], tls=listener_tls(server)))
    context = ssl.create_default_context(cafile=str(ca.ca_file))
    with socket.create_connection(("127.0.0.1", gw.port), timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname="api.localhost") as tls:
            der = tls.getpeercert(binary_form=True)
    assert ssl.DER_cert_to_PEM_cert(der).strip() == server.cert_file.read_text().strip()


def run_serve(config: dict, tmp_path) -> subprocess.CompletedProcess:
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    return subprocess.run(
        [str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"],
        capture_output=True,
        timeout=20,
    )


def port_is_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize(
    "case, pointer, message",
    [
        ("expired", "/spec/listeners/0/tls/certificate_file", "certificate has expired"),
        ("mismatched", "/spec/listeners/0/tls/private_key_file", "private key does not match the certificate"),
    ],
)
def test_unusable_listener_certificate_exits_1_before_binding(echo, ca, tmp_path, port, case, pointer, message):
    if case == "expired":
        issued = ca.issue("gateway", ["api.localhost"], expired=True)
        tls = listener_tls(issued)
    else:
        issued = ca.issue("gateway", ["api.localhost"])
        tls = {"certificate_file": str(issued.cert_file), "private_key_file": str(ca.other_key("other"))}
    up = echo()
    result = run_serve(make_config(port, [backend("echo", up.address)], tls=tls), tmp_path)
    assert result.returncode == 1, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert error == {"code": "TLS_INVALID", "pointer": pointer, "message": message}
    assert b'"event":"starting"' not in result.stderr
    assert port_is_free(port)
```

- [ ] **Step 9: Run the E2E suite**

```bash
cargo build --release --locked -p gatewayd
python3 -m venv .venv-e2e
.venv-e2e/bin/pip install -r tests/integration/requirements.txt
.venv-e2e/bin/python -m pytest tests/integration -q
```

Expected: all pass, including 5 tests in `test_tls.py` (2 parametrized listener cases, the certificate check, 2 parametrized exit-1 cases). Python 3.13+ verifies certificates strictly; `pki.py` already adds the key identifier extensions it requires.

- [ ] **Step 10: Commit**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
git add crates/gateway-runtime apps/gatewayd tests/integration
git commit -m "Serve HTTPS listeners with startup-checked certificates

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Verified TLS to upstreams

**Files:**
- Modify: `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/src/capability.rs`, `tests/integration/upstreams.py`, `tests/integration/conftest.py`, `tests/integration/test_tls.py`
- Test: `crates/gateway-runtime/src/proxy.rs` (unit), `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs`, `tests/integration/test_tls.py`

**Interfaces:**
- Consumes: `CompiledBackend.tls` (Task 2), `Upstream.ca` (Task 3).
- Produces: gateway error code `upstream_tls` (502). Python: `backend(..., tls: dict | None = None)` (the backend's `tls` object), `EchoServer(name, quiet=False, tls=(cert_file, key_file))` serving HTTPS with ALPN `h2`,`http/1.1` and echoing `"alpn"`; the `echo` fixture forwards `tls=`.

- [ ] **Step 1: Write the failing tests**

In `crates/gateway-runtime/src/proxy.rs`, in `mod tests`, replace

```rust
    use super::{has_dot_segment, sanitize_forwarding_headers};
    use pingora::http::RequestHeader;
```

with

```rust
    use super::{classify, has_dot_segment, sanitize_forwarding_headers};
    use pingora::http::RequestHeader;
    use pingora::{Error, ErrorType};

    #[test]
    fn upstream_tls_failures_are_502_upstream_tls() {
        for etype in [
            ErrorType::TLSHandshakeFailure,
            ErrorType::InvalidCert,
            ErrorType::HandshakeError,
            ErrorType::TLSWantX509Lookup,
        ] {
            let e = Error::explain(etype, "handshake").into_up();
            assert_eq!(classify(&e), (502, "upstream_tls"));
        }
        let timeout = Error::explain(ErrorType::TLSHandshakeTimedout, "slow").into_up();
        assert_eq!(classify(&timeout), (504, "upstream_timeout"));
    }
```

In `crates/gateway-runtime/tests/runtime.rs` replace the `https_listeners_are_servable` and `upstream_tls_is_still_refused` tests (from Task 4) with this one test (keep `tls_block_on_an_http_listener_is_reported_not_enforced`):

```rust
#[test]
fn https_listeners_and_upstream_tls_are_servable() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true, "server_name": "echo.internal" });
    assert!(unavailable_capabilities(&compile(&doc)).is_empty());
}
```

Append to `apps/gatewayd/tests/serve_cli.rs`:

```rust
#[test]
fn serve_reports_unusable_upstream_ca_file_with_exit_1() {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let garbage = dir.join("garbage-ca.pem");
    std::fs::write(&garbage, "not a bundle").unwrap();
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
    doc["spec"]["backends"][0]["tls"] = json!({
        "enabled": true,
        "server_name": "echo.internal",
        "ca_file": garbage.to_str().unwrap(),
    });
    let path = temp_config("tls-bad-ca.json", &doc);
    let out = gatewayd_with_timeout(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "TLS_INVALID");
    assert_eq!(error["pointer"], "/spec/backends/0/tls/ca_file");
}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-runtime && cargo test -p gatewayd --test serve_cli`
Expected: `upstream_tls_failures_are_502_upstream_tls` fails (`(502, "upstream_unavailable")` or `(500, "internal_error")` instead of `upstream_tls`), `https_listeners_and_upstream_tls_are_servable` fails (backend pointer still refused), `serve_reports_unusable_upstream_ca_file_with_exit_1` fails (`CAPABILITY_UNAVAILABLE`).

- [ ] **Step 3: Classify upstream TLS failures**

In `classify` in `proxy.rs`, insert directly after the `HTTPStatus(code) => (*code, "gateway_error"),` arm:

```rust
        TLSHandshakeFailure | InvalidCert | HandshakeError | TLSWantX509Lookup if upstream => {
            (502, "upstream_tls")
        }
        TLSHandshakeTimedout if upstream => (504, "upstream_timeout"),
```

- [ ] **Step 4: Build TLS peers**

In `upstream_peer`, replace

```rust
        let mut peer = HttpPeer::new(upstream.address, false, String::new());
        peer.options.connection_timeout = Some(Duration::from_millis(timeouts.connect_ms));
        peer.options.read_timeout = Some(Duration::from_millis(timeouts.upstream_header_ms));
        peer.options.idle_timeout = Some(Duration::from_millis(timeouts.idle_ms));
        if upstream.backend.protocol == BackendProtocol::Http2 {
            // Plaintext peer with H2-only ALPN: Pingora speaks h2c.
            peer.options.alpn = ALPN::H2;
        }
```

with

```rust
        let tls = upstream.backend.tls.as_ref();
        let sni = tls.map(|t| t.server_name.clone()).unwrap_or_default();
        let mut peer = HttpPeer::new(upstream.address, tls.is_some(), sni);
        peer.options.connection_timeout = Some(Duration::from_millis(timeouts.connect_ms));
        peer.options.read_timeout = Some(Duration::from_millis(timeouts.upstream_header_ms));
        peer.options.idle_timeout = Some(Duration::from_millis(timeouts.idle_ms));
        // `verify_cert` and `verify_hostname` keep Pingora's default (true);
        // a non-empty SNI is what turns verification on.
        peer.options.ca = upstream.ca.cloned();
        peer.options.alpn = match upstream.backend.protocol {
            // Plaintext peer with H2-only ALPN: Pingora speaks h2c.
            BackendProtocol::Http2 => ALPN::H2,
            BackendProtocol::Http1 => ALPN::H1,
        };
```

Never set `verify_cert` or `verify_hostname` to false anywhere.

- [ ] **Step 5: Lift the upstream TLS refusal**

In `capability.rs` delete the `for (i, b) in config.backends.iter().enumerate() { … }` loop (including its h2c comment) from `unavailable_capabilities`. Only the policy and plugin refusals remain.

- [ ] **Step 6: Run the Rust tests**

Run: `cargo test --workspace`
Expected: all pass.

- [ ] **Step 7: Add a TLS echo upstream and backend TLS to the harness**

In `tests/integration/upstreams.py`:

1. Add `import ssl` after `import socket`, and `from pathlib import Path` after the `http.server` import.
2. In `_EchoHandler._handle`, add this entry to the JSON payload dict, after `"client_port": …,`:

```python
                "alpn": self.connection.selected_alpn_protocol()
                if isinstance(self.connection, ssl.SSLSocket)
                else None,
```

3. Replace the `EchoServer` docstring and the first three lines of `__init__` (through `self.httpd = server_class(…)`) with:

```python
    """HTTP/1.1 keep-alive server that echoes what it received as JSON.

    With `tls=(cert_file, key_file)` it serves HTTPS, offers ALPN `h2` and
    `http/1.1`, and reports the protocol the client chose as `alpn`."""

    def __init__(self, name: str, quiet: bool = False, tls: tuple[Path, Path] | None = None):
        self.port = free_port()
        server_class = _QuietServer if quiet or tls else ThreadingHTTPServer
        self.httpd = server_class(("127.0.0.1", self.port), _EchoHandler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            context.set_alpn_protocols(["h2", "http/1.1"])
            # Failed handshakes (the tests that expect the gateway to refuse
            # this certificate) surface in accept() and are ignored there.
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
```

In `tests/integration/conftest.py`:

1. Replace the `backend` function with:

```python
def backend(backend_id: str, *addresses: str, protocol: str = "HTTP1", tls: dict | None = None) -> dict:
    """`tls` is the backend's `tls` object; plaintext when omitted."""
    return {
        "id": backend_id,
        "protocol": protocol,
        "load_balancing": "round_robin",
        "endpoints": [{"address": a, "weight": 1} for a in addresses],
        "tls": tls or {"enabled": False},
    }
```

2. In the `echo` fixture replace the inner `make` signature and constructor call with:

```python
    def make(name: str = "echo-a", quiet: bool = False, tls: tuple[Path, Path] | None = None) -> EchoServer:
        server = EchoServer(name, quiet=quiet, tls=tls)
```

- [ ] **Step 8: Write the upstream TLS E2E tests**

Append to `tests/integration/test_tls.py`:

```python


def upstream_tls(server_name: str, ca_file=None) -> dict:
    tls = {"enabled": True, "server_name": server_name}
    if ca_file:
        tls["ca_file"] = str(ca_file)
    return tls


def test_upstream_tls_with_custom_ca_and_http1_alpn(start_gateway, echo, ca, port):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    gw = start_gateway(
        make_config(port, [backend("echo", up.address, tls=upstream_tls("echo.upstream.test", ca.ca_file))])
    )
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/secure", headers=HOST)
    assert r.status_code == 200
    seen = r.json()
    assert seen["path"] == "/api/secure"
    # The upstream offers h2 and http/1.1; an HTTP1 backend must only offer http/1.1.
    assert seen["alpn"] == "http/1.1"


def test_upstream_hostname_mismatch_is_502_upstream_tls(start_gateway, echo, ca, port):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    gw = start_gateway(
        make_config(port, [backend("echo", up.address, tls=upstream_tls("other.upstream.test", ca.ca_file))])
    )
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"
    assert gw.access_log()[-1]["error"] == "upstream_tls"


def test_upstream_signed_by_an_untrusted_ca_is_502_upstream_tls(start_gateway, echo, ca, tmp_path, port):
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    other = TestCa(tmp_path, name="Other CA")
    gw = start_gateway(
        make_config(port, [backend("echo", up.address, tls=upstream_tls("echo.upstream.test", other.ca_file))])
    )
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"


def test_upstream_private_ca_is_untrusted_without_ca_file(start_gateway, echo, ca, port):
    """Without `ca_file` the system trust store applies, which does not know the test CA."""
    cert = ca.issue("upstream", ["echo.upstream.test"])
    up = echo(tls=(cert.cert_file, cert.key_file))
    gw = start_gateway(make_config(port, [backend("echo", up.address, tls=upstream_tls("echo.upstream.test"))]))
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_tls"
```

- [ ] **Step 9: Run the E2E suite**

```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
```

Expected: all pass, including the 4 new upstream TLS tests.

- [ ] **Step 10: Commit**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
git add crates/gateway-runtime apps/gatewayd tests/integration
git commit -m "Proxy to TLS upstreams with SNI, verification and upstream_tls errors

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Stream detection, stream timeouts, WebSocket and SSE

**Files:**
- Modify: `crates/gateway-runtime/src/proxy.rs`, `tests/integration/upstreams.py`, `tests/integration/conftest.py`, `tests/integration/requirements.txt`
- Create: `tests/integration/stream_upstreams.py`, `tests/integration/test_streams.py`
- Test: `crates/gateway-runtime/src/proxy.rs` (unit), `tests/integration/test_streams.py`

**Interfaces:**
- Consumes: `Timeouts::stream_idle()` (Task 1); `upstream_peer` from Task 5.
- Produces: `RequestCtx.stream: bool`; `fn is_stream_request(&RequestHeader) -> bool` (private to `proxy.rs`). Python: `conftest.STREAM_TIMEOUTS = {"upstream_header_ms": 500, "stream_idle_ms": 2500}`, fixture `ws_upstream` → `stream_upstreams.WebSocketUpstream` (`.address`, `.closed: threading.Event`), `EchoServer` path `/api/events[?gap_ms=N]` serving SSE events `one`, `two`, `three`.

- [ ] **Step 1: Write the failing unit tests**

In `proxy.rs` `mod tests`, change the `use super::{…};` line to:

```rust
    use super::{classify, has_dot_segment, is_stream_request, sanitize_forwarding_headers};
```

and add after the `use pingora::{Error, ErrorType};` line:

```rust

    fn request(headers: &[(&str, &str)]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/api", None).unwrap();
        for (name, value) in headers {
            request.append_header(name.to_string(), *value).unwrap();
        }
        request
    }

    #[test]
    fn stream_requests_are_websocket_grpc_or_sse() {
        for headers in [
            &[("upgrade", "websocket"), ("connection", "upgrade")][..],
            &[("upgrade", "WebSocket")],
            &[("upgrade", "h2c, websocket")],
            &[("content-type", "application/grpc")],
            &[("content-type", "application/grpc+proto")],
            &[("content-type", "Application/GRPC-web")],
            &[("accept", "text/event-stream")],
            &[("accept", "text/html, Text/Event-Stream;q=0.9")],
        ] {
            assert!(is_stream_request(&request(headers)), "{headers:?}");
        }
    }

    #[test]
    fn ordinary_requests_are_not_streams() {
        for headers in [
            &[][..],
            &[("accept", "application/json")],
            &[("accept", "text/event-streamx")],
            &[("content-type", "application/json")],
            &[("content-type", "application/grp")],
            &[("upgrade", "h2c")],
            &[("x-upgrade", "websocket")],
        ] {
            assert!(!is_stream_request(&request(headers)), "{headers:?}");
        }
    }
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-runtime --lib`
Expected: compile error `cannot find function is_stream_request`.

- [ ] **Step 3: Implement stream detection**

In `proxy.rs`, add above `fn request_meta`:

```rust
/// True when the request asks for a long-lived stream: a WebSocket upgrade
/// (`Upgrade: websocket`), a gRPC call (`content-type: application/grpc*`)
/// or an SSE subscription (`Accept: text/event-stream`). Decided from the
/// request because the upstream read timeout is fixed before it is sent.
fn is_stream_request(request: &RequestHeader) -> bool {
    let values = |name: &'static str| {
        request
            .headers
            .get_all(name)
            .into_iter()
            .filter_map(|v| v.to_str().ok())
    };
    let has_token = |name: &'static str, token: &str| {
        values(name).any(|v| {
            v.split(',').any(|item| {
                let media = item.split(';').next().unwrap_or("").trim();
                media.eq_ignore_ascii_case(token)
            })
        })
    };
    let grpc = values("content-type").next().is_some_and(|v| {
        v.get(..16)
            .is_some_and(|p| p.eq_ignore_ascii_case("application/grpc"))
    });
    has_token("upgrade", "websocket") || grpc || has_token("accept", "text/event-stream")
}
```

Add a field to `RequestCtx` after `body_bytes: u64,`:

```rust
    /// The request opens a long-lived stream (see `is_stream_request`).
    stream: bool,
```

and `stream: false,` after `body_bytes: 0,` in `new_ctx`.

- [ ] **Step 4: Apply the stream timeouts and exempt WebSocket frames from the body limit**

In `request_filter`, directly after the block

```rust
        if let Some(route_limit) = route.max_body_bytes {
            ctx.body_limit = ctx.body_limit.min(route_limit);
        }
```

insert:

```rust
        ctx.stream = is_stream_request(session.req_header());
        if ctx.stream {
            // Pingora's 60 s default would end a quiet WebSocket client
            // early. No-op for HTTP/2 downstreams, which have no read timeout.
            let idle = snapshot.config().native.spec.timeouts.stream_idle();
            session.set_read_timeout(Some(Duration::from_millis(idle)));
        }
```

In `request_body_filter`, rename the parameter `_session` to `session` and insert at the top of the body:

```rust
        // After a 101 the bytes are WebSocket frames, not a request body.
        if session.was_upgraded() {
            return Ok(());
        }
```

In `upstream_peer`, replace

```rust
        peer.options.read_timeout = Some(Duration::from_millis(timeouts.upstream_header_ms));
```

with

```rust
        // Pingora 0.9.1 applies one read timeout to the response head and to
        // every body read, fixed before the request is sent, so a stream
        // request gets the stream idle limit for both.
        let read_ms = if ctx.stream {
            timeouts.stream_idle()
        } else {
            timeouts.upstream_header_ms
        };
        peer.options.read_timeout = Some(Duration::from_millis(read_ms));
```

- [ ] **Step 5: Run the Rust tests**

Run: `cargo test --workspace`
Expected: all pass, including `stream_requests_are_websocket_grpc_or_sse` and `ordinary_requests_are_not_streams`.

- [ ] **Step 6: Add the WebSocket and SSE upstreams**

Add `websockets==17.4` as a new last line of `tests/integration/requirements.txt` and reinstall: `.venv-e2e/bin/pip install -r tests/integration/requirements.txt`.

Create `tests/integration/stream_upstreams.py`:

```python
"""WebSocket upstream for the streaming end-to-end tests (gRPC is added
with the gRPC tests). Binds 127.0.0.1 on a free port and runs on a daemon
thread.
"""

from __future__ import annotations

import threading

from websockets.sync.server import ServerConnection, serve


class WebSocketUpstream:
    """Echoes every WebSocket message. `closed` is set when a session ends."""

    def __init__(self):
        self.closed = threading.Event()
        self.server = serve(self._echo, "127.0.0.1", 0, ping_interval=None)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _echo(self, connection: ServerConnection) -> None:
        try:
            for message in connection:
                connection.send(message)
        finally:
            self.closed.set()

    def close(self) -> None:
        self.server.shutdown()
```

In `tests/integration/upstreams.py`:

1. Add `from urllib.parse import parse_qs, urlsplit` after `from pathlib import Path`.
2. In `_EchoHandler._handle`, insert directly before `if self.path.startswith("/api/slow"):`:

```python
        if self.path.startswith("/api/events"):
            self._events()
            return
```

3. Add this method to `_EchoHandler`, directly above the `do_GET = …` line:

```python
    def _events(self) -> None:
        """Server-sent events `one`, `two`, `three`, `gap_ms` apart (query
        parameter, default 1200), as a chunked `text/event-stream`."""
        query = parse_qs(urlsplit(self.path).query)
        gap = int(query.get("gap_ms", ["1200"])[0]) / 1000
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        for i, name in enumerate(("one", "two", "three")):
            if i:
                time.sleep(gap)
            event = f"data: {name}\n\n".encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(event), event))
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
```

In `tests/integration/conftest.py`:

1. Add `from stream_upstreams import WebSocketUpstream` between the `pki` and `upstreams` imports.
2. After the `REPO = …` line add:

```python


# Stream tests: a gap between reads longer than upstream_header_ms must
# survive on a stream, and a stream silent for longer than stream_idle_ms
# must end.
STREAM_TIMEOUTS = {"upstream_header_ms": 500, "stream_idle_ms": 2500}
```

3. Append the fixture:

```python


@pytest.fixture
def ws_upstream():
    server = WebSocketUpstream()
    yield server
    server.close()
```

- [ ] **Step 7: Write the WebSocket and SSE E2E tests**

Create `tests/integration/test_streams.py`:

```python
"""WebSocket and SSE through the gateway (spec section 3.3 and 3.5)."""

from __future__ import annotations

import os
import socket
import time

import httpx
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from conftest import STREAM_TIMEOUTS, backend, make_config

HOST = {"host": "api.localhost"}


def ws_connect(gw, path: str = "/api/ws"):
    sock = socket.create_connection(("127.0.0.1", gw.port), timeout=5)
    # No keepalive pings (they would reset the idle timer) and no compression
    # (payload sizes must reach the gateway as sent).
    return connect(
        f"ws://api.localhost:{gw.port}{path}",
        sock=sock,
        ping_interval=None,
        compression=None,
        open_timeout=5,
    )


def test_websocket_echo_survives_an_idle_gap_longer_than_upstream_header_ms(start_gateway, ws_upstream, port):
    gw = start_gateway(make_config(port, [backend("ws", ws_upstream.address)], timeouts=STREAM_TIMEOUTS))
    with ws_connect(gw) as ws:
        ws.send("first")
        assert ws.recv(timeout=5) == "first"
        time.sleep(1.2)
        ws.send("second")
        assert ws.recv(timeout=5) == "second"


def test_websocket_traffic_is_not_capped_by_max_body_bytes(start_gateway, ws_upstream, port):
    gw = start_gateway(
        make_config(
            port,
            [backend("ws", ws_upstream.address)],
            timeouts=STREAM_TIMEOUTS,
            limits={"max_body_bytes": 4096},
        )
    )
    with ws_connect(gw) as ws:
        for _ in range(10):
            message = os.urandom(1000)
            ws.send(message)
            assert ws.recv(timeout=5) == message


def test_websocket_closes_after_stream_idle_ms(start_gateway, ws_upstream, port):
    gw = start_gateway(make_config(port, [backend("ws", ws_upstream.address)], timeouts=STREAM_TIMEOUTS))
    with ws_connect(gw) as ws:
        ws.send("hello")
        assert ws.recv(timeout=5) == "hello"
        started = time.monotonic()
        with pytest.raises((ConnectionClosed, TimeoutError)):
            ws.recv(timeout=10)
        elapsed = time.monotonic() - started
    assert 2.0 <= elapsed < 8.0, elapsed
    assert ws_upstream.closed.wait(5)


def sse_chunks(gw, accept: str | None):
    """Yields (seconds since request, chunk) for one /api/events response."""
    headers = dict(HOST)
    if accept:
        headers["accept"] = accept
    started = time.monotonic()
    with httpx.Client(timeout=10) as c, c.stream("GET", f"{gw.url}/api/events", headers=headers) as r:
        assert r.status_code == 200
        for chunk in r.iter_raw():
            yield time.monotonic() - started, chunk


def test_sse_streams_events_as_they_arrive(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts=STREAM_TIMEOUTS))
    received = b""
    first_at = None
    for at, chunk in sse_chunks(gw, "text/event-stream"):
        received += chunk
        if first_at is None and b"data: one" in received:
            first_at = at
    # `one` arrives before the upstream's first 1.2 s pause ends...
    assert first_at is not None and first_at < 1.0, first_at
    # ...and the 1.2 s gaps (longer than upstream_header_ms) do not cut the stream.
    assert received == b"data: one\n\ndata: two\n\ndata: three\n\n"


def test_sse_without_event_stream_accept_keeps_the_short_read_timeout(start_gateway, echo, port):
    """Stream detection is by request: a plain GET for the same resource is
    still bounded by upstream_header_ms between reads (documented)."""
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts=STREAM_TIMEOUTS))
    received = b""
    with pytest.raises(httpx.HTTPError):
        for _, chunk in sse_chunks(gw, None):
            received += chunk
    assert b"data: one" in received and b"data: two" not in received
```

The client disables WebSocket compression on purpose: with permessage-deflate, 1000 repeated bytes shrink to about 16 and the body-limit test would pass even without the exemption. The payloads are random for the same reason.

- [ ] **Step 8: Run the E2E suite**

```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
```

Expected: all pass, including the 5 tests in `test_streams.py`.

- [ ] **Step 9: Prove the tests depend on the change**

Temporarily change `let read_ms = if ctx.stream {` to `let read_ms = if false && ctx.stream {` and `if session.was_upgraded() {` to `if false && session.was_upgraded() {`, rebuild the release binary and run `.venv-e2e/bin/python -m pytest tests/integration/test_streams.py -q`. Expected: the idle-gap, max-body, close-after-idle and SSE-streaming tests fail. Revert both edits (`git diff crates/gateway-runtime/src/proxy.rs` must show only this task's intended changes), rebuild, and rerun to green.

- [ ] **Step 10: Commit**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
git add crates/gateway-runtime tests/integration
git commit -m "Keep WebSocket, SSE and gRPC streams open with stream_idle_ms

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: gRPC end to end

No production code is expected to change: Tasks 4–6 already carry gRPC. This task proves the spec's gRPC guarantees. If a test fails, use superpowers:systematic-debugging, fix the gateway (not the assertion), and say so in the report.

**Files:**
- Modify: `tests/integration/stream_upstreams.py`, `tests/integration/conftest.py`, `tests/integration/requirements.txt`
- Create: `tests/integration/test_grpc.py`

**Interfaces:**
- Consumes: `STREAM_TIMEOUTS`, `make_config(tls=…)`, `backend(tls=…)`, fixture `ca` (Tasks 4–6).
- Produces: `stream_upstreams.GRPC_SERVICE = "zaaf.test.Echo"`, `GrpcUpstream(tls=None, gap=1.2)` with `.address`, `.deadlines`, `.hang_started`, `.cancelled`; fixture `grpc_upstream` (factory taking the same keyword arguments); `make_config(..., path_prefix: str = "/api")`.

- [ ] **Step 1: Add grpcio and the gRPC upstream**

Add `grpcio==1.85.4` as a new last line of `tests/integration/requirements.txt` and reinstall: `.venv-e2e/bin/pip install -r tests/integration/requirements.txt`.

Replace the whole of `tests/integration/stream_upstreams.py` with:

```python
"""gRPC and WebSocket upstreams for the streaming end-to-end tests.

Both bind 127.0.0.1 on a free port and run on daemon threads. The gRPC
service uses raw bytes as messages, so no protobuf code is generated.
"""

from __future__ import annotations

import threading
import time
from concurrent import futures
from pathlib import Path

import grpc
from websockets.sync.server import ServerConnection, serve

GRPC_SERVICE = "zaaf.test.Echo"


class GrpcUpstream:
    """`/zaaf.test.Echo/{Unary,ClientStream,ServerStream,Bidi,Hang}`.

    - Unary echoes the request; `fail` aborts with NOT_FOUND; `sleep:<ms>`
      waits first. The deadline the server saw is appended to `deadlines`.
    - ClientStream joins every request message.
    - ServerStream sends `msg-0..msg-<n-1>` for request `<n>`, `gap` seconds
      apart, with trailing metadata `x-stream-trailer: done`.
    - Bidi echoes each message as it arrives.
    - Hang sets `hang_started`, waits until the call is cancelled, then sets
      `cancelled`.
    Plaintext (h2c) unless `tls=(cert_file, key_file)`.
    """

    def __init__(self, tls: tuple[Path, Path] | None = None, gap: float = 1.2):
        self.gap = gap
        self.deadlines: list[float | None] = []
        self.hang_started = threading.Event()
        self.cancelled = threading.Event()
        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=16))
        handlers = {
            "Unary": grpc.unary_unary_rpc_method_handler(self._unary),
            "ClientStream": grpc.stream_unary_rpc_method_handler(self._client_stream),
            "ServerStream": grpc.unary_stream_rpc_method_handler(self._server_stream),
            "Bidi": grpc.stream_stream_rpc_method_handler(self._bidi),
            "Hang": grpc.unary_unary_rpc_method_handler(self._hang),
        }
        self.server.add_generic_rpc_handlers(
            (grpc.method_handlers_generic_handler(GRPC_SERVICE, handlers),)
        )
        if tls:
            cert, key = (p.read_bytes() for p in tls)
            credentials = grpc.ssl_server_credentials([(key, cert)])
            self.port = self.server.add_secure_port("127.0.0.1:0", credentials)
        else:
            self.port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _unary(self, request: bytes, context: grpc.ServicerContext) -> bytes:
        self.deadlines.append(context.time_remaining())
        if request == b"fail":
            context.abort(grpc.StatusCode.NOT_FOUND, "no such item")
        if request.startswith(b"sleep:"):
            time.sleep(int(request[6:]) / 1000)
        return request

    def _client_stream(self, requests, context) -> bytes:
        return b"".join(requests)

    def _server_stream(self, request: bytes, context):
        context.set_trailing_metadata((("x-stream-trailer", "done"),))
        for i in range(int(request)):
            if i:
                time.sleep(self.gap)
            yield f"msg-{i}".encode()

    def _bidi(self, requests, context):
        for message in requests:
            yield message

    def _hang(self, request: bytes, context: grpc.ServicerContext) -> bytes:
        self.hang_started.set()
        while context.is_active():
            time.sleep(0.02)
        self.cancelled.set()
        return b""

    def close(self) -> None:
        self.server.stop(grace=None)


class WebSocketUpstream:
    """Echoes every WebSocket message. `closed` is set when a session ends."""

    def __init__(self):
        self.closed = threading.Event()
        self.server = serve(self._echo, "127.0.0.1", 0, ping_interval=None)
        self.port = self.server.socket.getsockname()[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _echo(self, connection: ServerConnection) -> None:
        try:
            for message in connection:
                connection.send(message)
        finally:
            self.closed.set()

    def close(self) -> None:
        self.server.shutdown()
```

- [ ] **Step 2: Let routes match the gRPC service path**

In `tests/integration/conftest.py`:

1. Change the import to `from stream_upstreams import GrpcUpstream, WebSocketUpstream`.
2. Add a `path_prefix: str = "/api",` parameter after `tls: dict | None = None,` in `make_config`, change the docstring's first line to `"""A servable config: one listener, one route for `path_prefix` on host` / `api.localhost. …` (full text below), and use it in the route match:

```python
    tls: dict | None = None,
    path_prefix: str = "/api",
) -> dict:
    """A servable config: one listener, one route for `path_prefix` on host
    api.localhost. `tls` (certificate_file, private_key_file) makes the
    listener HTTPS."""
```

```python
                    "matches": [{"path": {"type": "PathPrefix", "value": path_prefix}, "methods": ["GET", "HEAD", "POST", "PUT"]}],
```

3. Insert this fixture before the `ws_upstream` fixture:

```python
@pytest.fixture
def grpc_upstream():
    servers: list[GrpcUpstream] = []

    def make(**kwargs) -> GrpcUpstream:
        server = GrpcUpstream(**kwargs)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


```

- [ ] **Step 3: Write the gRPC E2E tests**

Create `tests/integration/test_grpc.py`:

```python
"""gRPC through the gateway: all four call types, status and trailers,
deadlines and cancellation (spec section 3.3 and 3.5)."""

from __future__ import annotations

import time

import grpc
import pytest

from conftest import STREAM_TIMEOUTS, backend, make_config
from stream_upstreams import GRPC_SERVICE


def grpc_gateway(start_gateway, upstream, port):
    """h2c listener -> h2c upstream, one route for the test service."""
    config = make_config(
        port,
        [backend("grpc", upstream.address, protocol="HTTP2")],
        http2=True,
        timeouts=STREAM_TIMEOUTS,
        path_prefix=f"/{GRPC_SERVICE}",
    )
    return start_gateway(config)


def channel(gw) -> grpc.Channel:
    return grpc.insecure_channel(
        f"127.0.0.1:{gw.port}", options=[("grpc.default_authority", "api.localhost")]
    )


def method(ch: grpc.Channel, kind: str, name: str):
    return getattr(ch, kind)(f"/{GRPC_SERVICE}/{name}")


def test_grpc_unary(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)
    with channel(gw) as ch:
        assert method(ch, "unary_unary", "Unary")(b"hello", timeout=5) == b"hello"


def test_grpc_client_streaming(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)
    with channel(gw) as ch:
        reply = method(ch, "stream_unary", "ClientStream")(iter([b"a", b"b", b"c"]), timeout=5)
    assert reply == b"abc"


def test_grpc_server_streaming_survives_gaps_and_forwards_trailers(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(gap=1.2), port)
    with channel(gw) as ch:
        call = method(ch, "unary_stream", "ServerStream")(b"3", timeout=10)
        assert list(call) == [b"msg-0", b"msg-1", b"msg-2"]
        assert call.code() == grpc.StatusCode.OK
        assert ("x-stream-trailer", "done") in call.trailing_metadata()


def test_grpc_bidi_streaming(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)

    def requests():
        for i in range(3):
            yield f"m{i}".encode()
            time.sleep(0.7)  # longer than upstream_header_ms

    with channel(gw) as ch:
        assert list(method(ch, "stream_stream", "Bidi")(requests(), timeout=10)) == [b"m0", b"m1", b"m2"]


def test_grpc_non_ok_status_in_trailers_is_not_rewritten(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)
    with channel(gw) as ch, pytest.raises(grpc.RpcError) as error:
        method(ch, "unary_unary", "Unary")(b"fail", timeout=5)
    assert error.value.code() == grpc.StatusCode.NOT_FOUND
    assert error.value.details() == "no such item"


def test_grpc_deadline_is_forwarded(start_gateway, grpc_upstream, port):
    upstream = grpc_upstream()
    gw = grpc_gateway(start_gateway, upstream, port)
    with channel(gw) as ch, pytest.raises(grpc.RpcError) as error:
        method(ch, "unary_unary", "Unary")(b"sleep:3000", timeout=1)
    assert error.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
    # The upstream saw the client's one-second deadline (grpc-timeout was
    # forwarded); without it `time_remaining()` would be None.
    assert upstream.deadlines and upstream.deadlines[0] is not None
    assert 0 < upstream.deadlines[0] <= 1.5


def test_grpc_client_cancellation_reaches_the_upstream(start_gateway, grpc_upstream, port):
    upstream = grpc_upstream()
    gw = grpc_gateway(start_gateway, upstream, port)
    with channel(gw) as ch:
        call = method(ch, "unary_unary", "Hang").future(b"", timeout=30)
        assert upstream.hang_started.wait(5)
        call.cancel()
        assert upstream.cancelled.wait(5), "upstream call was not cancelled"


def test_grpc_over_https_listener_and_tls_upstream(start_gateway, grpc_upstream, ca, port):
    """h2 via ALPN on both sides: gRPC needs HTTP/2, so this also proves the
    gateway offers `h2` to an HTTP2 TLS backend."""
    listener = ca.issue("gateway", ["api.localhost"])
    upstream_cert = ca.issue("upstream", ["grpc.upstream.test"])
    upstream = grpc_upstream(tls=(upstream_cert.cert_file, upstream_cert.key_file))
    tls_backend = backend(
        "grpc",
        upstream.address,
        protocol="HTTP2",
        tls={"enabled": True, "server_name": "grpc.upstream.test", "ca_file": str(ca.ca_file)},
    )
    gw = start_gateway(
        make_config(
            port,
            [tls_backend],
            http2=True,
            tls={"certificate_file": str(listener.cert_file), "private_key_file": str(listener.key_file)},
            path_prefix=f"/{GRPC_SERVICE}",
        )
    )
    credentials = grpc.ssl_channel_credentials(root_certificates=ca.ca_file.read_bytes())
    options = [("grpc.ssl_target_name_override", "api.localhost"), ("grpc.default_authority", "api.localhost")]
    with grpc.secure_channel(f"127.0.0.1:{gw.port}", credentials, options=options) as ch:
        assert method(ch, "unary_unary", "Unary")(b"secure", timeout=5) == b"secure"
```

- [ ] **Step 4: Run the E2E suite**

```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
```

Expected: all pass, including the 8 tests in `test_grpc.py`. Run `test_grpc.py` three times in a row to check the timing-based tests are stable.

- [ ] **Step 5: Commit**

```bash
git add tests/integration
git commit -m "Prove gRPC unary, streaming, status, deadline and cancellation through the gateway

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Reject `;`-parameter dot segments

**Files:**
- Modify: `crates/gateway-runtime/src/proxy.rs`
- Test: `crates/gateway-runtime/src/proxy.rs` (unit), `tests/integration/test_proxy.py`

**Interfaces:**
- Consumes: `has_dot_segment` (V2).
- Produces: no new names; `has_dot_segment` also returns true for `..;x`, `.;x`, `%2e%2e;x`, `..%3bx` segments.

- [ ] **Step 1: Write the failing tests**

In `proxy.rs`, add to the list in `detects_literal_and_encoded_dot_segments` (after `"/api/x/%2e%2E",`):

```rust
            "/api/..;/admin",
            "/api/..;jsessionid=x/admin",
            "/api/.;x/y",
            "/api/%2e%2e;x/admin",
            "/api/..%3b/admin",
            "/api/..%3B/admin",
            "/api/x/..;",
```

and to the list in `accepts_paths_without_dot_segments` (after `"/api/é/%2ex",`):

```rust
            "/api/a;b/c",
            "/api/;/x",
            "/api/...;x",
            "/api/x..;y",
            "/api/%3b../x",
```

In `tests/integration/test_proxy.py`, add to `DOT_SEGMENT_TARGETS` (after `"/api/..?q=1",`):

```python
    "/api/..;/admin",
    "/api/..;jsessionid=x/admin",
    "/api/.;x/y",
    "/api/%2e%2e;x/admin",
    "/api/..%3b/admin",
    "/api/x/..;",
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-runtime --lib dot_segment`
Expected: `detects_literal_and_encoded_dot_segments` fails on `/api/..;/admin`.

- [ ] **Step 3: End a segment at `;` or `%3b`**

Replace the doc comment and the start of `has_dot_segment` through `match rest.get(..3) {` with:

```rust
/// True when any segment of the raw path is `.` or `..`, including
/// percent-encoded dots (`%2e`, any case). A `;` parameter (`..;x`, also as
/// `%3b`) ends the segment, as servlet containers treat it. Nothing else is
/// decoded.
fn has_dot_segment(path: &str) -> bool {
    path.split('/').any(|segment| {
        let mut decoded = String::with_capacity(segment.len());
        let mut rest = segment;
        while !rest.is_empty() {
            if rest.starts_with(';') {
                break;
            }
            match rest.get(..3) {
                Some(p) if p.eq_ignore_ascii_case("%3b") => break,
```

(the existing `Some(p) if p.eq_ignore_ascii_case("%2e") => {` arm and the rest of the function stay as they are).

- [ ] **Step 4: Run the tests**

```bash
cargo test --workspace
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
```

Expected: all pass, including `test_dot_segments_are_rejected_with_400` with the new targets.

- [ ] **Step 5: Commit**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
git add crates/gateway-runtime/src/proxy.rs tests/integration/test_proxy.py
git commit -m "Reject dot segments hidden behind ; path parameters

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: Documentation and final verification

**Files:**
- Modify: `README.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes: everything above. Produces: no code.

- [ ] **Step 1: Update the README status table**

In `README.md` under `## Status`, replace these rows:

```markdown
| `gatewayd serve`: HTTP/1.1 and h2c downstream, HTTP/1.1 and h2c upstream, weighted round-robin, connection reuse | Implemented (V2) |
| Gateway errors 400 `bad_request`, 404 `no_route`, 413, 431, 502, 503 `overloaded`, 504; JSON access log on stderr | Implemented (V2) |
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and `X-Forwarded-For` set to the peer IP | Implemented (V2) |
| HTTPS listeners, upstream TLS, gRPC/WebSocket/SSE guarantees | Not yet (V3); `serve` refuses TLS configs |
```

with:

```markdown
| `gatewayd serve`: HTTP/1.1 and h2c downstream, HTTP/1.1 and h2c upstream, weighted round-robin, connection reuse | Implemented (V2) |
| Gateway errors 400 `bad_request`, 404 `no_route`, 413, 431, 502 (`upstream_unavailable`, `upstream_invalid`, `upstream_tls`), 503 `overloaded`, 504; JSON access log on stderr | Implemented (V2, `upstream_tls` V3) |
| Request hygiene: dot-segment paths (`.`, `..`, `%2e` forms, also before a `;` or `%3b` parameter such as `..;`) rejected with 400; client `X-Forwarded-For`/`Forwarded` stripped and `X-Forwarded-For` set to the peer IP | Implemented (V2, `;` forms V3) |
| HTTPS listeners: certificate chain and key loaded and checked at startup (`TLS_UNAVAILABLE` exit 3, `TLS_INVALID` exit 1, before binding); ALPN `h2` + `http/1.1` when `http2` is true | Implemented (V3) |
| Upstream TLS: SNI = `server_name`, chain and hostname always verified, `ca_file` or the system trust store, ALPN from `backend.protocol`; failures are 502 `upstream_tls` | Implemented (V3) |
| gRPC (unary, client, server and bidi streaming; status, trailers, `grpc-timeout` and cancellation forwarded), WebSocket, SSE; `timeouts.stream_idle_ms` (default 300000) for streams | Implemented (V3) |
```

- [ ] **Step 2: Document the TLS startup behaviour and the stream mechanism**

Under `### Startup, readiness and failure behaviour`, add as the first bullet:

```markdown
- Listener certificates and keys and upstream `ca_file` bundles are read once at startup. A missing or unreadable file fails with `TLS_UNAVAILABLE` (exit 3); a file that is not PEM, a key that does not match its certificate, or an expired certificate fails with `TLS_INVALID` (exit 1). Listener files are checked before any socket is bound. `check` validates their shape only and never reads them. Replacing a certificate requires a restart (hot reload is planned for V6).
```

Under `### Known limitations`, replace the bullet

```markdown
- `upstream_header_ms` is applied as Pingora's per-read timeout, so it also bounds gaps between upstream body chunks.
```

with:

```markdown
- Stream timeouts are chosen from the request, because Pingora 0.9.1 fixes the upstream read timeout before the request is sent. A request with `Upgrade: websocket`, `content-type: application/grpc*` or `Accept: text/event-stream` uses `timeouts.stream_idle_ms` (default 300000) for the wait for the response head, for every upstream read, and for HTTP/1 downstream reads. Every other request uses `upstream_header_ms` for the head and between upstream body chunks, so a streaming response to a request without those headers is cut after `upstream_header_ms` of silence.
- An upgraded WebSocket connection holds one `max_in_flight` permit for its whole lifetime, and its frames are not counted against `max_body_bytes`. A gRPC client stream is a request body: its total size counts against `max_body_bytes` (raise the route's `max_body_bytes` for long client streams).
- HTTP/1 response trailers are not forwarded (Pingora 0.9.1). gRPC trailers travel over HTTP/2 and are forwarded.
```

and delete the bullet `- Path parameters such as \`..;\` are not treated as dot segments yet.`

- [ ] **Step 3: Update the examples README (Indonesian)**

In `examples/standalone/README.md`, replace the paragraph that starts with ``gatewayd serve` pada V2 hanya menjalankan konfigurasi tanpa policy, plugin dan TLS.`` with:

```markdown
`gatewayd serve` pada V3 menjalankan konfigurasi tanpa policy dan plugin, termasuk listener HTTPS dan upstream TLS. `gateway-minimal.json` adalah contoh yang dapat di-`serve`: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. Contoh lain tetap valid untuk `check`/`explain`, tetapi `serve` menolaknya dengan `CAPABILITY_UNAVAILABLE` sampai V4 (policy) dan V5 (Lua). Field `admin`, `telemetry` dan `timeouts.total_ms` dilaporkan sebagai `NOT_ENFORCED` saat startup. File sertifikat, kunci dan `ca_file` dibaca saat startup: file yang tidak ada atau tidak bisa dibaca menghasilkan `TLS_UNAVAILABLE` (exit 3); PEM rusak, kunci yang tidak cocok atau sertifikat kedaluwarsa menghasilkan `TLS_INVALID` (exit 1).
```

In the `Batasan yang diketahui:` paragraph, replace ``; `upstream_header_ms` juga membatasi jeda antar potongan body dari upstream;`` with:

```markdown
; request stream (header `Upgrade: websocket`, `content-type: application/grpc*` atau `Accept: text/event-stream`) memakai `timeouts.stream_idle_ms` (default 300000) sebagai batas jeda, sedangkan request lain tetap dibatasi `upstream_header_ms` di antara potongan body dari upstream;
```

- [ ] **Step 4: Run the full verification, as CI does**

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
.venv-e2e/bin/pip install -r tests/integration/requirements.txt
.venv-e2e/bin/python -m pytest tests/integration -q
(cd apps/web-console && pnpm check:types)
```

Expected: everything passes; pytest reports 51 passed (29 from V2 plus the new ones; the exact count must match `pytest --collect-only -q | tail -1`). `.github/workflows/rust.yml` needs no change: its E2E step installs `requirements.txt` and runs the whole directory on Linux amd64 and arm64. `web.yml` triggers on `contracts/config/**` and re-checks the regenerated type.

- [ ] **Step 5: Commit**

```bash
git add README.md examples/standalone/README.md
git commit -m "Document V3 TLS and streaming status and limits

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## Self-review against the spec

| Spec item | Task |
|---|---|
| §2 `stream_idle_ms` in schema, Rust model and compile; regenerate `native-config.ts`; no console form | 1 |
| §3.1 HTTPS listeners, PEM chain + key, ALPN by `http2`, `TLS_UNAVAILABLE`/`TLS_INVALID` with exit codes and pointers, no key material in messages, `check` does not read files, rotation = restart, probe/readiness unchanged | 3, 4, 9 |
| §3.2 SNI, hostname verification, `ca_file` or system roots, no insecure option, 502 `upstream_tls`, retries off, ALPN from `backend.protocol` | 2, 3, 5 |
| §3.3 gRPC four call types, trailers, non-OK status, `grpc-timeout`, cancellation | 6, 7 |
| §3.3 WebSocket both ways, permit held for lifetime (documented) | 6, 9 |
| §3.3 SSE streamed without buffering | 6 |
| §3.3 stream idle timeout; mechanism verified first and recorded in README | 1, 6, 9 |
| §3.3 HTTP/1 response trailers unsupported, documented | 9 |
| §3.4 gate lifts HTTPS and upstream TLS, keeps policies/plugins | 4, 5 |
| §3.4 `..;` forms → 400 | 8 |
| §3.5 test-time certificates; E2E for TLS, gRPC, WebSocket, SSE, `..;`; unit tests for the compile field and errors; CI shape unchanged | 1–8, 9 |
| §6 README status table says exactly what is implemented | 9 |
