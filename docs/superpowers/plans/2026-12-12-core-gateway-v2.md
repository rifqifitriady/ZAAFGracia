# Core Gateway (F0 + V1 + V2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the `gatewayd` binary from scratch so it validates native configs (`check`), explains route selection (`explain`), and proxies real HTTP traffic (`serve`) as specified in `docs/superpowers/specs/2026-12-12-core-v2-and-console-u1-design.md` section 3.

**Architecture:** Three Rust units. `crates/gateway-config` turns JSON into a `CompiledConfig` and selects routes with pure functions. `crates/gateway-runtime` wraps a compiled config in an immutable `Snapshot` held by an `ArcSwap` store, gates `serve` on capabilities this build really enforces, and implements Pingora's `ProxyHttp` trait (one proxy service per listener). `apps/gatewayd` is the CLI and process lifecycle. A pytest suite drives the release binary against local HTTP/1.1, reset and h2c upstreams.

**Tech Stack:** Rust 1.99.1 (edition 2024), Pingora 0.9.1 (`openssl` + `proxy` features), arc-swap 1.9, clap 4.6, serde/serde_json, serde_path_to_error; Python 3.12+ with pytest 9.2.0, httpx 0.29.0, h2 4.4.1 for E2E.

## Global Constraints

- Toolchain pinned to Rust `1.99.1` in `rust-toolchain.toml`; workspace `edition = "2024"`, `rust-version = "1.99.1"`, `license = "GPL-3.0-only"`.
- Pingora is pinned exactly: `pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }`. One TLS backend per build (OpenSSL). Commit `Cargo.lock`; CI uses `--locked`.
- Build prerequisites: C toolchain, CMake (needed by `libz-ng-sys`, a Pingora dependency), pkg-config, OpenSSL 3 headers. On macOS export `OPENSSL_DIR="$(brew --prefix openssl@3)"` and `OPENSSL_NO_VENDOR=1`; if `cmake` is not on `PATH`, export `CMAKE=/path/to/cmake`. Every `cargo` command below assumes these are set.
- The config contract is `contracts/config/native-v1alpha1.schema.json`. Every rejection is `{code, pointer, message}` where `pointer` is an RFC 6901 JSON pointer (`""` = whole document). Messages never echo values from the document.
- `gateway-config` has no Pingora, network or filesystem dependency.
- CLI exit codes: `0` success; `1` config/validation, including `CAPABILITY_UNAVAILABLE`; `2` CLI arguments or request description; `3` I/O, permission or runtime unavailable. CLI config files are capped at 4 MiB.
- Capability honesty: `serve` refuses (exit 1, `CAPABILITY_UNAVAILABLE`, one pointer per item) any route with non-empty `policy_ids` or `plugin_ids`, any `HTTPS` listener, and any backend with `tls.enabled: true`. Accepted-but-unapplied settings are printed once at startup as `NOT_ENFORCED` warnings.
- Retries are off. Client `X-Forwarded-For`/`Forwarded` are never trusted. No DNS lookups or blocking file I/O on the request path.
- Gateway-generated errors are JSON `{"code": ..., "request_id": ...}` with `content-type: application/json`; valid upstream statuses pass through unchanged. HEAD responses carry no body.
- Commit messages end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/` (the old prototype); this plan is the implementation.

## Pingora 0.9.1 facts this plan relies on (read from the crate source)

- `ProxyHttp` hooks used: `new_ctx`, `request_filter -> Result<bool>` (true = response already sent), `request_body_filter(session, &mut Option<Bytes>, end_of_stream, ctx)`, `upstream_peer -> Result<Box<HttpPeer>>`, `upstream_request_filter`, `response_filter`, `fail_to_connect`, `error_while_proxy`, `fail_to_proxy -> FailToProxy { error_code, can_reuse_downstream }`, `logging`.
- Default `error_while_proxy` marks idempotent requests retryable; this plan overrides it and `fail_to_connect` with `set_retry(false)`.
- Downstream h2c: `pingora::apps::HttpServerOptions` is `#[non_exhaustive]`; build with `Default` then set `options.h2c = true`, pass via `ProxyServiceBuilder::server_options`. Options are per service, so each listener gets its own service.
- Upstream h2c: a plaintext `HttpPeer` whose `options.alpn = ALPN::H2` (minimum HTTP version 2) is spoken to as prior-knowledge h2c (`connectors/http/v2.rs`: "we trust the caller that the server speaks h2c"). Task 7's `test_h2c_upstream` proves it; if that test fails on a platform, add `BackendProtocol::Http2` to `unavailable_capabilities` instead of shipping it.
- Request header size: Pingora hard-caps HTTP/1 request heads at 1 MiB (`MAX_HEADER_SIZE`, not configurable) and h2 header lists by its own default. `limits.max_header_bytes` (schema max 1 MiB) is therefore enforced by the gateway in `request_filter` (431).
- Peer timeouts: `connection_timeout` (connect), `read_timeout` (each upstream read, including body reads), `idle_timeout` (pooled connection idle). There is no per-request total deadline, so `timeouts.total_ms` is reported `NOT_ENFORCED` in V2.
- Shutdown: SIGTERM = graceful (sleep `grace_period_seconds`, then stop runtimes with `graceful_shutdown_timeout_seconds`); SIGINT = fast. The grace sleep is unconditional, so the plan uses 55 s + 5 s to meet the 60 s bound.

## File map

| File | Responsibility |
|---|---|
| `Cargo.toml`, `rust-toolchain.toml`, `Cargo.lock` | Workspace, pinned toolchain and dependencies |
| `.github/workflows/rust.yml` | fmt, clippy, tests, release build and E2E on Linux amd64 + arm64 |
| `crates/gateway-config/src/error.rs` | `Problem`, `ConfigError`, stable error `codes` |
| `crates/gateway-config/src/model.rs` | Serde model of the schema; all structs deny unknown fields |
| `crates/gateway-config/src/duplicate.rs` | Duplicate object key detection with JSON pointers |
| `crates/gateway-config/src/structure.rs` | Schema constraints serde cannot express (patterns, ranges, lengths) |
| `crates/gateway-config/src/parse.rs` | `parse_config`: JSON → `NativeConfig` with safe error classification |
| `crates/gateway-config/src/compile.rs` | `compile_config`: references, addresses, hostnames, predicates, precedence order |
| `crates/gateway-config/src/request.rs` | `RequestMeta`: raw host/method/path/query/headers of a request |
| `crates/gateway-config/src/route.rs` | `select_route`: pure route selection |
| `crates/gateway-runtime/src/weighted.rs` | Lock-free weighted round-robin cursor |
| `crates/gateway-runtime/src/snapshot.rs` | `Snapshot` (prepared generation) and `SnapshotStore` (ArcSwap) |
| `crates/gateway-runtime/src/capability.rs` | `unavailable_capabilities`, `startup_warnings` |
| `crates/gateway-runtime/src/limits.rs` | `InFlight` permits, request head size |
| `crates/gateway-runtime/src/access_log.rs` | Non-blocking JSON access log on stderr |
| `crates/gateway-runtime/src/proxy.rs` | `GatewayProxy` (Pingora `ProxyHttp`), error classification |
| `crates/gateway-runtime/src/server.rs` | `build_server`: one Pingora service per listener |
| `apps/gatewayd/src/{main,cli,exit,output,config_file,check,explain,serve}.rs` | CLI commands and exit codes |
| `examples/standalone/gateway-minimal.json` | The servable example (no policies, plugins or TLS) |
| `tests/integration/{requirements.txt,upstreams.py,conftest.py,test_proxy.py}` | E2E suite against the release binary |

---
### Task 1: Workspace, `gatewayd` skeleton and CI

**Files:**
- Create: `Cargo.toml`, `rust-toolchain.toml`, `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/main.rs`, `apps/gatewayd/tests/cli.rs`, `.github/workflows/rust.yml`
- Modify: `.gitignore`
- Generated: `Cargo.lock`

**Interfaces:**
- Consumes: nothing.
- Produces: workspace with `[workspace.dependencies]` used by every later task; binary `gatewayd` with `--version` (`gatewayd 0.1.0`), `--help`, and clap usage errors exiting 2.

- [ ] **Step 1: Write the failing CLI tests**

`apps/gatewayd/tests/cli.rs`:

```rust
use std::process::Command;

fn gatewayd() -> Command {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
}

#[test]
fn version_prints_package_version() {
    let out = gatewayd().arg("--version").output().unwrap();
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        stdout.trim(),
        format!("gatewayd {}", env!("CARGO_PKG_VERSION"))
    );
}

#[test]
fn help_exits_zero_and_names_the_product() {
    let out = gatewayd().arg("--help").output().unwrap();
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(stdout.contains("ZAAF Gracia API Gateway data plane"));
}

#[test]
fn unknown_command_exits_two() {
    let out = gatewayd().arg("frobnicate").output().unwrap();
    assert_eq!(out.status.code(), Some(2));
}
```

- [ ] **Step 2: Create the workspace manifest (only `gatewayd` is a member for now)**

`Cargo.toml`:

```toml
[workspace]
members = [
    "apps/gatewayd",
]
resolver = "3"

[workspace.package]
version = "0.1.0"
edition = "2024"
rust-version = "1.99.1"
license = "GPL-3.0-only"
publish = false

[workspace.dependencies]
arc-swap = "1.9"
async-trait = "0.1"
bytes = "1"
clap = { version = "4.6", features = ["derive"] }
gateway-config = { path = "crates/gateway-config" }
gateway-runtime = { path = "crates/gateway-runtime" }
pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }
serde = { version = "1", features = ["derive"] }
serde_json = "1"
serde_path_to_error = "0.1"
```

- [ ] **Step 3: Pin the toolchain**

`rust-toolchain.toml`:

```toml
[toolchain]
# Keep local development and both Linux CI jobs on the same verified release.
channel = "1.99.1"
profile = "minimal"
components = ["rustfmt", "clippy"]
```

- [ ] **Step 4: Create the `gatewayd` manifest**

`apps/gatewayd/Cargo.toml`:

```toml
[package]
name = "gatewayd"
description = "ZAAF Gracia API Gateway data plane"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
clap.workspace = true
```

- [ ] **Step 5: Run the tests to verify they fail**

Run: `cargo test -p gatewayd`
Expected: cargo error `no targets specified in the manifest` (there is no `src/main.rs` yet).

- [ ] **Step 6: Write the minimal binary**

`apps/gatewayd/src/main.rs`:

```rust
use clap::Parser;

/// ZAAF Gracia API Gateway data plane.
#[derive(Parser)]
#[command(name = "gatewayd", version, about)]
struct Cli {}

fn main() {
    let _cli = Cli::parse();
}
```

- [ ] **Step 7: Run the tests to verify they pass**

Run: `cargo test -p gatewayd`
Expected: `test result: ok. 3 passed` (`version_prints_package_version`, `help_exits_zero_and_names_the_product`, `unknown_command_exits_two`).

- [ ] **Step 8: Ignore build output and Python virtualenvs (replace the whole file)**

`.gitignore`:

```text
# macOS
.DS_Store

# Local reference material (not part of the codebase)
api-gateway-mvp-documentation-v0.4/
api-gateway-mvp-documentation-v0.4.zip

# Logs
*.log

# Rust build output
/target/

# Python
.venv*/
__pycache__/
```

- [ ] **Step 9: Add CI for Linux amd64 and arm64**

`.github/workflows/rust.yml`:

```yaml
name: Rust

on:
  push:
    branches: [main]
    paths:
      - "Cargo.toml"
      - "Cargo.lock"
      - "rust-toolchain.toml"
      - "apps/gatewayd/**"
      - "crates/**"
      - "contracts/config/**"
      - "examples/standalone/**"
      - "tests/integration/**"
      - ".github/workflows/rust.yml"
  pull_request:
    paths:
      - "Cargo.toml"
      - "Cargo.lock"
      - "rust-toolchain.toml"
      - "apps/gatewayd/**"
      - "crates/**"
      - "contracts/config/**"
      - "examples/standalone/**"
      - "tests/integration/**"
      - ".github/workflows/rust.yml"
  workflow_dispatch:

permissions:
  contents: read

env:
  RUST_TOOLCHAIN: "1.99.1"
  OPENSSL_NO_VENDOR: "1"
  CARGO_TERM_COLOR: always

jobs:
  verify:
    name: Linux ${{ matrix.arch }}
    runs-on: ${{ matrix.runner }}
    strategy:
      fail-fast: false
      matrix:
        include:
          - arch: amd64
            runner: ubuntu-24.04
          - arch: arm64
            runner: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Install native build dependencies
        run: |
          sudo apt-get update
          sudo apt-get install --no-install-recommends -y build-essential cmake libssl-dev pkg-config python3-venv
      - name: Install Rust
        run: |
          rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal --component rustfmt --component clippy
          rustc "+$RUST_TOOLCHAIN" -Vv
      - name: Check formatting
        run: cargo "+$RUST_TOOLCHAIN" fmt --all -- --check
      - name: Lint
        run: cargo "+$RUST_TOOLCHAIN" clippy --workspace --all-targets --locked -- -D warnings
      - name: Test
        run: cargo "+$RUST_TOOLCHAIN" test --workspace --locked
```

- [ ] **Step 10: Verify formatting and lint locally**

Run: `cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings`
Expected: no output from fmt; clippy ends with `Finished`.

- [ ] **Step 11: Commit**

```bash
git add Cargo.toml Cargo.lock rust-toolchain.toml apps/gatewayd .gitignore .github/workflows/rust.yml
git commit -m "build: establish Rust workspace and gatewayd skeleton

Rust 1.99.1, edition 2024, GPL-3.0-only. CI runs fmt, clippy and
tests on Ubuntu 24.04 amd64 and arm64.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 2: `gateway-config` model and strict parsing

**Files:**
- Modify: `Cargo.toml` (add member `crates/gateway-config`)
- Create: `crates/gateway-config/Cargo.toml`, `crates/gateway-config/src/{lib,error,model,duplicate,structure,parse}.rs`
- Test: `crates/gateway-config/tests/common/mod.rs`, `crates/gateway-config/tests/parse.rs` (plus unit tests inside `duplicate.rs`)

**Interfaces:**
- Consumes: workspace dependencies `serde`, `serde_json`, `serde_path_to_error`.
- Produces:
  - `pub fn parse_config(bytes: &[u8]) -> Result<NativeConfig, ConfigError>`
  - `pub struct Problem { pub code: &'static str, pub pointer: String, pub message: String }` with `Problem::new(code, pointer, message)`; `Serialize` gives `{"code","pointer","message"}`.
  - `pub struct ConfigError { pub problems: Vec<Problem> }` with `ConfigError::single(Problem)` and `ConfigError::from_problems(Vec<Problem>) -> Result<(), ConfigError>`.
  - `pub mod codes { INVALID_JSON, DUPLICATE_KEY, UNKNOWN_FIELD, MISSING_FIELD, INVALID_VALUE, SCHEMA_VIOLATION }` (`&'static str`, value = name).
  - Model types (all `pub` fields): `NativeConfig { api_version, kind, metadata, spec }`, `Spec { listeners, admin, telemetry, limits, timeouts, backends, routes, policies, plugins, plugin_root: Option<String>, lua_executor: Option<LuaExecutor> }`, `Listener { id, address, protocol: ListenerProtocol { Http, Https }, http2, tls: Option<ListenerTls> }`, `Limits { max_in_flight: u64, max_header_bytes: u64, max_body_bytes: u64 }` (`Copy`), `Timeouts { connect_ms, upstream_header_ms, idle_ms, total_ms }` (all `u64`, `Copy`), `Backend { id, protocol: BackendProtocol { Http1, Http2 }, load_balancing, endpoints: Vec<Endpoint { address, weight: u64 }>, tls: BackendTls { enabled, server_name, ca_file } }`, `Route { id, listener_id, hostnames, matches: Vec<RouteMatch>, action: RouteAction { kind, backend_refs: Vec<BackendRef { backend_id, weight: u64 }> }, policy_ids, plugin_ids, total_timeout_ms: Option<u64>, max_body_bytes: Option<u64> }`, `RouteMatch { path: PathMatch { kind: PathMatchType { Exact, PathPrefix }, value }, methods: Vec<Method>, headers: Vec<NameValue>, query_params: Vec<NameValue> }`, `Method::{GET,..,TRACE}` with `as_str()`, `Policy::{LocalRateLimit(LocalRateLimit), Jwt(JwtPolicy)}` with `id()`, `Plugin { id, bundle, config: serde_json::Map }`.

Notes for the implementer:
- `serde_json` silently keeps the last value for repeated keys in free-form maps (`plugins[].config`), so duplicates are detected in a separate pass first (`duplicate.rs`).
- `serde_path_to_error` reports the path *including* the offending key for unknown fields and unknown enum variants (e.g. `/spec/routes/0/retries`, `/spec/policies/0/kind`). Missing fields are reported at the parent, so the parser appends the field name.
- serde messages such as `invalid type: string "s3cr3t", expected u64` echo document values; `classify` keeps only the part after `, expected `.

- [ ] **Step 1: Add the crate to the workspace (replace the whole file)**

`Cargo.toml`:

```toml
[workspace]
members = [
    "apps/gatewayd",
    "crates/gateway-config",
]
resolver = "3"

[workspace.package]
version = "0.1.0"
edition = "2024"
rust-version = "1.99.1"
license = "GPL-3.0-only"
publish = false

[workspace.dependencies]
arc-swap = "1.9"
async-trait = "0.1"
bytes = "1"
clap = { version = "4.6", features = ["derive"] }
gateway-config = { path = "crates/gateway-config" }
gateway-runtime = { path = "crates/gateway-runtime" }
pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }
serde = { version = "1", features = ["derive"] }
serde_json = "1"
serde_path_to_error = "0.1"
```

- [ ] **Step 2: Create the crate manifest**

`crates/gateway-config/Cargo.toml`:

```toml
[package]
name = "gateway-config"
description = "Native configuration parser, compiler and route matcher for ZAAF Gracia"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
serde.workspace = true
serde_json.workspace = true
serde_path_to_error.workspace = true
```

- [ ] **Step 3: Create an empty library so tests can compile against it**

`crates/gateway-config/src/lib.rs`:

```rust
//! Native configuration for ZAAF Gracia.
```

- [ ] **Step 4: Write the shared test fixture**

`crates/gateway-config/tests/common/mod.rs`:

```rust
#![allow(dead_code)]

use serde_json::{Value, json};

/// The servable minimal configuration used across tests.
pub fn minimal() -> Value {
    json!({
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": { "name": "test" },
        "spec": {
            "listeners": [
                { "id": "http", "address": "127.0.0.1:8080", "protocol": "HTTP", "http2": false }
            ],
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090", "log_level": "info" },
            "limits": { "max_in_flight": 1024, "max_header_bytes": 32768, "max_body_bytes": 16777216 },
            "timeouts": { "connect_ms": 1000, "upstream_header_ms": 5000, "idle_ms": 60000, "total_ms": 30000 },
            "backends": [
                {
                    "id": "echo",
                    "protocol": "HTTP1",
                    "load_balancing": "round_robin",
                    "endpoints": [ { "address": "127.0.0.1:9000", "weight": 1 } ],
                    "tls": { "enabled": false }
                }
            ],
            "routes": [
                {
                    "id": "echo-route",
                    "listener_id": "http",
                    "hostnames": ["api.localhost"],
                    "matches": [
                        { "path": { "type": "PathPrefix", "value": "/api" }, "methods": ["GET", "POST"] }
                    ],
                    "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
                    "policy_ids": [],
                    "plugin_ids": []
                }
            ],
            "policies": [],
            "plugins": []
        }
    })
}

pub fn bytes(value: &Value) -> Vec<u8> {
    serde_json::to_vec(value).unwrap()
}
```

- [ ] **Step 5: Write the failing parse tests**

`crates/gateway-config/tests/parse.rs`:

```rust
mod common;

use gateway_config::{ConfigError, Policy, codes, parse_config};
use serde_json::json;

fn only_problem(err: ConfigError) -> (String, String, String) {
    assert_eq!(err.problems.len(), 1, "expected one problem, got {err:?}");
    let p = &err.problems[0];
    (p.code.to_string(), p.pointer.clone(), p.message.clone())
}

#[test]
fn all_shipped_examples_parse() {
    for name in ["gateway.json", "gateway-jwt.json", "gateway-lua.json"] {
        let path = format!(
            "{}/../../examples/standalone/{name}",
            env!("CARGO_MANIFEST_DIR")
        );
        let bytes = std::fs::read(&path).unwrap();
        parse_config(&bytes).unwrap_or_else(|e| panic!("{name}: {e}"));
    }
}

#[test]
fn parses_policies_by_kind() {
    let path = format!(
        "{}/../../examples/standalone/gateway-jwt.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let config = parse_config(&std::fs::read(path).unwrap()).unwrap();
    assert!(matches!(config.spec.policies[0], Policy::Jwt(_)));
    assert!(matches!(config.spec.policies[1], Policy::LocalRateLimit(_)));
}

#[test]
fn rejects_invalid_json_with_position() {
    let (code, pointer, message) = only_problem(parse_config(b"{\"apiVersion\":").unwrap_err());
    assert_eq!(code, codes::INVALID_JSON);
    assert_eq!(pointer, "");
    assert!(message.starts_with("invalid JSON at line 1"), "{message}");
}

#[test]
fn rejects_duplicate_keys_even_in_free_form_maps() {
    let doc = br#"{"apiVersion":"gateway.example.org/v1alpha1","apiVersion":"x"}"#;
    let (code, pointer, _) = only_problem(parse_config(doc).unwrap_err());
    assert_eq!(code, codes::DUPLICATE_KEY);
    assert_eq!(pointer, "/apiVersion");
}

#[test]
fn rejects_unknown_field_with_pointer_to_field() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["retries"] = json!(3);
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(pointer, "/spec/routes/0/retries");
    assert_eq!(message, "unknown field `retries`");
}

#[test]
fn rejects_missing_field_with_pointer_to_field() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]
        .as_object_mut()
        .unwrap()
        .remove("tls");
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::MISSING_FIELD);
    assert_eq!(pointer, "/spec/backends/0/tls");
}

#[test]
fn invalid_values_are_not_echoed() {
    let mut doc = common::minimal();
    doc["spec"]["limits"]["max_in_flight"] = json!("s3cr3t-token");
    let (code, pointer, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/limits/max_in_flight");
    assert!(!message.contains("s3cr3t"), "{message}");
}

#[test]
fn rejects_wrong_api_version() {
    let mut doc = common::minimal();
    doc["apiVersion"] = json!("gateway.example.org/v2");
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/apiVersion");
}

#[test]
fn rejects_unknown_policy_kind() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([{ "id": "p", "kind": "cors" }]);
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/policies/0/kind");
}

#[test]
fn rejects_unknown_field_inside_policy() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([{
        "id": "p", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 1, "key": "client_ip", "extra": 1
    }]);
    let (code, _, message) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::UNKNOWN_FIELD);
    assert_eq!(message, "unknown field `extra`");
}

#[test]
fn collects_all_schema_violations() {
    let mut doc = common::minimal();
    doc["metadata"]["name"] = json!("Bad_Name");
    doc["spec"]["limits"]["max_header_bytes"] = json!(10);
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("api");
    doc["spec"]["routes"][0]["matches"][0]["methods"] = json!(["GET", "GET"]);
    let err = parse_config(&common::bytes(&doc)).unwrap_err();
    let pointers: Vec<_> = err.problems.iter().map(|p| p.pointer.as_str()).collect();
    assert!(
        err.problems
            .iter()
            .all(|p| p.code == codes::SCHEMA_VIOLATION)
    );
    assert_eq!(
        pointers,
        [
            "/metadata/name",
            "/spec/limits/max_header_bytes",
            "/spec/routes/0/matches/0/path/value",
            "/spec/routes/0/matches/0/methods/1",
        ]
    );
}

#[test]
fn https_listener_requires_tls_block() {
    let mut doc = common::minimal();
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    let err = parse_config(&common::bytes(&doc)).unwrap_err();
    assert_eq!(err.problems[0].pointer, "/spec/listeners/0/tls");
}

#[test]
fn backend_tls_requires_server_name() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true });
    let err = parse_config(&common::bytes(&doc)).unwrap_err();
    assert_eq!(err.problems[0].pointer, "/spec/backends/0/tls/server_name");
}

#[test]
fn negative_numbers_are_invalid_values() {
    let mut doc = common::minimal();
    doc["spec"]["timeouts"]["connect_ms"] = json!(-1);
    let (code, pointer, _) = only_problem(parse_config(&common::bytes(&doc)).unwrap_err());
    assert_eq!(code, codes::INVALID_VALUE);
    assert_eq!(pointer, "/spec/timeouts/connect_ms");
}
```

- [ ] **Step 6: Run the tests to verify they fail**

Run: `cargo test -p gateway-config`
Expected: compile errors `unresolved imports gateway_config::ConfigError, gateway_config::Policy, gateway_config::codes, gateway_config::parse_config`.

- [ ] **Step 7: Write the error types**

`crates/gateway-config/src/error.rs`:

```rust
use std::fmt;

use serde::Serialize;

/// Stable machine-readable error codes. Changing a value is a contract change.
pub mod codes {
    pub const INVALID_JSON: &str = "INVALID_JSON";
    pub const DUPLICATE_KEY: &str = "DUPLICATE_KEY";
    pub const UNKNOWN_FIELD: &str = "UNKNOWN_FIELD";
    pub const MISSING_FIELD: &str = "MISSING_FIELD";
    pub const INVALID_VALUE: &str = "INVALID_VALUE";
    pub const SCHEMA_VIOLATION: &str = "SCHEMA_VIOLATION";
}

/// One problem found in a configuration document.
///
/// `pointer` is an RFC 6901 JSON pointer into the submitted document
/// (`""` means the whole document). `message` never contains values taken
/// from the document, so it is safe to log.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Problem {
    pub code: &'static str,
    pub pointer: String,
    pub message: String,
}

impl Problem {
    pub fn new(code: &'static str, pointer: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code,
            pointer: pointer.into(),
            message: message.into(),
        }
    }
}

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {}: {}", self.code, self.pointer, self.message)
    }
}

/// A configuration that cannot be used. Always holds at least one problem.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigError {
    pub problems: Vec<Problem>,
}

impl ConfigError {
    pub fn single(problem: Problem) -> Self {
        Self {
            problems: vec![problem],
        }
    }

    /// Returns `Ok(())` when `problems` is empty, otherwise an error holding them.
    pub fn from_problems(problems: Vec<Problem>) -> Result<(), Self> {
        if problems.is_empty() {
            Ok(())
        } else {
            Err(Self { problems })
        }
    }
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for (i, problem) in self.problems.iter().enumerate() {
            if i > 0 {
                writeln!(f)?;
            }
            write!(f, "{problem}")?;
        }
        Ok(())
    }
}

impl std::error::Error for ConfigError {}

/// Escapes one JSON pointer reference token (RFC 6901 section 3).
pub(crate) fn escape_token(token: &str) -> String {
    token.replace('~', "~0").replace('/', "~1")
}
```

- [ ] **Step 8: Write the model**

`crates/gateway-config/src/model.rs`:

```rust
//! Serde model of `contracts/config/native-v1alpha1.schema.json`.
//!
//! Every struct denies unknown fields. Value constraints that serde cannot
//! express (patterns, ranges, lengths) are checked in `structure.rs`.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NativeConfig {
    #[serde(rename = "apiVersion")]
    pub api_version: ApiVersion,
    pub kind: Kind,
    pub metadata: Metadata,
    pub spec: Spec,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum ApiVersion {
    #[serde(rename = "gateway.example.org/v1alpha1")]
    V1Alpha1,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum Kind {
    GatewayConfig,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Metadata {
    pub name: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Spec {
    pub listeners: Vec<Listener>,
    pub admin: Admin,
    pub telemetry: Telemetry,
    pub limits: Limits,
    pub timeouts: Timeouts,
    pub backends: Vec<Backend>,
    pub routes: Vec<Route>,
    pub policies: Vec<Policy>,
    pub plugins: Vec<Plugin>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub plugin_root: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lua_executor: Option<LuaExecutor>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Listener {
    pub id: String,
    pub address: String,
    pub protocol: ListenerProtocol,
    pub http2: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tls: Option<ListenerTls>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum ListenerProtocol {
    #[serde(rename = "HTTP")]
    Http,
    #[serde(rename = "HTTPS")]
    Https,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ListenerTls {
    pub certificate_file: String,
    pub private_key_file: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Admin {
    pub socket_path: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Telemetry {
    pub metrics_address: String,
    pub log_level: LogLevel,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum LogLevel {
    Error,
    Warn,
    Info,
    Debug,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    pub max_in_flight: u64,
    pub max_header_bytes: u64,
    pub max_body_bytes: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Timeouts {
    pub connect_ms: u64,
    pub upstream_header_ms: u64,
    pub idle_ms: u64,
    pub total_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    pub id: String,
    pub protocol: BackendProtocol,
    pub load_balancing: LoadBalancing,
    pub endpoints: Vec<Endpoint>,
    pub tls: BackendTls,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum BackendProtocol {
    #[serde(rename = "HTTP1")]
    Http1,
    #[serde(rename = "HTTP2")]
    Http2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum LoadBalancing {
    #[serde(rename = "round_robin")]
    RoundRobin,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Endpoint {
    pub address: String,
    pub weight: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BackendTls {
    pub enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub server_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_file: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Route {
    pub id: String,
    pub listener_id: String,
    pub hostnames: Vec<String>,
    pub matches: Vec<RouteMatch>,
    pub action: RouteAction,
    pub policy_ids: Vec<String>,
    pub plugin_ids: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub total_timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_body_bytes: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RouteMatch {
    pub path: PathMatch,
    pub methods: Vec<Method>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub headers: Vec<NameValue>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub query_params: Vec<NameValue>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PathMatch {
    #[serde(rename = "type")]
    pub kind: PathMatchType,
    pub value: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum PathMatchType {
    Exact,
    PathPrefix,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize, Serialize)]
#[allow(clippy::upper_case_acronyms)]
pub enum Method {
    GET,
    HEAD,
    POST,
    PUT,
    PATCH,
    DELETE,
    OPTIONS,
    CONNECT,
    TRACE,
}

impl Method {
    pub fn as_str(self) -> &'static str {
        match self {
            Method::GET => "GET",
            Method::HEAD => "HEAD",
            Method::POST => "POST",
            Method::PUT => "PUT",
            Method::PATCH => "PATCH",
            Method::DELETE => "DELETE",
            Method::OPTIONS => "OPTIONS",
            Method::CONNECT => "CONNECT",
            Method::TRACE => "TRACE",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NameValue {
    pub name: String,
    pub value: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RouteAction {
    #[serde(rename = "type")]
    pub kind: ActionType,
    pub backend_refs: Vec<BackendRef>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum ActionType {
    #[serde(rename = "forward")]
    Forward,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BackendRef {
    pub backend_id: String,
    pub weight: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "kind")]
pub enum Policy {
    #[serde(rename = "local_rate_limit")]
    LocalRateLimit(LocalRateLimit),
    #[serde(rename = "jwt")]
    Jwt(JwtPolicy),
}

impl Policy {
    pub fn id(&self) -> &str {
        match self {
            Policy::LocalRateLimit(p) => &p.id,
            Policy::Jwt(p) => &p.id,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct LocalRateLimit {
    pub id: String,
    pub rate_per_second: u64,
    pub burst: u64,
    pub key: RateLimitKey,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RateLimitKey {
    ClientIp,
    JwtSubject,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct JwtPolicy {
    pub id: String,
    pub algorithm: JwtAlgorithm,
    pub issuer: String,
    pub audience: String,
    pub jwks_url: String,
    pub refresh_seconds: u64,
    pub max_stale_seconds: u64,
    pub clock_skew_seconds: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum JwtAlgorithm {
    RS256,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Plugin {
    pub id: String,
    pub bundle: String,
    pub config: serde_json::Map<String, serde_json::Value>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct LuaExecutor {
    pub threads: u64,
    pub queue_capacity: u64,
    pub queue_timeout_ms: u64,
}
```

- [ ] **Step 9: Write duplicate-key detection (with its unit tests)**

`crates/gateway-config/src/duplicate.rs`:

```rust
//! Duplicate object key detection.
//!
//! `serde_json` keeps the last value when an object repeats a key inside
//! free-form maps such as `plugins[].config`, and RFC 8259 leaves duplicate
//! keys undefined. The gateway rejects them everywhere so every tool reading
//! the document sees the same configuration.

use std::collections::HashSet;
use std::fmt;

use serde::de::{DeserializeSeed, Deserializer, MapAccess, SeqAccess, Visitor};

use crate::error::escape_token;

/// Returns the JSON pointer of the first repeated object key, if any.
pub(crate) fn find_duplicate_key(bytes: &[u8]) -> Result<Option<String>, serde_json::Error> {
    let mut found = None;
    let mut de = serde_json::Deserializer::from_slice(bytes);
    Walk {
        pointer: String::new(),
        found: &mut found,
    }
    .deserialize(&mut de)?;
    de.end()?;
    Ok(found)
}

struct Walk<'a> {
    pointer: String,
    found: &'a mut Option<String>,
}

impl<'de> DeserializeSeed<'de> for Walk<'_> {
    type Value = ();

    fn deserialize<D: Deserializer<'de>>(self, deserializer: D) -> Result<(), D::Error> {
        deserializer.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Walk<'_> {
    type Value = ();

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("any JSON value")
    }

    fn visit_bool<E>(self, _: bool) -> Result<(), E> {
        Ok(())
    }
    fn visit_i64<E>(self, _: i64) -> Result<(), E> {
        Ok(())
    }
    fn visit_u64<E>(self, _: u64) -> Result<(), E> {
        Ok(())
    }
    fn visit_f64<E>(self, _: f64) -> Result<(), E> {
        Ok(())
    }
    fn visit_str<E>(self, _: &str) -> Result<(), E> {
        Ok(())
    }
    fn visit_unit<E>(self) -> Result<(), E> {
        Ok(())
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<(), A::Error> {
        let mut index = 0usize;
        loop {
            let pointer = format!("{}/{index}", self.pointer);
            let next = seq.next_element_seed(Walk {
                pointer,
                found: &mut *self.found,
            })?;
            if next.is_none() {
                return Ok(());
            }
            index += 1;
        }
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<(), A::Error> {
        let mut seen = HashSet::new();
        while let Some(key) = map.next_key::<String>()? {
            let pointer = format!("{}/{}", self.pointer, escape_token(&key));
            if !seen.insert(key) && self.found.is_none() {
                *self.found = Some(pointer.clone());
            }
            map.next_value_seed(Walk {
                pointer,
                found: &mut *self.found,
            })?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::find_duplicate_key;

    #[test]
    fn reports_pointer_of_second_occurrence() {
        let doc = br#"{"a":{"b":[{"c":1,"c":2}]}}"#;
        assert_eq!(find_duplicate_key(doc).unwrap(), Some("/a/b/0/c".into()));
    }

    #[test]
    fn escapes_pointer_tokens() {
        let doc = br#"{"x/y~z":1,"x/y~z":2}"#;
        assert_eq!(find_duplicate_key(doc).unwrap(), Some("/x~1y~0z".into()));
    }

    #[test]
    fn accepts_documents_without_duplicates() {
        let doc = br#"{"a":[1,2,{"b":null,"c":"d"}],"e":true}"#;
        assert_eq!(find_duplicate_key(doc).unwrap(), None);
    }

    #[test]
    fn rejects_trailing_garbage() {
        assert!(find_duplicate_key(br#"{"a":1} x"#).is_err());
    }
}
```

- [ ] **Step 10: Write the structural checks**

`crates/gateway-config/src/structure.rs`:

```rust
//! Value constraints from the JSON Schema that serde types cannot express:
//! identifier patterns, string lengths, numeric ranges, array sizes,
//! uniqueness and conditional requirements. Every problem uses code
//! `SCHEMA_VIOLATION`.

use std::collections::HashSet;

use crate::error::{Problem, codes};
use crate::model::*;

pub(crate) fn check(config: &NativeConfig) -> Vec<Problem> {
    let mut c = Checker::default();
    c.identifier("/metadata/name", &config.metadata.name);
    let spec = &config.spec;

    c.min_items("/spec/listeners", spec.listeners.len(), 1);
    for (i, l) in spec.listeners.iter().enumerate() {
        let p = format!("/spec/listeners/{i}");
        c.identifier(&format!("{p}/id"), &l.id);
        c.length(&format!("{p}/address"), &l.address, 1, 255);
        if l.protocol == ListenerProtocol::Https && l.tls.is_none() {
            c.problem(&format!("{p}/tls"), "required when protocol is HTTPS");
        }
        if let Some(tls) = &l.tls {
            c.length(
                &format!("{p}/tls/certificate_file"),
                &tls.certificate_file,
                1,
                512,
            );
            c.length(
                &format!("{p}/tls/private_key_file"),
                &tls.private_key_file,
                1,
                512,
            );
        }
    }

    c.length("/spec/admin/socket_path", &spec.admin.socket_path, 1, 512);
    c.length(
        "/spec/telemetry/metrics_address",
        &spec.telemetry.metrics_address,
        1,
        512,
    );

    c.range(
        "/spec/limits/max_in_flight",
        spec.limits.max_in_flight,
        1,
        1_000_000,
    );
    c.range(
        "/spec/limits/max_header_bytes",
        spec.limits.max_header_bytes,
        1024,
        1_048_576,
    );
    c.range(
        "/spec/limits/max_body_bytes",
        spec.limits.max_body_bytes,
        0,
        1_073_741_824,
    );

    c.range(
        "/spec/timeouts/connect_ms",
        spec.timeouts.connect_ms,
        1,
        60_000,
    );
    c.range(
        "/spec/timeouts/upstream_header_ms",
        spec.timeouts.upstream_header_ms,
        1,
        300_000,
    );
    c.range(
        "/spec/timeouts/idle_ms",
        spec.timeouts.idle_ms,
        1,
        86_400_000,
    );
    c.range(
        "/spec/timeouts/total_ms",
        spec.timeouts.total_ms,
        0,
        86_400_000,
    );

    c.min_items("/spec/backends", spec.backends.len(), 1);
    for (i, b) in spec.backends.iter().enumerate() {
        let p = format!("/spec/backends/{i}");
        c.identifier(&format!("{p}/id"), &b.id);
        c.min_items(&format!("{p}/endpoints"), b.endpoints.len(), 1);
        for (j, e) in b.endpoints.iter().enumerate() {
            c.length(&format!("{p}/endpoints/{j}/address"), &e.address, 1, 255);
            c.range(&format!("{p}/endpoints/{j}/weight"), e.weight, 1, 10_000);
        }
        if b.tls.enabled && b.tls.server_name.is_none() {
            c.problem(
                &format!("{p}/tls/server_name"),
                "required when tls.enabled is true",
            );
        }
        if let Some(name) = &b.tls.server_name {
            c.length(&format!("{p}/tls/server_name"), name, 1, 255);
        }
        if let Some(ca) = &b.tls.ca_file {
            c.length(&format!("{p}/tls/ca_file"), ca, 1, 512);
        }
    }

    c.min_items("/spec/routes", spec.routes.len(), 1);
    for (i, r) in spec.routes.iter().enumerate() {
        let p = format!("/spec/routes/{i}");
        c.identifier(&format!("{p}/id"), &r.id);
        c.identifier(&format!("{p}/listener_id"), &r.listener_id);
        c.min_items(&format!("{p}/hostnames"), r.hostnames.len(), 1);
        for (j, h) in r.hostnames.iter().enumerate() {
            c.length(&format!("{p}/hostnames/{j}"), h, 1, 255);
        }
        c.min_items(&format!("{p}/matches"), r.matches.len(), 1);
        for (j, m) in r.matches.iter().enumerate() {
            let mp = format!("{p}/matches/{j}");
            if !m.path.value.starts_with('/') {
                c.problem(&format!("{mp}/path/value"), "must start with `/`");
            }
            c.length(&format!("{mp}/path/value"), &m.path.value, 1, 2048);
            c.min_items(&format!("{mp}/methods"), m.methods.len(), 1);
            let mut seen = HashSet::new();
            for (k, method) in m.methods.iter().enumerate() {
                if !seen.insert(*method) {
                    c.problem(&format!("{mp}/methods/{k}"), "methods must be unique");
                }
            }
            for (k, h) in m.headers.iter().enumerate() {
                c.length(&format!("{mp}/headers/{k}/name"), &h.name, 1, 128);
                c.length(&format!("{mp}/headers/{k}/value"), &h.value, 0, 1024);
            }
            for (k, q) in m.query_params.iter().enumerate() {
                c.length(&format!("{mp}/query_params/{k}/name"), &q.name, 1, 128);
                c.length(&format!("{mp}/query_params/{k}/value"), &q.value, 0, 1024);
            }
        }
        c.min_items(
            &format!("{p}/action/backend_refs"),
            r.action.backend_refs.len(),
            1,
        );
        for (j, b) in r.action.backend_refs.iter().enumerate() {
            c.identifier(
                &format!("{p}/action/backend_refs/{j}/backend_id"),
                &b.backend_id,
            );
            c.range(
                &format!("{p}/action/backend_refs/{j}/weight"),
                b.weight,
                1,
                10_000,
            );
        }
        for (j, id) in r.policy_ids.iter().enumerate() {
            c.identifier(&format!("{p}/policy_ids/{j}"), id);
        }
        for (j, id) in r.plugin_ids.iter().enumerate() {
            c.identifier(&format!("{p}/plugin_ids/{j}"), id);
        }
        if let Some(v) = r.total_timeout_ms {
            c.range(&format!("{p}/total_timeout_ms"), v, 0, 86_400_000);
        }
        if let Some(v) = r.max_body_bytes {
            c.range(&format!("{p}/max_body_bytes"), v, 0, 1_073_741_824);
        }
    }

    for (i, policy) in spec.policies.iter().enumerate() {
        let p = format!("/spec/policies/{i}");
        c.identifier(&format!("{p}/id"), policy.id());
        match policy {
            Policy::LocalRateLimit(l) => {
                c.range(
                    &format!("{p}/rate_per_second"),
                    l.rate_per_second,
                    1,
                    1_000_000,
                );
                c.range(&format!("{p}/burst"), l.burst, 1, 1_000_000);
            }
            Policy::Jwt(j) => {
                c.length(&format!("{p}/issuer"), &j.issuer, 1, 512);
                c.length(&format!("{p}/audience"), &j.audience, 1, 512);
                if !j.jwks_url.starts_with("https://") {
                    c.problem(&format!("{p}/jwks_url"), "must start with `https://`");
                }
                c.length(&format!("{p}/jwks_url"), &j.jwks_url, 0, 2048);
                c.range(&format!("{p}/refresh_seconds"), j.refresh_seconds, 1, 3600);
                c.range(
                    &format!("{p}/max_stale_seconds"),
                    j.max_stale_seconds,
                    1,
                    86_400,
                );
                c.range(
                    &format!("{p}/clock_skew_seconds"),
                    j.clock_skew_seconds,
                    0,
                    30,
                );
            }
        }
    }

    for (i, plugin) in spec.plugins.iter().enumerate() {
        let p = format!("/spec/plugins/{i}");
        c.identifier(&format!("{p}/id"), &plugin.id);
        c.identifier(&format!("{p}/bundle"), &plugin.bundle);
    }
    if let Some(root) = &spec.plugin_root {
        c.length("/spec/plugin_root", root, 1, 512);
    }
    if let Some(lua) = &spec.lua_executor {
        c.range("/spec/lua_executor/threads", lua.threads, 1, 64);
        c.range(
            "/spec/lua_executor/queue_capacity",
            lua.queue_capacity,
            1,
            4096,
        );
        c.range(
            "/spec/lua_executor/queue_timeout_ms",
            lua.queue_timeout_ms,
            1,
            1000,
        );
    }
    c.problems
}

#[derive(Default)]
struct Checker {
    problems: Vec<Problem>,
}

impl Checker {
    fn problem(&mut self, pointer: &str, message: &str) {
        self.problems
            .push(Problem::new(codes::SCHEMA_VIOLATION, pointer, message));
    }

    /// `^[a-z][a-z0-9-]{0,62}$`
    fn identifier(&mut self, pointer: &str, value: &str) {
        let bytes = value.as_bytes();
        let ok = !bytes.is_empty()
            && bytes.len() <= 63
            && bytes[0].is_ascii_lowercase()
            && bytes[1..]
                .iter()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || *b == b'-');
        if !ok {
            self.problem(
                pointer,
                "must match ^[a-z][a-z0-9-]{0,62}$ (lowercase letter, then up to 62 lowercase letters, digits or hyphens)",
            );
        }
    }

    /// Length in Unicode scalar values, as JSON Schema counts it.
    fn length(&mut self, pointer: &str, value: &str, min: usize, max: usize) {
        let len = value.chars().count();
        if len < min || len > max {
            self.problem(pointer, &format!("length must be between {min} and {max}"));
        }
    }

    fn range(&mut self, pointer: &str, value: u64, min: u64, max: u64) {
        if value < min || value > max {
            self.problem(pointer, &format!("must be between {min} and {max}"));
        }
    }

    fn min_items(&mut self, pointer: &str, len: usize, min: usize) {
        if len < min {
            self.problem(pointer, &format!("must contain at least {min} item(s)"));
        }
    }
}
```

- [ ] **Step 11: Write the parser**

`crates/gateway-config/src/parse.rs`:

```rust
use serde_path_to_error::Segment;

use crate::duplicate::find_duplicate_key;
use crate::error::{ConfigError, Problem, codes, escape_token};
use crate::model::NativeConfig;
use crate::structure;

/// Parses a native configuration document strictly.
///
/// Rejects invalid JSON, duplicate object keys, unknown fields, missing
/// required fields, wrong types and values outside the schema constraints.
/// Does no I/O and never reads secret material.
pub fn parse_config(bytes: &[u8]) -> Result<NativeConfig, ConfigError> {
    match find_duplicate_key(bytes) {
        Err(error) => {
            return Err(ConfigError::single(Problem::new(
                codes::INVALID_JSON,
                "",
                format!(
                    "invalid JSON at line {} column {}",
                    error.line(),
                    error.column()
                ),
            )));
        }
        Ok(Some(pointer)) => {
            return Err(ConfigError::single(Problem::new(
                codes::DUPLICATE_KEY,
                pointer,
                "object key appears more than once",
            )));
        }
        Ok(None) => {}
    }

    let mut de = serde_json::Deserializer::from_slice(bytes);
    let config: NativeConfig =
        serde_path_to_error::deserialize(&mut de).map_err(|e| ConfigError::single(classify(&e)))?;
    ConfigError::from_problems(structure::check(&config))?;
    Ok(config)
}

fn classify(error: &serde_path_to_error::Error<serde_json::Error>) -> Problem {
    let mut pointer = String::new();
    for segment in error.path().iter() {
        match segment {
            Segment::Seq { index } => pointer.push_str(&format!("/{index}")),
            Segment::Map { key } => pointer.push_str(&format!("/{}", escape_token(key))),
            Segment::Enum { .. } | Segment::Unknown => {}
        }
    }
    let raw = error.inner().to_string();
    let message = raw
        .split(" at line ")
        .next()
        .unwrap_or(raw.as_str())
        .to_string();

    if let Some(field) = backticked(&message, "unknown field `") {
        return Problem::new(
            codes::UNKNOWN_FIELD,
            pointer,
            format!("unknown field `{field}`"),
        );
    }
    if let Some(field) = backticked(&message, "missing field `") {
        return Problem::new(
            codes::MISSING_FIELD,
            format!("{pointer}/{}", escape_token(field)),
            format!("missing required field `{field}`"),
        );
    }
    // Never echo the offending value: it may be a credential or a path.
    let safe = match message.split_once(", expected ") {
        Some((_, expected)) => format!("invalid value, expected {expected}"),
        None => "invalid value".to_string(),
    };
    Problem::new(codes::INVALID_VALUE, pointer, safe)
}

fn backticked<'a>(message: &'a str, prefix: &str) -> Option<&'a str> {
    let rest = message.strip_prefix(prefix)?;
    rest.split('`').next()
}
```

- [ ] **Step 12: Export the API (replace the whole file)**

`crates/gateway-config/src/lib.rs`:

```rust
//! Native configuration for ZAAF Gracia: strict parsing, semantic
//! compilation and pure route selection. No network, filesystem or proxy
//! dependencies live in this crate.

mod duplicate;
mod error;
mod model;
mod parse;
mod structure;

pub use error::{ConfigError, Problem, codes};
pub use model::*;
pub use parse::parse_config;
```

- [ ] **Step 13: Run the tests to verify they pass**

Run: `cargo test -p gateway-config`
Expected: unit tests `4 passed` (duplicate.rs) and `tests/parse.rs` `14 passed`, including `all_shipped_examples_parse` for `gateway.json`, `gateway-jwt.json` and `gateway-lua.json`.

- [ ] **Step 14: Lint**

Run: `cargo fmt --all -- --check && cargo clippy -p gateway-config --all-targets --locked -- -D warnings`
Expected: clean.

- [ ] **Step 15: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-config
git commit -m "feat(config): strict native config parsing

Unknown fields, duplicate keys, wrong types and schema constraint
violations are rejected with JSON pointers and value-free messages.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 3: `gateway-config` semantic compilation

**Files:**
- Create: `crates/gateway-config/src/compile.rs`
- Modify: `crates/gateway-config/src/error.rs` (add codes), `crates/gateway-config/src/lib.rs`
- Test: `crates/gateway-config/tests/compile.rs` (plus `host_port_forms` unit test in `compile.rs`)

**Interfaces:**
- Consumes: `NativeConfig`, `Problem`, `ConfigError` from Task 2.
- Produces:
  - `pub struct CompileContext` with `CompileContext::standalone()`.
  - `pub fn compile_config(config: NativeConfig, context: &CompileContext) -> Result<CompiledConfig, ConfigError>` (collects all problems).
  - `pub struct CompiledConfig { pub name: String, pub native: NativeConfig, pub listeners: Vec<CompiledListener>, pub backends: Vec<CompiledBackend>, pub routes: Vec<CompiledRoute>, pub order: Vec<(usize, usize)> }` (`order` = `(route index, match index)` in precedence order)
  - `CompiledListener { id, address: SocketAddr, protocol: ListenerProtocol, http2: bool }`
  - `CompiledBackend { id, protocol: BackendProtocol, tls_enabled: bool, endpoints: Vec<CompiledEndpoint> }`; `CompiledEndpoint { host: String, port: u16, weight: u64 }` with `authority() -> String`.
  - `CompiledRoute { id, listener_id, hostnames: Vec<String>, matches: Vec<CompiledMatch>, backend_refs: Vec<CompiledBackendRef { backend_index: usize, backend_id: String, weight: u64 }>, policy_ids, plugin_ids, total_timeout_ms: Option<u64>, max_body_bytes: Option<u64> }`
  - `CompiledMatch { path: PathRule, methods: Vec<Method>, headers: Vec<(String, String)>, query: Vec<(String, String)> }`; `PathRule::{Exact(String), Prefix(String)}`.
  - New codes: `DUPLICATE_ID, UNKNOWN_REFERENCE, DUPLICATE_REFERENCE, INVALID_ADDRESS, ADDRESS_CONFLICT, INVALID_HOSTNAME, INVALID_MATCH, MISSING_DEPENDENCY`.

Rules implemented (spec 3.1/3.2):
- IDs unique per list (problem at the second occurrence's `/id`); every `listener_id`, `backend_id`, `policy_ids[]`, `plugin_ids[]` resolves; a policy/plugin listed twice on one route is `DUPLICATE_REFERENCE`.
- Listener `address` must be an IP literal + port; two listeners on one address is `ADDRESS_CONFLICT`. Endpoint `address` is `host:port` (DNS name, IPv4, or `[IPv6]`), port 1–65535; resolution happens later, at `serve` startup.
- Route hostnames are lowercased, trailing dot removed; wildcards, ports and IPv6 literals are rejected (exact match only in V2). The schema requires at least one hostname per route, so there is no catch-all host.
- PathPrefix values drop trailing slashes (`/api/` → `/api`; `/` stays `/`). Paths may not contain `?`, `#`, whitespace or control characters. Header names must be HTTP tokens and are lowercased; header values may not contain CR/LF/NUL. Query names may not contain `&`, `=`, `#`, whitespace; values may not contain `&`, `#`, whitespace (raw percent-encoded form, TECHNICAL_DESIGN §4).
- Non-empty `plugins` requires `plugin_root` and `lua_executor`.
- Precedence order: Exact before PathPrefix, then longer path, then more header + query predicates, then configuration order (stable sort).

- [ ] **Step 1: Write the failing compile tests**

`crates/gateway-config/tests/compile.rs`:

```rust
mod common;

use gateway_config::{CompileContext, ConfigError, PathRule, codes, compile_config, parse_config};
use serde_json::{Value, json};

fn compile(doc: &Value) -> Result<gateway_config::CompiledConfig, ConfigError> {
    let native = parse_config(&common::bytes(doc)).expect("document must parse");
    compile_config(native, &CompileContext::standalone())
}

fn codes_and_pointers(err: ConfigError) -> Vec<(&'static str, String)> {
    err.problems
        .into_iter()
        .map(|p| (p.code, p.pointer))
        .collect()
}

#[test]
fn compiles_minimal_config() {
    let compiled = compile(&common::minimal()).unwrap();
    assert_eq!(compiled.name, "test");
    assert_eq!(compiled.listeners[0].address.to_string(), "127.0.0.1:8080");
    assert_eq!(
        compiled.backends[0].endpoints[0].authority(),
        "127.0.0.1:9000"
    );
    let route = &compiled.routes[0];
    assert_eq!(route.hostnames, ["api.localhost"]);
    assert_eq!(route.matches[0].path, PathRule::Prefix("/api".into()));
    assert_eq!(route.backend_refs[0].backend_index, 0);
}

#[test]
fn compiles_every_shipped_example() {
    for name in ["gateway.json", "gateway-jwt.json", "gateway-lua.json"] {
        let path = format!(
            "{}/../../examples/standalone/{name}",
            env!("CARGO_MANIFEST_DIR")
        );
        let native = parse_config(&std::fs::read(path).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone())
            .unwrap_or_else(|e| panic!("{name}: {e}"));
    }
}

#[test]
fn rejects_duplicate_ids_at_second_occurrence() {
    let mut doc = common::minimal();
    let backend = doc["spec"]["backends"][0].clone();
    doc["spec"]["backends"]
        .as_array_mut()
        .unwrap()
        .push(backend);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(codes::DUPLICATE_ID, "/spec/backends/1/id".to_string())]
    );
}

#[test]
fn rejects_unknown_references() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["listener_id"] = json!("other");
    doc["spec"]["routes"][0]["action"]["backend_refs"][0]["backend_id"] = json!("missing");
    doc["spec"]["routes"][0]["policy_ids"] = json!(["nope"]);
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["nada"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/listener_id".to_string()
            ),
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/action/backend_refs/0/backend_id".to_string()
            ),
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/policy_ids/0".to_string()
            ),
            (
                codes::UNKNOWN_REFERENCE,
                "/spec/routes/0/plugin_ids/0".to_string()
            ),
        ]
    );
}

#[test]
fn rejects_policy_listed_twice() {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = json!([{
        "id": "limit", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 1, "key": "client_ip"
    }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["limit", "limit"]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::DUPLICATE_REFERENCE,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
}

#[test]
fn rejects_bad_listener_address_and_conflicts() {
    let mut doc = common::minimal();
    let mut second = doc["spec"]["listeners"][0].clone();
    second["id"] = json!("http-2");
    doc["spec"]["listeners"]
        .as_array_mut()
        .unwrap()
        .push(second);
    let mut third = doc["spec"]["listeners"][0].clone();
    third["id"] = json!("http-3");
    third["address"] = json!("localhost:8080");
    doc["spec"]["listeners"].as_array_mut().unwrap().push(third);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (
                codes::ADDRESS_CONFLICT,
                "/spec/listeners/1/address".to_string()
            ),
            (
                codes::INVALID_ADDRESS,
                "/spec/listeners/2/address".to_string()
            ),
        ]
    );
}

#[test]
fn rejects_bad_endpoint_address() {
    let mut doc = common::minimal();
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("http://127.0.0.1:9000");
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [(
            codes::INVALID_ADDRESS,
            "/spec/backends/0/endpoints/0/address".to_string()
        )]
    );
}

#[test]
fn rejects_wildcard_and_port_hostnames() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["hostnames"] =
        json!(["*.example.com", "api.localhost:8080", "Ok.Example.COM."]);
    let err = compile(&doc).unwrap_err();
    assert_eq!(
        codes_and_pointers(err),
        [
            (
                codes::INVALID_HOSTNAME,
                "/spec/routes/0/hostnames/0".to_string()
            ),
            (
                codes::INVALID_HOSTNAME,
                "/spec/routes/0/hostnames/1".to_string()
            ),
        ]
    );
}

#[test]
fn normalises_hostnames_and_prefixes() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["hostnames"] = json!(["Ok.Example.COM."]);
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/api/");
    let compiled = compile(&doc).unwrap();
    assert_eq!(compiled.routes[0].hostnames, ["ok.example.com"]);
    assert_eq!(
        compiled.routes[0].matches[0].path,
        PathRule::Prefix("/api".into())
    );
}

#[test]
fn root_prefix_stays_root() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/");
    let compiled = compile(&doc).unwrap();
    assert_eq!(
        compiled.routes[0].matches[0].path,
        PathRule::Prefix("/".into())
    );
}

#[test]
fn rejects_unsafe_match_predicates() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["matches"][0]["path"]["value"] = json!("/api?x=1");
    doc["spec"]["routes"][0]["matches"][0]["headers"] =
        json!([{ "name": "x version", "value": "a\r\nb" }]);
    doc["spec"]["routes"][0]["matches"][0]["query_params"] =
        json!([{ "name": "a=b", "value": "c&d" }]);
    let m = "/spec/routes/0/matches/0";
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (codes::INVALID_MATCH, format!("{m}/path/value")),
            (codes::INVALID_MATCH, format!("{m}/headers/0/name")),
            (codes::INVALID_MATCH, format!("{m}/headers/0/value")),
            (codes::INVALID_MATCH, format!("{m}/query_params/0/name")),
            (codes::INVALID_MATCH, format!("{m}/query_params/0/value")),
        ]
    );
}

#[test]
fn plugins_require_root_and_executor() {
    let mut doc = common::minimal();
    doc["spec"]["plugins"] = json!([{ "id": "p", "bundle": "add-header", "config": {} }]);
    assert_eq!(
        codes_and_pointers(compile(&doc).unwrap_err()),
        [
            (codes::MISSING_DEPENDENCY, "/spec/plugin_root".to_string()),
            (codes::MISSING_DEPENDENCY, "/spec/lua_executor".to_string()),
        ]
    );
}

#[test]
fn precedence_order_is_exact_then_longer_path_then_predicates_then_config_order() {
    let mut doc = common::minimal();
    let base = doc["spec"]["routes"][0].clone();
    let route = |id: &str, path_type: &str, path: &str, headers: Value| {
        let mut r = base.clone();
        r["id"] = json!(id);
        r["matches"] = json!([{
            "path": { "type": path_type, "value": path },
            "methods": ["GET"],
            "headers": headers
        }]);
        r
    };
    doc["spec"]["routes"] = json!([
        route("short", "PathPrefix", "/api", json!([])),
        route("exact", "Exact", "/api/x", json!([])),
        route("long", "PathPrefix", "/api/x", json!([])),
        route(
            "short-header",
            "PathPrefix",
            "/api",
            json!([{ "name": "x-v", "value": "2" }])
        ),
        route("short-again", "PathPrefix", "/api", json!([])),
    ]);
    let compiled = compile(&doc).unwrap();
    let ids: Vec<&str> = compiled
        .order
        .iter()
        .map(|&(r, _)| compiled.routes[r].id.as_str())
        .collect();
    assert_eq!(
        ids,
        ["exact", "long", "short-header", "short", "short-again"]
    );
}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gateway-config --test compile`
Expected: compile errors `unresolved imports gateway_config::CompileContext, gateway_config::PathRule, gateway_config::compile_config`.

- [ ] **Step 3: Add the compile error codes**

In `crates/gateway-config/src/error.rs`, inside `pub mod codes`, after the `SCHEMA_VIOLATION` line add:

```rust
    pub const DUPLICATE_ID: &str = "DUPLICATE_ID";
    pub const UNKNOWN_REFERENCE: &str = "UNKNOWN_REFERENCE";
    pub const DUPLICATE_REFERENCE: &str = "DUPLICATE_REFERENCE";
    pub const INVALID_ADDRESS: &str = "INVALID_ADDRESS";
    pub const ADDRESS_CONFLICT: &str = "ADDRESS_CONFLICT";
    pub const INVALID_HOSTNAME: &str = "INVALID_HOSTNAME";
    pub const INVALID_MATCH: &str = "INVALID_MATCH";
    pub const MISSING_DEPENDENCY: &str = "MISSING_DEPENDENCY";
```

- [ ] **Step 4: Write the compiler**

`crates/gateway-config/src/compile.rs`:

```rust
//! Semantic compilation: resolves references, validates addresses and match
//! predicates, and precomputes the deterministic route precedence order.

use std::collections::{HashMap, HashSet};
use std::net::{Ipv6Addr, SocketAddr};

use crate::error::{ConfigError, Problem, codes};
use crate::model::*;

/// Inputs that change how a configuration compiles. Standalone file mode is
/// the only context in V2; managed and Kubernetes contexts come later.
#[derive(Debug, Clone, Default)]
pub struct CompileContext {
    _private: (),
}

impl CompileContext {
    pub fn standalone() -> Self {
        Self::default()
    }
}

#[derive(Debug, Clone)]
pub struct CompiledConfig {
    pub name: String,
    /// The validated source document, kept for capability checks and limits.
    pub native: NativeConfig,
    pub listeners: Vec<CompiledListener>,
    pub backends: Vec<CompiledBackend>,
    pub routes: Vec<CompiledRoute>,
    /// `(route index, match index)` pairs, highest precedence first:
    /// Exact before PathPrefix, then longer path, then more header and
    /// query predicates, then configuration order. `select_route` walks it.
    pub order: Vec<(usize, usize)>,
}

#[derive(Debug, Clone)]
pub struct CompiledListener {
    pub id: String,
    pub address: SocketAddr,
    pub protocol: ListenerProtocol,
    pub http2: bool,
}

#[derive(Debug, Clone)]
pub struct CompiledBackend {
    pub id: String,
    pub protocol: BackendProtocol,
    pub tls_enabled: bool,
    pub endpoints: Vec<CompiledEndpoint>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledEndpoint {
    /// Hostname, IPv4 literal, or IPv6 literal without brackets.
    pub host: String,
    pub port: u16,
    pub weight: u64,
}

impl CompiledEndpoint {
    /// `host:port`, with brackets around IPv6 literals.
    pub fn authority(&self) -> String {
        if self.host.contains(':') {
            format!("[{}]:{}", self.host, self.port)
        } else {
            format!("{}:{}", self.host, self.port)
        }
    }
}

#[derive(Debug, Clone)]
pub struct CompiledRoute {
    pub id: String,
    pub listener_id: String,
    /// Lowercase, without ports.
    pub hostnames: Vec<String>,
    pub matches: Vec<CompiledMatch>,
    pub backend_refs: Vec<CompiledBackendRef>,
    pub policy_ids: Vec<String>,
    pub plugin_ids: Vec<String>,
    pub total_timeout_ms: Option<u64>,
    pub max_body_bytes: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledBackendRef {
    pub backend_index: usize,
    pub backend_id: String,
    pub weight: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledMatch {
    pub path: PathRule,
    pub methods: Vec<Method>,
    /// Lowercase header name and exact value.
    pub headers: Vec<(String, String)>,
    /// Raw (percent-encoded) query name and value.
    pub query: Vec<(String, String)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PathRule {
    Exact(String),
    /// Normalised without a trailing slash, except the root prefix `/`.
    Prefix(String),
}

impl PathRule {
    fn rank(&self) -> (u8, usize) {
        match self {
            PathRule::Exact(p) => (1, p.len()),
            PathRule::Prefix(p) => (0, p.len()),
        }
    }
}

/// Compiles a parsed configuration. Collects every semantic problem rather
/// than stopping at the first one.
pub fn compile_config(
    config: NativeConfig,
    _context: &CompileContext,
) -> Result<CompiledConfig, ConfigError> {
    let mut problems = Vec::new();
    let spec = &config.spec;

    let listener_ids = unique_ids(
        spec.listeners.iter().map(|l| l.id.as_str()),
        "/spec/listeners",
        &mut problems,
    );
    let backend_ids = unique_ids(
        spec.backends.iter().map(|b| b.id.as_str()),
        "/spec/backends",
        &mut problems,
    );
    unique_ids(
        spec.routes.iter().map(|r| r.id.as_str()),
        "/spec/routes",
        &mut problems,
    );
    let policy_ids = unique_ids(
        spec.policies.iter().map(Policy::id),
        "/spec/policies",
        &mut problems,
    );
    let plugin_ids = unique_ids(
        spec.plugins.iter().map(|p| p.id.as_str()),
        "/spec/plugins",
        &mut problems,
    );

    let mut listeners = Vec::new();
    let mut bound: HashSet<SocketAddr> = HashSet::new();
    for (i, l) in spec.listeners.iter().enumerate() {
        let pointer = format!("/spec/listeners/{i}/address");
        match l.address.parse::<SocketAddr>() {
            Ok(address) => {
                if !bound.insert(address) {
                    problems.push(Problem::new(
                        codes::ADDRESS_CONFLICT,
                        pointer,
                        "another listener already binds this address",
                    ));
                }
                listeners.push(CompiledListener {
                    id: l.id.clone(),
                    address,
                    protocol: l.protocol,
                    http2: l.http2,
                });
            }
            Err(_) => problems.push(Problem::new(
                codes::INVALID_ADDRESS,
                pointer,
                "listener address must be an IP literal and port, for example 127.0.0.1:8080",
            )),
        }
    }

    let mut backends = Vec::new();
    for (i, b) in spec.backends.iter().enumerate() {
        let mut endpoints = Vec::new();
        for (j, e) in b.endpoints.iter().enumerate() {
            match parse_host_port(&e.address) {
                Some((host, port)) => endpoints.push(CompiledEndpoint {
                    host,
                    port,
                    weight: e.weight,
                }),
                None => problems.push(Problem::new(
                    codes::INVALID_ADDRESS,
                    format!("/spec/backends/{i}/endpoints/{j}/address"),
                    "endpoint address must be host:port with a port between 1 and 65535",
                )),
            }
        }
        backends.push(CompiledBackend {
            id: b.id.clone(),
            protocol: b.protocol,
            tls_enabled: b.tls.enabled,
            endpoints,
        });
    }

    let mut routes = Vec::new();
    for (i, r) in spec.routes.iter().enumerate() {
        let p = format!("/spec/routes/{i}");
        if !listener_ids.contains_key(r.listener_id.as_str()) {
            problems.push(unknown_reference(format!("{p}/listener_id"), "listener"));
        }
        let mut hostnames = Vec::new();
        for (j, h) in r.hostnames.iter().enumerate() {
            match normalise_route_hostname(h) {
                Ok(h) => hostnames.push(h),
                Err(message) => problems.push(Problem::new(
                    codes::INVALID_HOSTNAME,
                    format!("{p}/hostnames/{j}"),
                    message,
                )),
            }
        }
        let mut matches = Vec::new();
        for (j, m) in r.matches.iter().enumerate() {
            matches.push(compile_match(m, &format!("{p}/matches/{j}"), &mut problems));
        }
        let mut backend_refs = Vec::new();
        for (j, b) in r.action.backend_refs.iter().enumerate() {
            match backend_ids.get(b.backend_id.as_str()) {
                Some(&backend_index) => backend_refs.push(CompiledBackendRef {
                    backend_index,
                    backend_id: b.backend_id.clone(),
                    weight: b.weight,
                }),
                None => problems.push(unknown_reference(
                    format!("{p}/action/backend_refs/{j}/backend_id"),
                    "backend",
                )),
            }
        }
        check_refs(
            &r.policy_ids,
            &policy_ids,
            &format!("{p}/policy_ids"),
            "policy",
            &mut problems,
        );
        check_refs(
            &r.plugin_ids,
            &plugin_ids,
            &format!("{p}/plugin_ids"),
            "plugin",
            &mut problems,
        );
        routes.push(CompiledRoute {
            id: r.id.clone(),
            listener_id: r.listener_id.clone(),
            hostnames,
            matches,
            backend_refs,
            policy_ids: r.policy_ids.clone(),
            plugin_ids: r.plugin_ids.clone(),
            total_timeout_ms: r.total_timeout_ms,
            max_body_bytes: r.max_body_bytes,
        });
    }

    if !spec.plugins.is_empty() {
        if spec.plugin_root.is_none() {
            problems.push(Problem::new(
                codes::MISSING_DEPENDENCY,
                "/spec/plugin_root",
                "required when plugins are configured",
            ));
        }
        if spec.lua_executor.is_none() {
            problems.push(Problem::new(
                codes::MISSING_DEPENDENCY,
                "/spec/lua_executor",
                "required when plugins are configured",
            ));
        }
    }

    ConfigError::from_problems(problems)?;

    let mut order: Vec<(usize, usize)> = routes
        .iter()
        .enumerate()
        .flat_map(|(r, route)| (0..route.matches.len()).map(move |m| (r, m)))
        .collect();
    // Exact before PathPrefix, then longer path, then more header/query
    // predicates, then configuration order (the sort is stable).
    order.sort_by_key(|&(r, m)| {
        let rule = &routes[r].matches[m];
        let (exact, len) = rule.path.rank();
        let predicates = rule.headers.len() + rule.query.len();
        std::cmp::Reverse((exact, len, predicates))
    });

    Ok(CompiledConfig {
        name: config.metadata.name.clone(),
        native: config,
        listeners,
        backends,
        routes,
        order,
    })
}

fn unique_ids<'a>(
    ids: impl Iterator<Item = &'a str>,
    collection: &str,
    problems: &mut Vec<Problem>,
) -> HashMap<&'a str, usize> {
    let mut index = HashMap::new();
    for (i, id) in ids.enumerate() {
        if index.contains_key(id) {
            problems.push(Problem::new(
                codes::DUPLICATE_ID,
                format!("{collection}/{i}/id"),
                "id is already used by another item in this list",
            ));
        } else {
            index.insert(id, i);
        }
    }
    index
}

fn unknown_reference(pointer: String, what: &str) -> Problem {
    Problem::new(
        codes::UNKNOWN_REFERENCE,
        pointer,
        format!("refers to a {what} that does not exist"),
    )
}

fn check_refs(
    refs: &[String],
    known: &HashMap<&str, usize>,
    pointer: &str,
    what: &str,
    problems: &mut Vec<Problem>,
) {
    let mut seen = HashSet::new();
    for (j, id) in refs.iter().enumerate() {
        if !known.contains_key(id.as_str()) {
            problems.push(unknown_reference(format!("{pointer}/{j}"), what));
        } else if !seen.insert(id.as_str()) {
            problems.push(Problem::new(
                codes::DUPLICATE_REFERENCE,
                format!("{pointer}/{j}"),
                format!("{what} is listed more than once"),
            ));
        }
    }
}

fn compile_match(m: &RouteMatch, pointer: &str, problems: &mut Vec<Problem>) -> CompiledMatch {
    let value = &m.path.value;
    if value
        .chars()
        .any(|c| c == '?' || c == '#' || c.is_whitespace() || c.is_control())
    {
        problems.push(Problem::new(
            codes::INVALID_MATCH,
            format!("{pointer}/path/value"),
            "path must not contain `?`, `#`, whitespace or control characters",
        ));
    }
    let path = match m.path.kind {
        PathMatchType::Exact => PathRule::Exact(value.clone()),
        PathMatchType::PathPrefix => {
            let trimmed = value.trim_end_matches('/');
            PathRule::Prefix(if trimmed.is_empty() {
                "/".into()
            } else {
                trimmed.into()
            })
        }
    };
    let mut headers = Vec::new();
    for (k, h) in m.headers.iter().enumerate() {
        if !h.name.bytes().all(is_tchar) {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/headers/{k}/name"),
                "header name must be an HTTP token",
            ));
        }
        if h.value.bytes().any(|b| b == b'\r' || b == b'\n' || b == 0) {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/headers/{k}/value"),
                "header value must not contain CR, LF or NUL",
            ));
        }
        headers.push((h.name.to_ascii_lowercase(), h.value.clone()));
    }
    let mut query = Vec::new();
    for (k, q) in m.query_params.iter().enumerate() {
        if q.name
            .chars()
            .any(|c| matches!(c, '&' | '=' | '#') || c.is_whitespace() || c.is_control())
        {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/query_params/{k}/name"),
                "query name must be percent-encoded: no `&`, `=`, `#` or whitespace",
            ));
        }
        if q.value
            .chars()
            .any(|c| matches!(c, '&' | '#') || c.is_whitespace() || c.is_control())
        {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/query_params/{k}/value"),
                "query value must be percent-encoded: no `&`, `#` or whitespace",
            ));
        }
        query.push((q.name.clone(), q.value.clone()));
    }
    CompiledMatch {
        path,
        methods: m.methods.clone(),
        headers,
        query,
    }
}

/// RFC 9110 `tchar`.
fn is_tchar(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)
}

fn normalise_route_hostname(raw: &str) -> Result<String, &'static str> {
    let host = raw.to_ascii_lowercase();
    if host.contains('*') {
        return Err("wildcard hostnames are not supported");
    }
    if host.contains(':') {
        return Err("hostname must not include a port or be an IPv6 literal");
    }
    let host = host.strip_suffix('.').unwrap_or(&host);
    let valid = !host.is_empty()
        && host.split('.').all(|label| {
            !label.is_empty()
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        });
    if valid {
        Ok(host.to_string())
    } else {
        Err("hostname must be DNS labels of letters, digits and hyphens")
    }
}

/// Parses `host:port` where host is a DNS name, IPv4 literal or bracketed
/// IPv6 literal. Returns the host without brackets.
pub(crate) fn parse_host_port(raw: &str) -> Option<(String, u16)> {
    let (host, port) = if let Some(rest) = raw.strip_prefix('[') {
        let (host, port) = rest.split_once("]:")?;
        host.parse::<Ipv6Addr>().ok()?;
        (host.to_string(), port)
    } else {
        let (host, port) = raw.rsplit_once(':')?;
        let ok = !host.is_empty()
            && host
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-');
        if !ok {
            return None;
        }
        (host.to_ascii_lowercase(), port)
    };
    let port: u16 = port.parse().ok()?;
    (port != 0).then_some((host, port))
}

#[cfg(test)]
mod tests {
    use super::parse_host_port;

    #[test]
    fn host_port_forms() {
        assert_eq!(
            parse_host_port("127.0.0.1:9000"),
            Some(("127.0.0.1".into(), 9000))
        );
        assert_eq!(
            parse_host_port("Echo.Internal:80"),
            Some(("echo.internal".into(), 80))
        );
        assert_eq!(parse_host_port("[::1]:8080"), Some(("::1".into(), 8080)));
        assert_eq!(parse_host_port("::1:8080"), None);
        assert_eq!(parse_host_port("127.0.0.1"), None);
        assert_eq!(parse_host_port("127.0.0.1:0"), None);
        assert_eq!(parse_host_port("127.0.0.1:65536"), None);
        assert_eq!(parse_host_port("http://x:80"), None);
        assert_eq!(parse_host_port("x/y:80"), None);
    }
}
```

- [ ] **Step 5: Export the compiler (replace the whole file)**

`crates/gateway-config/src/lib.rs`:

```rust
//! Native configuration for ZAAF Gracia: strict parsing, semantic
//! compilation and pure route selection. No network, filesystem or proxy
//! dependencies live in this crate.

mod compile;
mod duplicate;
mod error;
mod model;
mod parse;
mod structure;

pub use compile::{
    CompileContext, CompiledBackend, CompiledBackendRef, CompiledConfig, CompiledEndpoint,
    CompiledListener, CompiledMatch, CompiledRoute, PathRule, compile_config,
};
pub use error::{ConfigError, Problem, codes};
pub use model::*;
pub use parse::parse_config;
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `cargo test -p gateway-config`
Expected: unit tests `5 passed`, `tests/compile.rs` `13 passed`, `tests/parse.rs` `14 passed`.

- [ ] **Step 7: Lint**

Run: `cargo fmt --all -- --check && cargo clippy -p gateway-config --all-targets --locked -- -D warnings`
Expected: clean.

- [ ] **Step 8: Commit**

```bash
git add crates/gateway-config
git commit -m "feat(config): compile references, addresses and route precedence

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 4: `RequestMeta` and `select_route`

**Files:**
- Create: `crates/gateway-config/src/request.rs`, `crates/gateway-config/src/route.rs`
- Modify: `crates/gateway-config/src/lib.rs`
- Test: `crates/gateway-config/tests/routing.rs`

**Interfaces:**
- Consumes: `CompiledConfig` (its `order`, `routes`), `CompiledMatch`, `PathRule`, `Method::as_str` from Task 3.
- Produces:
  - `RequestMeta::new(host: &str, method: &str, target: &str) -> Result<RequestMeta, RequestMetaError>` where `target` is origin form (`/path?query`). Builders `with_listener(impl Into<String>)`, `with_header(&str, &str)`; accessors `listener_id() -> Option<&str>`, `host()`, `method()`, `path()`, `query() -> Option<&str>`, `headers() -> &[(String, String)]`.
  - `RequestMetaError::{InvalidMethod, InvalidTarget}` (implements `Display` and `Error`).
  - `pub fn select_route<'a>(config: &'a CompiledConfig, request: &RequestMeta) -> Option<&'a CompiledRoute>`.

Semantics (spec 3.2): request host is lowercased, port and trailing dot removed; Exact compares the raw path byte for byte (no percent-decoding); PathPrefix `/api` matches `/api` and `/api/...` but not `/apix`; a header predicate matches if any value of that header equals it exactly (name case-insensitive); a query predicate matches if any raw `name=value` pair equals it; the first candidate in precedence order whose listener, hostname and match all accept wins.

- [ ] **Step 1: Write the failing routing tests**

`crates/gateway-config/tests/routing.rs`:

```rust
mod common;

use gateway_config::{
    CompileContext, CompiledConfig, RequestMeta, RequestMetaError, compile_config, parse_config,
    select_route,
};
use serde_json::{Value, json};

fn compile(doc: &Value) -> CompiledConfig {
    compile_config(
        parse_config(&common::bytes(doc)).unwrap(),
        &CompileContext::standalone(),
    )
    .unwrap()
}

fn selected<'a>(config: &'a CompiledConfig, request: &RequestMeta) -> Option<&'a str> {
    select_route(config, request).map(|r| r.id.as_str())
}

fn get(host: &str, target: &str) -> RequestMeta {
    RequestMeta::new(host, "GET", target).unwrap()
}

fn route(id: &str, path_type: &str, path: &str) -> Value {
    json!({
        "id": id,
        "listener_id": "http",
        "hostnames": ["api.localhost"],
        "matches": [ { "path": { "type": path_type, "value": path }, "methods": ["GET"] } ],
        "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
        "policy_ids": [],
        "plugin_ids": []
    })
}

fn with_routes(routes: Vec<Value>) -> CompiledConfig {
    let mut doc = common::minimal();
    doc["spec"]["routes"] = Value::Array(routes);
    compile(&doc)
}

#[test]
fn path_prefix_obeys_segment_boundary() {
    let config = compile(&common::minimal());
    assert_eq!(
        selected(&config, &get("api.localhost", "/api")),
        Some("echo-route")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/orders")),
        Some("echo-route")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/")),
        Some("echo-route")
    );
    assert_eq!(selected(&config, &get("api.localhost", "/apix")), None);
    assert_eq!(selected(&config, &get("api.localhost", "/")), None);
}

#[test]
fn trailing_slash_in_prefix_is_ignored() {
    let config = with_routes(vec![route("r", "PathPrefix", "/api/")]);
    assert_eq!(selected(&config, &get("api.localhost", "/api")), Some("r"));
    assert_eq!(selected(&config, &get("api.localhost", "/apix")), None);
}

#[test]
fn root_prefix_matches_everything() {
    let config = with_routes(vec![route("r", "PathPrefix", "/")]);
    assert_eq!(selected(&config, &get("api.localhost", "/")), Some("r"));
    assert_eq!(
        selected(&config, &get("api.localhost", "/anything/else")),
        Some("r")
    );
}

#[test]
fn exact_is_byte_equal_on_the_raw_path() {
    let config = with_routes(vec![route("r", "Exact", "/a%2Fb")]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/a%2Fb")),
        Some("r")
    );
    assert_eq!(selected(&config, &get("api.localhost", "/a/b")), None);
    assert_eq!(selected(&config, &get("api.localhost", "/a%2fb")), None);
}

#[test]
fn method_must_be_listed() {
    let config = compile(&common::minimal());
    let delete = RequestMeta::new("api.localhost", "DELETE", "/api").unwrap();
    let post = RequestMeta::new("api.localhost", "POST", "/api").unwrap();
    assert_eq!(selected(&config, &delete), None);
    assert_eq!(selected(&config, &post), Some("echo-route"));
}

#[test]
fn host_ignores_port_case_and_trailing_dot() {
    let config = compile(&common::minimal());
    assert_eq!(
        selected(&config, &get("API.localhost:8080", "/api")),
        Some("echo-route")
    );
    assert_eq!(
        selected(&config, &get("api.localhost.", "/api")),
        Some("echo-route")
    );
    assert_eq!(selected(&config, &get("other.localhost", "/api")), None);
    assert_eq!(selected(&config, &get("", "/api")), None);
}

#[test]
fn listener_restricts_candidates() {
    let config = compile(&common::minimal());
    assert_eq!(
        selected(&config, &get("api.localhost", "/api").with_listener("http")),
        Some("echo-route")
    );
    assert_eq!(
        selected(
            &config,
            &get("api.localhost", "/api").with_listener("other")
        ),
        None
    );
}

#[test]
fn exact_beats_prefix_then_longer_path_wins() {
    let config = with_routes(vec![
        route("short-prefix", "PathPrefix", "/api"),
        route("long-prefix", "PathPrefix", "/api/orders"),
        route("exact", "Exact", "/api/orders"),
    ]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/orders")),
        Some("exact")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/orders/7")),
        Some("long-prefix")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/users")),
        Some("short-prefix")
    );
}

#[test]
fn more_predicates_win_then_configuration_order() {
    let mut versioned = route("versioned", "PathPrefix", "/api");
    versioned["matches"][0]["headers"] = json!([{ "name": "X-Version", "value": "v2" }]);
    let config = with_routes(vec![
        route("first", "PathPrefix", "/api"),
        route("second", "PathPrefix", "/api"),
        versioned,
    ]);
    let plain = get("api.localhost", "/api/x");
    let v2 = get("api.localhost", "/api/x").with_header("x-version", "v2");
    assert_eq!(selected(&config, &plain), Some("first"));
    assert_eq!(selected(&config, &v2), Some("versioned"));
}

#[test]
fn header_names_are_case_insensitive_values_exact_and_any_value_counts() {
    let mut r = route("r", "PathPrefix", "/");
    r["matches"][0]["headers"] = json!([{ "name": "X-Tenant", "value": "Blue" }]);
    let config = with_routes(vec![r]);
    let hit = get("api.localhost", "/")
        .with_header("x-tenant", "red")
        .with_header("X-TENANT", "Blue");
    let miss = get("api.localhost", "/").with_header("x-tenant", "blue");
    assert_eq!(selected(&config, &hit), Some("r"));
    assert_eq!(selected(&config, &miss), None);
}

#[test]
fn query_predicates_use_raw_encoded_pairs() {
    let mut r = route("r", "PathPrefix", "/");
    r["matches"][0]["query_params"] = json!([{ "name": "version", "value": "a%20b=c" }]);
    let config = with_routes(vec![r]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/x?y=1&version=a%20b=c")),
        Some("r")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/x?version=a b=c")),
        None
    );
    assert_eq!(selected(&config, &get("api.localhost", "/x")), None);
}

#[test]
fn request_meta_rejects_bad_method_and_target() {
    assert_eq!(
        RequestMeta::new("h", "", "/").unwrap_err(),
        RequestMetaError::InvalidMethod
    );
    assert_eq!(
        RequestMeta::new("h", "GE T", "/").unwrap_err(),
        RequestMetaError::InvalidMethod
    );
    assert_eq!(
        RequestMeta::new("h", "GET", "*").unwrap_err(),
        RequestMetaError::InvalidTarget
    );
    assert_eq!(
        RequestMeta::new("h", "GET", "http://h/").unwrap_err(),
        RequestMetaError::InvalidTarget
    );
}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gateway-config --test routing`
Expected: compile errors `unresolved imports gateway_config::RequestMeta, gateway_config::RequestMetaError, gateway_config::select_route`.

- [ ] **Step 3: Write `RequestMeta`**

`crates/gateway-config/src/request.rs`:

```rust
use std::fmt;

/// The parts of a request that route selection looks at. Values are kept in
/// their raw on-the-wire form: the path and query are never percent-decoded,
/// so routing sees exactly what the upstream will receive.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RequestMeta {
    listener_id: Option<String>,
    host: String,
    method: String,
    path: String,
    query: Option<String>,
    headers: Vec<(String, String)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RequestMetaError {
    /// The method is empty or not an HTTP token.
    InvalidMethod,
    /// The request target is not in origin form (`/path?query`).
    InvalidTarget,
}

impl fmt::Display for RequestMetaError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            RequestMetaError::InvalidMethod => f.write_str("method must be an HTTP token"),
            RequestMetaError::InvalidTarget => f.write_str("target must start with `/`"),
        }
    }
}

impl std::error::Error for RequestMetaError {}

impl RequestMeta {
    /// `host` may carry a port, which is ignored. `target` is the origin-form
    /// request target, for example `/api/orders?id=7`.
    pub fn new(host: &str, method: &str, target: &str) -> Result<Self, RequestMetaError> {
        if method.is_empty()
            || !method
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b))
        {
            return Err(RequestMetaError::InvalidMethod);
        }
        if !target.starts_with('/') {
            return Err(RequestMetaError::InvalidTarget);
        }
        let (path, query) = match target.split_once('?') {
            Some((path, query)) => (path.to_string(), Some(query.to_string())),
            None => (target.to_string(), None),
        };
        Ok(Self {
            listener_id: None,
            host: normalise_request_host(host),
            method: method.to_string(),
            path,
            query,
            headers: Vec::new(),
        })
    }

    /// Restricts selection to routes attached to this listener.
    pub fn with_listener(mut self, listener_id: impl Into<String>) -> Self {
        self.listener_id = Some(listener_id.into());
        self
    }

    /// Adds one header value. Repeated names are kept as separate values.
    pub fn with_header(mut self, name: &str, value: &str) -> Self {
        self.headers
            .push((name.to_ascii_lowercase(), value.to_string()));
        self
    }

    pub fn listener_id(&self) -> Option<&str> {
        self.listener_id.as_deref()
    }
    pub fn host(&self) -> &str {
        &self.host
    }
    pub fn method(&self) -> &str {
        &self.method
    }
    pub fn path(&self) -> &str {
        &self.path
    }
    pub fn query(&self) -> Option<&str> {
        self.query.as_deref()
    }
    pub fn headers(&self) -> &[(String, String)] {
        &self.headers
    }
}

/// Lowercases, strips a trailing dot and removes any port.
fn normalise_request_host(raw: &str) -> String {
    let host = raw.trim().to_ascii_lowercase();
    let host = if host.starts_with('[') {
        match host.find(']') {
            Some(end) => host[..=end].to_string(),
            None => host,
        }
    } else {
        match host.rsplit_once(':') {
            Some((name, port)) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => {
                name.to_string()
            }
            _ => host,
        }
    };
    host.strip_suffix('.').map(str::to_string).unwrap_or(host)
}
```

- [ ] **Step 4: Write route selection**

`crates/gateway-config/src/route.rs`:

```rust
use crate::compile::{CompiledConfig, CompiledMatch, CompiledRoute, PathRule};
use crate::request::RequestMeta;

/// Selects the route for a request. Pure: no I/O, no policy evaluation.
///
/// Candidates are tried in the precedence order computed by
/// `compile_config`; the first route whose listener, hostname and one match
/// rule all accept the request wins.
pub fn select_route<'a>(
    config: &'a CompiledConfig,
    request: &RequestMeta,
) -> Option<&'a CompiledRoute> {
    config.order.iter().find_map(|&(r, m)| {
        let route = &config.routes[r];
        let listener_ok = request
            .listener_id()
            .is_none_or(|id| id == route.listener_id);
        let host_ok = route.hostnames.iter().any(|h| h == request.host());
        (listener_ok && host_ok && matches(&route.matches[m], request)).then_some(route)
    })
}

fn matches(rule: &CompiledMatch, request: &RequestMeta) -> bool {
    path_matches(&rule.path, request.path())
        && rule.methods.iter().any(|m| m.as_str() == request.method())
        && rule.headers.iter().all(|(name, value)| {
            request
                .headers()
                .iter()
                .any(|(n, v)| n == name && v == value)
        })
        && rule.query.iter().all(|(name, value)| {
            request.query().is_some_and(|query| {
                query.split('&').any(|pair| {
                    let (n, v) = pair.split_once('=').unwrap_or((pair, ""));
                    n == name && v == value
                })
            })
        })
}

fn path_matches(rule: &PathRule, path: &str) -> bool {
    match rule {
        PathRule::Exact(exact) => path == exact,
        PathRule::Prefix(prefix) if prefix == "/" => true,
        PathRule::Prefix(prefix) => {
            path == prefix
                || (path.starts_with(prefix.as_str()) && path.as_bytes()[prefix.len()] == b'/')
        }
    }
}
```

- [ ] **Step 5: Export them (replace the whole file)**

`crates/gateway-config/src/lib.rs`:

```rust
//! Native configuration for ZAAF Gracia: strict parsing, semantic
//! compilation and pure route selection. No network, filesystem or proxy
//! dependencies live in this crate.

mod compile;
mod duplicate;
mod error;
mod model;
mod parse;
mod request;
mod route;
mod structure;

pub use compile::{
    CompileContext, CompiledBackend, CompiledBackendRef, CompiledConfig, CompiledEndpoint,
    CompiledListener, CompiledMatch, CompiledRoute, PathRule, compile_config,
};
pub use error::{ConfigError, Problem, codes};
pub use model::*;
pub use parse::parse_config;
pub use request::{RequestMeta, RequestMetaError};
pub use route::select_route;
```

- [ ] **Step 6: Run the tests to verify they pass**

Run: `cargo test -p gateway-config`
Expected: `tests/routing.rs` `12 passed` (including `path_prefix_obeys_segment_boundary`, `exact_beats_prefix_then_longer_path_wins`, `more_predicates_win_then_configuration_order`); all earlier tests still pass.

- [ ] **Step 7: Lint**

Run: `cargo fmt --all -- --check && cargo clippy -p gateway-config --all-targets --locked -- -D warnings`
Expected: clean.

- [ ] **Step 8: Commit**

```bash
git add crates/gateway-config
git commit -m "feat(config): pure route selection

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 5: `gatewayd check` and `gatewayd explain`

**Files:**
- Modify: `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/main.rs`
- Create: `apps/gatewayd/src/{cli,exit,output,config_file,check,explain}.rs`
- Test: `apps/gatewayd/tests/config_cli.rs`

**Interfaces:**
- Consumes: `parse_config`, `compile_config`, `CompileContext::standalone`, `select_route`, `RequestMeta`, `Problem` from Tasks 2–4.
- Produces (used by Task 7):
  - `cli::Output::{Text, Json}` (`--output text|json`, default text).
  - `exit::{OK = 0, CONFIG = 1, USAGE = 2, IO = 3}` (`u8`).
  - `config_file::load(path: &Path) -> Result<CompiledConfig, LoadError>` with `LoadError { exit_code: u8, problems: Vec<Problem> }`; codes `IO_ERROR` (exit 3) and `CONFIG_TOO_LARGE` (exit 1, > 4 MiB).
  - `output::problems(output: Output, problems: &[Problem])`: JSON `{"valid": false, "errors": [...]}` on stdout, or `error[CODE] /pointer: message` lines on stderr (`(document)` for the empty pointer); `output::json(&Value)`.
- CLI contract:
  - `check --config FILE [--output json]` → JSON `{"valid": true, "validation_scope": "static", "name", "counts": {listeners, routes, backends, policies, plugins}}`.
  - `explain --config FILE --host H --method M --path P [--header 'N: V']... [--listener ID] [--output json]` → `{"matched", "evaluation_scope": "static-routing-only", "listener_id", "route_id", "action": {"type": "forward", "backend_refs": [...]}, "policy_ids", "plugin_ids"}`, or `matched: false` with nulls. A bad method/target, malformed `--header` or unknown `--listener` exits 2 (`INVALID_REQUEST` / `UNKNOWN_LISTENER`). No match is exit 0.

- [ ] **Step 1: Write the failing CLI tests**

`apps/gatewayd/tests/config_cli.rs`:

```rust
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{Value, json};

fn gatewayd(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .output()
        .unwrap()
}

fn example(name: &str) -> String {
    format!(
        "{}/../../examples/standalone/{name}",
        env!("CARGO_MANIFEST_DIR")
    )
}

fn stdout_json(out: &Output) -> Value {
    serde_json::from_slice(&out.stdout).unwrap_or_else(|e| {
        panic!(
            "stdout is not JSON ({e}): {}",
            String::from_utf8_lossy(&out.stdout)
        )
    })
}

/// Writes `contents` to a fresh file under Cargo's per-test temp directory.
fn temp_file(name: &str, contents: &[u8]) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("config_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    std::fs::write(&path, contents).unwrap();
    path
}

#[test]
fn check_accepts_example_as_json() {
    let out = gatewayd(&[
        "check",
        "--config",
        &example("gateway.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "valid": true,
            "validation_scope": "static",
            "name": "standalone-demo",
            "counts": { "listeners": 1, "routes": 1, "backends": 1, "policies": 1, "plugins": 0 }
        })
    );
}

#[test]
fn check_text_output_summarises() {
    let out = gatewayd(&["check", "--config", &example("gateway-lua.json")]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert!(
        stdout.starts_with("configuration `standalone-lua-demo` is valid (static check)"),
        "{stdout}"
    );
}

#[test]
fn check_reports_pointer_and_exits_one() {
    let path = temp_file("unknown-field.json", br#"{"apiVersion":"gateway.example.org/v1alpha1","kind":"GatewayConfig","metadata":{"name":"x"},"extra":1}"#);
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout_json(&out),
        json!({ "valid": false, "errors": [
            { "code": "UNKNOWN_FIELD", "pointer": "/extra", "message": "unknown field `extra`" }
        ]})
    );
}

#[test]
fn check_text_errors_go_to_stderr() {
    let path = temp_file("bad-json.json", b"{");
    let out = gatewayd(&["check", "--config", path.to_str().unwrap()]);
    assert_eq!(out.status.code(), Some(1));
    let stderr = String::from_utf8(out.stderr).unwrap();
    assert!(
        stderr.starts_with("error[INVALID_JSON] (document): invalid JSON"),
        "{stderr}"
    );
}

#[test]
fn check_missing_file_exits_three() {
    let out = gatewayd(&[
        "check",
        "--config",
        "/definitely/not/here.json",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert_eq!(stdout_json(&out)["errors"][0]["code"], "IO_ERROR");
}

#[test]
fn check_rejects_oversized_file() {
    let path = temp_file("huge.json", &vec![b' '; 4 * 1024 * 1024 + 1]);
    let out = gatewayd(&[
        "check",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(stdout_json(&out)["errors"][0]["code"], "CONFIG_TOO_LARGE");
}

#[test]
fn check_without_config_flag_exits_two() {
    assert_eq!(gatewayd(&["check"]).status.code(), Some(2));
}

#[test]
fn explain_selects_echo_route_for_api_orders() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway.json"),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/api/orders",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "matched": true,
            "evaluation_scope": "static-routing-only",
            "listener_id": "http",
            "route_id": "echo-route",
            "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
            "policy_ids": ["ip-limit"],
            "plugin_ids": []
        })
    );
}

#[test]
fn explain_reports_no_match_for_apix() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway.json"),
        "--host",
        "api.localhost",
        "--method",
        "GET",
        "--path",
        "/apix",
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(0));
    assert_eq!(
        stdout_json(&out),
        json!({
            "matched": false,
            "evaluation_scope": "static-routing-only",
            "listener_id": null,
            "route_id": null,
            "action": null
        })
    );
}

#[test]
fn explain_text_states_scope() {
    let out = gatewayd(&[
        "explain",
        "--config",
        &example("gateway.json"),
        "--host",
        "api.localhost:8080",
        "--method",
        "POST",
        "--path",
        "/api",
    ]);
    assert_eq!(out.status.code(), Some(0));
    let stdout = String::from_utf8(out.stdout).unwrap();
    assert_eq!(
        stdout,
        "route `echo-route` on listener `http` -> forward to echo (weight 1)\n\
         static routing only: policies and plugins were not evaluated\n"
    );
}

#[test]
fn explain_rejects_bad_request_description() {
    let config = example("gateway.json");
    for extra in [
        vec!["--method", "GET", "--path", "api"],
        vec!["--method", "GET", "--path", "/api", "--header", "no-colon"],
        vec!["--method", "GET", "--path", "/api", "--listener", "nope"],
    ] {
        let mut args = vec![
            "explain",
            "--config",
            &config,
            "--host",
            "api.localhost",
            "--output",
            "json",
        ];
        args.extend(extra);
        let out = gatewayd(&args);
        assert_eq!(out.status.code(), Some(2), "{args:?}");
    }
}

#[test]
fn explain_on_invalid_config_exits_one() {
    let path = temp_file("explain-bad.json", b"[]");
    let out = gatewayd(&[
        "explain",
        "--config",
        path.to_str().unwrap(),
        "--host",
        "h",
        "--method",
        "GET",
        "--path",
        "/",
    ]);
    assert_eq!(out.status.code(), Some(1));
}
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `cargo test -p gatewayd --test config_cli`
Expected: compile error `unresolved import serde_json` (the dependency and the `check`/`explain` subcommands arrive in the next steps).

- [ ] **Step 3: Add dependencies (replace the whole file)**

`apps/gatewayd/Cargo.toml`:

```toml
[package]
name = "gatewayd"
description = "ZAAF Gracia API Gateway data plane"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
clap.workspace = true
gateway-config.workspace = true
serde_json.workspace = true
```

- [ ] **Step 4: Define the command line**

`apps/gatewayd/src/cli.rs`:

```rust
use std::path::PathBuf;

use clap::{Args, Parser, Subcommand, ValueEnum};

/// ZAAF Gracia API Gateway data plane.
#[derive(Parser)]
#[command(name = "gatewayd", version, about)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand)]
pub enum Command {
    /// Validate a configuration file without opening any socket.
    Check(CheckArgs),
    /// Show which route a request would select, without contacting upstreams.
    Explain(ExplainArgs),
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Output {
    #[default]
    Text,
    Json,
}

#[derive(Args)]
pub struct CheckArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}

#[derive(Args)]
pub struct ExplainArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
    /// Request host; a port is ignored.
    #[arg(long)]
    pub host: String,
    /// Request method, for example GET.
    #[arg(long)]
    pub method: String,
    /// Origin-form request target, for example /api/orders?id=7.
    #[arg(long)]
    pub path: String,
    /// Request header as `Name: Value`; repeat for more headers.
    #[arg(long = "header")]
    pub headers: Vec<String>,
    /// Only consider routes attached to this listener ID.
    #[arg(long)]
    pub listener: Option<String>,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}
```

- [ ] **Step 5: Define exit codes**

`apps/gatewayd/src/exit.rs`:

```rust
//! Process exit codes. These are part of the CLI contract.

/// Success.
pub const OK: u8 = 0;
/// The configuration is invalid or uses an unavailable capability.
pub const CONFIG: u8 = 1;
/// Invalid command-line arguments or request description.
pub const USAGE: u8 = 2;
/// I/O, permission or runtime failure.
pub const IO: u8 = 3;
```

- [ ] **Step 6: Write output helpers**

`apps/gatewayd/src/output.rs`:

```rust
use gateway_config::Problem;
use serde_json::{Value, json};

use crate::cli::Output;

/// Prints a JSON document on stdout.
pub fn json(value: &Value) {
    println!(
        "{}",
        serde_json::to_string_pretty(value).expect("JSON values always serialise")
    );
}

/// Reports problems: as `{"valid": false, "errors": [...]}` on stdout for
/// JSON output, or one line per problem on stderr for text output.
pub fn problems(output: Output, problems: &[Problem]) {
    match output {
        Output::Json => json(&json!({ "valid": false, "errors": problems })),
        Output::Text => {
            for p in problems {
                let at = if p.pointer.is_empty() {
                    "(document)"
                } else {
                    p.pointer.as_str()
                };
                eprintln!("error[{}] {at}: {}", p.code, p.message);
            }
        }
    }
}
```

- [ ] **Step 7: Write bounded config loading**

`apps/gatewayd/src/config_file.rs`:

```rust
use std::fs::File;
use std::io::Read;
use std::path::Path;

use gateway_config::{
    CompileContext, CompiledConfig, ConfigError, Problem, compile_config, parse_config,
};

use crate::exit;

/// Largest configuration file the CLI reads.
pub const MAX_CONFIG_BYTES: u64 = 4 * 1024 * 1024;

pub const IO_ERROR: &str = "IO_ERROR";
pub const CONFIG_TOO_LARGE: &str = "CONFIG_TOO_LARGE";

/// A configuration that could not be loaded, with the exit code to use.
pub struct LoadError {
    pub exit_code: u8,
    pub problems: Vec<Problem>,
}

impl From<ConfigError> for LoadError {
    fn from(error: ConfigError) -> Self {
        Self {
            exit_code: exit::CONFIG,
            problems: error.problems,
        }
    }
}

/// Reads, parses and compiles a configuration file.
pub fn load(path: &Path) -> Result<CompiledConfig, LoadError> {
    let bytes = read_bounded(path)?;
    let native = parse_config(&bytes)?;
    Ok(compile_config(native, &CompileContext::standalone())?)
}

fn read_bounded(path: &Path) -> Result<Vec<u8>, LoadError> {
    let io_error = |error: std::io::Error| LoadError {
        exit_code: exit::IO,
        problems: vec![Problem::new(
            IO_ERROR,
            "",
            format!("cannot read configuration file: {}", error.kind()),
        )],
    };
    let file = File::open(path).map_err(io_error)?;
    let mut bytes = Vec::new();
    file.take(MAX_CONFIG_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(io_error)?;
    if bytes.len() as u64 > MAX_CONFIG_BYTES {
        return Err(LoadError {
            exit_code: exit::CONFIG,
            problems: vec![Problem::new(
                CONFIG_TOO_LARGE,
                "",
                format!("configuration file is larger than {MAX_CONFIG_BYTES} bytes"),
            )],
        });
    }
    Ok(bytes)
}
```

- [ ] **Step 8: Write `check`**

`apps/gatewayd/src/check.rs`:

```rust
use serde_json::json;

use crate::cli::{CheckArgs, Output};
use crate::{config_file, exit, output};

pub fn run(args: &CheckArgs) -> u8 {
    let config = match config_file::load(&args.config) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let spec = &config.native.spec;
    match args.output {
        Output::Json => output::json(&json!({
            "valid": true,
            "validation_scope": "static",
            "name": config.name,
            "counts": {
                "listeners": spec.listeners.len(),
                "routes": spec.routes.len(),
                "backends": spec.backends.len(),
                "policies": spec.policies.len(),
                "plugins": spec.plugins.len(),
            }
        })),
        Output::Text => println!(
            "configuration `{}` is valid (static check): {} listener(s), {} route(s), {} backend(s), {} policy(ies), {} plugin(s)",
            config.name,
            spec.listeners.len(),
            spec.routes.len(),
            spec.backends.len(),
            spec.policies.len(),
            spec.plugins.len(),
        ),
    }
    exit::OK
}
```

- [ ] **Step 9: Write `explain`**

`apps/gatewayd/src/explain.rs`:

```rust
use gateway_config::{Problem, RequestMeta, select_route};
use serde_json::{Value, json};

use crate::cli::{ExplainArgs, Output};
use crate::{config_file, exit, output};

pub const INVALID_REQUEST: &str = "INVALID_REQUEST";
pub const UNKNOWN_LISTENER: &str = "UNKNOWN_LISTENER";

pub fn run(args: &ExplainArgs) -> u8 {
    let config = match config_file::load(&args.config) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let request = match build_request(args) {
        Ok(request) => request,
        Err(problem) => {
            output::problems(args.output, &[problem]);
            return exit::USAGE;
        }
    };
    if let Some(listener) = &args.listener
        && !config.listeners.iter().any(|l| &l.id == listener)
    {
        let problem = Problem::new(UNKNOWN_LISTENER, "", "no listener has this ID");
        output::problems(args.output, &[problem]);
        return exit::USAGE;
    }

    let route = select_route(&config, &request);
    match args.output {
        Output::Json => output::json(&match route {
            Some(route) => json!({
                "matched": true,
                "evaluation_scope": "static-routing-only",
                "listener_id": route.listener_id,
                "route_id": route.id,
                "action": {
                    "type": "forward",
                    "backend_refs": route.backend_refs.iter().map(|b| json!({
                        "backend_id": b.backend_id,
                        "weight": b.weight,
                    })).collect::<Vec<Value>>(),
                },
                "policy_ids": route.policy_ids,
                "plugin_ids": route.plugin_ids,
            }),
            None => json!({
                "matched": false,
                "evaluation_scope": "static-routing-only",
                "listener_id": Value::Null,
                "route_id": Value::Null,
                "action": Value::Null,
            }),
        }),
        Output::Text => match route {
            Some(route) => {
                let targets: Vec<String> = route
                    .backend_refs
                    .iter()
                    .map(|b| format!("{} (weight {})", b.backend_id, b.weight))
                    .collect();
                println!(
                    "route `{}` on listener `{}` -> forward to {}",
                    route.id,
                    route.listener_id,
                    targets.join(", ")
                );
                println!("static routing only: policies and plugins were not evaluated");
            }
            None => println!(
                "no route matches {} {} {}",
                args.method, args.host, args.path
            ),
        },
    }
    exit::OK
}

fn build_request(args: &ExplainArgs) -> Result<RequestMeta, Problem> {
    let mut request = RequestMeta::new(&args.host, &args.method, &args.path)
        .map_err(|e| Problem::new(INVALID_REQUEST, "", e.to_string()))?;
    for header in &args.headers {
        let (name, value) = header.split_once(':').ok_or_else(|| {
            Problem::new(INVALID_REQUEST, "", "--header must look like `Name: Value`")
        })?;
        request = request.with_header(name.trim(), value.trim());
    }
    if let Some(listener) = &args.listener {
        request = request.with_listener(listener.clone());
    }
    Ok(request)
}
```

- [ ] **Step 10: Wire commands into `main` (replace the whole file)**

`apps/gatewayd/src/main.rs`:

```rust
mod check;
mod cli;
mod config_file;
mod exit;
mod explain;
mod output;

use std::process::ExitCode;

use clap::Parser;

use crate::cli::{Cli, Command};

fn main() -> ExitCode {
    let cli = Cli::parse();
    let code = match cli.command {
        Command::Check(args) => check::run(&args),
        Command::Explain(args) => explain::run(&args),
    };
    ExitCode::from(code)
}
```

- [ ] **Step 11: Run the tests to verify they pass**

Run: `cargo test -p gatewayd`
Expected: `tests/cli.rs` `3 passed`, `tests/config_cli.rs` `12 passed`.

- [ ] **Step 12: Try it by hand**

Run: `cargo run -q -p gatewayd -- explain --config examples/standalone/gateway.json --host api.localhost --method GET --path /apix`
Expected stdout: `no route matches GET api.localhost /apix`

- [ ] **Step 13: Lint**

Run: `cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings`
Expected: clean.

- [ ] **Step 14: Commit**

```bash
git add Cargo.lock apps/gatewayd
git commit -m "feat(cli): add check and explain commands

Exit codes 0/1/2/3, JSON or text output, 4 MiB config cap. explain
reports static route selection only.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 6: `gateway-runtime` snapshots, weighted round-robin and capability gate

**Files:**
- Modify: `Cargo.toml` (add member `crates/gateway-runtime`)
- Create: `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/{lib,weighted,snapshot,capability}.rs`, `examples/standalone/gateway-minimal.json`
- Test: `crates/gateway-runtime/tests/runtime.rs` (plus unit tests in `weighted.rs`)

**Interfaces:**
- Consumes: `CompiledConfig`, `CompiledRoute`, `CompiledBackend`, `ListenerProtocol`, `Problem` from `gateway-config`.
- Produces (used by Task 7):
  - `WeightedCursor::new(impl IntoIterator<Item = u64>)`, `next_index(&self) -> usize` (lock-free; item `i` chosen exactly `weight[i]` times per `sum(weights)` calls).
  - `Snapshot::prepare(config: CompiledConfig, generation: u64) -> Result<Snapshot, Problem>` (resolves every endpoint once; failure code `ENDPOINT_UNRESOLVED` with the endpoint's pointer), `generation() -> u64`, `config() -> &CompiledConfig`, `pick(&self, route: &CompiledRoute) -> Upstream<'_>` where `Upstream { backend: &CompiledBackend, address: SocketAddr }`.
  - `SnapshotStore::new(Snapshot)`, `load(&self) -> Arc<Snapshot>`, `publish(&self, Snapshot) -> Result<(), StaleGeneration { active: u64, offered: u64 }>` (generations only move forward; publishers serialised).
  - `unavailable_capabilities(&CompiledConfig) -> Vec<Problem>` (code `CAPABILITY_UNAVAILABLE`), `startup_warnings(&CompiledConfig) -> Vec<Problem>` (code `NOT_ENFORCED`).

- [ ] **Step 1: Add the crate to the workspace (replace the whole file)**

`Cargo.toml`:

```toml
[workspace]
members = [
    "apps/gatewayd",
    "crates/gateway-config",
    "crates/gateway-runtime",
]
resolver = "3"

[workspace.package]
version = "0.1.0"
edition = "2024"
rust-version = "1.99.1"
license = "GPL-3.0-only"
publish = false

[workspace.dependencies]
arc-swap = "1.9"
async-trait = "0.1"
bytes = "1"
clap = { version = "4.6", features = ["derive"] }
gateway-config = { path = "crates/gateway-config" }
gateway-runtime = { path = "crates/gateway-runtime" }
pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }
serde = { version = "1", features = ["derive"] }
serde_json = "1"
serde_path_to_error = "0.1"
```

- [ ] **Step 2: Create the crate manifest**

`crates/gateway-runtime/Cargo.toml`:

```toml
[package]
name = "gateway-runtime"
description = "Pingora adapter, snapshots and request path for ZAAF Gracia"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
arc-swap.workspace = true
gateway-config.workspace = true

[dev-dependencies]
serde_json.workspace = true
```

- [ ] **Step 3: Create an empty library**

`crates/gateway-runtime/src/lib.rs`:

```rust
//! Runtime side of the ZAAF Gracia data plane.
```

- [ ] **Step 4: Add the servable example**

`examples/standalone/gateway-minimal.json`:

```json
{
  "apiVersion": "gateway.example.org/v1alpha1",
  "kind": "GatewayConfig",
  "metadata": {
    "name": "standalone-minimal"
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
          }
        ],
        "tls": {
          "enabled": false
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

- [ ] **Step 5: Write the failing runtime tests**

`crates/gateway-runtime/tests/runtime.rs`:

```rust
use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{
    CAPABILITY_UNAVAILABLE, ENDPOINT_UNRESOLVED, NOT_ENFORCED, Snapshot, SnapshotStore,
    StaleGeneration, startup_warnings, unavailable_capabilities,
};
use serde_json::{Value, json};

fn example(name: &str) -> Value {
    let path = format!(
        "{}/../../examples/standalone/{name}",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

fn pointers(problems: &[gateway_config::Problem]) -> Vec<&str> {
    problems.iter().map(|p| p.pointer.as_str()).collect()
}

#[test]
fn minimal_example_is_servable() {
    assert!(unavailable_capabilities(&compile(&example("gateway-minimal.json"))).is_empty());
}

#[test]
fn policies_and_plugins_on_routes_are_refused() {
    let lua = unavailable_capabilities(&compile(&example("gateway-lua.json")));
    assert!(lua.iter().all(|p| p.code == CAPABILITY_UNAVAILABLE));
    assert_eq!(
        pointers(&lua),
        ["/spec/routes/0/policy_ids", "/spec/routes/0/plugin_ids"]
    );
}

#[test]
fn tls_is_refused_until_v3() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["listeners"][0]["protocol"] = json!("HTTPS");
    doc["spec"]["listeners"][0]["tls"] =
        json!({ "certificate_file": "c.pem", "private_key_file": "k.pem" });
    doc["spec"]["backends"][0]["tls"] = json!({ "enabled": true, "server_name": "echo.internal" });
    let problems = unavailable_capabilities(&compile(&doc));
    assert_eq!(
        pointers(&problems),
        ["/spec/listeners/0/protocol", "/spec/backends/0/tls/enabled"]
    );
}

#[test]
fn http2_backends_are_servable() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["protocol"] = json!("HTTP2");
    assert!(unavailable_capabilities(&compile(&doc)).is_empty());
}

#[test]
fn warnings_name_every_unapplied_setting() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["timeouts"]["total_ms"] = json!(30000);
    doc["spec"]["routes"][0]["total_timeout_ms"] = json!(1000);
    doc["spec"]["policies"] = json!([{
        "id": "unused", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 1, "key": "client_ip"
    }]);
    let warnings = startup_warnings(&compile(&doc));
    assert!(warnings.iter().all(|w| w.code == NOT_ENFORCED));
    assert_eq!(
        pointers(&warnings),
        [
            "/spec/admin/socket_path",
            "/spec/telemetry/metrics_address",
            "/spec/telemetry/log_level",
            "/spec/timeouts/total_ms",
            "/spec/routes/0/total_timeout_ms",
            "/spec/policies/0",
        ]
    );
}

#[test]
fn snapshot_picks_endpoints_round_robin_by_weight() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["endpoints"] = json!([
        { "address": "127.0.0.1:9001", "weight": 1 },
        { "address": "127.0.0.1:9002", "weight": 1 }
    ]);
    let snapshot = Snapshot::prepare(compile(&doc), 1).unwrap();
    let route = &snapshot.config().routes[0];
    let ports: Vec<u16> = (0..4)
        .map(|_| snapshot.pick(route).address.port())
        .collect();
    assert_eq!(ports, [9001, 9002, 9001, 9002]);
    assert_eq!(snapshot.pick(route).backend.id, "echo");
}

#[test]
fn snapshot_splits_between_backends_by_route_weight() {
    let mut doc = example("gateway-minimal.json");
    let mut second = doc["spec"]["backends"][0].clone();
    second["id"] = json!("other");
    second["endpoints"][0]["address"] = json!("127.0.0.1:9100");
    doc["spec"]["backends"].as_array_mut().unwrap().push(second);
    doc["spec"]["routes"][0]["action"]["backend_refs"] = json!([
        { "backend_id": "echo", "weight": 3 },
        { "backend_id": "other", "weight": 1 }
    ]);
    let snapshot = Snapshot::prepare(compile(&doc), 1).unwrap();
    let route = &snapshot.config().routes[0];
    let ids: Vec<&str> = (0..4)
        .map(|_| snapshot.pick(route).backend.id.as_str())
        .collect();
    assert_eq!(ids, ["echo", "echo", "echo", "other"]);
}

#[test]
fn unresolvable_endpoint_fails_prepare() {
    let mut doc = example("gateway-minimal.json");
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("does-not-exist.invalid:80");
    let problem = Snapshot::prepare(compile(&doc), 1).unwrap_err();
    assert_eq!(problem.code, ENDPOINT_UNRESOLVED);
    assert_eq!(problem.pointer, "/spec/backends/0/endpoints/0/address");
}

#[test]
fn store_only_moves_generations_forward() {
    let config = compile(&example("gateway-minimal.json"));
    let store = SnapshotStore::new(Snapshot::prepare(config.clone(), 1).unwrap());
    let pinned = store.load();
    store
        .publish(Snapshot::prepare(config.clone(), 2).unwrap())
        .unwrap();
    assert_eq!(store.load().generation(), 2);
    assert_eq!(pinned.generation(), 1, "a pinned snapshot is never mutated");
    assert_eq!(
        store
            .publish(Snapshot::prepare(config, 2).unwrap())
            .unwrap_err(),
        StaleGeneration {
            active: 2,
            offered: 2
        }
    );
}
```

- [ ] **Step 6: Run the tests to verify they fail**

Run: `cargo test -p gateway-runtime`
Expected: compile errors `unresolved imports gateway_runtime::CAPABILITY_UNAVAILABLE, ... gateway_runtime::unavailable_capabilities`.

- [ ] **Step 7: Write the weighted cursor (with unit tests)**

`crates/gateway-runtime/src/weighted.rs`:

```rust
use std::sync::atomic::{AtomicU64, Ordering};

/// Lock-free weighted round-robin over a fixed list of weights.
///
/// Request `n` goes to the item whose cumulative weight range contains
/// `n mod total`, so over any window of `total` requests each item is chosen
/// exactly `weight` times.
#[derive(Debug)]
pub struct WeightedCursor {
    cumulative: Vec<u64>,
    next: AtomicU64,
}

impl WeightedCursor {
    /// `weights` must be non-empty and every weight at least 1; compiled
    /// configurations guarantee both.
    pub fn new(weights: impl IntoIterator<Item = u64>) -> Self {
        let mut total = 0;
        let cumulative = weights
            .into_iter()
            .map(|w| {
                total += w.max(1);
                total
            })
            .collect::<Vec<_>>();
        assert!(
            !cumulative.is_empty(),
            "weighted cursor needs at least one item"
        );
        Self {
            cumulative,
            next: AtomicU64::new(0),
        }
    }

    pub fn next_index(&self) -> usize {
        let total = *self.cumulative.last().expect("non-empty");
        let n = self.next.fetch_add(1, Ordering::Relaxed) % total;
        self.cumulative.partition_point(|&c| c <= n)
    }
}

#[cfg(test)]
mod tests {
    use super::WeightedCursor;

    fn take(cursor: &WeightedCursor, n: usize) -> Vec<usize> {
        (0..n).map(|_| cursor.next_index()).collect()
    }

    #[test]
    fn equal_weights_alternate() {
        assert_eq!(take(&WeightedCursor::new([1, 1]), 4), [0, 1, 0, 1]);
    }

    #[test]
    fn weights_set_the_share() {
        assert_eq!(
            take(&WeightedCursor::new([3, 1]), 8),
            [0, 0, 0, 1, 0, 0, 0, 1]
        );
    }

    #[test]
    fn single_item_always_wins() {
        assert_eq!(take(&WeightedCursor::new([5]), 3), [0, 0, 0]);
    }
}
```

- [ ] **Step 8: Write snapshots and the store**

`crates/gateway-runtime/src/snapshot.rs`:

```rust
use std::collections::HashMap;
use std::net::{SocketAddr, ToSocketAddrs};
use std::sync::{Arc, Mutex};

use arc_swap::ArcSwap;
use gateway_config::{CompiledBackend, CompiledConfig, CompiledRoute, Problem};

use crate::weighted::WeightedCursor;

pub const ENDPOINT_UNRESOLVED: &str = "ENDPOINT_UNRESOLVED";

/// One immutable, prepared configuration generation. A request holds an
/// `Arc<Snapshot>` from start to finish, so route, backend and endpoint
/// choices always come from the same generation.
#[derive(Debug)]
pub struct Snapshot {
    generation: u64,
    config: CompiledConfig,
    route_cursors: HashMap<String, WeightedCursor>,
    backend_cursors: Vec<WeightedCursor>,
    /// Resolved socket address per backend endpoint.
    addresses: Vec<Vec<SocketAddr>>,
}

/// The upstream chosen for one request.
#[derive(Debug, Clone, Copy)]
pub struct Upstream<'a> {
    pub backend: &'a CompiledBackend,
    pub address: SocketAddr,
}

impl Snapshot {
    /// Resolves every endpoint once, before traffic, so the request path
    /// never performs DNS lookups. Blocking: call at startup only.
    pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
        let mut addresses = Vec::new();
        for (i, backend) in config.backends.iter().enumerate() {
            let mut resolved = Vec::new();
            for (j, endpoint) in backend.endpoints.iter().enumerate() {
                let address = (endpoint.host.as_str(), endpoint.port)
                    .to_socket_addrs()
                    .ok()
                    .and_then(|mut addrs| addrs.next())
                    .ok_or_else(|| {
                        Problem::new(
                            ENDPOINT_UNRESOLVED,
                            format!("/spec/backends/{i}/endpoints/{j}/address"),
                            "endpoint host could not be resolved",
                        )
                    })?;
                resolved.push(address);
            }
            addresses.push(resolved);
        }
        let route_cursors = config
            .routes
            .iter()
            .map(|r| {
                (
                    r.id.clone(),
                    WeightedCursor::new(r.backend_refs.iter().map(|b| b.weight)),
                )
            })
            .collect();
        let backend_cursors = config
            .backends
            .iter()
            .map(|b| WeightedCursor::new(b.endpoints.iter().map(|e| e.weight)))
            .collect();
        Ok(Self {
            generation,
            config,
            route_cursors,
            backend_cursors,
            addresses,
        })
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn config(&self) -> &CompiledConfig {
        &self.config
    }

    /// Picks a backend by the route's weights, then an endpoint by the
    /// backend's weights. `route` must belong to this snapshot.
    pub fn pick(&self, route: &CompiledRoute) -> Upstream<'_> {
        let backend_ref = &route.backend_refs[self.route_cursors[&route.id].next_index()];
        let index = backend_ref.backend_index;
        let endpoint = self.backend_cursors[index].next_index();
        Upstream {
            backend: &self.config.backends[index],
            address: self.addresses[index][endpoint],
        }
    }
}

/// Holder of the active snapshot. Readers never block; publishing is
/// serialised and generations only move forward.
#[derive(Debug)]
pub struct SnapshotStore {
    current: ArcSwap<Snapshot>,
    publish: Mutex<()>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct StaleGeneration {
    pub active: u64,
    pub offered: u64,
}

impl SnapshotStore {
    pub fn new(initial: Snapshot) -> Self {
        Self {
            current: ArcSwap::from_pointee(initial),
            publish: Mutex::new(()),
        }
    }

    pub fn load(&self) -> Arc<Snapshot> {
        self.current.load_full()
    }

    /// Activates `next` if its generation is newer than the active one.
    pub fn publish(&self, next: Snapshot) -> Result<(), StaleGeneration> {
        let _guard = self.publish.lock().unwrap_or_else(|e| e.into_inner());
        let active = self.current.load().generation;
        if next.generation <= active {
            return Err(StaleGeneration {
                active,
                offered: next.generation,
            });
        }
        self.current.store(Arc::new(next));
        Ok(())
    }
}
```

- [ ] **Step 9: Write the capability gate**

`crates/gateway-runtime/src/capability.rs`:

```rust
//! What this build of `gatewayd serve` can actually enforce.
//!
//! A gateway must never look like it protects a route with a policy it does
//! not run, so `serve` refuses configurations that bind unavailable
//! capabilities, and warns about configured values it does not apply yet.

use gateway_config::{CompiledConfig, ListenerProtocol, Problem};

pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
pub const NOT_ENFORCED: &str = "NOT_ENFORCED";

/// Problems that make the configuration unservable by this build.
pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
    let mut problems = Vec::new();
    let mut add = |pointer: String, message: &str| {
        problems.push(Problem::new(CAPABILITY_UNAVAILABLE, pointer, message));
    };
    for (i, l) in config.listeners.iter().enumerate() {
        if l.protocol == ListenerProtocol::Https {
            add(
                format!("/spec/listeners/{i}/protocol"),
                "HTTPS listeners are not available in this build (planned for V3)",
            );
        }
    }
    for (i, b) in config.backends.iter().enumerate() {
        if b.tls_enabled {
            add(
                format!("/spec/backends/{i}/tls/enabled"),
                "upstream TLS is not available in this build (planned for V3)",
            );
        }
        // Plaintext upstream HTTP/2 (h2c) is supported: Pingora 0.9.1 speaks
        // h2c to a plaintext peer whose ALPN is H2. Proven by the E2E suite.
    }
    for (i, r) in config.routes.iter().enumerate() {
        if !r.policy_ids.is_empty() {
            add(
                format!("/spec/routes/{i}/policy_ids"),
                "JWT and rate-limit policies are not enforced by this build (planned for V4); remove them to serve",
            );
        }
        if !r.plugin_ids.is_empty() {
            add(
                format!("/spec/routes/{i}/plugin_ids"),
                "Lua plugins are not available in this build (planned for V5); remove them to serve",
            );
        }
    }
    problems
}

/// Configured values that are accepted but not applied yet.
pub fn startup_warnings(config: &CompiledConfig) -> Vec<Problem> {
    let spec = &config.native.spec;
    let mut warnings = vec![
        Problem::new(
            NOT_ENFORCED,
            "/spec/admin/socket_path",
            "the admin socket is not opened by this build (planned for V6)",
        ),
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

- [ ] **Step 10: Export the API (replace the whole file)**

`crates/gateway-runtime/src/lib.rs`:

```rust
//! Runtime side of the ZAAF Gracia data plane: immutable snapshots, the
//! capability gate for `serve`, and the Pingora request path.

mod capability;
mod snapshot;
mod weighted;

pub use capability::{
    CAPABILITY_UNAVAILABLE, NOT_ENFORCED, startup_warnings, unavailable_capabilities,
};
pub use snapshot::{ENDPOINT_UNRESOLVED, Snapshot, SnapshotStore, StaleGeneration, Upstream};
pub use weighted::WeightedCursor;
```

- [ ] **Step 11: Run the tests to verify they pass**

Run: `cargo test -p gateway-runtime`
Expected: unit tests `3 passed` (weighted), `tests/runtime.rs` `9 passed`. `unresolvable_endpoint_fails_prepare` uses the reserved `.invalid` TLD, so it never depends on real DNS answers.

- [ ] **Step 12: Lint**

Run: `cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings`
Expected: clean.

- [ ] **Step 13: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-runtime examples/standalone/gateway-minimal.json
git commit -m "feat(runtime): snapshots, weighted round-robin and capability gate

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 7: `gatewayd serve` — the Pingora request path

**Files:**
- Modify: `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/lib.rs`, `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/cli.rs`, `apps/gatewayd/src/main.rs`
- Create: `crates/gateway-runtime/src/{access_log,limits,proxy,server}.rs`, `apps/gatewayd/src/serve.rs`
- Test: `apps/gatewayd/tests/serve_cli.rs`, `tests/integration/{requirements.txt,upstreams.py,conftest.py,test_proxy.py}` (plus unit tests in `limits.rs`)

**Interfaces:**
- Consumes: `Snapshot`, `SnapshotStore`, `unavailable_capabilities`, `startup_warnings` (Task 6); `RequestMeta`, `select_route`, `BackendProtocol` (Tasks 2–4); `config_file::load`, `output`, `exit`, `Output` (Task 5).
- Produces:
  - `AccessLog::start(capacity: usize) -> AccessLog` (`Clone`), `record(&self, &serde_json::Value)`, `dropped() -> u64`.
  - `InFlight::new(max: u64) -> Arc<InFlight>`, `try_acquire(self: &Arc<Self>) -> Option<InFlightPermit>` (slot freed on drop), `current()`; `request_head_bytes(&RequestHeader) -> u64`.
  - `GatewayProxy::new(listener_id: String, store: Arc<SnapshotStore>, in_flight: Arc<InFlight>, log: AccessLog)` implementing `ProxyHttp<CTX = RequestCtx>`; `classify(&pingora::Error) -> (u16, &'static str)`.
  - `build_server(store: Arc<SnapshotStore>, log: AccessLog) -> pingora::server::Server`; constants `GRACE_PERIOD_SECONDS = 55`, `SHUTDOWN_TIMEOUT_SECONDS = 5`.
  - `gatewayd serve --config FILE [--output json]`; startup error code `LISTENER_UNAVAILABLE` (exit 3).

Request path (spec 3.5), in hook order:
1. `new_ctx`: pin `store.load()`, create a request ID (`8 hex process prefix + 12 hex counter`).
2. `request_filter`: take an `InFlight` permit or answer 503 `overloaded`; head larger than `limits.max_header_bytes` → 431 `header_too_large`; unparsable method/target → 400 `bad_request`; `select_route` (host from URI authority, else `Host`) or 404 `no_route`; body limit = min(global, route `max_body_bytes`); declared `content-length` over it → 413 `body_too_large`.
3. `request_body_filter`: count streamed bytes; over the limit → `HTTPStatus(413)` error, answered by `fail_to_proxy`.
4. `upstream_peer`: `Snapshot::pick`; plaintext `HttpPeer` with `connection_timeout = connect_ms`, `read_timeout = upstream_header_ms`, `idle_timeout = idle_ms`; `alpn = ALPN::H2` for `HTTP2` backends (h2c).
5. `upstream_request_filter` / `response_filter`: set `x-request-id` (the gateway's ID replaces any client value).
6. `fail_to_connect` / `error_while_proxy`: `set_retry(false)`.
7. `fail_to_proxy`: `classify` → upstream timeouts 504 `upstream_timeout`; refused/reset/closed 502 `upstream_unavailable`; malformed upstream HTTP 502 `upstream_invalid`; client gone → no response; otherwise 400/500. Writes the JSON error only if no response header was sent yet.
8. `logging`: one JSON line (`ts_ms, request_id, generation, listener_id, method, path` (no query), `route_id, backend_id, upstream, status, error, duration_ms`).

Every gateway-generated error sets `keepalive` off because the request body may be unread.

- [ ] **Step 1: Pin the E2E Python dependencies**

`tests/integration/requirements.txt`:

```text
pytest==9.2.0
httpx==0.29.0
h2==4.4.1
```

- [ ] **Step 2: Write the upstream fixtures (HTTP/1.1 echo, TCP reset, prior-knowledge h2c)**

`tests/integration/upstreams.py`:

```python
"""Local upstream fixtures for the gatewayd E2E suite.

Every server binds 127.0.0.1 on a free port and runs on daemon threads.
"""

from __future__ import annotations

import hashlib
import json
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import h2.config
import h2.connection
import h2.events


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _EchoHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, so connection reuse is observable

    def log_message(self, *args):  # keep test output quiet
        pass

    def _handle(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        if self.path.startswith("/api/slow"):
            time.sleep(1.5)
        status = 200
        if self.path.startswith("/api/status/"):
            status = int(self.path.rsplit("/", 1)[1])
        payload = json.dumps(
            {
                "upstream": self.server.name,
                "method": self.command,
                "path": self.path,
                "headers": [[k.lower(), v] for k, v in self.headers.items()],
                "body_len": len(body),
                "body_sha256": hashlib.sha256(body).hexdigest(),
                "client_port": self.client_address[1],
            }
        ).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("x-upstream", self.server.name)
        self.send_header("x-multi-resp", "one")
        self.send_header("x-multi-resp", "two")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _handle


class EchoServer:
    """HTTP/1.1 keep-alive server that echoes what it received as JSON."""

    def __init__(self, name: str):
        self.port = free_port()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", self.port), _EchoHandler)
        self.httpd.daemon_threads = True
        self.httpd.name = name
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class ResetServer:
    """Accepts a connection, reads the request, then resets it (TCP RST)."""

    def __init__(self):
        self.port = free_port()
        self.accepted = 0
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", self.port))
        self.sock.listen()
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.accepted += 1
            conn.recv(65536)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            conn.close()

    def close(self) -> None:
        self.sock.close()


class H2cServer:
    """Prior-knowledge HTTP/2 cleartext server answering every stream with JSON."""

    def __init__(self, name: str):
        self.name = name
        self.port = free_port()
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", self.port))
        self.sock.listen()
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        h2conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        h2conn.initiate_connection()
        conn.sendall(h2conn.data_to_send())
        requests: dict[int, dict] = {}
        with conn:
            while True:
                data = conn.recv(65536)
                if not data:
                    return
                for event in h2conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        requests[event.stream_id] = {
                            _text(k): _text(v) for k, v in event.headers
                        }
                    elif isinstance(event, h2.events.DataReceived):
                        h2conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        # Emitted once per request, including bodiless ones.
                        headers = requests.pop(event.stream_id, None)
                        if headers is not None:
                            self._respond(h2conn, event.stream_id, headers)
                conn.sendall(h2conn.data_to_send())

    def _respond(self, h2conn, stream_id: int, headers: dict) -> None:
        body = json.dumps({"upstream": self.name, "protocol": "h2", "path": headers.get(":path")}).encode()
        h2conn.send_headers(
            stream_id,
            [(":status", "200"), ("content-type", "application/json"), ("content-length", str(len(body)))],
        )
        h2conn.send_data(stream_id, body, end_stream=True)

    def close(self) -> None:
        self.sock.close()
```

- [ ] **Step 3: Write the gateway harness**

`tests/integration/conftest.py`:

```python
"""Fixtures that run the real `gatewayd serve` binary against local upstreams."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest

from upstreams import EchoServer, H2cServer, ResetServer, free_port

REPO = Path(__file__).resolve().parents[2]


def gatewayd_bin() -> Path:
    path = Path(os.environ.get("GATEWAYD_BIN", REPO / "target" / "release" / "gatewayd"))
    if not path.exists():
        pytest.fail(f"{path} not found; run `cargo build --release --locked -p gatewayd` first")
    return path


def make_config(
    port: int,
    backends: list[dict],
    *,
    http2: bool = False,
    limits: dict | None = None,
    timeouts: dict | None = None,
    route_backends: list[tuple[str, int]] | None = None,
) -> dict:
    """A servable config: one listener, one `/api` route on host api.localhost."""
    return {
        "apiVersion": "gateway.example.org/v1alpha1",
        "kind": "GatewayConfig",
        "metadata": {"name": "e2e"},
        "spec": {
            "listeners": [{"id": "http", "address": f"127.0.0.1:{port}", "protocol": "HTTP", "http2": http2}],
            "admin": {"socket_path": "/tmp/zaaf-e2e-admin.sock"},
            "telemetry": {"metrics_address": "127.0.0.1:9090", "log_level": "info"},
            "limits": {"max_in_flight": 64, "max_header_bytes": 32768, "max_body_bytes": 1048576, **(limits or {})},
            "timeouts": {"connect_ms": 500, "upstream_header_ms": 3000, "idle_ms": 60000, "total_ms": 0, **(timeouts or {})},
            "backends": backends,
            "routes": [
                {
                    "id": "api",
                    "listener_id": "http",
                    "hostnames": ["api.localhost"],
                    "matches": [{"path": {"type": "PathPrefix", "value": "/api"}, "methods": ["GET", "HEAD", "POST", "PUT"]}],
                    "action": {
                        "type": "forward",
                        "backend_refs": [
                            {"backend_id": b, "weight": w}
                            for b, w in (route_backends or [(backends[0]["id"], 1)])
                        ],
                    },
                    "policy_ids": [],
                    "plugin_ids": [],
                }
            ],
            "policies": [],
            "plugins": [],
        },
    }


def backend(backend_id: str, *addresses: str, protocol: str = "HTTP1") -> dict:
    return {
        "id": backend_id,
        "protocol": protocol,
        "load_balancing": "round_robin",
        "endpoints": [{"address": a, "weight": 1} for a in addresses],
        "tls": {"enabled": False},
    }


class Gateway:
    def __init__(self, config: dict, workdir: Path):
        self.port = int(config["spec"]["listeners"][0]["address"].rsplit(":", 1)[1])
        self.url = f"http://127.0.0.1:{self.port}"
        config_path = workdir / "gateway.json"
        config_path.write_text(json.dumps(config))
        self.log_path = workdir / "gatewayd.stderr"
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [str(gatewayd_bin()), "serve", "--config", str(config_path)],
            stdout=subprocess.DEVNULL,
            stderr=self._log,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"gatewayd exited early:\n{self.log_path.read_text()}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("gatewayd did not start listening within 10s")

    def access_log(self) -> list[dict]:
        time.sleep(0.2)  # the access log is written by a background thread
        lines = [json.loads(line) for line in self.log_path.read_text().splitlines() if line.startswith("{")]
        return [line for line in lines if "request_id" in line]

    def stop(self) -> None:
        # SIGINT is Pingora's fast shutdown; SIGTERM waits for the grace period.
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self._log.close()


@pytest.fixture
def start_gateway(tmp_path):
    started: list[Gateway] = []

    def start(config: dict) -> Gateway:
        gw = Gateway(config, tmp_path)
        started.append(gw)
        return gw

    yield start
    for gw in started:
        gw.stop()


@pytest.fixture
def echo():
    servers: list[EchoServer] = []

    def make(name: str = "echo-a") -> EchoServer:
        server = EchoServer(name)
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture
def reset_server():
    server = ResetServer()
    yield server
    server.close()


@pytest.fixture
def h2c_server():
    server = H2cServer("h2-a")
    yield server
    server.close()


@pytest.fixture
def port() -> int:
    return free_port()
```

- [ ] **Step 4: Write the failing E2E tests**

`tests/integration/test_proxy.py`:

```python
"""End-to-end behaviour of `gatewayd serve` (spec section 3.8)."""

from __future__ import annotations

import hashlib
import os
import threading

import httpx

from conftest import backend, make_config
from upstreams import free_port

HOST = {"host": "api.localhost"}


def client(**kwargs) -> httpx.Client:
    return httpx.Client(timeout=10, **kwargs)


def test_forwards_body_query_and_status(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    body = os.urandom(100_000)
    with client() as c:
        r = c.post(f"{gw.url}/api/items?a=1&b=two%20x", headers=HOST, content=body)
    assert r.status_code == 200
    seen = r.json()
    assert seen["method"] == "POST"
    assert seen["path"] == "/api/items?a=1&b=two%20x"
    assert seen["body_len"] == len(body)
    assert seen["body_sha256"] == hashlib.sha256(body).hexdigest()


def test_multi_value_headers_survive_both_directions(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=[("host", "api.localhost"), ("x-multi", "a"), ("x-multi", "b")])
    sent = [v for k, v in r.json()["headers"] if k == "x-multi"]
    assert sent == ["a", "b"] or sent == ["a, b"]
    assert r.headers.get_list("x-multi-resp") == ["one", "two"]


def test_request_id_is_sent_upstream_and_returned(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers={**HOST, "x-request-id": "client-chosen"})
    upstream_ids = [v for k, v in r.json()["headers"] if k == "x-request-id"]
    assert upstream_ids == [r.headers["x-request-id"]]
    assert r.headers["x-request-id"] != "client-chosen"


def test_upstream_statuses_pass_through(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        for status in (404, 500):
            r = c.get(f"{gw.url}/api/status/{status}", headers=HOST)
            assert r.status_code == status
            assert r.json()["upstream"] == "echo-a"


def test_unmatched_request_gets_no_route_404(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        for path, host in (("/apix", "api.localhost"), ("/api", "other.localhost")):
            r = c.get(f"{gw.url}{path}", headers={"host": host})
            assert r.status_code == 404
            assert r.headers["content-type"] == "application/json"
            assert r.json() == {"code": "no_route", "request_id": r.headers["x-request-id"]}


def test_head_error_has_no_body(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        r = c.head(f"{gw.url}/nothing", headers=HOST)
    assert r.status_code == 404
    assert r.content == b""


def test_refused_upstream_is_502(start_gateway, port):
    gw = start_gateway(make_config(port, [backend("dead", f"127.0.0.1:{free_port()}")]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] == "upstream_unavailable"


def test_reset_upstream_is_502_and_not_retried(start_gateway, reset_server, port):
    gw = start_gateway(make_config(port, [backend("reset", reset_server.address)]))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=HOST)
    assert r.status_code == 502
    assert r.json()["code"] in {"upstream_unavailable", "upstream_invalid"}
    assert reset_server.accepted == 1


def test_slow_upstream_is_504(start_gateway, echo, port):
    up = echo()
    config = make_config(port, [backend("echo", up.address)], timeouts={"upstream_header_ms": 300})
    gw = start_gateway(config)
    with client() as c:
        r = c.get(f"{gw.url}/api/slow", headers=HOST)
    assert r.status_code == 504
    assert r.json()["code"] == "upstream_timeout"


def test_round_robin_across_two_endpoints(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    gw = start_gateway(make_config(port, [backend("pool", a.address, b.address)]))
    with client() as c:
        seen = [c.get(f"{gw.url}/api", headers=HOST).json()["upstream"] for _ in range(4)]
    assert seen in (["echo-a", "echo-b"] * 2, ["echo-b", "echo-a"] * 2)


def test_route_weights_split_between_backends(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    config = make_config(
        port,
        [backend("a", a.address), backend("b", b.address)],
        route_backends=[("a", 3), ("b", 1)],
    )
    gw = start_gateway(config)
    with client() as c:
        seen = [c.get(f"{gw.url}/api", headers=HOST).json()["upstream"] for _ in range(8)]
    assert seen.count("echo-a") == 6
    assert seen.count("echo-b") == 2


def test_upstream_connections_are_reused(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        ports = {c.get(f"{gw.url}/api", headers=HOST).json()["client_port"] for _ in range(5)}
    assert len(ports) == 1


def test_declared_body_over_limit_is_413(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_body_bytes": 1024}))
    with client() as c:
        r = c.post(f"{gw.url}/api", headers=HOST, content=b"x" * 2048)
    assert r.status_code == 413
    assert r.json()["code"] == "body_too_large"


def test_streamed_body_over_limit_is_413(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_body_bytes": 1024}))

    def chunks():
        for _ in range(8):
            yield b"y" * 512

    with client() as c:
        r = c.post(f"{gw.url}/api", headers=HOST, content=chunks())
    assert r.status_code == 413


def test_oversized_headers_are_431(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_header_bytes": 1024}))
    with client() as c:
        r = c.get(f"{gw.url}/api", headers={**HOST, "x-big": "z" * 2000})
    assert r.status_code == 431
    assert r.json()["code"] == "header_too_large"


def test_max_in_flight_sheds_with_503(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], limits={"max_in_flight": 1}))
    results: list[int] = []

    def slow_call():
        with client() as c:
            results.append(c.get(f"{gw.url}/api/slow", headers=HOST).status_code)

    t = threading.Thread(target=slow_call)
    t.start()
    import time

    time.sleep(0.4)
    with client() as c:
        r = c.get(f"{gw.url}/api", headers=HOST)
    t.join()
    assert r.status_code == 503
    assert r.json()["code"] == "overloaded"
    assert results == [200]


def test_h2c_downstream(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)], http2=True))
    with client(http1=False, http2=True) as c:
        r = c.get(f"{gw.url}/api/h2", headers=HOST)
    assert r.http_version == "HTTP/2"
    assert r.status_code == 200
    assert r.json()["path"] == "/api/h2"
    with client() as c:  # HTTP/1.1 still works on an h2c listener
        assert c.get(f"{gw.url}/api", headers=HOST).status_code == 200


def test_h2c_upstream(start_gateway, h2c_server, port):
    gw = start_gateway(make_config(port, [backend("h2", h2c_server.address, protocol="HTTP2")]))
    with client() as c:
        r = c.get(f"{gw.url}/api/over-h2", headers=HOST)
    assert r.status_code == 200
    assert r.json() == {"upstream": "h2-a", "protocol": "h2", "path": "/api/over-h2"}


def test_access_log_is_json_without_query_or_credentials(start_gateway, echo, port):
    up = echo()
    gw = start_gateway(make_config(port, [backend("echo", up.address)]))
    with client() as c:
        c.get(f"{gw.url}/api/x?token=s3cr3t", headers={**HOST, "authorization": "Bearer s3cr3t"})
        c.get(f"{gw.url}/missing", headers=HOST)
    raw = gw.log_path.read_text()
    assert "s3cr3t" not in raw
    entries = gw.access_log()
    ok, missing = entries[-2], entries[-1]
    assert ok["path"] == "/api/x" and ok["status"] == 200 and ok["route_id"] == "api"
    assert ok["backend_id"] == "echo" and ok["error"] is None
    assert missing["status"] == 404 and missing["error"] == "no_route" and missing["route_id"] is None
```

- [ ] **Step 5: Write the failing `serve` CLI tests**

`apps/gatewayd/tests/serve_cli.rs`:

```rust
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use serde_json::{Value, json};

fn gatewayd(args: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_gatewayd"))
        .args(args)
        .output()
        .unwrap()
}

fn example(name: &str) -> String {
    format!(
        "{}/../../examples/standalone/{name}",
        env!("CARGO_MANIFEST_DIR")
    )
}

fn stdout_json(out: &Output) -> Value {
    serde_json::from_slice(&out.stdout).unwrap()
}

fn temp_config(name: &str, doc: &Value) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join("serve_cli");
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join(name);
    std::fs::write(&path, serde_json::to_vec(doc).unwrap()).unwrap();
    path
}

#[test]
fn serve_refuses_policies_it_cannot_enforce() {
    let out = gatewayd(&[
        "serve",
        "--config",
        &example("gateway.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    assert_eq!(
        stdout_json(&out),
        json!({ "valid": false, "errors": [{
            "code": "CAPABILITY_UNAVAILABLE",
            "pointer": "/spec/routes/0/policy_ids",
            "message": "JWT and rate-limit policies are not enforced by this build (planned for V4); remove them to serve"
        }]})
    );
}

#[test]
fn serve_refuses_lua_plugins() {
    let out = gatewayd(&[
        "serve",
        "--config",
        &example("gateway-lua.json"),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(1));
    let pointers: Vec<String> = stdout_json(&out)["errors"]
        .as_array()
        .unwrap()
        .iter()
        .map(|e| e["pointer"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        pointers,
        ["/spec/routes/0/policy_ids", "/spec/routes/0/plugin_ids"]
    );
}

#[test]
fn serve_reports_busy_listener_address() {
    let busy = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(busy.local_addr().unwrap().to_string());
    let path = temp_config("busy.json", &doc);
    let out = gatewayd(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert_eq!(
        stdout_json(&out)["errors"][0],
        json!({
            "code": "LISTENER_UNAVAILABLE",
            "pointer": "/spec/listeners/0/address",
            "message": "cannot bind listener: address in use"
        })
    );
}

#[test]
fn serve_reports_unresolvable_endpoint() {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    let free = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(free.to_string());
    doc["spec"]["backends"][0]["endpoints"][0]["address"] = json!("does-not-exist.invalid:80");
    let path = temp_config("unresolvable.json", &doc);
    let out = gatewayd(&[
        "serve",
        "--config",
        path.to_str().unwrap(),
        "--output",
        "json",
    ]);
    assert_eq!(out.status.code(), Some(3));
    assert_eq!(
        stdout_json(&out)["errors"][0]["code"],
        "ENDPOINT_UNRESOLVED"
    );
}
```

- [ ] **Step 6: Run the tests to verify they fail**

Run:
```bash
cargo build --release --locked -p gatewayd
python3 -m venv .venv-e2e && .venv-e2e/bin/pip install -r tests/integration/requirements.txt
.venv-e2e/bin/python -m pytest tests/integration -q -x
cargo test -p gatewayd --test serve_cli
```
Expected: pytest fails at the first test with `RuntimeError: gatewayd exited early` (stderr shows `unrecognized subcommand 'serve'`); `serve_cli` tests fail with exit code 2 instead of 1/3.

- [ ] **Step 7: Add runtime dependencies (replace the whole file)**

`crates/gateway-runtime/Cargo.toml`:

```toml
[package]
name = "gateway-runtime"
description = "Pingora adapter, snapshots and request path for ZAAF Gracia"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
arc-swap.workspace = true
async-trait.workspace = true
bytes.workspace = true
gateway-config.workspace = true
pingora.workspace = true
serde_json.workspace = true
```

- [ ] **Step 8: Write the access log**

`crates/gateway-runtime/src/access_log.rs`:

```rust
use std::io::Write;
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{SyncSender, sync_channel};

use serde_json::Value;

/// One JSON line per request on stderr, written by a dedicated thread so the
/// request path never blocks on output. When the queue is full, entries are
/// dropped and counted instead of slowing traffic down.
#[derive(Clone)]
pub struct AccessLog {
    tx: SyncSender<String>,
    dropped: Arc<AtomicU64>,
}

impl AccessLog {
    pub fn start(capacity: usize) -> Self {
        let (tx, rx) = sync_channel::<String>(capacity);
        std::thread::Builder::new()
            .name("access-log".into())
            .spawn(move || {
                for line in rx {
                    let mut err = std::io::stderr().lock();
                    let _ = writeln!(err, "{line}");
                }
            })
            .expect("spawn access log thread");
        Self {
            tx,
            dropped: Arc::new(AtomicU64::new(0)),
        }
    }

    pub fn record(&self, entry: &Value) {
        if self.tx.try_send(entry.to_string()).is_err() {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub fn dropped(&self) -> u64 {
        self.dropped.load(Ordering::Relaxed)
    }
}
```

- [ ] **Step 9: Write the limits (with unit tests)**

`crates/gateway-runtime/src/limits.rs`:

```rust
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use pingora::http::RequestHeader;

/// Process-wide cap on concurrently handled requests (`limits.max_in_flight`).
#[derive(Debug)]
pub struct InFlight {
    current: AtomicU64,
    max: u64,
}

/// Releases its slot when dropped, i.e. when the request context ends.
#[derive(Debug)]
pub struct InFlightPermit(Arc<InFlight>);

impl InFlight {
    pub fn new(max: u64) -> Arc<Self> {
        Arc::new(Self {
            current: AtomicU64::new(0),
            max,
        })
    }

    pub fn try_acquire(self: &Arc<Self>) -> Option<InFlightPermit> {
        let previous = self.current.fetch_add(1, Ordering::AcqRel);
        if previous >= self.max {
            self.current.fetch_sub(1, Ordering::AcqRel);
            return None;
        }
        Some(InFlightPermit(Arc::clone(self)))
    }

    pub fn current(&self) -> u64 {
        self.current.load(Ordering::Acquire)
    }
}

impl Drop for InFlightPermit {
    fn drop(&mut self) {
        self.0.current.fetch_sub(1, Ordering::AcqRel);
    }
}

/// Approximate size of the request head as sent on the wire: request line
/// plus `name: value\r\n` per header. Pingora's own hard cap is 1 MiB.
pub fn request_head_bytes(request: &RequestHeader) -> u64 {
    let line = request.method.as_str().len() + request.uri.to_string().len() + 12;
    let headers: usize = request
        .headers
        .iter()
        .map(|(name, value)| name.as_str().len() + value.len() + 4)
        .sum();
    (line + headers) as u64
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn permits_are_bounded_and_released_on_drop() {
        let limit = InFlight::new(2);
        let a = limit.try_acquire().unwrap();
        let _b = limit.try_acquire().unwrap();
        assert!(limit.try_acquire().is_none());
        assert_eq!(limit.current(), 2);
        drop(a);
        assert!(limit.try_acquire().is_some());
    }

    #[test]
    fn head_size_counts_request_line_and_headers() {
        let mut request = RequestHeader::build("GET", b"/api", None).unwrap();
        request.insert_header("host", "api.localhost").unwrap();
        // "GET" + "/api" + 12, then "host" + "api.localhost" + 4
        assert_eq!(request_head_bytes(&request), 3 + 4 + 12 + 4 + 13 + 4);
    }
}
```

- [ ] **Step 10: Write the Pingora adapter**

`crates/gateway-runtime/src/proxy.rs`:

```rust
use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use async_trait::async_trait;
use bytes::Bytes;
use gateway_config::{BackendProtocol, RequestMeta, select_route};
use pingora::http::{RequestHeader, ResponseHeader};
use pingora::protocols::ALPN;
use pingora::proxy::{FailToProxy, ProxyHttp, Session};
use pingora::upstreams::peer::HttpPeer;
use pingora::{Error, ErrorSource, ErrorType, Result};
use serde_json::json;

use crate::access_log::AccessLog;
use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
use crate::snapshot::{Snapshot, SnapshotStore};

/// Pingora adapter for one listener. Every request pins one snapshot in
/// `new_ctx` and makes all decisions from it.
pub struct GatewayProxy {
    listener_id: String,
    store: Arc<SnapshotStore>,
    in_flight: Arc<InFlight>,
    log: AccessLog,
}

impl GatewayProxy {
    pub fn new(
        listener_id: String,
        store: Arc<SnapshotStore>,
        in_flight: Arc<InFlight>,
        log: AccessLog,
    ) -> Self {
        Self {
            listener_id,
            store,
            in_flight,
            log,
        }
    }
}

pub struct RequestCtx {
    snapshot: Arc<Snapshot>,
    request_id: String,
    started: Instant,
    route_index: Option<usize>,
    backend_id: Option<String>,
    upstream: Option<SocketAddr>,
    /// Gateway error code for the access log; `None` when the upstream answered.
    error: Option<&'static str>,
    body_limit: u64,
    body_bytes: u64,
    _permit: Option<InFlightPermit>,
}

#[async_trait]
impl ProxyHttp for GatewayProxy {
    type CTX = RequestCtx;

    fn new_ctx(&self) -> RequestCtx {
        let snapshot = self.store.load();
        let body_limit = snapshot.config().native.spec.limits.max_body_bytes;
        RequestCtx {
            snapshot,
            request_id: next_request_id(),
            started: Instant::now(),
            route_index: None,
            backend_id: None,
            upstream: None,
            error: None,
            body_limit,
            body_bytes: 0,
            _permit: None,
        }
    }

    async fn request_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<bool> {
        let Some(permit) = self.in_flight.try_acquire() else {
            return respond(session, ctx, 503, "overloaded").await;
        };
        ctx._permit = Some(permit);

        let limits = ctx.snapshot.config().native.spec.limits;
        if request_head_bytes(session.req_header()) > limits.max_header_bytes {
            return respond(session, ctx, 431, "header_too_large").await;
        }

        let Some(meta) = request_meta(session.req_header(), &self.listener_id) else {
            return respond(session, ctx, 400, "bad_request").await;
        };
        let snapshot = Arc::clone(&ctx.snapshot);
        let Some(route) = select_route(snapshot.config(), &meta) else {
            return respond(session, ctx, 404, "no_route").await;
        };
        ctx.route_index = snapshot
            .config()
            .routes
            .iter()
            .position(|r| std::ptr::eq(r, route));
        if let Some(route_limit) = route.max_body_bytes {
            ctx.body_limit = ctx.body_limit.min(route_limit);
        }

        let declared = session
            .req_header()
            .headers
            .get("content-length")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.trim().parse::<u64>().ok());
        if declared.is_some_and(|len| len > ctx.body_limit) {
            return respond(session, ctx, 413, "body_too_large").await;
        }
        Ok(false)
    }

    async fn request_body_filter(
        &self,
        _session: &mut Session,
        body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        if let Some(chunk) = body {
            ctx.body_bytes += chunk.len() as u64;
            if ctx.body_bytes > ctx.body_limit {
                ctx.error = Some("body_too_large");
                return Error::e_explain(ErrorType::HTTPStatus(413), "request body exceeds limit");
            }
        }
        Ok(())
    }

    async fn upstream_peer(
        &self,
        _session: &mut Session,
        ctx: &mut RequestCtx,
    ) -> Result<Box<HttpPeer>> {
        let snapshot = Arc::clone(&ctx.snapshot);
        let index = ctx.route_index.ok_or_else(|| {
            Error::explain(ErrorType::InternalError, "upstream_peer without a route")
        })?;
        let upstream = snapshot.pick(&snapshot.config().routes[index]);
        let timeouts = snapshot.config().native.spec.timeouts;

        let mut peer = HttpPeer::new(upstream.address, false, String::new());
        peer.options.connection_timeout = Some(Duration::from_millis(timeouts.connect_ms));
        peer.options.read_timeout = Some(Duration::from_millis(timeouts.upstream_header_ms));
        peer.options.idle_timeout = Some(Duration::from_millis(timeouts.idle_ms));
        if upstream.backend.protocol == BackendProtocol::Http2 {
            // Plaintext peer with H2-only ALPN: Pingora speaks h2c.
            peer.options.alpn = ALPN::H2;
        }
        ctx.backend_id = Some(upstream.backend.id.clone());
        ctx.upstream = Some(upstream.address);
        Ok(Box::new(peer))
    }

    async fn upstream_request_filter(
        &self,
        _session: &mut Session,
        upstream_request: &mut RequestHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        upstream_request.insert_header("x-request-id", ctx.request_id.as_str())
    }

    async fn response_filter(
        &self,
        _session: &mut Session,
        response: &mut ResponseHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        response.insert_header("x-request-id", ctx.request_id.as_str())
    }

    fn fail_to_connect(
        &self,
        _session: &mut Session,
        _peer: &HttpPeer,
        _ctx: &mut RequestCtx,
        mut e: Box<Error>,
    ) -> Box<Error> {
        // Retries are off in V2.
        e.set_retry(false);
        e
    }

    fn error_while_proxy(
        &self,
        peer: &HttpPeer,
        _session: &mut Session,
        e: Box<Error>,
        _ctx: &mut RequestCtx,
        _client_reused: bool,
    ) -> Box<Error> {
        let mut e = e.more_context(format!("peer: {peer}"));
        e.set_retry(false);
        e
    }

    async fn fail_to_proxy(
        &self,
        session: &mut Session,
        e: &Error,
        ctx: &mut RequestCtx,
    ) -> FailToProxy {
        let (status, code) = classify(e);
        ctx.error = Some(code);
        if status != 0 && session.response_written().is_none() {
            let _ = respond(session, ctx, status, code).await;
        }
        FailToProxy {
            error_code: status,
            can_reuse_downstream: false,
        }
    }

    async fn logging(&self, session: &mut Session, e: Option<&Error>, ctx: &mut RequestCtx) {
        let status = session.response_written().map(|r| r.status.as_u16());
        let error = ctx.error.or_else(|| e.map(|e| classify(e).1));
        let config = ctx.snapshot.config();
        let route_id = ctx.route_index.map(|i| config.routes[i].id.as_str());
        self.log.record(&json!({
            "ts_ms": SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0),
            "request_id": ctx.request_id,
            "generation": ctx.snapshot.generation(),
            "listener_id": self.listener_id,
            "method": session.req_header().method.as_str(),
            "path": session.req_header().uri.path(),
            "route_id": route_id,
            "backend_id": ctx.backend_id,
            "upstream": ctx.upstream.map(|a| a.to_string()),
            "status": status,
            "error": error,
            "duration_ms": ctx.started.elapsed().as_secs_f64() * 1000.0,
        }));
    }
}

/// Maps a proxy failure to the gateway status and error code.
/// Status 0 means the client is gone and no response can be written.
pub fn classify(e: &Error) -> (u16, &'static str) {
    use ErrorType::*;
    let upstream = matches!(e.esource(), ErrorSource::Upstream);
    match e.etype() {
        HTTPStatus(413) => (413, "body_too_large"),
        HTTPStatus(code) => (*code, "gateway_error"),
        ConnectTimedout | ReadTimedout | WriteTimedout if upstream => (504, "upstream_timeout"),
        ConnectRefused | ConnectNoRoute | ConnectError | SocketError | ConnectionClosed
        | ReadError | WriteError
            if upstream =>
        {
            (502, "upstream_unavailable")
        }
        InvalidHTTPHeader | H1Error | H2Error | InvalidH2 | H2Downgrade if upstream => {
            (502, "upstream_invalid")
        }
        ReadError | WriteError | ConnectionClosed | ReadTimedout | WriteTimedout => {
            (0, "client_closed")
        }
        _ if matches!(e.esource(), ErrorSource::Downstream) => (400, "bad_request"),
        _ => (500, "internal_error"),
    }
}

/// Writes a gateway-generated error and stops processing the request.
async fn respond(
    session: &mut Session,
    ctx: &mut RequestCtx,
    status: u16,
    code: &'static str,
) -> Result<bool> {
    ctx.error = Some(code);
    let body = Bytes::from(json!({ "code": code, "request_id": ctx.request_id }).to_string());
    let head_only = session.req_header().method == "HEAD";
    let mut response = ResponseHeader::build(status, Some(4))?;
    response.insert_header("content-type", "application/json")?;
    response.insert_header("content-length", body.len().to_string())?;
    response.insert_header("cache-control", "no-store")?;
    response.insert_header("x-request-id", ctx.request_id.as_str())?;
    // The request body may be unread; never reuse the connection.
    session.set_keepalive(None);
    session
        .write_response_header(Box::new(response), head_only)
        .await?;
    if !head_only {
        session.write_response_body(Some(body), true).await?;
    }
    Ok(true)
}

fn request_meta(request: &RequestHeader, listener_id: &str) -> Option<RequestMeta> {
    let host = request
        .uri
        .authority()
        .map(|a| a.as_str().to_string())
        .or_else(|| {
            request
                .headers
                .get("host")
                .and_then(|h| h.to_str().ok())
                .map(str::to_string)
        })
        .unwrap_or_default();
    let target = request
        .uri
        .path_and_query()
        .map(|pq| pq.as_str())
        .unwrap_or("/");
    let mut meta = RequestMeta::new(&host, request.method.as_str(), target)
        .ok()?
        .with_listener(listener_id);
    for (name, value) in &request.headers {
        if let Ok(value) = value.to_str() {
            meta = meta.with_header(name.as_str(), value);
        }
    }
    Some(meta)
}

fn next_request_id() -> String {
    static PREFIX: OnceLock<u32> = OnceLock::new();
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let prefix = PREFIX.get_or_init(|| {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        nanos ^ std::process::id().rotate_left(16)
    });
    format!(
        "{prefix:08x}{:012x}",
        COUNTER.fetch_add(1, Ordering::Relaxed)
    )
}
```

- [ ] **Step 11: Write the server builder**

`crates/gateway-runtime/src/server.rs`:

```rust
use std::sync::Arc;

use pingora::apps::HttpServerOptions;
use pingora::proxy::ProxyServiceBuilder;
use pingora::server::Server;
use pingora::server::configuration::ServerConf;

use crate::access_log::AccessLog;
use crate::limits::InFlight;
use crate::proxy::GatewayProxy;
use crate::snapshot::SnapshotStore;

/// Seconds the gateway keeps serving in-flight requests after SIGTERM before
/// runtimes are stopped. Together with `SHUTDOWN_TIMEOUT_SECONDS` this
/// bounds shutdown to 60 seconds.
pub const GRACE_PERIOD_SECONDS: u64 = 55;
pub const SHUTDOWN_TIMEOUT_SECONDS: u64 = 5;

/// Builds a Pingora server with one proxy service per configured listener.
/// Sockets are bound when the server runs.
pub fn build_server(store: Arc<SnapshotStore>, log: AccessLog) -> Server {
    let threads = std::thread::available_parallelism().map_or(1, |n| n.get());
    let conf = ServerConf {
        threads,
        grace_period_seconds: Some(GRACE_PERIOD_SECONDS),
        graceful_shutdown_timeout_seconds: Some(SHUTDOWN_TIMEOUT_SECONDS),
        ..ServerConf::default()
    };
    let mut server = Server::new_with_opt_and_conf(None, conf);
    server.bootstrap();

    let snapshot = store.load();
    let in_flight = InFlight::new(snapshot.config().native.spec.limits.max_in_flight);
    for listener in &snapshot.config().listeners {
        let proxy = GatewayProxy::new(
            listener.id.clone(),
            Arc::clone(&store),
            Arc::clone(&in_flight),
            log.clone(),
        );
        let mut options = HttpServerOptions::default();
        options.h2c = listener.http2;
        let mut service = ProxyServiceBuilder::new(&server.configuration, proxy)
            .name(format!("listener {}", listener.id))
            .server_options(options)
            .build();
        service.add_tcp(&listener.address.to_string());
        server.add_service(service);
    }
    server
}
```

- [ ] **Step 12: Export the runtime API (replace the whole file)**

`crates/gateway-runtime/src/lib.rs`:

```rust
//! Runtime side of the ZAAF Gracia data plane: immutable snapshots, the
//! capability gate for `serve`, and the Pingora request path.

mod access_log;
mod capability;
mod limits;
mod proxy;
mod server;
mod snapshot;
mod weighted;

pub use access_log::AccessLog;
pub use capability::{
    CAPABILITY_UNAVAILABLE, NOT_ENFORCED, startup_warnings, unavailable_capabilities,
};
pub use limits::{InFlight, InFlightPermit, request_head_bytes};
pub use proxy::{GatewayProxy, RequestCtx, classify};
pub use server::{GRACE_PERIOD_SECONDS, SHUTDOWN_TIMEOUT_SECONDS, build_server};
pub use snapshot::{ENDPOINT_UNRESOLVED, Snapshot, SnapshotStore, StaleGeneration, Upstream};
pub use weighted::WeightedCursor;
```

- [ ] **Step 13: Add runtime dependencies to the binary (replace the whole file)**

`apps/gatewayd/Cargo.toml`:

```toml
[package]
name = "gatewayd"
description = "ZAAF Gracia API Gateway data plane"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
clap.workspace = true
gateway-config.workspace = true
gateway-runtime.workspace = true
pingora.workspace = true
serde_json.workspace = true
```

- [ ] **Step 14: Add the `serve` subcommand (replace the whole file)**

`apps/gatewayd/src/cli.rs`:

```rust
use std::path::PathBuf;

use clap::{Args, Parser, Subcommand, ValueEnum};

/// ZAAF Gracia API Gateway data plane.
#[derive(Parser)]
#[command(name = "gatewayd", version, about)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand)]
pub enum Command {
    /// Validate a configuration file without opening any socket.
    Check(CheckArgs),
    /// Show which route a request would select, without contacting upstreams.
    Explain(ExplainArgs),
    /// Validate the configuration, then proxy traffic until SIGTERM or SIGINT.
    Serve(ServeArgs),
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, ValueEnum)]
pub enum Output {
    #[default]
    Text,
    Json,
}

#[derive(Args)]
pub struct CheckArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}

#[derive(Args)]
pub struct ExplainArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
    /// Request host; a port is ignored.
    #[arg(long)]
    pub host: String,
    /// Request method, for example GET.
    #[arg(long)]
    pub method: String,
    /// Origin-form request target, for example /api/orders?id=7.
    #[arg(long)]
    pub path: String,
    /// Request header as `Name: Value`; repeat for more headers.
    #[arg(long = "header")]
    pub headers: Vec<String>,
    /// Only consider routes attached to this listener ID.
    #[arg(long)]
    pub listener: Option<String>,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}

#[derive(Args)]
pub struct ServeArgs {
    /// Path to the native JSON configuration.
    #[arg(long)]
    pub config: PathBuf,
    /// Format of startup errors.
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}
```

- [ ] **Step 15: Write `serve`**

`apps/gatewayd/src/serve.rs`:

```rust
use std::net::TcpListener;
use std::sync::Arc;

use gateway_config::Problem;
use gateway_runtime::{
    AccessLog, Snapshot, SnapshotStore, build_server, startup_warnings, unavailable_capabilities,
};
use pingora::server::RunArgs;
use serde_json::json;

use crate::cli::ServeArgs;
use crate::{config_file, exit, output};

pub const LISTENER_UNAVAILABLE: &str = "LISTENER_UNAVAILABLE";

/// Access log queue length; entries beyond it are dropped and counted.
const ACCESS_LOG_CAPACITY: usize = 4096;

pub fn run(args: &ServeArgs) -> u8 {
    let config = match config_file::load(&args.config) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };

    let unavailable = unavailable_capabilities(&config);
    if !unavailable.is_empty() {
        output::problems(args.output, &unavailable);
        return exit::CONFIG;
    }
    for warning in startup_warnings(&config) {
        eprintln!(
            "{}",
            json!({ "level": "warn", "code": warning.code, "pointer": warning.pointer, "message": warning.message })
        );
    }

    // Fail fast with a clear error if a listener address cannot be bound.
    // Pingora binds again when the server runs.
    for (i, listener) in config.listeners.iter().enumerate() {
        if let Err(error) = TcpListener::bind(listener.address) {
            let problem = Problem::new(
                LISTENER_UNAVAILABLE,
                format!("/spec/listeners/{i}/address"),
                format!("cannot bind listener: {}", error.kind()),
            );
            output::problems(args.output, &[problem]);
            return exit::IO;
        }
    }

    let listeners: Vec<_> = config
        .listeners
        .iter()
        .map(|l| json!({ "id": l.id, "address": l.address.to_string(), "http2": l.http2 }))
        .collect();
    let snapshot = match Snapshot::prepare(config, 1) {
        Ok(snapshot) => snapshot,
        Err(problem) => {
            output::problems(args.output, &[problem]);
            return exit::IO;
        }
    };
    let store = Arc::new(SnapshotStore::new(snapshot));
    let server = build_server(store, AccessLog::start(ACCESS_LOG_CAPACITY));
    eprintln!(
        "{}",
        json!({ "level": "info", "event": "starting", "generation": 1, "listeners": listeners })
    );
    server.run(RunArgs::default());
    exit::OK
}
```

- [ ] **Step 16: Wire `serve` into `main` (replace the whole file)**

`apps/gatewayd/src/main.rs`:

```rust
mod check;
mod cli;
mod config_file;
mod exit;
mod explain;
mod output;
mod serve;

use std::process::ExitCode;

use clap::Parser;

use crate::cli::{Cli, Command};

fn main() -> ExitCode {
    let cli = Cli::parse();
    let code = match cli.command {
        Command::Check(args) => check::run(&args),
        Command::Explain(args) => explain::run(&args),
        Command::Serve(args) => serve::run(&args),
    };
    ExitCode::from(code)
}
```

- [ ] **Step 17: Run the Rust tests to verify they pass**

Run: `cargo test --workspace --locked`
Expected: all suites pass; new ones: `limits` unit tests `2 passed`, `tests/serve_cli.rs` `4 passed`. Total 77 Rust tests.

- [ ] **Step 18: Run the E2E suite to verify it passes**

Run:
```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
```
Expected: `19 passed` in about 15 s. Run it twice more; it must stay green (it was stable across three consecutive runs when this plan was verified).

If `test_h2c_upstream` fails on your platform while the others pass: add a `BackendProtocol::Http2` check to `unavailable_capabilities` with pointer `/spec/backends/{i}/protocol`, change `http2_backends_are_servable` in `tests/runtime.rs` to expect that problem, delete `test_h2c_upstream`, and record the finding in the commit message. Do not ship an unproven protocol.

- [ ] **Step 19: Try it by hand**

Run in one terminal: `python3 -m http.server 9000 --bind 127.0.0.1`
Run in another: `target/release/gatewayd serve --config examples/standalone/gateway-minimal.json`
Then: `curl -si -H 'host: api.localhost' http://127.0.0.1:8080/api/` → `HTTP/1.1 200` with the directory listing and an `x-request-id` header; `curl -si http://127.0.0.1:8080/nope` → `404` with `{"code":"no_route","request_id":"..."}`. The gateway's stderr shows `NOT_ENFORCED` warnings, a `starting` line, then one JSON access-log line per request. Stop with Ctrl-C (SIGINT, immediate).

- [ ] **Step 20: Lint**

Run: `cargo fmt --all -- --check && cargo clippy --workspace --all-targets --locked -- -D warnings`
Expected: clean.

- [ ] **Step 21: Commit**

```bash
git add Cargo.lock crates/gateway-runtime apps/gatewayd tests/integration
git commit -m "feat(serve): proxy HTTP/1.1 and h2c traffic through Pingora

Per-request snapshot pinning, weighted round-robin, 404/413/431/502/
503/504 gateway errors, retries off, JSON access log, and a 19-case
E2E suite against the release binary.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 8: CI end-to-end step and documentation status

**Files:**
- Modify: `.github/workflows/rust.yml`, `README.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes: the release binary and E2E suite from Task 7.
- Produces: CI that proves the spec's definition of done on Linux amd64 and arm64; a README whose status table states exactly what is implemented.

- [ ] **Step 1: Add the release build and E2E steps (replace the whole file)**

`.github/workflows/rust.yml`:

```yaml
name: Rust

on:
  push:
    branches: [main]
    paths:
      - "Cargo.toml"
      - "Cargo.lock"
      - "rust-toolchain.toml"
      - "apps/gatewayd/**"
      - "crates/**"
      - "contracts/config/**"
      - "examples/standalone/**"
      - "tests/integration/**"
      - ".github/workflows/rust.yml"
  pull_request:
    paths:
      - "Cargo.toml"
      - "Cargo.lock"
      - "rust-toolchain.toml"
      - "apps/gatewayd/**"
      - "crates/**"
      - "contracts/config/**"
      - "examples/standalone/**"
      - "tests/integration/**"
      - ".github/workflows/rust.yml"
  workflow_dispatch:

permissions:
  contents: read

env:
  RUST_TOOLCHAIN: "1.99.1"
  OPENSSL_NO_VENDOR: "1"
  CARGO_TERM_COLOR: always

jobs:
  verify:
    name: Linux ${{ matrix.arch }}
    runs-on: ${{ matrix.runner }}
    strategy:
      fail-fast: false
      matrix:
        include:
          - arch: amd64
            runner: ubuntu-24.04
          - arch: arm64
            runner: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Install native build dependencies
        run: |
          sudo apt-get update
          sudo apt-get install --no-install-recommends -y build-essential cmake libssl-dev pkg-config python3-venv
      - name: Install Rust
        run: |
          rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal --component rustfmt --component clippy
          rustc "+$RUST_TOOLCHAIN" -Vv
      - name: Check formatting
        run: cargo "+$RUST_TOOLCHAIN" fmt --all -- --check
      - name: Lint
        run: cargo "+$RUST_TOOLCHAIN" clippy --workspace --all-targets --locked -- -D warnings
      - name: Test
        run: cargo "+$RUST_TOOLCHAIN" test --workspace --locked
      - name: Build release binary
        run: cargo "+$RUST_TOOLCHAIN" build --release --locked -p gatewayd
      - name: End-to-end proxy tests
        run: |
          python3 -m venv .venv-e2e
          .venv-e2e/bin/pip install -r tests/integration/requirements.txt
          .venv-e2e/bin/python -m pytest tests/integration -q
```

- [ ] **Step 2: Replace the README with an accurate status**

`README.md`:

````markdown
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
| Gateway errors 404 `no_route`, 413, 431, 502, 503 `overloaded`, 504; JSON access log on stderr | Implemented (V2) |
| HTTPS listeners, upstream TLS, gRPC/WebSocket/SSE guarantees | Not yet (V3); `serve` refuses TLS configs |
| JWT and local rate limit | Not yet (V4); `serve` refuses routes that bind policies |
| Lua plugins | Not yet (V5); `serve` refuses routes that bind plugins |
| Reload, admin socket, total request deadline | Not yet (V6/V3); reported as `NOT_ENFORCED` warnings at startup |
| Metrics endpoint, log levels | Not yet (V7) |
| Web console | In progress (U1, `apps/web-console`) |

## Build

Requires Rust 1.99.1 (pinned in `rust-toolchain.toml`), a C toolchain, CMake, pkg-config and OpenSSL 3 development files.

On Ubuntu 24.04: `sudo apt-get install build-essential cmake libssl-dev pkg-config`.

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

`serve` proxies `api.localhost/api` on 127.0.0.1:8080 to 127.0.0.1:9000. `gateway.json` binds a rate-limit policy, so `serve` rejects it with `CAPABILITY_UNAVAILABLE` until V4. Exit codes: 0 success, 1 invalid configuration or unavailable capability, 2 invalid arguments, 3 I/O or runtime failure. SIGTERM drains for up to 55 s then stops (60 s total); SIGINT stops immediately.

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

CI runs the same steps on Linux amd64 and arm64.

## Layout

| Path | Contents |
|---|---|
| `apps/gatewayd/` | CLI and process lifecycle |
| `crates/gateway-config/` | Native config parser, compiler and route matcher (no I/O) |
| `crates/gateway-runtime/` | Snapshots, capability gate, Pingora request path |
| `tests/integration/` | End-to-end tests against the release binary |
| `docs/` | PRD, technical design, ADRs, implementation plan, acceptance matrix, UI and brand specs |
| `contracts/` | Native config JSON Schema, Lua plugin manifest schema, control/plugin proto |
| `examples/` | Standalone and Kubernetes example configurations |
| `assets/brand/` | Logo |

Start with [docs/PRD.md](docs/PRD.md), then [docs/TECHNICAL_DESIGN.md](docs/TECHNICAL_DESIGN.md) and [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md).

## License

GNU General Public License v3.0. See [LICENSE](LICENSE).
````

- [ ] **Step 3: Note the servable example**

Append to `examples/standalone/README.md` (the file is written in Indonesian; keep it that way):

```markdown

## gateway-minimal.json — contoh yang dapat di-`serve` (V2)

`gatewayd serve` pada V2 hanya menjalankan konfigurasi tanpa policy, plugin dan TLS. `gateway-minimal.json` adalah contoh tersebut: listener HTTP 127.0.0.1:8080, route `api.localhost` + `/api`, upstream 127.0.0.1:9000. Contoh lain tetap valid untuk `check`/`explain`, tetapi `serve` menolaknya dengan `CAPABILITY_UNAVAILABLE` sampai V4 (policy) dan V5 (Lua). Field `admin`, `telemetry` dan `timeouts.total_ms` dilaporkan sebagai `NOT_ENFORCED` saat startup.
```

- [ ] **Step 4: Run the full local gate exactly as CI does**

Run:
```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
```
Expected: clean fmt and clippy, 77 Rust tests passed, `19 passed`.

- [ ] **Step 5: Commit**

```bash
git add .github/workflows/rust.yml README.md examples/standalone/README.md
git commit -m "ci: run E2E proxy tests on Linux amd64 and arm64

README status now lists what check, explain and serve implement and
which configured capabilities serve refuses until V3-V7.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

- [ ] **Step 6: Push and confirm CI**

Only with the repository owner's go-ahead to push. Run: `git push origin HEAD` then `gh run watch --exit-status $(gh run list --workflow rust.yml --limit 1 --json databaseId -q '.[0].databaseId')`
Expected: both `Linux amd64` and `Linux arm64` jobs succeed. If arm64 fails only on `test_h2c_upstream`, apply the contingency from Task 7 Step 18.

---

## Spec coverage

| Spec item | Task |
|---|---|
| 3.1 units and interfaces (`parse_config`, `compile_config`, `select_route`, `Snapshot`, `SnapshotStore`, `GatewayProxy`) | 2, 3, 4, 6, 7 |
| 3.2 routing semantics and tie-break | 3, 4 |
| 3.3 CLI contract and exit codes | 1, 5, 7 |
| 3.4 capability honesty, `gateway-minimal.json`, startup warnings | 6, 7 |
| 3.5 request path, limits, error mapping, logging, retries off, untrusted forwarding headers | 7 |
| 3.6 h2c downstream and upstream decision | 7 (tests `test_h2c_downstream`, `test_h2c_upstream`) |
| 3.7 SIGTERM graceful (60 s bound), SIGINT fast | 7 (`server.rs`) |
| 3.8 unit, CLI, E2E tests and Linux amd64/arm64 CI | 1–8 |
| 6 definition of done (CI green, `serve` proxies `gateway-minimal.json`, README status) | 7, 8 |

## Deviations from the spec, decided while verifying this plan

- `timeouts.total_ms` and route `total_timeout_ms` are **not enforced** in V2 (Pingora 0.9.1 has no per-request deadline); they are reported as `NOT_ENFORCED` at startup instead of spec 3.5's "apply total_ms". `upstream_header_ms` is applied as Pingora's per-read timeout, which also bounds gaps between upstream body chunks; V3 must revisit this for SSE/WebSocket.
- `max_header_bytes` is enforced by the gateway (431), not by Pingora, whose limit is a fixed 1 MiB.
- Spec 3.7 says SIGTERM/SIGINT both drain; in Pingora only SIGTERM drains (55 s grace + 5 s runtime shutdown, unconditional), SIGINT stops immediately.
- Route hostnames are exact matches; wildcards, ports and IPv6 literals in `hostnames` are rejected by the compiler (`INVALID_HOSTNAME`).
- The Pingora `lb` feature is not used; weighted round-robin is a 40-line `WeightedCursor`.
