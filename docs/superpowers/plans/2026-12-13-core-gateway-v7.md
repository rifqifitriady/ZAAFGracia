# Core gateway V7: observability and resource protection — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give `gatewayd serve` a Prometheus `/metrics` endpoint, a schema-1 JSON access log driven by `telemetry.log_level`, a best-effort `timeouts.total_ms` deadline and bounded resource use, built on a small "seam" change that V6 reuses.

**Architecture:** Task 1 (the seam) lands on `main` on its own with no behaviour change: stub `lifecycle`/`deadline` checks in the body filters, `start_admin()`/`start_telemetry()` stubs in `serve`, a `ServerHooks` parameter for `build_server`, warnings split by owner, `events.rs` with a no-op `Telemetry` trait, and conftest fixtures without fixed ports or paths. The rest adds a Pingora-free leaf crate `gateway-telemetry` (one `Observation` per request feeding an in-house metrics registry and the access-log line, plus a one-thread `/metrics` server) and wires it into the proxy in clearly delimited hunks so it applies on top of V4 (JWT, rate limit) and V5 (Lua).

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (OpenSSL), `serde_json`, `log` 0.4 (already locked; `std` feature), Python 3 pytest E2E with `httpx`.

**Timing:** V7 is built only after the V4 and V5 branches have merged to `main`. This plan was prototyped against `main` at `492d819` (V3 + specs). Every change to `proxy.rs`, `server.rs`, `serve.rs` and `capability.rs` is given as small hunks with their anchors; V4/V5 lines around them stay as they are. Where an anchor moved, place the hunk by meaning and say so in the report. Task 8 is the only task that names V4/V5 types; it starts by checking them in the merged code.

## Global Constraints

- Toolchain and pins as on `main`: Rust `1.99.1`; `pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }`; `Cargo.lock` committed; CI uses `--locked`. No new crate is added to `Cargo.lock`: the only lock changes are the new `gateway-telemetry` package entry and new dependency edges (`gateway-runtime` → `gateway-telemetry`, `log`; `gatewayd` → `gateway-telemetry`). The first build after adding the crate runs without `--locked`; every later command uses `--locked`.
- Build prerequisites for every `cargo` command (macOS): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake`.
- No schema change. `telemetry.metrics_address`, `telemetry.log_level`, `timeouts.*`, route `total_timeout_ms` and `limits.*` already exist. No console contract regeneration.
- Metrics: Prometheus text format 0.0.4, in-house registry, no new dependency. `GET /metrics` only (other methods 405 with `Allow: GET`, other paths 404), no authentication, one connection at a time, 2 s read/write timeout per connection, request head at most 8 KiB. A non-loopback address logs a `METRICS_EXPOSED` warning. Bind failure is fatal: exit 3, code `METRICS_UNAVAILABLE`, pointer `/spec/telemetry/metrics_address`. The bound address is part of the readiness probe.
- Metric names use the prefix `gatewayd_` (process metrics keep the Prometheus names `process_resident_memory_bytes`, `process_open_fds`, read from `/proc` at scrape time; absent where `/proc` does not exist).
- Cardinality: labels are configuration ids or closed enums only; an unmatched request has route label `_none`; at most 1024 labelled series (`MAX_SERIES`), new label sets beyond it are counted under `_other`; `Metrics::retain_routes` prunes removed routes (V6 calls it after a reload). Never a path, query, IP, token or subject as a label.
- Access log: one JSON line per request on the existing access-log queue (capacity 4096, drops counted). Fields: `schema` (1), `ts_ms`, `request_id`, `generation`, `listener_id`, `protocol`, `tls`, `client_ip`, `method`, `path`, `route_id`, `backend_id`, `upstream`, `status`, `upstream_status`, `error`, `duration_ms`, `upstream_ms`, `stage_ms.pre_upstream`, `bytes_in`, `bytes_out`, `jwt_policy`, `policy`, `plugin`, `deadline_exceeded`; `path_truncated: true` when the path was cut; `stream` at `debug`. `path` is `Uri::path` (never the query) cut at 512 bytes on a character boundary. No headers, query or body. `redaction.rs` is the single place that builds loggable request strings.
- `log_level`: `error` = gateway-generated 5xx only; `warn` = also every response outside 2xx/3xx and requests without a response, and warn events; `info` = every request (default); `debug` = adds diagnostics (`stream` field, Pingora's own warnings/errors as `{"event":"pingora","level","target"}` lines without message text). `starting` and `ready` are never filtered.
- `client_ip` is logged; the README states it is personal data (PRD NFR-08) and that retention is the operator's job.
- `total_ms`: effective deadline = route `total_timeout_ms`, else `timeouts.total_ms`; 0 = off; non-stream requests only (WebSocket/SSE/gRPC keep `stream_idle_ms`). Best effort on Pingora 0.9.1, no Pingora patch: connect, total-connection, upstream read and downstream write timeouts are shortened to the remaining time; the deadline is checked in `request_body_filter`, in `response_filter` (before headers: 504 `deadline_exceeded`) and in `response_body_filter` (after commit: error, connection closed, logged with `deadline_exceeded: true`). Overshoot: a stall after the first response chunk can last up to `upstream_header_ms`. The README states the overshoot.
- The `NOT_ENFORCED` warnings for `/spec/telemetry/metrics_address`, `/spec/telemetry/log_level`, `/spec/timeouts/total_ms` and `/spec/routes/N/total_timeout_ms` are removed (Task 4 removes the first two, Task 5 the deadline ones). The admin-socket warning stays (V6 owns it).
- Resource protection: `max_in_flight` 503 `overloaded`, counted in `gatewayd_overload_rejections_total`; header/body caps unchanged and counted through `requests_total{error}`; slow client bounded by the downstream write timeout (`stream_idle_ms` for streams, else `idle_ms` shortened by the deadline); slow upstream bounded by `total_ms` plus existing timeouts; every queue bounded; log or collector failure never changes readiness.
- Secrets never appear in stderr or `/metrics`; a canary E2E test covers `authorization`, `x-api-key`, `cookie`, query and body.
- Tests: E2E tests must fail when the behaviour breaks (Tasks 5–6 include a mutation check) and stay robust on slow Linux arm64 CI (assert outcomes with generous upper bounds, poll instead of sleeping fixed times). No test reserves a port by binding and closing it for the metrics endpoint: tests use `metrics_address: "127.0.0.1:0"` and read the bound address from the `starting` event.
- Commit messages end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Add only the files a task names; never `git add -A`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/`.

## Pingora 0.9.1 facts this plan relies on

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/`.

- `ServeHttp` exists (`pingora-core-0.9.1/src/apps/http_app.rs:32-41`, blanket `HttpServerApp` impl at `:46`, keep-alive forced to 60 s at `:72-76`; services via `services/listening.rs:60` `Service::new` and `:135` `add_tcp`). Pingora binds such a service asynchronously in a runtime task when the server runs. This plan does **not** use it for `/metrics` (decision 1 below).
- Downstream write timeout: `Session::set_write_timeout` works for H1 and H2 (`pingora-core-0.9.1/src/protocols/http/server.rs:401-408`); the default is none (`protocols/http/v1/server.rs:190`, `protocols/http/v2/server.rs:500`), so a client that stops reading holds its request forever today.
- `set_min_send_rate` is H1-only, a no-op for H2, subrequests and custom sessions (`protocols/http/server.rs:455-462`). Not used (decision 5).
- `set_read_timeout` is a no-op for H2 (`protocols/http/server.rs:379-386`).
- `response_body_filter` is synchronous and returns `Result<Option<Duration>>` (`pingora-proxy-0.9.1/src/proxy_trait.rs:472-482`); an `Err` propagates with `?` (`proxy_h1.rs:976`, `:994`; `proxy_h2.rs:981`) to the final error path: `fail_to_proxy` (`lib.rs:1347`), then `finish` → `logging(session, Some(&e), ctx)` (`lib.rs:521-533`). Our `fail_to_proxy` returns `can_reuse_downstream: false`, so the connection is closed.
- `logging(&self, session: &mut Session, e: Option<&Error>, ctx: &mut Self::CTX)` (`proxy_trait.rs:507`). `upstream_response_filter(&self, session, &mut ResponseHeader, ctx)` is async and runs only for upstream responses (`proxy_trait.rs:374-380`).
- Byte counters: `Session::body_bytes_sent()` / `body_bytes_read()` (`protocols/http/server.rs:827`, `:837`); TLS: `digest()` (`:847`) → `Digest::ssl_digest` (`protocols/digest.rs:31`); `is_http2()` (`:85`).
- Accept loop: on an accept error Pingora logs `Accept() failed` and, for `errno 24` (EMFILE), sleeps 1 s before the next accept; it never exits (`services/listening.rs:254-268`).
- Pingora logs through the `log` crate (`error!` with `request_summary`, i.e. method, path and host, at `pingora-proxy-0.9.1/src/lib.rs:1349-1356`). `gatewayd` installs no logger today, so those lines are discarded.
- `ErrorType::Custom(&'static str)` exists (`pingora-error-0.9.1/src/lib.rs:144`).

## Plan decisions beyond the spec text

Reviewers should check these against the spec, not treat them as defects:

1. **`/metrics` is served by one dedicated std thread, not a Pingora `ServeHttp` service.** The spec says "a Pingora `ServeHttp` service" but also "one connection at a time, 2 s timeout" and "bind failure is fatal". A Pingora service binds asynchronously inside a runtime task (the startup-panic path V2 had to contain) and serves connections concurrently with a forced 60 s keep-alive. A std `TcpListener` bound synchronously at startup gives an immediate, clean `METRICS_UNAVAILABLE` exit 3, exactly one connection at a time with 2 s timeouts, and the real bound address for port 0. `ServerHooks::extra_services` (seam) stays available for later services.
2. **`metrics_address` may use port 0** (a free port); the bound address is reported in the `starting` event. Tests rely on it so that no test reserves the metrics port by bind-and-drop.
3. **The metrics endpoint is bound after `Snapshot::prepare`** (still before the listeners are released to Pingora), not with the listener probes, so existing tests of prepare-time errors (`ENDPOINT_UNRESOLVED`, `TLS_INVALID` on `ca_file`) never depend on port 9090 of the examples.
4. **`check` does not validate `metrics_address`** (no `gateway-config` change); `serve` reports an unparsable address as `INVALID_ADDRESS` at `/spec/telemetry/metrics_address`, exit 1.
5. **`min_send_rate` is not set.** There is no configuration for it and Pingora applies it to H1 only; the per-write downstream write timeout bounds slow clients on both protocols.
6. **Downstream write timeout:** `stream_idle_ms` for stream requests; otherwise `idle_ms`, shortened to what is left of the total deadline.
7. **`starting` and `ready` are never filtered** by `log_level` (`emit_lifecycle`); supervisors and tests wait for them. Startup warnings stay unfiltered as today.
8. **Pingora's own log lines** are emitted only at `log_level: debug`, as `{"level","event":"pingora","target"}` without the message, through the bounded access-log queue.
9. **`Telemetry` gains default no-op methods** `observe`, `stream_started` and `retained_generations` in Task 4; V6 still only needs the seam methods.
10. **Warning order:** after the seam, `startup_warnings` lists admin, then telemetry/deadline, then the rest (listener `tls`, unbound policies/plugins). Before, listener `tls` warnings came before the deadline ones.
11. A 504 caused by a timeout that the deadline shortened is reported as `deadline_exceeded`, not `upstream_timeout`.

## File map

| File | Responsibility | Task |
|---|---|---|
| `crates/gateway-runtime/src/{lifecycle,deadline,events}.rs` (new) | Seam stubs; `Deadline` filled in Task 5; event levels and `Telemetry` extended in Task 4 | 1, 4, 5 |
| `crates/gateway-runtime/src/{proxy,server,capability,lib}.rs`, `apps/gatewayd/src/serve.rs` | Wiring hunks | 1, 4, 5, 6, 8 |
| `tests/integration/conftest.py` | Per-test admin socket path, metrics port 0, `metrics()`/`event()` helpers, config knobs | 1, 4 |
| `crates/gateway-telemetry/src/{lib,observation,redaction,metrics,logs}.rs` (new crate) | `Observation`, registry, access line, levels, redaction | 2 |
| `crates/gateway-telemetry/src/server.rs` | `/metrics` thread | 3 |
| `crates/gateway-runtime/src/{telemetry,pingora_log}.rs` (new) | `GatewayTelemetry`, Pingora log sink | 4 |
| `tests/integration/upstreams.py` | `/api/drip`, `/api/big` | 5, 6 |
| `tests/integration/test_telemetry.py` (new) | Metrics, access log, levels, canary, startup failures | 4 |
| `tests/integration/test_overload.py` (new) | Deadline, overload, slow client, unread stderr, EMFILE | 5, 6 |
| `tests/performance/baseline.py` (new) | NFR-02/03 load run (not in CI) | 7 |
| V4/V5 files (`policy_step.rs`, `gateway-policy` JWKS cache, `gateway-lua` pool) | Outcome and gauge hookup | 8 |
| `README.md` | Status rows, limits, runbook notes | 9 |

---

### Task 1: The seam (no behaviour change)

**Files:**
- Create: `crates/gateway-runtime/src/lifecycle.rs`, `crates/gateway-runtime/src/deadline.rs`, `crates/gateway-runtime/src/events.rs`
- Modify: `crates/gateway-runtime/src/{capability,server,proxy,lib}.rs`, `apps/gatewayd/src/serve.rs`, `tests/integration/conftest.py`, `crates/gateway-runtime/tests/runtime.rs`

**Interfaces:**
- Consumes: today's `startup_warnings`, `build_server(store, log, tls)`, `GatewayProxy`, `RequestCtx`, serve's startup sequence (on `main` after V4/V5).
- Produces (V6a and V7 build on these):
  - `gateway_runtime::{Lifecycle, Deadline, Level, Telemetry, NoTelemetry, emit, ServerHooks, admin_warnings, telemetry_warnings}`.
  - `Lifecycle::check_chunk(&self) -> pingora::Result<()>` and `Deadline::{none(), check(&self) -> pingora::Result<()>}`, both called at the top of `request_body_filter` and `response_body_filter`.
  - `trait Telemetry: Send + Sync { fn reload_result(&self, &'static str) {} fn state_reset(&self, &'static str, &str) {} fn generation_drained(&self, u64) {} }`.
  - `pub struct ServerHooks { pub telemetry: Arc<dyn Telemetry>, pub extra_services: Vec<Box<dyn ServiceWithDependents>> }` with `Default`, and `build_server(store, log, tls, hooks: ServerHooks)`.
  - In `serve.rs`: `fn start_admin(&CompiledConfig) -> Result<(), Problem>` and `fn start_telemetry(&CompiledConfig) -> Result<Arc<dyn Telemetry>, Problem>`, both called once, right after the snapshot is prepared.
  - conftest: `admin_socket_path() -> str` (fresh 0700 directory under `/tmp`, removed at exit) and `METRICS_ADDRESS = "127.0.0.1:0"`.

- [ ] **Step 1: Write the failing test**

In `crates/gateway-runtime/tests/runtime.rs`, extend the `use gateway_runtime::{…}` list with `admin_warnings` and `telemetry_warnings`, and add after `warnings_name_every_unapplied_setting`:

```rust
#[test]
fn warnings_are_split_by_owner() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["timeouts"]["total_ms"] = json!(30000);
    let config = compile(&doc);
    assert_eq!(
        pointers(&admin_warnings(&config)),
        ["/spec/admin/socket_path"]
    );
    assert_eq!(
        pointers(&telemetry_warnings(&config)),
        [
            "/spec/telemetry/metrics_address",
            "/spec/telemetry/log_level",
            "/spec/timeouts/total_ms",
        ]
    );
}
```

- [ ] **Step 2: Run it to verify it fails**

Run: `cargo test --locked -p gateway-runtime --test runtime warnings_are_split_by_owner`
Expected: compile error, `admin_warnings` / `telemetry_warnings` not found.

- [ ] **Step 3: Split the warnings in `capability.rs`**

Replace the body of `startup_warnings` with the three-way split below. `admin_warnings` and `telemetry_warnings` take exactly the lines shown. `other_warnings` takes **every remaining line of today's `startup_warnings` verbatim**: listener `tls` on an HTTP listener, and the policy and plugin warnings as V4/V5 left them. The code here shows the `main@492d819` versions of those lines; if V4/V5 changed their wording or conditions, keep theirs.

```rust
/// Configured values that are accepted but not applied yet.
pub fn startup_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let mut warnings = admin_warnings(config);
    warnings.extend(telemetry_warnings(config));
    warnings.extend(other_warnings(config));
    warnings
}

/// Admin socket settings this build does not apply (owned by V6).
pub fn admin_warnings(_config: &CompiledConfig) -> Vec<Problem> {
    vec![Problem::new(
        NOT_ENFORCED,
        "/spec/admin/socket_path",
        "the admin socket is not opened by this build (planned for V6)",
    )]
}

/// Telemetry and deadline settings this build does not apply (owned by V7).
pub fn telemetry_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = vec![
        Problem::new(
            NOT_ENFORCED,
            "/spec/telemetry/metrics_address",
            "the metrics endpoint is not opened by this build (planned for V7)",
        ),
        Problem::new(
            NOT_ENFORCED,
            "/spec/telemetry/log_level",
            "log_level is not applied yet (planned for V7); one access log line is written per request",
        ),
    ];
    if spec.timeouts.total_ms > 0 {
        warnings.push(Problem::new(NOT_ENFORCED, "/spec/timeouts/total_ms", "the total request deadline is not enforced yet; connect, upstream header and idle timeouts are"));
    }
    for (i, r) in spec.routes.iter().enumerate() {
        if r.total_timeout_ms.is_some_and(|t| t > 0) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/routes/{i}/total_timeout_ms"),
                "the total request deadline is not enforced yet",
            ));
        }
    }
    warnings
}

/// Everything else: TLS on plain listeners, unbound policies and plugins.
fn other_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = Vec::new();
    for (i, l) in spec.listeners.iter().enumerate() {
        if l.protocol == ListenerProtocol::Http && l.tls.is_some() {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/listeners/{i}/tls"),
                "tls is ignored because the listener protocol is HTTP",
            ));
        }
    }
    for i in 0..spec.policies.len() {
        warnings.push(Problem::new(
            NOT_ENFORCED,
            format!("/spec/policies/{i}"),
            "policy is defined but not bound to any route and is not loaded",
        ));
    }
    for i in 0..spec.plugins.len() {
        warnings.push(Problem::new(
            NOT_ENFORCED,
            format!("/spec/plugins/{i}"),
            "plugin is defined but not bound to any route and is not loaded",
        ));
    }
    warnings
}
```

- [ ] **Step 4: Add the three seam modules**

`crates/gateway-runtime/src/lifecycle.rs`:

```rust
//! Per-request lifecycle checks owned by the reload work (V6).
//!
//! The seam only reserves the place: `check_chunk` runs before every request
//! and response body chunk, so V6 can end requests pinned to a generation
//! whose drain deadline has passed without touching `proxy.rs` again.

use pingora::Result;

/// Lifecycle state of one request. The seam version never ends a request.
#[derive(Debug, Default)]
pub struct Lifecycle;

impl Lifecycle {
    /// Called before each request and response body chunk.
    pub fn check_chunk(&self) -> Result<()> {
        Ok(())
    }
}
```

`crates/gateway-runtime/src/deadline.rs`:

```rust
//! Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`).
//!
//! The seam only reserves the place: `check` runs before every request and
//! response body chunk. V7 arms the deadline in `request_filter`.

use std::time::Instant;

use pingora::Result;

/// The deadline of one request; `None` means no deadline applies.
#[derive(Debug, Default)]
pub struct Deadline {
    at: Option<Instant>,
}

impl Deadline {
    /// No deadline: `check` always passes.
    pub fn none() -> Self {
        Self { at: None }
    }

    /// Called before each request and response body chunk.
    pub fn check(&self) -> Result<()> {
        let _ = self.at;
        Ok(())
    }
}
```

`crates/gateway-runtime/src/events.rs`:

```rust
//! One place that writes gateway events (one JSON line on stderr each), and
//! the hook the reload work (V6) reports through without depending on the
//! telemetry work (V7).

use serde_json::{Map, Value};

/// Severity of an event line.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    Error,
    Warn,
    Info,
    Debug,
}

impl Level {
    pub fn as_str(self) -> &'static str {
        match self {
            Level::Error => "error",
            Level::Warn => "warn",
            Level::Info => "info",
            Level::Debug => "debug",
        }
    }
}

/// Writes `{"level": .., "event": .., ..fields}` as one line on stderr.
/// `fields` must be a JSON object; other values are ignored.
pub fn emit(level: Level, event: &str, fields: Value) {
    eprintln!("{}", line(level, event, fields));
}

fn line(level: Level, event: &str, fields: Value) -> Value {
    let mut map = Map::new();
    map.insert("level".into(), Value::from(level.as_str()));
    map.insert("event".into(), Value::from(event));
    if let Value::Object(fields) = fields {
        for (key, value) in fields {
            map.entry(key).or_insert(value);
        }
    }
    Value::Object(map)
}

/// Receives runtime facts that end up as metrics or events. Every method has
/// a no-op default so callers never depend on which build implements it.
pub trait Telemetry: Send + Sync {
    /// A reload finished; `result` is a closed set (`ok`, `invalid`,
    /// `restart_required`, `timeout`, `internal`).
    fn reload_result(&self, _result: &'static str) {}
    /// Per-config state of `kind` (`rate_limit`, `jwks`, `lua_pool`) with
    /// this id was reset by a reload.
    fn state_reset(&self, _kind: &'static str, _id: &str) {}
    /// Every request pinned to `generation` has finished.
    fn generation_drained(&self, _generation: u64) {}
}

/// The `Telemetry` used when nothing is wired in.
#[derive(Debug, Default, Clone, Copy)]
pub struct NoTelemetry;

impl Telemetry for NoTelemetry {}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn event_lines_carry_level_event_and_fields() {
        let value = line(Level::Info, "ready", json!({ "listeners": 2 }));
        assert_eq!(
            value,
            json!({ "level": "info", "event": "ready", "listeners": 2 })
        );
    }

    #[test]
    fn fields_cannot_override_level_or_event() {
        let value = line(Level::Warn, "x", json!({ "level": "debug", "event": "y" }));
        assert_eq!(value["level"], "warn");
        assert_eq!(value["event"], "x");
    }

    #[test]
    fn levels_order_from_most_to_least_severe() {
        assert!(
            Level::Error < Level::Warn && Level::Warn < Level::Info && Level::Info < Level::Debug
        );
    }
}
```

In `crates/gateway-runtime/src/lib.rs`, add `mod deadline;`, `mod events;` and `mod lifecycle;` in alphabetical order. Replace the `pub use capability::{…}` and `pub use server::{…}` lines, and add three re-exports, so `lib.rs` contains:

```rust
pub use capability::{
    CAPABILITY_UNAVAILABLE, NOT_ENFORCED, admin_warnings, startup_warnings, telemetry_warnings,
    unavailable_capabilities,
};
pub use deadline::Deadline;
pub use events::{Level, NoTelemetry, Telemetry, emit};
pub use lifecycle::Lifecycle;
pub use server::{
    GRACE_PERIOD_SECONDS, NoUpgradeShutdown, SHUTDOWN_TIMEOUT_SECONDS, ServerHooks, build_server,
    run_args,
};
```

Keep any re-exports V4/V5 added, such as the `policy_step` and `plugin_step` items.

- [ ] **Step 5: Wire the stubs**

`crates/gateway-runtime/src/server.rs`: apply this diff, taken from the prototype against `main@492d819`:

```diff
diff --git a/crates/gateway-runtime/src/server.rs b/crates/gateway-runtime/src/server.rs
index 80bfbce..984b0b5 100644
--- a/crates/gateway-runtime/src/server.rs
+++ b/crates/gateway-runtime/src/server.rs
@@ -9,7 +9,10 @@ use pingora::server::UnixShutdownSignalWatch;
 use pingora::server::configuration::ServerConf;
 use pingora::server::{RunArgs, Server, ShutdownSignal, ShutdownSignalWatch};
 
+use pingora::services::ServiceWithDependents;
+
 use crate::access_log::AccessLog;
+use crate::events::{NoTelemetry, Telemetry};
 use crate::limits::InFlight;
 use crate::proxy::GatewayProxy;
 use crate::snapshot::SnapshotStore;
@@ -20,6 +23,22 @@ use crate::snapshot::SnapshotStore;
 pub const GRACE_PERIOD_SECONDS: u64 = 55;
 pub const SHUTDOWN_TIMEOUT_SECONDS: u64 = 5;
 
+/// What `serve` plugs into the server besides the listeners: the telemetry
+/// sink every proxy reports to, and any extra Pingora services.
+pub struct ServerHooks {
+    pub telemetry: Arc<dyn Telemetry>,
+    pub extra_services: Vec<Box<dyn ServiceWithDependents>>,
+}
+
+impl Default for ServerHooks {
+    fn default() -> Self {
+        Self {
+            telemetry: Arc::new(NoTelemetry),
+            extra_services: Vec::new(),
+        }
+    }
+}
+
 /// Builds a Pingora server with one proxy service per configured listener.
 /// `tls` comes from `listener_tls` (same order as the listeners; `Some` for
 /// HTTPS listeners). Sockets are bound when the server runs.
@@ -27,6 +46,7 @@ pub fn build_server(
     store: Arc<SnapshotStore>,
     log: AccessLog,
     tls: Vec<Option<TlsSettings>>,
+    hooks: ServerHooks,
 ) -> Server {
     let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
     let conf = ServerConf {
@@ -66,6 +86,7 @@ pub fn build_server(
         }
         server.add_service(service);
     }
+    server.add_services(hooks.extra_services);
     server
 }
 
```

`crates/gateway-runtime/src/proxy.rs`: apply this diff. It adds the two imports, the two `RequestCtx` fields and their `new_ctx` values, the two checks at the top of `request_body_filter` (before the `was_upgraded` early return, so V6's drain also covers WebSocket frames), and a new `response_body_filter`. The V4/V5 fields and steps stay where they are.

```diff
diff --git a/crates/gateway-runtime/src/proxy.rs b/crates/gateway-runtime/src/proxy.rs
index 6925803..18f8d03 100644
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -15,6 +15,8 @@ use pingora::{Error, ErrorSource, ErrorType, Result};
 use serde_json::json;
 
 use crate::access_log::AccessLog;
+use crate::deadline::Deadline;
+use crate::lifecycle::Lifecycle;
 use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
 use crate::snapshot::{Snapshot, SnapshotStore};
 
@@ -56,6 +58,10 @@ pub struct RequestCtx {
     body_bytes: u64,
     /// The request opens a long-lived stream (see `is_stream_request`).
     stream: bool,
+    /// Reload drain checks (V6).
+    lifecycle: Lifecycle,
+    /// Total request deadline (V7).
+    deadline: Deadline,
     _permit: Option<InFlightPermit>,
 }
 
@@ -77,6 +83,8 @@ impl ProxyHttp for GatewayProxy {
             body_limit,
             body_bytes: 0,
             stream: false,
+            lifecycle: Lifecycle,
+            deadline: Deadline::none(),
             _permit: None,
         }
     }
@@ -140,6 +148,8 @@ impl ProxyHttp for GatewayProxy {
         _end_of_stream: bool,
         ctx: &mut RequestCtx,
     ) -> Result<()> {
+        ctx.lifecycle.check_chunk()?;
+        ctx.deadline.check()?;
         // After a 101 the bytes are WebSocket frames, not a request body.
         if session.was_upgraded() {
             return Ok(());
@@ -221,6 +231,18 @@ impl ProxyHttp for GatewayProxy {
         response.insert_header("x-request-id", ctx.request_id.as_str())
     }
 
+    fn response_body_filter(
+        &self,
+        _session: &mut Session,
+        _body: &mut Option<Bytes>,
+        _end_of_stream: bool,
+        ctx: &mut RequestCtx,
+    ) -> Result<Option<Duration>> {
+        ctx.lifecycle.check_chunk()?;
+        ctx.deadline.check()?;
+        Ok(None)
+    }
+
     fn fail_to_connect(
         &self,
         _session: &mut Session,
```

`apps/gatewayd/src/serve.rs`: apply this diff. It switches `starting`/`ready` to `emit`, adds the `start_admin`/`start_telemetry` stubs, and calls them once, right after the snapshot is fully prepared. After V4/V5, "fully prepared" means after their policy and plugin preparation steps (for example `with_plugins`) and before `SnapshotStore::new`. The output lines stay byte-identical: `serde_json`'s map is sorted, as it was before.

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
index 208a9d5..7aa1e87 100644
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -3,10 +3,11 @@ use std::sync::Arc;
 use std::sync::atomic::{AtomicBool, Ordering};
 use std::time::{Duration, Instant};
 
-use gateway_config::{CompiledListener, Problem};
+use gateway_config::{CompiledConfig, CompiledListener, Problem};
 use gateway_runtime::{
-    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, Snapshot, SnapshotStore, TLS_UNAVAILABLE,
-    build_server, listener_tls, run_args, startup_warnings, unavailable_capabilities,
+    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, Level, NoTelemetry, ServerHooks, Snapshot,
+    SnapshotStore, TLS_UNAVAILABLE, Telemetry, build_server, emit, listener_tls, run_args,
+    startup_warnings, unavailable_capabilities,
 };
 use serde_json::json;
 
@@ -158,9 +159,10 @@ fn spawn_readiness(addresses: Vec<SocketAddr>) {
         .name("readiness".into())
         .spawn(move || {
             if wait_for_listeners(&addresses, READY_TIMEOUT) {
-                eprintln!(
-                    "{}",
-                    json!({ "level": "info", "event": "ready", "listeners": addresses.len() })
+                emit(
+                    Level::Info,
+                    "ready",
+                    json!({ "listeners": addresses.len() }),
                 );
                 FATAL.store(false, Ordering::SeqCst);
             } else {
@@ -195,6 +197,17 @@ fn exit_code(problem: &Problem) -> u8 {
     }
 }
 
+/// Opens the admin socket (V6). The seam opens nothing.
+fn start_admin(_config: &CompiledConfig) -> Result<(), Problem> {
+    Ok(())
+}
+
+/// Starts metrics and log-level handling (V7) and returns the telemetry sink
+/// the proxies report to. The seam starts nothing.
+fn start_telemetry(_config: &CompiledConfig) -> Result<Arc<dyn Telemetry>, Problem> {
+    Ok(Arc::new(NoTelemetry))
+}
+
 fn fail(args: &ServeArgs, problem: Problem) -> u8 {
     let code = exit_code(&problem);
     output::problems(args.output, &[problem]);
@@ -253,11 +266,25 @@ pub fn run(args: &ServeArgs) -> u8 {
         Ok(snapshot) => snapshot,
         Err(problem) => return fail(args, problem),
     };
+    // Admin and telemetry start after every configuration error has been
+    // reported, and before the listeners are released to Pingora.
+    if let Err(problem) = start_admin(snapshot.config()) {
+        return fail(args, problem);
+    }
+    let telemetry = match start_telemetry(snapshot.config()) {
+        Ok(telemetry) => telemetry,
+        Err(problem) => return fail(args, problem),
+    };
     let store = Arc::new(SnapshotStore::new(snapshot));
-    let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY), tls);
-    eprintln!(
-        "{}",
-        json!({ "level": "info", "event": "starting", "generation": 1, "listeners": listeners })
+    let hooks = ServerHooks {
+        telemetry,
+        ..ServerHooks::default()
+    };
+    let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY), tls, hooks);
+    emit(
+        Level::Info,
+        "starting",
+        json!({ "generation": 1, "listeners": listeners }),
     );
     drop(probes);
     spawn_readiness(addresses);
```

- [ ] **Step 6: Replace the fixed admin path and metrics port in conftest**

Apply this diff to `tests/integration/conftest.py`:

```diff
diff --git a/tests/integration/conftest.py b/tests/integration/conftest.py
index fb7667f..4db3a45 100644
--- a/tests/integration/conftest.py
+++ b/tests/integration/conftest.py
@@ -2,10 +2,13 @@
 
 from __future__ import annotations
 
+import atexit
 import json
 import os
+import shutil
 import signal
 import subprocess
+import tempfile
 import time
 from pathlib import Path
 
@@ -24,6 +27,31 @@ REPO = Path(__file__).resolve().parents[2]
 STREAM_TIMEOUTS = {"upstream_header_ms": 500, "stream_idle_ms": 2500}
 
 
+_PRIVATE_DIRS: list[str] = []
+
+
+@atexit.register
+def _remove_private_dirs() -> None:
+    for path in _PRIVATE_DIRS:
+        shutil.rmtree(path, ignore_errors=True)
+
+
+def admin_socket_path() -> str:
+    """A fresh admin socket path in a private (0700) directory under /tmp.
+    Short on purpose: Unix socket paths are limited to about 104 bytes, and
+    pytest's tmp_path is often longer. The admin socket refuses a
+    world-writable parent directory, so /tmp itself cannot be used."""
+    directory = tempfile.mkdtemp(prefix="zaaf-", dir="/tmp")
+    _PRIVATE_DIRS.append(directory)
+    return f"{directory}/admin.sock"
+
+
+# Port 0: the gateway picks a free port itself and reports the bound address,
+# so no test reserves a port by binding and closing it (another process could
+# take it in between).
+METRICS_ADDRESS = "127.0.0.1:0"
+
+
 def gatewayd_bin() -> Path:
     path = Path(os.environ.get("GATEWAYD_BIN", REPO / "target" / "release" / "gatewayd"))
     if not path.exists():
@@ -54,8 +82,8 @@ def make_config(
         "metadata": {"name": "e2e"},
         "spec": {
             "listeners": [listener],
-            "admin": {"socket_path": "/tmp/zaaf-e2e-admin.sock"},
-            "telemetry": {"metrics_address": "127.0.0.1:9090", "log_level": "info"},
+            "admin": {"socket_path": admin_socket_path()},
+            "telemetry": {"metrics_address": METRICS_ADDRESS, "log_level": "info"},
             "limits": {"max_in_flight": 64, "max_header_bytes": 32768, "max_body_bytes": 1048576, **(limits or {})},
             "timeouts": {"connect_ms": 500, "upstream_header_ms": 3000, "idle_ms": 60000, "total_ms": 0, **(timeouts or {})},
             "backends": backends,
```

If V4/V5 added parameters to `make_config` or `start_gateway` (for example V4's `env`), keep them.

- [ ] **Step 7: Run everything**

Run:
```bash
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration -q
ls /tmp | grep -c '^zaaf-'
```
Expected:
- clippy is clean;
- every Rust test passes, including `warnings_are_split_by_owner`;
- the whole E2E suite passes unchanged (53 on `main@492d819`, more once V4/V5 have merged);
- the last command prints `0`, because the private admin directories were removed at exit.

- [ ] **Step 8: Commit**

```bash
git add crates/gateway-runtime/src/lifecycle.rs crates/gateway-runtime/src/deadline.rs crates/gateway-runtime/src/events.rs crates/gateway-runtime/src/capability.rs crates/gateway-runtime/src/server.rs crates/gateway-runtime/src/proxy.rs crates/gateway-runtime/src/lib.rs crates/gateway-runtime/tests/runtime.rs apps/gatewayd/src/serve.rs tests/integration/conftest.py
git commit -m "Add the V6/V7 seam: lifecycle and deadline checks, admin and telemetry hooks

No behaviour change.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

This commit is mergeable to `main` on its own. The controller may land it as "seam PR 0" before V6a and V7 continue.

---

### Task 2: `gateway-telemetry` crate: observation, registry, access line

**Files:**
- Create: `crates/gateway-telemetry/Cargo.toml`, `crates/gateway-telemetry/src/{lib,observation,redaction,metrics,logs}.rs`
- Modify: `Cargo.toml` (workspace member and dependency), `Cargo.lock`

**Interfaces:**
- Consumes: nothing (leaf crate; `serde_json` only).
- Produces:
  - `Observation<'a>`, with every field public:
    - `request_id`, `generation`, `listener_id`, `protocol: &'static str`, `tls`, `client_ip: Option<IpAddr>`, `method`, `path`;
    - `route_id`, `backend_id`, `upstream: Option<SocketAddr>`, `status: Option<u16>`, `upstream_status`, `error: Option<&'static str>`;
    - `duration`, `pre_upstream: Option<Duration>`, `upstream_time: Option<Duration>`, `bytes_in`, `bytes_out`, `stream`, `deadline_exceeded`;
    - `jwt_policy: Option<&'a str>`, `policy: Option<PolicyOutcome>`, `plugin: Option<PluginOutcome>`.
  - `PolicyOutcome { Allowed, AuthRejected { reason: &'static str }, RateLimited, Unavailable }` and `PluginOutcome { Applied, Failed { code: &'static str }, Overloaded }`, each with `as_str()`.
  - `Metrics`:
    - `Metrics::new(version: &'static str) -> Arc<Metrics>`, `observe(&Observation)`, `stream_started(self: &Arc<Self>) -> StreamGuard`;
    - `reload_result(&'static str, unix_seconds: f64)`, `set_retained_generations(u64)`, `retain_routes(&dyn Fn(&str) -> bool)`;
    - `register_gauge` / `register_counter(name, help, Fn() -> f64)`, `register_labelled_gauge(name, help, label, Fn() -> Vec<(String, f64)>)`;
    - `render() -> String`, `series() -> usize`.
  - Constants `MAX_SERIES = 1024`, `OTHER = "_other"`, `UNMATCHED = "_none"`.
  - `LogLevel { Error, Warn, Info, Debug }`, `should_log(LogLevel, &Observation) -> bool`, `access_line(LogLevel, &Observation) -> Option<serde_json::Value>`.
  - `log_path(&str) -> (&str, bool)` and `MAX_LOGGED_PATH_BYTES = 512`.

- [ ] **Step 1: Create the crate with its tests**

Add `"crates/gateway-telemetry",` to `[workspace] members`. Add `gateway-telemetry = { path = "crates/gateway-telemetry" }` to `[workspace.dependencies]`, after `gateway-runtime`.

`crates/gateway-telemetry/Cargo.toml`:

```toml
[package]
name = "gateway-telemetry"
description = "Metrics registry, access-log lines and redaction for ZAAF Gracia"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
serde_json.workspace = true
```

`crates/gateway-telemetry/src/lib.rs` for this task (Task 3 adds the `server` lines):

```rust
//! Telemetry for the ZAAF Gracia data plane: one `Observation` per request
//! feeds both the Prometheus metrics registry and the JSON access log.
//!
//! This crate has no Pingora dependency. Labels are configuration ids or
//! closed enums only; paths, queries, IPs, tokens and subjects never become
//! labels.

mod logs;
mod metrics;
mod observation;
mod redaction;

pub use logs::{LogLevel, access_line, should_log};
pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
pub use observation::{Observation, PluginOutcome, PolicyOutcome};
pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};

```

`crates/gateway-telemetry/src/observation.rs`:

```rust
use std::net::{IpAddr, SocketAddr};
use std::time::Duration;

/// Everything recorded about one finished request. Built once in the proxy's
/// `logging` phase; metrics and the access log both read it.
#[derive(Debug, Clone, Default)]
pub struct Observation<'a> {
    pub request_id: &'a str,
    pub generation: u64,
    pub listener_id: &'a str,
    /// `http/1.1` or `h2`.
    pub protocol: &'static str,
    pub tls: bool,
    pub client_ip: Option<IpAddr>,
    pub method: &'a str,
    /// The request path without the query (`Uri::path`).
    pub path: &'a str,
    pub route_id: Option<&'a str>,
    pub backend_id: Option<&'a str>,
    pub upstream: Option<SocketAddr>,
    /// Status sent to the client; `None` if no response head was written.
    pub status: Option<u16>,
    /// Status the upstream answered with, if it answered.
    pub upstream_status: Option<u16>,
    /// Gateway error code; `None` when the upstream answered normally.
    pub error: Option<&'static str>,
    pub duration: Duration,
    /// Request start until `upstream_peer` returned (NFR-02 internal p99).
    pub pre_upstream: Option<Duration>,
    /// `upstream_peer` returned until the upstream response head arrived.
    pub upstream_time: Option<Duration>,
    pub bytes_in: u64,
    pub bytes_out: u64,
    pub stream: bool,
    pub deadline_exceeded: bool,
    /// Id of the JWT policy that authenticated the request (V4).
    pub jwt_policy: Option<&'a str>,
    pub policy: Option<PolicyOutcome>,
    pub plugin: Option<PluginOutcome>,
}

/// Result of the route's native policies (V4). Reasons are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PolicyOutcome {
    Allowed,
    /// JWT rejected; `reason` is a fixed code such as `missing`, `invalid`,
    /// `expired`, `unknown_kid`.
    AuthRejected {
        reason: &'static str,
    },
    RateLimited,
    /// The policy could not decide (for example JWKS unavailable).
    Unavailable,
}

impl PolicyOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PolicyOutcome::Allowed => "allowed",
            PolicyOutcome::AuthRejected { .. } => "auth_rejected",
            PolicyOutcome::RateLimited => "rate_limited",
            PolicyOutcome::Unavailable => "unavailable",
        }
    }
}

/// Result of the route's Lua plugins (V5). Codes are a closed set.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginOutcome {
    Applied,
    /// The plugin failed; `code` is a fixed code such as `plugin_failed`.
    Failed {
        code: &'static str,
    },
    Overloaded,
}

impl PluginOutcome {
    pub fn as_str(self) -> &'static str {
        match self {
            PluginOutcome::Applied => "applied",
            PluginOutcome::Failed { .. } => "failed",
            PluginOutcome::Overloaded => "overloaded",
        }
    }
}
```

`crates/gateway-telemetry/src/redaction.rs`:

```rust
//! The single place that turns request data into loggable strings.

/// Longest path written to the access log, in bytes.
pub const MAX_LOGGED_PATH_BYTES: usize = 512;

/// The path as logged: never the query (callers pass `Uri::path`), cut at
/// `MAX_LOGGED_PATH_BYTES` on a character boundary. Returns the logged text
/// and whether it was cut.
pub fn log_path(path: &str) -> (&str, bool) {
    if path.len() <= MAX_LOGGED_PATH_BYTES {
        return (path, false);
    }
    let mut end = MAX_LOGGED_PATH_BYTES;
    while !path.is_char_boundary(end) {
        end -= 1;
    }
    (&path[..end], true)
}

/// Escapes a Prometheus label value (`\`, `"` and newline).
pub(crate) fn label_value(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for c in value.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            c => out.push(c),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_paths_are_kept() {
        assert_eq!(log_path("/api/x"), ("/api/x", false));
    }

    #[test]
    fn long_paths_are_cut_on_a_char_boundary() {
        let path = format!("/{}", "é".repeat(400));
        let (logged, cut) = log_path(&path);
        assert!(cut);
        assert!(logged.len() <= MAX_LOGGED_PATH_BYTES);
        assert!(path.starts_with(logged));
    }

    #[test]
    fn label_values_are_escaped() {
        assert_eq!(label_value("a\"b\\c\nd"), "a\\\"b\\\\c\\nd");
    }
}
```

`crates/gateway-telemetry/src/metrics.rs`:

```rust
//! In-house Prometheus registry (text format 0.0.4). Fixed families, fixed
//! buckets, one mutex; no dependency.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use crate::observation::{Observation, PluginOutcome, PolicyOutcome};
use crate::redaction::label_value;

/// Most labelled series kept across all families. New label sets beyond it
/// are counted under the `OTHER` route or backend label instead.
pub const MAX_SERIES: usize = 1024;
/// Route or backend label used once `MAX_SERIES` is reached.
pub const OTHER: &str = "_other";
/// Route label of requests that matched no route.
pub const UNMATCHED: &str = "_none";

const PREFIX: &str = "gatewayd_";
const DURATION_BUCKETS: [f64; 12] = [
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0,
];
/// Sub-millisecond resolution for the gateway's own processing time.
const STAGE_BUCKETS: [f64; 10] = [
    0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1,
];

#[derive(Debug, Clone)]
struct Histogram {
    bounds: &'static [f64],
    counts: Vec<u64>,
    count: u64,
    sum: f64,
}

impl Histogram {
    fn new(bounds: &'static [f64]) -> Self {
        Self {
            bounds,
            counts: vec![0; bounds.len()],
            count: 0,
            sum: 0.0,
        }
    }

    fn observe(&mut self, value: Duration) {
        let seconds = value.as_secs_f64();
        for (bound, count) in self.bounds.iter().zip(self.counts.iter_mut()) {
            if seconds <= *bound {
                *count += 1;
            }
        }
        self.count += 1;
        self.sum += seconds;
    }
}

type Gauge = Box<dyn Fn() -> f64 + Send + Sync>;
type LabelledGauge = Box<dyn Fn() -> Vec<(String, f64)> + Send + Sync>;

struct Source {
    name: &'static str,
    help: &'static str,
    kind: &'static str,
    read: Gauge,
}

struct LabelledSource {
    name: &'static str,
    help: &'static str,
    label: &'static str,
    read: LabelledGauge,
}

#[derive(Default)]
struct Inner {
    series: usize,
    requests: BTreeMap<(String, &'static str, &'static str), u64>,
    request_duration: BTreeMap<String, Histogram>,
    stage_pre_upstream: Option<Histogram>,
    upstream_time: BTreeMap<String, Histogram>,
    overload: u64,
    reloads: BTreeMap<&'static str, u64>,
    last_reload_seconds: Option<f64>,
    retained_generations: Option<u64>,
    auth_rejections: BTreeMap<(String, &'static str), u64>,
    rate_limited: BTreeMap<String, u64>,
    plugin_failures: BTreeMap<(String, &'static str), u64>,
    sources: Vec<Source>,
    labelled_sources: Vec<LabelledSource>,
}

/// Returns the map entry for `key`, or for `overflow` once `MAX_SERIES`
/// label sets exist. `series` counts label sets across all families.
fn slot<'m, K: Ord, V>(
    map: &'m mut BTreeMap<K, V>,
    key: K,
    overflow: K,
    series: &mut usize,
    new: impl FnOnce() -> V,
) -> &'m mut V {
    let key = if map.contains_key(&key) || *series < MAX_SERIES {
        key
    } else {
        overflow
    };
    if !map.contains_key(&key) {
        *series += 1;
    }
    map.entry(key).or_insert_with(new)
}

/// The process-wide metrics registry.
pub struct Metrics {
    inner: Mutex<Inner>,
    active_streams: AtomicI64,
    version: &'static str,
}

/// Decrements `active_streams` when the stream ends.
pub struct StreamGuard(Arc<Metrics>);

impl Drop for StreamGuard {
    fn drop(&mut self) {
        self.0.active_streams.fetch_sub(1, Ordering::Relaxed);
    }
}

impl Metrics {
    /// `version` is reported in `gatewayd_build_info`.
    pub fn new(version: &'static str) -> Arc<Self> {
        Arc::new(Self {
            inner: Mutex::new(Inner::default()),
            active_streams: AtomicI64::new(0),
            version,
        })
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        // A panic while holding the lock leaves plain counters behind; they
        // are still safe to read and update.
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Records one finished request.
    pub fn observe(&self, obs: &Observation<'_>) {
        let route = obs.route_id.unwrap_or(UNMATCHED).to_string();
        let class = status_class(obs.status);
        let error = obs.error.unwrap_or("none");
        let mut inner = self.lock();
        let Inner {
            series,
            requests,
            request_duration,
            stage_pre_upstream,
            upstream_time,
            overload,
            auth_rejections,
            rate_limited,
            plugin_failures,
            ..
        } = &mut *inner;
        *slot(
            requests,
            (route.clone(), class, error),
            (OTHER.to_string(), class, error),
            series,
            || 0,
        ) += 1;
        slot(
            request_duration,
            route.clone(),
            OTHER.to_string(),
            series,
            || Histogram::new(&DURATION_BUCKETS),
        )
        .observe(obs.duration);
        if let Some(pre) = obs.pre_upstream {
            stage_pre_upstream
                .get_or_insert_with(|| Histogram::new(&STAGE_BUCKETS))
                .observe(pre);
        }
        if let (Some(backend), Some(time)) = (obs.backend_id, obs.upstream_time) {
            slot(
                upstream_time,
                backend.to_string(),
                OTHER.to_string(),
                series,
                || Histogram::new(&DURATION_BUCKETS),
            )
            .observe(time);
        }
        if obs.error == Some("overloaded") {
            *overload += 1;
        }
        match obs.policy {
            Some(PolicyOutcome::AuthRejected { reason }) => {
                *slot(
                    auth_rejections,
                    (route.clone(), reason),
                    (OTHER.to_string(), reason),
                    series,
                    || 0,
                ) += 1;
            }
            Some(PolicyOutcome::RateLimited) => {
                *slot(rate_limited, route.clone(), OTHER.to_string(), series, || 0) += 1;
            }
            _ => {}
        }
        let failure = match obs.plugin {
            Some(PluginOutcome::Failed { code }) => Some(code),
            Some(PluginOutcome::Overloaded) => Some("plugin_overloaded"),
            _ => None,
        };
        if let Some(code) = failure {
            *slot(
                plugin_failures,
                (route, code),
                (OTHER.to_string(), code),
                series,
                || 0,
            ) += 1;
        }
    }

    /// Counts one more active stream until the guard is dropped.
    pub fn stream_started(self: &Arc<Self>) -> StreamGuard {
        self.active_streams.fetch_add(1, Ordering::Relaxed);
        StreamGuard(Arc::clone(self))
    }

    /// Records a reload outcome (closed set) and its time (Unix seconds).
    pub fn reload_result(&self, result: &'static str, unix_seconds: f64) {
        let mut inner = self.lock();
        *inner.reloads.entry(result).or_insert(0) += 1;
        inner.last_reload_seconds = Some(unix_seconds);
    }

    /// Number of configuration generations still serving requests.
    pub fn set_retained_generations(&self, count: u64) {
        self.lock().retained_generations = Some(count);
    }

    /// Drops every series whose route label `keep` rejects (`_none` and
    /// `_other` are always kept). Called after a reload removed routes.
    pub fn retain_routes(&self, keep: &dyn Fn(&str) -> bool) {
        let kept = |route: &str| route == UNMATCHED || route == OTHER || keep(route);
        let mut inner = self.lock();
        let before = inner.requests.len()
            + inner.request_duration.len()
            + inner.auth_rejections.len()
            + inner.rate_limited.len()
            + inner.plugin_failures.len();
        inner.requests.retain(|(r, _, _), _| kept(r));
        inner.request_duration.retain(|r, _| kept(r));
        inner.auth_rejections.retain(|(r, _), _| kept(r));
        inner.rate_limited.retain(|r, _| kept(r));
        inner.plugin_failures.retain(|(r, _), _| kept(r));
        let after = inner.requests.len()
            + inner.request_duration.len()
            + inner.auth_rejections.len()
            + inner.rate_limited.len()
            + inner.plugin_failures.len();
        inner.series -= before - after;
    }

    /// Adds an unlabelled gauge read at scrape time.
    pub fn register_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) {
        self.register(name, help, "gauge", read);
    }

    /// Adds an unlabelled counter read at scrape time.
    pub fn register_counter(
        &self,
        name: &'static str,
        help: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) {
        self.register(name, help, "counter", read);
    }

    fn register(
        &self,
        name: &'static str,
        help: &'static str,
        kind: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) {
        self.lock().sources.push(Source {
            name,
            help,
            kind,
            read: Box::new(read),
        });
    }

    /// Adds a gauge with one label (a configuration id) read at scrape time.
    pub fn register_labelled_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        label: &'static str,
        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
    ) {
        self.lock().labelled_sources.push(LabelledSource {
            name,
            help,
            label,
            read: Box::new(read),
        });
    }

    /// The Prometheus text exposition (format 0.0.4).
    pub fn render(&self) -> String {
        let inner = self.lock();
        let mut out = String::new();
        header(&mut out, "build_info", "Build information.", "gauge");
        let _ = writeln!(
            out,
            "{PREFIX}build_info{{version=\"{}\"}} 1",
            label_value(self.version)
        );

        header(
            &mut out,
            "requests_total",
            "Requests by route, status class and gateway error code.",
            "counter",
        );
        for ((route, class, error), value) in &inner.requests {
            let _ = writeln!(
                out,
                "{PREFIX}requests_total{{route=\"{}\",status_class=\"{class}\",error=\"{error}\"}} {value}",
                label_value(route)
            );
        }
        histograms(
            &mut out,
            "request_duration_seconds",
            "Request duration by route.",
            "route",
            &inner.request_duration,
        );
        if let Some(stage) = &inner.stage_pre_upstream {
            let mut one = BTreeMap::new();
            one.insert("pre_upstream".to_string(), stage.clone());
            histograms(
                &mut out,
                "stage_duration_seconds",
                "Gateway processing time before the upstream is chosen.",
                "stage",
                &one,
            );
        }
        histograms(
            &mut out,
            "upstream_response_seconds",
            "Time from choosing the upstream to its response head, by backend.",
            "backend",
            &inner.upstream_time,
        );
        header(
            &mut out,
            "overload_rejections_total",
            "Requests refused because max_in_flight was reached.",
            "counter",
        );
        let _ = writeln!(out, "{PREFIX}overload_rejections_total {}", inner.overload);
        header(&mut out, "active_streams", "Open stream requests.", "gauge");
        let _ = writeln!(
            out,
            "{PREFIX}active_streams {}",
            self.active_streams.load(Ordering::Relaxed).max(0)
        );
        header(&mut out, "reload_total", "Reloads by result.", "counter");
        for (result, value) in &inner.reloads {
            let _ = writeln!(out, "{PREFIX}reload_total{{result=\"{result}\"}} {value}");
        }
        if let Some(seconds) = inner.last_reload_seconds {
            header(
                &mut out,
                "last_reload_timestamp_seconds",
                "Time of the last reload attempt.",
                "gauge",
            );
            let _ = writeln!(out, "{PREFIX}last_reload_timestamp_seconds {seconds}");
        }
        if let Some(count) = inner.retained_generations {
            header(
                &mut out,
                "retained_generations",
                "Configuration generations still serving requests.",
                "gauge",
            );
            let _ = writeln!(out, "{PREFIX}retained_generations {count}");
        }
        labelled_counters(
            &mut out,
            "auth_rejections_total",
            "Requests rejected by a JWT policy, by route and reason.",
            &inner
                .auth_rejections
                .iter()
                .map(|((r, reason), v)| {
                    (
                        format!("route=\"{}\",reason=\"{reason}\"", label_value(r)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "rate_limited_total",
            "Requests rejected by a local rate limit, by route.",
            &inner
                .rate_limited
                .iter()
                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "plugin_failures_total",
            "Lua plugin failures by route and code.",
            &inner
                .plugin_failures
                .iter()
                .map(|((r, code), v)| (format!("route=\"{}\",code=\"{code}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        for source in &inner.sources {
            header(&mut out, source.name, source.help, source.kind);
            let _ = writeln!(out, "{PREFIX}{} {}", source.name, (source.read)());
        }
        for source in &inner.labelled_sources {
            header(&mut out, source.name, source.help, "gauge");
            for (label, value) in (source.read)() {
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{}=\"{}\"}} {value}",
                    source.name,
                    source.label,
                    label_value(&label)
                );
            }
        }
        for (name, help, value) in process_metrics() {
            let _ = writeln!(
                out,
                "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {value}"
            );
        }
        out
    }

    /// Number of labelled series currently kept (for tests and the cap).
    pub fn series(&self) -> usize {
        self.lock().series
    }
}

fn status_class(status: Option<u16>) -> &'static str {
    match status {
        Some(100..=199) => "1xx",
        Some(200..=299) => "2xx",
        Some(300..=399) => "3xx",
        Some(400..=499) => "4xx",
        Some(500..=599) => "5xx",
        _ => "none",
    }
}

fn header(out: &mut String, name: &str, help: &str, kind: &str) {
    let _ = writeln!(
        out,
        "# HELP {PREFIX}{name} {help}\n# TYPE {PREFIX}{name} {kind}"
    );
}

fn labelled_counters(out: &mut String, name: &str, help: &str, rows: &[(String, u64)]) {
    header(out, name, help, "counter");
    for (labels, value) in rows {
        let _ = writeln!(out, "{PREFIX}{name}{{{labels}}} {value}");
    }
}

fn histograms(
    out: &mut String,
    name: &str,
    help: &str,
    label: &str,
    series: &BTreeMap<String, Histogram>,
) {
    header(out, name, help, "histogram");
    for (key, h) in series {
        let key = label_value(key);
        for (bound, count) in h.bounds.iter().zip(&h.counts) {
            let _ = writeln!(
                out,
                "{PREFIX}{name}_bucket{{{label}=\"{key}\",le=\"{bound}\"}} {count}"
            );
        }
        let _ = writeln!(
            out,
            "{PREFIX}{name}_bucket{{{label}=\"{key}\",le=\"+Inf\"}} {}\n{PREFIX}{name}_sum{{{label}=\"{key}\"}} {}\n{PREFIX}{name}_count{{{label}=\"{key}\"}} {}",
            h.count, h.sum, h.count
        );
    }
}

/// Resident memory and open file descriptors, read from `/proc` at scrape
/// time. Empty where `/proc` does not exist (macOS).
fn process_metrics() -> Vec<(&'static str, &'static str, f64)> {
    let mut out = Vec::new();
    if let Ok(statm) = std::fs::read_to_string("/proc/self/statm")
        && let Some(pages) = statm
            .split_whitespace()
            .nth(1)
            .and_then(|p| p.parse::<f64>().ok())
    {
        out.push((
            "process_resident_memory_bytes",
            "Resident memory size in bytes.",
            pages * 4096.0,
        ));
    }
    if let Ok(entries) = std::fs::read_dir("/proc/self/fd") {
        out.push((
            "process_open_fds",
            "Number of open file descriptors.",
            entries.count() as f64,
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obs(route: Option<&'static str>, status: u16) -> Observation<'static> {
        Observation {
            route_id: route,
            status: Some(status),
            duration: Duration::from_millis(3),
            ..Observation::default()
        }
    }

    #[test]
    fn requests_are_counted_by_route_class_and_error() {
        let m = Metrics::new("0.1.0");
        m.observe(&obs(Some("api"), 200));
        m.observe(&obs(Some("api"), 201));
        m.observe(&Observation {
            error: Some("no_route"),
            ..obs(None, 404)
        });
        let text = m.render();
        assert!(text.contains(
            "gatewayd_requests_total{route=\"api\",status_class=\"2xx\",error=\"none\"} 2"
        ));
        assert!(text.contains(
            "gatewayd_requests_total{route=\"_none\",status_class=\"4xx\",error=\"no_route\"} 1"
        ));
        assert!(text.contains("gatewayd_build_info{version=\"0.1.0\"} 1"));
    }

    #[test]
    fn histogram_buckets_are_cumulative() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("api"), 200)); // 3 ms
        let text = m.render();
        assert!(
            text.contains("gatewayd_request_duration_seconds_bucket{route=\"api\",le=\"0.005\"} 1")
        );
        assert!(
            text.contains("gatewayd_request_duration_seconds_bucket{route=\"api\",le=\"+Inf\"} 1")
        );
        assert!(text.contains("gatewayd_request_duration_seconds_count{route=\"api\"} 1"));
    }

    #[test]
    fn series_are_capped_and_overflow_to_other() {
        let m = Metrics::new("t");
        let routes: Vec<String> = (0..2 * MAX_SERIES).map(|i| format!("r{i}")).collect();
        for route in &routes {
            let route: &'static str = Box::leak(route.clone().into_boxed_str());
            m.observe(&obs(Some(route), 200));
        }
        // Each request adds a requests_total and a duration series.
        assert!(m.series() <= MAX_SERIES + 2, "{}", m.series());
        let text = m.render();
        assert!(text.contains("route=\"_other\""));
        assert!(!text.contains(&format!("route=\"r{}\"", 2 * MAX_SERIES - 1)));
    }

    #[test]
    fn removed_routes_are_pruned() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("old"), 200));
        m.observe(&obs(Some("new"), 200));
        let before = m.series();
        m.retain_routes(&|r| r == "new");
        assert!(m.series() < before);
        let text = m.render();
        assert!(!text.contains("route=\"old\""));
        assert!(text.contains("route=\"new\""));
    }

    #[test]
    fn policy_and_plugin_outcomes_have_their_own_families() {
        let m = Metrics::new("t");
        m.observe(&Observation {
            policy: Some(PolicyOutcome::AuthRejected { reason: "expired" }),
            ..obs(Some("api"), 401)
        });
        m.observe(&Observation {
            policy: Some(PolicyOutcome::RateLimited),
            ..obs(Some("api"), 429)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Overloaded),
            ..obs(Some("api"), 503)
        });
        let text = m.render();
        assert!(
            text.contains("gatewayd_auth_rejections_total{route=\"api\",reason=\"expired\"} 1")
        );
        assert!(text.contains("gatewayd_rate_limited_total{route=\"api\"} 1"));
        assert!(text.contains(
            "gatewayd_plugin_failures_total{route=\"api\",code=\"plugin_overloaded\"} 1"
        ));
    }

    #[test]
    fn active_streams_follow_their_guards() {
        let m = Metrics::new("t");
        let a = m.stream_started();
        let _b = m.stream_started();
        assert!(m.render().contains("gatewayd_active_streams 2"));
        drop(a);
        assert!(m.render().contains("gatewayd_active_streams 1"));
    }

    #[test]
    fn registered_sources_are_read_at_scrape() {
        let m = Metrics::new("t");
        let value = Arc::new(AtomicI64::new(3));
        let read = Arc::clone(&value);
        m.register_gauge("in_flight", "Requests in flight.", move || {
            read.load(Ordering::Relaxed) as f64
        });
        assert!(m.render().contains("gatewayd_in_flight 3"));
        value.store(5, Ordering::Relaxed);
        assert!(m.render().contains("gatewayd_in_flight 5"));
    }

    #[test]
    fn every_series_line_belongs_to_a_declared_family() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("api"), 200));
        m.reload_result("ok", 1.0);
        let text = m.render();
        let declared: Vec<&str> = text
            .lines()
            .filter_map(|l| l.strip_prefix("# TYPE "))
            .map(|l| l.split(' ').next().unwrap())
            .collect();
        for line in text.lines().filter(|l| !l.starts_with('#')) {
            let name = line.split(['{', ' ']).next().unwrap();
            let family = ["_bucket", "_sum", "_count"]
                .iter()
                .find_map(|s| name.strip_suffix(s))
                .filter(|f| declared.contains(f))
                .unwrap_or(name);
            assert!(declared.contains(&family), "undeclared: {line}");
        }
    }
}
```

`crates/gateway-telemetry/src/logs.rs`:

```rust
//! The JSON access-log line and `telemetry.log_level` filtering.

use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{Map, Value, json};

use crate::observation::Observation;
use crate::redaction::log_path;

/// `telemetry.log_level`, most to least severe.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum LogLevel {
    Error,
    Warn,
    Info,
    Debug,
}

/// Whether a request is logged at `level`:
/// `error` logs gateway-generated 5xx only; `warn` also logs every response
/// outside 2xx/3xx and requests without a response; `info` and `debug` log
/// every request.
pub fn should_log(level: LogLevel, obs: &Observation<'_>) -> bool {
    let gateway_5xx = obs.error.is_some() && obs.status.is_some_and(|s| s >= 500);
    match level {
        LogLevel::Error => gateway_5xx,
        LogLevel::Warn => gateway_5xx || !obs.status.is_some_and(|s| (200..400).contains(&s)),
        LogLevel::Info | LogLevel::Debug => true,
    }
}

/// The access-log line for `obs`, or `None` when `level` filters it out.
/// Schema version 1. Never contains the query, headers or body.
pub fn access_line(level: LogLevel, obs: &Observation<'_>) -> Option<Value> {
    if !should_log(level, obs) {
        return None;
    }
    let (path, path_truncated) = log_path(obs.path);
    let ms = |d: std::time::Duration| d.as_secs_f64() * 1000.0;
    let mut line = json!({
        "schema": 1,
        "ts_ms": SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0),
        "request_id": obs.request_id,
        "generation": obs.generation,
        "listener_id": obs.listener_id,
        "protocol": obs.protocol,
        "tls": obs.tls,
        "client_ip": obs.client_ip.map(|ip| ip.to_string()),
        "method": obs.method,
        "path": path,
        "route_id": obs.route_id,
        "backend_id": obs.backend_id,
        "upstream": obs.upstream.map(|a| a.to_string()),
        "status": obs.status,
        "upstream_status": obs.upstream_status,
        "error": obs.error,
        "duration_ms": ms(obs.duration),
        "upstream_ms": obs.upstream_time.map(ms),
        "stage_ms": { "pre_upstream": obs.pre_upstream.map(ms) },
        "bytes_in": obs.bytes_in,
        "bytes_out": obs.bytes_out,
        "jwt_policy": obs.jwt_policy,
        "policy": obs.policy.map(|p| p.as_str()),
        "plugin": obs.plugin.map(|p| p.as_str()),
        "deadline_exceeded": obs.deadline_exceeded,
    });
    let map: &mut Map<String, Value> = line.as_object_mut().expect("object literal");
    if path_truncated {
        map.insert("path_truncated".into(), Value::Bool(true));
    }
    if level == LogLevel::Debug {
        map.insert("stream".into(), Value::Bool(obs.stream));
    }
    Some(line)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn obs(status: Option<u16>, error: Option<&'static str>) -> Observation<'static> {
        Observation {
            status,
            error,
            path: "/api/x",
            ..Observation::default()
        }
    }

    #[test]
    fn error_level_keeps_only_gateway_5xx() {
        assert!(should_log(
            LogLevel::Error,
            &obs(Some(502), Some("upstream_unavailable"))
        ));
        assert!(!should_log(LogLevel::Error, &obs(Some(500), None)));
        assert!(!should_log(
            LogLevel::Error,
            &obs(Some(404), Some("no_route"))
        ));
        assert!(!should_log(
            LogLevel::Error,
            &obs(None, Some("client_closed"))
        ));
    }

    #[test]
    fn warn_level_adds_every_non_success() {
        assert!(should_log(
            LogLevel::Warn,
            &obs(Some(404), Some("no_route"))
        ));
        assert!(should_log(LogLevel::Warn, &obs(Some(500), None)));
        assert!(should_log(
            LogLevel::Warn,
            &obs(None, Some("client_closed"))
        ));
        assert!(!should_log(LogLevel::Warn, &obs(Some(200), None)));
        assert!(!should_log(LogLevel::Warn, &obs(Some(304), None)));
    }

    #[test]
    fn info_logs_everything() {
        assert!(should_log(LogLevel::Info, &obs(Some(200), None)));
    }

    #[test]
    fn lines_have_schema_1_and_no_debug_fields_at_info() {
        let line = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
        assert_eq!(line["schema"], 1);
        assert_eq!(line["path"], "/api/x");
        assert!(line.get("stream").is_none());
        assert!(line.get("path_truncated").is_none());
    }

    #[test]
    fn debug_adds_diagnostics() {
        let line = access_line(LogLevel::Debug, &obs(Some(200), None)).unwrap();
        assert_eq!(line["stream"], false);
    }

    #[test]
    fn long_paths_are_marked_truncated() {
        let long = format!("/api/{}", "x".repeat(600));
        let o = Observation {
            path: Box::leak(long.into_boxed_str()),
            ..obs(Some(200), None)
        };
        let line = access_line(LogLevel::Info, &o).unwrap();
        assert_eq!(line["path_truncated"], true);
        assert_eq!(line["path"].as_str().unwrap().len(), 512);
    }
}
```

- [ ] **Step 2: Watch the tests fail, then pass**

To get a RED run first, write the files with each module's `#[cfg(test)]` block but with the bodies of `Metrics::observe`, `render`, `should_log` and `log_path` stubbed (`todo!()`). Then run `cargo test -p gateway-telemetry`. Leave out `--locked` this time: this first build adds the crate's own `Cargo.lock` entry. Expected: the tests panic on `not yet implemented`. Then fill in the bodies as shown.

Run: `cargo test --locked -p gateway-telemetry`
Expected: 17 passed (8 metrics, 6 logs, 3 redaction).

- [ ] **Step 3: Lint and check the lock**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && git diff Cargo.lock`
Expected: clippy is clean. The lock diff only adds `[[package]] name = "gateway-telemetry"` with the dependency `serde_json`.

- [ ] **Step 4: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-telemetry
git commit -m "Add gateway-telemetry: request observation, metrics registry and access line

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: The `/metrics` endpoint thread

**Files:**
- Create: `crates/gateway-telemetry/src/server.rs`
- Modify: `crates/gateway-telemetry/src/lib.rs`

**Interfaces:**
- Consumes: `Metrics::render` (Task 2).
- Produces: `MetricsServer::start(address: SocketAddr, metrics: Arc<Metrics>) -> io::Result<MetricsServer>` (binds now; serves on the thread `METRICS_THREAD = "metrics"`), `MetricsServer::address(&self) -> SocketAddr` (the bound address, so port 0 resolves).

- [ ] **Step 1: Write the server and its tests**

`crates/gateway-telemetry/src/server.rs`:

```rust
//! The `/metrics` endpoint: plain HTTP/1.1 on `telemetry.metrics_address`,
//! served by one dedicated thread, one connection at a time.

use std::io::{self, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Arc;
use std::time::Duration;

use crate::metrics::Metrics;

/// Name of the thread that serves `/metrics`.
pub const METRICS_THREAD: &str = "metrics";
/// Largest request head accepted.
const MAX_HEAD_BYTES: usize = 8192;
/// Read and write timeout per scrape connection.
const IO_TIMEOUT: Duration = Duration::from_secs(2);
/// `EMFILE` and `ENFILE`: accept keeps failing until descriptors free up.
const FD_EXHAUSTED: [i32; 2] = [24, 23];

/// A running metrics endpoint.
#[derive(Debug)]
pub struct MetricsServer {
    address: SocketAddr,
}

impl MetricsServer {
    /// Binds `address` now (so a busy address fails startup at once) and
    /// serves scrapes on a background thread. Port 0 picks a free port;
    /// `address()` reports the one bound.
    pub fn start(address: SocketAddr, metrics: Arc<Metrics>) -> io::Result<Self> {
        let listener = TcpListener::bind(address)?;
        let address = listener.local_addr()?;
        std::thread::Builder::new()
            .name(METRICS_THREAD.into())
            .spawn(move || serve(listener, metrics))?;
        Ok(Self { address })
    }

    pub fn address(&self) -> SocketAddr {
        self.address
    }
}

fn serve(listener: TcpListener, metrics: Arc<Metrics>) {
    for stream in listener.incoming() {
        match stream {
            // A bug in one scrape must not end the endpoint.
            Ok(stream) => {
                let _ = catch_unwind(AssertUnwindSafe(|| handle(stream, &metrics)));
            }
            Err(error)
                if error
                    .raw_os_error()
                    .is_some_and(|e| FD_EXHAUSTED.contains(&e)) =>
            {
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(_) => {}
        }
    }
}

fn handle(mut stream: TcpStream, metrics: &Metrics) -> io::Result<()> {
    stream.set_read_timeout(Some(IO_TIMEOUT))?;
    stream.set_write_timeout(Some(IO_TIMEOUT))?;
    let response = match read_head(&mut stream)? {
        Some(head) => respond(&head, metrics),
        None => Response::text(431, "Request Header Fields Too Large", "head too large\n"),
    };
    stream.write_all(&response.bytes())?;
    stream.flush()
}

/// Reads until the blank line that ends the head. `None` when the head is
/// larger than `MAX_HEAD_BYTES`.
fn read_head(stream: &mut TcpStream) -> io::Result<Option<Vec<u8>>> {
    let mut head = Vec::with_capacity(512);
    let mut buf = [0u8; 1024];
    loop {
        if head.windows(4).any(|w| w == b"\r\n\r\n") {
            return Ok(Some(head));
        }
        if head.len() > MAX_HEAD_BYTES {
            return Ok(None);
        }
        let n = stream.read(&mut buf)?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        head.extend_from_slice(&buf[..n]);
    }
}

struct Response {
    status: u16,
    reason: &'static str,
    content_type: &'static str,
    allow: Option<&'static str>,
    body: String,
}

impl Response {
    fn text(status: u16, reason: &'static str, body: &str) -> Self {
        Self {
            status,
            reason,
            content_type: "text/plain; charset=utf-8",
            allow: None,
            body: body.to_string(),
        }
    }

    fn bytes(&self) -> Vec<u8> {
        let mut head = format!(
            "HTTP/1.1 {} {}\r\ncontent-type: {}\r\ncontent-length: {}\r\ncache-control: no-store\r\nconnection: close\r\n",
            self.status,
            self.reason,
            self.content_type,
            self.body.len()
        );
        if let Some(allow) = self.allow {
            head.push_str(&format!("allow: {allow}\r\n"));
        }
        head.push_str("\r\n");
        let mut bytes = head.into_bytes();
        bytes.extend_from_slice(self.body.as_bytes());
        bytes
    }
}

/// `GET /metrics` only: other paths are 404, other methods 405.
fn respond(head: &[u8], metrics: &Metrics) -> Response {
    let line = head.split(|b| *b == b'\r').next().unwrap_or_default();
    let mut parts = line.split(|b| *b == b' ');
    let (Some(method), Some(target), Some(version)) = (parts.next(), parts.next(), parts.next())
    else {
        return Response::text(400, "Bad Request", "bad request\n");
    };
    if !version.starts_with(b"HTTP/1.") {
        return Response::text(400, "Bad Request", "bad request\n");
    }
    let path = target.split(|b| *b == b'?').next().unwrap_or_default();
    if path != b"/metrics" {
        return Response::text(404, "Not Found", "not found\n");
    }
    if method != b"GET" {
        let mut response = Response::text(405, "Method Not Allowed", "method not allowed\n");
        response.allow = Some("GET");
        return response;
    }
    Response {
        status: 200,
        reason: "OK",
        content_type: "text/plain; version=0.0.4; charset=utf-8",
        allow: None,
        body: metrics.render(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn exchange(address: SocketAddr, request: &[u8]) -> String {
        let mut stream = TcpStream::connect(address).unwrap();
        stream.write_all(request).unwrap();
        let mut out = String::new();
        stream.read_to_string(&mut out).unwrap();
        out
    }

    fn server() -> MetricsServer {
        MetricsServer::start("127.0.0.1:0".parse().unwrap(), Metrics::new("t")).unwrap()
    }

    #[test]
    fn serves_metrics_on_get() {
        let s = server();
        let out = exchange(s.address(), b"GET /metrics HTTP/1.1\r\nhost: x\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 200 OK\r\n"), "{out}");
        assert!(out.contains("content-type: text/plain; version=0.0.4"));
        assert!(out.contains("gatewayd_build_info{version=\"t\"} 1"));
    }

    #[test]
    fn other_methods_and_paths_are_refused() {
        let s = server();
        let post = exchange(s.address(), b"POST /metrics HTTP/1.1\r\n\r\n");
        assert!(post.starts_with("HTTP/1.1 405"), "{post}");
        assert!(post.contains("allow: GET\r\n"));
        let other = exchange(s.address(), b"GET /other HTTP/1.1\r\n\r\n");
        assert!(other.starts_with("HTTP/1.1 404"), "{other}");
    }

    #[test]
    fn oversized_heads_are_refused() {
        let s = server();
        let mut request = b"GET /metrics HTTP/1.1\r\nx: ".to_vec();
        request.extend(std::iter::repeat_n(b'a', 2 * MAX_HEAD_BYTES));
        let mut stream = TcpStream::connect(s.address()).unwrap();
        // The server may close before every byte is written.
        let _ = stream.write_all(&request);
        let mut out = String::new();
        let _ = stream.read_to_string(&mut out);
        assert!(out.starts_with("HTTP/1.1 431"), "{out}");
    }

    #[test]
    fn a_silent_client_does_not_block_later_scrapes_for_long() {
        let s = server();
        let _silent = TcpStream::connect(s.address()).unwrap();
        let started = std::time::Instant::now();
        let out = exchange(s.address(), b"GET /metrics HTTP/1.1\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 200"), "{out}");
        // Bounded by the per-connection read timeout, with slack for slow CI.
        assert!(started.elapsed() < IO_TIMEOUT * 4);
    }

    #[test]
    fn busy_addresses_fail_at_start() {
        let s = server();
        let error = MetricsServer::start(s.address(), Metrics::new("t")).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::AddrInUse);
    }
}
```

Replace `crates/gateway-telemetry/src/lib.rs` with:

```rust
//! Telemetry for the ZAAF Gracia data plane: one `Observation` per request
//! feeds both the Prometheus metrics registry and the JSON access log.
//!
//! This crate has no Pingora dependency. Labels are configuration ids or
//! closed enums only; paths, queries, IPs, tokens and subjects never become
//! labels.

mod logs;
mod metrics;
mod observation;
mod redaction;
mod server;

pub use logs::{LogLevel, access_line, should_log};
pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
pub use observation::{Observation, PluginOutcome, PolicyOutcome};
pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};
pub use server::{METRICS_THREAD, MetricsServer};
```

- [ ] **Step 2: RED, then GREEN**

To get a RED run, write `respond` as `Response::text(404, "Not Found", "")` first. Run: `cargo test --locked -p gateway-telemetry server`
Expected: `serves_metrics_on_get` and `other_methods_and_paths_are_refused` fail. Then write `respond` as shown and run again.
Expected: 5 passed. `a_silent_client_does_not_block_later_scrapes_for_long` takes about 2 s; its bound is 8 s, which leaves room for slow CI.

- [ ] **Step 3: Lint, test the crate, commit**

Run: `cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked -p gateway-telemetry`
Expected: clippy is clean; 22 passed.

```bash
git add crates/gateway-telemetry/src/server.rs crates/gateway-telemetry/src/lib.rs
git commit -m "Serve /metrics from one bounded thread

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Metrics, access log and log levels in `serve`

**Files:**
- Create: `crates/gateway-runtime/src/telemetry.rs`, `crates/gateway-runtime/src/pingora_log.rs`, `tests/integration/test_telemetry.py`
- Modify:
  - `crates/gateway-runtime/src/{events,proxy,server,capability,lib}.rs` and `crates/gateway-runtime/Cargo.toml`
  - `apps/gatewayd/src/serve.rs` and `apps/gatewayd/Cargo.toml`
  - `Cargo.toml`, `Cargo.lock`
  - `crates/gateway-runtime/tests/runtime.rs`
  - `tests/integration/conftest.py`

**Interfaces:**
- Consumes: Tasks 1–3. From V4 (merged): `RequestCtx::identity: Option<Identity>` with `Identity::policy_id`. V4's `logging()` writes `jwt_policy` from it.
- Produces:
  - `events`:
    - `set_level(Level)`, `level() -> Level`, `emit_lifecycle(event, fields)` (never filtered);
    - `emit` now filters by level;
    - `From<gateway_config::LogLevel> for Level` and `From<Level> for gateway_telemetry::LogLevel`.
  - `Telemetry` gains defaults `retained_generations(u64)`, `observe(&Observation)` and `stream_started() -> Option<StreamGuard>`.
  - `GatewayTelemetry::new(Arc<Metrics>)` and `metrics() -> &Arc<Metrics>`.
  - `install_pingora_log(AccessLog)`.
  - `ServerHooks::metrics: Option<Arc<Metrics>>`; `build_server` registers `gatewayd_in_flight` when it is set.
  - `METRICS_EXPOSED` and `METRICS_UNAVAILABLE` (in `serve.rs`).
  - The `starting` event gains `metrics_address`.
  - conftest:
    - `Gateway.metrics_url`, `Gateway.metrics() -> str`, `Gateway.event(name) -> dict`, `Gateway.lines()`;
    - `make_config(..., telemetry=None, route_total_timeout_ms=None)`.

- [ ] **Step 1: Write the failing E2E tests**

Add to `tests/integration/conftest.py`:
- `import httpx` (in the third-party import group);
- `make_config` keyword arguments `telemetry: dict | None = None` and `route_total_timeout_ms: int | None = None`;
- the `Gateway` helpers.

Use this diff, taken from the prototype on top of Task 1:

```diff
diff --git a/tests/integration/conftest.py b/tests/integration/conftest.py
index 4db3a45..c477e0a 100644
--- a/tests/integration/conftest.py
+++ b/tests/integration/conftest.py
@@ -12,6 +12,7 @@ import tempfile
 import time
 from pathlib import Path
 
+import httpx
 import pytest
 
 from pki import TestCa
@@ -66,6 +67,8 @@ def make_config(
     http2: bool = False,
     limits: dict | None = None,
     timeouts: dict | None = None,
+    telemetry: dict | None = None,
+    route_total_timeout_ms: int | None = None,
     route_backends: list[tuple[str, int]] | None = None,
     tls: dict | None = None,
     path_prefix: str = "/api",
@@ -83,7 +86,7 @@ def make_config(
         "spec": {
             "listeners": [listener],
             "admin": {"socket_path": admin_socket_path()},
-            "telemetry": {"metrics_address": METRICS_ADDRESS, "log_level": "info"},
+            "telemetry": {"metrics_address": METRICS_ADDRESS, "log_level": "info", **(telemetry or {})},
             "limits": {"max_in_flight": 64, "max_header_bytes": 32768, "max_body_bytes": 1048576, **(limits or {})},
             "timeouts": {"connect_ms": 500, "upstream_header_ms": 3000, "idle_ms": 60000, "total_ms": 0, **(timeouts or {})},
             "backends": backends,
@@ -102,6 +105,7 @@ def make_config(
                     },
                     "policy_ids": [],
                     "plugin_ids": [],
+                    **({"total_timeout_ms": route_total_timeout_ms} if route_total_timeout_ms is not None else {}),
                 }
             ],
             "policies": [],
@@ -144,10 +148,22 @@ class Gateway:
             if self.proc.poll() is not None:
                 raise RuntimeError(f"gatewayd exited early:\n{self.log_path.read_text()}")
             if '"event":"ready"' in self.log_path.read_text():
+                starting = self.event("starting")
+                self.metrics_url = f"http://{starting['metrics_address']}/metrics"
                 return
             time.sleep(0.05)
         raise RuntimeError(f"gatewayd was not ready within 40s:\n{self.log_path.read_text()}")
 
+    def lines(self) -> list[dict]:
+        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]
+
+    def event(self, name: str) -> dict:
+        return next(line for line in self.lines() if line.get("event") == name)
+
+    def metrics(self) -> str:
+        """One scrape of the gateway's /metrics endpoint."""
+        return httpx.get(self.metrics_url, timeout=10).text
+
     def access_log(self) -> list[dict]:
         time.sleep(0.2)  # the access log is written by a background thread
         lines = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]
```

Create `tests/integration/test_telemetry.py`:

```python
"""Metrics endpoint, access-log fields, log levels and redaction (V7)."""

from __future__ import annotations

import json
import re
import socket
import subprocess
import time

import httpx

from conftest import backend, gatewayd_bin, make_config
from upstreams import free_port

HOST = {"host": "api.localhost"}
CANARY = "canary-7f3a9c41d2"


def sample(text: str, series: str) -> float | None:
    """Value of one exact series line (`name{labels}`) in a scrape."""
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def test_metrics_count_requests_by_route_class_and_error(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/a", headers=HOST).status_code == 200
        assert c.get(f"{gw.url}/api/b", headers=HOST).status_code == 200
        assert c.get(f"{gw.url}/nope", headers=HOST).status_code == 404
    time.sleep(0.2)  # logging() runs after the response is sent
    text = gw.metrics()
    assert sample(text, 'gatewayd_requests_total{route="api",status_class="2xx",error="none"}') == 2
    assert sample(text, 'gatewayd_requests_total{route="_none",status_class="4xx",error="no_route"}') == 1
    assert sample(text, 'gatewayd_request_duration_seconds_count{route="api"}') == 2
    assert sample(text, 'gatewayd_stage_duration_seconds_count{stage="pre_upstream"}') == 2
    assert sample(text, 'gatewayd_upstream_response_seconds_count{backend="echo"}') == 2
    assert sample(text, "gatewayd_generation") == 1
    assert sample(text, "gatewayd_in_flight") == 0
    assert sample(text, "gatewayd_access_log_dropped_total") == 0
    assert re.search(r'^gatewayd_build_info\{version="[^"]+"\} 1$', text, re.M)


def test_metrics_endpoint_answers_get_metrics_only(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with httpx.Client(timeout=10) as c:
        post = c.post(gw.metrics_url)
        assert post.status_code == 405
        assert post.headers["allow"] == "GET"
        assert c.get(gw.metrics_url.replace("/metrics", "/other")).status_code == 404
        ok = c.get(gw.metrics_url)
        assert ok.headers["content-type"].startswith("text/plain; version=0.0.4")


def test_access_log_lines_have_schema_1_fields(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    body = b"x" * 1234
    with httpx.Client(timeout=10) as c:
        r = c.post(f"{gw.url}/api/items", headers=HOST, content=body)
    assert r.status_code == 200
    line = next(l for l in gw.access_log() if l["path"] == "/api/items")
    assert line["schema"] == 1
    assert line["protocol"] == "http/1.1"
    assert line["tls"] is False
    assert line["client_ip"] == "127.0.0.1"
    assert line["bytes_in"] == len(body)
    assert line["bytes_out"] == len(r.content)
    assert line["upstream_status"] == 200
    assert line["upstream_ms"] >= 0
    assert line["stage_ms"]["pre_upstream"] >= 0
    assert line["route_id"] == "api" and line["backend_id"] == "echo"
    assert line["deadline_exceeded"] is False
    assert line["policy"] is None and line["plugin"] is None


def test_warn_level_logs_only_non_success(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], telemetry={"log_level": "warn"}))
    with httpx.Client(timeout=10) as c:
        c.get(f"{gw.url}/api/ok", headers=HOST)
        c.get(f"{gw.url}/nope", headers=HOST)
    paths = [line["path"] for line in gw.access_log()]
    assert paths == ["/nope"]
    # Startup and readiness are never filtered.
    assert gw.event("ready")


def test_error_level_logs_only_gateway_5xx(start_gateway, echo, port):
    config = make_config(
        port,
        [backend("dead", f"127.0.0.1:{free_port()}")],  # nothing listens: refused
        telemetry={"log_level": "error"},
    )
    gw = start_gateway(config)
    with httpx.Client(timeout=10) as c:
        assert c.get(f"{gw.url}/api/x", headers=HOST).status_code == 502
        assert c.get(f"{gw.url}/nope", headers=HOST).status_code == 404
    errors = [line["error"] for line in gw.access_log()]
    assert errors == ["upstream_unavailable"]


def test_credentials_never_reach_logs_or_metrics(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], telemetry={"log_level": "debug"}))
    with httpx.Client(timeout=10) as c:
        c.post(
            f"{gw.url}/api/items?token={CANARY}",
            headers={**HOST, "authorization": f"Bearer {CANARY}", "x-api-key": CANARY, "cookie": f"s={CANARY}"},
            content=CANARY.encode(),
        )
        c.get(f"{gw.url}/nope?token={CANARY}", headers={**HOST, "authorization": f"Bearer {CANARY}"})
    time.sleep(0.3)
    assert CANARY not in gw.log_path.read_text()
    assert CANARY not in gw.metrics()


def test_active_streams_gauge_follows_open_streams(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    url = f"{gw.url}/api/events?gap_ms=1500"
    with httpx.Client(timeout=10) as c:
        with c.stream("GET", url, headers={**HOST, "accept": "text/event-stream"}) as r:
            lines = r.iter_lines()  # keep a reference: dropping it closes the stream
            next(lines)  # first event arrived: the stream is open
            assert sample(gw.metrics(), "gatewayd_active_streams") == 1
    deadline = time.monotonic() + 10
    while sample(gw.metrics(), "gatewayd_active_streams") != 0:
        assert time.monotonic() < deadline, "active_streams did not return to 0"
        time.sleep(0.1)


def test_busy_metrics_address_fails_startup(tmp_path, echo, port):
    up = echo()
    held = socket.socket()
    held.bind(("127.0.0.1", 0))
    held.listen()
    config = make_config(
        port,
        [backend("echo", up.address)],
        telemetry={"metrics_address": f"127.0.0.1:{held.getsockname()[1]}"},
    )
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    out = subprocess.run(
        [str(gatewayd_bin()), "serve", "--config", str(path), "--output", "json"],
        capture_output=True,
        timeout=30,
    )
    held.close()
    assert out.returncode == 3, out.stderr
    error = json.loads(out.stdout)["errors"][0]
    assert error["code"] == "METRICS_UNAVAILABLE"
    assert error["pointer"] == "/spec/telemetry/metrics_address"


def test_metrics_off_loopback_is_warned(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(
        make_config(port, [backend("echo", up.address)], telemetry={"metrics_address": "0.0.0.0:0"})
    )
    warnings = [line for line in gw.lines() if line.get("code") == "METRICS_EXPOSED"]
    assert len(warnings) == 1
```

Run: `cargo build --release --locked -p gatewayd && python3 -m pytest tests/integration/test_telemetry.py -q`
Expected: every test fails or errors. Without a metrics endpoint, the `starting` event has no `metrics_address`, so `Gateway` raises `KeyError`.

- [ ] **Step 2: Level filtering and the extended `Telemetry` trait**

Replace `crates/gateway-runtime/src/events.rs` with:

```rust
//! One place that writes gateway events (one JSON line on stderr each), and
//! the hook the reload work (V6) reports through without depending on the
//! telemetry work (V7).

use std::sync::atomic::{AtomicU8, Ordering};

use gateway_telemetry::{Observation, StreamGuard};
use serde_json::{Map, Value};

/// Severity of an event line.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    Error,
    Warn,
    Info,
    Debug,
}

impl Level {
    pub fn as_str(self) -> &'static str {
        match self {
            Level::Error => "error",
            Level::Warn => "warn",
            Level::Info => "info",
            Level::Debug => "debug",
        }
    }
}

impl From<gateway_config::LogLevel> for Level {
    fn from(level: gateway_config::LogLevel) -> Self {
        match level {
            gateway_config::LogLevel::Error => Level::Error,
            gateway_config::LogLevel::Warn => Level::Warn,
            gateway_config::LogLevel::Info => Level::Info,
            gateway_config::LogLevel::Debug => Level::Debug,
        }
    }
}

impl From<Level> for gateway_telemetry::LogLevel {
    fn from(level: Level) -> Self {
        match level {
            Level::Error => gateway_telemetry::LogLevel::Error,
            Level::Warn => gateway_telemetry::LogLevel::Warn,
            Level::Info => gateway_telemetry::LogLevel::Info,
            Level::Debug => gateway_telemetry::LogLevel::Debug,
        }
    }
}

/// `telemetry.log_level`, process-wide: it applies to every line and a
/// reload may change it. `info` until `set_level` is called.
static LEVEL: AtomicU8 = AtomicU8::new(Level::Info as u8);

pub fn set_level(level: Level) {
    LEVEL.store(level as u8, Ordering::Relaxed);
}

pub fn level() -> Level {
    match LEVEL.load(Ordering::Relaxed) {
        0 => Level::Error,
        1 => Level::Warn,
        2 => Level::Info,
        _ => Level::Debug,
    }
}

/// Writes `{"level": .., "event": .., ..fields}` as one line on stderr when
/// `level` passes `telemetry.log_level`. `fields` must be a JSON object;
/// other values are ignored.
pub fn emit(level: Level, event: &str, fields: Value) {
    if level <= self::level() {
        eprintln!("{}", line(level, event, fields));
    }
}

/// Like `emit` at `info`, but never filtered: `starting` and `ready` are
/// what operators and supervisors wait for.
pub fn emit_lifecycle(event: &str, fields: Value) {
    eprintln!("{}", line(Level::Info, event, fields));
}

fn line(level: Level, event: &str, fields: Value) -> Value {
    let mut map = Map::new();
    map.insert("level".into(), Value::from(level.as_str()));
    map.insert("event".into(), Value::from(event));
    if let Value::Object(fields) = fields {
        for (key, value) in fields {
            map.entry(key).or_insert(value);
        }
    }
    Value::Object(map)
}

/// Receives runtime facts that end up as metrics or events. Every method has
/// a no-op default so callers never depend on which build implements it.
pub trait Telemetry: Send + Sync {
    /// A reload finished; `result` is a closed set (`ok`, `invalid`,
    /// `restart_required`, `timeout`, `internal`).
    fn reload_result(&self, _result: &'static str) {}
    /// Per-config state of `kind` (`rate_limit`, `jwks`, `lua_pool`) with
    /// this id was reset by a reload.
    fn state_reset(&self, _kind: &'static str, _id: &str) {}
    /// Every request pinned to `generation` has finished.
    fn generation_drained(&self, _generation: u64) {}
    /// Number of configuration generations still serving requests.
    fn retained_generations(&self, _count: u64) {}
    /// One request finished.
    fn observe(&self, _obs: &Observation<'_>) {}
    /// A stream request started; it counts as active until the guard drops.
    fn stream_started(&self) -> Option<StreamGuard> {
        None
    }
}

/// The `Telemetry` used when nothing is wired in.
#[derive(Debug, Default, Clone, Copy)]
pub struct NoTelemetry;

impl Telemetry for NoTelemetry {}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn event_lines_carry_level_event_and_fields() {
        let value = line(Level::Info, "ready", json!({ "listeners": 2 }));
        assert_eq!(
            value,
            json!({ "level": "info", "event": "ready", "listeners": 2 })
        );
    }

    #[test]
    fn fields_cannot_override_level_or_event() {
        let value = line(Level::Warn, "x", json!({ "level": "debug", "event": "y" }));
        assert_eq!(value["level"], "warn");
        assert_eq!(value["event"], "x");
    }

    #[test]
    fn level_round_trips_through_the_global() {
        set_level(Level::Warn);
        assert_eq!(level(), Level::Warn);
        set_level(Level::Info);
        assert_eq!(level(), Level::Info);
    }

    #[test]
    fn levels_order_from_most_to_least_severe() {
        assert!(
            Level::Error < Level::Warn && Level::Warn < Level::Info && Level::Info < Level::Debug
        );
    }
}
```

Create `crates/gateway-runtime/src/telemetry.rs`:

```rust
//! The `Telemetry` used by `gatewayd serve`: metrics plus event lines.

use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use gateway_telemetry::{Metrics, Observation, StreamGuard};
use serde_json::json;

use crate::events::{Level, Telemetry, emit};

/// Feeds the metrics registry and writes reload-related events.
pub struct GatewayTelemetry {
    metrics: Arc<Metrics>,
}

impl GatewayTelemetry {
    pub fn new(metrics: Arc<Metrics>) -> Self {
        Self { metrics }
    }

    pub fn metrics(&self) -> &Arc<Metrics> {
        &self.metrics
    }
}

impl Telemetry for GatewayTelemetry {
    fn reload_result(&self, result: &'static str) {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0.0, |d| d.as_secs_f64());
        self.metrics.reload_result(result, now);
    }

    fn state_reset(&self, kind: &'static str, id: &str) {
        emit(
            Level::Info,
            "state_reset",
            json!({ "kind": kind, "id": id }),
        );
    }

    fn generation_drained(&self, generation: u64) {
        emit(
            Level::Info,
            "generation_drained",
            json!({ "generation": generation }),
        );
    }

    fn retained_generations(&self, count: u64) {
        self.metrics.set_retained_generations(count);
    }

    fn observe(&self, obs: &Observation<'_>) {
        self.metrics.observe(obs);
    }

    fn stream_started(&self) -> Option<StreamGuard> {
        Some(self.metrics.stream_started())
    }
}
```

Create `crates/gateway-runtime/src/pingora_log.rs`:

```rust
//! Pingora reports its own errors through the `log` crate. Without a logger
//! they are discarded; with `log_level: debug` they become JSON lines on the
//! access-log queue (bounded, never blocking a request). Only the level and
//! target are kept: Pingora's messages include the request summary (method,
//! path, host) and peer addresses.

use log::{LevelFilter, Log, Metadata, Record};
use serde_json::{Value, json};

use crate::access_log::AccessLog;
use crate::events::{self, Level};

struct PingoraLog {
    log: AccessLog,
}

fn line(record: &Record<'_>) -> Value {
    json!({
        "level": if record.level() == log::Level::Error { "error" } else { "warn" },
        "event": "pingora",
        "target": record.target(),
    })
}

impl Log for PingoraLog {
    fn enabled(&self, metadata: &Metadata<'_>) -> bool {
        metadata.level() <= log::Level::Warn && events::level() == Level::Debug
    }

    fn log(&self, record: &Record<'_>) {
        if self.enabled(record.metadata()) {
            self.log.record(&line(record));
        }
    }

    fn flush(&self) {}
}

/// Installs the sink once per process; later calls do nothing.
pub fn install_pingora_log(log: AccessLog) {
    if log::set_boxed_logger(Box::new(PingoraLog { log })).is_ok() {
        log::set_max_level(LevelFilter::Warn);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lines_keep_level_and_target_but_never_the_message() {
        let args = format_args!("Fail to proxy: GET /secret-path, host: api.localhost");
        let record = Record::builder()
            .level(log::Level::Error)
            .target("pingora_proxy")
            .args(args)
            .build();
        let value = line(&record);
        assert_eq!(
            value,
            json!({ "level": "error", "event": "pingora", "target": "pingora_proxy" })
        );
        assert!(!value.to_string().contains("secret-path"));
    }
}
```

Dependencies:
- workspace `Cargo.toml`: add `log = { version = "0.4", features = ["std"] }` (already locked at 0.4.35);
- `crates/gateway-runtime/Cargo.toml`: add `gateway-telemetry.workspace = true` and `log.workspace = true`;
- `apps/gatewayd/Cargo.toml`: add `gateway-telemetry.workspace = true`.

`lib.rs`:
- add `mod pingora_log;` and `mod telemetry;`;
- change the `events` re-export to `pub use events::{Level, NoTelemetry, Telemetry, emit, emit_lifecycle, level, set_level};`;
- add `pub use pingora_log::install_pingora_log;` and `pub use telemetry::GatewayTelemetry;`;
- add `METRICS_EXPOSED` to the `capability` re-export.

- [ ] **Step 3: Build the `Observation` in the proxy**

In `crates/gateway-runtime/src/proxy.rs`:
- Imports: add `use gateway_telemetry::{Observation, StreamGuard, access_line};` with the other external crates, and `use crate::events::{self, Telemetry};` with the crate imports.
- `GatewayProxy`: add the field `telemetry: Arc<dyn Telemetry>` and a matching last parameter in `GatewayProxy::new`.
- `RequestCtx`: add these fields before `_permit`, and initialise each to `None` in `new_ctx`:

```rust
    /// Request start until `upstream_peer` returned.
    pre_upstream: Option<Duration>,
    /// When `upstream_peer` returned; the upstream time starts here.
    upstream_started: Option<Instant>,
    /// `upstream_peer` returned until the upstream response head arrived.
    upstream_time: Option<Duration>,
    upstream_status: Option<u16>,
    _stream_guard: Option<StreamGuard>,
```

- `request_filter`, in the `if ctx.stream {` block right after `session.set_read_timeout(…)`, add:

```rust
            ctx._stream_guard = self.telemetry.stream_started();
```

- `upstream_peer`, right before `Ok(Box::new(peer))`, add:

```rust
        ctx.pre_upstream = Some(ctx.started.elapsed());
        ctx.upstream_started = Some(Instant::now());
```

- Add this hook before `response_filter`:

```rust
    async fn upstream_response_filter(
        &self,
        _session: &mut Session,
        upstream_response: &mut ResponseHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        ctx.upstream_status = Some(upstream_response.status.as_u16());
        ctx.upstream_time = ctx.upstream_started.map(|t| t.elapsed());
        Ok(())
    }
```

- Replace `logging` with the version below. It keeps every field V4 logs. `jwt_policy` comes from V4's `ctx.identity`; if V4 named it differently, use V4's name.

```rust
    async fn logging(&self, session: &mut Session, e: Option<&Error>, ctx: &mut RequestCtx) {
        let status = session.response_written().map(|r| r.status.as_u16());
        let error = ctx.error.or_else(|| e.map(|e| classify(e).1));
        let config = ctx.snapshot.config();
        let route_id = ctx.route_index.map(|i| config.routes[i].id.as_str());
        let request = session.req_header();
        let obs = Observation {
            request_id: &ctx.request_id,
            generation: ctx.snapshot.generation(),
            listener_id: &self.listener_id,
            protocol: if session.is_http2() { "h2" } else { "http/1.1" },
            tls: session.digest().is_some_and(|d| d.ssl_digest.is_some()),
            client_ip: session
                .client_addr()
                .and_then(|a| a.as_inet())
                .map(|a| a.ip()),
            method: request.method.as_str(),
            path: request.uri.path(),
            route_id,
            backend_id: ctx.backend_id.as_deref(),
            upstream: ctx.upstream,
            status,
            upstream_status: ctx.upstream_status,
            error,
            duration: ctx.started.elapsed(),
            pre_upstream: ctx.pre_upstream,
            upstream_time: ctx.upstream_time,
            bytes_in: session.body_bytes_read() as u64,
            bytes_out: session.body_bytes_sent() as u64,
            stream: ctx.stream,
            deadline_exceeded: false,
            jwt_policy: ctx.identity.as_ref().map(|i| i.policy_id.as_str()),
            policy: None,
            plugin: None,
        };
        self.telemetry.observe(&obs);
        if let Some(line) = access_line(events::level().into(), &obs) {
            self.log.record(&line);
        }
    }
```

Remove the `SystemTime`/`UNIX_EPOCH` imports only if nothing else uses them. `next_request_id` still does, so they stay.

- [ ] **Step 4: Hooks, telemetry start and warnings**

`crates/gateway-runtime/src/server.rs`: add `metrics: Option<Arc<Metrics>>` to `ServerHooks` (default `None`). In `build_server`, register the in-flight gauge and pass the telemetry to every proxy:

```diff
diff --git a/crates/gateway-runtime/src/server.rs b/crates/gateway-runtime/src/server.rs
index 984b0b5..edfe167 100644
--- a/crates/gateway-runtime/src/server.rs
+++ b/crates/gateway-runtime/src/server.rs
@@ -9,6 +9,7 @@ use pingora::server::UnixShutdownSignalWatch;
 use pingora::server::configuration::ServerConf;
 use pingora::server::{RunArgs, Server, ShutdownSignal, ShutdownSignalWatch};
 
+use gateway_telemetry::Metrics;
 use pingora::services::ServiceWithDependents;
 
 use crate::access_log::AccessLog;
@@ -24,9 +25,11 @@ pub const GRACE_PERIOD_SECONDS: u64 = 55;
 pub const SHUTDOWN_TIMEOUT_SECONDS: u64 = 5;
 
 /// What `serve` plugs into the server besides the listeners: the telemetry
-/// sink every proxy reports to, and any extra Pingora services.
+/// sink every proxy reports to, the metrics registry (for the in-flight
+/// gauge), and any extra Pingora services.
 pub struct ServerHooks {
     pub telemetry: Arc<dyn Telemetry>,
+    pub metrics: Option<Arc<Metrics>>,
     pub extra_services: Vec<Box<dyn ServiceWithDependents>>,
 }
 
@@ -34,6 +37,7 @@ impl Default for ServerHooks {
     fn default() -> Self {
         Self {
             telemetry: Arc::new(NoTelemetry),
+            metrics: None,
             extra_services: Vec::new(),
         }
     }
@@ -60,6 +64,12 @@ pub fn build_server(
 
     let snapshot = store.load();
     let in_flight = InFlight::new(snapshot.config().native.spec.limits.max_in_flight);
+    if let Some(metrics) = &hooks.metrics {
+        let gauge = Arc::clone(&in_flight);
+        metrics.register_gauge("in_flight", "Requests being handled.", move || {
+            gauge.current() as f64
+        });
+    }
     assert_eq!(
         tls.len(),
         snapshot.config().listeners.len(),
@@ -71,6 +81,7 @@ pub fn build_server(
             Arc::clone(&store),
             Arc::clone(&in_flight),
             log.clone(),
+            Arc::clone(&hooks.telemetry),
         );
         let mut options = HttpServerOptions::default();
         // HTTPS listeners negotiate h2 through ALPN instead.
```

`crates/gateway-runtime/src/capability.rs`: replace `telemetry_warnings` with the version below. The two `NOT_ENFORCED` lines for `metrics_address` and `log_level` are removed. The deadline warnings stay until Task 5.

```rust
pub const METRICS_EXPOSED: &str = "METRICS_EXPOSED";

/// Telemetry and deadline warnings (owned by V7): a metrics endpoint
/// reachable from other hosts (`/metrics` has no authentication), and the
/// total deadline until Task 5 enforces it.
pub fn telemetry_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let exposed = config
        .native
        .spec
        .telemetry
        .metrics_address
        .parse::<std::net::SocketAddr>()
        .is_ok_and(|a| !a.ip().is_loopback());
    let mut warnings = Vec::new();
    if exposed {
        warnings.push(Problem::new(
            METRICS_EXPOSED,
            "/spec/telemetry/metrics_address",
            "the metrics endpoint is reachable from other hosts and has no authentication",
        ));
    }
    let spec = &config.native.spec;
    if spec.timeouts.total_ms > 0 {
        warnings.push(Problem::new(NOT_ENFORCED, "/spec/timeouts/total_ms", "the total request deadline is not enforced yet; connect, upstream header and idle timeouts are"));
    }
    for (i, r) in spec.routes.iter().enumerate() {
        if r.total_timeout_ms.is_some_and(|t| t > 0) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/routes/{i}/total_timeout_ms"),
                "the total request deadline is not enforced yet",
            ));
        }
    }
    warnings
}
```

`apps/gatewayd/src/serve.rs`: apply this diff. It implements `start_telemetry`, creates the access log before telemetry starts, registers the `generation` and `access_log_dropped_total` sources, and includes the metrics address in `starting` and in the readiness probe.

```diff
diff --git a/apps/gatewayd/src/serve.rs b/apps/gatewayd/src/serve.rs
index 7aa1e87..94f3863 100644
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -3,18 +3,20 @@ use std::sync::Arc;
 use std::sync::atomic::{AtomicBool, Ordering};
 use std::time::{Duration, Instant};
 
-use gateway_config::{CompiledConfig, CompiledListener, Problem};
+use gateway_config::{CompiledConfig, CompiledListener, Problem, codes};
 use gateway_runtime::{
-    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, Level, NoTelemetry, ServerHooks, Snapshot,
-    SnapshotStore, TLS_UNAVAILABLE, Telemetry, build_server, emit, listener_tls, run_args,
-    startup_warnings, unavailable_capabilities,
+    ACCESS_LOG_THREAD, AccessLog, ENDPOINT_UNRESOLVED, GatewayTelemetry, ServerHooks, Snapshot,
+    SnapshotStore, TLS_UNAVAILABLE, build_server, emit_lifecycle, install_pingora_log,
+    listener_tls, run_args, set_level, startup_warnings, unavailable_capabilities,
 };
+use gateway_telemetry::{Metrics, MetricsServer};
 use serde_json::json;
 
 use crate::cli::ServeArgs;
 use crate::{config_file, exit, output};
 
 pub const LISTENER_UNAVAILABLE: &str = "LISTENER_UNAVAILABLE";
+pub const METRICS_UNAVAILABLE: &str = "METRICS_UNAVAILABLE";
 
 /// Access log queue length; entries beyond it are dropped and counted.
 const ACCESS_LOG_CAPACITY: usize = 4096;
@@ -154,16 +156,12 @@ fn wait_for_listeners(addresses: &[SocketAddr], timeout: Duration) -> bool {
 /// Ends the startup phase once every listener accepts connections: logs
 /// `event=ready` and lets request-path panics stop being fatal. If they never
 /// do (Pingora gave up binding), reports `LISTENER_UNAVAILABLE` and exits.
-fn spawn_readiness(addresses: Vec<SocketAddr>) {
+fn spawn_readiness(addresses: Vec<SocketAddr>, listeners: usize) {
     std::thread::Builder::new()
         .name("readiness".into())
         .spawn(move || {
             if wait_for_listeners(&addresses, READY_TIMEOUT) {
-                emit(
-                    Level::Info,
-                    "ready",
-                    json!({ "listeners": addresses.len() }),
-                );
+                emit_lifecycle("ready", json!({ "listeners": listeners }));
                 FATAL.store(false, Ordering::SeqCst);
             } else {
                 eprintln!(
@@ -192,7 +190,7 @@ fn overlaps(a: SocketAddr, b: SocketAddr) -> bool {
 /// endpoints are I/O (3); unusable TLS material is configuration (1).
 fn exit_code(problem: &Problem) -> u8 {
     match problem.code {
-        TLS_UNAVAILABLE | ENDPOINT_UNRESOLVED => exit::IO,
+        TLS_UNAVAILABLE | ENDPOINT_UNRESOLVED | METRICS_UNAVAILABLE => exit::IO,
         _ => exit::CONFIG,
     }
 }
@@ -202,10 +200,39 @@ fn start_admin(_config: &CompiledConfig) -> Result<(), Problem> {
     Ok(())
 }
 
-/// Starts metrics and log-level handling (V7) and returns the telemetry sink
-/// the proxies report to. The seam starts nothing.
-fn start_telemetry(_config: &CompiledConfig) -> Result<Arc<dyn Telemetry>, Problem> {
-    Ok(Arc::new(NoTelemetry))
+/// Applies `log_level`, routes Pingora's own log through the access-log
+/// queue, and opens the metrics endpoint. Binding happens here, before
+/// traffic, so a busy address fails startup with `METRICS_UNAVAILABLE`.
+fn start_telemetry(
+    config: &CompiledConfig,
+    log: &AccessLog,
+) -> Result<(Arc<GatewayTelemetry>, SocketAddr), Problem> {
+    let telemetry = &config.native.spec.telemetry;
+    set_level(telemetry.log_level.into());
+    install_pingora_log(log.clone());
+    let pointer = "/spec/telemetry/metrics_address";
+    let address: SocketAddr = telemetry.metrics_address.parse().map_err(|_| {
+        Problem::new(
+            codes::INVALID_ADDRESS,
+            pointer,
+            "metrics_address must be an IP address and port",
+        )
+    })?;
+    let metrics = Metrics::new(env!("CARGO_PKG_VERSION"));
+    let server = MetricsServer::start(address, Arc::clone(&metrics)).map_err(|error| {
+        Problem::new(
+            METRICS_UNAVAILABLE,
+            pointer,
+            format!("cannot bind the metrics endpoint: {}", error.kind()),
+        )
+    })?;
+    let dropped = log.clone();
+    metrics.register_counter(
+        "access_log_dropped_total",
+        "Access log lines dropped because the queue was full.",
+        move || dropped.dropped() as f64,
+    );
+    Ok((Arc::new(GatewayTelemetry::new(metrics)), server.address()))
 }
 
 fn fail(args: &ServeArgs, problem: Problem) -> u8 {
@@ -271,23 +298,38 @@ pub fn run(args: &ServeArgs) -> u8 {
     if let Err(problem) = start_admin(snapshot.config()) {
         return fail(args, problem);
     }
-    let telemetry = match start_telemetry(snapshot.config()) {
-        Ok(telemetry) => telemetry,
+    let log = AccessLog::start(ACCESS_LOG_CAPACITY);
+    let (telemetry, metrics_address) = match start_telemetry(snapshot.config(), &log) {
+        Ok(started) => started,
         Err(problem) => return fail(args, problem),
     };
     let store = Arc::new(SnapshotStore::new(snapshot));
+    let metrics = Arc::clone(telemetry.metrics());
+    let generation = Arc::clone(&store);
+    metrics.register_gauge(
+        "generation",
+        "Configuration generation serving new requests.",
+        move || generation.load().generation() as f64,
+    );
     let hooks = ServerHooks {
         telemetry,
+        metrics: Some(metrics),
         ..ServerHooks::default()
     };
-    let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY), tls, hooks);
-    emit(
-        Level::Info,
+    let server = build_server(store, log, tls, hooks);
+    emit_lifecycle(
         "starting",
-        json!({ "generation": 1, "listeners": listeners }),
+        json!({
+            "generation": 1,
+            "listeners": listeners,
+            "metrics_address": metrics_address.to_string(),
+        }),
     );
     drop(probes);
-    spawn_readiness(addresses);
+    let listener_count = addresses.len();
+    let mut ready_addresses = addresses;
+    ready_addresses.push(metrics_address);
+    spawn_readiness(ready_addresses, listener_count);
     server.run(run_args());
     exit::OK
 }
```

`crates/gateway-runtime/tests/runtime.rs`:
- `warnings_name_every_unapplied_setting` now expects `["/spec/admin/socket_path", "/spec/timeouts/total_ms", "/spec/routes/0/total_timeout_ms", "/spec/policies/0"]`. Task 5 removes the two deadline entries. If V4 changed that test's policy line, keep V4's version.
- Replace `warnings_are_split_by_owner`, and add a test for the exposed warning, both shown below. Add `METRICS_EXPOSED` to the imports.

```rust
#[test]
fn warnings_are_split_by_owner() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["timeouts"]["total_ms"] = json!(30000);
    let config = compile(&doc);
    assert_eq!(
        pointers(&admin_warnings(&config)),
        ["/spec/admin/socket_path"]
    );
    assert_eq!(
        pointers(&telemetry_warnings(&config)),
        ["/spec/timeouts/total_ms"]
    );
}

#[test]
fn a_metrics_endpoint_off_loopback_is_flagged() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["telemetry"]["metrics_address"] = json!("0.0.0.0:9090");
    let warnings = telemetry_warnings(&compile(&doc));
    assert_eq!(warnings.len(), 1);
    assert_eq!(warnings[0].code, METRICS_EXPOSED);
    assert_eq!(warnings[0].pointer, "/spec/telemetry/metrics_address");
}
```

- [ ] **Step 5: Run everything**

Run:
```bash
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration -q
```
Expected:
- clippy is clean;
- every Rust test passes, including `pingora_log::tests::lines_keep_level_and_target_but_never_the_message` and `events::tests::level_round_trips_through_the_global`;
- the E2E suite passes, with the 9 tests in `test_telemetry.py` and all existing tests (V4's access-log tests still see `jwt_policy`).

Each test in `test_telemetry.py` guards one behaviour:
- `test_credentials_never_reach_logs_or_metrics` runs at `debug`, so the Pingora sink is active, and checks that the canary appears in neither stderr nor `/metrics`.
- `test_active_streams_gauge_follows_open_streams` keeps a reference to `iter_lines()`. Dropping the temporary generator closes the httpx stream, which is the bug the prototype hit.

- [ ] **Step 6: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-runtime apps/gatewayd tests/integration/conftest.py tests/integration/test_telemetry.py
git commit -m "Expose metrics, write schema-1 access logs and apply log_level

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Best-effort total request deadline

**Files:**
- Modify: `crates/gateway-runtime/src/{deadline,proxy,capability,lib}.rs`, `crates/gateway-runtime/tests/runtime.rs`, `tests/integration/upstreams.py`
- Create: `tests/integration/test_overload.py`

**Interfaces:**
- Consumes: the `Deadline` stub and its two body-filter checks (Task 1); `make_config(route_total_timeout_ms=…)` (Task 4).
- Produces:
  - `DEADLINE_EXCEEDED = "deadline_exceeded"`;
  - `Deadline::{start(started: Instant, total_ms: u64), is_set(), expired(), cap(Duration) -> Duration}`; `check()` now fails with `ErrorType::Custom(DEADLINE_EXCEEDED)`;
  - `classify` maps that error to `(504, "deadline_exceeded")`;
  - the upstream route `/api/drip?chunks=N&gap_ms=M`;
  - `test_overload.py` with `wait_until(check, timeout, message)`.

- [ ] **Step 1: Write the failing tests**

Add the `/api/drip` handler to `tests/integration/upstreams.py`. Dispatch it in `_handle`, after the `/api/events` branch:

```python
        if self.path.startswith("/api/drip"):
            self._drip()
            return
```

Add the method next to `_events`:

```python
    def _drip(self) -> None:
        """Headers at once, then `chunks` chunks `gap_ms` apart (query
        parameters, defaults 5 and 400), chunked."""
        query = parse_qs(urlsplit(self.path).query)
        chunks = int(query.get("chunks", ["5"])[0])
        gap = int(query.get("gap_ms", ["400"])[0]) / 1000
        self.send_response(200)
        self.send_header("content-type", "text/plain")
        self.send_header("transfer-encoding", "chunked")
        self.end_headers()
        try:
            for i in range(chunks):
                if i:
                    time.sleep(gap)
                data = f"chunk-{i}\n".encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
```

Create `tests/integration/test_overload.py` with this content. Task 6 appends to it.

```python
"""Resource protection and the best-effort total deadline (V7)."""

from __future__ import annotations

import json
import resource
import socket
import subprocess
import threading
import time

import httpx

from conftest import backend, gatewayd_bin, make_config
from test_telemetry import sample

HOST = {"host": "api.localhost"}


def wait_until(check, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, message
        time.sleep(0.1)


def test_total_deadline_before_headers_is_504(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts={"total_ms": 600}))
    started = time.monotonic()
    r = httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=10)  # upstream answers after 1.5 s
    elapsed = time.monotonic() - started
    assert r.status_code == 504
    assert r.json()["code"] == "deadline_exceeded"
    assert elapsed < 1.4
    line = next(l for l in gw.access_log() if l["path"] == "/api/slow")
    assert line["deadline_exceeded"] is True


def test_route_total_timeout_overrides_the_global_one(start_gateway, echo, port):
    up = echo()
    config = make_config(
        port, [backend("echo", up.address)], timeouts={"total_ms": 0}, route_total_timeout_ms=600
    )
    gw = start_gateway(config)
    assert httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=10).status_code == 504


def test_total_deadline_after_headers_closes_within_the_overshoot_bound(start_gateway, echo, port):
    """Headers are sent at once, then chunks every 400 ms. The deadline (800 ms)
    is checked before each chunk, so the body is cut; the bound is the
    deadline plus the upstream read timeout (1000 ms)."""
    up = echo()
    gw = start_gateway(
        make_config(
            port,
            [backend("echo", up.address)],
            timeouts={"total_ms": 800, "upstream_header_ms": 1000},
        )
    )
    started = time.monotonic()
    received = b""
    with httpx.Client(timeout=10) as c:
        with c.stream("GET", f"{gw.url}/api/drip?chunks=10&gap_ms=400", headers=HOST) as r:
            assert r.status_code == 200
            try:
                for chunk in r.iter_bytes():
                    received += chunk
            except httpx.HTTPError:
                pass  # the gateway closed the connection mid-body
    elapsed = time.monotonic() - started
    assert b"chunk-9" not in received
    assert elapsed < 0.8 + 1.0 + 1.0  # deadline + read timeout + slack
    line = next(l for l in gw.access_log() if l["path"] == "/api/drip")
    assert line["deadline_exceeded"] is True


def test_streams_are_exempt_from_the_total_deadline(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], timeouts={"total_ms": 500}))
    with httpx.Client(timeout=10) as c:
        r = c.get(f"{gw.url}/api/events?gap_ms=400", headers={**HOST, "accept": "text/event-stream"})
    assert r.status_code == 200
    assert "data: three" in r.text
```

Run: `cargo build --release --locked -p gatewayd && python3 -m pytest tests/integration/test_overload.py -q`
Expected:
- the first two tests fail, because the slow upstream answers 200 after about 1.5 s;
- `test_total_deadline_after_headers_closes_within_the_overshoot_bound` fails, because all 10 chunks arrive;
- `test_streams_are_exempt_from_the_total_deadline` passes.

- [ ] **Step 2: Implement the deadline**

Replace `crates/gateway-runtime/src/deadline.rs` with:

```rust
//! Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`).
//!
//! Best effort on Pingora 0.9.1: the deadline shortens the connect, upstream
//! read and downstream write timeouts and is checked before the response head
//! and before every body chunk. The upstream read timeout is fixed before the
//! request is sent, so a stall after the first response chunk can overshoot
//! the deadline by up to that timeout.

use std::time::{Duration, Instant};

use pingora::{Error, ErrorType, Result};

/// Gateway error code (and Pingora custom error) for an expired deadline.
pub const DEADLINE_EXCEEDED: &str = "deadline_exceeded";

/// The deadline of one request; `None` means no deadline applies.
#[derive(Debug, Default)]
pub struct Deadline {
    at: Option<Instant>,
}

impl Deadline {
    /// No deadline: `check` always passes.
    pub fn none() -> Self {
        Self { at: None }
    }

    /// A deadline `total_ms` after `started`; 0 means none.
    pub fn start(started: Instant, total_ms: u64) -> Self {
        Self {
            at: (total_ms > 0).then(|| started + Duration::from_millis(total_ms)),
        }
    }

    pub fn is_set(&self) -> bool {
        self.at.is_some()
    }

    pub fn expired(&self) -> bool {
        self.at.is_some_and(|at| Instant::now() >= at)
    }

    /// `timeout`, shortened to the time left (at least 1 ms, so a timeout
    /// fires instead of meaning "none").
    pub fn cap(&self, timeout: Duration) -> Duration {
        match self.at {
            Some(at) => timeout
                .min(at.saturating_duration_since(Instant::now()))
                .max(Duration::from_millis(1)),
            None => timeout,
        }
    }

    /// Called before the response head and before each body chunk.
    pub fn check(&self) -> Result<()> {
        if self.expired() {
            return Error::e_explain(
                ErrorType::Custom(DEADLINE_EXCEEDED),
                "total request deadline exceeded",
            );
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn zero_means_no_deadline() {
        let d = Deadline::start(Instant::now(), 0);
        assert!(!d.is_set());
        assert!(d.check().is_ok());
        assert_eq!(d.cap(Duration::from_secs(5)), Duration::from_secs(5));
    }

    #[test]
    fn cap_shortens_to_the_time_left() {
        let d = Deadline::start(Instant::now(), 200);
        assert!(d.cap(Duration::from_secs(5)) <= Duration::from_millis(200));
        assert_eq!(d.cap(Duration::from_millis(10)), Duration::from_millis(10));
    }

    #[test]
    fn an_expired_deadline_fails_the_check_with_its_code() {
        let d = Deadline::start(Instant::now() - Duration::from_secs(1), 100);
        assert!(d.expired());
        let e = d.check().unwrap_err();
        assert_eq!(e.etype(), &ErrorType::Custom(DEADLINE_EXCEEDED));
        assert_eq!(d.cap(Duration::from_secs(5)), Duration::from_millis(1));
    }
}
```

`lib.rs`: change the re-export to `pub use deadline::{DEADLINE_EXCEEDED, Deadline};`.

Changes in `proxy.rs`:
- Imports: replace `use crate::deadline::Deadline;` with `use crate::deadline::{DEADLINE_EXCEEDED, Deadline};`.
- `request_filter`: bind `let timeouts = snapshot.config().native.spec.timeouts;` right before the stream block, and change the block to:

```rust
        if ctx.stream {
            // Pingora's 60 s default would end a quiet WebSocket client
            // early. No-op for HTTP/2 downstreams, which have no read timeout.
            let idle = timeouts.stream_idle();
            session.set_read_timeout(Some(Duration::from_millis(idle)));
            ctx._stream_guard = self.telemetry.stream_started();
        } else {
            // Streams are exempt from the total deadline (they keep
            // stream_idle_ms); 0 means no deadline.
            let total = route.total_timeout_ms.unwrap_or(timeouts.total_ms);
            ctx.deadline = Deadline::start(ctx.started, total);
        }
```

- `upstream_peer`: replace the `connection_timeout` line with the block below, and wrap the read timeout as shown:

```rust
        let connect = ctx.deadline.cap(Duration::from_millis(timeouts.connect_ms));
        peer.options.connection_timeout = Some(connect);
        if ctx.deadline.is_set() {
            peer.options.total_connection_timeout = Some(connect);
        }
```
```rust
        peer.options.read_timeout = Some(ctx.deadline.cap(Duration::from_millis(read_ms)));
```

- `response_filter`: make this the first statement:

```rust
        // Last moment a deadline can still become a 504 for the client.
        ctx.deadline.check()?;
```

- `fail_to_proxy`: replace `let (status, code) = classify(e);` and the following `ctx.error = Some(code);` with:

```rust
        let (status, mut code) = classify(e);
        // A timeout shortened by the total deadline is the deadline's doing.
        if status == 504 && ctx.deadline.expired() {
            code = DEADLINE_EXCEEDED;
        }
        ctx.error = Some(code);
```

- `classify`: add this arm right after `HTTPStatus(413) => (413, "body_too_large"),`:

```rust
        Custom(code) if *code == DEADLINE_EXCEEDED => (504, DEADLINE_EXCEEDED),
```

- `logging`: set `deadline_exceeded: error == Some(DEADLINE_EXCEEDED),`.

`capability.rs`: `telemetry_warnings` keeps only the `METRICS_EXPOSED` check, as in the final version below. Delete the `total_ms` and route `total_timeout_ms` warnings.

```rust
pub const METRICS_EXPOSED: &str = "METRICS_EXPOSED";

/// Telemetry warnings (owned by V7): a metrics endpoint reachable from other
/// hosts. `/metrics` has no authentication.
pub fn telemetry_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let exposed = config
        .native
        .spec
        .telemetry
        .metrics_address
        .parse::<std::net::SocketAddr>()
        .is_ok_and(|a| !a.ip().is_loopback());
    if exposed {
        vec![Problem::new(
            METRICS_EXPOSED,
            "/spec/telemetry/metrics_address",
            "the metrics endpoint is reachable from other hosts and has no authentication",
        )]
    } else {
        Vec::new()
    }
}
```

`runtime.rs`:
- `warnings_name_every_unapplied_setting` now expects `["/spec/admin/socket_path", "/spec/policies/0"]`;
- in `warnings_are_split_by_owner`, assert `telemetry_warnings(&config).is_empty()` and drop its `total_ms` line.

- [ ] **Step 3: Run the tests**

Run: `cargo test --locked -p gateway-runtime && cargo build --release --locked -p gatewayd && python3 -m pytest tests/integration/test_overload.py -q`
Expected:
- the 3 `deadline::tests` pass, along with the existing runtime tests;
- all 5 E2E tests pass;
- in the after-headers test, `chunk-9` never arrives, and the elapsed time stays below 2.8 s (an 800 ms deadline plus the 1000 ms read timeout plus 1 s slack).

- [ ] **Step 4: Mutation check (proves the tests guard the behaviour)**

Temporarily, without committing, replace `ctx.deadline = Deadline::start(ctx.started, total);` with `let _ = Deadline::start(ctx.started, total);`. Rebuild the release binary and run `test_overload.py`. Expected: the 3 deadline tests (all but the stream exemption) fail. Restore the line, rebuild, and run again: everything passes. Record both outputs in the report.

- [ ] **Step 5: Lint and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace && python3 -m pytest tests/integration -q`
Expected: all pass.

```bash
git add crates/gateway-runtime tests/integration/upstreams.py tests/integration/test_overload.py
git commit -m "Enforce timeouts.total_ms as a best-effort deadline

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Resource protection: slow clients, overload, log back-pressure, EMFILE

**Files:**
- Modify: `crates/gateway-runtime/src/proxy.rs`, `tests/integration/upstreams.py`, `tests/integration/test_overload.py`

**Interfaces:**
- Consumes: `Deadline::cap` (Task 5); `Gateway.metrics()` (Task 4).
- Produces: `fn write_timeout(deadline: &Deadline, stream: bool, timeouts: &gateway_config::Timeouts) -> Duration` (private), and the upstream route `/api/big?bytes=N`.

- [ ] **Step 1: Write the failing tests**

Add `/api/big` to `upstreams.py`: dispatch it after the `/api/drip` branch with `if self.path.startswith("/api/big"): self._big(); return`, and add:

```python
    def _big(self) -> None:
        """`bytes` (query parameter) of zeros with a content-length, written in
        64 KiB pieces; a client that stops reading stalls the writes."""
        size = int(parse_qs(urlsplit(self.path).query).get("bytes", ["0"])[0])
        self.send_response(200)
        self.send_header("content-type", "application/octet-stream")
        self.send_header("content-length", str(size))
        self.end_headers()
        piece = b"\0" * 65536
        try:
            for start in range(0, size, len(piece)):
                self.wfile.write(piece[: size - start])
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
```

Append to `tests/integration/test_overload.py`:

```python


def test_max_in_flight_rejects_and_counts(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_in_flight": 1}))
    slow = threading.Thread(target=lambda: httpx.get(f"{gw.url}/api/slow", headers=HOST, timeout=10))
    slow.start()
    wait_until(lambda: sample(gw.metrics(), "gatewayd_in_flight") == 1, 5, "slow request not in flight")
    r = httpx.get(f"{gw.url}/api/x", headers=HOST, timeout=10)
    slow.join()
    assert r.status_code == 503
    assert r.json()["code"] == "overloaded"
    wait_until(
        lambda: sample(gw.metrics(), "gatewayd_overload_rejections_total") == 1, 5, "rejection not counted"
    )


def test_a_client_that_stops_reading_releases_its_slot(start_gateway, echo, port):
    """Pingora has no downstream write timeout by default; without one this
    client would hold the only in-flight slot forever."""
    up = echo()
    config = make_config(
        port,
        [backend("echo", up.address)],
        limits={"max_in_flight": 1},
        timeouts={"idle_ms": 1000},
    )
    gw = start_gateway(config)
    stalled = socket.socket()
    stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    stalled.connect(("127.0.0.1", gw.port))
    stalled.sendall(b"GET /api/big?bytes=67108864 HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
    wait_until(lambda: sample(gw.metrics(), "gatewayd_in_flight") == 1, 5, "big download not in flight")
    # Never read: the gateway's writes stall, then the 1 s write timeout ends it.
    wait_until(
        lambda: httpx.get(f"{gw.url}/api/x", headers=HOST, timeout=10).status_code == 200,
        15,
        "the stalled client kept its in-flight slot",
    )
    stalled.close()


def test_an_unread_stderr_pipe_drops_log_lines_but_keeps_serving(tmp_path, echo, port):
    up = echo()
    config = make_config(port, [backend("echo", up.address)])
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    proc = subprocess.Popen(
        [str(gatewayd_bin()), "serve", "--config", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        metrics_url = None
        for raw in proc.stderr:  # read only until ready, then never again
            line = json.loads(raw) if raw.startswith(b"{") else {}
            if line.get("event") == "starting":
                metrics_url = f"http://{line['metrics_address']}/metrics"
            if line.get("event") == "ready":
                break
        assert metrics_url
        with httpx.Client(timeout=10) as c:
            for i in range(6000):  # far more log bytes than a pipe buffer holds
                assert c.get(f"http://127.0.0.1:{port}/api/{i}", headers=HOST).status_code == 200
            text = c.get(metrics_url).text
        assert sample(text, "gatewayd_access_log_dropped_total") > 0
        assert sample(text, "gatewayd_in_flight") == 0
    finally:
        proc.kill()
        proc.wait()


def test_running_out_of_file_descriptors_is_survived(tmp_path, echo, port):
    up = echo()
    config = make_config(port, [backend("echo", up.address)])
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(config))
    log = open(tmp_path / "gatewayd.stderr", "wb")
    limit = 256

    def low_nofile() -> None:
        resource.setrlimit(resource.RLIMIT_NOFILE, (limit, limit))

    proc = subprocess.Popen(
        [str(gatewayd_bin()), "serve", "--config", str(path)],
        stdout=subprocess.DEVNULL,
        stderr=log,
        preexec_fn=low_nofile,
    )
    idle: list[socket.socket] = []
    try:
        wait_until(lambda: b'"event":"ready"' in (tmp_path / "gatewayd.stderr").read_bytes(), 40, "not ready")
        for _ in range(limit + 64):  # more connections than the gateway can accept
            s = socket.socket()
            s.settimeout(2)
            try:
                s.connect(("127.0.0.1", port))
            except OSError:
                s.close()
                break
            idle.append(s)
        for s in idle:
            s.close()
        idle.clear()
        # Pingora sleeps 1 s after EMFILE; once descriptors are free it serves.
        wait_until(
            lambda: _ok(f"http://127.0.0.1:{port}/api/x"), 20, "the gateway did not recover after EMFILE"
        )
        assert proc.poll() is None
    finally:
        for s in idle:
            s.close()
        proc.kill()
        proc.wait()
        log.close()


def _ok(url: str) -> bool:
    try:
        return httpx.get(url, headers=HOST, timeout=3).status_code == 200
    except httpx.HTTPError:
        return False
```

Run: `python3 -m pytest tests/integration/test_overload.py -q`
Expected: `test_a_client_that_stops_reading_releases_its_slot` fails ("the stalled client kept its in-flight slot"). Without a write timeout the stalled download holds the only slot. The other new tests already pass: the counter, the access-log queue and Pingora's EMFILE back-off exist already. They are regression guards, and this task proves them.

- [ ] **Step 2: Add the downstream write timeout**

In `proxy.rs` `request_filter`, right after the stream/deadline block from Task 5, add:

```rust
        // Pingora has no downstream write timeout by default, so a client
        // that stops reading would hold its in-flight slot forever.
        session.set_write_timeout(Some(write_timeout(&ctx.deadline, ctx.stream, &timeouts)));
```

Add this function after `impl ProxyHttp for GatewayProxy`:

```rust
/// Downstream write timeout: a stream may stay quiet for `stream_idle_ms`;
/// any other request gets `idle_ms`, shortened to what is left of its
/// total deadline.
fn write_timeout(
    deadline: &Deadline,
    stream: bool,
    timeouts: &gateway_config::Timeouts,
) -> Duration {
    if stream {
        Duration::from_millis(timeouts.stream_idle())
    } else {
        deadline.cap(Duration::from_millis(timeouts.idle_ms))
    }
}
```

- [ ] **Step 3: Run the tests and the mutation check**

Run: `cargo build --release --locked -p gatewayd && python3 -m pytest tests/integration/test_overload.py -q`
Expected: 8 passed.

Temporarily replace the `set_write_timeout` line with `let _ = write_timeout(&ctx.deadline, ctx.stream, &timeouts);`. Rebuild and run: `test_a_client_that_stops_reading_releases_its_slot` must fail. Restore the line, rebuild, run again, and record both outputs.

- [ ] **Step 4: Full verification and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace && python3 -m pytest tests/integration -q`
Expected: all pass (70 E2E on `main@492d819` plus V4/V5's own).

```bash
git add crates/gateway-runtime/src/proxy.rs tests/integration/upstreams.py tests/integration/test_overload.py
git commit -m "Bound slow clients with a downstream write timeout; test overload paths

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Performance baseline script (NFR-02/03)

**Files:**
- Create: `tests/performance/baseline.py`

**Interfaces:**
- Consumes:
  - from `tests/integration/conftest.py`: `Gateway`, `make_config`, `backend`;
  - from `upstreams.py`: `EchoServer`, `free_port`;
  - the `gatewayd_stage_duration_seconds` histogram and the process metrics (Tasks 2 and 4).
- Produces: a JSON results file. Fields:
  - `versions`, `profile`, `oha` (the raw oha output), `trend` (RSS and fd counts every 10 s);
  - `gateway_requests`, `gateway_error_rate`, `pre_upstream_p99_seconds_bucket`, `peak_rss_bytes`;
  - `nfr` with each of NFR-02 error rate, NFR-02 stage p99 and NFR-03 RSS set to pass, fail or "not measured".
  Exit code 1 if anything fails.

- [ ] **Step 1: Write the script**

```python
"""NFR-02/03 baseline: constant-rate load through `gatewayd serve`.

Not part of CI. Runs `oha` at a fixed rate against 100 routes on one local
echo upstream, samples /metrics every 10 s, and writes one JSON file with
the raw oha output, versions, the RSS/fd trend and the internal p99 of the
`pre_upstream` stage. Results are compared against NFR-02/03 and written
as measured, pass or fail; nothing is hidden.

    python3 tests/performance/baseline.py --output baseline.json \
        [--rate 1000] [--duration 900] [--routes 100] [--oha oha]
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

import httpx  # noqa: E402

from conftest import Gateway, backend, make_config  # noqa: E402
from upstreams import EchoServer, free_port  # noqa: E402

NFR02_ERROR_RATE = 0.001  # gateway errors < 0.1 %
NFR02_P99_SECONDS = 0.005  # internal stage p99 <= 5 ms
NFR03_RSS_BYTES = 512 * 1024 * 1024  # RSS <= 512 MiB


def config(port: int, upstream: str, routes: int) -> dict:
    doc = make_config(port, [backend("echo", upstream)], limits={"max_in_flight": 4096})
    template = doc["spec"]["routes"][0]
    doc["spec"]["routes"] = [
        {**template, "id": f"r{i}", "matches": [{"path": {"type": "PathPrefix", "value": f"/r{i}/"}, "methods": ["GET"]}]}
        for i in range(routes)
    ]
    return doc


def sample(text: str, series: str) -> float | None:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def histogram_p99(text: str, name: str, labels: str) -> float | None:
    buckets = []
    for line in text.splitlines():
        if line.startswith(f"{name}_bucket{{{labels},le=\""):
            le = line.split('le="', 1)[1].split('"', 1)[0]
            buckets.append((float("inf") if le == "+Inf" else float(le), float(line.rsplit(" ", 1)[1])))
    if not buckets or buckets[-1][1] == 0:
        return None
    total = buckets[-1][1]
    for bound, count in buckets:
        if count >= 0.99 * total:
            return bound
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=900, help="seconds")
    parser.add_argument("--routes", type=int, default=100)
    parser.add_argument("--oha", default="oha")
    args = parser.parse_args()

    upstream = EchoServer("baseline", quiet=True)
    port = free_port()
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-baseline-"))
    gw = Gateway(config(port, upstream.address, args.routes), workdir)
    trend: list[dict] = []
    stop = threading.Event()

    def sampler() -> None:
        while not stop.wait(10):
            text = gw.metrics()
            trend.append(
                {
                    "t": time.time(),
                    "rss_bytes": sample(text, "process_resident_memory_bytes"),
                    "open_fds": sample(text, "process_open_fds"),
                    "in_flight": sample(text, "gatewayd_in_flight"),
                }
            )

    thread = threading.Thread(target=sampler, daemon=True)
    thread.start()
    try:
        oha = subprocess.run(
            [
                args.oha, "-q", str(args.rate), "-z", f"{args.duration}s", "--no-tui",
                "--output-format", "json", "-H", "host: api.localhost",
                "--rand-regex-url", f"http://127.0.0.1:{port}/r[0-9]{{1,2}}/x",
            ],
            capture_output=True, text=True, check=False,
        )
        stop.set()
        thread.join()
        final = gw.metrics()
    finally:
        gw.stop()
        upstream.close()

    raw = json.loads(oha.stdout) if oha.stdout.strip().startswith("{") else {"stderr": oha.stderr}
    requests = sum(
        float(l.rsplit(" ", 1)[1]) for l in final.splitlines() if l.startswith("gatewayd_requests_total{")
    )
    gateway_errors = sum(
        float(l.rsplit(" ", 1)[1])
        for l in final.splitlines()
        if l.startswith("gatewayd_requests_total{") and 'status_class="5xx"' in l and 'error="none"' not in l
    )
    p99 = histogram_p99(final, "gatewayd_stage_duration_seconds", 'stage="pre_upstream"')
    peak_rss = max((s["rss_bytes"] or 0 for s in trend), default=None)
    error_rate = gateway_errors / requests if requests else None
    result = {
        "versions": {
            "gatewayd": next((l for l in final.splitlines() if l.startswith("gatewayd_build_info")), None),
            "oha": subprocess.run([args.oha, "--version"], capture_output=True, text=True).stdout.strip(),
            "python": platform.python_version(),
            "os": platform.platform(),
        },
        "profile": {"rate": args.rate, "duration_s": args.duration, "routes": args.routes},
        "oha": raw,
        "trend": trend,
        "gateway_requests": requests,
        "gateway_error_rate": error_rate,
        "pre_upstream_p99_seconds_bucket": p99,
        "peak_rss_bytes": peak_rss,
        "nfr": {
            "NFR-02_error_rate": "not measured" if error_rate is None else ("pass" if error_rate < NFR02_ERROR_RATE else "fail"),
            "NFR-02_stage_p99": "not measured" if p99 is None else ("pass" if p99 <= NFR02_P99_SECONDS else "fail"),
            "NFR-03_rss": "not measured" if not peak_rss else ("pass" if peak_rss <= NFR03_RSS_BYTES else "fail"),
        },
    }
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps(result["nfr"]))
    return 0 if "fail" not in result["nfr"].values() else 1


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 2: Smoke-run it**

Run: `python3 -m py_compile tests/performance/baseline.py`, then, if `oha` is installed, `python3 tests/performance/baseline.py --output /tmp/zaaf-baseline.json --rate 50 --duration 20 --routes 10`.
Expected: it compiles. With `oha`, it finishes in about 25 s and prints the three `nfr` verdicts. On macOS the RSS verdict is "not measured", because there is no `/proc`. Without `oha`, say "not run" in the report. CI does not run this script; the release checklist (V8) runs it on the 4 vCPU/4 GiB lab.

- [ ] **Step 3: Commit**

```bash
git add tests/performance/baseline.py
git commit -m "Add the NFR-02/03 baseline load script

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: V4/V5 outcome and gauge hookup

This task reads merged V4/V5 code. **Verify every name below in the merged code first, then adapt to those names.** The V4/V5 plans (`docs/superpowers/plans/2026-12-13-core-gateway-v4.md` and `-v5.md`) define them as quoted here. Report each difference.

**Files:**
- Modify:
  - `crates/gateway-runtime/src/proxy.rs` (the policy and plugin step call sites in `request_filter`, and `logging`);
  - `crates/gateway-policy/src/jwks.rs` (or wherever `JwksCache` lives): an `age` accessor;
  - `crates/gateway-lua/src/pool.rs` and the executor: a queue-depth counter;
  - `apps/gatewayd/src/serve.rs`: gauge registration;
  - `tests/integration/test_telemetry.py`.

**Interfaces:**
- Consumes:
  - V4:
    - `policy_step::enforce(&snapshot, route, request, client_ip) -> Result<Option<Identity>, Rejection>`;
    - `Rejection { MissingToken, InvalidToken, KeysUnavailable, RateLimited { retry_after_secs } }`;
    - `Snapshot::policies() -> &Arc<PolicySet>`;
    - `PolicySet::jwks_sources() -> Vec<JwksSource { policy_id, url, refresh, cache: Arc<JwksCache> }>`;
    - `JwksCache` (holds `(Arc<KeySet>, Instant)` as its current state).
  - V5:
    - `plugin_step::run(...) -> Result<Vec<HeaderMutation>, (u16, &'static str)>`, whose codes are `plugin_overloaded` (503) and `plugin_failed` (500);
    - `Snapshot::plugins() -> Option<&PluginSet>`;
    - the executor is backed by `Pool<J>` with `submit`.
- Produces:
  - `RequestCtx::{policy_outcome, plugin_outcome}`;
  - `JwksCache::age(&self, now: Instant) -> Option<Duration>`;
  - a queue-depth accessor reachable from `PluginSet` (for example `PluginSet::queue_depth() -> usize`);
  - the metrics `gatewayd_auth_rejections_total{route,reason}`, `gatewayd_rate_limited_total{route}`, `gatewayd_plugin_failures_total{route,code}`, `gatewayd_jwks_age_seconds{policy}` and `gatewayd_plugin_queue_depth`;
  - the access-log fields `policy` and `plugin`.

- [ ] **Step 1: Write the failing E2E tests**

Append to `test_telemetry.py`. Reuse V4's and V5's E2E helpers, after checking their names in the merged `tests/integration`: V4's `jwks_server.py` (`SigningKey`, `JwksServer`, `ISSUER`, `AUDIENCE`) and V5's plugin config helper. These tests assert:
- a request without a token to a JWT route gives `gatewayd_auth_rejections_total{route="api",reason="missing"} 1`, and an access line with `"policy": "auth_rejected"`;
- a valid token gives `"policy": "allowed"` and `"jwt_policy": "<policy id>"`;
- after the first JWKS fetch, `gatewayd_jwks_age_seconds{policy="<policy id>"}` exists and is below `refresh_seconds + 5`;
- exceeding a `local_rate_limit` with `burst` 1 gives `gatewayd_rate_limited_total{route="api"} 1`;
- a route whose plugin errors (V5's failing-plugin fixture) gives `gatewayd_plugin_failures_total{route="api",code="plugin_failed"} 1` and `"plugin": "failed"`, while a working plugin gives `"plugin": "applied"`;
- `gatewayd_plugin_queue_depth` is present and `0` at rest.

Run them. Expected: they fail, because the series are missing and `policy`/`plugin` are `null`.

- [ ] **Step 2: Record outcomes in the proxy**

Add to `RequestCtx`, initialised to `None`:

```rust
    policy_outcome: Option<PolicyOutcome>,
    plugin_outcome: Option<PluginOutcome>,
```

with `use gateway_telemetry::{PluginOutcome, PolicyOutcome};`. At V4's policy step, before the `match`, set `ctx.policy_outcome = (!route.policy_ids.is_empty()).then_some(PolicyOutcome::Allowed);`, and in the `Err(rejection)` arm, before responding, set `ctx.policy_outcome = Some(policy_outcome(&rejection));` with:

```rust
/// Closed-set metric label for a V4 rejection.
fn policy_outcome(rejection: &Rejection) -> PolicyOutcome {
    match rejection {
        Rejection::MissingToken => PolicyOutcome::AuthRejected { reason: "missing" },
        Rejection::InvalidToken => PolicyOutcome::AuthRejected { reason: "invalid" },
        Rejection::KeysUnavailable => PolicyOutcome::Unavailable,
        Rejection::RateLimited { .. } => PolicyOutcome::RateLimited,
    }
}
```

At V5's plugin step, record the outcome only when the route has plugins:

```rust
        if !route.plugin_ids.is_empty() {
            ctx.plugin_outcome = Some(match &plugins {
                Ok(_) => PluginOutcome::Applied,
                Err((_, "plugin_overloaded")) => PluginOutcome::Overloaded,
                Err((_, code)) => PluginOutcome::Failed { code },
            });
        }
```

In `logging`, set `policy: ctx.policy_outcome,` and `plugin: ctx.plugin_outcome,`.

- [ ] **Step 3: JWKS age and queue depth**

In `gateway-policy`, add next to `JwksCache::keys`, using the same lock and state field:

```rust
    /// Time since the last successful fetch; `None` before the first one.
    pub fn age(&self, now: Instant) -> Option<Duration> {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state
            .current
            .as_ref()
            .map(|(_, fetched)| now.saturating_duration_since(*fetched))
    }
```

Add a unit test next to V4's freshness tests: `age` is `None` before the first store, and equals the injected clock difference after it.

In `gateway-lua`'s `Pool`, add an `Arc<AtomicUsize>` named `depth`:
- increment it after a successful `try_send` in `submit`;
- decrement it when a worker takes a job off the channel, before it runs or expires the job;
- expose `Pool::depth()`.

Then pass it up through the executor and `PluginSet::queue_depth()`, with a unit test: submit to a pool whose single worker is blocked, and `depth()` counts the queued jobs. If the merged executor already exposes a depth, use it instead.

In `serve.rs`, after the snapshot (with its policies and plugins) is created, register both gauges:

```rust
    let sources = snapshot.policies().jwks_sources();
    metrics.register_labelled_gauge(
        "jwks_age_seconds",
        "Seconds since each JWT policy's JWKS was last fetched.",
        "policy",
        move || {
            let now = std::time::Instant::now();
            sources
                .iter()
                .filter_map(|s| s.cache.age(now).map(|a| (s.policy_id.clone(), a.as_secs_f64())))
                .collect()
        },
    );
    if let Some(plugins) = snapshot.plugins_arc() {
        metrics.register_gauge(
            "plugin_queue_depth",
            "Lua invocations waiting for an executor thread.",
            move || plugins.queue_depth() as f64,
        );
    }
```

V5 does not provide `plugins_arc()`. Use the merged accessor that returns `Option<Arc<PluginSet>>`; if there is none, add one that clones the `Arc` the snapshot already holds. Register these gauges before the snapshot moves into `SnapshotStore::new`. With V6 reload this registration moves to the reloader; note that in the report.

- [ ] **Step 4: Run everything and commit**

Run: `cargo fmt --all && cargo clippy --locked --workspace --all-targets -- -D warnings && cargo test --locked --workspace && cargo build --release --locked -p gatewayd && python3 -m pytest tests/integration -q`
Expected: all pass, including the new Step 1 tests.

```bash
git add crates apps tests/integration/test_telemetry.py
git commit -m "Report JWT, rate-limit and Lua outcomes in metrics and access logs

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9: README and final verification

**Files:**
- Modify: `README.md`

**Interfaces:**
- Consumes: everything above.
- Produces: README status rows and limits that state exactly what is enforced.

- [ ] **Step 1: Update the status table**

Replace the rows "Total request deadline (`timeouts.total_ms`)" and "Metrics endpoint, log levels" with:

```markdown
| Metrics: Prometheus text 0.0.4 on `telemetry.metrics_address` (`GET /metrics`, no auth; a non-loopback address logs `METRICS_EXPOSED`; bind failure exits 3 `METRICS_UNAVAILABLE`); requests, durations, internal `pre_upstream` stage, upstream time, in-flight, overload, streams, generation, access-log drops, JWT/rate-limit/Lua outcomes, JWKS age, Lua queue depth; at most 1024 labelled series (`_other` beyond) | Implemented (V7) |
| Access log schema 1 (one JSON line per request on stderr, queue 4096, drops counted) filtered by `telemetry.log_level` | Implemented (V7) |
| Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`): best effort, non-stream requests only | Implemented (V7) |
```

- [ ] **Step 2: Update startup, limits and operations notes**

Under "Startup, readiness and failure behaviour", add:

```markdown
- The metrics endpoint is bound at startup, after the configuration is prepared and before the listeners are released; a busy address fails with `METRICS_UNAVAILABLE` (exit 3), an unparsable one with `INVALID_ADDRESS` (exit 1; `check` does not parse `metrics_address`). Port 0 picks a free port; the `starting` event reports the bound `metrics_address`. The endpoint serves one scrape at a time with a 2 s timeout.
- `starting` and `ready` are always written; other event lines and access-log lines follow `telemetry.log_level` (`error`: gateway-generated 5xx; `warn`: also every non-2xx/3xx response; `info`: every request; `debug`: adds the `stream` field and Pingora's own warnings/errors as `{"event":"pingora"}` lines without their message text).
```

Under "Known limitations", replace the `total_ms` bullet with the following, and add the other bullets:

```markdown
- `timeouts.total_ms` (and route `total_timeout_ms`, which takes precedence) is best effort on Pingora 0.9.1: it shortens the connect, upstream read and downstream write timeouts and is checked before the response head (504 `deadline_exceeded`) and before every body chunk (connection closed, logged with `deadline_exceeded: true`). The upstream read timeout is fixed before the request is sent, so a stall after the first response chunk can overshoot the deadline by up to `upstream_header_ms`. WebSocket, SSE and gRPC requests are exempt and keep `stream_idle_ms`.
- The access log records `client_ip`, which is personal data (NFR-08): set retention and access for gateway logs accordingly. Paths are logged without the query and cut at 512 bytes; headers and bodies are never logged.
- `/metrics` has no authentication; keep `metrics_address` on loopback or behind a network boundary. Process metrics (`process_resident_memory_bytes`, `process_open_fds`) exist on Linux only.
- A client that stops reading is cut after `idle_ms` per stalled write (`stream_idle_ms` for streams); Pingora's `min_send_rate` is not used.
- When the access-log reader is slow, lines are dropped and counted in `gatewayd_access_log_dropped_total`; traffic is not slowed and readiness does not change.
```

Under "Test", add one line: `tests/performance/baseline.py` runs the NFR-02/03 profile with `oha`. It is not part of CI, and its results are published as measured.

- [ ] **Step 3: Final verification**

Run:
```bash
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration -q
for i in 1 2 3; do python3 -m pytest tests/integration/test_telemetry.py tests/integration/test_overload.py -q; done
```
Expected: everything passes, and the two new E2E files pass three runs in a row. CI `rust.yml` needs no change: it already runs `tests/integration`.

Check every README claim against the code, for example `MAX_SERIES`, `MAX_LOGGED_PATH_BYTES`, `IO_TIMEOUT`, the level semantics in `logs.rs` and `ACCESS_LOG_CAPACITY`.

- [ ] **Step 4: Commit**

```bash
git add README.md
git commit -m "Document V7 metrics, access log, deadline and limits

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## Self-review against the spec

- §1 decisions:
  - `total_ms` streams exempt and best effort with the overshoot documented: Tasks 5 and 9.
  - `client_ip` logged and documented: Tasks 4 and 9.
  - Metrics bind fatal: Task 4.
  - Seam before V6/V7: Task 1.
  - No schema change: Global Constraints.
- §2 seam: Task 1 covers every listed item:
  - the `lifecycle` and `deadline` stubs and body-filter calls;
  - `start_admin`/`start_telemetry` called from one place;
  - `build_server` taking `ServerHooks` with `extra_services`;
  - `admin_warnings`/`telemetry_warnings`;
  - `events.rs` with `emit` and the no-op `Telemetry` (`reload_result`, `state_reset`, `generation_drained`);
  - conftest without the fixed `/tmp/zaaf-e2e-admin.sock` and `127.0.0.1:9090`.
- §2 ownership: V7 owns `/metrics`, the logger and `Observation` (Tasks 2–4) and reads the generation through `store.load().generation()` (Task 4). V7 adds nothing inside the route → policy → plugins block except the outcome bookkeeping (Task 8).
- §4 Observation and StageTimer: Task 4.
  - The stage times are stamped at request start, at `upstream_peer` return and at the upstream response head.
  - `pre_upstream` is the NFR-02 internal stage.
  - Separate "routed", "policy" and "plugin" stamps are not exported. Policy and plugin results are exported as outcomes instead, because the spec's metric list has only `pre_upstream`.
- §4 metrics list, cardinality, scrape safety: Tasks 2–4 and 8. Tasks 2 and 4 also add `reload_total{result}`, `last_reload_timestamp_seconds` and `retained_generations` and provide `retain_routes`; V6 feeds them.
- §4 access log fields and levels: Tasks 2 and 4. The Pingora sink is in Task 4.
- §4 `total_ms`: Task 5.
- §4 resource protection: Task 6 covers max_in_flight with its counter, slow client, unread pipe, low `ulimit -n` and slow upstream (Task 5). Header/body caps are counted through `requests_total{error}`.
- §4 tests:
  - `test_telemetry.py`: canary, metric names and labels, the cardinality cap (unit test in Task 2), level filtering.
  - `test_overload.py`: as listed.
  - `baseline.py`: Task 7.
- §6 "Pingora facts to verify":
  - `ServeHttp`, the write timeout, `min_send_rate` per protocol, `response_body_filter` `Err`, `logging()` arguments and EMFILE are all cited above.
  - SIGHUP, ListenFds, the UDS bind and `Server::run` returning are V6a's to verify.
- §7 DoD: Task 9.

The prototype ran the whole plan on `main@492d819`, without V4/V5. Task 8 and the V4/V5-adjacent hunks were not compiled, which is why they say "verify first".
