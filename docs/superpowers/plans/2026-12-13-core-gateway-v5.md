# Core Gateway V5 (Bounded Lua Header Plugins) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let `gatewayd serve` run trusted Lua 5.4 plugins that change request headers before the upstream call, on a bounded executor that never blocks the proxy, as specified in `docs/superpowers/specs/2026-12-13-core-v4-and-v5-design.md` sections 1, 2 and 4–6.

**Architecture:** A new crate `crates/gateway-lua` (no Pingora dependency) loads and checks bundles (`manifest.json` plus `plugin.lua`), runs each invocation in a fresh sandboxed environment with an instruction budget, a deadline and a memory limit, on a dedicated thread pool with a bounded queue, and validates the returned header mutations. `gateway-runtime` gains `plugin_step.rs`: `PluginSet::prepare` loads the bound bundles and starts the executor at startup; the snapshot carries the set; `request_filter` awaits the route's plugins as its last step and `upstream_request_filter` applies the mutations. A pytest suite drives the release binary with throwaway bundles.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1, `mlua` 0.12.3 (`lua54`, `vendored`, `send`; pulls `mlua-sys` 0.14.0 and `lua-src` 551.1.1, all published 2026-11-22), `tokio` 1 (`sync` only, already in `Cargo.lock` through Pingora), `serde`/`serde_json`; Python 3.12+ E2E with the pinned `tests/integration/requirements.txt` (no new Python dependency).

## Global Constraints

- Toolchain and pins as in V3: Rust `1.99.1`, `Cargo.lock` committed, CI uses `--locked`. New Rust dependencies: `mlua = { version = "=0.12.3", features = ["lua54", "vendored", "send"] }` and `tokio = { version = "1", default-features = false, features = ["sync"] }`, both as workspace dependencies. Nothing else.
- Build prerequisites for every `cargo` command (macOS): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1`, plus `export CMAKE=/path/to/cmake` when `cmake` is not on `PATH`. The vendored Lua build needs a C compiler (`cc`), which macOS and the Ubuntu CI runners have.
- `crates/gateway-lua` never depends on Pingora or `gateway-config` (TECHNICAL_DESIGN §6). Pingora workers never run Lua: they submit a call and `await` it.
- Executor sizing comes from `spec.lua_executor` (`threads`, `queue_capacity`, `queue_timeout_ms`; example values 4 / 128 / 5). Per-invocation budget comes from the bundle manifest `limits`, which the manifest schema caps at the spec's fixed values: `max_execution_ms` ≤ **10**, `max_instructions` ≤ **100 000**, `max_memory_bytes` ≤ **8 MiB** (8 388 608) and ≥ 65 536.
- Overload (queue full, or the call waited longer than `queue_timeout_ms`) → **503 `plugin_overloaded`**; the script did not run. Script error, budget exceeded, memory limit or invalid output → **500 `plugin_failed`**. In both cases the upstream is never contacted. Routes without plugins are unaffected by a saturated executor.
- Startup: bundles are read, compiled and checked, and the executor started, before any listener socket is bound. Missing or unreadable files → `PLUGIN_UNAVAILABLE`, exit 3. Invalid manifest, script, symlink, config → `PLUGIN_INVALID`, exit 1. `check` still validates shape only and never reads bundles.
- `plugin_root` relative paths resolve against the configuration file's directory. Inside the root nothing may be a symbolic link (the root itself may be one).
- SDK `gateway.lua/v1`: `plugin.lua` returns a table with `before_upstream(ctx, config)`. `ctx` = `method`, `path` (no query), `route_id`, `request_id`, `headers` (lowercase name → list of values) without `authorization`, `proxy-authorization`, `cookie`. Result = `{ action = "continue" (optional), request_header_mutations = { {op, name, values}, ... } (optional) }`, `op` ∈ `set`/`append`/`remove`.
- Protected headers (never set/appended/removed by a plugin): `host`, `content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `expect`, `authorization`, `proxy-authorization`, `cookie`, `forwarded`, `x-real-ip`, `x-request-id`, and every `x-forwarded-*`. Names are RFC 9110 tokens ≤ 128 bytes; values are visible ASCII, space or tab (CR, LF, NUL, other controls, DEL, non-ASCII refused), ≤ 4096 bytes, 1–16 per mutation, ≤ 32 mutations, ≤ 16 KiB in total per plugin.
- No network, filesystem or host calls from Lua. Errors and logs never contain header values, config values, file contents or absolute paths beyond what the operator configured.
- Every queue and every piece of state is bounded: the executor queue (`queue_capacity`), one Lua state per bundle per worker thread, manifest ≤ 64 KiB, script ≤ 256 KiB, plugin config ≤ 64 KiB.
- Shape for V6 (atomic reload), no reload code in V5: plugin state is built by `PluginSet::prepare` separately from publishing it (`Snapshot::with_plugins`), lives in the snapshot (no process globals), bundles carry `Bundle::fingerprint` (exposed with their id through `PluginSet::bundles`), and `LuaExecutor::shutdown` / drop drain queued and running invocations before joining the threads.
- Parallel with V4 (JWT + rate limit): in `request_filter` the plugin step is the **last** block before `Ok(false)`; V4 inserts its policy step before it. In `capability.rs` V5 removes only the plugin refusal. Expect trivial merge conflicts in `proxy.rs` (`RequestCtx` fields), `capability.rs`, `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs`, `README.md` and `Cargo.lock` (resolve `Cargo.lock` by keeping both sides' new packages and running `cargo build` once without `--locked`).
- Tests must fail when the behaviour breaks and must not depend on tight wall-clock bounds (assert outcomes; Linux arm64 CI is slow). No new fixed ports or paths in E2E (use the `port` and `tmp_path` fixtures).
- Commit messages end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/` (the old prototype).

## mlua 0.12.3 facts this plan relies on (read from the crate source)

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/mlua-0.12.3/`.

- `Lua::new_with(libs: StdLib, options: LuaOptions) -> Result<Lua>` (`src/state.rs:364`) is the safe constructor: it refuses `StdLib::DEBUG` (`:365-370`) and marks the state safe. The base library is always opened. Flags used: `StdLib::TABLE` (`src/stdlib.rs:29`), `STRING` (`:40`), `UTF8` (`:48`), `MATH` (`:59`); `|` combines them (`StdLib` has no `const` union, so the plan uses a `fn libs()`).
- `Lua::set_memory_limit(limit: usize) -> Result<usize>` (`src/state.rs:1186`): an allocation beyond the limit raises `Error::MemoryError` (doc `:1181-1183`). Lua 5.4 runs an emergency collection before failing an allocation.
- `Lua::set_hook(triggers: HookTriggers, callback)` (`src/state.rs:769`), callback `Fn(&Lua, &Debug) -> Result<VmState> + MaybeSend + 'static` (`:770-771`); an `Err` raises a Lua error at the hook point. `HookTriggers::new().every_nth_instruction(n)` (`src/debug.rs:275-287`, builder below). `Lua::remove_hook` (`src/state.rs:795`). `Lua::set_interrupt` (`:852`) is Luau-only and not used.
- `Function::set_environment(&self, env: Table) -> Result<bool>` (`src/function.rs:391`): for Lua 5.4 it replaces the function's `_ENV` upvalue (`:405-420`), so one precompiled chunk can run in a fresh environment per invocation.
- `Chunk::set_mode(ChunkMode::Text)` (`src/chunk.rs:555`) refuses binary chunks; `ChunkMode` is `src/chunk.rs:155`, exported as `mlua::chunk::ChunkMode` (`src/lib.rs:89`, `pub mod chunk`). `Chunk::set_name` (`:520`), `Chunk::into_function` (`:652`).
- `Lua::gc_collect` (`src/state.rs:1239`), `Table::raw_push` (`src/table.rs:535`), `Table::raw_get`/`raw_set` (`:490`/`:467`), `Table::pairs` (`:831`), `Error::runtime` (`src/error.rs:341`), `LuaString::to_str` (`src/string.rs:52`).

## Plan decisions beyond the spec text

Reviewers should check these against the spec, not treat them as defects:

1. **Budgets come from the manifest.** The spec gives fixed per-invocation values (10 ms, 100 000 instructions, 8 MiB). The manifest contract (`contracts/config/lua-plugin-v1.schema.json`) requires `limits` per bundle with exactly those values as maxima, so the effective budget is the manifest's, never above the spec's.
2. **Budget checks every 1 000 VM instructions** (fewer when `max_instructions` < 1000). A single long native library call (for example a pathological string pattern) can overrun the deadline; the memory limit bounds allocation. Documented as a limit (spec §5 risk).
3. **Sandbox.** Each invocation gets a new environment holding only `assert`, `error`, `ipairs`, `next`, `pairs`, `rawequal`, `rawget`, `rawlen`, `rawset`, `select`, `tonumber`, `tostring`, `type` and shallow copies of `string` (without `dump`), `table`, `math`, `utf8`. Absent: `pcall`/`xpcall` (a script could catch its own budget error and loop forever), `getmetatable`/`setmetatable` (shared string metatable, `__gc` finalisers running in later invocations), `load*`, `dofile`, `require`, `print`, `collectgarbage`, `coroutine`, `io`, `os`, `package`, `debug`. A full collection runs after every invocation. Bytecode is refused.
4. **Result shape** follows TECHNICAL_DESIGN §6 (`{op, name, values}` lists). `action` other than `"continue"` is refused (no reject in V5). Unknown keys, non-sequence lists and non-string values are refused (no number coercion).
5. **Protected header list** is the spec's list plus hop-by-hop headers, `expect`, `x-real-ip`, `x-request-id` and every `x-forwarded-*`. Header values are restricted to visible ASCII, space and tab (no obs-text).
6. **Several plugins on one route** run one after another in `plugin_ids` order; each sees the original request; mutations apply in that order, after the forwarding headers are sanitised and before `x-request-id` is set.
7. **Only plugins bound by a route are loaded.** Unbound plugins keep the `NOT_ENFORCED` warning (now only for unbound ones). Bundles shared by several plugins load once.
8. **Plugin config is checked at startup** against the bundle's `config_schema` using a fixed JSON Schema subset (`type`, `properties`, `required`, `additionalProperties` boolean, `minLength`, `maxLength`, `minimum`, `maximum`, `enum`, `items`, `minItems`, `maxItems`, annotations). A schema using anything else is `PLUGIN_INVALID` (fail closed). Config > 64 KiB is refused.
9. **Pointers:** `plugin_root` problems → `/spec/plugin_root`; bundle problems → `/spec/plugins/N/bundle`; config problems → `/spec/plugins/N/config` plus the pointer inside the config; executor start failure → `/spec/lua_executor` (`PLUGIN_UNAVAILABLE`).
10. **Manifest `id` must equal the bundle directory name**; `version` is `MAJOR.MINOR.PATCH`.
11. **Memory:** each worker thread keeps one Lua state per bundle, so the bound is `threads × bundles × max_memory_bytes` (documented).

## File map

| File | Responsibility | Task |
|---|---|---|
| `Cargo.toml` | Workspace member, `gateway-lua`, `mlua`, `tokio` workspace deps | 1, 2, 4 |
| `crates/gateway-lua/Cargo.toml` | Crate manifest | 1, 2, 4 |
| `crates/gateway-lua/src/lib.rs` | Module list and exports | 1–4 |
| `crates/gateway-lua/src/input.rs` | `PluginInput` (allow-listed request view) | 1 |
| `crates/gateway-lua/src/output.rs` | `RawMutation` → validated `HeaderMutation`, protected headers | 1 |
| `crates/gateway-lua/src/manifest.rs` | `Manifest`, `Limits`, ceilings | 2 |
| `crates/gateway-lua/src/schema.rs` | JSON Schema subset check and validation | 2 |
| `crates/gateway-lua/src/bundle.rs` | `resolve_root`, `load_bundle`, `check_config`, `Bundle::fingerprint` | 2 |
| `crates/gateway-lua/src/sandbox.rs` | Lua state per bundle, compile check (2); sandboxed invocation (4) | 2, 4 |
| `crates/gateway-lua/src/pool.rs` | Generic bounded worker pool | 3 |
| `crates/gateway-lua/src/executor.rs` | `LuaExecutor`, `PluginCall`, `PluginFailure` | 4 |
| `crates/gateway-lua/tests/{input,mutations,bundles,budgets,isolation}.rs`, `tests/common/mod.rs` | Crate tests | 1, 2, 4 |
| `crates/gateway-runtime/src/plugin_step.rs` (new) | `PluginSet::prepare`, `run`, `apply`, error codes | 5 |
| `crates/gateway-runtime/src/{lib,snapshot,capability,proxy}.rs`, `Cargo.toml` | Wiring | 5 |
| `apps/gatewayd/src/serve.rs` | Prepare plugins before binding; exit codes | 5 |
| `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs` | Updated capability and CLI tests | 5 |
| `plugins/lua/add-header/{manifest.json,plugin.lua}` (new) | Example bundle used by `examples/standalone/gateway-lua.json` | 5 |
| `tests/integration/test_lua.py` (new) | E2E | 6 |
| `README.md`, `examples/standalone/README.md` | Status, startup, limits, layout | 7 |

---

### Task 1: Crate scaffold, plugin input and mutation validation

**Files:**
- Modify: `Cargo.toml`
- Create: `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/lib.rs`, `crates/gateway-lua/src/input.rs`, `crates/gateway-lua/src/output.rs`
- Test: `crates/gateway-lua/tests/input.rs`, `crates/gateway-lua/tests/mutations.rs`

**Interfaces:**
- Consumes: nothing.
- Produces: `gateway_lua::PluginInput { pub method, pub path, pub route_id, pub request_id: String }` with `PluginInput::new<'a>(method: &str, path: &str, route_id: &str, request_id: &str, headers: impl IntoIterator<Item = (&'a str, &'a str)>) -> Self` and `fn headers(&self) -> &[(String, String)]`; `CREDENTIAL_HEADERS: [&str; 3]`; `MutationOp { Set, Append, Remove }`; `HeaderMutation { pub op: MutationOp, pub name: String, pub values: Vec<String> }`; `RawMutation { pub op: String, pub name: String, pub values: Option<Vec<String>> }`; `OutputError(pub &'static str)` (`Copy`, `PartialEq`); `validate(raw: Vec<RawMutation>) -> Result<Vec<HeaderMutation>, OutputError>`; `is_protected(name: &str) -> bool`; constants `MAX_MUTATIONS = 32`, `MAX_VALUES_PER_MUTATION = 16`, `MAX_NAME_BYTES = 128`, `MAX_VALUE_BYTES = 4096`, `MAX_MUTATION_BYTES = 16 * 1024`.

- [ ] **Step 1: Add the crate to the workspace**

In `Cargo.toml`, add `"crates/gateway-lua",` to `members` (after `"crates/gateway-config",`) and `gateway-lua = { path = "crates/gateway-lua" }` to `[workspace.dependencies]` (after the `gateway-config` line).

Create `crates/gateway-lua/Cargo.toml`:

```toml
[package]
name = "gateway-lua"
description = "Bounded Lua 5.4 header plugins for ZAAF Gracia"
version.workspace = true
edition.workspace = true
rust-version.workspace = true
license.workspace = true
publish.workspace = true

[dependencies]
```

- [ ] **Step 2: Write the failing tests**

Create `crates/gateway-lua/tests/input.rs`:

```rust
use gateway_lua::{CREDENTIAL_HEADERS, PluginInput};

#[test]
fn credentials_are_dropped_names_lowercased_and_the_query_removed() {
    let input = PluginInput::new(
        "POST",
        "/api/x?token=secret",
        "orders",
        "req-1",
        [
            ("Authorization", "Bearer secret"),
            ("COOKIE", "a=b"),
            ("Proxy-Authorization", "Basic secret"),
            ("X-Tag", "a"),
            ("x-tag", "b"),
        ],
    );
    assert_eq!(input.method, "POST");
    assert_eq!(input.path, "/api/x");
    assert_eq!(input.route_id, "orders");
    assert_eq!(input.request_id, "req-1");
    assert_eq!(
        input.headers(),
        [
            ("x-tag".to_string(), "a".to_string()),
            ("x-tag".to_string(), "b".to_string())
        ]
    );
    assert_eq!(CREDENTIAL_HEADERS, ["authorization", "proxy-authorization", "cookie"]);
}
```

Create `crates/gateway-lua/tests/mutations.rs`:

```rust
//! Validation of what a plugin returns.

use gateway_lua::{
    HeaderMutation, MAX_MUTATIONS, MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation,
    is_protected, validate,
};

fn raw(op: &str, name: &str, values: Option<&[&str]>) -> RawMutation {
    RawMutation {
        op: op.into(),
        name: name.into(),
        values: values.map(|v| v.iter().map(|s| s.to_string()).collect()),
    }
}

#[test]
fn set_append_and_remove_are_accepted_and_names_lowercased() {
    let ok = validate(vec![
        raw("set", "X-Gateway", Some(&["zaaf"])),
        raw("append", "x-tag", Some(&["a", "b"])),
        raw("remove", "x-internal", None),
    ])
    .unwrap();
    assert_eq!(
        ok,
        vec![
            HeaderMutation { op: MutationOp::Set, name: "x-gateway".into(), values: vec!["zaaf".into()] },
            HeaderMutation { op: MutationOp::Append, name: "x-tag".into(), values: vec!["a".into(), "b".into()] },
            HeaderMutation { op: MutationOp::Remove, name: "x-internal".into(), values: vec![] },
        ]
    );
}

#[test]
fn protected_headers_are_refused() {
    for name in [
        "host", "Host", "content-length", "transfer-encoding", "connection", "keep-alive",
        "proxy-connection", "te", "trailer", "upgrade", "expect", "authorization",
        "proxy-authorization", "cookie", "forwarded", "x-forwarded-for", "X-Forwarded-Proto",
        "x-forwarded-anything", "x-real-ip", "x-request-id",
    ] {
        assert!(is_protected(name), "{name}");
        for op in ["set", "append"] {
            assert_eq!(
                validate(vec![raw(op, name, Some(&["v"]))]),
                Err(OutputError("mutation targets a protected header")),
                "{op} {name}"
            );
        }
        assert!(validate(vec![raw("remove", name, None)]).is_err(), "remove {name}");
    }
    assert!(!is_protected("x-gateway"));
}

#[test]
fn values_with_control_or_non_ascii_bytes_are_refused() {
    for value in ["a\r\nx-evil: 1", "a\nb", "a\rb", "a\0b", "a\u{7f}", "caf\u{e9}", "\u{1}"] {
        assert!(validate(vec![raw("set", "x-v", Some(&[value]))]).is_err(), "{value:?}");
    }
    assert!(validate(vec![raw("set", "x-v", Some(&["a b\tc ~!"]))]).is_ok());
}

#[test]
fn invalid_names_ops_and_shapes_are_refused() {
    for name in ["", "x y", ":authority", "x:y", "x\r\n", "é"] {
        assert!(validate(vec![raw("set", name, Some(&["v"]))]).is_err(), "{name:?}");
    }
    assert!(validate(vec![raw("replace", "x-a", Some(&["v"]))]).is_err());
    assert!(validate(vec![raw("set", "x-a", None)]).is_err());
    assert!(validate(vec![raw("set", "x-a", Some(&[]))]).is_err());
    assert!(validate(vec![raw("remove", "x-a", Some(&["v"]))]).is_err());
    let long_name = "x".repeat(129);
    assert!(validate(vec![raw("set", &long_name, Some(&["v"]))]).is_err());
}

#[test]
fn counts_and_sizes_are_bounded() {
    let many: Vec<_> = (0..=MAX_MUTATIONS).map(|i| raw("set", &format!("x-{i}"), Some(&["v"]))).collect();
    assert!(validate(many).is_err());
    let values: Vec<&str> = vec!["v"; MAX_VALUES_PER_MUTATION + 1];
    assert!(validate(vec![raw("set", "x-a", Some(&values))]).is_err());
    let long_value = "v".repeat(4097);
    assert!(validate(vec![raw("set", "x-a", Some(&[&long_value]))]).is_err());
    // 5 x 4000 bytes > 16 KiB in total.
    let chunk = "v".repeat(4000);
    let big: Vec<_> = (0..5).map(|i| raw("set", &format!("x-{i}"), Some(&[chunk.as_str()]))).collect();
    assert!(validate(big).is_err());
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-lua`
Expected: FAIL to compile — `gateway_lua` has no `PluginInput`, `validate`, … (the library has no source yet; create an empty `src/lib.rs` first if cargo refuses to parse the package).

- [ ] **Step 4: Implement**

Create `crates/gateway-lua/src/lib.rs`:

```rust
//! Bounded Lua 5.4 header plugins (SDK `gateway.lua/v1`).
//!
//! Plugins are trusted administrator code, but every invocation still runs
//! on a dedicated thread pool with a bounded queue, a fresh environment, an
//! instruction budget, a deadline and a memory limit, and its output is a
//! validated list of request-header mutations. No Pingora types appear here.

mod input;
mod output;

pub use input::{CREDENTIAL_HEADERS, PluginInput};
pub use output::{
    HeaderMutation, MAX_MUTATION_BYTES, MAX_MUTATIONS, MAX_NAME_BYTES, MAX_VALUE_BYTES,
    MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation, is_protected, validate,
};
```

Create `crates/gateway-lua/src/input.rs`:

```rust
//! What a plugin may see of a request.

/// Request headers never shown to a plugin.
pub const CREDENTIAL_HEADERS: [&str; 3] = ["authorization", "proxy-authorization", "cookie"];

/// The allow-listed view of one request: method, path without the query,
/// route and request ids, and every header except the credential headers.
/// Header names are lowercase; repeated headers keep every value in order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginInput {
    pub method: String,
    pub path: String,
    pub route_id: String,
    pub request_id: String,
    headers: Vec<(String, String)>,
}

impl PluginInput {
    pub fn new<'a>(
        method: &str,
        path: &str,
        route_id: &str,
        request_id: &str,
        headers: impl IntoIterator<Item = (&'a str, &'a str)>,
    ) -> Self {
        let path = path.split('?').next().unwrap_or("/");
        let headers = headers
            .into_iter()
            .map(|(name, value)| (name.to_ascii_lowercase(), value.to_string()))
            .filter(|(name, _)| !CREDENTIAL_HEADERS.contains(&name.as_str()))
            .collect();
        Self {
            method: method.to_string(),
            path: path.to_string(),
            route_id: route_id.to_string(),
            request_id: request_id.to_string(),
            headers,
        }
    }

    pub fn headers(&self) -> &[(String, String)] {
        &self.headers
    }
}
```

Create `crates/gateway-lua/src/output.rs`:

```rust
//! Validation of a plugin's `request_header_mutations`.

pub const MAX_MUTATIONS: usize = 32;
pub const MAX_VALUES_PER_MUTATION: usize = 16;
pub const MAX_NAME_BYTES: usize = 128;
pub const MAX_VALUE_BYTES: usize = 4096;
/// Total bytes of names and values across one plugin's mutations.
pub const MAX_MUTATION_BYTES: usize = 16 * 1024;

/// Headers a plugin may never set, append or remove: framing, routing,
/// identity, credentials and gateway-owned headers. Every `x-forwarded-*`
/// header is protected too (see `is_protected`).
const PROTECTED: [&str; 16] = [
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-connection",
    "te",
    "trailer",
    "upgrade",
    "expect",
    "authorization",
    "proxy-authorization",
    "cookie",
    "forwarded",
    "x-real-ip",
    "x-request-id",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MutationOp {
    /// Replace every value of the header.
    Set,
    /// Add values after the existing ones.
    Append,
    /// Delete the header.
    Remove,
}

/// One validated mutation. `name` is lowercase; `values` is empty for
/// `Remove` and has 1..=16 entries otherwise.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HeaderMutation {
    pub op: MutationOp,
    pub name: String,
    pub values: Vec<String>,
}

/// A mutation as the script returned it, before validation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RawMutation {
    pub op: String,
    pub name: String,
    pub values: Option<Vec<String>>,
}

/// Why a plugin's output was refused. The message is fixed text: it never
/// contains a header name or value from the output.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OutputError(pub &'static str);

/// True for headers a plugin may not touch.
pub fn is_protected(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    PROTECTED.contains(&name.as_str()) || name.starts_with("x-forwarded-")
}

/// Turns raw mutations into validated ones, refusing the whole output on the
/// first problem.
pub fn validate(raw: Vec<RawMutation>) -> Result<Vec<HeaderMutation>, OutputError> {
    if raw.len() > MAX_MUTATIONS {
        return Err(OutputError("too many header mutations"));
    }
    let mut total = 0usize;
    let mut out = Vec::with_capacity(raw.len());
    for m in raw {
        let op = match m.op.as_str() {
            "set" => MutationOp::Set,
            "append" => MutationOp::Append,
            "remove" => MutationOp::Remove,
            _ => return Err(OutputError("mutation op must be set, append or remove")),
        };
        if m.name.is_empty() || m.name.len() > MAX_NAME_BYTES || !m.name.bytes().all(is_tchar) {
            return Err(OutputError("mutation name is not a valid header name"));
        }
        let name = m.name.to_ascii_lowercase();
        if is_protected(&name) {
            return Err(OutputError("mutation targets a protected header"));
        }
        let values = match (op, m.values) {
            (MutationOp::Remove, None) => Vec::new(),
            (MutationOp::Remove, Some(_)) => {
                return Err(OutputError("remove mutations take no values"));
            }
            (_, None) => return Err(OutputError("set and append mutations need values")),
            (_, Some(values)) => {
                if values.is_empty() || values.len() > MAX_VALUES_PER_MUTATION {
                    return Err(OutputError("mutation has too few or too many values"));
                }
                for v in &values {
                    if v.len() > MAX_VALUE_BYTES || !v.bytes().all(is_value_byte) {
                        return Err(OutputError(
                            "mutation value is too long or has forbidden characters",
                        ));
                    }
                }
                values
            }
        };
        total += name.len() + values.iter().map(String::len).sum::<usize>();
        if total > MAX_MUTATION_BYTES {
            return Err(OutputError("header mutations are too large in total"));
        }
        out.push(HeaderMutation { op, name, values });
    }
    Ok(out)
}

/// RFC 9110 token characters.
fn is_tchar(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)
}

/// Visible ASCII, space and tab. CR, LF, NUL, other controls, DEL and
/// non-ASCII bytes are refused.
fn is_value_byte(b: u8) -> bool {
    b == b'\t' || (0x20..0x7f).contains(&b)
}
```

- [ ] **Step 5: Run the tests and checks**

```bash
cargo test -p gateway-lua
cargo fmt --all
cargo clippy -p gateway-lua --all-targets -- -D warnings
```

Expected: `input` 1 passed, `mutations` 5 passed; clippy clean. Then `cargo build --workspace` once (updates `Cargo.lock` with the new member) and `cargo test --workspace --locked`.

- [ ] **Step 6: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-lua
git commit -m "Add gateway-lua crate with plugin input and header mutation validation

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 2: Manifests, the config-schema subset and bundle loading

**Files:**
- Modify: `Cargo.toml`, `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/lib.rs`
- Create: `crates/gateway-lua/src/manifest.rs`, `crates/gateway-lua/src/schema.rs`, `crates/gateway-lua/src/bundle.rs`, `crates/gateway-lua/src/sandbox.rs`
- Test: `crates/gateway-lua/tests/common/mod.rs`, `crates/gateway-lua/tests/bundles.rs`

**Interfaces:**
- Consumes: Task 1 exports.
- Produces: `Manifest { id, version, sdk_version, entrypoint, hooks, capabilities, limits: Limits, config_schema: Map<String, Value> }` with `Manifest::parse(bytes: &[u8], bundle: &str) -> Result<Manifest, String>`; `Limits { max_instructions: u64, max_memory_bytes: u64, max_execution_ms: u64 }` (`Copy`); constants `MAX_INSTRUCTIONS = 100_000`, `MAX_MEMORY_BYTES = 8 * 1024 * 1024`, `MIN_MEMORY_BYTES = 64 * 1024`, `MAX_EXECUTION_MS = 10`; `Bundle { pub manifest: Manifest, pub source: String, pub fingerprint: u64 }` with `fn id(&self) -> &str`; `BundleErrorKind { Unavailable, Invalid }`; `BundleError { pub kind, pub message: String }`; `resolve_root(root: &Path) -> Result<PathBuf, BundleError>`; `load_bundle(root: &Path, bundle: &str) -> Result<Bundle, BundleError>`; `check_config(bundle: &Bundle, config: &Map<String, Value>) -> Result<(), (String, String)>` (message, pointer inside the config); constants `MAX_MANIFEST_BYTES = 64 * 1024`, `MAX_SCRIPT_BYTES = 256 * 1024`, `MAX_CONFIG_BYTES = 64 * 1024`. Crate-private: `sandbox::compile_check(name: &str, source: &str, limits: Limits) -> mlua::Result<()>`.

- [ ] **Step 1: Add the Lua dependency**

In `Cargo.toml` `[workspace.dependencies]` add (before `openssl`):

```toml
mlua = { version = "=0.12.3", features = ["lua54", "vendored", "send"] }
```

In `crates/gateway-lua/Cargo.toml` under `[dependencies]`:

```toml
mlua.workspace = true
serde.workspace = true
serde_json.workspace = true
```

- [ ] **Step 2: Write the failing tests**

Create `crates/gateway-lua/tests/common/mod.rs`:

```rust
//! Shared helpers: throwaway bundle directories.
#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde_json::{Value, json};

/// A directory under the system temp dir, removed on drop.
pub struct TempDir(PathBuf);

impl TempDir {
    pub fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "gateway-lua-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&path).unwrap();
        Self(path)
    }

    pub fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// A valid manifest for bundle `id` with the maximum limits and an
/// accept-anything object config schema.
pub fn manifest(id: &str) -> Value {
    json!({
        "id": id,
        "version": "0.1.0",
        "sdk_version": "gateway.lua/v1",
        "entrypoint": "plugin.lua",
        "hooks": ["before_upstream"],
        "capabilities": ["request.headers.write"],
        "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608, "max_execution_ms": 10},
        "config_schema": {"type": "object"}
    })
}

pub fn write_bundle(root: &Path, id: &str, manifest: &Value, script: &str) {
    let dir = root.join(id);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("manifest.json"), serde_json::to_vec(manifest).unwrap()).unwrap();
    std::fs::write(dir.join("plugin.lua"), script).unwrap();
}
```

Create `crates/gateway-lua/tests/bundles.rs`:

```rust
//! Loading bundles from the plugin root.

mod common;

use common::{TempDir, manifest, write_bundle};
use gateway_lua::{BundleErrorKind, check_config, load_bundle, resolve_root};
use serde_json::{Map, Value, json};

const SCRIPT: &str = "return { before_upstream = function() return {} end }";

fn load(dir: &TempDir, id: &str) -> Result<gateway_lua::Bundle, gateway_lua::BundleError> {
    load_bundle(&resolve_root(dir.path()).unwrap(), id)
}

fn kind(dir: &TempDir, id: &str) -> BundleErrorKind {
    load(dir, id).expect_err("load must fail").kind
}

#[test]
fn a_valid_bundle_loads_with_a_stable_fingerprint() {
    let dir = TempDir::new();
    write_bundle(dir.path(), "add-header", &manifest("add-header"), SCRIPT);
    let a = load(&dir, "add-header").unwrap();
    let b = load(&dir, "add-header").unwrap();
    assert_eq!(a.id(), "add-header");
    assert_eq!(a.fingerprint, b.fingerprint);
    write_bundle(dir.path(), "add-header", &manifest("add-header"), &format!("{SCRIPT}\n"));
    assert_ne!(load(&dir, "add-header").unwrap().fingerprint, a.fingerprint);
}

#[test]
fn missing_files_are_unavailable() {
    let dir = TempDir::new();
    assert_eq!(kind(&dir, "absent"), BundleErrorKind::Unavailable);
    write_bundle(dir.path(), "p", &manifest("p"), SCRIPT);
    std::fs::remove_file(dir.path().join("p/plugin.lua")).unwrap();
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Unavailable);
    std::fs::remove_file(dir.path().join("p/manifest.json")).unwrap();
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Unavailable);
    let missing = dir.path().join("nope");
    assert_eq!(resolve_root(&missing).unwrap_err().kind, BundleErrorKind::Unavailable);
    std::fs::write(dir.path().join("file"), "x").unwrap();
    assert_eq!(resolve_root(&dir.path().join("file")).unwrap_err().kind, BundleErrorKind::Invalid);
}

#[test]
fn bad_manifests_are_invalid() {
    let cases: Vec<(&str, Value)> = vec![
        ("id", json!("other")),
        ("version", json!("1.0")),
        ("sdk_version", json!("gateway.lua/v2")),
        ("entrypoint", json!("main.lua")),
        ("hooks", json!(["after_upstream"])),
        ("capabilities", json!(["request.body.write"])),
        ("limits", json!({"max_instructions": 100001, "max_memory_bytes": 8388608, "max_execution_ms": 10})),
        ("limits", json!({"max_instructions": 1, "max_memory_bytes": 1024, "max_execution_ms": 10})),
        ("limits", json!({"max_instructions": 1, "max_memory_bytes": 65536, "max_execution_ms": 11})),
        ("config_schema", json!({"type": "object", "patternProperties": {}})),
        ("config_schema", json!({"$ref": "#/x"})),
        ("unknown", json!(true)),
    ];
    for (field, value) in cases {
        let dir = TempDir::new();
        let mut m = manifest("p");
        m[field] = value;
        write_bundle(dir.path(), "p", &m, SCRIPT);
        let error = load(&dir, "p").expect_err(field);
        assert_eq!(error.kind, BundleErrorKind::Invalid, "{field}");
    }
    let dir = TempDir::new();
    write_bundle(dir.path(), "p", &manifest("p"), SCRIPT);
    std::fs::write(dir.path().join("p/manifest.json"), "{not json").unwrap();
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Invalid);
}

#[test]
fn scripts_that_do_not_compile_or_are_too_large_are_invalid() {
    for script in ["return {", "\u{1b}Lua\u{54}\u{0}", "local = 1"] {
        let dir = TempDir::new();
        write_bundle(dir.path(), "p", &manifest("p"), script);
        let error = load(&dir, "p").unwrap_err();
        assert_eq!(error.kind, BundleErrorKind::Invalid, "{script:?}");
        assert!(!error.message.contains(script), "{}", error.message);
    }
    let dir = TempDir::new();
    write_bundle(dir.path(), "p", &manifest("p"), &"-".repeat(256 * 1024 + 1));
    assert_eq!(kind(&dir, "p"), BundleErrorKind::Invalid);
}

#[cfg(unix)]
#[test]
fn symbolic_links_inside_the_root_are_refused() {
    use std::os::unix::fs::symlink;
    let outside = TempDir::new();
    write_bundle(outside.path(), "p", &manifest("p"), SCRIPT);
    let root = TempDir::new();
    symlink(outside.path().join("p"), root.path().join("p")).unwrap();
    assert_eq!(kind(&root, "p"), BundleErrorKind::Invalid);

    let root = TempDir::new();
    write_bundle(root.path(), "q", &manifest("q"), SCRIPT);
    std::fs::remove_file(root.path().join("q/plugin.lua")).unwrap();
    symlink(outside.path().join("p/plugin.lua"), root.path().join("q/plugin.lua")).unwrap();
    assert_eq!(kind(&root, "q"), BundleErrorKind::Invalid);

    // The root itself may be a link (operators point it at a release dir).
    let parent = TempDir::new();
    symlink(outside.path(), parent.path().join("current")).unwrap();
    assert!(load_bundle(&resolve_root(&parent.path().join("current")).unwrap(), "p").is_ok());
}

#[test]
fn plugin_config_is_checked_against_the_schema() {
    let dir = TempDir::new();
    let mut m = manifest("p");
    m["config_schema"] = json!({
        "type": "object",
        "properties": {
            "value": {"type": "string", "minLength": 1, "maxLength": 8},
            "mode": {"enum": ["a", "b"]},
            "n": {"type": "integer", "minimum": 1, "maximum": 3},
            "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 2}
        },
        "required": ["value"],
        "additionalProperties": false
    });
    write_bundle(dir.path(), "p", &m, SCRIPT);
    let bundle = load(&dir, "p").unwrap();
    let config = |v: Value| -> Map<String, Value> { v.as_object().unwrap().clone() };
    assert!(check_config(&bundle, &config(json!({"value": "ok", "mode": "a", "n": 2, "tags": ["x"]}))).is_ok());
    let pointer = |v: Value| check_config(&bundle, &config(v)).unwrap_err().1;
    assert_eq!(pointer(json!({})), "/value");
    assert_eq!(pointer(json!({"value": ""})), "/value");
    assert_eq!(pointer(json!({"value": "123456789"})), "/value");
    assert_eq!(pointer(json!({"value": "ok", "extra": 1})), "/extra");
    assert_eq!(pointer(json!({"value": "ok", "mode": "c"})), "/mode");
    assert_eq!(pointer(json!({"value": "ok", "n": 4})), "/n");
    assert_eq!(pointer(json!({"value": "ok", "n": 1.5})), "/n");
    assert_eq!(pointer(json!({"value": "ok", "tags": ["x", 1]})), "/tags/1");
    assert_eq!(pointer(json!({"value": "ok", "tags": ["x", "y", "z"]})), "/tags");
    let message = check_config(&bundle, &config(json!({"value": "secret-value-xyz"}))).unwrap_err().0;
    assert!(!message.contains("secret"), "{message}");

    let loose = load(&{
        let d = TempDir::new();
        write_bundle(d.path(), "p", &manifest("p"), SCRIPT);
        d
    }, "p");
    // (the TempDir above is dropped after loading; the bundle is in memory)
    let big = config(json!({"blob": "x".repeat(70 * 1024)}));
    assert!(check_config(&loose.unwrap(), &big).is_err());
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-lua --test bundles`
Expected: FAIL to compile — `load_bundle`, `resolve_root`, `check_config`, `BundleErrorKind` are not defined.

- [ ] **Step 4: Implement**

Create `crates/gateway-lua/src/manifest.rs`:

```rust
//! The bundle manifest (`contracts/config/lua-plugin-v1.schema.json`).

use serde::Deserialize;
use serde_json::{Map, Value};

use crate::schema;

/// Ceilings from the manifest schema; a manifest may only lower them.
pub const MAX_INSTRUCTIONS: u64 = 100_000;
pub const MAX_MEMORY_BYTES: u64 = 8 * 1024 * 1024;
pub const MIN_MEMORY_BYTES: u64 = 64 * 1024;
pub const MAX_EXECUTION_MS: u64 = 10;

pub const SDK_VERSION: &str = "gateway.lua/v1";
pub const ENTRYPOINT: &str = "plugin.lua";
pub const HOOK_BEFORE_UPSTREAM: &str = "before_upstream";
pub const CAPABILITY_HEADERS_WRITE: &str = "request.headers.write";

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Manifest {
    pub id: String,
    pub version: String,
    pub sdk_version: String,
    pub entrypoint: String,
    pub hooks: Vec<String>,
    pub capabilities: Vec<String>,
    pub limits: Limits,
    pub config_schema: Map<String, Value>,
}

/// Per-invocation budget declared by the bundle.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    pub max_instructions: u64,
    pub max_memory_bytes: u64,
    pub max_execution_ms: u64,
}

impl Manifest {
    /// Parses and checks a manifest for the bundle directory `bundle`.
    /// Messages name the offending field, never its value.
    pub fn parse(bytes: &[u8], bundle: &str) -> Result<Self, String> {
        let manifest: Manifest = serde_json::from_slice(bytes)
            .map_err(|_| "manifest.json is not a valid plugin manifest".to_string())?;
        manifest.check(bundle)?;
        Ok(manifest)
    }

    fn check(&self, bundle: &str) -> Result<(), String> {
        if self.id != bundle {
            return Err("manifest id must equal the bundle directory name".into());
        }
        if !is_semver(&self.version) {
            return Err("manifest version must be MAJOR.MINOR.PATCH".into());
        }
        if self.sdk_version != SDK_VERSION {
            return Err(format!("manifest sdk_version must be {SDK_VERSION}"));
        }
        if self.entrypoint != ENTRYPOINT {
            return Err(format!("manifest entrypoint must be {ENTRYPOINT}"));
        }
        if self.hooks != [HOOK_BEFORE_UPSTREAM] {
            return Err(format!("manifest hooks must be [\"{HOOK_BEFORE_UPSTREAM}\"]"));
        }
        if self.capabilities != [CAPABILITY_HEADERS_WRITE] {
            return Err(format!(
                "manifest capabilities must be [\"{CAPABILITY_HEADERS_WRITE}\"]"
            ));
        }
        let l = self.limits;
        if !(1..=MAX_INSTRUCTIONS).contains(&l.max_instructions)
            || !(MIN_MEMORY_BYTES..=MAX_MEMORY_BYTES).contains(&l.max_memory_bytes)
            || !(1..=MAX_EXECUTION_MS).contains(&l.max_execution_ms)
        {
            return Err("manifest limits are outside the allowed range".into());
        }
        schema::check_schema(&self.config_schema)
    }
}

fn is_semver(v: &str) -> bool {
    let parts: Vec<&str> = v.split('.').collect();
    parts.len() == 3
        && parts
            .iter()
            .all(|p| !p.is_empty() && p.len() <= 9 && p.bytes().all(|b| b.is_ascii_digit()))
}
```

Create `crates/gateway-lua/src/schema.rs`:

```rust
//! The JSON Schema subset a manifest's `config_schema` may use. Anything
//! outside it is refused, so a plugin's config is never accepted against a
//! schema the gateway only partly understood.
//!
//! Supported keywords: `type` (one of object, string, integer, number,
//! boolean, array), `properties`, `required`, `additionalProperties`
//! (boolean), `minLength`, `maxLength`, `minimum`, `maximum`, `enum`,
//! `items`, `minItems`, `maxItems`, plus the annotations `title`,
//! `description` and `$comment`.

use serde_json::{Map, Value};

const MAX_SCHEMA_DEPTH: usize = 16;

const TYPES: [&str; 6] = ["object", "string", "integer", "number", "boolean", "array"];

/// Refuses a schema that uses anything outside the subset.
pub fn check_schema(schema: &Map<String, Value>) -> Result<(), String> {
    check_node(schema, 0)
}

fn check_node(schema: &Map<String, Value>, depth: usize) -> Result<(), String> {
    let bad = || Err("manifest config_schema uses an unsupported JSON Schema feature".to_string());
    if depth > MAX_SCHEMA_DEPTH {
        return bad();
    }
    for (key, value) in schema {
        let ok = match key.as_str() {
            "type" => value.as_str().is_some_and(|t| TYPES.contains(&t)),
            "properties" => match value.as_object() {
                Some(props) => {
                    for sub in props.values() {
                        match sub.as_object() {
                            Some(sub) => check_node(sub, depth + 1)?,
                            None => return bad(),
                        }
                    }
                    true
                }
                None => false,
            },
            "items" => match value.as_object() {
                Some(sub) => {
                    check_node(sub, depth + 1)?;
                    true
                }
                None => false,
            },
            "required" => value
                .as_array()
                .is_some_and(|a| a.iter().all(Value::is_string)),
            "additionalProperties" => value.is_boolean(),
            "minLength" | "maxLength" | "minItems" | "maxItems" => value.is_u64(),
            "minimum" | "maximum" => value.is_number(),
            "enum" => value.as_array().is_some_and(|a| !a.is_empty()),
            "title" | "description" | "$comment" => value.is_string(),
            _ => false,
        };
        if !ok {
            return bad();
        }
    }
    Ok(())
}

/// Checks `value` against a schema already accepted by `check_schema`.
/// On failure returns the RFC 6901 pointer of the offending location inside
/// the value (`""` for the root); never the value itself.
pub fn validate(schema: &Map<String, Value>, value: &Value) -> Result<(), String> {
    validate_at(schema, value, String::new())
}

fn validate_at(schema: &Map<String, Value>, value: &Value, at: String) -> Result<(), String> {
    let fail = || Err(at.clone());
    if let Some(t) = schema.get("type").and_then(Value::as_str) {
        let ok = match t {
            "object" => value.is_object(),
            "string" => value.is_string(),
            "integer" => value.is_i64() || value.is_u64(),
            "number" => value.is_number(),
            "boolean" => value.is_boolean(),
            "array" => value.is_array(),
            _ => false,
        };
        if !ok {
            return fail();
        }
    }
    if let Some(options) = schema.get("enum").and_then(Value::as_array)
        && !options.contains(value)
    {
        return fail();
    }
    if let Some(s) = value.as_str() {
        let len = s.chars().count() as u64;
        if schema.get("minLength").and_then(Value::as_u64).is_some_and(|m| len < m)
            || schema.get("maxLength").and_then(Value::as_u64).is_some_and(|m| len > m)
        {
            return fail();
        }
    }
    if let Some(n) = value.as_f64()
        && (schema.get("minimum").and_then(Value::as_f64).is_some_and(|m| n < m)
            || schema.get("maximum").and_then(Value::as_f64).is_some_and(|m| n > m))
    {
        return fail();
    }
    if let Some(items) = value.as_array() {
        let len = items.len() as u64;
        if schema.get("minItems").and_then(Value::as_u64).is_some_and(|m| len < m)
            || schema.get("maxItems").and_then(Value::as_u64).is_some_and(|m| len > m)
        {
            return fail();
        }
        if let Some(item_schema) = schema.get("items").and_then(Value::as_object) {
            for (i, item) in items.iter().enumerate() {
                validate_at(item_schema, item, format!("{at}/{i}"))?;
            }
        }
    }
    if let Some(object) = value.as_object() {
        let props = schema.get("properties").and_then(Value::as_object);
        if let Some(required) = schema.get("required").and_then(Value::as_array) {
            for name in required.iter().filter_map(Value::as_str) {
                if !object.contains_key(name) {
                    return Err(format!("{at}/{}", escape(name)));
                }
            }
        }
        for (name, member) in object {
            let pointer = format!("{at}/{}", escape(name));
            match props.and_then(|p| p.get(name)).and_then(Value::as_object) {
                Some(sub) => validate_at(sub, member, pointer)?,
                None if schema.get("additionalProperties") == Some(&Value::Bool(false)) => {
                    return Err(pointer);
                }
                None => {}
            }
        }
    }
    Ok(())
}

fn escape(token: &str) -> String {
    token.replace('~', "~0").replace('/', "~1")
}
```

Create `crates/gateway-lua/src/sandbox.rs` (Task 4 replaces it with the full version):

```rust
//! Lua states for plugin bundles.

use mlua::chunk::ChunkMode;
use mlua::{Function, Lua, LuaOptions, StdLib};

use crate::manifest::Limits;

/// Libraries opened in each state. `coroutine`, `io`, `os`, `package` and
/// `debug` are never opened.
fn libs() -> StdLib {
    StdLib::STRING | StdLib::TABLE | StdLib::MATH | StdLib::UTF8
}

fn new_lua(limits: Limits) -> mlua::Result<Lua> {
    let lua = Lua::new_with(libs(), LuaOptions::new())?;
    lua.set_memory_limit(limits.max_memory_bytes as usize)?;
    Ok(lua)
}

fn compile(lua: &Lua, name: &str, source: &str) -> mlua::Result<Function> {
    lua.load(source)
        .set_name(format!("={name}"))
        .set_mode(ChunkMode::Text)
        .into_function()
}

/// Load-time check: the script compiles as Lua 5.4 text (bytecode refused).
pub(crate) fn compile_check(name: &str, source: &str, limits: Limits) -> mlua::Result<()> {
    let lua = new_lua(limits)?;
    compile(&lua, name, source).map(|_| ())
}
```

Create `crates/gateway-lua/src/bundle.rs`:

```rust
//! Loading a plugin bundle from `plugin_root/<bundle>/`.

use std::collections::hash_map::DefaultHasher;
use std::fs::{self, File};
use std::hash::{Hash, Hasher};
use std::io::{self, Read};
use std::path::{Path, PathBuf};

use serde_json::{Map, Value};

use crate::manifest::{ENTRYPOINT, Manifest};
use crate::{sandbox, schema};

pub const MANIFEST_FILE: &str = "manifest.json";
/// Largest manifest and script the loader reads.
pub const MAX_MANIFEST_BYTES: u64 = 64 * 1024;
pub const MAX_SCRIPT_BYTES: u64 = 256 * 1024;
/// Largest plugin `config` object, serialised.
pub const MAX_CONFIG_BYTES: usize = 64 * 1024;

/// A bundle that passed every load-time check and compiles.
#[derive(Debug, Clone)]
pub struct Bundle {
    pub manifest: Manifest,
    pub source: String,
    /// Hash of the manifest and script bytes. Together with the id it tells
    /// whether two loads saw the same bundle (reload can keep unchanged ones).
    pub fingerprint: u64,
}

impl Bundle {
    pub fn id(&self) -> &str {
        &self.manifest.id
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BundleErrorKind {
    /// A file or directory is missing or unreadable (I/O).
    Unavailable,
    /// The bundle exists but is not acceptable (configuration).
    Invalid,
}

/// Why a bundle could not be loaded. `message` names files and fields, never
/// their contents.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BundleError {
    pub kind: BundleErrorKind,
    pub message: String,
}

impl BundleError {
    fn unavailable(message: impl Into<String>) -> Self {
        Self {
            kind: BundleErrorKind::Unavailable,
            message: message.into(),
        }
    }

    fn invalid(message: impl Into<String>) -> Self {
        Self {
            kind: BundleErrorKind::Invalid,
            message: message.into(),
        }
    }
}

/// Canonicalises the configured plugin root. Must be an existing directory.
pub fn resolve_root(root: &Path) -> Result<PathBuf, BundleError> {
    let canonical = fs::canonicalize(root).map_err(|e| {
        BundleError::unavailable(format!("plugin_root cannot be opened: {}", e.kind()))
    })?;
    if !canonical.is_dir() {
        return Err(BundleError::invalid("plugin_root is not a directory"));
    }
    Ok(canonical)
}

/// Loads `root/<bundle>/manifest.json` and `plugin.lua` (`root` from
/// `resolve_root`). Inside the root nothing may be a symbolic link, so the
/// files read are always the ones under the root.
pub fn load_bundle(root: &Path, bundle: &str) -> Result<Bundle, BundleError> {
    if !is_identifier(bundle) {
        return Err(BundleError::invalid("bundle name is not a valid identifier"));
    }
    let dir = root.join(bundle);
    let meta = fs::symlink_metadata(&dir).map_err(|e| {
        BundleError::unavailable(format!("bundle directory cannot be opened: {}", e.kind()))
    })?;
    if meta.file_type().is_symlink() {
        return Err(BundleError::invalid(
            "bundle directory is a symbolic link; links are not followed inside plugin_root",
        ));
    }
    if !meta.is_dir() {
        return Err(BundleError::invalid("bundle path is not a directory"));
    }
    let manifest_bytes = read_regular(&dir.join(MANIFEST_FILE), MAX_MANIFEST_BYTES)?;
    let manifest = Manifest::parse(&manifest_bytes, bundle).map_err(BundleError::invalid)?;
    let script = read_regular(&dir.join(ENTRYPOINT), MAX_SCRIPT_BYTES)?;
    let source = String::from_utf8(script)
        .map_err(|_| BundleError::invalid(format!("{ENTRYPOINT} is not UTF-8 text")))?;
    sandbox::compile_check(bundle, &source, manifest.limits)
        .map_err(|_| BundleError::invalid(format!("{ENTRYPOINT} does not compile")))?;
    let mut hasher = DefaultHasher::new();
    manifest_bytes.hash(&mut hasher);
    source.hash(&mut hasher);
    Ok(Bundle {
        manifest,
        source,
        fingerprint: hasher.finish(),
    })
}

/// Checks a plugin's `config` against its bundle's `config_schema` and size
/// limit. On failure returns a message and the pointer inside the config.
pub fn check_config(bundle: &Bundle, config: &Map<String, Value>) -> Result<(), (String, String)> {
    let size = serde_json::to_vec(config).map(|b| b.len()).unwrap_or(usize::MAX);
    if size > MAX_CONFIG_BYTES {
        return Err((
            format!("plugin config is larger than {MAX_CONFIG_BYTES} bytes"),
            String::new(),
        ));
    }
    schema::validate(&bundle.manifest.config_schema, &Value::Object(config.clone())).map_err(
        |pointer| {
            (
                "plugin config does not match the bundle's config_schema".into(),
                pointer,
            )
        },
    )
}

fn read_regular(path: &Path, limit: u64) -> Result<Vec<u8>, BundleError> {
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("file")
        .to_string();
    let meta = fs::symlink_metadata(path)
        .map_err(|e| BundleError::unavailable(format!("{name} cannot be opened: {}", e.kind())))?;
    if meta.file_type().is_symlink() {
        return Err(BundleError::invalid(format!(
            "{name} is a symbolic link; links are not followed inside plugin_root"
        )));
    }
    if !meta.is_file() {
        return Err(BundleError::invalid(format!("{name} is not a regular file")));
    }
    let read =
        |e: io::Error| BundleError::unavailable(format!("{name} cannot be read: {}", e.kind()));
    let mut bytes = Vec::new();
    File::open(path)
        .map_err(read)?
        .take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(read)?;
    if bytes.len() as u64 > limit {
        return Err(BundleError::invalid(format!("{name} is larger than {limit} bytes")));
    }
    Ok(bytes)
}

fn is_identifier(s: &str) -> bool {
    let mut chars = s.chars();
    matches!(chars.next(), Some('a'..='z'))
        && s.len() <= 63
        && chars.all(|c| matches!(c, 'a'..='z' | '0'..='9' | '-'))
}
```

Replace `crates/gateway-lua/src/lib.rs`:

```rust
//! Bounded Lua 5.4 header plugins (SDK `gateway.lua/v1`).
//!
//! Plugins are trusted administrator code, but every invocation still runs
//! on a dedicated thread pool with a bounded queue, a fresh environment, an
//! instruction budget, a deadline and a memory limit, and its output is a
//! validated list of request-header mutations. No Pingora types appear here.

mod bundle;
mod input;
mod manifest;
mod output;
mod sandbox;
mod schema;

pub use bundle::{
    Bundle, BundleError, BundleErrorKind, MAX_CONFIG_BYTES, MAX_MANIFEST_BYTES, MAX_SCRIPT_BYTES,
    check_config, load_bundle, resolve_root,
};
pub use input::{CREDENTIAL_HEADERS, PluginInput};
pub use manifest::{
    Limits, MAX_EXECUTION_MS, MAX_INSTRUCTIONS, MAX_MEMORY_BYTES, MIN_MEMORY_BYTES, Manifest,
};
pub use output::{
    HeaderMutation, MAX_MUTATION_BYTES, MAX_MUTATIONS, MAX_NAME_BYTES, MAX_VALUE_BYTES,
    MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation, is_protected, validate,
};
```

- [ ] **Step 5: Run the tests and checks**

```bash
cargo build --workspace          # first build compiles vendored Lua and updates Cargo.lock
cargo test -p gateway-lua
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
```

Expected: `bundles` 6 passed (5 on non-Unix), `input` 1, `mutations` 5; clippy clean. `git diff Cargo.lock` adds only `gateway-lua`'s deps (`mlua`, `mlua-sys`, `lua-src`, `luajit-src`, `rustc-hash`, `maybe-dangling`, `either`, `which` and their already-present transitive crates); report anything else.

- [ ] **Step 6: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-lua
git commit -m "Load and check Lua plugin bundles and their config schemas

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 3: Bounded worker pool

**Files:**
- Create: `crates/gateway-lua/src/pool.rs` (tests inside, `#[cfg(test)]`)
- Modify: `crates/gateway-lua/src/lib.rs`

**Interfaces:**
- Consumes: nothing.
- Produces (crate-private): `trait Worker<J>: Send + 'static { fn run(&mut self, job: J); fn expire(&mut self, job: J); }`; `Pool<J>` with `Pool::start<W: Worker<J>>(name: &str, workers: Vec<W>, capacity: usize, queue_timeout: Duration) -> io::Result<Pool<J>>` (threads named `{name}-{i}`) and `fn submit(&self, job: J) -> Result<(), J>` (never blocks; returns the job when the queue is full or closed); `Drop` closes the queue, lets queued jobs be delivered (run, or expired when late) and joins the threads.

- [ ] **Step 1: Write the failing tests**

Create `crates/gateway-lua/src/pool.rs` containing only the test module below (the implementation comes in Step 3, above it):

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::mpsc::{Sender, channel};

    /// A job that announces it started, optionally blocks until released,
    /// then reports how it ended.
    struct Job {
        started: Option<Sender<()>>,
        release: Option<Receiver<()>>,
        done: Sender<&'static str>,
        panic: bool,
    }

    struct TestWorker;

    impl Worker<Job> for TestWorker {
        fn run(&mut self, job: Job) {
            if let Some(started) = job.started {
                let _ = started.send(());
            }
            if let Some(release) = job.release {
                let _ = release.recv();
            }
            if job.panic {
                panic!("job panicked");
            }
            let _ = job.done.send("ran");
        }

        fn expire(&mut self, job: Job) {
            let _ = job.done.send("expired");
        }
    }

    fn quick(done: &Sender<&'static str>) -> Job {
        Job { started: None, release: None, done: done.clone(), panic: false }
    }

    /// A job that blocks its worker; returns (job, started, release).
    fn blocking(done: &Sender<&'static str>) -> (Job, Receiver<()>, Sender<()>) {
        let (started_tx, started_rx) = channel();
        let (release_tx, release_rx) = channel();
        let job = Job {
            started: Some(started_tx),
            release: Some(release_rx),
            done: done.clone(),
            panic: false,
        };
        (job, started_rx, release_tx)
    }

    #[test]
    fn a_full_queue_hands_the_job_back() {
        let pool = Pool::start("t", vec![TestWorker], 1, Duration::from_secs(60)).unwrap();
        let (done, results) = channel();
        let (running, started, release) = blocking(&done);
        assert!(pool.submit(running).is_ok());
        started.recv().unwrap(); // the only worker is now busy and the queue empty
        assert!(pool.submit(quick(&done)).is_ok(), "one job fits in the queue");
        assert!(pool.submit(quick(&done)).is_err(), "a second waiting job is refused");
        release.send(()).unwrap();
        assert_eq!(results.recv().unwrap(), "ran");
        assert_eq!(results.recv().unwrap(), "ran");
    }

    #[test]
    fn a_job_that_waited_too_long_is_expired_not_run() {
        let pool = Pool::start("t", vec![TestWorker], 4, Duration::from_millis(20)).unwrap();
        let (done, results) = channel();
        let (blocker, started, release) = blocking(&done);
        assert!(pool.submit(blocker).is_ok());
        started.recv().unwrap();
        assert!(pool.submit(quick(&done)).is_ok());
        std::thread::sleep(Duration::from_millis(100)); // longer than the 20 ms queue timeout
        release.send(()).unwrap();
        assert_eq!(results.recv().unwrap(), "ran");
        assert_eq!(results.recv().unwrap(), "expired");
    }

    #[test]
    fn a_panicking_job_does_not_kill_the_worker() {
        let pool = Pool::start("t", vec![TestWorker], 4, Duration::from_secs(60)).unwrap();
        let (done, results) = channel();
        let (failed_tx, failed_rx) = channel::<&'static str>();
        let panicking = Job { started: None, release: None, done: failed_tx, panic: true };
        assert!(pool.submit(panicking).is_ok());
        assert!(pool.submit(quick(&done)).is_ok());
        assert_eq!(results.recv().unwrap(), "ran");
        assert!(failed_rx.recv().is_err(), "the panicked job's reply channel is dropped");
    }

    #[test]
    fn dropping_the_pool_delivers_queued_jobs_and_joins() {
        let (done, results) = channel();
        {
            let pool = Pool::start("t", vec![TestWorker, TestWorker], 8, Duration::from_secs(60)).unwrap();
            for _ in 0..5 {
                assert!(pool.submit(quick(&done)).is_ok());
            }
        }
        drop(done);
        assert_eq!(results.iter().count(), 5);
    }
}
```

In `crates/gateway-lua/src/lib.rs` add, after `mod output;`:

```rust
// Used by the executor (next task); only the pool's own tests use it now.
#[cfg_attr(not(test), allow(dead_code))]
mod pool;
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test -p gateway-lua --lib pool`
Expected: FAIL to compile — `Pool`, `Worker`, `Receiver`, `Duration` not found in `super`.

- [ ] **Step 3: Implement**

Put this above the test module in `crates/gateway-lua/src/pool.rs`:

```rust
//! A fixed set of worker threads behind one bounded queue.
//!
//! `submit` never blocks: a full queue hands the job straight back. A job
//! that waited longer than the queue timeout is expired instead of run. On
//! drop the queue closes, queued jobs are still delivered (run or expired),
//! and the threads are joined.

use std::io;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::mpsc::{Receiver, SyncSender, TrySendError, sync_channel};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

pub(crate) trait Worker<J>: Send + 'static {
    /// Runs a job that was picked up in time.
    fn run(&mut self, job: J);
    /// Answers a job that waited longer than the queue timeout.
    fn expire(&mut self, job: J);
}

struct Queued<J> {
    job: J,
    enqueued: Instant,
}

pub(crate) struct Pool<J> {
    sender: Option<SyncSender<Queued<J>>>,
    threads: Vec<JoinHandle<()>>,
}

impl<J: Send + 'static> Pool<J> {
    /// One thread per worker, named `{name}-{index}`. `capacity` is the
    /// number of jobs that may wait; it must be at least 1.
    pub(crate) fn start<W: Worker<J>>(
        name: &str,
        workers: Vec<W>,
        capacity: usize,
        queue_timeout: Duration,
    ) -> io::Result<Self> {
        let (sender, receiver) = sync_channel::<Queued<J>>(capacity.max(1));
        let receiver = Arc::new(Mutex::new(receiver));
        let mut pool = Self {
            sender: Some(sender),
            threads: Vec::with_capacity(workers.len()),
        };
        for (i, worker) in workers.into_iter().enumerate() {
            let receiver = Arc::clone(&receiver);
            let handle = std::thread::Builder::new()
                .name(format!("{name}-{i}"))
                .spawn(move || work(worker, &receiver, queue_timeout))?;
            pool.threads.push(handle);
        }
        Ok(pool)
    }

    /// Queues `job`, or returns it when the queue is full or closed.
    pub(crate) fn submit(&self, job: J) -> Result<(), J> {
        let Some(sender) = &self.sender else {
            return Err(job);
        };
        let queued = Queued {
            job,
            enqueued: Instant::now(),
        };
        match sender.try_send(queued) {
            Ok(()) => Ok(()),
            Err(TrySendError::Full(q) | TrySendError::Disconnected(q)) => Err(q.job),
        }
    }
}

impl<J> Drop for Pool<J> {
    fn drop(&mut self) {
        self.sender.take();
        for handle in self.threads.drain(..) {
            let _ = handle.join();
        }
    }
}

fn work<J, W: Worker<J>>(mut worker: W, receiver: &Mutex<Receiver<Queued<J>>>, timeout: Duration) {
    loop {
        // Only the thread holding the lock waits in `recv`; the others wait
        // for the lock. Either way an idle worker takes the next job.
        let next = receiver.lock().unwrap_or_else(|e| e.into_inner()).recv();
        let Ok(queued) = next else {
            return; // queue closed and drained
        };
        if queued.enqueued.elapsed() > timeout {
            worker.expire(queued.job);
            continue;
        }
        // A panicking job drops its reply channel (the caller sees a
        // failure); the worker thread itself keeps serving.
        let _ = catch_unwind(AssertUnwindSafe(|| worker.run(queued.job)));
    }
}
```

- [ ] **Step 4: Run the tests and checks**

```bash
cargo test -p gateway-lua --lib
cargo fmt --all
cargo clippy -p gateway-lua --all-targets --locked -- -D warnings
```

Expected: 4 passed (the panic test prints one `job panicked` panic message to stderr; that is expected); clippy clean.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-lua/src/pool.rs crates/gateway-lua/src/lib.rs
git commit -m "Add a bounded worker pool for the Lua executor

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 4: Sandboxed invocation and the executor

**Files:**
- Modify: `Cargo.toml`, `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/lib.rs`, `crates/gateway-lua/src/sandbox.rs` (replace)
- Create: `crates/gateway-lua/src/executor.rs`
- Test: `crates/gateway-lua/tests/common/mod.rs` (replace), `crates/gateway-lua/tests/budgets.rs`, `crates/gateway-lua/tests/isolation.rs`, `crates/gateway-lua/tests/mutations.rs` (extend)

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces: `ExecutorConfig { pub threads: usize, pub queue_capacity: usize, pub queue_timeout: Duration }`; `LuaExecutor::start(config: ExecutorConfig, bundles: &[Bundle]) -> Result<LuaExecutor, String>` (threads `lua-0`…; one Lua state per bundle per thread); `LuaExecutor::call(&self, bundle: usize, input: PluginInput, config: Arc<serde_json::Value>) -> PluginCall` (never blocks; `bundle` indexes `bundles`); `LuaExecutor::shutdown(self)` (drains queued and running calls, joins; blocking); `PluginCall::result(self) -> impl Future<Output = Result<Vec<HeaderMutation>, PluginFailure>>` and `PluginCall::blocking_result(self)` (outside async runtimes only); `PluginFailure { Overloaded, Budget, Error, InvalidOutput(OutputError) }` (`Copy`, `PartialEq`).

- [ ] **Step 1: Add the async reply dependency**

In `Cargo.toml` `[workspace.dependencies]` add (after `serde_path_to_error`):

```toml
tokio = { version = "1", default-features = false, features = ["sync"] }
```

In `crates/gateway-lua/Cargo.toml` add `tokio.workspace = true` under `[dependencies]`.

- [ ] **Step 2: Write the failing tests**

Replace `crates/gateway-lua/tests/common/mod.rs`:

```rust
//! Shared helpers: throwaway bundle directories and a one-bundle executor.
#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

use gateway_lua::{
    Bundle, ExecutorConfig, HeaderMutation, LuaExecutor, PluginFailure, PluginInput, load_bundle,
    resolve_root,
};
use serde_json::{Value, json};

/// A directory under the system temp dir, removed on drop.
pub struct TempDir(PathBuf);

impl TempDir {
    pub fn new() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "gateway-lua-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir_all(&path).unwrap();
        Self(path)
    }

    pub fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// A valid manifest for bundle `id` with the maximum limits and an
/// accept-anything object config schema.
pub fn manifest(id: &str) -> Value {
    json!({
        "id": id,
        "version": "0.1.0",
        "sdk_version": "gateway.lua/v1",
        "entrypoint": "plugin.lua",
        "hooks": ["before_upstream"],
        "capabilities": ["request.headers.write"],
        "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608, "max_execution_ms": 10},
        "config_schema": {"type": "object"}
    })
}

pub fn write_bundle(root: &Path, id: &str, manifest: &Value, script: &str) {
    let dir = root.join(id);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("manifest.json"), serde_json::to_vec(manifest).unwrap()).unwrap();
    std::fs::write(dir.join("plugin.lua"), script).unwrap();
}

/// Loads one bundle with the default manifest and `script`.
pub fn bundle(script: &str) -> Bundle {
    let dir = TempDir::new();
    write_bundle(dir.path(), "p", &manifest("p"), script);
    load_bundle(&resolve_root(dir.path()).unwrap(), "p").unwrap()
}

pub fn executor(script: &str, threads: usize, queue_capacity: usize) -> LuaExecutor {
    let config = ExecutorConfig {
        threads,
        queue_capacity,
        queue_timeout: Duration::from_secs(5),
    };
    LuaExecutor::start(config, &[bundle(script)]).unwrap()
}

pub fn input() -> PluginInput {
    PluginInput::new(
        "GET",
        "/api/orders?secret=1",
        "orders",
        "req-1",
        [
            ("Accept", "application/json"),
            ("x-tag", "a"),
            ("x-tag", "b"),
            ("Authorization", "Bearer secret-token"),
            ("cookie", "session=secret"),
            ("proxy-authorization", "Basic secret"),
        ],
    )
}

pub fn run(executor: &LuaExecutor, config: Value) -> Result<Vec<HeaderMutation>, PluginFailure> {
    executor.call(0, input(), Arc::new(config)).blocking_result()
}

/// Runs `script` once on a fresh one-thread executor with `{}` as config.
pub fn run_once(script: &str) -> Result<Vec<HeaderMutation>, PluginFailure> {
    run(&executor(script, 1, 4), json!({}))
}

/// A script whose before_upstream sets `x-out` to the string `expr`
/// evaluates to (in Lua, with `ctx` and `config` in scope).
pub fn set_out(expr: &str) -> String {
    format!(
        "return {{ before_upstream = function(ctx, config)\n  return {{ request_header_mutations = {{ {{ op = \"set\", name = \"x-out\", values = {{ {expr} }} }} }} }}\nend }}\n"
    )
}

/// The single value of the single mutation.
pub fn out(result: Result<Vec<HeaderMutation>, PluginFailure>) -> String {
    let mutations = result.expect("plugin call succeeded");
    assert_eq!(mutations.len(), 1, "{mutations:?}");
    mutations[0].values.join(",")
}
```

Create `crates/gateway-lua/tests/budgets.rs`:

```rust
//! Budgets, failures and saturation of the executor.

mod common;

use std::sync::Arc;
use std::time::Duration;

use common::{executor, input, out, run, set_out};
use gateway_lua::{ExecutorConfig, LuaExecutor, PluginFailure};
use serde_json::json;

const OK: &str = "return { before_upstream = function(ctx, config) return {} end }";

/// After any failure, the same single worker must still serve a normal call.
fn fails_then_recovers(script: &str) -> PluginFailure {
    let bad = executor(script, 1, 4);
    let failure = run(&bad, json!({})).expect_err("the call must fail");
    let healthy = executor(OK, 1, 4);
    assert_eq!(run(&healthy, json!({})), Ok(vec![]));
    // And the failing bundle's worker answers again (with the same failure).
    assert_eq!(run(&bad, json!({})), Err(failure));
    failure
}

#[test]
fn an_infinite_loop_hits_the_instruction_budget() {
    let script = "return { before_upstream = function() while true do end end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Budget);
}

#[test]
fn a_loop_in_the_chunk_body_hits_the_budget_too() {
    assert_eq!(fails_then_recovers("while true do end"), PluginFailure::Budget);
}

#[test]
fn unbounded_recursion_fails_and_the_worker_survives() {
    let script = "local function f(n) return f(n + 1) + 1 end\n\
                  return { before_upstream = function() return f(1) end }";
    let failure = fails_then_recovers(script);
    assert!(matches!(failure, PluginFailure::Budget | PluginFailure::Error), "{failure:?}");
}

#[test]
fn memory_pressure_hits_the_memory_limit() {
    // Few instructions, a lot of memory: string.rep runs in C.
    let script = "return { before_upstream = function()\n\
                    local t = {}\n\
                    for i = 1, 100 do t[i] = string.rep('x', 1048576) end\n\
                  end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Budget);
}

#[test]
fn slow_native_calls_hit_the_deadline() {
    // Each iteration is a handful of VM instructions around a large C call,
    // so the 10 ms deadline ends it long before 100 000 instructions.
    let script = "return { before_upstream = function()\n\
                    while true do local s = string.rep('x', 65536) end\n\
                  end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Budget);
}

#[test]
fn a_script_error_is_an_error_not_a_budget_failure() {
    let script = "return { before_upstream = function() error('boom') end }";
    assert_eq!(fails_then_recovers(script), PluginFailure::Error);
}

#[test]
fn garbage_from_earlier_calls_does_not_accumulate() {
    // Each call allocates ~2 MiB (twice that while string.rep builds it) of an 8 MiB limit; without collection
    // between calls the third would fail.
    let script = set_out("(function() local s = string.rep('x', 2097152); return tostring(#s) end)()");
    let exec = executor(&script, 1, 4);
    for _ in 0..5 {
        assert_eq!(out(run(&exec, json!({}))), "2097152");
    }
}

#[test]
fn a_full_queue_answers_overloaded_without_running() {
    // One worker, one queue slot, calls that each take a while: of many calls
    // submitted at once, at most two can be accepted.
    let script = "return { before_upstream = function() while true do end end }";
    let exec = executor(script, 1, 1);
    let calls: Vec<_> = (0..20)
        .map(|_| exec.call(0, input(), Arc::new(json!({}))))
        .collect();
    let results: Vec<_> = calls.into_iter().map(|c| c.blocking_result()).collect();
    let overloaded = results.iter().filter(|r| **r == Err(PluginFailure::Overloaded)).count();
    assert!(overloaded >= 18, "{results:?}");
}

#[test]
fn calls_that_waited_past_the_queue_timeout_are_overloaded() {
    let script = "return { before_upstream = function() while true do end end }";
    let config = ExecutorConfig {
        threads: 1,
        queue_capacity: 64,
        queue_timeout: Duration::from_nanos(1),
    };
    let exec = LuaExecutor::start(config, &[common::bundle(script)]).unwrap();
    let calls: Vec<_> = (0..10)
        .map(|_| exec.call(0, input(), Arc::new(json!({}))))
        .collect();
    let results: Vec<_> = calls.into_iter().map(|c| c.blocking_result()).collect();
    // Every call waits at least a nanosecond in the queue.
    assert!(results.iter().all(|r| *r == Err(PluginFailure::Overloaded)), "{results:?}");
}

#[test]
fn shutdown_finishes_queued_calls() {
    let exec = executor(&set_out("'done'"), 2, 16);
    let calls: Vec<_> = (0..8)
        .map(|_| exec.call(0, input(), Arc::new(json!({}))))
        .collect();
    exec.shutdown();
    for call in calls {
        assert_eq!(out(call.blocking_result()), "done");
    }
}
```

Create `crates/gateway-lua/tests/isolation.rs`:

```rust
//! Each invocation gets a fresh environment and only the safe globals.

mod common;

use common::{executor, out, run, run_once, set_out};
use serde_json::json;

#[test]
fn globals_do_not_survive_between_invocations() {
    let script = "counter = (counter or 0) + 1\n".to_string() + &set_out("tostring(counter)");
    let exec = executor(&script, 1, 4);
    for _ in 0..3 {
        assert_eq!(out(run(&exec, json!({}))), "1");
    }
}

#[test]
fn changing_a_library_affects_only_this_invocation() {
    let script = "if string.upper == nil then error('string.upper leaked') end\n\
                  string.upper = nil\n\
                  table.concat = nil\n"
        .to_string()
        + &set_out("'ok'");
    let exec = executor(&script, 1, 4);
    for _ in 0..3 {
        assert_eq!(out(run(&exec, json!({}))), "ok");
    }
}

#[test]
fn unsafe_globals_are_absent() {
    let names = [
        "io", "os", "debug", "package", "require", "load", "loadfile", "dofile", "print",
        "collectgarbage", "getmetatable", "setmetatable", "pcall", "xpcall", "coroutine", "_G",
    ];
    let list = names.map(|n| format!("'{n}'")).join(", ");
    let expr = format!(
        "(function() local present = {{}} for _, n in ipairs({{ {list} }}) do if _ENV[n] ~= nil then present[#present + 1] = n end end if string.dump ~= nil then present[#present + 1] = 'string.dump' end return table.concat(present, ' ') .. '.' end)()"
    );
    assert_eq!(out(run_once(&set_out(&expr))), ".");
}

#[test]
fn the_input_hides_credentials_and_the_query() {
    let expr = "ctx.method .. ' ' .. ctx.path .. ' ' .. ctx.route_id .. ' ' .. ctx.request_id .. ' ' \
                .. tostring(ctx.headers.authorization) .. ' ' .. tostring(ctx.headers.cookie) .. ' ' \
                .. tostring(ctx.headers['proxy-authorization']) .. ' ' .. ctx.headers.accept[1] .. ' ' \
                .. table.concat(ctx.headers['x-tag'], '+')";
    assert_eq!(
        out(run_once(&set_out(expr))),
        "GET /api/orders orders req-1 nil nil nil application/json a+b"
    );
}

#[test]
fn the_plugin_config_is_passed_as_a_table() {
    let exec = executor(&set_out("config.value .. tostring(config.n) .. tostring(config.list[2])"), 1, 4);
    let result = run(&exec, json!({"value": "v", "n": 3, "list": [true, false]}));
    assert_eq!(out(result), "v3false");
}
```

In `crates/gateway-lua/tests/mutations.rs`, replace the `use` block at the top with:

```rust
mod common;

use common::{run_once, set_out};
use gateway_lua::{
    HeaderMutation, MAX_MUTATIONS, MAX_VALUES_PER_MUTATION, MutationOp, OutputError,
    PluginFailure, RawMutation, is_protected, validate,
};
```

and append:

```rust
fn invalid(script: &str) {
    let result = run_once(script);
    assert!(matches!(result, Err(PluginFailure::InvalidOutput(_))), "{result:?} for {script}");
}

#[test]
fn malformed_results_from_scripts_are_invalid_output() {
    invalid("return 42");
    invalid("return {}");
    invalid("return { before_upstream = 'not a function' }");
    invalid("return { before_upstream = function() return 'x' end }");
    invalid("return { before_upstream = function() return { action = 'reject' } end }");
    invalid("return { before_upstream = function() return { extra = true } end }");
    invalid("return { before_upstream = function() return { request_header_mutations = 'x' } end }");
    invalid("return { before_upstream = function() return { request_header_mutations = { [2] = {} } } end }");
    invalid("return { before_upstream = function() return { request_header_mutations = { { op = 'set', name = 'x-a', values = { 1 } } } } end }");
    invalid("return { before_upstream = function() return { request_header_mutations = { { op = 'set', name = 'x-a', values = { 'v' }, extra = 1 } } } end }");
    invalid(&set_out("'a\\r\\nb'"));
    invalid("return { before_upstream = function() return { request_header_mutations = { { op = 'set', name = 'host', values = { 'evil' } } } } end }");
}

#[test]
fn an_empty_result_and_explicit_continue_are_valid() {
    assert_eq!(run_once("return { before_upstream = function() return {} end }"), Ok(vec![]));
    assert_eq!(
        run_once("return { before_upstream = function() return { action = 'continue', request_header_mutations = {} } end }"),
        Ok(vec![])
    );
}
```

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test -p gateway-lua`
Expected: FAIL to compile — `ExecutorConfig`, `LuaExecutor`, `PluginFailure`, `PluginCall` are not defined.

- [ ] **Step 4: Implement**

Replace `crates/gateway-lua/src/sandbox.rs`:

```rust
//! One Lua state per bundle per worker thread, and one invocation.

use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};

use mlua::chunk::ChunkMode;
use mlua::{
    Error as LuaError, Function, HookTriggers, Lua, LuaOptions, StdLib, Table, Value, VmState,
};
use serde_json::Value as Json;

use crate::bundle::Bundle;
use crate::executor::PluginFailure;
use crate::input::PluginInput;
use crate::manifest::Limits;
use crate::output::{self, HeaderMutation, OutputError, RawMutation};

/// Libraries opened in each state. `coroutine`, `io`, `os`, `package` and
/// `debug` are never opened.
fn libs() -> StdLib {
    StdLib::STRING | StdLib::TABLE | StdLib::MATH | StdLib::UTF8
}

/// Base functions copied into every invocation's environment. Absent on
/// purpose: `load`, `dofile`, `loadfile`, `require`, `print`, `collectgarbage`,
/// `getmetatable`/`setmetatable` (string metatable, `__gc` finalisers) and
/// `pcall`/`xpcall` (a script could catch its own budget error and loop).
const BASE: [&str; 13] = [
    "assert", "error", "ipairs", "next", "pairs", "rawequal", "rawget", "rawlen", "rawset",
    "select", "tonumber", "tostring", "type",
];

/// Library tables copied (shallowly) into every environment, so a script
/// that replaces `string.upper` changes only its own copy.
const LIBRARIES: [&str; 4] = ["string", "table", "math", "utf8"];

/// Instructions between two budget checks.
const HOOK_STEP: u64 = 1000;

/// Deepest plugin `config` nesting turned into Lua tables.
const MAX_CONFIG_DEPTH: usize = 32;

fn new_lua(limits: Limits) -> mlua::Result<Lua> {
    let lua = Lua::new_with(libs(), LuaOptions::new())?;
    lua.set_memory_limit(limits.max_memory_bytes as usize)?;
    Ok(lua)
}

fn compile(lua: &Lua, name: &str, source: &str) -> mlua::Result<Function> {
    lua.load(source)
        .set_name(format!("={name}"))
        .set_mode(ChunkMode::Text)
        .into_function()
}

/// Load-time check: the script compiles as Lua 5.4 text (bytecode refused).
pub(crate) fn compile_check(name: &str, source: &str, limits: Limits) -> mlua::Result<()> {
    let lua = new_lua(limits)?;
    compile(&lua, name, source).map(|_| ())
}

pub(crate) struct PluginState {
    lua: Lua,
    chunk: Function,
    limits: Limits,
}

impl PluginState {
    pub(crate) fn new(bundle: &Bundle) -> mlua::Result<Self> {
        let limits = bundle.manifest.limits;
        let lua = new_lua(limits)?;
        let chunk = compile(&lua, bundle.id(), &bundle.source)?;
        Ok(Self { lua, chunk, limits })
    }

    /// Runs the chunk and its `before_upstream(input, config)` in a fresh
    /// environment under the bundle's budget, then validates the result.
    pub(crate) fn invoke(
        &self,
        input: &PluginInput,
        config: &Json,
    ) -> Result<Vec<HeaderMutation>, PluginFailure> {
        let exceeded = Arc::new(AtomicBool::new(false));
        let result = self.run(input, config, &exceeded);
        self.lua.remove_hook();
        // Leftovers of this invocation must not count against the next one.
        let _ = self.lua.gc_collect();
        match result {
            Ok(raw) => output::validate(raw).map_err(PluginFailure::InvalidOutput),
            Err(Failure::Lua(e)) if exceeded.load(Ordering::SeqCst) || is_memory(&e) => {
                Err(PluginFailure::Budget)
            }
            Err(Failure::Lua(_)) => Err(PluginFailure::Error),
            Err(Failure::Output(e)) => Err(PluginFailure::InvalidOutput(e)),
        }
    }

    fn run(
        &self,
        input: &PluginInput,
        config: &Json,
        exceeded: &Arc<AtomicBool>,
    ) -> Result<Vec<RawMutation>, Failure> {
        let lua = &self.lua;
        let env = environment(lua)?;
        self.chunk.set_environment(env)?;
        let step = HOOK_STEP.min(self.limits.max_instructions);
        let max_steps = self.limits.max_instructions.div_ceil(step);
        let deadline = Instant::now() + Duration::from_millis(self.limits.max_execution_ms);
        let steps = AtomicU64::new(0);
        let flag = Arc::clone(exceeded);
        lua.set_hook(
            HookTriggers::new().every_nth_instruction(step as u32),
            move |_, _| {
                let n = steps.fetch_add(1, Ordering::Relaxed) + 1;
                if n >= max_steps || Instant::now() >= deadline {
                    flag.store(true, Ordering::SeqCst);
                    return Err(LuaError::runtime("plugin budget exceeded"));
                }
                Ok(VmState::Continue)
            },
        )?;
        let module: Table = match self.chunk.call::<Value>(())? {
            Value::Table(t) => t,
            _ => return Err(Failure::Output(OutputError("plugin.lua must return a table"))),
        };
        let hook: Function = match module.raw_get::<Value>("before_upstream")? {
            Value::Function(f) => f,
            _ => return Err(Failure::Output(OutputError("plugin must define before_upstream"))),
        };
        let ctx = input_table(lua, input)?;
        let cfg = json_to_lua(lua, config, 0)?;
        let result = hook.call::<Value>((ctx, cfg))?;
        lua.remove_hook();
        parse_output(result)
    }
}

enum Failure {
    Lua(LuaError),
    Output(OutputError),
}

impl From<LuaError> for Failure {
    fn from(e: LuaError) -> Self {
        Failure::Lua(e)
    }
}

fn is_memory(e: &LuaError) -> bool {
    match e {
        LuaError::MemoryError(_) => true,
        LuaError::CallbackError { cause, .. } => is_memory(cause),
        _ => false,
    }
}

/// A fresh global table: safe base functions plus copies of the libraries.
fn environment(lua: &Lua) -> mlua::Result<Table> {
    let globals = lua.globals();
    let env = lua.create_table()?;
    for name in BASE {
        env.raw_set(name, globals.raw_get::<Value>(name)?)?;
    }
    for name in LIBRARIES {
        let original: Table = globals.raw_get(name)?;
        let copy = lua.create_table()?;
        for pair in original.pairs::<Value, Value>() {
            let (k, v) = pair?;
            copy.raw_set(k, v)?;
        }
        if name == "string" {
            copy.raw_set("dump", Value::Nil)?;
        }
        env.raw_set(name, copy)?;
    }
    Ok(env)
}

fn input_table(lua: &Lua, input: &PluginInput) -> mlua::Result<Table> {
    let ctx = lua.create_table()?;
    ctx.raw_set("method", input.method.as_str())?;
    ctx.raw_set("path", input.path.as_str())?;
    ctx.raw_set("route_id", input.route_id.as_str())?;
    ctx.raw_set("request_id", input.request_id.as_str())?;
    let headers = lua.create_table()?;
    for (name, value) in input.headers() {
        let list: Table = match headers.raw_get::<Value>(name.as_str())? {
            Value::Table(t) => t,
            _ => {
                let t = lua.create_table()?;
                headers.raw_set(name.as_str(), &t)?;
                t
            }
        };
        list.raw_push(value.as_str())?;
    }
    ctx.raw_set("headers", headers)?;
    Ok(ctx)
}

fn json_to_lua(lua: &Lua, value: &Json, depth: usize) -> mlua::Result<Value> {
    if depth > MAX_CONFIG_DEPTH {
        return Err(LuaError::runtime("plugin config is nested too deeply"));
    }
    Ok(match value {
        Json::Null => Value::Nil,
        Json::Bool(b) => Value::Boolean(*b),
        Json::Number(n) => match n.as_i64() {
            Some(i) => Value::Integer(i),
            None => Value::Number(n.as_f64().unwrap_or(f64::NAN)),
        },
        Json::String(s) => Value::String(lua.create_string(s)?),
        Json::Array(items) => {
            let t = lua.create_table()?;
            for item in items {
                t.raw_push(json_to_lua(lua, item, depth + 1)?)?;
            }
            Value::Table(t)
        }
        Json::Object(map) => {
            let t = lua.create_table()?;
            for (k, v) in map {
                t.raw_set(k.as_str(), json_to_lua(lua, v, depth + 1)?)?;
            }
            Value::Table(t)
        }
    })
}

/// Reads `{action?, request_header_mutations?}` strictly: unknown keys,
/// wrong types and non-sequence lists are refused.
fn parse_output(result: Value) -> Result<Vec<RawMutation>, Failure> {
    let bad = |m| Err(Failure::Output(OutputError(m)));
    let Value::Table(result) = result else {
        return bad("before_upstream must return a table");
    };
    let mut mutations = Vec::new();
    for pair in result.pairs::<Value, Value>() {
        let (key, value) = pair?;
        match key_str(&key).as_deref() {
            Some("action") => {
                if !matches!(&value, Value::String(s) if s.as_bytes().as_ref() == b"continue") {
                    return bad("action must be \"continue\"");
                }
            }
            Some("request_header_mutations") => {
                let Some(list) = sequence(&value)? else {
                    return bad("request_header_mutations must be a list");
                };
                for item in list {
                    mutations.push(parse_mutation(item)?);
                }
            }
            _ => return bad("result has an unknown key"),
        }
    }
    Ok(mutations)
}

fn parse_mutation(item: Value) -> Result<RawMutation, Failure> {
    let bad = |m| Err(Failure::Output(OutputError(m)));
    let Value::Table(t) = item else {
        return bad("each mutation must be a table");
    };
    let (mut op, mut name, mut values) = (None, None, None);
    for pair in t.pairs::<Value, Value>() {
        let (key, value) = pair?;
        match key_str(&key).as_deref() {
            Some("op") => op = text(&value),
            Some("name") => name = text(&value),
            Some("values") => {
                let Some(list) = sequence(&value)? else {
                    return bad("mutation values must be a list of strings");
                };
                let mut strings = Vec::with_capacity(list.len());
                for v in &list {
                    match text(v) {
                        Some(s) => strings.push(s),
                        None => return bad("mutation values must be a list of strings"),
                    }
                }
                values = Some(strings);
            }
            _ => return bad("mutation has an unknown key"),
        }
    }
    match (op, name) {
        (Some(op), Some(name)) => Ok(RawMutation { op, name, values }),
        _ => bad("mutation needs a string op and name"),
    }
}

fn key_str(key: &Value) -> Option<String> {
    match key {
        Value::String(s) => s.to_str().ok().map(|s| s.to_string()),
        _ => None,
    }
}

/// UTF-8 text of a Lua string; numbers are not coerced.
fn text(value: &Value) -> Option<String> {
    match value {
        Value::String(s) => s.to_str().ok().map(|s| s.to_string()),
        _ => None,
    }
}

/// The items of a table whose keys are exactly 1..=n; `None` otherwise.
fn sequence(value: &Value) -> Result<Option<Vec<Value>>, Failure> {
    let Value::Table(t) = value else {
        return Ok(None);
    };
    let mut items = Vec::new();
    let mut count = 0usize;
    for pair in t.pairs::<Value, Value>() {
        let (key, _) = pair?;
        if !matches!(key, Value::Integer(i) if i >= 1) {
            return Ok(None);
        }
        count += 1;
        if count > output::MAX_MUTATIONS * output::MAX_VALUES_PER_MUTATION {
            return Ok(None);
        }
    }
    for i in 1..=count {
        match t.raw_get::<Value>(i)? {
            Value::Nil => return Ok(None), // a hole: keys are not 1..=n
            v => items.push(v),
        }
    }
    Ok(Some(items))
}
```

Create `crates/gateway-lua/src/executor.rs`:

```rust
//! The plugin executor: a bounded pool of Lua worker threads.

use std::fmt;
use std::sync::Arc;
use std::time::Duration;

use serde_json::Value as Json;
use tokio::sync::oneshot;

use crate::bundle::Bundle;
use crate::input::PluginInput;
use crate::output::{HeaderMutation, OutputError};
use crate::pool::{Pool, Worker};
use crate::sandbox::PluginState;

/// Pool sizing from `spec.lua_executor`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ExecutorConfig {
    pub threads: usize,
    pub queue_capacity: usize,
    pub queue_timeout: Duration,
}

/// Why an invocation produced no mutations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PluginFailure {
    /// The queue was full, the call waited past the queue timeout, or the
    /// executor is shut down. The script did not run.
    Overloaded,
    /// The instruction budget, deadline or memory limit was hit.
    Budget,
    /// The script raised an error (or its worker failed).
    Error,
    /// The script returned something that is not a valid result.
    InvalidOutput(OutputError),
}

type CallResult = Result<Vec<HeaderMutation>, PluginFailure>;

struct Job {
    bundle: usize,
    input: PluginInput,
    config: Arc<Json>,
    reply: oneshot::Sender<CallResult>,
}

/// One worker: a Lua state for every bundle, used only by this thread.
struct LuaWorker {
    states: Vec<PluginState>,
}

impl Worker<Job> for LuaWorker {
    fn run(&mut self, job: Job) {
        let result = match self.states.get(job.bundle) {
            Some(state) => state.invoke(&job.input, &job.config),
            None => Err(PluginFailure::Error),
        };
        let _ = job.reply.send(result);
    }

    fn expire(&mut self, job: Job) {
        let _ = job.reply.send(Err(PluginFailure::Overloaded));
    }
}

/// Runs plugin invocations on dedicated threads. Request handlers never run
/// Lua themselves: they submit a call and await its result.
pub struct LuaExecutor {
    pool: Pool<Job>,
    bundles: usize,
}

impl fmt::Debug for LuaExecutor {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("LuaExecutor")
            .field("bundles", &self.bundles)
            .finish_non_exhaustive()
    }
}

impl LuaExecutor {
    /// Builds one Lua state per bundle for each of `config.threads` workers,
    /// then starts the threads (`lua-0`, `lua-1`, ...). Bundle indexes in
    /// `call` refer to positions in `bundles`.
    pub fn start(config: ExecutorConfig, bundles: &[Bundle]) -> Result<Self, String> {
        let mut workers = Vec::with_capacity(config.threads);
        for _ in 0..config.threads.max(1) {
            let states = bundles
                .iter()
                .map(PluginState::new)
                .collect::<mlua::Result<Vec<_>>>()
                .map_err(|_| "a plugin bundle could not be prepared".to_string())?;
            workers.push(LuaWorker { states });
        }
        let pool = Pool::start("lua", workers, config.queue_capacity, config.queue_timeout)
            .map_err(|e| format!("cannot start the Lua executor: {}", e.kind()))?;
        Ok(Self {
            pool,
            bundles: bundles.len(),
        })
    }

    /// Closes the queue, lets queued and running invocations finish (each is
    /// bounded by its budget), then joins the threads. Dropping the executor
    /// does the same; this makes the wait explicit. Blocking: do not call it
    /// on an async runtime thread.
    pub fn shutdown(self) {
        drop(self);
    }

    /// Queues one invocation. Never blocks; a full queue makes the returned
    /// call fail with `Overloaded` without running anything.
    pub fn call(&self, bundle: usize, input: PluginInput, config: Arc<Json>) -> PluginCall {
        let (reply, receiver) = oneshot::channel();
        let job = Job {
            bundle,
            input,
            config,
            reply,
        };
        match self.pool.submit(job) {
            Ok(()) => PluginCall(Some(receiver)),
            Err(_) => PluginCall(None),
        }
    }
}

/// A submitted invocation.
pub struct PluginCall(Option<oneshot::Receiver<CallResult>>);

impl PluginCall {
    /// Waits for the worker's answer without blocking the async runtime.
    pub async fn result(self) -> CallResult {
        match self.0 {
            Some(receiver) => receiver.await.unwrap_or(Err(PluginFailure::Error)),
            None => Err(PluginFailure::Overloaded),
        }
    }

    /// Blocking variant for threads outside an async runtime (tests, tools).
    pub fn blocking_result(self) -> CallResult {
        match self.0 {
            Some(receiver) => receiver.blocking_recv().unwrap_or(Err(PluginFailure::Error)),
            None => Err(PluginFailure::Overloaded),
        }
    }
}
```

Replace `crates/gateway-lua/src/lib.rs` (final version; the `pool` attribute from Task 3 is gone):

```rust
//! Bounded Lua 5.4 header plugins (SDK `gateway.lua/v1`).
//!
//! Plugins are trusted administrator code, but every invocation still runs
//! on a dedicated thread pool with a bounded queue, a fresh environment, an
//! instruction budget, a deadline and a memory limit, and its output is a
//! validated list of request-header mutations. No Pingora types appear here.

mod bundle;
mod executor;
mod input;
mod manifest;
mod output;
mod pool;
mod sandbox;
mod schema;

pub use bundle::{
    Bundle, BundleError, BundleErrorKind, MAX_CONFIG_BYTES, MAX_MANIFEST_BYTES, MAX_SCRIPT_BYTES,
    check_config, load_bundle, resolve_root,
};
pub use executor::{ExecutorConfig, LuaExecutor, PluginCall, PluginFailure};
pub use input::{CREDENTIAL_HEADERS, PluginInput};
pub use manifest::{
    Limits, MAX_EXECUTION_MS, MAX_INSTRUCTIONS, MAX_MEMORY_BYTES, MIN_MEMORY_BYTES, Manifest,
};
pub use output::{
    HeaderMutation, MAX_MUTATION_BYTES, MAX_MUTATIONS, MAX_NAME_BYTES, MAX_VALUE_BYTES,
    MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation, is_protected, validate,
};
```

- [ ] **Step 5: Run the tests, checks, and prove the tests bite**

```bash
cargo test -p gateway-lua
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
```

Expected: `budgets` 10, `isolation` 5, `mutations` 7, `bundles` 6, `input` 1, lib 4 passed; clippy clean. Then, temporarily (do not commit), replace `self.chunk.set_environment(env)?;` with `let _ = env;` in `sandbox.rs` and run `cargo test -p gateway-lua --test isolation`: `globals_do_not_survive_between_invocations`, `changing_a_library_affects_only_this_invocation` and `unsafe_globals_are_absent` must FAIL. Restore the line and re-run: all pass. Record both outputs in the report.

- [ ] **Step 6: Commit**

```bash
git add Cargo.toml Cargo.lock crates/gateway-lua
git commit -m "Run Lua plugins in a sandbox with budgets on a bounded executor

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 5: Plugins on the request path

**Files:**
- Modify: `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/snapshot.rs`, `crates/gateway-runtime/src/capability.rs`, `crates/gateway-runtime/src/proxy.rs`, `apps/gatewayd/src/serve.rs`
- Create: `crates/gateway-runtime/src/plugin_step.rs`, `plugins/lua/add-header/manifest.json`, `plugins/lua/add-header/plugin.lua`
- Test: `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs`, unit test in `plugin_step.rs`

**Interfaces:**
- Consumes: `gateway_lua` (Task 4 exports); `gateway_config::{CompiledConfig, CompiledRoute, Problem}`; existing `Snapshot::prepare`, `respond`, `RequestCtx`.
- Produces: `gateway_runtime::{PluginSet, PLUGIN_INVALID, PLUGIN_UNAVAILABLE}`; `PluginSet::prepare(config: &CompiledConfig, config_dir: &Path) -> Result<Option<PluginSet>, Problem>`, `PluginSet::bundles(&self) -> &[(String, u64)]`, `PluginSet::shutdown(self)`; `Snapshot::with_plugins(self, plugins: Option<Arc<PluginSet>>) -> Snapshot`, `Snapshot::plugins(&self) -> Option<&PluginSet>`. Crate-private: `plugin_step::run(plugins, route, request, request_id).await -> Result<Vec<HeaderMutation>, (u16, &'static str)>`, `plugin_step::apply(request: &mut RequestHeader, mutations: &[HeaderMutation]) -> pingora::Result<()>`.

- [ ] **Step 1: Write the failing tests**

In `crates/gateway-runtime/tests/runtime.rs`, replace the test `policies_and_plugins_on_routes_are_refused` with:

```rust
#[test]
fn policies_on_routes_are_refused() {
    let lua = unavailable_capabilities(&compile(&example("gateway-lua.json")));
    assert!(lua.iter().all(|p| p.code == CAPABILITY_UNAVAILABLE));
    assert_eq!(pointers(&lua), ["/spec/routes/0/policy_ids"]);
}

#[test]
fn plugins_on_routes_are_servable_and_only_unbound_plugins_warn() {
    let mut doc = example("gateway-lua.json");
    doc["spec"]["routes"][0]["policy_ids"] = json!([]);
    doc["spec"]["policies"] = json!([]);
    let config = compile(&doc);
    assert!(unavailable_capabilities(&config).is_empty());
    assert!(!pointers(&startup_warnings(&config)).contains(&"/spec/plugins/0"));

    doc["spec"]["routes"][0]["plugin_ids"] = json!([]);
    let unbound = startup_warnings(&compile(&doc));
    assert!(pointers(&unbound).contains(&"/spec/plugins/0"));
}
```

In `apps/gatewayd/tests/serve_cli.rs`, replace the test `serve_refuses_lua_plugins` with:

```rust
/// The Lua example without its policy, with `plugin_root` set to `root`.
fn lua_config(root: &str) -> Value {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-lua.json")).unwrap()).unwrap();
    doc["spec"]["routes"][0]["policy_ids"] = json!([]);
    doc["spec"]["policies"] = json!([]);
    doc["spec"]["plugin_root"] = json!(root);
    doc
}

fn repo_plugins() -> String {
    format!("{}/../../plugins/lua", env!("CARGO_MANIFEST_DIR"))
}

#[test]
fn serve_reports_a_missing_plugin_root_before_binding() {
    let path = temp_config("lua-missing-root.json", &lua_config("no-such-plugins"));
    let out = gatewayd_with_timeout(&["serve", "--config", path.to_str().unwrap(), "--output", "json"]);
    assert_eq!(out.status.code(), Some(3));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "PLUGIN_UNAVAILABLE");
    assert_eq!(error["pointer"], "/spec/plugin_root");
    assert!(!error["message"].as_str().unwrap().contains("no-such-plugins"));
}

#[test]
fn serve_checks_plugin_config_against_the_bundle_schema() {
    let mut doc = lua_config(&repo_plugins());
    doc["spec"]["plugins"][0]["config"] = json!({ "value": "" });
    let path = temp_config("lua-bad-config.json", &doc);
    let out = gatewayd_with_timeout(&["serve", "--config", path.to_str().unwrap(), "--output", "json"]);
    assert_eq!(out.status.code(), Some(1));
    let error = &stdout_json(&out)["errors"][0];
    assert_eq!(error["code"], "PLUGIN_INVALID");
    assert_eq!(error["pointer"], "/spec/plugins/0/config/value");
}
```

Create the example bundle (needed by the second CLI test and by `examples/standalone/gateway-lua.json`).

`plugins/lua/add-header/manifest.json`:

```json
{
  "id": "add-header",
  "version": "0.1.0",
  "sdk_version": "gateway.lua/v1",
  "entrypoint": "plugin.lua",
  "hooks": ["before_upstream"],
  "capabilities": ["request.headers.write"],
  "limits": {
    "max_instructions": 100000,
    "max_memory_bytes": 8388608,
    "max_execution_ms": 10
  },
  "config_schema": {
    "type": "object",
    "properties": {
      "value": { "type": "string", "minLength": 1, "maxLength": 128 }
    },
    "required": ["value"],
    "additionalProperties": false
  }
}
```

`plugins/lua/add-header/plugin.lua`:

```lua
-- Sets the `x-gateway` request header to the configured value.
-- SDK gateway.lua/v1: `ctx` holds method, path (no query), route_id,
-- request_id and headers (lowercase name -> list of values, credential
-- headers removed); `config` is the plugin's `config` object.
return {
    before_upstream = function(ctx, config)
        return {
            request_header_mutations = {
                { op = "set", name = "x-gateway", values = { config.value } },
            },
        }
    end,
}
```

- [ ] **Step 2: Run them to verify they fail**

```bash
cargo test -p gateway-runtime --test runtime plugins_on_routes
cargo test -p gatewayd --test serve_cli plugin
```

Expected: the runtime test FAILS (`/spec/routes/0/plugin_ids` is still refused); both CLI tests FAIL (exit 1 with `CAPABILITY_UNAVAILABLE` instead of `PLUGIN_UNAVAILABLE`/`PLUGIN_INVALID`).

- [ ] **Step 3: Implement**

In `crates/gateway-runtime/Cargo.toml` add `gateway-lua.workspace = true` after `gateway-config.workspace = true`.

Create `crates/gateway-runtime/src/plugin_step.rs`:

```rust
//! Lua plugins on the request path: loading the bound bundles at startup and
//! running a route's plugins after routing (and after the policy step).

use std::collections::HashMap;
use std::fmt;
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use gateway_config::{CompiledConfig, CompiledRoute, Problem};
use gateway_lua::{
    Bundle, BundleError, BundleErrorKind, ExecutorConfig, HeaderMutation, LuaExecutor,
    MutationOp, PluginFailure, PluginInput, check_config, load_bundle, resolve_root,
};
use pingora::http::RequestHeader;

/// A bundle or plugin config is not acceptable (exit 1).
pub const PLUGIN_INVALID: &str = "PLUGIN_INVALID";
/// A bundle file or the plugin root cannot be read, or the executor cannot
/// start (exit 3).
pub const PLUGIN_UNAVAILABLE: &str = "PLUGIN_UNAVAILABLE";

/// The plugins bound by one configuration's routes, with their executor.
/// Built by `prepare` before it is published with a snapshot, so a later
/// reload can prepare a new set while the old one keeps serving.
pub struct PluginSet {
    executor: LuaExecutor,
    plugins: HashMap<String, BoundPlugin>,
    /// `(bundle id, fingerprint)` in executor index order.
    bundles: Vec<(String, u64)>,
}

struct BoundPlugin {
    bundle: usize,
    config: Arc<serde_json::Value>,
}

impl fmt::Debug for PluginSet {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PluginSet")
            .field("plugins", &self.plugins.len())
            .field("bundles", &self.bundles)
            .finish_non_exhaustive()
    }
}

impl PluginSet {
    /// Loads every plugin that a route binds: resolves `plugin_root` against
    /// `config_dir` (the configuration file's directory), loads each bundle
    /// once, checks each plugin's config against its bundle schema, and
    /// starts the executor from `lua_executor`. `Ok(None)` when no route
    /// binds a plugin. Blocking: call before serving.
    pub fn prepare(config: &CompiledConfig, config_dir: &Path) -> Result<Option<Self>, Problem> {
        let spec = &config.native.spec;
        let bound: Vec<usize> = spec
            .plugins
            .iter()
            .enumerate()
            .filter(|(_, p)| config.routes.iter().any(|r| r.plugin_ids.contains(&p.id)))
            .map(|(i, _)| i)
            .collect();
        if bound.is_empty() {
            return Ok(None);
        }
        let root = spec.plugin_root.as_deref().ok_or_else(|| {
            Problem::new(PLUGIN_INVALID, "/spec/plugin_root", "required when plugins are bound")
        })?;
        let root = resolve_root(&config_dir.join(root))
            .map_err(|e| problem(e, "/spec/plugin_root".into()))?;

        let mut bundles: Vec<Bundle> = Vec::new();
        let mut by_name: HashMap<String, usize> = HashMap::new();
        let mut plugins = HashMap::new();
        for i in bound {
            let plugin = &spec.plugins[i];
            let index = match by_name.get(&plugin.bundle) {
                Some(&index) => index,
                None => {
                    let bundle = load_bundle(&root, &plugin.bundle)
                        .map_err(|e| problem(e, format!("/spec/plugins/{i}/bundle")))?;
                    bundles.push(bundle);
                    by_name.insert(plugin.bundle.clone(), bundles.len() - 1);
                    bundles.len() - 1
                }
            };
            check_config(&bundles[index], &plugin.config).map_err(|(message, pointer)| {
                Problem::new(PLUGIN_INVALID, format!("/spec/plugins/{i}/config{pointer}"), message)
            })?;
            plugins.insert(
                plugin.id.clone(),
                BoundPlugin {
                    bundle: index,
                    config: Arc::new(serde_json::Value::Object(plugin.config.clone())),
                },
            );
        }

        let lua = spec.lua_executor.ok_or_else(|| {
            Problem::new(PLUGIN_INVALID, "/spec/lua_executor", "required when plugins are bound")
        })?;
        let executor_config = ExecutorConfig {
            threads: lua.threads as usize,
            queue_capacity: lua.queue_capacity as usize,
            queue_timeout: Duration::from_millis(lua.queue_timeout_ms),
        };
        let executor = LuaExecutor::start(executor_config, &bundles)
            .map_err(|message| Problem::new(PLUGIN_UNAVAILABLE, "/spec/lua_executor", message))?;
        Ok(Some(Self {
            executor,
            plugins,
            bundles: bundles
                .iter()
                .map(|b| (b.id().to_string(), b.fingerprint))
                .collect(),
        }))
    }

    /// `(bundle id, fingerprint)` of every loaded bundle.
    pub fn bundles(&self) -> &[(String, u64)] {
        &self.bundles
    }

    /// Lets queued and running invocations finish, then stops the executor
    /// threads. Blocking; dropping the set does the same.
    pub fn shutdown(self) {
        self.executor.shutdown();
    }
}

fn problem(error: BundleError, pointer: String) -> Problem {
    let code = match error.kind {
        BundleErrorKind::Unavailable => PLUGIN_UNAVAILABLE,
        BundleErrorKind::Invalid => PLUGIN_INVALID,
    };
    Problem::new(code, pointer, error.message)
}

/// Runs the route's plugins in `plugin_ids` order. Each sees the original
/// request; their mutations apply in the same order. On failure returns the
/// status and error code for the client: 503 `plugin_overloaded` when the
/// executor could not take the call, 500 `plugin_failed` otherwise.
pub(crate) async fn run(
    plugins: Option<&PluginSet>,
    route: &CompiledRoute,
    request: &RequestHeader,
    request_id: &str,
) -> Result<Vec<HeaderMutation>, (u16, &'static str)> {
    if route.plugin_ids.is_empty() {
        return Ok(Vec::new());
    }
    let failed = (500, "plugin_failed");
    let set = plugins.ok_or(failed)?;
    let input = PluginInput::new(
        request.method.as_str(),
        request.uri.path(),
        &route.id,
        request_id,
        request
            .headers
            .iter()
            .filter_map(|(name, value)| Some((name.as_str(), value.to_str().ok()?))),
    );
    let mut mutations = Vec::new();
    for id in &route.plugin_ids {
        let plugin = set.plugins.get(id).ok_or(failed)?;
        let call = set
            .executor
            .call(plugin.bundle, input.clone(), Arc::clone(&plugin.config));
        match call.result().await {
            Ok(m) => mutations.extend(m),
            Err(PluginFailure::Overloaded) => return Err((503, "plugin_overloaded")),
            Err(_) => return Err(failed),
        }
    }
    Ok(mutations)
}

/// Applies validated mutations to the request sent upstream.
pub(crate) fn apply(request: &mut RequestHeader, mutations: &[HeaderMutation]) -> pingora::Result<()> {
    for m in mutations {
        match m.op {
            MutationOp::Set => {
                request.remove_header(m.name.as_str());
                for value in &m.values {
                    request.append_header(m.name.clone(), value.as_str())?;
                }
            }
            MutationOp::Append => {
                for value in &m.values {
                    request.append_header(m.name.clone(), value.as_str())?;
                }
            }
            MutationOp::Remove => {
                request.remove_header(m.name.as_str());
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(op: MutationOp, name: &str, values: &[&str]) -> HeaderMutation {
        HeaderMutation {
            op,
            name: name.into(),
            values: values.iter().map(|v| v.to_string()).collect(),
        }
    }

    #[test]
    fn mutations_apply_in_order() {
        let mut request = RequestHeader::build("GET", b"/api", None).unwrap();
        request.append_header("x-a", "old1").unwrap();
        request.append_header("x-a", "old2").unwrap();
        request.append_header("x-b", "keep").unwrap();
        request.append_header("x-c", "gone").unwrap();
        apply(
            &mut request,
            &[
                m(MutationOp::Set, "x-a", &["new"]),
                m(MutationOp::Append, "x-b", &["more", "again"]),
                m(MutationOp::Remove, "x-c", &[]),
                m(MutationOp::Append, "x-d", &["d"]),
            ],
        )
        .unwrap();
        let all = |name: &str| -> Vec<String> {
            request
                .headers
                .get_all(name)
                .iter()
                .map(|v| v.to_str().unwrap().to_string())
                .collect()
        };
        assert_eq!(all("x-a"), ["new"]);
        assert_eq!(all("x-b"), ["keep", "more", "again"]);
        assert!(all("x-c").is_empty());
        assert_eq!(all("x-d"), ["d"]);
    }
}
```

In `crates/gateway-runtime/src/lib.rs`: add `mod plugin_step;` after `mod limits;` and `pub use plugin_step::{PLUGIN_INVALID, PLUGIN_UNAVAILABLE, PluginSet};` after the `pub use limits::…` line.

In `crates/gateway-runtime/src/snapshot.rs`:
- add `use crate::plugin_step::PluginSet;` before `use crate::tls::{CaBundle, backend_cas};`;
- add a field at the end of `struct Snapshot`:

```rust
    /// Bound Lua plugins and their executor; `None` when no route binds one.
    plugins: Option<Arc<PluginSet>>,
```

- in `Snapshot::prepare`'s `Ok(Self { … })` add `plugins: None,` after `pool_keys,`;
- add these methods right after `prepare`:

```rust
    /// Attaches the plugin set prepared for this configuration
    /// (`PluginSet::prepare`).
    pub fn with_plugins(mut self, plugins: Option<Arc<PluginSet>>) -> Self {
        self.plugins = plugins;
        self
    }

    pub fn plugins(&self) -> Option<&PluginSet> {
        self.plugins.as_deref()
    }
```

In `crates/gateway-runtime/src/capability.rs`:
- in `unavailable_capabilities`, delete the whole `if !r.plugin_ids.is_empty() { add(… "Lua plugins are not available in this build (planned for V5)…") }` block (leave the policy block alone);
- in `startup_warnings`, replace the `for i in 0..spec.plugins.len() { … }` loop with:

```rust
    for (i, plugin) in spec.plugins.iter().enumerate() {
        if !config.routes.iter().any(|r| r.plugin_ids.contains(&plugin.id)) {
            warnings.push(Problem::new(
                NOT_ENFORCED,
                format!("/spec/plugins/{i}"),
                "plugin is defined but not bound to any route and is not loaded",
            ));
        }
    }
```

In `crates/gateway-runtime/src/proxy.rs`:
- add `use crate::plugin_step;` after `use crate::limits::{InFlight, InFlightPermit, request_head_bytes};`;
- add to `struct RequestCtx`, before `_permit`:

```rust
    /// Validated header mutations from the route's plugins.
    header_mutations: Vec<gateway_lua::HeaderMutation>,
```

- in `new_ctx` add `header_mutations: Vec::new(),` before `_permit: None,`;
- at the end of `request_filter`, replace the final `Ok(false)` (right after the `content-length` 413 check) with:

```rust

        // Lua plugins run last, after routing and policies (spec V5 §2).
        let plugins = plugin_step::run(
            snapshot.plugins(),
            route,
            session.req_header(),
            &ctx.request_id,
        )
        .await;
        match plugins {
            Ok(mutations) => ctx.header_mutations = mutations,
            Err((status, code)) => return respond(session, ctx, status, code).await,
        }
        Ok(false)
```

- in `upstream_request_filter`, after `sanitize_forwarding_headers(upstream_request, peer_ip)?;` add:

```rust
        plugin_step::apply(upstream_request, &ctx.header_mutations)?;
```

In `apps/gatewayd/src/serve.rs`:
- add `use std::path::Path;` after the `std::net` import;
- extend the `gateway_runtime` import with `PLUGIN_UNAVAILABLE` and `PluginSet`;
- in `exit_code`, map `PLUGIN_UNAVAILABLE` to `exit::IO` alongside `TLS_UNAVAILABLE | ENDPOINT_UNRESOLVED`, and update the doc comment to "unusable TLS material or plugins are configuration (1)";
- right after the `listener_tls` match in `run`, add:

```rust

    // Plugin bundles are read and compiled, and the Lua executor started,
    // before any socket is bound. `plugin_root` is relative to the file.
    let config_dir = args
        .config
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let plugins = match PluginSet::prepare(&config, config_dir) {
        Ok(plugins) => plugins.map(Arc::new),
        Err(problem) => return fail(args, problem),
    };
```

- change `Ok(snapshot) => snapshot,` in the `Snapshot::prepare` match to `Ok(snapshot) => snapshot.with_plugins(plugins),`.

- [ ] **Step 4: Run the tests and checks**

```bash
cargo fmt --all
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
```

Expected: all pass, including `plugin_step::tests::mutations_apply_in_order`, the two new runtime tests and the two new CLI tests. Known flaky unit test: none expected (the V3 readiness flake was fixed); report any failure with its output.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime apps/gatewayd plugins/lua Cargo.lock
git commit -m "Run bound Lua plugins on the request path and load them before binding

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 6: Lua end to end

**Files:**
- Create: `tests/integration/test_lua.py`

**Interfaces:**
- Consumes: the release binary from Tasks 1–5; `conftest.py` fixtures `start_gateway`, `echo`, `port`, `tmp_path` and helpers `REPO`, `backend`, `gatewayd_bin`, `make_config` (all exist; no conftest change). The echo upstream answers with `{"headers": [[name, value], …], …}`.
- Produces: nothing for later tasks.

- [ ] **Step 1: Write the tests**

Create `tests/integration/test_lua.py`:

```python
"""Lua header plugins through the real gateway (spec V5, section 4.4)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from conftest import REPO, backend, gatewayd_bin, make_config

HOST = {"host": "api.localhost"}

MANIFEST = {
    "version": "0.1.0",
    "sdk_version": "gateway.lua/v1",
    "entrypoint": "plugin.lua",
    "hooks": ["before_upstream"],
    "capabilities": ["request.headers.write"],
    "limits": {"max_instructions": 100000, "max_memory_bytes": 8388608, "max_execution_ms": 10},
    "config_schema": {"type": "object"},
}

# Ends only at the 10 ms deadline: each iteration is a few VM instructions
# around a large C call, so a call holds its worker for the whole budget.
SLOW = "return { before_upstream = function() while true do local s = string.rep('x', 65536) end end }"


def write_bundle(root: Path, bundle_id: str, script: str) -> None:
    directory = root / bundle_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps({"id": bundle_id, **MANIFEST}))
    (directory / "plugin.lua").write_text(script)


def set_header(name: str, value: str) -> str:
    return (
        "return { before_upstream = function(ctx, config) return { request_header_mutations = "
        f"{{ {{ op = 'set', name = '{name}', values = {{ '{value}' }} }} }} }} end }}"
    )


def with_plugin(
    config: dict,
    plugin_root: str,
    bundle_id: str,
    plugin_config: dict | None = None,
    executor: dict | None = None,
) -> dict:
    """Binds plugin `p` (bundle `bundle_id`) to the config's `api` route and
    adds a second route, `/plain`, without plugins."""
    spec = config["spec"]
    spec["plugins"] = [{"id": "p", "bundle": bundle_id, "config": plugin_config or {}}]
    spec["plugin_root"] = plugin_root
    spec["lua_executor"] = executor or {"threads": 2, "queue_capacity": 64, "queue_timeout_ms": 1000}
    spec["routes"][0]["plugin_ids"] = ["p"]
    plain = json.loads(json.dumps(spec["routes"][0]))
    plain.update(id="plain", plugin_ids=[])
    plain["matches"][0]["path"]["value"] = "/plain"
    spec["routes"].append(plain)
    return config


def upstream_headers(response: httpx.Response) -> list[list[str]]:
    return response.json()["headers"]


def test_repository_add_header_bundle_sets_the_header(start_gateway, echo, port):
    up = echo()
    config = with_plugin(
        make_config(port, [backend("echo", up.address)]),
        str(REPO / "plugins" / "lua"),
        "add-header",
        {"value": "e2e"},
    )
    gw = start_gateway(config)
    r = httpx.get(
        f"{gw.url}/api/x?q=1",
        headers={**HOST, "x-gateway": "spoofed", "authorization": "Bearer t"},
    )
    assert r.status_code == 200
    headers = upstream_headers(r)
    assert [v for k, v in headers if k == "x-gateway"] == ["e2e"]
    # The plugin cannot see credentials, but they still reach the upstream.
    assert ["authorization", "Bearer t"] in headers


def test_relative_plugin_root_is_resolved_against_the_config_file(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "tag", set_header("x-tag", "relative"))
    up = echo()
    gw = start_gateway(with_plugin(make_config(port, [backend("echo", up.address)]), "bundles", "tag"))
    r = httpx.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 200
    assert ["x-tag", "relative"] in upstream_headers(r)


@pytest.mark.parametrize(
    "script",
    [
        "return { before_upstream = function() error('boom') end }",
        "return { before_upstream = function() while true do end end }",
        set_header("host", "evil.example"),
        set_header("x-a", "1\\r\\nx-evil: 1"),
        "return { before_upstream = function() return { action = 'reject' } end }",
    ],
    ids=["error", "loop", "protected", "crlf", "bad-action"],
)
def test_failing_plugins_answer_500_and_never_reach_the_upstream(start_gateway, echo, port, tmp_path, script):
    write_bundle(tmp_path / "bundles", "bad", script)
    up = echo()
    gw = start_gateway(with_plugin(make_config(port, [backend("echo", up.address)]), "bundles", "bad"))
    r = httpx.get(f"{gw.url}/api/x", headers=HOST)
    assert r.status_code == 500
    assert r.json()["code"] == "plugin_failed"
    entry = gw.access_log()[-1]
    assert entry["error"] == "plugin_failed"
    assert entry["backend_id"] is None
    # Routes without plugins are unaffected.
    assert httpx.get(f"{gw.url}/plain", headers=HOST).status_code == 200


def test_a_saturated_executor_answers_503_and_spares_routes_without_plugins(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "bundles", "slow", SLOW)
    up = echo()
    config = with_plugin(
        make_config(port, [backend("echo", up.address)], limits={"max_in_flight": 256}),
        "bundles",
        "slow",
        executor={"threads": 1, "queue_capacity": 1, "queue_timeout_ms": 1000},
    )
    gw = start_gateway(config)

    def plugin_call(_):
        return httpx.get(f"{gw.url}/api/x", headers=HOST, timeout=30).json()["code"]

    with ThreadPoolExecutor(max_workers=40) as pool:
        busy = pool.map(plugin_call, range(80))
        plain = [httpx.get(f"{gw.url}/plain", headers=HOST, timeout=10).status_code for _ in range(5)]
        codes = list(busy)
    # One worker and one queue slot cannot take 80 near-simultaneous calls.
    assert "plugin_overloaded" in codes, codes
    assert set(codes) <= {"plugin_overloaded", "plugin_failed"}, codes
    assert plain == [200] * 5


def run_serve(config: dict, tmp_path: Path) -> subprocess.CompletedProcess:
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
    "case, exit_code, code",
    [
        ("missing", 3, "PLUGIN_UNAVAILABLE"),
        ("syntax", 1, "PLUGIN_INVALID"),
        ("symlink", 1, "PLUGIN_INVALID"),
    ],
)
def test_unusable_bundles_stop_serve_before_binding(echo, port, tmp_path, case, exit_code, code):
    root = tmp_path / "bundles"
    root.mkdir()
    if case == "syntax":
        write_bundle(root, "p", "return {")
    elif case == "symlink":
        outside = tmp_path / "outside"
        write_bundle(outside, "p", set_header("x-a", "1"))
        os.symlink(outside / "p", root / "p")
    up = echo()
    result = run_serve(with_plugin(make_config(port, [backend("echo", up.address)]), str(root), "p"), tmp_path)
    assert result.returncode == exit_code, result.stderr
    error = json.loads(result.stdout)["errors"][0]
    assert error["code"] == code
    assert error["pointer"] == "/spec/plugins/0/bundle"
    assert str(tmp_path) not in error["message"]
    assert b'"event":"starting"' not in result.stderr
    assert port_is_free(port)
```

- [ ] **Step 2: Run the suite**

```bash
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration/test_lua.py -q
.venv-e2e/bin/python -m pytest tests/integration/test_lua.py -q
.venv-e2e/bin/python -m pytest tests/integration -q
```

(Create `.venv-e2e` with `python3 -m venv .venv-e2e && .venv-e2e/bin/pip install -r tests/integration/requirements.txt` if it does not exist; it is gitignored.)

Expected: `11 passed` twice; the full suite `64 passed` (53 from V3 plus 11).

- [ ] **Step 3: Prove the tests bite**

Temporarily (do not commit) in `crates/gateway-runtime/src/plugin_step.rs`: change `Err(PluginFailure::Overloaded) => return Err((503, "plugin_overloaded")),` to return `(500, "plugin_failed")`, and delete the `request.remove_header(m.name.as_str());` line in the `MutationOp::Set` arm. Rebuild the release binary and run `test_lua.py`: `test_a_saturated_executor_answers_503_and_spares_routes_without_plugins` and `test_repository_add_header_bundle_sets_the_header` must FAIL. Restore both lines, rebuild, re-run: 11 passed. Record both outputs.

- [ ] **Step 4: Commit**

```bash
git add tests/integration/test_lua.py
git commit -m "Test Lua plugins end to end against the release binary

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

### Task 7: Documentation and final verification

**Files:**
- Modify: `README.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes: everything above; only document what the code and tests show.
- Produces: nothing.

- [ ] **Step 1: Update the root README**

In the `## Status` table replace the row `| Lua plugins | Not yet (V5); `serve` refuses routes that bind plugins |` with:

```markdown
| Lua header plugins (SDK `gateway.lua/v1`): bundles under `plugin_root` loaded and compiled at startup (`PLUGIN_UNAVAILABLE` exit 3, `PLUGIN_INVALID` exit 1, before binding); `before_upstream` set/append/remove of non-protected request headers on a bounded executor (`lua_executor`); 503 `plugin_overloaded`, 500 `plugin_failed` | Implemented (V5) |
```

In `### Startup, readiness and failure behaviour` add after the TLS bullet:

```markdown
- Plugins bound by a route are loaded once at startup, before any socket is bound: `plugin_root` (relative paths resolve against the configuration file's directory) must be a directory; each bundle is `plugin_root/<bundle>/manifest.json` plus `plugin.lua`, with no symbolic links inside the root. A missing or unreadable file fails with `PLUGIN_UNAVAILABLE` (exit 3); an invalid manifest, a script that does not compile (bytecode is refused), or a plugin `config` that does not match the bundle's `config_schema` fails with `PLUGIN_INVALID` (exit 1, pointer into `/spec/plugins/N`). Unbound plugins are not loaded and are reported as `NOT_ENFORCED`. Replacing a bundle requires a restart (hot reload is planned for V6).
```

In `### Known limitations` add:

```markdown
- Lua plugins are trusted administrator code (ADR-003). Each call runs in a fresh environment without `pcall`/`xpcall`, coroutines, `io`, `os`, `package`, `debug`, `require`, `load`, `print`, `collectgarbage` or `string.dump`, under the bundle manifest's `limits` (at most 10 ms, 100 000 VM instructions and 8 MiB). `getmetatable`/`setmetatable` are not available; string methods still work. Budgets are checked every 1 000 instructions, so one long native library call (for example a pathological string pattern) can overrun the deadline; the memory limit still bounds it.
- Plugins see the method, the path without its query, the route and request ids, and every request header except `authorization`, `proxy-authorization` and `cookie`. They can only set, append or remove non-protected request headers (not `host`, framing or hop-by-hop headers, credentials, `forwarded`, `x-forwarded-*`, `x-real-ip` or `x-request-id`), with visible-ASCII values. A route's plugins run in `plugin_ids` order after routing, and each sees the original request. A failing plugin answers 500 `plugin_failed` and the upstream is not called; a full executor queue, or a call that waited longer than `queue_timeout_ms`, answers 503 `plugin_overloaded`.
- Each executor thread keeps one Lua state per loaded bundle, so Lua memory is bounded by `threads × bundles × max_memory_bytes`.
```

In `## Layout` add rows (after `crates/gateway-config/`):

```markdown
| `crates/gateway-lua/` | Lua plugin bundles, sandbox and bounded executor (no Pingora) |
```

and (after `examples/`):

```markdown
| `plugins/lua/` | Example Lua plugin bundles (`add-header`) |
```

- [ ] **Step 2: Update the examples README**

In `examples/standalone/README.md` replace the sentence `` `gatewayd serve` pada V3 menjalankan konfigurasi tanpa policy dan plugin, termasuk listener HTTPS dan upstream TLS. `` with `` `gatewayd serve` pada V5 menjalankan konfigurasi tanpa policy, termasuk listener HTTPS, upstream TLS dan plugin Lua. `` and replace `` tetapi `serve` menolaknya dengan `CAPABILITY_UNAVAILABLE` sampai V4 (policy) dan V5 (Lua). `` with `` tetapi `serve` menolak contoh yang mengikat policy (termasuk `gateway-lua.json`, yang juga memakai `ip-limit`) dengan `CAPABILITY_UNAVAILABLE` sampai V4. Bundle plugin dibaca saat startup: file yang tidak ada atau tidak bisa dibaca menghasilkan `PLUGIN_UNAVAILABLE` (exit 3); manifest, skrip atau `config` plugin yang tidak valid menghasilkan `PLUGIN_INVALID` (exit 1). `` Check with `grep -n "policy_ids" examples/standalone/*.json` that the examples named as refused really bind policies; adjust the wording if not.

- [ ] **Step 3: Full verification**

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo build --release --locked -p gatewayd
.venv-e2e/bin/python -m pytest tests/integration -q
(cd apps/web-console && pnpm check:types)
```

Expected: all clean; E2E `64 passed`; `Contract types are up to date.` (V5 changes no schema).

- [ ] **Step 4: Commit**

```bash
git add README.md examples/standalone/README.md
git commit -m "Document V5 Lua plugins, startup errors and limits

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

## Self-review against the spec

- §1 decisions: Lua 5.4 via `mlua` 0.12.3 `lua54`/`vendored`/`send` (Task 2), no schema change (no task touches `contracts/`), pipeline order with the plugin step last (Task 5).
- §2 shared contract: plugin step as the last block of `request_filter`; only the plugin refusal lifted in `capability.rs`; README row resolved at merge (Global Constraints).
- §4.1 bundles: manifest checked against the contract (Task 2), `plugin_root` relative to the config file and canonicalised, symlinks refused (Tasks 2, 5, 6), load/compile at startup with `PLUGIN_INVALID`/`PLUGIN_UNAVAILABLE` and pointers into `spec.plugins` (Task 5), `check` unchanged, `plugins/lua/add-header/` shipped (Task 5).
- §4.2 executor: `lua_executor` sizing, budgets (manifest-capped at 10 ms/100 000/8 MiB), one state per thread per bundle, fresh environment, safe libraries only (Tasks 2–4), async await on the proxy (Task 5), 503 `plugin_overloaded` / 500 `plugin_failed`, non-plugin routes unaffected (Tasks 4–6).
- §4.3 SDK: input allow-list without credentials or query (Tasks 1, 4), `request_header_mutations` set/append/remove with protected headers, CR/LF/NUL and size limits refused (Tasks 1, 4), no host calls (Task 4).
- §4.4 testing: loop, recursion, memory, forbidden libraries, globals, queue saturation, protected/CRLF mutations, manifest and path escape (Tasks 2–4); E2E add-header, budget and overload statuses, saturation not affecting other routes (Task 6).
- §5/§6: native-call risk documented (Task 7); unit + E2E local (Tasks 4, 6); Linux CI runs the same `cargo test --workspace` and pytest steps (no workflow change needed; the vendored Lua build uses the runners' C compiler).
- V6 shape (controller note): `PluginSet::prepare` separate from `Snapshot::with_plugins`, held in the snapshot, `Bundle::fingerprint` + `PluginSet::bundles`, drain-then-join shutdown (Tasks 2, 4, 5). No reload code.
- Placeholder scan: no TBD/TODO; every code step has complete code. Type check: `PluginFailure`, `PluginCall::result`/`blocking_result`, `ExecutorConfig`, `PluginSet::prepare`, `Snapshot::with_plugins`/`plugins`, `plugin_step::run`/`apply` are used with the signatures their producing tasks define.
