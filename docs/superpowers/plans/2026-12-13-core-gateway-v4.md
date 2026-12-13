# Core Gateway V4 (JWT + Local Rate Limit) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `gatewayd serve` enforces the native policies a route binds: an RS256 JWT policy validated against a background-refreshed JWKS, then per-node token-bucket rate limits keyed by client IP or JWT subject.

**Architecture:** A new Pingora-free crate `crates/gateway-policy` holds all policy logic as pure, clock-injected code: the token bucket, JWKS parsing and freshness, JWT validation (OpenSSL RS256), and `PolicySet::evaluate`. `gateway-runtime` prepares a `PolicySet` per snapshot (bound policies only), calls it from one localized step at the end of `request_filter` (`policy_step.rs`), and runs one `jwks-refresh` thread that fetches each JWT policy's `jwks_url` through Pingora's own HTTPS client (OpenSSL, verification on). Requests only read caches; nothing on the request path waits for the network.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (OpenSSL), openssl 0.10.82, base64 0.22.1, serde_json, tokio 1.54.2 (already in `Cargo.lock` through Pingora); pytest E2E with `cryptography` 50.0.2 (already pinned).

Spec: `docs/superpowers/specs/2026-12-13-core-v4-and-v5-design.md` sections 1–3, 5, 6.

## Global Constraints

- Toolchain and pins stay as on `main`: Rust `1.99.1`, `pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }`, `Cargo.lock` committed, CI uses `--locked`. New workspace dependencies: `base64 = "0.22"` and `tokio = { version = "1", features = ["rt", "time", "net"] }`, both already locked (0.22.1, 1.54.2); the only `Cargo.lock` changes are the new `gateway-policy` package entry (Task 2) and two new dependency edges of `gateway-runtime`: `gateway-policy` (Task 5) and `tokio` (Task 6). No other crate is added.
- One TLS and crypto stack (ADR-002): OpenSSL only. No `jsonwebtoken` (its backends are aws-lc-rs or RustCrypto), no rustls, no ring. RS256 is verified with `openssl::sign::Verifier` (SHA-256, PKCS#1 v1.5); JOSE parsing is strict and minimal; no hand-written cryptography.
- `crates/gateway-policy` must not depend on Pingora, tokio or anything that does network or filesystem I/O (`docs/TECHNICAL_DESIGN.md` crate rules).
- Contract: no schema change. `contracts/config/native-v1alpha1.schema.json` and `apps/web-console/src/contract/native-config.ts` are not touched. One new compile error code: `CONFLICTING_POLICIES`.
- Request pipeline: route → JWT → local rate limit → (V5 plugins) → upstream. A rejection stops before an upstream is selected. The policy step is the last statement block of `request_filter` before `Ok(false)` and lives in `crates/gateway-runtime/src/policy_step.rs`, so V5's plugin step can be appended right after it with a trivial merge. `capability.rs` lifts only the policy refusal; the plugin refusal stays.
- JWT: token only from exactly one `Authorization: Bearer <token>` header, at most 8192 bytes. Accept only `alg: RS256`; refuse `crit`; `typ`, when present, is `JWT` or `at+jwt` (case-insensitive, optional `application/` prefix); `kid` required and looked up in the configured JWKS. Signature verified before any claim is read. `iss` == policy `issuer`; `aud` (string or array) contains policy `audience`; `exp` required; `exp`/`nbf`/`iat` honour `clock_skew_seconds`; `sub` required, non-empty, at most 256 bytes. Issuer and key source come only from config, never from the token.
- Responses (body `{"code": ..., "request_id": ...}` as today): missing/malformed credential → 401 `unauthorized` + `WWW-Authenticate: Bearer`; invalid token → 401 `unauthorized` + `WWW-Authenticate: Bearer error="invalid_token"`; JWKS never fetched or older than `max_stale_seconds` → 503 `jwks_unavailable`; empty bucket → 429 `rate_limited` + `Retry-After` (whole seconds, ≥ 1). V4 produces no 403 (no authorization rules exist yet). No token, claim, URL or key value appears in any response or log line.
- JWKS: fetched only from the configured `https://` URL with a DNS host (compile rejects IP literals, user info, fragments: `INVALID_VALUE` at `/spec/policies/N/jwks_url`), certificate and hostname verified against the system trust store (OpenSSL honours `SSL_CERT_FILE`/`SSL_CERT_DIR`), body at most 256 KiB (262144 bytes), at most 64 `keys` entries, RSA keys 2048–8192 bits, a duplicated `kid` dropped. Background fetch starts at `serve` startup; refetch every `refresh_seconds`; failure retried after `min(refresh_seconds, 5 s)`; last good keys usable until `max_stale_seconds` after their fetch, then fail closed; an unknown `kid` requests at most one early refetch per 10 s and is refused meanwhile. Fetch timeouts: connect 3 s, read/write 5 s, whole fetch 10 s.
- Rate limit: token bucket per policy and key, capacity `burst`, refill `rate_per_second`, starts full, cost 1, monotonic clock, atomic under concurrency (sharded mutex, 16 shards). At most 100000 tracked keys per policy; when a shard is full only completely refilled buckets are evicted, and a key that finds no room is limited (429), never let through. `jwt_subject` keys exist only after a successful JWT; a route binding a `jwt_subject` limit without a JWT policy is `MISSING_DEPENDENCY` at `/spec/routes/N/policy_ids/J`; a route binding two JWT policies is `CONFLICTING_POLICIES` at `/spec/routes/N/policy_ids`. Per node only, not a cluster quota (ADR-006).
- State shape for V6 (reload, not implemented here): all policy state is built by a pure prepare step (`PolicySet::new` inside `Snapshot::prepare`) from the compiled config, held by the snapshot (never process-global), keyed by policy id with a settings fingerprint (`policy_fingerprint`), and JWKS refresh runs per prepared state through a `JwksRefresher` handle with a clean `stop()`. Only policies bound to a route get state (an unbound JWT policy causes no fetch).
- Tests: certificates and keys generated at test time, nothing secret committed. E2E servers bind port 0 themselves; no new fixed ports or paths (the existing `127.0.0.1:9090` and admin socket strings in `conftest.py` stay as they are). Timing assertions only in the safe direction for slow Linux arm64 CI.
- Errors keep `{code, pointer, message}` with RFC 6901 pointers; messages never contain values from the document.
- Commit messages end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/` (the old prototype).

## Library decisions (with evidence)

- **JWT verification: OpenSSL primitives, not a JOSE crate.** `cargo info jsonwebtoken` (12.0.0): crypto features are only `aws_lc_rs` and `rust_crypto` — a second crypto stack, against ADR-002. `josekit` 0.11.1 has an `openssl` feature but brings a full JWE/JWS stack for one algorithm. `openssl` 0.10.82, `base64` 0.22.1 and `serde_json` are already locked, so RS256 verification via `openssl::sign::Verifier` plus strict three-segment parsing adds no dependency.
- **JWKS HTTPS client: Pingora's `pingora::connectors::http::Connector`.** Same OpenSSL stack and the same verification behaviour as upstream TLS: `HttpPeer::new(addr, true, sni)` with a non-empty SNI turns on chain and hostname verification (`pingora-core-0.9.1/src/connectors/tls/boringssl_openssl/mod.rs:200-225`); without `peer.options.ca` the connector uses `set_default_verify_paths` (`:115`, `:139`), which honours `SSL_CERT_FILE` (the E2E tests rely on this). API: `Connector::new(None)`, `get_http_session(&peer)` (`connectors/http/mod.rs:66`), `HttpSession::{write_request_header, finish_request_body, read_response_header, response_header, read_response_body}` (`protocols/http/client.rs:67-177`). No hyper/hyper-openssl needed.
- **Background runtime:** one named thread `jwks-refresh` with a tokio current-thread runtime; each fetch runs in its own `tokio::spawn`, so a panic while parsing a hostile response ends only that fetch.

## Plan decisions beyond the spec text

1. Policy order on a route is fixed: the (single) JWT policy first, then rate limits in the order the route lists them, whatever order `policy_ids` uses. Refused tokens never spend a bucket.
2. An unknown `kid` is refused immediately (401) and requests an early refetch; requests never wait for a fetch.
3. A JWKS `kid` that appears twice is dropped (ambiguous); non-RSA, encryption or non-RS256 keys are ignored, not errors. A document with no usable key counts as a failed fetch.
4. `client_ip` keys use the TCP peer IP; a request without one (not possible on TCP listeners) shares one `unknown` bucket.
5. The access log gains `"jwt_policy"` (the validating policy id, or null). The subject is not logged.
6. `jwks_url` must have a DNS host (no IP literal): certificate host checks are DNS-only, and an empty or IP SNI would weaken verification.

## File map

| File | Responsibility | Task |
|---|---|---|
| `crates/gateway-config/src/{compile,error,lib}.rs` | `CONFLICTING_POLICIES`, route binding rules, `JwksUrl` + `parse_jwks_url` | 1 |
| `crates/gateway-policy/Cargo.toml`, `src/lib.rs` | New crate | 2–4 |
| `crates/gateway-policy/src/rate_limit.rs` | `RateLimiter`, `Admission` | 2 |
| `crates/gateway-policy/src/jwks.rs` | `KeySet`, `JwksCache` | 3 |
| `crates/gateway-policy/src/{jwt,decision,policy_set}.rs` | `validate`, `bearer_token`, `Rejection`, `Identity`, `PolicySet` | 4 |
| `crates/gateway-policy/tests/{token_bucket,jwks,jwt,policy_set}.rs`, `tests/common/mod.rs` | Unit tests, key/token helpers | 2–4 |
| `crates/gateway-runtime/src/{policy_step,snapshot,capability,proxy,lib}.rs` | Policy step, snapshot-held `PolicySet`, gate, 401/429/503 responses | 5 |
| `crates/gateway-runtime/src/jwks_refresh.rs` | `JwksRefresher`, Pingora HTTPS fetch | 6 |
| `apps/gatewayd/src/serve.rs` | Start/stop the refresher | 6 |
| `tests/integration/{jwks_server.py,test_policy.py,conftest.py}` | JWKS HTTPS fixture, token minting, policy E2E | 6, 7 |
| `README.md`, `examples/standalone/README.md` | Status rows and limits | 8 |

Build prerequisites for every `cargo` command in this plan:

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1   # macOS; on Linux install libssl-dev
export CMAKE=/path/to/cmake                                                # only if cmake is not on PATH
```

---

### Task 1: Policy binding rules and `jwks_url` parsing in `gateway-config`

**Files:**
- Modify: `crates/gateway-config/src/error.rs`, `crates/gateway-config/src/compile.rs`, `crates/gateway-config/src/lib.rs`
- Test: `crates/gateway-config/tests/compile.rs`

**Interfaces:**
- Consumes: existing `Policy`, `RateLimitKey`, `Route`, `Spec`, `normalise_sni` (private, `compile.rs`).
- Produces: `gateway_config::codes::CONFLICTING_POLICIES`; `pub struct JwksUrl { pub host: String, pub port: u16, pub path_and_query: String }` (derives `Debug, Clone, PartialEq, Eq`); `pub fn parse_jwks_url(raw: &str) -> Option<JwksUrl>`. Both re-exported from `gateway_config`. Compile now rejects two JWT policies on one route, a `jwt_subject` limit without a JWT policy on its route, and an unusable `jwks_url`.

- [ ] **Step 1: Write the failing tests** — append to `crates/gateway-config/tests/compile.rs`:

```diff
diff --git a/crates/gateway-config/tests/compile.rs b/crates/gateway-config/tests/compile.rs
index fb05577..8d9d496 100644
--- a/crates/gateway-config/tests/compile.rs
+++ b/crates/gateway-config/tests/compile.rs
@@ -339,3 +339,107 @@ fn backend_server_name_must_be_a_dns_name() {
         assert!(!err.problems[0].message.contains(name), "{name}");
     }
 }
+
+fn jwt_policy(id: &str) -> Value {
+    json!({
+        "id": id, "kind": "jwt", "algorithm": "RS256",
+        "issuer": "https://issuer.example.test", "audience": "orders",
+        "jwks_url": "https://issuer.example.test/.well-known/jwks.json",
+        "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 30
+    })
+}
+
+fn limit_policy(id: &str, key: &str) -> Value {
+    json!({ "id": id, "kind": "local_rate_limit", "rate_per_second": 10, "burst": 20, "key": key })
+}
+
+#[test]
+fn route_may_bind_one_jwt_policy_and_limits() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([jwt_policy("jwt"), limit_policy("by-sub", "jwt_subject")]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["by-sub", "jwt"]);
+    compile(&doc).unwrap();
+}
+
+#[test]
+fn route_binding_two_jwt_policies_is_rejected() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([jwt_policy("a"), jwt_policy("b")]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["a", "b"]);
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [(
+            codes::CONFLICTING_POLICIES,
+            "/spec/routes/0/policy_ids".to_string()
+        )]
+    );
+}
+
+#[test]
+fn jwt_subject_limit_needs_a_jwt_policy_on_the_route() {
+    let mut doc = common::minimal();
+    doc["spec"]["policies"] = json!([jwt_policy("jwt"), limit_policy("by-sub", "jwt_subject")]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["by-sub"]);
+    assert_eq!(
+        codes_and_pointers(compile(&doc).unwrap_err()),
+        [(
+            codes::MISSING_DEPENDENCY,
+            "/spec/routes/0/policy_ids/0".to_string()
+        )]
+    );
+}
+
+#[test]
+fn jwks_url_must_be_https_with_a_dns_host() {
+    for bad in [
+        "https://10.0.0.1/jwks",
+        "https://[::1]/jwks",
+        "https://user@issuer.example.test/jwks",
+        "https://issuer.example.test/jwks#frag",
+        "https://issuer.example.test:0/jwks",
+        "https://issuer.example.test:99999/jwks",
+        "https://*.example.test/jwks",
+        "https:///jwks",
+    ] {
+        let mut doc = common::minimal();
+        let mut policy = jwt_policy("jwt");
+        policy["jwks_url"] = json!(bad);
+        doc["spec"]["policies"] = json!([policy]);
+        let err = compile(&doc).unwrap_err();
+        assert_eq!(
+            codes_and_pointers(err.clone()),
+            [(
+                codes::INVALID_VALUE,
+                "/spec/policies/0/jwks_url".to_string()
+            )],
+            "{bad}"
+        );
+        assert!(!err.problems[0].message.contains(bad), "{bad}");
+    }
+}
+
+#[test]
+fn jwks_url_parts() {
+    use gateway_config::{JwksUrl, parse_jwks_url};
+    assert_eq!(
+        parse_jwks_url("https://Issuer.Example.Test/.well-known/jwks.json"),
+        Some(JwksUrl {
+            host: "issuer.example.test".into(),
+            port: 443,
+            path_and_query: "/.well-known/jwks.json".into()
+        })
+    );
+    assert_eq!(
+        parse_jwks_url("https://localhost:8443"),
+        Some(JwksUrl {
+            host: "localhost".into(),
+            port: 8443,
+            path_and_query: "/".into()
+        })
+    );
+    assert_eq!(
+        parse_jwks_url("https://idp.test?tenant=a").map(|u| u.path_and_query),
+        Some("/?tenant=a".into())
+    );
+    assert_eq!(parse_jwks_url("http://idp.test/jwks"), None);
+}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-config --test compile`
Expected: compile errors (`no variant or associated item named CONFLICTING_POLICIES`, `unresolved imports gateway_config::JwksUrl, parse_jwks_url`).

- [ ] **Step 3: Add the error code** (`crates/gateway-config/src/error.rs`):

```diff
diff --git a/crates/gateway-config/src/error.rs b/crates/gateway-config/src/error.rs
index 94f4494..cb62f1f 100644
--- a/crates/gateway-config/src/error.rs
+++ b/crates/gateway-config/src/error.rs
@@ -18,6 +18,7 @@ pub mod codes {
     pub const INVALID_HOSTNAME: &str = "INVALID_HOSTNAME";
     pub const INVALID_MATCH: &str = "INVALID_MATCH";
     pub const MISSING_DEPENDENCY: &str = "MISSING_DEPENDENCY";
+    pub const CONFLICTING_POLICIES: &str = "CONFLICTING_POLICIES";
 }
 
 /// One problem found in a configuration document.
```

- [ ] **Step 4: Add the rules and the URL parser** (`crates/gateway-config/src/compile.rs`):

```diff
diff --git a/crates/gateway-config/src/compile.rs b/crates/gateway-config/src/compile.rs
index 613a25b..abb239a 100644
--- a/crates/gateway-config/src/compile.rs
+++ b/crates/gateway-config/src/compile.rs
@@ -306,6 +306,21 @@ pub fn compile_config(
         });
     }
 
+    for (i, policy) in spec.policies.iter().enumerate() {
+        if let Policy::Jwt(jwt) = policy
+            && parse_jwks_url(&jwt.jwks_url).is_none()
+        {
+            problems.push(Problem::new(
+                codes::INVALID_VALUE,
+                format!("/spec/policies/{i}/jwks_url"),
+                "jwks_url must be an https URL with a DNS host name, an optional port, and no user info or fragment",
+            ));
+        }
+    }
+    for (i, r) in spec.routes.iter().enumerate() {
+        check_policy_binding(r, i, spec, &policy_ids, &mut problems);
+    }
+
     if !spec.plugins.is_empty() {
         if spec.plugin_root.is_none() {
             problems.push(Problem::new(
@@ -398,6 +413,88 @@ fn check_refs(
     }
 }
 
+/// A route evaluates its JWT policy before its rate limits, so it may bind at
+/// most one JWT policy, and a `jwt_subject` rate limit needs that JWT policy
+/// to produce the subject.
+fn check_policy_binding(
+    route: &Route,
+    index: usize,
+    spec: &Spec,
+    known: &HashMap<&str, usize>,
+    problems: &mut Vec<Problem>,
+) {
+    let pointer = format!("/spec/routes/{index}/policy_ids");
+    let bound: Vec<(usize, &Policy)> = route
+        .policy_ids
+        .iter()
+        .enumerate()
+        .filter_map(|(j, id)| known.get(id.as_str()).map(|&p| (j, &spec.policies[p])))
+        .collect();
+    let jwt_count = bound
+        .iter()
+        .filter(|(_, p)| matches!(p, Policy::Jwt(_)))
+        .count();
+    if jwt_count > 1 {
+        problems.push(Problem::new(
+            codes::CONFLICTING_POLICIES,
+            pointer.clone(),
+            "a route can bind at most one JWT policy",
+        ));
+    }
+    for (j, policy) in &bound {
+        if let Policy::LocalRateLimit(limit) = policy
+            && limit.key == RateLimitKey::JwtSubject
+            && jwt_count == 0
+        {
+            problems.push(Problem::new(
+                codes::MISSING_DEPENDENCY,
+                format!("{pointer}/{j}"),
+                "a jwt_subject rate limit needs a JWT policy on the same route",
+            ));
+        }
+    }
+}
+
+/// Where to fetch a JWKS document from: `https://host[:port]/path?query`.
+#[derive(Debug, Clone, PartialEq, Eq)]
+pub struct JwksUrl {
+    /// Lowercase DNS name, used for DNS resolution, SNI and verification.
+    pub host: String,
+    pub port: u16,
+    /// Origin-form request target, starting with `/`.
+    pub path_and_query: String,
+}
+
+/// Parses a `jwks_url`. Only `https` URLs with a DNS host name are accepted:
+/// no IP literal (certificate host checks are DNS-only), no user info and no
+/// fragment.
+pub fn parse_jwks_url(raw: &str) -> Option<JwksUrl> {
+    let rest = raw.strip_prefix("https://")?;
+    if rest.contains('#') || rest.chars().any(|c| c.is_whitespace() || c.is_control()) {
+        return None;
+    }
+    let split = rest.find(['/', '?']).unwrap_or(rest.len());
+    let (authority, target) = rest.split_at(split);
+    if authority.contains('@') {
+        return None;
+    }
+    let (host, port) = match authority.rsplit_once(':') {
+        Some((host, port)) => (host, port.parse::<u16>().ok().filter(|p| *p != 0)?),
+        None => (authority, 443),
+    };
+    let host = normalise_sni(host).ok()?;
+    let path_and_query = match target {
+        "" => "/".to_string(),
+        t if t.starts_with('?') => format!("/{t}"),
+        t => t.to_string(),
+    };
+    Some(JwksUrl {
+        host,
+        port,
+        path_and_query,
+    })
+}
+
 fn compile_match(m: &RouteMatch, pointer: &str, problems: &mut Vec<Problem>) -> CompiledMatch {
     let value = &m.path.value;
     if value
```

- [ ] **Step 5: Export them** (`crates/gateway-config/src/lib.rs`):

```diff
diff --git a/crates/gateway-config/src/lib.rs b/crates/gateway-config/src/lib.rs
index 7b3e24d..f6c0df9 100644
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -13,7 +13,8 @@ mod structure;
 
 pub use compile::{
     CompileContext, CompiledBackend, CompiledBackendRef, CompiledBackendTls, CompiledConfig,
-    CompiledEndpoint, CompiledListener, CompiledMatch, CompiledRoute, PathRule, compile_config,
+    CompiledEndpoint, CompiledListener, CompiledMatch, CompiledRoute, JwksUrl, PathRule,
+    compile_config, parse_jwks_url,
 };
 pub use error::{ConfigError, Problem, codes};
 pub use model::*;
```

- [ ] **Step 6: Run the tests**

Run: `cargo test -p gateway-config --locked && cargo clippy -p gateway-config --all-targets --locked -- -D warnings`
Expected: all pass (compile tests: 24, including `compiles_every_shipped_example`, which still compiles `gateway-jwt.json`); clippy clean.

- [ ] **Step 7: Commit**

```bash
git add crates/gateway-config
git commit -m "Validate JWT policy bindings and jwks_url at compile

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: `gateway-policy` crate and the token-bucket rate limiter

**Files:**
- Modify: `Cargo.toml` (workspace member and two workspace dependencies)
- Create: `crates/gateway-policy/Cargo.toml`, `crates/gateway-policy/src/lib.rs`, `crates/gateway-policy/src/rate_limit.rs`
- Test: `crates/gateway-policy/tests/token_bucket.rs`

**Interfaces:**
- Consumes: nothing from earlier tasks.
- Produces: `gateway_policy::{RateLimiter, Admission, MAX_TRACKED_KEYS}`. `RateLimiter::new(rate_per_second: u64, burst: u64)`, `RateLimiter::with_shards(rate_per_second: u64, burst: u64, max_per_shard: usize, shards: usize)`, `fn check(&self, key: &str, now: std::time::Instant) -> Admission`; `enum Admission { Allowed, Limited { retry_after_secs: u64 } }` (`Debug, Clone, Copy, PartialEq, Eq`). `RateLimiter: Send + Sync`.

- [ ] **Step 1: Add the crate to the workspace** — in the root `Cargo.toml`, add `"crates/gateway-policy",` to `members` after `"crates/gateway-config",`, and add to `[workspace.dependencies]` (keep alphabetical order):

```toml
base64 = "0.22"
gateway-policy = { path = "crates/gateway-policy" }
```

Create `crates/gateway-policy/Cargo.toml`:

```toml
[package]
name = "gateway-policy"
description = "Native JWT and local rate-limit policies for ZAAF Gracia"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
base64.workspace = true
gateway-config.workspace = true
openssl.workspace = true
serde_json.workspace = true
```

Create `crates/gateway-policy/src/lib.rs` (Tasks 3 and 4 extend it):

```rust
//! Native request policies for ZAAF Gracia: RS256 JWT validation against a
//! cached JWKS, and per-node token-bucket rate limits. No Pingora, network
//! or filesystem code lives here: callers pass in request facts, the current
//! time and fetched JWKS bytes, and get a typed decision back.

mod rate_limit;

pub use rate_limit::{Admission, MAX_TRACKED_KEYS, RateLimiter};
```

- [ ] **Step 2: Write the failing tests** — `crates/gateway-policy/tests/token_bucket.rs`:

```rust
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use gateway_policy::{Admission, RateLimiter};

fn allowed(limiter: &RateLimiter, key: &str, now: Instant, n: usize) -> usize {
    (0..n)
        .filter(|_| limiter.check(key, now) == Admission::Allowed)
        .count()
}

#[test]
fn burst_then_limited_with_retry_after() {
    let limiter = RateLimiter::new(2, 5);
    let t0 = Instant::now();
    assert_eq!(allowed(&limiter, "a", t0, 5), 5);
    assert_eq!(
        limiter.check("a", t0),
        Admission::Limited {
            retry_after_secs: 1
        }
    );
}

#[test]
fn refills_at_rate_and_never_above_burst() {
    let limiter = RateLimiter::new(2, 5);
    let t0 = Instant::now();
    assert_eq!(allowed(&limiter, "a", t0, 5), 5);
    // 1.5 s at 2 tokens/s refills 3 tokens.
    assert_eq!(
        allowed(&limiter, "a", t0 + Duration::from_millis(1500), 10),
        3
    );
    // An hour later the bucket holds burst tokens, not more.
    assert_eq!(
        allowed(&limiter, "a", t0 + Duration::from_secs(3600), 10),
        5
    );
}

#[test]
fn admitted_count_is_bounded_by_burst_plus_rate_times_elapsed() {
    let (rate, burst) = (3u64, 4u64);
    let limiter = RateLimiter::new(rate, burst);
    let t0 = Instant::now();
    let mut admitted = 0u64;
    // 10 requests every 100 ms for 5 s.
    for step in 0..=50u64 {
        let now = t0 + Duration::from_millis(step * 100);
        admitted += allowed(&limiter, "a", now, 10) as u64;
        let bound = burst + rate * step / 10;
        assert!(admitted <= bound, "step {step}: {admitted} > {bound}");
    }
    assert_eq!(admitted, burst + rate * 5);
}

#[test]
fn keys_have_independent_buckets() {
    let limiter = RateLimiter::new(1, 2);
    let t0 = Instant::now();
    assert_eq!(allowed(&limiter, "a", t0, 5), 2);
    assert_eq!(allowed(&limiter, "b", t0, 5), 2);
}

#[test]
fn retry_after_rounds_up_to_whole_seconds() {
    let limiter = RateLimiter::new(1, 1);
    let t0 = Instant::now();
    assert_eq!(limiter.check("a", t0), Admission::Allowed);
    assert_eq!(
        limiter.check("a", t0 + Duration::from_millis(100)),
        Admission::Limited {
            retry_after_secs: 1
        }
    );
    let slow = RateLimiter::new(1, 3);
    assert_eq!(allowed(&slow, "a", t0, 3), 3);
    assert_eq!(
        slow.check("a", t0),
        Admission::Limited {
            retry_after_secs: 1
        }
    );
}

#[test]
fn an_older_timestamp_adds_no_tokens() {
    let limiter = RateLimiter::new(10, 1);
    let t1 = Instant::now() + Duration::from_secs(10);
    assert_eq!(limiter.check("a", t1), Admission::Allowed);
    assert!(matches!(
        limiter.check("a", t1 - Duration::from_secs(5)),
        Admission::Limited { .. }
    ));
}

#[test]
fn concurrent_requests_never_exceed_burst() {
    let limiter = Arc::new(RateLimiter::new(1, 50));
    let now = Instant::now();
    let admitted = Arc::new(AtomicU64::new(0));
    let threads: Vec<_> = (0..8)
        .map(|_| {
            let limiter = Arc::clone(&limiter);
            let admitted = Arc::clone(&admitted);
            std::thread::spawn(move || {
                for _ in 0..200 {
                    if limiter.check("shared", now) == Admission::Allowed {
                        admitted.fetch_add(1, Ordering::Relaxed);
                    }
                }
            })
        })
        .collect();
    for t in threads {
        t.join().unwrap();
    }
    assert_eq!(admitted.load(Ordering::Relaxed), 50);
}

#[test]
fn full_table_evicts_only_refilled_buckets() {
    // One shard holding two keys.
    let limiter = RateLimiter::with_shards(1, 2, 2, 1);
    let t0 = Instant::now();
    assert_eq!(limiter.check("a", t0), Admission::Allowed); // a: 1 of 2 left
    assert_eq!(limiter.check("b", t0), Admission::Allowed); // b: 1 of 2 left
    // No bucket has refilled, so a new key cannot get one: limited, not let through.
    assert_eq!(
        limiter.check("c", t0),
        Admission::Limited {
            retry_after_secs: 2
        }
    );
    // After a and b refill they are evictable, and c gets a fresh bucket.
    let later = t0 + Duration::from_secs(5);
    assert_eq!(limiter.check("c", later), Admission::Allowed);
    // `a`'s partial state was evicted only once it was full, so it is fresh too.
    assert_eq!(allowed(&limiter, "a", later, 5), 2);
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-policy --test token_bucket` (no `--locked`: this first build adds the `gateway-policy` package entry to `Cargo.lock`)
Expected: compile error `file not found for module rate_limit`.

- [ ] **Step 4: Implement** — `crates/gateway-policy/src/rate_limit.rs`:

```rust
//! Per-node token buckets.
//!
//! Each key owns a bucket of capacity `burst` that refills at `rate` tokens
//! per second on the monotonic clock and starts full. A request costs one
//! token. State is bounded: when a shard is full, only buckets that have
//! refilled completely (indistinguishable from a fresh bucket) are evicted;
//! a key that cannot get a bucket is limited rather than let through.

use std::collections::HashMap;
use std::collections::hash_map::RandomState;
use std::hash::BuildHasher;
use std::sync::Mutex;
use std::time::Instant;

/// Upper bound on tracked keys per rate-limit policy.
pub const MAX_TRACKED_KEYS: usize = 100_000;
const SHARDS: usize = 16;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Admission {
    Allowed,
    /// Rejected; the client may retry after this many whole seconds (≥ 1).
    Limited {
        retry_after_secs: u64,
    },
}

#[derive(Debug, Clone, Copy)]
struct Bucket {
    tokens: f64,
    updated: Instant,
}

#[derive(Debug)]
pub struct RateLimiter {
    rate: f64,
    burst: f64,
    max_per_shard: usize,
    hasher: RandomState,
    shards: Vec<Mutex<HashMap<String, Bucket>>>,
}

impl RateLimiter {
    /// `rate_per_second` and `burst` are ≥ 1 (the schema enforces it).
    pub fn new(rate_per_second: u64, burst: u64) -> Self {
        Self::with_shards(rate_per_second, burst, MAX_TRACKED_KEYS / SHARDS, SHARDS)
    }

    /// Explicit sharding, for tests that need a small, predictable bound.
    pub fn with_shards(
        rate_per_second: u64,
        burst: u64,
        max_per_shard: usize,
        shards: usize,
    ) -> Self {
        Self {
            rate: rate_per_second.max(1) as f64,
            burst: burst.max(1) as f64,
            max_per_shard: max_per_shard.max(1),
            hasher: RandomState::new(),
            shards: (0..shards.max(1))
                .map(|_| Mutex::new(HashMap::new()))
                .collect(),
        }
    }

    /// Takes one token from `key`'s bucket at time `now`.
    pub fn check(&self, key: &str, now: Instant) -> Admission {
        let shard = (self.hasher.hash_one(key) as usize) % self.shards.len();
        let mut buckets = self.shards[shard].lock().unwrap_or_else(|e| e.into_inner());
        if let Some(bucket) = buckets.get_mut(key) {
            self.refill(bucket, now);
            return self.take(bucket);
        }
        if buckets.len() >= self.max_per_shard {
            buckets.retain(|_, b| {
                let mut b = *b;
                self.refill(&mut b, now);
                b.tokens < self.burst
            });
            if buckets.len() >= self.max_per_shard {
                return Admission::Limited {
                    retry_after_secs: self.seconds_for(self.burst),
                };
            }
        }
        let mut bucket = Bucket {
            tokens: self.burst,
            updated: now,
        };
        let admission = self.take(&mut bucket);
        buckets.insert(key.to_string(), bucket);
        admission
    }

    fn refill(&self, bucket: &mut Bucket, now: Instant) {
        // Callers read the clock before taking the lock, so `now` can be a
        // little older than the last update: that adds nothing.
        let elapsed = now.saturating_duration_since(bucket.updated).as_secs_f64();
        bucket.tokens = (bucket.tokens + elapsed * self.rate).min(self.burst);
        if now > bucket.updated {
            bucket.updated = now;
        }
    }

    fn take(&self, bucket: &mut Bucket) -> Admission {
        if bucket.tokens >= 1.0 {
            bucket.tokens -= 1.0;
            Admission::Allowed
        } else {
            Admission::Limited {
                retry_after_secs: self.seconds_for(1.0 - bucket.tokens),
            }
        }
    }

    /// Whole seconds (≥ 1) until `tokens` more tokens have refilled.
    fn seconds_for(&self, tokens: f64) -> u64 {
        ((tokens / self.rate).ceil() as u64).max(1)
    }
}
```

- [ ] **Step 5: Run the tests and check the lockfile**

Run: `cargo test -p gateway-policy --locked && cargo clippy -p gateway-policy --all-targets --locked -- -D warnings && git diff Cargo.lock`
Expected: 8 passed; clippy clean; the `Cargo.lock` diff is only a new `[[package]] name = "gateway-policy"` entry listing `base64`, `gateway-config`, `openssl`, `serde_json` (no version changes, no new crates).

- [ ] **Step 6: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-policy
git commit -m "Add gateway-policy crate with a per-node token bucket

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: JWKS parsing and freshness cache

**Files:**
- Create: `crates/gateway-policy/src/jwks.rs`, `crates/gateway-policy/tests/common/mod.rs`
- Modify: `crates/gateway-policy/src/lib.rs`
- Test: `crates/gateway-policy/tests/jwks.rs`

**Interfaces:**
- Consumes: the crate from Task 2.
- Produces: `KeySet::parse(&[u8]) -> Result<KeySet, JwksError>`, `KeySet::get(&self, kid: &str) -> Option<&openssl::pkey::PKey<Public>>`, `len`, `is_empty`; `enum JwksError { TooLarge, NotJwks, NoUsableKeys }`; `JwksCache::new(refresh_seconds: u64, max_stale_seconds: u64)`, `keys(&self, now: Instant) -> Option<Arc<KeySet>>`, `store(&self, KeySet, now: Instant)`, `refresh_due(&self, now: Instant) -> bool`, `request_early_refresh(&self, now: Instant) -> bool`, `clear_early_request(&self)`; constants `MAX_JWKS_BYTES = 262144`, `MAX_JWKS_ENTRIES = 64`, `EARLY_REFRESH_INTERVAL = 10 s`. Test helpers in `tests/common/mod.rs`: `b64`, `rsa_key(bits)`, `jwk(&key, kid)`, `jwks(&[Value]) -> Vec<u8>`, `sign(&header, &claims, &key) -> String` (used by Task 4 tests too).

- [ ] **Step 1: Write the test helpers** — `crates/gateway-policy/tests/common/mod.rs`:

```rust
//! Test keys and tokens, generated at test time.
#![allow(dead_code)]

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use openssl::hash::MessageDigest;
use openssl::pkey::{PKey, Private};
use openssl::rsa::Rsa;
use openssl::sign::Signer;
use serde_json::{Value, json};

pub fn b64(bytes: &[u8]) -> String {
    URL_SAFE_NO_PAD.encode(bytes)
}

pub fn rsa_key(bits: u32) -> PKey<Private> {
    PKey::from_rsa(Rsa::generate(bits).unwrap()).unwrap()
}

/// The public JWK of `key` with the given `kid`.
pub fn jwk(key: &PKey<Private>, kid: &str) -> Value {
    let rsa = key.rsa().unwrap();
    json!({
        "kty": "RSA", "use": "sig", "alg": "RS256", "kid": kid,
        "n": b64(&rsa.n().to_vec()), "e": b64(&rsa.e().to_vec())
    })
}

pub fn jwks(keys: &[Value]) -> Vec<u8> {
    serde_json::to_vec(&json!({ "keys": keys })).unwrap()
}

/// `header.payload.signature` signed with RS256 by `key`.
pub fn sign(header: &Value, claims: &Value, key: &PKey<Private>) -> String {
    let input = format!(
        "{}.{}",
        b64(&serde_json::to_vec(header).unwrap()),
        b64(&serde_json::to_vec(claims).unwrap())
    );
    let mut signer = Signer::new(MessageDigest::sha256(), key).unwrap();
    signer.update(input.as_bytes()).unwrap();
    format!("{input}.{}", b64(&signer.sign_to_vec().unwrap()))
}
```

- [ ] **Step 2: Write the failing tests** — `crates/gateway-policy/tests/jwks.rs`:

```rust
mod common;

use std::time::{Duration, Instant};

use gateway_policy::{EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES};
use serde_json::json;

#[test]
fn keeps_rsa_signing_keys_by_kid() {
    let a = common::rsa_key(2048);
    let set = KeySet::parse(&common::jwks(&[common::jwk(&a, "a")])).unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("a").unwrap().public_eq(&a));
    assert!(set.get("b").is_none());
}

#[test]
fn ignores_keys_that_are_not_rs256_signing_keys() {
    let a = common::rsa_key(2048);
    let good = common::jwk(&a, "good");
    let mut enc = common::jwk(&a, "enc");
    enc["use"] = json!("enc");
    let mut es = common::jwk(&a, "es");
    es["alg"] = json!("ES256");
    let mut ops = common::jwk(&a, "ops");
    ops["key_ops"] = json!(["encrypt"]);
    let mut no_kid = common::jwk(&a, "x");
    no_kid.as_object_mut().unwrap().remove("kid");
    let ec = json!({ "kty": "EC", "kid": "ec", "crv": "P-256", "x": "AA", "y": "AA" });
    let mut even_e = common::jwk(&a, "even");
    even_e["e"] = json!(common::b64(&[1, 0, 0]));
    let set = KeySet::parse(&common::jwks(&[good, enc, es, ops, no_kid, ec, even_e])).unwrap();
    assert_eq!(set.len(), 1);
    assert!(set.get("good").is_some());
}

#[test]
fn rejects_small_rsa_keys() {
    let small = common::rsa_key(1024);
    assert_eq!(
        KeySet::parse(&common::jwks(&[common::jwk(&small, "small")])).unwrap_err(),
        JwksError::NoUsableKeys
    );
}

#[test]
fn duplicate_kid_is_dropped_as_ambiguous() {
    let a = common::rsa_key(2048);
    let b = common::rsa_key(2048);
    let c = common::rsa_key(2048);
    let set = KeySet::parse(&common::jwks(&[
        common::jwk(&a, "dup"),
        common::jwk(&b, "dup"),
        common::jwk(&c, "c"),
    ]))
    .unwrap();
    assert!(set.get("dup").is_none());
    assert!(set.get("c").is_some());
}

#[test]
fn rejects_documents_that_are_not_usable_jwks() {
    assert_eq!(KeySet::parse(b"not json").unwrap_err(), JwksError::NotJwks);
    assert_eq!(
        KeySet::parse(b"{\"keys\":{}}").unwrap_err(),
        JwksError::NotJwks
    );
    assert_eq!(
        KeySet::parse(b"{\"keys\":[]}").unwrap_err(),
        JwksError::NoUsableKeys
    );
    let padded = vec![b' '; MAX_JWKS_BYTES + 1];
    assert_eq!(KeySet::parse(&padded).unwrap_err(), JwksError::TooLarge);
    let many: Vec<_> = (0..65)
        .map(|i| json!({ "kty": "oct", "kid": i.to_string() }))
        .collect();
    assert_eq!(
        KeySet::parse(&common::jwks(&many)).unwrap_err(),
        JwksError::TooLarge
    );
}

fn one_key_set() -> KeySet {
    KeySet::parse(&common::jwks(&[common::jwk(&common::rsa_key(2048), "k")])).unwrap()
}

#[test]
fn cache_fails_closed_until_the_first_fetch() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    assert!(cache.keys(t0).is_none());
    assert!(cache.refresh_due(t0));
}

#[test]
fn cache_serves_keys_until_max_stale_then_fails_closed() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(cache.keys(t0 + Duration::from_secs(900)).is_some());
    assert!(cache.keys(t0 + Duration::from_secs(901)).is_none());
}

#[test]
fn refresh_is_due_after_the_refresh_interval() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(!cache.refresh_due(t0 + Duration::from_secs(299)));
    assert!(cache.refresh_due(t0 + Duration::from_secs(300)));
}

#[test]
fn early_refresh_is_rate_limited() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    cache.store(one_key_set(), t0);
    assert!(cache.request_early_refresh(t0));
    assert!(cache.refresh_due(t0));
    assert!(!cache.request_early_refresh(t0 + Duration::from_secs(1)));
    cache.clear_early_request();
    assert!(!cache.refresh_due(t0 + Duration::from_secs(1)));
    assert!(cache.request_early_refresh(t0 + EARLY_REFRESH_INTERVAL));
}

#[test]
fn a_successful_store_clears_a_pending_early_refresh() {
    let cache = JwksCache::new(300, 900);
    let t0 = Instant::now();
    assert!(cache.request_early_refresh(t0));
    cache.store(one_key_set(), t0);
    assert!(!cache.refresh_due(t0));
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-policy --test jwks`
Expected: compile error `unresolved imports gateway_policy::EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES`.

- [ ] **Step 4: Implement** — `crates/gateway-policy/src/jwks.rs`:

```rust
//! JWKS documents and their freshness.
//!
//! Only RSA signing keys with a `kid` are kept; other keys are ignored, and a
//! `kid` that appears twice is dropped because it would be ambiguous. Keys
//! come only from the configured `jwks_url`, never from a token.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use openssl::bn::BigNum;
use openssl::pkey::{PKey, Public};
use openssl::rsa::Rsa;
use serde_json::Value;

/// Largest JWKS body accepted from the network.
pub const MAX_JWKS_BYTES: usize = 256 * 1024;
/// Most `keys` entries a document may have.
pub const MAX_JWKS_ENTRIES: usize = 64;
const MIN_RSA_BITS: u32 = 2048;
const MAX_RSA_BITS: u32 = 8192;
const MAX_KID_BYTES: usize = 256;
/// Smallest gap between two refreshes triggered by an unknown `kid`.
pub const EARLY_REFRESH_INTERVAL: Duration = Duration::from_secs(10);

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JwksError {
    TooLarge,
    NotJwks,
    NoUsableKeys,
}

/// Verified-usable RSA public keys by `kid`.
#[derive(Clone)]
pub struct KeySet {
    keys: HashMap<String, PKey<Public>>,
}

impl std::fmt::Debug for KeySet {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KeySet")
            .field("keys", &self.keys.len())
            .finish()
    }
}

impl KeySet {
    pub fn parse(bytes: &[u8]) -> Result<Self, JwksError> {
        if bytes.len() > MAX_JWKS_BYTES {
            return Err(JwksError::TooLarge);
        }
        let document: Value = serde_json::from_slice(bytes).map_err(|_| JwksError::NotJwks)?;
        let entries = document
            .get("keys")
            .and_then(Value::as_array)
            .ok_or(JwksError::NotJwks)?;
        if entries.len() > MAX_JWKS_ENTRIES {
            return Err(JwksError::TooLarge);
        }
        let mut keys = HashMap::new();
        let mut duplicated = HashSet::new();
        for entry in entries {
            let Some((kid, key)) = rsa_signing_key(entry) else {
                continue;
            };
            if keys.insert(kid.clone(), key).is_some() {
                duplicated.insert(kid);
            }
        }
        for kid in &duplicated {
            keys.remove(kid);
        }
        if keys.is_empty() {
            return Err(JwksError::NoUsableKeys);
        }
        Ok(Self { keys })
    }

    pub fn get(&self, kid: &str) -> Option<&PKey<Public>> {
        self.keys.get(kid)
    }

    pub fn len(&self) -> usize {
        self.keys.len()
    }

    pub fn is_empty(&self) -> bool {
        self.keys.is_empty()
    }
}

fn rsa_signing_key(entry: &Value) -> Option<(String, PKey<Public>)> {
    let text = |name: &str| entry.get(name).and_then(Value::as_str);
    if text("kty")? != "RSA" {
        return None;
    }
    if entry.get("use").is_some() && text("use") != Some("sig") {
        return None;
    }
    if entry.get("alg").is_some() && text("alg") != Some("RS256") {
        return None;
    }
    if let Some(ops) = entry.get("key_ops") {
        let ops = ops.as_array()?;
        if !ops.iter().any(|op| op.as_str() == Some("verify")) {
            return None;
        }
    }
    let kid = text("kid")?;
    if kid.is_empty() || kid.len() > MAX_KID_BYTES {
        return None;
    }
    let n = BigNum::from_slice(&URL_SAFE_NO_PAD.decode(text("n")?).ok()?).ok()?;
    let e = URL_SAFE_NO_PAD.decode(text("e")?).ok()?;
    // A public exponent is small and odd (65537 in practice).
    if e.is_empty() || e.len() > 8 || e.last()? & 1 == 0 {
        return None;
    }
    let e = BigNum::from_slice(&e).ok()?;
    if !(MIN_RSA_BITS..=MAX_RSA_BITS).contains(&(n.num_bits() as u32)) {
        return None;
    }
    let rsa = Rsa::from_public_components(n, e).ok()?;
    Some((kid.to_string(), PKey::from_rsa(rsa).ok()?))
}

/// The last good key set of one JWT policy and when it was fetched, on the
/// monotonic clock. Never fetches anything itself.
#[derive(Debug)]
pub struct JwksCache {
    refresh: Duration,
    max_stale: Duration,
    state: Mutex<CacheState>,
}

#[derive(Debug, Default)]
struct CacheState {
    current: Option<(Arc<KeySet>, Instant)>,
    early_requested: bool,
    last_early: Option<Instant>,
}

impl JwksCache {
    pub fn new(refresh_seconds: u64, max_stale_seconds: u64) -> Self {
        Self {
            refresh: Duration::from_secs(refresh_seconds),
            max_stale: Duration::from_secs(max_stale_seconds),
            state: Mutex::new(CacheState::default()),
        }
    }

    fn state(&self) -> std::sync::MutexGuard<'_, CacheState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The keys to validate with at `now`, or `None` (fail closed) when no
    /// fetch has succeeded yet or the last success is older than
    /// `max_stale_seconds`.
    pub fn keys(&self, now: Instant) -> Option<Arc<KeySet>> {
        let state = self.state();
        let (keys, fetched) = state.current.as_ref()?;
        (now.saturating_duration_since(*fetched) <= self.max_stale).then(|| Arc::clone(keys))
    }

    /// Records a successful fetch.
    pub fn store(&self, keys: KeySet, now: Instant) {
        let mut state = self.state();
        state.current = Some((Arc::new(keys), now));
        state.early_requested = false;
    }

    /// True when the refresher should fetch at `now`: nothing fetched yet,
    /// the refresh interval has passed, or an early refresh was requested.
    /// After a failed fetch the caller retries on its own schedule.
    pub fn refresh_due(&self, now: Instant) -> bool {
        let state = self.state();
        state.early_requested
            || state
                .current
                .as_ref()
                .is_none_or(|(_, fetched)| now.saturating_duration_since(*fetched) >= self.refresh)
    }

    /// Asks for one early refresh because a token named an unknown `kid`.
    /// Rate-limited to one per `EARLY_REFRESH_INTERVAL`; returns whether
    /// this call requested it.
    pub fn request_early_refresh(&self, now: Instant) -> bool {
        let mut state = self.state();
        if state
            .last_early
            .is_some_and(|last| now.saturating_duration_since(last) < EARLY_REFRESH_INTERVAL)
        {
            return false;
        }
        state.last_early = Some(now);
        state.early_requested = true;
        true
    }

    /// Clears an early-refresh request after a fetch attempt, successful or not.
    pub fn clear_early_request(&self) {
        self.state().early_requested = false;
    }
}
```

Replace the module list and exports in `crates/gateway-policy/src/lib.rs` with:

```rust
mod jwks;
mod rate_limit;

pub use jwks::{
    EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES, MAX_JWKS_ENTRIES,
};
pub use rate_limit::{Admission, MAX_TRACKED_KEYS, RateLimiter};
```

- [ ] **Step 5: Run the tests**

Run: `cargo test -p gateway-policy --locked && cargo clippy -p gateway-policy --all-targets --locked -- -D warnings`
Expected: jwks 10 passed, token_bucket 8 passed; clippy clean.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-policy
git commit -m "Parse JWKS documents and track their freshness

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: RS256 JWT validation and `PolicySet` evaluation

**Files:**
- Create: `crates/gateway-policy/src/jwt.rs`, `crates/gateway-policy/src/decision.rs`, `crates/gateway-policy/src/policy_set.rs`
- Modify: `crates/gateway-policy/src/lib.rs`
- Test: `crates/gateway-policy/tests/jwt.rs`, `crates/gateway-policy/tests/policy_set.rs`

**Interfaces:**
- Consumes: `KeySet`, `JwksCache` (Task 3); `RateLimiter`, `Admission` (Task 2); `gateway_config::{Policy, RateLimitKey, JwksUrl, parse_jwks_url}` (Task 1).
- Produces:
  - `jwt`: `pub struct JwtRules { pub issuer: String, pub audience: String, pub clock_skew: Duration }`; `pub fn validate(token: &str, rules: &JwtRules, keys: &KeySet, now: SystemTime) -> Result<Claims, JwtError>`; `pub struct Claims { pub subject: String }`; `pub enum JwtError { Malformed, UnsupportedAlgorithm, UnsupportedType, CriticalHeader, MissingKeyId, UnknownKeyId, BadSignature, WrongIssuer, WrongAudience, MissingExpiry, Expired, NotYetValid, IssuedInFuture, MissingSubject }`; `pub fn bearer_token<'a>(values: &[&'a str]) -> Option<&'a str>`; `MAX_TOKEN_BYTES = 8192`.
  - `decision`: `pub enum Rejection { MissingToken, InvalidToken, KeysUnavailable, RateLimited { retry_after_secs: u64 } }` with `status(self) -> u16`, `code(self) -> &'static str`, `headers(self) -> Vec<(&'static str, String)>`; `pub struct Identity { pub policy_id: String, pub subject: String }`.
  - `policy_set`: `PolicySet::new(policies: &[Policy]) -> PolicySet` (the prepare step, no I/O), `jwks_sources(&self) -> Vec<JwksSource>`, `fingerprint(&self, id: &str) -> Option<u64>`, `evaluate(&self, policy_ids: &[String], request: RequestFacts<'_>, now: Now) -> Result<Option<Identity>, Rejection>`; `pub struct JwksSource { pub policy_id: String, pub url: JwksUrl, pub refresh: Duration, pub cache: Arc<JwksCache> }` (`Clone`); `pub struct RequestFacts<'a> { pub authorization: &'a [&'a str], pub client_ip: Option<IpAddr> }`; `pub struct Now { pub monotonic: Instant, pub wall: SystemTime }` with `Now::current()`; `pub fn policy_fingerprint(policy: &Policy) -> u64`.

- [ ] **Step 1: Write the failing JWT tests** — `crates/gateway-policy/tests/jwt.rs`:

```rust
mod common;

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use gateway_policy::{JwtError, JwtRules, KeySet, MAX_TOKEN_BYTES, bearer_token, validate};
use openssl::hash::MessageDigest;
use openssl::pkey::{PKey, Private};
use openssl::sign::Signer;
use serde_json::{Value, json};

const NOW: u64 = 1_800_000_000;

struct Fixture {
    key: PKey<Private>,
    keys: KeySet,
    rules: JwtRules,
}

fn fixture() -> Fixture {
    let key = common::rsa_key(2048);
    let keys = KeySet::parse(&common::jwks(&[common::jwk(&key, "k1")])).unwrap();
    let rules = JwtRules {
        issuer: "https://issuer.example.test".into(),
        audience: "orders".into(),
        clock_skew: Duration::from_secs(30),
    };
    Fixture { key, keys, rules }
}

fn header() -> Value {
    json!({ "alg": "RS256", "typ": "JWT", "kid": "k1" })
}

fn claims() -> Value {
    json!({
        "iss": "https://issuer.example.test", "aud": "orders", "sub": "user-1",
        "exp": NOW + 300, "iat": NOW - 10
    })
}

fn at(seconds: u64) -> SystemTime {
    UNIX_EPOCH + Duration::from_secs(seconds)
}

fn check(f: &Fixture, token: &str) -> Result<String, JwtError> {
    validate(token, &f.rules, &f.keys, at(NOW)).map(|c| c.subject)
}

#[test]
fn accepts_a_valid_token() {
    let f = fixture();
    assert_eq!(
        check(&f, &common::sign(&header(), &claims(), &f.key)),
        Ok("user-1".into())
    );
}

#[test]
fn accepts_access_token_type_and_audience_lists() {
    let f = fixture();
    let mut h = header();
    h["typ"] = json!("at+jwt");
    let mut c = claims();
    c["aud"] = json!(["billing", "orders"]);
    assert!(check(&f, &common::sign(&h, &c, &f.key)).is_ok());
    h.as_object_mut().unwrap().remove("typ");
    assert!(check(&f, &common::sign(&h, &c, &f.key)).is_ok());
}

#[test]
fn rejects_alg_none() {
    let f = fixture();
    let h = json!({ "alg": "none", "kid": "k1" });
    let token = format!(
        "{}.{}.",
        common::b64(&serde_json::to_vec(&h).unwrap()),
        common::b64(&serde_json::to_vec(&claims()).unwrap())
    );
    assert_eq!(check(&f, &token), Err(JwtError::UnsupportedAlgorithm));
    let with_sig = format!("{token}AAAA");
    assert_eq!(check(&f, &with_sig), Err(JwtError::UnsupportedAlgorithm));
}

#[test]
fn rejects_hs256_signed_with_the_public_key() {
    // Key confusion: HMAC keyed with the RSA public key's PEM.
    let f = fixture();
    let h = json!({ "alg": "HS256", "kid": "k1" });
    let input = format!(
        "{}.{}",
        common::b64(&serde_json::to_vec(&h).unwrap()),
        common::b64(&serde_json::to_vec(&claims()).unwrap())
    );
    let secret = PKey::hmac(&f.key.public_key_to_pem().unwrap()).unwrap();
    let mut signer = Signer::new(MessageDigest::sha256(), &secret).unwrap();
    signer.update(input.as_bytes()).unwrap();
    let token = format!("{input}.{}", common::b64(&signer.sign_to_vec().unwrap()));
    assert_eq!(check(&f, &token), Err(JwtError::UnsupportedAlgorithm));
}

#[test]
fn rejects_a_forged_signature() {
    let f = fixture();
    let attacker = common::rsa_key(2048);
    assert_eq!(
        check(&f, &common::sign(&header(), &claims(), &attacker)),
        Err(JwtError::BadSignature)
    );
    // Claims changed after signing.
    let token = common::sign(&header(), &claims(), &f.key);
    let mut parts: Vec<String> = token.split('.').map(str::to_string).collect();
    let mut c = claims();
    c["sub"] = json!("admin");
    parts[1] = common::b64(&serde_json::to_vec(&c).unwrap());
    assert_eq!(check(&f, &parts.join(".")), Err(JwtError::BadSignature));
}

#[test]
fn rejects_unknown_or_missing_kid() {
    let f = fixture();
    let mut h = header();
    h["kid"] = json!("k2");
    assert_eq!(
        check(&f, &common::sign(&h, &claims(), &f.key)),
        Err(JwtError::UnknownKeyId)
    );
    h.as_object_mut().unwrap().remove("kid");
    assert_eq!(
        check(&f, &common::sign(&h, &claims(), &f.key)),
        Err(JwtError::MissingKeyId)
    );
}

#[test]
fn rejects_other_token_types_and_crit() {
    let f = fixture();
    for typ in ["refresh+jwt", "JOSE", "id_token"] {
        let mut h = header();
        h["typ"] = json!(typ);
        assert_eq!(
            check(&f, &common::sign(&h, &claims(), &f.key)),
            Err(JwtError::UnsupportedType),
            "{typ}"
        );
    }
    let mut h = header();
    h["crit"] = json!(["exp"]);
    assert_eq!(
        check(&f, &common::sign(&h, &claims(), &f.key)),
        Err(JwtError::CriticalHeader)
    );
}

#[test]
fn issuer_and_audience_come_from_the_policy() {
    let f = fixture();
    let mut c = claims();
    c["iss"] = json!("https://evil.example.test");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongIssuer)
    );
    let mut c = claims();
    c["aud"] = json!("billing");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongAudience)
    );
    let mut c = claims();
    c.as_object_mut().unwrap().remove("aud");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::WrongAudience)
    );
}

#[test]
fn expiry_boundary_honours_clock_skew() {
    let f = fixture();
    let mut c = claims();
    c["exp"] = json!(NOW - 30);
    let token = common::sign(&header(), &c, &f.key);
    assert_eq!(
        validate(&token, &f.rules, &f.keys, at(NOW)),
        Err(JwtError::Expired)
    );
    assert!(validate(&token, &f.rules, &f.keys, at(NOW - 1)).is_ok());
    c.as_object_mut().unwrap().remove("exp");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::MissingExpiry)
    );
}

#[test]
fn not_before_and_issued_at_honour_clock_skew() {
    let f = fixture();
    let mut c = claims();
    c["nbf"] = json!(NOW + 30);
    let token = common::sign(&header(), &c, &f.key);
    assert!(validate(&token, &f.rules, &f.keys, at(NOW)).is_ok());
    assert_eq!(
        validate(&token, &f.rules, &f.keys, at(NOW - 1)),
        Err(JwtError::NotYetValid)
    );
    let mut c = claims();
    c["iat"] = json!(NOW + 31);
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::IssuedInFuture)
    );
    let mut c = claims();
    c["exp"] = json!("tomorrow");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::Malformed)
    );
}

#[test]
fn requires_a_subject() {
    let f = fixture();
    let mut c = claims();
    c.as_object_mut().unwrap().remove("sub");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::MissingSubject)
    );
    c["sub"] = json!("");
    assert_eq!(
        check(&f, &common::sign(&header(), &c, &f.key)),
        Err(JwtError::MissingSubject)
    );
}

#[test]
fn rejects_malformed_tokens() {
    let f = fixture();
    let good = common::sign(&header(), &claims(), &f.key);
    for bad in [
        "".to_string(),
        "a.b".to_string(),
        format!("{good}.extra"),
        good.replacen('.', "=.", 1),
        "!!!.e30.AAAA".to_string(),
        "e30.e30.AAAA".to_string(),
        "a".repeat(MAX_TOKEN_BYTES + 1),
    ] {
        assert!(check(&f, &bad).is_err(), "{bad}");
    }
}

#[test]
fn bearer_token_needs_exactly_one_bearer_header() {
    assert_eq!(bearer_token(&["Bearer abc.def.ghi"]), Some("abc.def.ghi"));
    assert_eq!(bearer_token(&["bearer  abc"]), Some("abc"));
    assert_eq!(bearer_token(&[]), None);
    assert_eq!(bearer_token(&["Bearer a", "Bearer b"]), None);
    assert_eq!(bearer_token(&["Basic dXNlcg=="]), None);
    assert_eq!(bearer_token(&["Bearer"]), None);
    assert_eq!(bearer_token(&["Bearer "]), None);
    assert_eq!(bearer_token(&["Bearer a b"]), None);
    let long = format!("Bearer {}", "a".repeat(MAX_TOKEN_BYTES + 1));
    assert_eq!(bearer_token(&[long.as_str()]), None);
}
```

- [ ] **Step 2: Write the failing evaluation tests** — `crates/gateway-policy/tests/policy_set.rs`:

```rust
mod common;

use std::net::IpAddr;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{JwtAlgorithm, JwtPolicy, LocalRateLimit, Policy, RateLimitKey};
use gateway_policy::{KeySet, Now, PolicySet, Rejection, RequestFacts};
use openssl::pkey::{PKey, Private};
use serde_json::json;

const NOW: u64 = 1_800_000_000;

fn jwt_policy() -> Policy {
    Policy::Jwt(JwtPolicy {
        id: "jwt".into(),
        algorithm: JwtAlgorithm::RS256,
        issuer: "https://issuer.example.test".into(),
        audience: "orders".into(),
        jwks_url: "https://issuer.example.test/jwks".into(),
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
    })
}

fn limit(id: &str, key: RateLimitKey, burst: u64) -> Policy {
    Policy::LocalRateLimit(LocalRateLimit {
        id: id.into(),
        rate_per_second: 1,
        burst,
        key,
    })
}

fn token(key: &PKey<Private>, sub: &str) -> String {
    let header = json!({ "alg": "RS256", "kid": "k1" });
    let claims = json!({
        "iss": "https://issuer.example.test", "aud": "orders", "sub": sub, "exp": NOW + 300
    });
    format!("Bearer {}", common::sign(&header, &claims, key))
}

fn now(t0: Instant) -> Now {
    Now {
        monotonic: t0,
        wall: UNIX_EPOCH + Duration::from_secs(NOW),
    }
}

fn ip() -> Option<IpAddr> {
    Some("10.0.0.7".parse().unwrap())
}

fn eval(set: &PolicySet, ids: &[&str], auth: &[&str], t: Now) -> Result<Option<String>, Rejection> {
    let ids: Vec<String> = ids.iter().map(|s| s.to_string()).collect();
    set.evaluate(
        &ids,
        RequestFacts {
            authorization: auth,
            client_ip: ip(),
        },
        t,
    )
    .map(|identity| identity.map(|i| i.subject))
}

fn set_with_keys(policies: &[Policy], key: &PKey<Private>, t0: Instant) -> PolicySet {
    let set = PolicySet::new(policies);
    for source in set.jwks_sources() {
        let keys = KeySet::parse(&common::jwks(&[common::jwk(key, "k1")])).unwrap();
        source.cache.store(keys, t0);
    }
    set
}

#[test]
fn missing_token_and_unfetched_keys_fail_closed() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = PolicySet::new(&[jwt_policy()]);
    assert_eq!(
        eval(&set, &["jwt"], &[], now(t0)),
        Err(Rejection::MissingToken)
    );
    let auth = token(&key, "user-1");
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], now(t0)),
        Err(Rejection::KeysUnavailable)
    );
}

#[test]
fn valid_token_yields_the_subject() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(&[jwt_policy()], &key, t0);
    let auth = token(&key, "user-1");
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], now(t0)),
        Ok(Some("user-1".into()))
    );
    assert_eq!(
        eval(&set, &["jwt"], &["Bearer x.y.z"], now(t0)),
        Err(Rejection::InvalidToken)
    );
}

#[test]
fn keys_older_than_max_stale_fail_closed() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(&[jwt_policy()], &key, t0);
    let auth = token(&key, "user-1");
    let late = Now {
        monotonic: t0 + Duration::from_secs(901),
        ..now(t0)
    };
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], late),
        Err(Rejection::KeysUnavailable)
    );
}

#[test]
fn unknown_kid_requests_one_early_refresh() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(&[jwt_policy()], &key, t0);
    let header = json!({ "alg": "RS256", "kid": "rotated" });
    let claims = json!({ "iss": "https://issuer.example.test", "aud": "orders", "sub": "u", "exp": NOW + 300 });
    let auth = format!("Bearer {}", common::sign(&header, &claims, &key));
    let cache = set.jwks_sources()[0].cache.clone();
    assert!(!cache.refresh_due(t0));
    assert_eq!(
        eval(&set, &["jwt"], &[auth.as_str()], now(t0)),
        Err(Rejection::InvalidToken)
    );
    assert!(cache.refresh_due(t0));
}

#[test]
fn client_ip_limit_returns_429_with_retry_after() {
    let t0 = Instant::now();
    let set = PolicySet::new(&[limit("ip", RateLimitKey::ClientIp, 2)]);
    assert_eq!(eval(&set, &["ip"], &[], now(t0)), Ok(None));
    assert_eq!(eval(&set, &["ip"], &[], now(t0)), Ok(None));
    assert_eq!(
        eval(&set, &["ip"], &[], now(t0)),
        Err(Rejection::RateLimited {
            retry_after_secs: 1
        })
    );
}

#[test]
fn jwt_runs_before_rate_limits_whatever_the_listed_order() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(
        &[jwt_policy(), limit("ip", RateLimitKey::ClientIp, 1)],
        &key,
        t0,
    );
    // Refused tokens never reach (or spend) the rate limit.
    for _ in 0..3 {
        assert_eq!(
            eval(&set, &["ip", "jwt"], &[], now(t0)),
            Err(Rejection::MissingToken)
        );
    }
    let auth = token(&key, "user-1");
    assert_eq!(
        eval(&set, &["ip", "jwt"], &[auth.as_str()], now(t0)),
        Ok(Some("user-1".into()))
    );
    assert!(matches!(
        eval(&set, &["ip", "jwt"], &[auth.as_str()], now(t0)),
        Err(Rejection::RateLimited { .. })
    ));
}

#[test]
fn subject_limits_are_per_subject() {
    let key = common::rsa_key(2048);
    let t0 = Instant::now();
    let set = set_with_keys(
        &[jwt_policy(), limit("sub", RateLimitKey::JwtSubject, 1)],
        &key,
        t0,
    );
    let alice = token(&key, "alice");
    let bob = token(&key, "bob");
    assert!(eval(&set, &["jwt", "sub"], &[alice.as_str()], now(t0)).is_ok());
    assert!(matches!(
        eval(&set, &["jwt", "sub"], &[alice.as_str()], now(t0)),
        Err(Rejection::RateLimited { .. })
    ));
    assert!(eval(&set, &["jwt", "sub"], &[bob.as_str()], now(t0)).is_ok());
}

#[test]
fn unknown_policy_id_fails_closed() {
    let set = PolicySet::new(&[]);
    assert_eq!(
        eval(&set, &["ghost"], &[], now(Instant::now())),
        Err(Rejection::InvalidToken)
    );
}

#[test]
fn rejections_map_to_status_code_and_headers() {
    assert_eq!(Rejection::MissingToken.status(), 401);
    assert_eq!(
        Rejection::MissingToken.headers(),
        [("www-authenticate", "Bearer".to_string())]
    );
    assert_eq!(Rejection::InvalidToken.code(), "unauthorized");
    assert_eq!(Rejection::KeysUnavailable.status(), 503);
    assert_eq!(Rejection::KeysUnavailable.code(), "jwks_unavailable");
    let limited = Rejection::RateLimited {
        retry_after_secs: 3,
    };
    assert_eq!((limited.status(), limited.code()), (429, "rate_limited"));
    assert_eq!(limited.headers(), [("retry-after", "3".to_string())]);
    let _ = SystemTime::now();
}

#[test]
fn fingerprint_changes_only_with_the_settings() {
    let a = PolicySet::new(&[jwt_policy(), limit("ip", RateLimitKey::ClientIp, 2)]);
    let b = PolicySet::new(&[jwt_policy(), limit("ip", RateLimitKey::ClientIp, 3)]);
    assert_eq!(a.fingerprint("jwt"), b.fingerprint("jwt"));
    assert_ne!(a.fingerprint("ip"), b.fingerprint("ip"));
    assert_eq!(a.fingerprint("ghost"), None);
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-policy --test jwt --test policy_set`
Expected: compile errors (unresolved imports `JwtError`, `JwtRules`, `validate`, `PolicySet`, `Rejection`, …).

- [ ] **Step 4: Implement JWT validation** — `crates/gateway-policy/src/jwt.rs`:

```rust
//! RS256 JWT access-token validation (RFC 7519, RFC 8725).
//!
//! The signature is verified by OpenSSL (RSASSA-PKCS1-v1_5 with SHA-256)
//! before any claim is read. Only `alg: RS256` is accepted, the key comes from
//! the configured JWKS by `kid`, and the issuer and audience come from the
//! policy, never from the token. Errors carry no token or claim values.

use std::time::{Duration, SystemTime, UNIX_EPOCH};

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use openssl::hash::MessageDigest;
use openssl::sign::Verifier;
use serde_json::{Map, Value};

use crate::jwks::KeySet;

/// Longest token accepted, in bytes.
pub const MAX_TOKEN_BYTES: usize = 8192;
const MAX_SUBJECT_BYTES: usize = 256;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JwtRules {
    pub issuer: String,
    pub audience: String,
    pub clock_skew: Duration,
}

/// Why a token was refused. Every variant means 401 to the client.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JwtError {
    Malformed,
    UnsupportedAlgorithm,
    UnsupportedType,
    CriticalHeader,
    MissingKeyId,
    UnknownKeyId,
    BadSignature,
    WrongIssuer,
    WrongAudience,
    MissingExpiry,
    Expired,
    NotYetValid,
    IssuedInFuture,
    MissingSubject,
}

/// The claims a later step may use.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Claims {
    pub subject: String,
}

/// Returns the token of an `Authorization: Bearer <token>` header. `values`
/// are every `Authorization` header value; anything other than exactly one
/// well-formed Bearer credential is refused.
pub fn bearer_token<'a>(values: &[&'a str]) -> Option<&'a str> {
    let [value] = values else { return None };
    let (scheme, token) = value.split_once(' ')?;
    if !scheme.eq_ignore_ascii_case("bearer") {
        return None;
    }
    let token = token.trim_start_matches(' ');
    let b64token = |b: u8| b.is_ascii_alphanumeric() || b"-._~+/=".contains(&b);
    (!token.is_empty() && token.len() <= MAX_TOKEN_BYTES && token.bytes().all(b64token))
        .then_some(token)
}

pub fn validate(
    token: &str,
    rules: &JwtRules,
    keys: &KeySet,
    now: SystemTime,
) -> Result<Claims, JwtError> {
    if token.len() > MAX_TOKEN_BYTES {
        return Err(JwtError::Malformed);
    }
    let mut parts = token.split('.');
    let (Some(header_b64), Some(payload_b64), Some(signature_b64), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(JwtError::Malformed);
    };
    let header = json_object(header_b64)?;
    if header.get("alg").and_then(Value::as_str) != Some("RS256") {
        return Err(JwtError::UnsupportedAlgorithm);
    }
    if header.contains_key("crit") {
        return Err(JwtError::CriticalHeader);
    }
    if let Some(typ) = header.get("typ") {
        let typ = typ.as_str().ok_or(JwtError::UnsupportedType)?;
        let typ = typ.strip_prefix("application/").unwrap_or(typ);
        if !(typ.eq_ignore_ascii_case("jwt") || typ.eq_ignore_ascii_case("at+jwt")) {
            return Err(JwtError::UnsupportedType);
        }
    }
    let kid = header
        .get("kid")
        .and_then(Value::as_str)
        .ok_or(JwtError::MissingKeyId)?;
    let key = keys.get(kid).ok_or(JwtError::UnknownKeyId)?;

    let signature = URL_SAFE_NO_PAD
        .decode(signature_b64)
        .map_err(|_| JwtError::Malformed)?;
    let signing_input = &token[..header_b64.len() + 1 + payload_b64.len()];
    let verified = Verifier::new(MessageDigest::sha256(), key)
        .and_then(|mut v| {
            v.update(signing_input.as_bytes())?;
            v.verify(&signature)
        })
        .unwrap_or(false);
    if !verified {
        return Err(JwtError::BadSignature);
    }

    let claims = json_object(payload_b64)?;
    if claims.get("iss").and_then(Value::as_str) != Some(rules.issuer.as_str()) {
        return Err(JwtError::WrongIssuer);
    }
    let audience_ok = match claims.get("aud") {
        Some(Value::String(aud)) => aud == &rules.audience,
        Some(Value::Array(auds)) => auds.iter().any(|a| a.as_str() == Some(&rules.audience)),
        _ => false,
    };
    if !audience_ok {
        return Err(JwtError::WrongAudience);
    }
    let now = now
        .duration_since(UNIX_EPOCH)
        .map_err(|_| JwtError::Expired)?
        .as_secs_f64();
    let skew = rules.clock_skew.as_secs_f64();
    let exp = numeric_date(&claims, "exp")?.ok_or(JwtError::MissingExpiry)?;
    if now >= exp + skew {
        return Err(JwtError::Expired);
    }
    if numeric_date(&claims, "nbf")?.is_some_and(|nbf| now + skew < nbf) {
        return Err(JwtError::NotYetValid);
    }
    if numeric_date(&claims, "iat")?.is_some_and(|iat| iat > now + skew) {
        return Err(JwtError::IssuedInFuture);
    }
    let subject = claims
        .get("sub")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty() && s.len() <= MAX_SUBJECT_BYTES)
        .ok_or(JwtError::MissingSubject)?;
    Ok(Claims {
        subject: subject.to_string(),
    })
}

fn json_object(segment: &str) -> Result<Map<String, Value>, JwtError> {
    let bytes = URL_SAFE_NO_PAD
        .decode(segment)
        .map_err(|_| JwtError::Malformed)?;
    match serde_json::from_slice(&bytes) {
        Ok(Value::Object(map)) => Ok(map),
        _ => Err(JwtError::Malformed),
    }
}

/// A NumericDate claim: absent is `None`; present but not a finite number
/// is malformed.
fn numeric_date(claims: &Map<String, Value>, name: &str) -> Result<Option<f64>, JwtError> {
    match claims.get(name) {
        None => Ok(None),
        Some(value) => value
            .as_f64()
            .filter(|v| v.is_finite())
            .map(Some)
            .ok_or(JwtError::Malformed),
    }
}
```

- [ ] **Step 5: Implement the decision types** — `crates/gateway-policy/src/decision.rs`:

```rust
//! The outcome of a route's native policies.

/// Why a request was refused before it reached an upstream.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Rejection {
    /// No usable `Authorization: Bearer` credential.
    MissingToken,
    /// A Bearer token that failed validation.
    InvalidToken,
    /// The JWKS has never been fetched, or is older than `max_stale_seconds`.
    KeysUnavailable,
    /// The route's rate-limit bucket for this key is empty.
    RateLimited { retry_after_secs: u64 },
}

impl Rejection {
    pub fn status(self) -> u16 {
        match self {
            Rejection::MissingToken | Rejection::InvalidToken => 401,
            Rejection::KeysUnavailable => 503,
            Rejection::RateLimited { .. } => 429,
        }
    }

    /// Stable error code for the response body and the access log.
    pub fn code(self) -> &'static str {
        match self {
            Rejection::MissingToken | Rejection::InvalidToken => "unauthorized",
            Rejection::KeysUnavailable => "jwks_unavailable",
            Rejection::RateLimited { .. } => "rate_limited",
        }
    }

    /// Extra response headers (RFC 6750 `WWW-Authenticate`, RFC 9110
    /// `Retry-After`). Values never echo request data.
    pub fn headers(self) -> Vec<(&'static str, String)> {
        match self {
            Rejection::MissingToken => vec![("www-authenticate", "Bearer".into())],
            Rejection::InvalidToken => {
                vec![("www-authenticate", "Bearer error=\"invalid_token\"".into())]
            }
            Rejection::KeysUnavailable => vec![],
            Rejection::RateLimited { retry_after_secs } => {
                vec![("retry-after", retry_after_secs.to_string())]
            }
        }
    }
}

/// The validated caller of a request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Identity {
    /// The JWT policy that validated the token.
    pub policy_id: String,
    pub subject: String,
}
```

- [ ] **Step 6: Implement the policy set** — `crates/gateway-policy/src/policy_set.rs`:

```rust
//! Runtime state of every configured policy, and the per-route evaluation:
//! JWT first, then rate limits in the order the route lists them.

use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::net::IpAddr;
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime};

use gateway_config::{JwksUrl, Policy, RateLimitKey, parse_jwks_url};

use crate::decision::{Identity, Rejection};
use crate::jwks::JwksCache;
use crate::jwt::{JwtError, JwtRules, bearer_token, validate};
use crate::rate_limit::{Admission, RateLimiter};

/// One configured JWT policy's JWKS source, for the refresher.
#[derive(Debug, Clone)]
pub struct JwksSource {
    pub policy_id: String,
    pub url: JwksUrl,
    pub refresh: Duration,
    pub cache: Arc<JwksCache>,
}

/// One policy's runtime state and the fingerprint of the settings it was
/// built from. A later reload (V6) can keep the state of a policy whose id and
/// fingerprint are unchanged and rebuild the others.
#[derive(Debug)]
struct Prepared {
    fingerprint: u64,
    state: PolicyState,
}

#[derive(Debug)]
enum PolicyState {
    Jwt {
        rules: JwtRules,
        source: JwksSource,
    },
    RateLimit {
        key: RateLimitKey,
        limiter: RateLimiter,
    },
}

/// Facts about one request that policies may read.
#[derive(Debug, Clone, Copy)]
pub struct RequestFacts<'a> {
    /// Every `Authorization` header value, in order.
    pub authorization: &'a [&'a str],
    /// The downstream peer's IP; `None` only for non-IP sockets.
    pub client_ip: Option<IpAddr>,
}

/// The time a request is evaluated at: monotonic for freshness and buckets,
/// wall clock for token claims.
#[derive(Debug, Clone, Copy)]
pub struct Now {
    pub monotonic: Instant,
    pub wall: SystemTime,
}

impl Now {
    pub fn current() -> Self {
        Self {
            monotonic: Instant::now(),
            wall: SystemTime::now(),
        }
    }
}

/// Runtime state of every policy of one configuration, keyed by policy id.
/// Built by `PolicySet::new` (the prepare step, no I/O) and then published as
/// part of a snapshot; nothing here is process-global.
#[derive(Debug, Default)]
pub struct PolicySet {
    by_id: HashMap<String, Prepared>,
}

/// Deterministic hash of a policy's settings (its canonical JSON form).
pub fn policy_fingerprint(policy: &Policy) -> u64 {
    let mut hasher = DefaultHasher::new();
    serde_json::to_string(policy)
        .unwrap_or_default()
        .hash(&mut hasher);
    hasher.finish()
}

impl PolicySet {
    /// Builds state for every policy of a compiled configuration (whose
    /// `jwks_url`s and route bindings `compile_config` already validated).
    pub fn new(policies: &[Policy]) -> Self {
        let by_id = policies
            .iter()
            .filter_map(|policy| {
                let state = match policy {
                    Policy::Jwt(jwt) => PolicyState::Jwt {
                        rules: JwtRules {
                            issuer: jwt.issuer.clone(),
                            audience: jwt.audience.clone(),
                            clock_skew: Duration::from_secs(jwt.clock_skew_seconds),
                        },
                        source: JwksSource {
                            policy_id: jwt.id.clone(),
                            url: parse_jwks_url(&jwt.jwks_url)?,
                            refresh: Duration::from_secs(jwt.refresh_seconds),
                            cache: Arc::new(JwksCache::new(
                                jwt.refresh_seconds,
                                jwt.max_stale_seconds,
                            )),
                        },
                    },
                    Policy::LocalRateLimit(limit) => PolicyState::RateLimit {
                        key: limit.key,
                        limiter: RateLimiter::new(limit.rate_per_second, limit.burst),
                    },
                };
                let prepared = Prepared {
                    fingerprint: policy_fingerprint(policy),
                    state,
                };
                Some((policy.id().to_string(), prepared))
            })
            .collect();
        Self { by_id }
    }

    /// Every JWT policy's JWKS source.
    pub fn jwks_sources(&self) -> Vec<JwksSource> {
        self.by_id
            .values()
            .filter_map(|prepared| match &prepared.state {
                PolicyState::Jwt { source, .. } => Some(source.clone()),
                PolicyState::RateLimit { .. } => None,
            })
            .collect()
    }

    /// The settings fingerprint the state of policy `id` was built from.
    pub fn fingerprint(&self, id: &str) -> Option<u64> {
        self.by_id.get(id).map(|p| p.fingerprint)
    }

    /// Evaluates the policies a route binds. `Ok` carries the validated
    /// identity when the route has a JWT policy. Unknown ids fail closed.
    pub fn evaluate(
        &self,
        policy_ids: &[String],
        request: RequestFacts<'_>,
        now: Now,
    ) -> Result<Option<Identity>, Rejection> {
        let mut identity = None;
        for id in policy_ids {
            let prepared = self.by_id.get(id).ok_or(Rejection::InvalidToken)?;
            if let PolicyState::Jwt { rules, source } = &prepared.state {
                identity = Some(check_jwt(id, rules, source, request, now)?);
            }
        }
        for id in policy_ids {
            if let Some(PolicyState::RateLimit { key, limiter }) =
                self.by_id.get(id).map(|p| &p.state)
            {
                let key = match key {
                    RateLimitKey::ClientIp => request
                        .client_ip
                        .map_or_else(|| "unknown".to_string(), |ip| ip.to_string()),
                    // compile_config guarantees a JWT policy on the route.
                    RateLimitKey::JwtSubject => identity
                        .as_ref()
                        .map(|i| i.subject.clone())
                        .ok_or(Rejection::InvalidToken)?,
                };
                if let Admission::Limited { retry_after_secs } = limiter.check(&key, now.monotonic)
                {
                    return Err(Rejection::RateLimited { retry_after_secs });
                }
            }
        }
        Ok(identity)
    }
}

fn check_jwt(
    policy_id: &str,
    rules: &JwtRules,
    source: &JwksSource,
    request: RequestFacts<'_>,
    now: Now,
) -> Result<Identity, Rejection> {
    let token = bearer_token(request.authorization).ok_or(Rejection::MissingToken)?;
    let keys = source
        .cache
        .keys(now.monotonic)
        .ok_or(Rejection::KeysUnavailable)?;
    match validate(token, rules, &keys, now.wall) {
        Ok(claims) => Ok(Identity {
            policy_id: policy_id.to_string(),
            subject: claims.subject,
        }),
        Err(JwtError::UnknownKeyId) => {
            // The issuer may have rotated keys: fetch early, but never wait.
            source.cache.request_early_refresh(now.monotonic);
            Err(Rejection::InvalidToken)
        }
        Err(_) => Err(Rejection::InvalidToken),
    }
}
```

- [ ] **Step 7: Final `lib.rs`** — replace `crates/gateway-policy/src/lib.rs` with:

```rust
//! Native request policies for ZAAF Gracia: RS256 JWT validation against a
//! cached JWKS, and per-node token-bucket rate limits. No Pingora, network
//! or filesystem code lives here: callers pass in request facts, the current
//! time and fetched JWKS bytes, and get a typed decision back.

mod decision;
mod jwks;
mod jwt;
mod policy_set;
mod rate_limit;

pub use decision::{Identity, Rejection};
pub use jwks::{
    EARLY_REFRESH_INTERVAL, JwksCache, JwksError, KeySet, MAX_JWKS_BYTES, MAX_JWKS_ENTRIES,
};
pub use jwt::{Claims, JwtError, JwtRules, MAX_TOKEN_BYTES, bearer_token, validate};
pub use policy_set::{JwksSource, Now, PolicySet, RequestFacts, policy_fingerprint};
pub use rate_limit::{Admission, MAX_TRACKED_KEYS, RateLimiter};
```

- [ ] **Step 8: Run the tests**

Run: `cargo test -p gateway-policy --locked && cargo fmt --all -- --check && cargo clippy -p gateway-policy --all-targets --locked -- -D warnings`
Expected: jwt 13, policy_set 10, jwks 10, token_bucket 8 passed; fmt and clippy clean.

- [ ] **Step 9: Commit**

```bash
git add crates/gateway-policy
git commit -m "Validate RS256 JWTs and evaluate route policies

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Enforce policies on the request path

**Files:**
- Create: `crates/gateway-runtime/src/policy_step.rs`
- Modify: `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/snapshot.rs`, `crates/gateway-runtime/src/capability.rs`, `crates/gateway-runtime/src/proxy.rs`
- Test: `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs`

**Interfaces:**
- Consumes: `PolicySet`, `Identity`, `Rejection`, `RequestFacts`, `Now` (Task 4).
- Produces: `Snapshot::policies(&self) -> &Arc<PolicySet>` (state for policies bound to a route only); `pub(crate) fn policy_step::enforce(snapshot: &Snapshot, route: &CompiledRoute, request: &RequestHeader, client_ip: Option<IpAddr>) -> Result<Option<Identity>, Rejection>`; `RequestCtx` gains a private `identity: Option<Identity>`; `proxy.rs` gains `respond_with(session, ctx, status, code, headers: &[(&'static str, String)])` (`respond` now delegates to it); access-log field `jwt_policy`. `unavailable_capabilities` no longer refuses `policy_ids`; `startup_warnings` warns only for policies no route binds ("policy is not bound to any route and is not loaded").

- [ ] **Step 1: Update the capability tests** — `crates/gateway-runtime/tests/runtime.rs` and `apps/gatewayd/tests/serve_cli.rs` (the old `serve_refuses_policies_it_cannot_enforce` test is removed: `gateway.json` is now servable and the E2E suite covers serving it):

```diff
diff --git a/crates/gateway-runtime/tests/runtime.rs b/crates/gateway-runtime/tests/runtime.rs
index dbde8ba..dd4ee23 100644
--- a/crates/gateway-runtime/tests/runtime.rs
+++ b/crates/gateway-runtime/tests/runtime.rs
@@ -28,13 +28,33 @@ fn minimal_example_is_servable() {
 }
 
 #[test]
-fn policies_and_plugins_on_routes_are_refused() {
+fn policies_are_servable_and_plugins_are_refused() {
+    assert!(unavailable_capabilities(&compile(&example("gateway-jwt.json"))).is_empty());
     let lua = unavailable_capabilities(&compile(&example("gateway-lua.json")));
     assert!(lua.iter().all(|p| p.code == CAPABILITY_UNAVAILABLE));
-    assert_eq!(
-        pointers(&lua),
-        ["/spec/routes/0/policy_ids", "/spec/routes/0/plugin_ids"]
-    );
+    assert_eq!(pointers(&lua), ["/spec/routes/0/plugin_ids"]);
+}
+
+#[test]
+fn bound_policies_are_prepared_and_unbound_ones_warned() {
+    let mut doc = example("gateway-jwt.json");
+    let mut spare = doc["spec"]["policies"][0].clone();
+    spare["id"] = json!("spare-jwt");
+    doc["spec"]["policies"].as_array_mut().unwrap().push(spare);
+    let config = compile(&doc);
+    let warnings = startup_warnings(&config);
+    assert!(pointers(&warnings).contains(&"/spec/policies/2"));
+    assert!(!pointers(&warnings).contains(&"/spec/policies/0"));
+    let snapshot = Snapshot::prepare(config, 1).unwrap();
+    let sources: Vec<String> = snapshot
+        .policies()
+        .jwks_sources()
+        .into_iter()
+        .map(|s| s.policy_id)
+        .collect();
+    assert_eq!(sources, ["jwt-orders"]);
+    assert!(snapshot.policies().fingerprint("ip-limit").is_some());
+    assert!(snapshot.policies().fingerprint("spare-jwt").is_none());
 }
 
 #[test]
```

```diff
diff --git a/apps/gatewayd/tests/serve_cli.rs b/apps/gatewayd/tests/serve_cli.rs
index 5ce2088..be2ef6f 100644
--- a/apps/gatewayd/tests/serve_cli.rs
+++ b/apps/gatewayd/tests/serve_cli.rs
@@ -49,26 +49,6 @@ fn temp_config(name: &str, doc: &Value) -> PathBuf {
     path
 }
 
-#[test]
-fn serve_refuses_policies_it_cannot_enforce() {
-    let out = gatewayd(&[
-        "serve",
-        "--config",
-        &example("gateway.json"),
-        "--output",
-        "json",
-    ]);
-    assert_eq!(out.status.code(), Some(1));
-    assert_eq!(
-        stdout_json(&out),
-        json!({ "valid": false, "errors": [{
-            "code": "CAPABILITY_UNAVAILABLE",
-            "pointer": "/spec/routes/0/policy_ids",
-            "message": "JWT and rate-limit policies are not enforced by this build (planned for V4); remove them to serve"
-        }]})
-    );
-}
-
 #[test]
 fn serve_refuses_lua_plugins() {
     let out = gatewayd(&[
@@ -85,10 +65,7 @@ fn serve_refuses_lua_plugins() {
         .iter()
         .map(|e| e["pointer"].as_str().unwrap().to_string())
         .collect();
-    assert_eq!(
-        pointers,
-        ["/spec/routes/0/policy_ids", "/spec/routes/0/plugin_ids"]
-    );
+    assert_eq!(pointers, ["/spec/routes/0/plugin_ids"]);
 }
 
 #[test]
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-runtime --test runtime`
Expected: compile error `no method named policies found for struct Snapshot`.

(Step 3 adds a dependency edge, so the first build after it runs without `--locked` and updates `Cargo.lock`; commit the lockfile with this task.)

- [ ] **Step 3: Depend on `gateway-policy`** — in `crates/gateway-runtime/Cargo.toml` `[dependencies]`, add after `gateway-config.workspace = true`:

```toml
gateway-policy.workspace = true
```

- [ ] **Step 4: Hold a `PolicySet` in the snapshot** (`crates/gateway-runtime/src/snapshot.rs`):

```diff
diff --git a/crates/gateway-runtime/src/snapshot.rs b/crates/gateway-runtime/src/snapshot.rs
index e6d348b..5c99962 100644
--- a/crates/gateway-runtime/src/snapshot.rs
+++ b/crates/gateway-runtime/src/snapshot.rs
@@ -5,7 +5,8 @@ use std::net::{SocketAddr, ToSocketAddrs};
 use std::sync::{Arc, Mutex};
 
 use arc_swap::ArcSwap;
-use gateway_config::{CompiledBackend, CompiledConfig, CompiledRoute, Problem};
+use gateway_config::{CompiledBackend, CompiledConfig, CompiledRoute, Policy, Problem};
+use gateway_policy::PolicySet;
 
 use crate::tls::{CaBundle, backend_cas};
 use crate::weighted::WeightedCursor;
@@ -27,6 +28,9 @@ pub struct Snapshot {
     cas: Vec<Option<CaBundle>>,
     /// Connection-pool group per backend, see `pool_keys`.
     pool_keys: Vec<u64>,
+    /// State of every policy bound to a route (JWKS caches, rate-limit
+    /// buckets). Owned by the snapshot, never process-global.
+    policies: Arc<PolicySet>,
 }
 
 /// The upstream chosen for one request.
@@ -51,6 +55,7 @@ impl Snapshot {
     pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
         let cas = backend_cas(&config.backends)?;
         let pool_keys = pool_keys(&config.backends, &cas);
+        let policies = Arc::new(prepare_policies(&config));
         let mut addresses = Vec::new();
         for (i, backend) in config.backends.iter().enumerate() {
             let mut resolved = Vec::new();
@@ -93,6 +98,7 @@ impl Snapshot {
             addresses,
             cas,
             pool_keys,
+            policies,
         })
     }
 
@@ -104,6 +110,10 @@ impl Snapshot {
         &self.config
     }
 
+    pub fn policies(&self) -> &Arc<PolicySet> {
+        &self.policies
+    }
+
     /// Picks a backend by the route's weights, then an endpoint by the
     /// backend's weights. `route` must belong to this snapshot.
     pub fn pick(&self, route: &CompiledRoute) -> Upstream<'_> {
@@ -119,6 +129,25 @@ impl Snapshot {
     }
 }
 
+/// Builds state only for policies a route binds: an unbound JWT policy must
+/// not cause JWKS fetches.
+fn prepare_policies(config: &CompiledConfig) -> PolicySet {
+    let bound: Vec<Policy> = config
+        .native
+        .spec
+        .policies
+        .iter()
+        .filter(|p| {
+            config
+                .routes
+                .iter()
+                .any(|r| r.policy_ids.iter().any(|id| id == p.id()))
+        })
+        .cloned()
+        .collect();
+    PolicySet::new(&bound)
+}
+
 /// One connection-pool group per backend: a deterministic hash of the backend
 /// id and its CA certificates, so a reload that changes a backend's trust
 /// roots also stops reusing connections verified against the old ones.
```

- [ ] **Step 5: Add the policy step** — `crates/gateway-runtime/src/policy_step.rs`:

```rust
//! The native policy step of the request path: the route's JWT policy, then
//! its rate limits. Runs after routing and before any upstream is chosen.

use std::net::IpAddr;

use gateway_config::CompiledRoute;
use gateway_policy::{Identity, Now, Rejection, RequestFacts};
use pingora::http::RequestHeader;

use crate::snapshot::Snapshot;

/// Evaluates `route`'s policies. `Ok` carries the validated identity, if the
/// route has a JWT policy.
pub(crate) fn enforce(
    snapshot: &Snapshot,
    route: &CompiledRoute,
    request: &RequestHeader,
    client_ip: Option<IpAddr>,
) -> Result<Option<Identity>, Rejection> {
    if route.policy_ids.is_empty() {
        return Ok(None);
    }
    // A value that is not visible ASCII cannot be a Bearer token: it stays in
    // the list as "" so it still counts as an Authorization header.
    let authorization: Vec<&str> = request
        .headers
        .get_all("authorization")
        .iter()
        .map(|v| v.to_str().unwrap_or(""))
        .collect();
    snapshot.policies().evaluate(
        &route.policy_ids,
        RequestFacts {
            authorization: &authorization,
            client_ip,
        },
        Now::current(),
    )
}
```

In `crates/gateway-runtime/src/lib.rs`, add `mod policy_step;` after `mod limits;`.

- [ ] **Step 6: Lift the policy gate** (`crates/gateway-runtime/src/capability.rs`):

```diff
diff --git a/crates/gateway-runtime/src/capability.rs b/crates/gateway-runtime/src/capability.rs
index 83e4f3c..0972992 100644
--- a/crates/gateway-runtime/src/capability.rs
+++ b/crates/gateway-runtime/src/capability.rs
@@ -16,12 +16,6 @@ pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
         problems.push(Problem::new(CAPABILITY_UNAVAILABLE, pointer, message));
     };
     for (i, r) in config.routes.iter().enumerate() {
-        if !r.policy_ids.is_empty() {
-            add(
-                format!("/spec/routes/{i}/policy_ids"),
-                "JWT and rate-limit policies are not enforced by this build (planned for V4); remove them to serve",
-            );
-        }
         if !r.plugin_ids.is_empty() {
             add(
                 format!("/spec/routes/{i}/plugin_ids"),
@@ -73,12 +67,18 @@ pub fn startup_warnings(config: &CompiledConfig) -> Vec<Problem> {
             ));
         }
     }
-    for i in 0..spec.policies.len() {
-        warnings.push(Problem::new(
-            NOT_ENFORCED,
-            format!("/spec/policies/{i}"),
-            "policy is defined but not bound to any route and is not loaded",
-        ));
+    for (i, policy) in spec.policies.iter().enumerate() {
+        if !spec
+            .routes
+            .iter()
+            .any(|r| r.policy_ids.iter().any(|id| id == policy.id()))
+        {
+            warnings.push(Problem::new(
+                NOT_ENFORCED,
+                format!("/spec/policies/{i}"),
+                "policy is not bound to any route and is not loaded",
+            ));
+        }
     }
     for i in 0..spec.plugins.len() {
         warnings.push(Problem::new(
```

- [ ] **Step 7: Call the step from `request_filter` and add `respond_with`** (`crates/gateway-runtime/src/proxy.rs`). The policy block is the last block before `Ok(false)`; V5 appends its plugin step after it.

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index 6925803..878bfe0 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -7,6 +7,7 @@ use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
 use async_trait::async_trait;
 use bytes::Bytes;
 use gateway_config::{BackendProtocol, RequestMeta, select_route};
+use gateway_policy::Identity;
 use pingora::http::{RequestHeader, ResponseHeader};
 use pingora::protocols::ALPN;
 use pingora::proxy::{FailToProxy, ProxyHttp, Session};
@@ -16,6 +17,7 @@ use serde_json::json;
 
 use crate::access_log::AccessLog;
 use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
+use crate::policy_step;
 use crate::snapshot::{Snapshot, SnapshotStore};
 
 /// Pingora adapter for one listener. Every request pins one snapshot in
@@ -56,6 +58,8 @@ pub struct RequestCtx {
     body_bytes: u64,
     /// The request opens a long-lived stream (see `is_stream_request`).
     stream: bool,
+    /// Set by the policy step when the route's JWT policy accepted the token.
+    identity: Option<Identity>,
     _permit: Option<InFlightPermit>,
 }
 
@@ -77,6 +81,7 @@ impl ProxyHttp for GatewayProxy {
             body_limit,
             body_bytes: 0,
             stream: false,
+            identity: None,
             _permit: None,
         }
     }
@@ -130,6 +135,19 @@ impl ProxyHttp for GatewayProxy {
         if declared.is_some_and(|len| len > ctx.body_limit) {
             return respond(session, ctx, 413, "body_too_large").await;
         }
+
+        let client_ip = session
+            .client_addr()
+            .and_then(|a| a.as_inet())
+            .map(|a| a.ip());
+        match policy_step::enforce(&snapshot, route, session.req_header(), client_ip) {
+            Ok(identity) => ctx.identity = identity,
+            Err(rejection) => {
+                let headers = rejection.headers();
+                return respond_with(session, ctx, rejection.status(), rejection.code(), &headers)
+                    .await;
+            }
+        }
         Ok(false)
     }
 
@@ -280,6 +298,7 @@ impl ProxyHttp for GatewayProxy {
             "upstream": ctx.upstream.map(|a| a.to_string()),
             "status": status,
             "error": error,
+            "jwt_policy": ctx.identity.as_ref().map(|i| i.policy_id.as_str()),
             "duration_ms": ctx.started.elapsed().as_secs_f64() * 1000.0,
         }));
     }
@@ -379,6 +398,17 @@ async fn respond(
     ctx: &mut RequestCtx,
     status: u16,
     code: &'static str,
+) -> Result<bool> {
+    respond_with(session, ctx, status, code, &[]).await
+}
+
+/// `respond` with extra response headers (`WWW-Authenticate`, `Retry-After`).
+async fn respond_with(
+    session: &mut Session,
+    ctx: &mut RequestCtx,
+    status: u16,
+    code: &'static str,
+    headers: &[(&'static str, String)],
 ) -> Result<bool> {
     ctx.error = Some(code);
     let body = Bytes::from(json!({ "code": code, "request_id": ctx.request_id }).to_string());
@@ -388,6 +418,9 @@ async fn respond(
     response.insert_header("content-length", body.len().to_string())?;
     response.insert_header("cache-control", "no-store")?;
     response.insert_header("x-request-id", ctx.request_id.as_str())?;
+    for (name, value) in headers {
+        response.insert_header(*name, value.as_str())?;
+    }
     // The request body may be unread; never reuse the connection.
     session.set_keepalive(None);
     session
```

- [ ] **Step 8: Run the tests**

Run: `cargo build && git diff Cargo.lock && cargo test --workspace --locked && cargo clippy --workspace --all-targets --locked -- -D warnings`
Expected: the `Cargo.lock` diff is one added line, `"gateway-policy",` in the `gateway-runtime` dependency list; all tests pass, including `policies_are_servable_and_plugins_are_refused`, `bound_policies_are_prepared_and_unbound_ones_warned`, `serve_refuses_lua_plugins`; clippy clean. If the pre-existing `serve::tests::readiness_waits_for_every_listener` fails once in a parallel run, rerun once and note it.

- [ ] **Step 9: Commit**

```bash
git add Cargo.lock crates/gateway-runtime apps/gatewayd/tests/serve_cli.rs
git commit -m "Enforce JWT and rate-limit policies before choosing an upstream

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Background JWKS refresh and JWT end-to-end tests

**Files:**
- Create: `crates/gateway-runtime/src/jwks_refresh.rs`, `tests/integration/jwks_server.py`, `tests/integration/test_policy.py`
- Modify: `Cargo.toml`, `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/lib.rs`, `apps/gatewayd/src/serve.rs`, `tests/integration/conftest.py`

**Interfaces:**
- Consumes: `JwksSource`, `KeySet`, `MAX_JWKS_BYTES` (Tasks 3–4); `Snapshot::policies()` (Task 5).
- Produces: `gateway_runtime::{JwksRefresher, JWKS_REFRESH_THREAD}`; `JwksRefresher::start(sources: Vec<JwksSource>) -> Option<JwksRefresher>` (`None` when empty), `stop(self)`, and `Drop` stops too (ends within one 250 ms tick). Log lines on stderr: `{"level":"info","event":"jwks_refreshed","policy_id":..,"keys":N}` and `{"level":"warn","event":"jwks_refresh_failed","policy_id":..,"reason":"dns|connect|tls|http|status|too_large|invalid_jwks|timeout|internal"}`. E2E: `start_gateway(config, env=None)` gains an optional `env` dict merged over `os.environ`; `jwks_server.py` provides `SigningKey(kid)` (`.jwk()`, `.token(sub, header=None, **claims)`), `JwksServer(cert_file, key_file, keys)` (`.url`, `.keys`, `.fetches`, `.stop()`), `ISSUER`, `AUDIENCE`.

- [ ] **Step 1: Make `start_gateway` accept an environment** (`tests/integration/conftest.py`):

```diff
diff --git a/tests/integration/conftest.py b/tests/integration/conftest.py
index fb7667f..2ae0c1e 100644
--- a/tests/integration/conftest.py
+++ b/tests/integration/conftest.py
@@ -94,7 +94,7 @@ def backend(backend_id: str, *addresses: str, protocol: str = "HTTP1", tls: dict
 
 
 class Gateway:
-    def __init__(self, config: dict, workdir: Path):
+    def __init__(self, config: dict, workdir: Path, env: dict[str, str] | None = None):
         listener = config["spec"]["listeners"][0]
         self.port = int(listener["address"].rsplit(":", 1)[1])
         scheme = "https" if listener["protocol"] == "HTTPS" else "http"
@@ -107,6 +107,7 @@ class Gateway:
             [str(gatewayd_bin()), "serve", "--config", str(config_path)],
             stdout=subprocess.DEVNULL,
             stderr=self._log,
+            env={**os.environ, **(env or {})},
         )
         # Wait for serve's own readiness line, not for a TCP connect: the
         # startup probe sockets also accept connections. stderr goes to a file,
@@ -139,8 +140,8 @@ class Gateway:
 def start_gateway(tmp_path):
     started: list[Gateway] = []
 
-    def start(config: dict) -> Gateway:
-        gw = Gateway(config, tmp_path)
+    def start(config: dict, env: dict[str, str] | None = None) -> Gateway:
+        gw = Gateway(config, tmp_path, env)
         started.append(gw)
         return gw
 
```

- [ ] **Step 2: Add the JWKS fixture server and token minting** — `tests/integration/jwks_server.py`:

```python
"""A local HTTPS JWKS endpoint and RS256 token minting for the policy tests.

Keys and certificates are generated at test time; nothing is committed.
"""

from __future__ import annotations

import base64
import json
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

ISSUER = "https://issuer.e2e.test"
AUDIENCE = "orders"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _uint(value: int) -> str:
    return _b64(value.to_bytes((value.bit_length() + 7) // 8, "big"))


class SigningKey:
    """An RSA key with a `kid` that mints RS256 tokens."""

    def __init__(self, kid: str):
        self.kid = kid
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def jwk(self) -> dict:
        numbers = self.key.public_key().public_numbers()
        return {"kty": "RSA", "use": "sig", "alg": "RS256", "kid": self.kid,
                "n": _uint(numbers.n), "e": _uint(numbers.e)}

    def token(self, sub: str = "user-1", *, header: dict | None = None, **claims) -> str:
        now = int(time.time())
        body = {"iss": ISSUER, "aud": AUDIENCE, "sub": sub, "iat": now, "exp": now + 300, **claims}
        head = {"alg": "RS256", "typ": "JWT", "kid": self.kid, **(header or {})}
        signing_input = f"{_b64(json.dumps(head).encode())}.{_b64(json.dumps(body).encode())}"
        signature = self.key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64(signature)}"


class JwksServer:
    """Serves `{"keys": [...]}` at /jwks.json over HTTPS on 127.0.0.1.

    Binds port 0 itself (no free-port race). `keys` can be replaced while
    running; `stop()` closes the socket so fetches fail; `fetches` counts
    requests."""

    def __init__(self, cert_file: Path, key_file: Path, keys: list[SigningKey]):
        self.keys = keys
        self.fetches = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                server.fetches += 1
                body = json.dumps({"keys": [k.jwk() for k in server.keys]}).encode()
                self.send_response(200 if self.path == "/jwks.json" else 404)
                self.send_header("content-type", "application/jwk-set+json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = f"https://localhost:{self.port}/jwks.json"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
```

- [ ] **Step 3: Write the failing E2E tests** — `tests/integration/test_policy.py` (Task 7 appends more tests to this file):

```python
"""End-to-end JWT and local rate-limit policies (V4, spec section 3)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import httpx
import pytest

from conftest import backend, make_config
from jwks_server import AUDIENCE, ISSUER, JwksServer, SigningKey

HOST = {"host": "api.localhost"}


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.1):
    """Polls until `predicate()` returns a truthy value; returns it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def jwt_policy(url: str, **overrides) -> dict:
    return {"id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": ISSUER, "audience": AUDIENCE,
            "jwks_url": url, "refresh_seconds": 300, "max_stale_seconds": 900,
            "clock_skew_seconds": 5, **overrides}


def limit_policy(policy_id: str, key: str, rate: int, burst: int) -> dict:
    return {"id": policy_id, "kind": "local_rate_limit", "rate_per_second": rate, "burst": burst, "key": key}


def policy_config(port: int, upstream: str, policies: list[dict], bound: list[str]) -> dict:
    config = make_config(port, [backend("echo", upstream)])
    config["spec"]["policies"] = policies
    config["spec"]["routes"][0]["policy_ids"] = bound
    return config


@pytest.fixture
def signing_key() -> SigningKey:
    return SigningKey("k1")


@pytest.fixture
def jwks(ca, signing_key):
    issued = ca.issue("jwks", ["localhost"])
    server = JwksServer(issued.cert_file, issued.key_file, [signing_key])
    yield server
    server.stop()


@pytest.fixture
def trust(ca) -> dict[str, str]:
    """Makes gatewayd's system trust store the test CA (OpenSSL honours
    SSL_CERT_FILE), so the JWKS fetch is verified, not skipped."""
    return {"SSL_CERT_FILE": str(ca.ca_file)}


def get(gw, token: str | None = None, path: str = "/api/orders") -> httpx.Response:
    headers = dict(HOST)
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return httpx.get(f"{gw.url}{path}", headers=headers, timeout=10)


def jwt_gateway(start_gateway, echo, port, jwks, trust, **policy_overrides):
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, **policy_overrides)], ["jwt"])
    gw = start_gateway(config, env=trust)
    return gw


def test_valid_token_reaches_the_upstream(start_gateway, echo, port, jwks, trust, signing_key):
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust)
    token = signing_key.token("alice")
    r = wait_for(lambda: (resp := get(gw, token)).status_code == 200 and resp)
    seen = dict(r.json()["headers"])
    assert seen["authorization"] == f"Bearer {token}"
    log = [line for line in gw.access_log() if line["status"] == 200]
    assert log[-1]["jwt_policy"] == "jwt"


def test_missing_and_invalid_tokens_are_401(start_gateway, echo, port, jwks, trust, signing_key):
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)

    missing = get(gw)
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert missing.json()["code"] == "unauthorized"

    attacker = SigningKey("k1")
    now = int(time.time())
    header_none = base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": "k1"}).encode()).rstrip(b"=")
    body = base64.urlsafe_b64encode(json.dumps({"iss": ISSUER, "aud": AUDIENCE, "sub": "x", "exp": now + 60}).encode()).rstrip(b"=")
    hs_input = (
        base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "kid": "k1"}).encode()).rstrip(b"=") + b"." + body
    )
    hs_sig = base64.urlsafe_b64encode(hmac.new(json.dumps(signing_key.jwk()).encode(), hs_input, hashlib.sha256).digest()).rstrip(b"=")
    for bad in [
        attacker.token(),  # forged: same kid, other key
        signing_key.token(aud="billing"),
        signing_key.token(iss="https://evil.e2e.test"),
        signing_key.token(exp=now - 60),
        signing_key.token(nbf=now + 3600),
        signing_key.token(header={"typ": "refresh+jwt"}),
        (header_none + b"." + body + b".").decode(),
        (hs_input + b"." + hs_sig).decode(),
        "not-a-jwt",
    ]:
        r = get(gw, bad)
        assert r.status_code == 401, bad
        assert r.headers["www-authenticate"] == 'Bearer error="invalid_token"'
        assert bad not in r.text


def test_jwt_routes_fail_closed_until_the_first_jwks_fetch(start_gateway, echo, port, jwks, trust, signing_key):
    keys = jwks.keys
    jwks.keys = []  # served, but no usable key: the fetch fails
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust, refresh_seconds=1)
    r = get(gw, signing_key.token())
    assert r.status_code == 503
    assert r.json()["code"] == "jwks_unavailable"
    jwks.keys = keys
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)


def test_jwks_fetch_verifies_the_certificate(start_gateway, echo, port, jwks, signing_key):
    """Without the test CA in the trust store the fetch must fail TLS
    verification, so the route stays closed."""
    config = policy_config(port, echo().address, [jwt_policy(jwks.url, refresh_seconds=1)], ["jwt"])
    gw = start_gateway(config, env={"SSL_CERT_FILE": "/nonexistent/ca.pem"})
    wait_for(lambda: '"event":"jwks_refresh_failed"' in gw.log_path.read_text())
    failures = [json.loads(line) for line in gw.log_path.read_text().splitlines()
                if '"jwks_refresh_failed"' in line]
    assert failures[0]["reason"] == "tls"
    assert jwks.url not in gw.log_path.read_text()
    assert get(gw, signing_key.token()).status_code == 503
    assert jwks.fetches == 0  # the handshake failed before any request was sent

```

- [ ] **Step 4: Run them to verify they fail**

Run:
```bash
cargo build --release --locked -p gatewayd
python3 -m venv .venv-e2e && .venv-e2e/bin/pip install -r tests/integration/requirements.txt   # once
.venv-e2e/bin/python -m pytest tests/integration/test_policy.py -q
```
Expected: FAIL. Every JWT route answers 503 `jwks_unavailable` because nothing fetches the JWKS yet (`wait_for` times out; `test_jwks_fetch_verifies_the_certificate` times out waiting for `jwks_refresh_failed`). (`.venv*/` is already gitignored; still never `git add -A`.)

- [ ] **Step 5: Add tokio** — root `Cargo.toml` `[workspace.dependencies]` (after `serde_path_to_error`):

```toml
tokio = { version = "1", features = ["rt", "time", "net"] }
```

and in `crates/gateway-runtime/Cargo.toml` `[dependencies]` after `serde_json.workspace = true`:

```toml
tokio.workspace = true
```

- [ ] **Step 6: Implement the refresher** — `crates/gateway-runtime/src/jwks_refresh.rs`:

```rust
//! Background JWKS refresh for every JWT policy of a snapshot.
//!
//! One named thread runs a small tokio runtime. Each JWT policy has a task
//! that fetches its `jwks_url` over HTTPS through Pingora's client (OpenSSL,
//! certificate and hostname verification on, system trust store), parses it
//! and stores the keys in the policy's `JwksCache`. Requests only read that
//! cache: nothing on the request path waits for a fetch. A fetch is due when
//! nothing has been fetched yet, `refresh_seconds` have passed, or a token
//! named an unknown `kid`; one task per policy means concurrent triggers
//! collapse into one fetch. A failed fetch is retried after
//! `min(refresh_seconds, 5 s)` while the last good keys stay usable until
//! `max_stale_seconds`.

use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use gateway_config::JwksUrl;
use gateway_policy::{JwksSource, KeySet, MAX_JWKS_BYTES};
use pingora::connectors::http::Connector;
use pingora::http::RequestHeader;
use pingora::protocols::ALPN;
use pingora::upstreams::peer::HttpPeer;
use serde_json::json;

/// Name of the refresh thread.
pub const JWKS_REFRESH_THREAD: &str = "jwks-refresh";
/// How often each task checks whether a fetch is due.
const TICK: Duration = Duration::from_millis(250);
const FAILURE_RETRY: Duration = Duration::from_secs(5);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const READ_TIMEOUT: Duration = Duration::from_secs(5);
/// Bound on one whole fetch: DNS, every address tried, TLS, request, body.
const FETCH_TIMEOUT: Duration = Duration::from_secs(10);

/// Handle to the refresh thread of one snapshot's policies. Dropping it, or
/// calling `stop`, ends the thread within one tick.
pub struct JwksRefresher {
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl JwksRefresher {
    /// Starts refreshing `sources` right away. Returns `None` when there is
    /// nothing to refresh.
    pub fn start(sources: Vec<JwksSource>) -> Option<Self> {
        if sources.is_empty() {
            return None;
        }
        let stop = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&stop);
        let thread = std::thread::Builder::new()
            .name(JWKS_REFRESH_THREAD.into())
            .spawn(move || run(sources, flag))
            .expect("spawn JWKS refresh thread");
        Some(Self {
            stop,
            thread: Some(thread),
        })
    }

    pub fn stop(mut self) {
        self.shutdown();
    }

    fn shutdown(&mut self) {
        self.stop.store(true, Ordering::SeqCst);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

impl Drop for JwksRefresher {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn run(sources: Vec<JwksSource>, stop: Arc<AtomicBool>) {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("build JWKS refresh runtime");
    runtime.block_on(async move {
        let connector = Arc::new(Connector::new(None));
        for source in sources {
            tokio::spawn(refresh_loop(
                source,
                Arc::clone(&connector),
                Arc::clone(&stop),
            ));
        }
        while !stop.load(Ordering::SeqCst) {
            tokio::time::sleep(TICK).await;
        }
    });
}

async fn refresh_loop(source: JwksSource, connector: Arc<Connector>, stop: Arc<AtomicBool>) {
    let mut next_attempt = Instant::now();
    while !stop.load(Ordering::SeqCst) {
        let now = Instant::now();
        if now >= next_attempt && source.cache.refresh_due(now) {
            // A panic inside one fetch ends that task only, not the thread.
            let fetch = tokio::spawn(fetch(Arc::clone(&connector), source.url.clone()));
            let outcome = match tokio::time::timeout(FETCH_TIMEOUT, fetch).await {
                Ok(Ok(outcome)) => outcome,
                Ok(Err(_)) => Err("internal"),
                Err(_) => Err("timeout"),
            };
            match outcome {
                Ok(keys) => {
                    let count = keys.len();
                    source.cache.store(keys, Instant::now());
                    log("info", "jwks_refreshed", &source, json!({ "keys": count }));
                }
                Err(reason) => {
                    next_attempt = Instant::now() + source.refresh.min(FAILURE_RETRY);
                    log(
                        "warn",
                        "jwks_refresh_failed",
                        &source,
                        json!({ "reason": reason }),
                    );
                }
            }
            source.cache.clear_early_request();
        }
        tokio::time::sleep(TICK).await;
    }
}

/// One log line per fetch outcome. Never includes the URL, keys or bodies.
fn log(level: &str, event: &str, source: &JwksSource, extra: serde_json::Value) {
    let mut line = json!({ "level": level, "event": event, "policy_id": source.policy_id });
    if let (Some(line), Some(extra)) = (line.as_object_mut(), extra.as_object()) {
        line.extend(extra.clone());
    }
    eprintln!("{line}");
}

/// Fetches and parses the JWKS, trying each resolved address in order.
/// Errors are short fixed reasons for the log.
async fn fetch(connector: Arc<Connector>, url: JwksUrl) -> Result<KeySet, &'static str> {
    let addresses: Vec<SocketAddr> = tokio::net::lookup_host((url.host.as_str(), url.port))
        .await
        .map_err(|_| "dns")?
        .collect();
    let mut last = "dns";
    for address in addresses {
        match fetch_from(&connector, &url, address).await {
            Ok(keys) => return Ok(keys),
            // Not connected (refused, unreachable, TLS refused): try the next address.
            Err(Failure::Connect(reason)) => last = reason,
            Err(Failure::Response(reason)) => return Err(reason),
        }
    }
    Err(last)
}

enum Failure {
    Connect(&'static str),
    Response(&'static str),
}

async fn fetch_from(
    connector: &Connector,
    url: &JwksUrl,
    address: SocketAddr,
) -> Result<KeySet, Failure> {
    // A non-empty SNI is what makes Pingora verify the certificate chain and
    // the host name; `parse_jwks_url` guarantees a DNS host.
    let mut peer = HttpPeer::new(address, true, url.host.clone());
    peer.options.connection_timeout = Some(CONNECT_TIMEOUT);
    peer.options.read_timeout = Some(READ_TIMEOUT);
    peer.options.write_timeout = Some(READ_TIMEOUT);
    peer.options.alpn = ALPN::H1;
    let (mut session, _) = connector.get_http_session(&peer).await.map_err(|e| {
        Failure::Connect(match e.etype() {
            pingora::ErrorType::TLSHandshakeFailure
            | pingora::ErrorType::InvalidCert
            | pingora::ErrorType::HandshakeError => "tls",
            _ => "connect",
        })
    })?;
    let response = |_| Failure::Response("http");
    let mut request =
        RequestHeader::build("GET", url.path_and_query.as_bytes(), None).map_err(response)?;
    let host = if url.port == 443 {
        url.host.clone()
    } else {
        format!("{}:{}", url.host, url.port)
    };
    request.insert_header("host", host).map_err(response)?;
    request
        .insert_header("accept", "application/jwk-set+json, application/json")
        .map_err(response)?;
    request
        .insert_header("user-agent", "zaaf-gracia-gatewayd")
        .map_err(response)?;
    session
        .write_request_header(Box::new(request))
        .await
        .map_err(response)?;
    session.finish_request_body().await.map_err(response)?;
    session.read_response_header().await.map_err(response)?;
    if session.response_header().map(|r| r.status.as_u16()) != Some(200) {
        return Err(Failure::Response("status"));
    }
    let mut body = Vec::new();
    while let Some(chunk) = session.read_response_body().await.map_err(response)? {
        if body.len() + chunk.len() > MAX_JWKS_BYTES {
            return Err(Failure::Response("too_large"));
        }
        body.extend_from_slice(&chunk);
    }
    KeySet::parse(&body).map_err(|_| Failure::Response("invalid_jwks"))
}
```

In `crates/gateway-runtime/src/lib.rs` add `mod jwks_refresh;` after `mod capability;` and `pub use jwks_refresh::{JWKS_REFRESH_THREAD, JwksRefresher};` before `pub use limits::…`.

- [ ] **Step 7: Start it in `serve`** (`apps/gatewayd/src/serve.rs`):

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
index 208a9d5..67fa5fb 100644
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -5,8 +5,9 @@ use std::time::{Duration, Instant};
 
 use gateway_config::{CompiledListener, Problem};
 use gateway_runtime::{
-    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, Snapshot, SnapshotStore, TLS_UNAVAILABLE,
-    build_server, listener_tls, run_args, startup_warnings, unavailable_capabilities,
+    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, JwksRefresher, Snapshot, SnapshotStore,
+    TLS_UNAVAILABLE, build_server, listener_tls, run_args, startup_warnings,
+    unavailable_capabilities,
 };
 use serde_json::json;
 
@@ -254,6 +255,8 @@ pub fn run(args: &ServeArgs) -> u8 {
         Err(problem) => return fail(args, problem),
     };
     let store = Arc::new(SnapshotStore::new(snapshot));
+    // JWT routes answer 503 jwks_unavailable until the first fetch succeeds.
+    let jwks = JwksRefresher::start(store.load().policies().jwks_sources());
     let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY), tls);
     eprintln!(
         "{}",
@@ -262,6 +265,7 @@ pub fn run(args: &ServeArgs) -> u8 {
     drop(probes);
     spawn_readiness(addresses);
     server.run(run_args());
+    drop(jwks);
     exit::OK
 }
 
```

- [ ] **Step 8: Run the tests**

Run:
```bash
cargo build && git diff Cargo.lock    # one added line: "tokio", in the gateway-runtime dependency list
cargo test --workspace --locked
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration/test_policy.py -q
.venv-e2e/bin/python -m pytest tests/integration -q
```
Expected: 4 policy tests pass; full E2E suite passes (57 tests at this point). Verified in the prototype: with the SNI set to `""` in `fetch_from` (verification off) `test_jwks_fetch_verifies_the_certificate` fails, so it really tests verification.

- [ ] **Step 9: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-runtime apps/gatewayd/src/serve.rs tests/integration/conftest.py tests/integration/jwks_server.py tests/integration/test_policy.py
git commit -m "Refresh JWKS in the background over verified HTTPS

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: JWKS outage, key rotation and rate-limit end-to-end tests

**Files:**
- Modify: `tests/integration/test_policy.py`

**Interfaces:**
- Consumes: everything from Tasks 1–6 (no production code change expected; if one of these tests fails, stop and report rather than adjusting timings).
- Produces: E2E coverage for `max_stale_seconds`, the unknown-`kid` early refresh, `client_ip` and `jwt_subject` limits with `Retry-After`.

- [ ] **Step 1: Append the tests** to `tests/integration/test_policy.py`:

```python
def test_keys_stay_usable_until_max_stale_then_fail_closed(start_gateway, echo, port, jwks, trust, signing_key):
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust, refresh_seconds=1, max_stale_seconds=4)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)
    jwks.stop()
    stopped = time.monotonic()
    # The last fetch was at most ~1.25 s ago: still within max_stale.
    assert get(gw, signing_key.token()).status_code == 200
    r = wait_for(lambda: (resp := get(gw, signing_key.token())).status_code == 503 and resp)
    assert r.json()["code"] == "jwks_unavailable"
    # Cannot fail closed before max_stale minus one refresh interval and tick.
    assert time.monotonic() - stopped >= 2.0


def test_unknown_kid_triggers_an_early_refresh(start_gateway, echo, port, jwks, trust, signing_key):
    # refresh_seconds is an hour: only the unknown-kid trigger can fetch again.
    gw = jwt_gateway(start_gateway, echo, port, jwks, trust, refresh_seconds=3600)
    wait_for(lambda: get(gw, signing_key.token()).status_code == 200)
    fetches = jwks.fetches
    rotated = SigningKey("k2")
    jwks.keys = [signing_key, rotated]
    assert get(gw, rotated.token()).status_code == 401
    wait_for(lambda: get(gw, rotated.token()).status_code == 200)
    assert jwks.fetches == fetches + 1


def test_client_ip_rate_limit(start_gateway, echo, port):
    config = policy_config(port, echo().address, [limit_policy("ip", "client_ip", 1, 5)], ["ip"])
    gw = start_gateway(config)
    started = time.monotonic()
    statuses = [get(gw).status_code for _ in range(12)]
    elapsed = time.monotonic() - started
    allowed = statuses.count(200)
    assert set(statuses) <= {200, 429}
    # At most burst + rate × elapsed (rounded up) requests get through.
    assert 5 <= allowed <= 5 + int(elapsed) + 1
    limited = get(gw)
    if limited.status_code == 429:
        assert limited.json()["code"] == "rate_limited"
        assert int(limited.headers["retry-after"]) >= 1


def test_subject_rate_limits_are_per_subject(start_gateway, echo, port, jwks, trust, signing_key):
    policies = [jwt_policy(jwks.url), limit_policy("per-sub", "jwt_subject", 1, 2)]
    config = policy_config(port, echo().address, policies, ["jwt", "per-sub"])
    gw = start_gateway(config, env=trust)
    alice, bob = signing_key.token("alice"), signing_key.token("bob")
    wait_for(lambda: get(gw, alice).status_code == 200)
    assert 429 in [get(gw, alice).status_code for _ in range(6)]
    assert get(gw, bob).status_code == 200
    # Refused tokens never reach the limiter: no token is 401, not 429.
    assert get(gw).status_code == 401
```

- [ ] **Step 2: Run them**

Run: `cargo build --release --locked -p gatewayd && .venv-e2e/bin/python -m pytest tests/integration/test_policy.py -q`
Expected: 8 passed. Timing assertions are one-sided (upper bounds that only loosen on a slow machine; the one lower bound, 2.0 s before failing closed, is below the earliest possible fail-closed time of about 2.75 s).

- [ ] **Step 3: Prove the outage test is real** — temporarily change `JwksCache::keys` to ignore staleness (`let _ = fetched; Some(Arc::clone(keys))`), rebuild the release binary, run `-k max_stale`: it must FAIL (no 503 within 20 s). Revert with `git checkout crates/gateway-policy/src/jwks.rs`, rebuild, rerun: PASS.

- [ ] **Step 4: Run the whole suite three times**

Run: `for i in 1 2 3; do .venv-e2e/bin/python -m pytest tests/integration -q; done`
Expected: 61 passed each run.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_policy.py
git commit -m "Test JWKS outage, key rotation and rate limits end to end

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Documentation and final verification

**Files:**
- Modify: `README.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes: the behaviour of Tasks 1–7. Every sentence must be true of the code; do not edit the V3 rows or limits, and leave the console rows alone (the U2 branch edits them; resolved at merge).

- [ ] **Step 1: Update the root README**

```diff
diff --git a/README.md b/README.md
index 7933649..bce167a 100644
--- a/README.md
+++ b/README.md
@@ -18,7 +18,8 @@ The repository started from the **v0.4 documentation baseline** in `docs/`. The
 | HTTPS listeners: certificate chain and key loaded and checked at startup (`TLS_UNAVAILABLE` exit 3, `TLS_INVALID` exit 1, before binding); ALPN `h2` + `http/1.1` when `http2` is true | Implemented (V3) |
 | Upstream TLS: SNI = `server_name`, chain and hostname always verified, `ca_file` or the system trust store, ALPN from `backend.protocol`; failures are 502 `upstream_tls` | Implemented (V3) |
 | gRPC (unary, client, server and bidi streaming; status, trailers, `grpc-timeout` and cancellation forwarded), WebSocket, SSE; `timeouts.stream_idle_ms` (default 300000) for streams. gRPC needs an `http2: true` listener (h2c, or h2 via ALPN on HTTPS) and an `HTTP2` backend. WebSocket is HTTP/1.1 `Upgrade: websocket` only: Pingora 0.9.1 forwards no other upgrade (no RFC 8441 WebSocket over HTTP/2) | Implemented (V3) |
-| JWT and local rate limit | Not yet (V4); `serve` refuses routes that bind policies |
+| JWT (RS256): `Authorization: Bearer` validated against the policy's JWKS (`kid` lookup, `iss`, `aud`, `exp`/`nbf`/`iat` with `clock_skew_seconds`, `sub` required); 401 `unauthorized` with `WWW-Authenticate`, 503 `jwks_unavailable` until the JWKS is fetched or once it is older than `max_stale_seconds` | Implemented (V4) |
+| Local rate limit: per-node token bucket per `client_ip` or `jwt_subject` (`rate_per_second`, `burst`); 429 `rate_limited` with `Retry-After` | Implemented (V4) |
 | Lua plugins | Not yet (V5); `serve` refuses routes that bind plugins |
 | Reload and admin socket | Not yet (V6); `admin.socket_path` is reported as a `NOT_ENFORCED` warning at startup |
 | Total request deadline (`timeouts.total_ms`) | Not yet; reported as `NOT_ENFORCED` when greater than 0 |
@@ -52,7 +53,7 @@ target/release/gatewayd explain --config examples/standalone/gateway.json \
 target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
 ```
 
-`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, so `serve` rejects it with `CAPABILITY_UNAVAILABLE` until V4. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM is graceful: Pingora always waits the full 55 s grace period, then up to 5 s to stop, so shutdown takes about 60 s even when idle (a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first). SIGINT stops immediately. SIGQUIT is treated like SIGTERM; listening sockets are never handed to an upgrade socket.
+`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, which `serve` enforces; `gateway-lua.json` binds a Lua plugin, which `serve` rejects with `CAPABILITY_UNAVAILABLE` until V5. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM is graceful: Pingora always waits the full 55 s grace period, then up to 5 s to stop, so shutdown takes about 60 s even when idle (a Kubernetes default `terminationGracePeriodSeconds` of 30 s would send SIGKILL first). SIGINT stops immediately. SIGQUIT is treated like SIGTERM; listening sockets are never handed to an upgrade socket.
 
 ### Startup, readiness and failure behaviour
 
@@ -60,6 +61,7 @@ target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
 - Listener ports are probed and held until just before Pingora binds. A busy or overlapping listener address (for example `0.0.0.0:P` together with `127.0.0.1:P`) fails with `LISTENER_UNAVAILABLE` and exit 3.
 - Once every listener accepts TCP connections, the gateway logs one `{"event":"ready"}` line. If that does not happen within 35 s it fails with `LISTENER_UNAVAILABLE` and exit 3.
 - A panic is fatal (exit 3, one safe log line) only before readiness and on the access-log thread. After readiness a panic drops only its own connection.
+- JWT policies bound to a route fetch their `jwks_url` in the background from startup (one `jwks-refresh` thread): HTTPS with certificate and hostname verification against the system trust store (OpenSSL's `SSL_CERT_FILE`/`SSL_CERT_DIR` apply), 256 KiB body limit, 10 s per fetch. Until the first fetch succeeds those routes answer 503 `jwks_unavailable`. Each fetch logs `jwks_refreshed` or `jwks_refresh_failed` with the policy id and a short reason, never the URL or keys.
 
 ### Known limitations
 
@@ -72,6 +74,9 @@ target/release/gatewayd serve --config examples/standalone/gateway-minimal.json
 - SIGINT stops immediately without draining; only SIGTERM drains.
 - A microsecond race remains between releasing the probe sockets and Pingora's bind. Follow-up: hand the probed file descriptors to Pingora through its `ListenFds` API.
 - Pingora 0.9.1 has no read timeout on HTTP/2 downstream request bodies (h2c, or h2 over TLS); a trickling body holds an in-flight slot until the upstream read timeout fires (`upstream_header_ms`, or `stream_idle_ms` for stream requests).
+- JWT: only RS256 with a `kid` from the configured JWKS; `alg: none`, HMAC and other algorithms, `crit` headers and `typ` other than `JWT`/`at+jwt` are refused. Issuer and keys come only from the policy, never from the token. A route binds at most one JWT policy (`CONFLICTING_POLICIES`). There are no authorization rules yet, so V4 never answers 403.
+- JWKS freshness: keys are refetched every `refresh_seconds`; a failed fetch is retried after `min(refresh_seconds, 5 s)` and the last good keys stay usable until `max_stale_seconds` after they were fetched, then the route fails closed with 503. A token with an unknown `kid` triggers at most one early refetch per 10 s (it is refused meanwhile). Revocation is limited to this: a key removed from the JWKS stays trusted until the next successful fetch.
+- Rate limits are per node and per policy, not a cluster quota: N gateway nodes allow up to N times the configured rate. The JWT policy runs before rate limits, so refused tokens never spend a bucket, and a `jwt_subject` limit needs a JWT policy on the same route (`MISSING_DEPENDENCY`). At most 100 000 keys are tracked per policy; when that is full, only buckets that have refilled completely are evicted, and a new key that finds no room is answered 429 rather than let through.
 - Path hygiene models one level of percent-decoding: `%2e` forms and `;`/`%3b` parameter forms of dot segments are rejected with 400, but double-encoded forms such as `%252e` and backslashes are forwarded raw.
 
 ## Test
```

- [ ] **Step 2: Update the examples README**

```diff
diff --git a/examples/standalone/README.md b/examples/standalone/README.md
index 75eb277..23d6766 100644
--- a/examples/standalone/README.md
+++ b/examples/standalone/README.md
@@ -1,6 +1,6 @@
 # Contoh standalone
 
-Konfigurasi JSON sudah dapat diperiksa dengan `gatewayd check` dan digunakan oleh `gatewayd explain` untuk pemilihan route offline. Runtime produksi yang menerapkan policy belum tersedia. Contoh menargetkan loopback HTTP dan Service echo di port 9000. Route /api mengonfigurasi limit lokal 100 request/detik dengan burst 200. Ini bukan konfigurasi benchmark tanpa policy.
+Konfigurasi JSON sudah dapat diperiksa dengan `gatewayd check` dan digunakan oleh `gatewayd explain` untuk pemilihan route offline. `gatewayd serve` menerapkan policy JWT dan limit lokal sejak V4. Contoh menargetkan loopback HTTP dan Service echo di port 9000. Route /api mengonfigurasi limit lokal 100 request/detik dengan burst 200. Ini bukan konfigurasi benchmark tanpa policy.
 
 Contoh Lua menyelesaikan plugin_root relatif terhadap lokasi file konfigurasi. Bundle add-header hanya mengubah header x-gateway. Direktori /run/gateway harus disiapkan operator/installer sebelum runtime dimulai; untuk pengembangan non-root ubah admin.socket_path ke direktori yang dapat ditulis.
 
@@ -14,9 +14,9 @@ Contoh saat ini tetap sesuai schema V1. Konsep UI v2 menggunakan echo-route/echo
 
 Lihat [PRD terbaru](../../docs/PRD.md), [UI/UX](../../docs/ui/WEB_CONSOLE_DESIGN.md), [palette/font/design system](../../docs/ui/DESIGN_SYSTEM.md) dan [rencana implementasi](../../docs/IMPLEMENTATION_PLAN.md). Requirement baru masih planned.
 
-## gateway-minimal.json — contoh yang dapat di-`serve` (V3)
+## gateway-minimal.json — contoh yang dapat di-`serve` (V4)
 
-`gatewayd serve` pada V3 menjalankan konfigurasi tanpa policy dan plugin, termasuk listener HTTPS dan upstream TLS. `gateway-minimal.json` adalah contoh yang dapat di-`serve`: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. Contoh lain tetap valid untuk `check`/`explain`, tetapi `serve` menolaknya dengan `CAPABILITY_UNAVAILABLE` sampai V4 (policy) dan V5 (Lua). Field `admin`, `telemetry` dan `timeouts.total_ms` dilaporkan sebagai `NOT_ENFORCED` saat startup. File sertifikat, kunci dan `ca_file` dibaca saat startup: file yang tidak ada atau tidak bisa dibaca menghasilkan `TLS_UNAVAILABLE` (exit 3); PEM rusak, kunci yang tidak cocok atau sertifikat listener kedaluwarsa menghasilkan `TLS_INVALID` (exit 1).
+`gatewayd serve` pada V4 menjalankan konfigurasi tanpa plugin, termasuk listener HTTPS, upstream TLS, policy JWT (RS256) dan limit lokal. `gateway-minimal.json` adalah contoh yang dapat di-`serve`: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. Contoh lain tetap valid untuk `check`/`explain`, `gateway.json` dan `gateway-jwt.json` juga dapat di-`serve`; route JWT menjawab 503 `jwks_unavailable` sampai `jwks_url` berhasil diambil (domain example.test pada contoh tidak dapat dihubungi). `gateway-lua.json` ditolak `serve` dengan `CAPABILITY_UNAVAILABLE` sampai V5 (Lua). Field `admin`, `telemetry` dan `timeouts.total_ms` dilaporkan sebagai `NOT_ENFORCED` saat startup. File sertifikat, kunci dan `ca_file` dibaca saat startup: file yang tidak ada atau tidak bisa dibaca menghasilkan `TLS_UNAVAILABLE` (exit 3); PEM rusak, kunci yang tidak cocok atau sertifikat listener kedaluwarsa menghasilkan `TLS_INVALID` (exit 1).
 
 Saat startup, port listener diperiksa dan ditahan sampai tepat sebelum Pingora melakukan bind. Alamat listener yang sudah dipakai atau saling tumpang tindih (misalnya 0.0.0.0:P bersama 127.0.0.1:P) gagal dengan `LISTENER_UNAVAILABLE` dan exit code 3. Setelah semua listener menerima koneksi TCP, gateway mencatat satu baris `{"event":"ready"}` (maksimal 35 detik; jika tidak, `LISTENER_UNAVAILABLE` dan exit code 3).
 
```

- [ ] **Step 3: Full verification**

Run:
```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
git diff main --stat -- contracts apps/web-console    # must be empty
```
Expected: all clean and green; 61 E2E passed; no contract or console change. CI (`.github/workflows/rust.yml`) is unchanged and runs the same steps on Linux amd64 and arm64.

- [ ] **Step 4: Commit**

```bash
git add README.md examples/standalone/README.md
git commit -m "Document V4 JWT and rate-limit enforcement and limits

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## Self-review against the spec

- §1 order/pipeline/contract/crypto: Global Constraints; Tasks 4–5 (order JWT → limits, step placement), Task 2 (no schema change; only lock entry), library decisions (OpenSSL only).
- §2 shared contract: Task 5 (`policy_step.rs`, gate lifts only policies, warning wording), Task 8 (README rows), `explain` untouched (still static).
- §3.1 JWT: Task 4 `validate`/`bearer_token` + tests (alg none, HS256 key confusion, forged signature, wrong iss/aud, exp/nbf/iat skew boundaries, typ, crit, kid, sub, malformed, length); 401 + `WWW-Authenticate` in `Rejection::headers`; identity attached in Task 5 (`ctx.identity`, `jwt_policy` log field); no token/claim echo (E2E asserts `bad not in r.text`).
- §3.2 JWKS: Task 1 (URL rules), Task 3 (parse limits, freshness, early refresh rate limit), Task 6 (verified HTTPS fetch, prefetch at startup, 503 before first fetch, retry, singleflight by one task per policy), Task 7 (outage, rotation), Task 8 (revocation limit documented).
- §3.3 rate limit: Task 2 (bucket, bound B + r×t, concurrency, bounded keys, never evicts non-full), Task 1 (`jwt_subject` needs JWT), Task 4 (subject only after JWT), Task 7 (429 + Retry-After E2E), Task 8 (per-node statement).
- §3.4 testing: all listed unit and E2E cases are present; the local HTTPS JWKS uses the `pki.py` test CA.
- §5/§6: out-of-scope items not implemented; done = Task 8 verification + CI.
- Controller note (V6 shape): prepare step `PolicySet::new` in `Snapshot::prepare`, snapshot-held `Arc<PolicySet>`, per-id fingerprint, `JwksRefresher` with `stop()`.
- Placeholders: none. Type names are consistent across tasks (`PolicySet`, `JwksSource`, `Rejection`, `Identity`, `JwksRefresher`, `parse_jwks_url`, `JwksUrl`).
