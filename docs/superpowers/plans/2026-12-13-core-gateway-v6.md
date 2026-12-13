# Core gateway V6: atomic reload and admin socket — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `gatewayd serve` reloads its configuration atomically without dropping traffic: through `POST /v1/reload` on an admin Unix socket, `gatewayd reload`, or SIGHUP. A failed reload keeps the old configuration. Old generations drain within bounds. Per-config state (rate-limit buckets, JWKS caches, Lua executors) carries over when its settings did not change.

**Architecture:**
- **V6a (Tasks 1–8, first PR):**
  - A `Reloader` in `gateway-runtime` runs load → capability gate → restart check → prepare (own thread, 30 s deadline) → publish → retire.
  - A `GenerationTracker` keeps every retired generation and drops it on a janitor thread once no request pins it. The final drop of Lua executors and JWKS threads therefore never runs on a Pingora worker.
  - A generation pinned by a request past its drain deadline is ended at the next body chunk.
  - `gatewayd` adds the admin socket server (own threads, `httparse`), the `reload`/`status` CLI and a SIGHUP thread. Readiness turns 503 at SIGTERM.
  - In V6a every reload rebuilds all per-config state.
- **V6b (Tasks 9–12, second PR):** prepare receives the previous snapshot and shares unchanged state by `Arc`:
  - rate-limit buckets and JWKS caches per policy id + settings fingerprint;
  - the Lua executor per bundle list + executor config.
  - JWKS refresh moves to one process-wide registry whose tasks hold `Weak` caches.

**Tech Stack:** Rust 1.99.1, Pingora 0.9.1 (OpenSSL), `arc-swap`, `httparse` 1.10.1 and `tokio` 1.54.2 (`signal`), both already locked; Python 3 pytest E2E with `httpx` and `websockets`.

**Timing and base:** Build order (spec §1): V4/V5 merge → seam (V7 plan Task 1) → **V6a** ∥ V7 → **V6b** → V8.
- V6a starts from `main` with the seam merged. Every name this plan takes from the seam, V4 or V5 is marked *(verify against merged code first)*. That covers `Lifecycle`, `Telemetry`, `ServerHooks`, `start_admin`, `admin_socket_path`, `PolicySet`, `JwksRefresher`, `JwksSource`, `PluginSet`, `Snapshot::with_plugins`, `Snapshot::policies`, `LuaExecutor` and `ExecutorConfig`.
- The implementer of each task starts by checking those names in the merged code. Where a name or signature moved, adapt it and say so in the report.
- The fix waves `v4-fixes` (bucket key = policy id + NUL + subject, JWKS refresh due at `min(refresh, max_stale)`) and `v5-fixes2` (bounded executor shutdown join) are expected to be merged before V6 starts.

## Global Constraints

- **Toolchain:** Rust `1.99.1` and `pingora = "=0.9.1"` (OpenSSL), as on `main`. `Cargo.lock` is committed and CI uses `--locked`.
  - **Lock changes:** new dependency edges only (`gatewayd` → `httparse`, `tokio` (features `rt`, `signal`), `openssl`; `gateway-runtime` → nothing new). No new package enters `Cargo.lock`. The first build after editing a `Cargo.toml` runs without `--locked`; every later command uses `--locked`.
- **macOS build environment** (every `cargo` command): `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake`.
- **No schema change.** `admin.socket_path` and every reloadable field already exist. No console contract regeneration.
- **Reload triggers:** `POST /v1/reload` on the admin socket, `gatewayd reload --socket PATH`, and SIGHUP.
  - The configuration path is canonicalised once at startup; a reload never takes a path from a caller.
  - Reloads are serialised: an admin reload that finds one running answers 409 `reload_in_progress`. SIGHUPs that arrive during a reload coalesce into one re-run.
  - Reloads are refused with 503 `not_ready` until the startup readiness line, and with 503 `shutting_down` after SIGTERM.
- **Reload pipeline** (never on a Pingora worker): read with the 4 MiB cap and compile (reusing `config_file::load`) → `unavailable_capabilities` → `restart_required(active, candidate)` → prepare on thread `reload-prepare` with a **30 s** deadline (`PREPARE_TIMEOUT`) → wait at most **5 s** (`JWKS_PREFETCH`) until every JWKS cache has keys → `SnapshotStore::publish_shared` → `GenerationTracker::activate` → event and telemetry.
  - Generations are process-local and strictly increasing; a restart resets them to 1.
  - An identical file still publishes a new generation (it re-resolves DNS and re-reads `ca_file`); `changed` (from `config_sha256`) is false.
- **Failure keeps the old snapshot.** Any error before publish leaves the store untouched and drops the prepared resources.
  - Problems carry code, RFC 6901 pointer and message only, never values.
  - A panic in prepare is outcome `internal`.
  - A prepare that outlives the deadline is outcome `timeout`; its thread is left to finish, and its result is dropped on that thread.
- **`RESTART_REQUIRED`** rejects the whole reload (409) for any change to:
  - the number of listeners;
  - a listener's `id`, `address`, `protocol`, `http2` or TLS certificate/key paths;
  - `admin.socket_path`;
  - `telemetry.metrics_address`.
  Everything else is hot. Replaced certificate contents at an unchanged path are not detected (restart; deferred).
- **`max_in_flight`:** one process-wide counter; each request compares it against the limit of the snapshot it pins, so a reload changes the limit.
- **Retention and drain:** `GenerationTracker` holds every retired generation as a strong `Arc<Snapshot>`.
  - `pinned = strong_count − 1`.
  - When more than **3** retired generations are held (`RETAINED_LIMIT`), each retired generation beyond the newest 3 gets `drain deadline = now + 60 s` (`DRAIN_GRACE`). After it, `request_body_filter` and `response_body_filter` fail the next chunk with `generation_drained` (connection closed). An idle upgraded stream ends at `stream_idle_ms`.
  - A janitor thread (`generations`, tick **1 s**) drops unpinned retired generations, emits `generation_drained` and calls `Telemetry::generation_drained`.
  - In-flight requests are never aborted otherwise.
- **Admin socket:** own threads and `httparse`, not a Pingora service.
  - **Parent directory:** must exist and must not be world-writable.
  - **Existing path:** a stale socket (connect gives `ECONNREFUSED`) is removed. A live socket or a non-socket file gives exit 3 `ADMIN_UNAVAILABLE` at `/spec/admin/socket_path`.
  - **Bind:** bind `<path>.tmp.<pid>`, `chmod 0660`, then `rename` into place. The socket is unlinked on exit.
  - **Protocol:** HTTP/1.1 with `Connection: close`. The request head is at most **8 KiB**; no request body; **5 s** read and write timeouts; at most **8** concurrent connections, extra ones get 503 `busy`. Only the first request of a connection is answered.
  - **Endpoints:**
    - `GET /health/live` 200;
    - `GET /health/ready` 200 or 503 with `reasons[]`;
    - `GET /v1/status`;
    - `POST /v1/reload`.
  - **Status codes:** unknown path 404; wrong method 405 with `Allow`.
  - **Errors:** `application/problem+json` with `type`, `title`, `status`, `code`, `request_id`, `errors[]`.
- **Readiness:** `ready` = listeners accepting (set by the readiness thread) and not shutting down. The shutdown flag flips inside `NoUpgradeShutdown::recv` (SIGTERM, SIGQUIT or SIGINT), so `/health/ready` is 503 during the 55 s grace period.
- **CLI:** `gatewayd reload|status --socket PATH [--output text|json]`.
  - **Exit codes:** 0 ok; 1 rejected (HTTP 409 or 422); 2 usage; 3 unreachable, permission (hint: group membership) or any other status. The client waits at most **35 s**.
- **SIGHUP:** a dedicated thread `sighup` registers the handler with tokio before `Snapshot::prepare`. Pingora 0.9.1 installs no SIGHUP handler, and the default action ends the process. Before the reloader exists a SIGHUP is logged as `reload_ignored` and dropped.
- **Events:** `reload` with `trigger`, `result`, `generation`, `previous`, `changed`, `problems` (codes and pointers only); `generation_drained`; `state_reset` (V6b) with `kind` (`rate_limit`, `jwks`, `lua_pool`) and `id`. All are written through the seam's `emit`.
- **V6b carry-over:**
  - **Rate-limit buckets** are kept per policy id when the fingerprint (canonical policy JSON) is unchanged. A changed fingerprint gives fresh state and a `state_reset`.
  - **JWKS caches:** a cache is kept with its policy, and one process-wide refresher serves every live cache. A new cache is prefetched for at most 5 s in prepare; if that fails it is still published and fails closed with 503 `jwks_unavailable`.
  - **The Lua executor** is shared when the bundle list (ids + fingerprints, same order) and `ExecutorConfig` are unchanged; otherwise a new one is started and `state_reset` `lua_pool` is emitted.
  - **Lifetime:** old state ends when its last `Arc` drops on the janitor thread.
- **Test hygiene:**
  - Tests must fail when the behaviour breaks; tasks with E2E include a mutation check.
  - Tests stay robust on slow Linux arm64 CI: assert outcomes with generous upper bounds and poll instead of sleeping fixed times. The single exception is the real 60 s drain test.
  - No fixed ports or paths: admin sockets come from conftest `admin_socket_path()`, upstreams bind port 0, and Rust tests use private temp directories.
- **Commits** end with the trailer `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Add only the files a task names; never `git add -A`.
- Do not copy code from `api-gateway-mvp-documentation-v0.4/`.

## Pingora 0.9.1 facts this plan relies on

Paths are relative to `~/.cargo/registry/src/index.crates.io-*/`.

- **No SIGHUP handling.** `grep -rn 'hangup\|SIGHUP' pingora-*-0.9.1/src` finds nothing.
  - `UnixShutdownSignalWatch` registers only SIGQUIT, SIGTERM and SIGINT (`pingora-core-0.9.1/src/server/mod.rs:152-175`).
  - The POSIX default action for SIGHUP therefore terminates `gatewayd` today. tokio's `signal` feature is already enabled through Pingora's own dependency (`pingora-core-0.9.1/Cargo.toml:246-252`), so registering `SignalKind::hangup()` adds no package.
- **`Server::run` returns after shutdown** (`server/mod.rs:642`):
  - `main_loop` awaits the shutdown signal (`:240-247`).
  - The graceful grace period is a `thread::sleep` after `main_loop` returns (`:811`).
  - Runtimes are joined, and `run` returns after `ExecutionPhase::Terminated` (`:855`).
  - Code after `server.run(..)` in `serve` (unlinking the admin socket) therefore runs on graceful and fast shutdown. During the grace period the process is alive, so the admin thread keeps answering `/health/ready` with 503.
- **The SIGTERM hook point:** `main_loop` takes the signal from `run_args.shutdown_signal.recv()` (`server/mod.rs:247`). The gateway already wraps that watcher in `NoUpgradeShutdown` (`crates/gateway-runtime/src/server.rs`), which is where the shutdown flag flips.
- **Pingora's UDS bind unlinks unconditionally.** It deletes whatever file the path names (`pingora-core-0.9.1/src/listeners/l4.rs:157-175`) and chmods to 0666 by default (`:141`). The admin socket therefore does not use Pingora listeners.
- **Body filters run for upgraded (WebSocket) frames** in both directions:
  - downstream to upstream: `request_body_filter` (`pingora-proxy-0.9.1/src/proxy_h1.rs:1043-1046`), before the `UpgradedBody` marking (`:1065-1066`);
  - upstream to downstream: `response_body_filter` for `HttpTask::UpgradedBody` (`proxy_h1.rs:984-1000`, call at `:994`).
  An `Err` there propagates and closes the connection (V7 plan facts: `proxy_h1.rs:976/994`, `lib.rs:1347`, `lib.rs:521-533`). The seam calls `Lifecycle::check_chunk` before the `was_upgraded` early return, so the drain also covers WebSocket frames.

## Plan decisions beyond the spec text

Reviewers should check these against the spec rather than treat them as defects:

1. **Retired generations are held as strong `Arc`s, not `Weak`** (spec §3.1 says `Weak`). The tracker must be the last owner, so the final drop runs on the janitor thread:
   - dropping a V5 `PluginSet` joins executor threads;
   - dropping a V4 `JwksRefresher` joins its thread.
   With `Weak`, the last request finishing on a Pingora worker would block that worker. Pinned count = `strong_count − 1`, the same approximation the spec accepts.
2. **Drain rule:** with more than 3 retired generations, *every* retired generation beyond the newest 3 gets a deadline. The spec says "the oldest", which is the same thing whenever one is added at a time.
3. **Reload before readiness is refused** with 503 `not_ready`. While startup panics are still fatal (`FATAL`), a prepare panic would end the process. The spec does not list this case.
4. **The prepare step is injectable** (`ReloaderParts::prepare`, `prepare_timeout`), so unit tests can prove timeout and panic handling. `serve` passes `prepare_generation` and `PREPARE_TIMEOUT`.
5. **Field names in `/v1/status`:**
   - `activated_at_ms` and `last_reload.at_ms` (Unix milliseconds) instead of `activated_at` and `last_reload.at`;
   - `capabilities` is a fixed list of enforced feature names.
6. **`Telemetry` gains two default no-op methods** in V6a: `config_published(&CompiledConfig)` and `retained_generations(u64)`. V7 adds `retained_generations` with the same signature; keep one copy at merge. V7's `GatewayTelemetry` implements `config_published` (route pruning and the log level) once both have merged (Task 5, Step 6).
7. **V6a rebuilds every policy and plugin state on each reload.** Buckets restart full, JWKS caches refetch (prefetched up to 5 s) and a new Lua executor starts. The V6a README says so; V6b removes it. V6a and V6b are separate PRs on purpose.
8. **In V6b the JWKS refresher becomes one process-wide registry** whose tasks hold `Weak<JwksCache>`. Today there is one refresher thread per generation, which would fetch twice while generations overlap.

## File map

| File | Responsibility | Task |
|---|---|---|
| `crates/gateway-runtime/src/restart.rs` (new) | `restart_required` | 1 |
| `crates/gateway-runtime/src/limits.rs`, `proxy.rs`, `server.rs` | Reload-aware `max_in_flight` | 1 |
| `crates/gateway-runtime/src/lifecycle.rs` (seam stub filled) | `Drain`, `Lifecycle::pinned`, `GENERATION_DRAINED` | 2 |
| `crates/gateway-runtime/src/snapshot.rs` | `drain()`, `new_shared`, `publish_shared`; V6b `prepare_after` | 2, 9 |
| `crates/gateway-runtime/src/generation.rs` (new) | `Generation`, `Prepared`, `Reset`, `prepare_generation`, `wait_for_jwks`, `GenerationTracker`, janitor | 2, 3, 10, 11 |
| `crates/gateway-runtime/src/reload.rs` (new) | `Reloader`, `ReloaderParts`, `ReloadOutcome`, `Trigger`, `Loaded` | 3 |
| `crates/gateway-runtime/src/events.rs` | `Telemetry::config_published`, `retained_generations` defaults | 3 |
| `crates/gateway-runtime/src/server.rs` | `NoUpgradeShutdown` flips the shutdown flag; `run_args(flag)` | 5 |
| `crates/gateway-runtime/tests/{reload,generations}.rs` (new) | Unit tests for tracker and reloader | 2, 3 |
| `apps/gatewayd/src/admin.rs` (new) | Socket bind, HTTP server, endpoints | 4 |
| `apps/gatewayd/src/admin_client.rs` (new), `cli.rs`, `main.rs` | `gatewayd reload|status` | 6 |
| `apps/gatewayd/src/sighup.rs` (new) | SIGHUP thread | 5 |
| `apps/gatewayd/src/serve.rs`, `config_file.rs` | Wiring, readiness, digest | 5 |
| `apps/gatewayd/tests/admin_cli.rs` (new) | CLI exit codes against a live server | 6 |
| `tests/integration/conftest.py` | `Gateway.admin()`, `write_config()`, `admin_socket` | 7 |
| `tests/integration/{test_admin,test_reload,test_drain}.py` (new) | E2E | 7, 8, 12 |
| `crates/gateway-policy/src/policy_set.rs` | `PolicySet::carry_over`, `StateReset` | 9 |
| `crates/gateway-runtime/src/jwks_refresh.rs` | Process-wide `JwksRefreshers` with `Weak` caches | 10 |
| `crates/gateway-runtime/src/plugin_step.rs` | `PluginSet::prepare_after`, shared `Arc<LuaExecutor>` | 11 |
| `README.md`, `examples/standalone/README.md` | Status, runbook, limits | 8, 12 |

---

# Part V6a — reloader, admin socket, drain (first PR)

### Task 1: `restart_required` and reload-aware `max_in_flight`

**Files:**
- Create: `crates/gateway-runtime/src/restart.rs`
- Modify: `crates/gateway-runtime/src/limits.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/src/server.rs`, `crates/gateway-runtime/src/lib.rs`

**Interfaces:**
- Consumes: `CompiledConfig { listeners: Vec<CompiledListener { id, address, protocol, http2, tls: Option<ListenerTls> }>, native.spec.{admin.socket_path, telemetry.metrics_address, limits.max_in_flight} }`.
- Produces:
  - `gateway_runtime::{RESTART_REQUIRED, restart_required}`, where `pub fn restart_required(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem>`.
  - `InFlight::new() -> Arc<InFlight>`.
  - `InFlight::try_acquire(self: &Arc<Self>, max: u64) -> Option<InFlightPermit>`.

- [ ] **Step 1: Write the failing tests**

Create `crates/gateway-runtime/src/restart.rs` with only the test module first:

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    fn doc() -> Value {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../examples/standalone/gateway-minimal.json");
        serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
    }

    fn compile(doc: &Value) -> CompiledConfig {
        let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn pointers(problems: &[Problem]) -> Vec<&str> {
        problems.iter().map(|p| p.pointer.as_str()).collect()
    }

    #[test]
    fn identical_or_hot_changes_need_no_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["timeouts"]["idle_ms"] = json!(12345);
        changed["spec"]["limits"]["max_in_flight"] = json!(7);
        changed["spec"]["telemetry"]["log_level"] = json!("debug");
        assert!(restart_required(&active, &compile(&doc())).is_empty());
        assert!(restart_required(&active, &compile(&changed)).is_empty());
    }

    #[test]
    fn listener_admin_and_metrics_changes_need_a_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        changed["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18081");
        changed["spec"]["listeners"][0]["http2"] = json!(true);
        changed["spec"]["admin"]["socket_path"] = json!("/run/other/admin.sock");
        changed["spec"]["telemetry"]["metrics_address"] = json!("127.0.0.1:19090");
        let problems = restart_required(&active, &compile(&changed));
        assert_eq!(
            pointers(&problems),
            [
                "/spec/listeners/0/address",
                "/spec/listeners/0/http2",
                "/spec/admin/socket_path",
                "/spec/telemetry/metrics_address",
            ]
        );
        assert!(problems.iter().all(|p| p.code == RESTART_REQUIRED));
        // Messages never echo values from either document.
        assert!(problems.iter().all(|p| !p.message.contains("18081") && !p.message.contains("/run/other")));
    }

    #[test]
    fn adding_a_listener_needs_a_restart() {
        let active = compile(&doc());
        let mut changed = doc();
        let mut second = changed["spec"]["listeners"][0].clone();
        second["id"] = json!("second");
        second["address"] = json!("127.0.0.1:18082");
        changed["spec"]["listeners"].as_array_mut().unwrap().push(second);
        assert_eq!(pointers(&restart_required(&active, &compile(&changed))), ["/spec/listeners"]);
    }
}
```

In `crates/gateway-runtime/src/limits.rs`, change the test `permits_are_bounded_and_released_on_drop` to:

```rust
    #[test]
    fn permits_are_bounded_by_the_callers_limit_and_released_on_drop() {
        let limit = InFlight::new();
        let a = limit.try_acquire(2).unwrap();
        let _b = limit.try_acquire(2).unwrap();
        assert!(limit.try_acquire(2).is_none());
        // A reload that raises the limit applies to the next request.
        let c = limit.try_acquire(3).unwrap();
        assert_eq!(limit.current(), 3);
        drop(a);
        drop(c);
        assert!(limit.try_acquire(2).is_some());
    }
```

Add `mod restart;` to `lib.rs`, plus `pub use restart::{RESTART_REQUIRED, restart_required};`.

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test --locked -p gateway-runtime --lib restart limits`
Expected: compile errors: `restart_required` and `RESTART_REQUIRED` not found, `InFlight::new` takes 1 argument, `try_acquire` takes 0.

- [ ] **Step 3: Implement**

Put this above the test module in `restart.rs`:

```rust
//! Which configuration changes a reload cannot apply in place (spec §3.1):
//! listeners are bound once, and the admin socket and metrics endpoint are
//! opened once at startup.

use gateway_config::{CompiledConfig, Problem};

pub const RESTART_REQUIRED: &str = "RESTART_REQUIRED";

/// Every change between `active` and `candidate` that needs a restart. Empty
/// means the candidate can be reloaded. Messages never contain values.
pub fn restart_required(active: &CompiledConfig, candidate: &CompiledConfig) -> Vec<Problem> {
    let mut problems = Vec::new();
    let mut push = |pointer: String, what: &str| {
        problems.push(Problem::new(
            RESTART_REQUIRED,
            pointer,
            format!("changing {what} requires a restart"),
        ));
    };
    if active.listeners.len() != candidate.listeners.len() {
        push("/spec/listeners".into(), "the number of listeners");
    } else {
        for (i, (old, new)) in active.listeners.iter().zip(&candidate.listeners).enumerate() {
            if old.id != new.id {
                push(format!("/spec/listeners/{i}/id"), "a listener id");
            }
            if old.address != new.address {
                push(format!("/spec/listeners/{i}/address"), "a listener address");
            }
            if old.protocol != new.protocol {
                push(format!("/spec/listeners/{i}/protocol"), "a listener protocol");
            }
            if old.http2 != new.http2 {
                push(format!("/spec/listeners/{i}/http2"), "a listener's http2 setting");
            }
            if old.tls != new.tls {
                push(format!("/spec/listeners/{i}/tls"), "a listener's certificate or key path");
            }
        }
    }
    let (old, new) = (&active.native.spec, &candidate.native.spec);
    if old.admin.socket_path != new.admin.socket_path {
        push("/spec/admin/socket_path".into(), "the admin socket path");
    }
    if old.telemetry.metrics_address != new.telemetry.metrics_address {
        push("/spec/telemetry/metrics_address".into(), "the metrics address");
    }
    problems
}
```

Replace `InFlight` in `limits.rs`:

```rust
/// Process-wide count of concurrently handled requests. The limit comes from
/// the snapshot each request pins (`limits.max_in_flight`), so a reload that
/// changes it applies to the next request without a restart.
#[derive(Debug, Default)]
pub struct InFlight {
    current: AtomicU64,
}

impl InFlight {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// Takes a slot if fewer than `max` are in use.
    pub fn try_acquire(self: &Arc<Self>, max: u64) -> Option<InFlightPermit> {
        let previous = self.current.fetch_add(1, Ordering::AcqRel);
        if previous >= max {
            self.current.fetch_sub(1, Ordering::AcqRel);
            return None;
        }
        Some(InFlightPermit(Arc::clone(self)))
    }

    pub fn current(&self) -> u64 {
        self.current.load(Ordering::Acquire)
    }
}
```

In `server.rs`, replace `let in_flight = InFlight::new(snapshot.config().native.spec.limits.max_in_flight);` with `let in_flight = InFlight::new();`.

In `proxy.rs` `request_filter`, replace the first statement:

```rust
        let max_in_flight = ctx.snapshot.config().native.spec.limits.max_in_flight;
        let Some(permit) = self.in_flight.try_acquire(max_in_flight) else {
            return respond(session, ctx, 503, "overloaded").await;
        };
```

If V7 has merged and wrapped this block (for example by counting overload rejections), keep its additions and change only the `try_acquire` call.

- [ ] **Step 4: Run the tests and the workspace**

Run:
```bash
cargo test --locked -p gateway-runtime --lib restart limits
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo fmt --all --check
```
Expected: the 3 restart tests and the limits test pass, and the workspace is green.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/restart.rs crates/gateway-runtime/src/limits.rs crates/gateway-runtime/src/proxy.rs crates/gateway-runtime/src/server.rs crates/gateway-runtime/src/lib.rs
git commit -m "Detect restart-only changes and take max_in_flight from the pinned snapshot

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Drain deadline, pinned lifecycle and the generation tracker

**Files:**
- Modify: `crates/gateway-runtime/src/lifecycle.rs` (seam stub), `crates/gateway-runtime/src/snapshot.rs`, `crates/gateway-runtime/src/proxy.rs`, `crates/gateway-runtime/src/lib.rs`
- Create: `crates/gateway-runtime/src/generation.rs`, `crates/gateway-runtime/tests/generations.rs`

**Interfaces:**
- Consumes:
  - The seam's `Lifecycle` (unit struct with `check_chunk`), called at the top of both body filters *(verify against merged code first)*.
  - V4's `Snapshot::policies() -> &Arc<PolicySet>`, `PolicySet::jwks_sources() -> Vec<JwksSource>` and `JwksRefresher::start(Vec<JwksSource>) -> Option<JwksRefresher>`.
  - V5's `Snapshot::with_plugins(Option<Arc<PluginSet>>)` and `PluginSet::prepare(&CompiledConfig, &Path) -> Result<Option<PluginSet>, Problem>`.
  - Each of the V4 and V5 names above: *verify against merged code first*.
- Produces:
  - `lifecycle::{Drain, Lifecycle, GENERATION_DRAINED}`:
    - `Drain::start(&self, Instant) -> bool`, `Drain::deadline(&self) -> Option<Instant>`, `Drain::expired(&self, Instant) -> bool`.
    - `Lifecycle::pinned(Arc<Drain>)`, `Lifecycle::check_chunk(&self) -> pingora::Result<()>`.
  - On `Snapshot`: `drain(&self) -> &Arc<Drain>`.
  - On `SnapshotStore`: `new_shared(Arc<Snapshot>)`, `publish_shared(&self, Arc<Snapshot>) -> Result<(), StaleGeneration>`.
  - `generation::{Generation, Prepared, Reset, GenerationTracker, RetainedInfo, RETAINED_LIMIT, DRAIN_GRACE, JANITOR_TICK, prepare_generation, spawn_janitor}`:
    - `Generation { pub snapshot: Arc<Snapshot>, pub jwks: Option<JwksRefresher> }` and `Generation::new(Snapshot) -> Generation`, which starts the refresher.
    - `Prepared { pub generation: Generation, pub resets: Vec<Reset> }`.
    - `Reset { pub kind: &'static str, pub id: String }`.
    - `prepare_generation(config: CompiledConfig, generation: u64, config_dir: &Path, previous: &Arc<Snapshot>) -> Result<Prepared, Problem>`. In V6a, `previous` is ignored and `resets` is empty.
    - `GenerationTracker::new(Generation)`, `activate(&self, Generation, Instant)`, `sweep(&self) -> Vec<Generation>` and `retained(&self) -> Vec<RetainedInfo { generation, pinned, draining }>`.
    - `spawn_janitor(Arc<GenerationTracker>, Arc<dyn Telemetry>) -> std::io::Result<()>`.

- [ ] **Step 1: Write the failing tests**

Create `crates/gateway-runtime/tests/generations.rs`:

```rust
use std::sync::Arc;
use std::time::{Duration, Instant};

use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
use gateway_runtime::{DRAIN_GRACE, Drain, Generation, GenerationTracker, Lifecycle, RETAINED_LIMIT, Snapshot};
use serde_json::Value;

fn compile() -> CompiledConfig {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../examples/standalone/gateway-minimal.json");
    let doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

fn generation(n: u64) -> Generation {
    Generation::new(Snapshot::prepare(compile(), n).unwrap())
}

#[test]
fn drain_starts_once_and_expires_at_its_deadline() {
    let drain = Drain::default();
    let now = Instant::now();
    assert!(!drain.expired(now));
    assert!(drain.start(now + Duration::from_secs(60)));
    assert!(!drain.start(now + Duration::from_secs(1)), "a deadline is set once");
    assert!(!drain.expired(now + Duration::from_secs(59)));
    assert!(drain.expired(now + Duration::from_secs(60)));
}

#[test]
fn lifecycle_fails_chunks_only_after_the_drain_deadline() {
    let drain = Arc::new(Drain::default());
    let lifecycle = Lifecycle::pinned(Arc::clone(&drain));
    assert!(lifecycle.check_chunk().is_ok());
    drain.start(Instant::now() - Duration::from_millis(1));
    let error = lifecycle.check_chunk().unwrap_err();
    assert_eq!(gateway_runtime::classify(&error), (503, "generation_drained"));
}

#[test]
fn retired_generations_are_held_until_no_request_pins_them() {
    let tracker = GenerationTracker::new(generation(1));
    // A request pins generation 1 before the reload.
    let pinned = Arc::clone(&tracker_active(&tracker));
    tracker.activate(generation(2), Instant::now());
    let retained = tracker.retained();
    assert_eq!(retained.len(), 1);
    assert_eq!((retained[0].generation, retained[0].pinned, retained[0].draining), (1, 1, false));
    assert!(tracker.sweep().is_empty(), "still pinned");
    drop(pinned);
    let drained = tracker.sweep();
    assert_eq!(drained.iter().map(|g| g.snapshot.generation()).collect::<Vec<_>>(), [1]);
    assert!(tracker.retained().is_empty());
}

#[test]
fn more_than_the_retained_limit_starts_the_drain_of_the_oldest() {
    let tracker = GenerationTracker::new(generation(1));
    let mut pins = vec![tracker_active(&tracker)];
    let now = Instant::now();
    for n in 2..=(RETAINED_LIMIT as u64 + 2) {
        tracker.activate(generation(n), now);
        pins.push(tracker_active(&tracker));
    }
    let retained = tracker.retained();
    assert_eq!(retained.len(), RETAINED_LIMIT + 1);
    // Only the oldest (beyond the newest RETAINED_LIMIT) drains.
    let draining: Vec<u64> = retained.iter().filter(|r| r.draining).map(|r| r.generation).collect();
    assert_eq!(draining, [1]);
    assert_eq!(pins[0].drain().deadline(), Some(now + DRAIN_GRACE));
}

/// The active snapshot, as a request would pin it.
fn tracker_active(tracker: &GenerationTracker) -> Arc<Snapshot> {
    tracker.active_snapshot()
}
```

The test needs `GenerationTracker::active_snapshot(&self) -> Arc<Snapshot>`; add it to the interface list above.

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test --locked -p gateway-runtime --test generations`
Expected: compile errors on the missing items (`Drain`, `Generation`, `GenerationTracker`, …).

- [ ] **Step 3: Fill in `lifecycle.rs`**

Replace the seam stub with:

```rust
//! Per-request lifecycle checks for the reload work (V6).
//!
//! A request pins its generation's `Drain`. When the generation tracker gives
//! that generation a drain deadline and the deadline passes, the next request
//! or response body chunk fails with `generation_drained` and Pingora closes
//! the connection (WebSocket frames included: the seam checks before the
//! upgraded-body early return).

use std::sync::{Arc, OnceLock};
use std::time::Instant;

use pingora::{Error, ErrorType, Result};

/// Error type of a request ended because its generation's drain deadline passed.
pub const GENERATION_DRAINED: &str = "generation_drained";

/// The drain deadline of one generation; set at most once.
#[derive(Debug, Default)]
pub struct Drain {
    deadline: OnceLock<Instant>,
}

impl Drain {
    /// Sets the deadline. Returns false if one was already set.
    pub fn start(&self, deadline: Instant) -> bool {
        self.deadline.set(deadline).is_ok()
    }

    pub fn deadline(&self) -> Option<Instant> {
        self.deadline.get().copied()
    }

    pub fn expired(&self, now: Instant) -> bool {
        self.deadline.get().is_some_and(|deadline| now >= *deadline)
    }
}

/// Lifecycle state of one request.
#[derive(Debug, Default)]
pub struct Lifecycle {
    drain: Option<Arc<Drain>>,
}

impl Lifecycle {
    /// The lifecycle of a request pinned to the generation owning `drain`.
    pub fn pinned(drain: Arc<Drain>) -> Self {
        Self { drain: Some(drain) }
    }

    /// Called before each request and response body chunk.
    pub fn check_chunk(&self) -> Result<()> {
        match &self.drain {
            Some(drain) if drain.expired(Instant::now()) => Err(Error::explain(
                ErrorType::Custom(GENERATION_DRAINED),
                "the request's configuration generation was drained",
            )),
            _ => Ok(()),
        }
    }
}
```

- [ ] **Step 4: Snapshot additions**

In `snapshot.rs`:
- Add `use crate::lifecycle::Drain;`.
- Add the field `drain: Arc<Drain>` with the doc comment `/// Set by the generation tracker when this generation must drain.`.
- Initialise it as `drain: Arc::new(Drain::default())` in every constructor (`prepare`, and V4's or V5's `build`-style helper if there is one).
- Add the accessor:

```rust
    pub fn drain(&self) -> &Arc<Drain> {
        &self.drain
    }
```

Replace `SnapshotStore::new` and `publish` with these (the existing tests keep compiling):

```rust
    pub fn new(initial: Snapshot) -> Self {
        Self::new_shared(Arc::new(initial))
    }

    pub fn new_shared(initial: Arc<Snapshot>) -> Self {
        Self {
            current: ArcSwap::new(initial),
            publish: Mutex::new(()),
        }
    }

    /// Activates `next` if its generation is newer than the active one.
    pub fn publish(&self, next: Snapshot) -> Result<(), StaleGeneration> {
        self.publish_shared(Arc::new(next))
    }

    /// Like `publish`, for a snapshot the caller keeps a handle to.
    pub fn publish_shared(&self, next: Arc<Snapshot>) -> Result<(), StaleGeneration> {
        let _guard = self.publish.lock().unwrap_or_else(|e| e.into_inner());
        let active = self.current.load().generation;
        if next.generation <= active {
            return Err(StaleGeneration {
                active,
                offered: next.generation,
            });
        }
        self.current.store(next);
        Ok(())
    }
```

- [ ] **Step 5: Pin the lifecycle in `proxy.rs`**

In `new_ctx`, build the lifecycle from the snapshot before the snapshot moves into the context, and replace the seam's `lifecycle: Lifecycle,` field initialiser:

```rust
        let lifecycle = Lifecycle::pinned(Arc::clone(snapshot.drain()));
```

```rust
            lifecycle,
```

In `classify`, add as the first match arm:

```rust
        Custom(crate::lifecycle::GENERATION_DRAINED) => (503, "generation_drained"),
```

- [ ] **Step 6: Create `generation.rs`**

```rust
//! Configuration generations: what one published configuration owns, how a
//! new one is prepared, and how retired ones are kept until no request pins
//! them. The tracker is always the last owner of a retired generation, so the
//! final drop (which joins Lua executor and JWKS refresh threads) runs on the
//! janitor thread, never on a Pingora worker.

use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use gateway_config::{CompiledConfig, Problem};
use serde_json::json;

use crate::events::{Level, Telemetry, emit};
use crate::jwks_refresh::JwksRefresher;
use crate::plugin_step::PluginSet;
use crate::snapshot::Snapshot;

/// Retired generations kept without a drain deadline.
pub const RETAINED_LIMIT: usize = 3;
/// How long a generation beyond `RETAINED_LIMIT` may keep serving requests.
pub const DRAIN_GRACE: Duration = Duration::from_secs(60);
/// How often the janitor drops unpinned retired generations.
pub const JANITOR_TICK: Duration = Duration::from_secs(1);

/// One published configuration and the background work it owns.
pub struct Generation {
    pub snapshot: Arc<Snapshot>,
    /// Keeps this generation's JWKS caches refreshed (V4). Replaced by the
    /// process-wide registry in V6b.
    pub jwks: Option<JwksRefresher>,
}

impl Generation {
    /// Wraps a prepared snapshot and starts refreshing its JWKS sources.
    pub fn new(snapshot: Snapshot) -> Self {
        let jwks = JwksRefresher::start(snapshot.policies().jwks_sources());
        Self {
            snapshot: Arc::new(snapshot),
            jwks,
        }
    }
}

/// Per-config state a reload replaced instead of carrying it over (V6b).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Reset {
    /// `rate_limit`, `jwks` or `lua_pool`.
    pub kind: &'static str,
    pub id: String,
}

/// The result of preparing a candidate configuration.
pub struct Prepared {
    pub generation: Generation,
    pub resets: Vec<Reset>,
}

/// Prepares `config` as generation `generation`. Blocking (file reads, DNS,
/// Lua compilation): call on a reload thread. V6a rebuilds every per-config
/// state; V6b carries unchanged state over from `previous`.
pub fn prepare_generation(
    config: CompiledConfig,
    generation: u64,
    config_dir: &Path,
    _previous: &Arc<Snapshot>,
) -> Result<Prepared, Problem> {
    let plugins = PluginSet::prepare(&config, config_dir)?.map(Arc::new);
    let snapshot = Snapshot::prepare(config, generation)?.with_plugins(plugins);
    Ok(Prepared {
        generation: Generation::new(snapshot),
        resets: Vec::new(),
    })
}

/// Waits until every JWKS cache of `generation` has keys, or `limit` passes.
/// Publishing proceeds either way: a JWT route without keys fails closed.
pub fn wait_for_jwks(generation: &Generation, limit: Duration) {
    let sources = generation.snapshot.policies().jwks_sources();
    let deadline = Instant::now() + limit;
    while Instant::now() < deadline {
        if sources.iter().all(|s| s.cache.keys(Instant::now()).is_some()) {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// What `/v1/status` reports for one retired generation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RetainedInfo {
    pub generation: u64,
    /// Requests still pinning it (approximate: `strong_count - 1`).
    pub pinned: usize,
    pub draining: bool,
}

struct TrackerState {
    active: Generation,
    retired: Vec<Generation>,
}

/// Owner of the active generation and of every retired one.
pub struct GenerationTracker {
    state: Mutex<TrackerState>,
}

impl GenerationTracker {
    pub fn new(active: Generation) -> Self {
        Self {
            state: Mutex::new(TrackerState {
                active,
                retired: Vec::new(),
            }),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, TrackerState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn active_snapshot(&self) -> Arc<Snapshot> {
        Arc::clone(&self.lock().active.snapshot)
    }

    /// Makes `next` the active generation (after `SnapshotStore::publish_shared`)
    /// and retires the previous one. Every retired generation beyond the newest
    /// `RETAINED_LIMIT` gets a drain deadline `now + DRAIN_GRACE`.
    pub fn activate(&self, next: Generation, now: Instant) {
        let mut state = self.lock();
        let previous = std::mem::replace(&mut state.active, next);
        state.retired.push(previous);
        let excess = state.retired.len().saturating_sub(RETAINED_LIMIT);
        for generation in &state.retired[..excess] {
            generation.snapshot.drain().start(now + DRAIN_GRACE);
        }
    }

    /// Removes the retired generations no request pins any more and returns
    /// them. The caller drops them outside the lock: dropping joins threads.
    pub fn sweep(&self) -> Vec<Generation> {
        let mut state = self.lock();
        let (done, kept): (Vec<Generation>, Vec<Generation>) = std::mem::take(&mut state.retired)
            .into_iter()
            .partition(|g| Arc::strong_count(&g.snapshot) == 1);
        state.retired = kept;
        done
    }

    pub fn retained(&self) -> Vec<RetainedInfo> {
        self.lock()
            .retired
            .iter()
            .map(|g| RetainedInfo {
                generation: g.snapshot.generation(),
                pinned: Arc::strong_count(&g.snapshot) - 1,
                draining: g.snapshot.drain().deadline().is_some(),
            })
            .collect()
    }
}

/// Starts the thread that drops drained generations every `JANITOR_TICK`.
pub fn spawn_janitor(
    tracker: Arc<GenerationTracker>,
    telemetry: Arc<dyn Telemetry>,
) -> std::io::Result<()> {
    std::thread::Builder::new()
        .name("generations".into())
        .spawn(move || {
            loop {
                std::thread::sleep(JANITOR_TICK);
                for generation in tracker.sweep() {
                    let number = generation.snapshot.generation();
                    drop(generation);
                    emit(Level::Info, "generation_drained", json!({ "generation": number }));
                    telemetry.generation_drained(number);
                }
                telemetry.retained_generations(tracker.retained().len() as u64);
            }
        })
        .map(|_| ())
}
```

`Telemetry::retained_generations` is added in Task 3, Step 3. If V7 has merged, it already exists; keep one copy.

In `lib.rs`, add `mod generation;` and these re-exports:

```rust
pub use generation::{
    DRAIN_GRACE, Generation, GenerationTracker, JANITOR_TICK, Prepared, RETAINED_LIMIT, Reset,
    RetainedInfo, prepare_generation, spawn_janitor, wait_for_jwks,
};
pub use lifecycle::{Drain, GENERATION_DRAINED, Lifecycle};
```

Replace the seam's `pub use lifecycle::Lifecycle;` with the line above.

- [ ] **Step 7: Run the tests**

Run:
```bash
cargo test --locked -p gateway-runtime --test generations
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: all 4 tests in `generations.rs` pass and the workspace is green. Then remove the `.start(now + DRAIN_GRACE)` call in `activate` temporarily. `more_than_the_retained_limit_starts_the_drain_of_the_oldest` must fail. Restore the call.

- [ ] **Step 8: Commit**

```bash
git add crates/gateway-runtime/src/lifecycle.rs crates/gateway-runtime/src/snapshot.rs crates/gateway-runtime/src/proxy.rs crates/gateway-runtime/src/generation.rs crates/gateway-runtime/src/lib.rs crates/gateway-runtime/tests/generations.rs
git commit -m "Track configuration generations and drain retired ones off the request path

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: The reloader

**Files:**
- Create: `crates/gateway-runtime/src/reload.rs`, `crates/gateway-runtime/tests/reload.rs`
- Modify: `crates/gateway-runtime/src/events.rs`, `crates/gateway-runtime/src/lib.rs`

**Interfaces:**
- Consumes:
  - `restart_required` (Task 1).
  - `GenerationTracker`, `prepare_generation`, `wait_for_jwks`, `Prepared` (Task 2).
  - `unavailable_capabilities`, `startup_warnings`.
  - The seam's `emit`, `Level` and `Telemetry` *(verify against merged code first)*.
- Produces:
  - `reload::{Reloader, ReloaderParts, ReloadOutcome, ReloadReport, ActiveInfo, Trigger, Loaded, Loader, PrepareFn, PREPARE_TIMEOUT, JWKS_PREFETCH}`.
  - `pub type Loader = dyn Fn(&Path) -> Result<Loaded, Vec<Problem>> + Send + Sync;`
  - `pub type PrepareFn = dyn Fn(CompiledConfig, u64, &Path, &Arc<Snapshot>) -> Result<Prepared, Problem> + Send + Sync;`
  - `Reloader::new(ReloaderParts) -> Reloader`, `reload(&self, Trigger, wait: bool) -> ReloadOutcome`, `active(&self) -> ActiveInfo`, `last(&self) -> Option<ReloadReport>`.
  - `ReloadOutcome::{result(&self) -> &'static str, problems(&self) -> &[Problem]}`.
  - Two new `Telemetry` default methods: `config_published(&self, &CompiledConfig)` and `retained_generations(&self, u64)`.

- [ ] **Step 1: Write the failing tests**

Create `crates/gateway-runtime/tests/reload.rs`:

```rust
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use gateway_config::{CompileContext, CompiledConfig, Problem, compile_config, parse_config};
use gateway_runtime::{
    Generation, GenerationTracker, Loaded, NoTelemetry, Prepared, ReloadOutcome, Reloader,
    ReloaderParts, Snapshot, SnapshotStore, Trigger, prepare_generation,
};
use serde_json::{Value, json};

fn doc() -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../examples/standalone/gateway-minimal.json");
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

fn compile(doc: &Value) -> CompiledConfig {
    let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
    compile_config(native, &CompileContext::standalone()).unwrap()
}

/// A reloader whose loader returns whatever `next` holds.
struct Fixture {
    reloader: Arc<Reloader>,
    store: Arc<SnapshotStore>,
    next: Arc<Mutex<Result<Value, Vec<Problem>>>>,
    ready: Arc<AtomicBool>,
    shutting_down: Arc<AtomicBool>,
}

fn fixture_with(prepare: Box<gateway_runtime::PrepareFn>, timeout: Duration) -> Fixture {
    let first = Generation::new(Snapshot::prepare(compile(&doc()), 1).unwrap());
    let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
    let tracker = Arc::new(GenerationTracker::new(first));
    let next: Arc<Mutex<Result<Value, Vec<Problem>>>> = Arc::new(Mutex::new(Ok(doc())));
    let source = Arc::clone(&next);
    let ready = Arc::new(AtomicBool::new(true));
    let shutting_down = Arc::new(AtomicBool::new(false));
    let reloader = Arc::new(Reloader::new(ReloaderParts {
        path: PathBuf::from("/nonexistent/gateway.json"),
        loader: Box::new(move |_path: &Path| {
            let doc = source.lock().unwrap().clone()?;
            let sha256 = format!("{:x}", doc.to_string().len());
            Ok(Loaded { config: compile(&doc), sha256 })
        }),
        prepare,
        prepare_timeout: timeout,
        store: Arc::clone(&store),
        tracker,
        telemetry: Arc::new(NoTelemetry),
        ready: Arc::clone(&ready),
        shutting_down: Arc::clone(&shutting_down),
        initial_sha256: "initial".into(),
    }));
    Fixture { reloader, store, next, ready, shutting_down }
}

fn fixture() -> Fixture {
    fixture_with(Box::new(prepare_generation), Duration::from_secs(30))
}

#[test]
fn a_valid_reload_publishes_the_next_generation() {
    let f = fixture();
    let mut changed = doc();
    changed["spec"]["limits"]["max_in_flight"] = json!(5);
    *f.next.lock().unwrap() = Ok(changed);
    match f.reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied { generation, previous, changed, .. } => {
            assert_eq!((generation, previous, changed), (2, 1, true));
        }
        other => panic!("unexpected {other:?}"),
    }
    assert_eq!(f.store.load().generation(), 2);
    assert_eq!(f.store.load().config().native.spec.limits.max_in_flight, 5);
    let last = f.reloader.last().unwrap();
    assert_eq!((last.result, last.trigger), ("ok", Trigger::Admin));
    assert_eq!(f.reloader.active().generation, 2);
}

#[test]
fn invalid_and_restart_required_reloads_keep_the_active_generation() {
    let f = fixture();
    *f.next.lock().unwrap() = Err(vec![Problem::new("INVALID_VALUE", "/spec/x", "bad")]);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "invalid");
    let mut moved = doc();
    moved["spec"]["listeners"][0]["address"] = json!("127.0.0.1:18099");
    *f.next.lock().unwrap() = Ok(moved);
    let outcome = f.reloader.reload(Trigger::Signal, false);
    assert_eq!(outcome.result(), "restart_required");
    assert_eq!(outcome.problems()[0].pointer, "/spec/listeners/0/address");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn reloads_are_refused_before_ready_and_while_shutting_down() {
    let f = fixture();
    f.ready.store(false, std::sync::atomic::Ordering::SeqCst);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "not_ready");
    f.ready.store(true, std::sync::atomic::Ordering::SeqCst);
    f.shutting_down.store(true, std::sync::atomic::Ordering::SeqCst);
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "shutting_down");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn a_concurrent_admin_reload_is_busy_and_a_waiting_one_runs_after() {
    let (entered_tx, entered_rx) = mpsc::channel::<()>();
    let (release_tx, release_rx) = mpsc::channel::<()>();
    let release_rx = Arc::new(Mutex::new(release_rx));
    let gate = Mutex::new(Some(entered_tx));
    let f = fixture_with(
        Box::new(move |config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
            if let Some(tx) = gate.lock().unwrap().take() {
                tx.send(()).unwrap();
                release_rx.lock().unwrap().recv().unwrap();
            }
            prepare_generation(config, generation, dir, previous)
        }),
        Duration::from_secs(30),
    );
    let first = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Admin, false))
    };
    entered_rx.recv_timeout(Duration::from_secs(10)).unwrap();
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "busy");
    let waiting = {
        let reloader = Arc::clone(&f.reloader);
        std::thread::spawn(move || reloader.reload(Trigger::Signal, true))
    };
    release_tx.send(()).unwrap();
    assert_eq!(first.join().unwrap().result(), "ok");
    assert_eq!(waiting.join().unwrap().result(), "ok");
    assert_eq!(f.store.load().generation(), 3);
}

#[test]
fn a_prepare_past_the_deadline_times_out_and_keeps_the_generation() {
    let f = fixture_with(
        Box::new(|config: CompiledConfig, generation: u64, dir: &Path, previous: &Arc<Snapshot>| {
            std::thread::sleep(Duration::from_secs(2));
            prepare_generation(config, generation, dir, previous)
        }),
        Duration::from_millis(100),
    );
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "timeout");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn a_panicking_prepare_is_internal_and_keeps_the_generation() {
    let f = fixture_with(
        Box::new(|_: CompiledConfig, _: u64, _: &Path, _: &Arc<Snapshot>| -> Result<Prepared, Problem> {
            panic!("prepare exploded")
        }),
        Duration::from_secs(5),
    );
    assert_eq!(f.reloader.reload(Trigger::Admin, false).result(), "internal");
    assert_eq!(f.store.load().generation(), 1);
}

#[test]
fn an_identical_file_publishes_a_new_generation_marked_unchanged() {
    let f = fixture();
    let first = f.reloader.reload(Trigger::Admin, false);
    assert!(matches!(first, ReloadOutcome::Applied { changed: true, .. }));
    let second = f.reloader.reload(Trigger::Admin, false);
    assert!(matches!(second, ReloadOutcome::Applied { generation: 3, changed: false, .. }));
}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test --locked -p gateway-runtime --test reload`
Expected: compile errors on the missing `Reloader`, `ReloaderParts`, … items.

- [ ] **Step 3: Extend `Telemetry` in `events.rs`**

Add these to the trait. If V7 has merged, `retained_generations` already exists with this exact signature; keep one copy.

```rust
    /// A reload published `config` (V7 prunes removed routes and applies the
    /// log level here).
    fn config_published(&self, _config: &gateway_config::CompiledConfig) {}
    /// Number of retired configuration generations still held.
    fn retained_generations(&self, _count: u64) {}
```

- [ ] **Step 4: Create `reload.rs`**

```rust
//! Atomic reload (spec §3.1): load → capability gate → restart check →
//! prepare on its own thread with a deadline → JWKS prefetch → publish →
//! retire. Never runs on a Pingora worker. Any failure before publish keeps
//! the active generation.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, TryLockError};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use gateway_config::{CompiledConfig, Problem};
use serde_json::json;

use crate::capability::{startup_warnings, unavailable_capabilities};
use crate::events::{Level, Telemetry, emit};
use crate::generation::{GenerationTracker, Prepared, wait_for_jwks};
use crate::restart::restart_required;
use crate::snapshot::{Snapshot, SnapshotStore};

/// Longest a prepare may take before the reload reports `timeout`.
pub const PREPARE_TIMEOUT: Duration = Duration::from_secs(30);
/// Longest a reload waits for new JWKS caches before publishing anyway.
pub const JWKS_PREFETCH: Duration = Duration::from_secs(5);

/// A configuration file read and compiled for a reload.
pub struct Loaded {
    pub config: CompiledConfig,
    /// Lower-case hex SHA-256 of the file bytes.
    pub sha256: String,
}

/// Reads and compiles the configuration file.
pub type Loader = dyn Fn(&Path) -> Result<Loaded, Vec<Problem>> + Send + Sync;

/// Prepares a configuration as a generation, given the active snapshot.
pub type PrepareFn =
    dyn Fn(CompiledConfig, u64, &Path, &Arc<Snapshot>) -> Result<Prepared, Problem> + Send + Sync;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Trigger {
    Admin,
    Signal,
}

impl Trigger {
    pub fn as_str(self) -> &'static str {
        match self {
            Trigger::Admin => "admin",
            Trigger::Signal => "sighup",
        }
    }
}

#[derive(Debug)]
pub enum ReloadOutcome {
    Applied {
        generation: u64,
        previous: u64,
        changed: bool,
        warnings: Vec<Problem>,
    },
    /// The file is unreadable or invalid, or preparing it failed.
    Invalid(Vec<Problem>),
    RestartRequired(Vec<Problem>),
    /// Another reload is running (admin reloads do not wait).
    Busy,
    NotReady,
    ShuttingDown,
    Timeout,
    Internal,
}

impl ReloadOutcome {
    /// Closed set: `ok`, `invalid`, `restart_required`, `busy`, `not_ready`,
    /// `shutting_down`, `timeout`, `internal`.
    pub fn result(&self) -> &'static str {
        match self {
            ReloadOutcome::Applied { .. } => "ok",
            ReloadOutcome::Invalid(_) => "invalid",
            ReloadOutcome::RestartRequired(_) => "restart_required",
            ReloadOutcome::Busy => "busy",
            ReloadOutcome::NotReady => "not_ready",
            ReloadOutcome::ShuttingDown => "shutting_down",
            ReloadOutcome::Timeout => "timeout",
            ReloadOutcome::Internal => "internal",
        }
    }

    pub fn problems(&self) -> &[Problem] {
        match self {
            ReloadOutcome::Invalid(problems) | ReloadOutcome::RestartRequired(problems) => problems,
            _ => &[],
        }
    }
}

/// The outcome of the last reload that ran (not `busy`).
#[derive(Debug, Clone)]
pub struct ReloadReport {
    pub at_ms: u64,
    pub trigger: Trigger,
    pub result: &'static str,
    pub problems: Vec<Problem>,
}

/// The active generation as `/v1/status` reports it.
#[derive(Debug, Clone)]
pub struct ActiveInfo {
    pub generation: u64,
    pub config_sha256: String,
    pub activated_at_ms: u64,
}

pub struct ReloaderParts {
    /// The canonical configuration path (fixed at startup).
    pub path: PathBuf,
    pub loader: Box<Loader>,
    pub prepare: Box<PrepareFn>,
    pub prepare_timeout: Duration,
    pub store: Arc<SnapshotStore>,
    pub tracker: Arc<GenerationTracker>,
    pub telemetry: Arc<dyn Telemetry>,
    /// Set by the readiness thread once every listener accepts.
    pub ready: Arc<AtomicBool>,
    /// Set when a shutdown signal arrived.
    pub shutting_down: Arc<AtomicBool>,
    pub initial_sha256: String,
}

struct State {
    active: ActiveInfo,
    last: Option<ReloadReport>,
}

pub struct Reloader {
    path: PathBuf,
    config_dir: PathBuf,
    loader: Box<Loader>,
    prepare: Arc<PrepareFn>,
    prepare_timeout: Duration,
    store: Arc<SnapshotStore>,
    tracker: Arc<GenerationTracker>,
    telemetry: Arc<dyn Telemetry>,
    ready: Arc<AtomicBool>,
    shutting_down: Arc<AtomicBool>,
    running: Mutex<()>,
    state: Mutex<State>,
}

fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

enum PrepareError {
    Timeout,
    Panicked,
}

impl Reloader {
    pub fn new(parts: ReloaderParts) -> Self {
        let config_dir = parts
            .path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| PathBuf::from("/"));
        let generation = parts.store.load().generation();
        Self {
            path: parts.path,
            config_dir,
            loader: parts.loader,
            prepare: Arc::from(parts.prepare),
            prepare_timeout: parts.prepare_timeout,
            store: parts.store,
            tracker: parts.tracker,
            telemetry: parts.telemetry,
            ready: parts.ready,
            shutting_down: parts.shutting_down,
            running: Mutex::new(()),
            state: Mutex::new(State {
                active: ActiveInfo {
                    generation,
                    config_sha256: parts.initial_sha256,
                    activated_at_ms: now_ms(),
                },
                last: None,
            }),
        }
    }

    fn lock_state(&self) -> std::sync::MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn active(&self) -> ActiveInfo {
        self.lock_state().active.clone()
    }

    pub fn last(&self) -> Option<ReloadReport> {
        self.lock_state().last.clone()
    }

    pub fn tracker(&self) -> &Arc<GenerationTracker> {
        &self.tracker
    }

    /// Runs one reload. With `wait` false (admin) a running reload makes this
    /// one `Busy`; with `wait` true (SIGHUP) it runs after the running one.
    pub fn reload(&self, trigger: Trigger, wait: bool) -> ReloadOutcome {
        if !self.ready.load(Ordering::SeqCst) {
            return self.finish(trigger, ReloadOutcome::NotReady);
        }
        if self.shutting_down.load(Ordering::SeqCst) {
            return self.finish(trigger, ReloadOutcome::ShuttingDown);
        }
        let _running = if wait {
            self.running.lock().unwrap_or_else(|e| e.into_inner())
        } else {
            match self.running.try_lock() {
                Ok(guard) => guard,
                Err(TryLockError::WouldBlock) => return ReloadOutcome::Busy,
                Err(TryLockError::Poisoned(e)) => e.into_inner(),
            }
        };
        let outcome = self.run();
        self.finish(trigger, outcome)
    }

    fn run(&self) -> ReloadOutcome {
        let loaded = match (self.loader)(&self.path) {
            Ok(loaded) => loaded,
            Err(problems) => return ReloadOutcome::Invalid(problems),
        };
        let unavailable = unavailable_capabilities(&loaded.config);
        if !unavailable.is_empty() {
            return ReloadOutcome::Invalid(unavailable);
        }
        let active = self.store.load();
        let restart = restart_required(active.config(), &loaded.config);
        if !restart.is_empty() {
            return ReloadOutcome::RestartRequired(restart);
        }
        let warnings = startup_warnings(&loaded.config);
        let previous = active.generation();
        let prepared = match self.prepare_with_deadline(loaded.config, previous + 1, active) {
            Ok(Ok(prepared)) => prepared,
            Ok(Err(problem)) => return ReloadOutcome::Invalid(vec![problem]),
            Err(PrepareError::Timeout) => return ReloadOutcome::Timeout,
            Err(PrepareError::Panicked) => return ReloadOutcome::Internal,
        };
        wait_for_jwks(&prepared.generation, crate::reload::JWKS_PREFETCH);
        let snapshot = Arc::clone(&prepared.generation.snapshot);
        if self.store.publish_shared(Arc::clone(&snapshot)).is_err() {
            return ReloadOutcome::Internal;
        }
        self.tracker.activate(prepared.generation, Instant::now());
        for reset in &prepared.resets {
            emit(Level::Info, "state_reset", json!({ "kind": reset.kind, "id": reset.id }));
            self.telemetry.state_reset(reset.kind, &reset.id);
        }
        self.telemetry.config_published(snapshot.config());
        self.telemetry
            .retained_generations(self.tracker.retained().len() as u64);
        let mut state = self.lock_state();
        let changed = state.active.config_sha256 != loaded.sha256;
        state.active = ActiveInfo {
            generation: snapshot.generation(),
            config_sha256: loaded.sha256,
            activated_at_ms: now_ms(),
        };
        ReloadOutcome::Applied {
            generation: snapshot.generation(),
            previous,
            changed,
            warnings,
        }
    }

    /// Runs `prepare` on its own thread and waits at most `prepare_timeout`.
    /// A timed-out prepare keeps running; its result is dropped on its thread.
    fn prepare_with_deadline(
        &self,
        config: CompiledConfig,
        generation: u64,
        active: Arc<Snapshot>,
    ) -> Result<Result<Prepared, Problem>, PrepareError> {
        let (tx, rx) = mpsc::sync_channel(1);
        let prepare = Arc::clone(&self.prepare);
        let dir = self.config_dir.clone();
        std::thread::Builder::new()
            .name("reload-prepare".into())
            .spawn(move || {
                let _ = tx.send(prepare(config, generation, &dir, &active));
            })
            .map_err(|_| PrepareError::Panicked)?;
        match rx.recv_timeout(self.prepare_timeout) {
            Ok(result) => Ok(result),
            Err(RecvTimeoutError::Timeout) => Err(PrepareError::Timeout),
            Err(RecvTimeoutError::Disconnected) => Err(PrepareError::Panicked),
        }
    }

    /// Records the outcome, logs one `reload` event and reports the result.
    fn finish(&self, trigger: Trigger, outcome: ReloadOutcome) -> ReloadOutcome {
        let result = outcome.result();
        let problems: Vec<_> = outcome
            .problems()
            .iter()
            .map(|p| json!({ "code": p.code, "pointer": p.pointer }))
            .collect();
        let mut fields = json!({ "trigger": trigger.as_str(), "result": result, "problems": problems });
        if let ReloadOutcome::Applied { generation, previous, changed, .. } = &outcome {
            fields["generation"] = json!(generation);
            fields["previous"] = json!(previous);
            fields["changed"] = json!(changed);
        }
        let level = if matches!(outcome, ReloadOutcome::Applied { .. }) { Level::Info } else { Level::Warn };
        emit(level, "reload", fields);
        if !matches!(outcome, ReloadOutcome::Busy) {
            self.telemetry.reload_result(result);
            self.lock_state().last = Some(ReloadReport {
                at_ms: now_ms(),
                trigger,
                result,
                problems: outcome.problems().to_vec(),
            });
        }
        outcome
    }
}
```

In `lib.rs`, add `mod reload;` and:

```rust
pub use reload::{
    ActiveInfo, JWKS_PREFETCH, Loaded, Loader, PREPARE_TIMEOUT, PrepareFn, ReloadOutcome,
    ReloadReport, Reloader, ReloaderParts, Trigger,
};
```

The `problems` field of the `reload` event carries only codes and pointers. A problem message is fixed text, but it is still left out of the event line.

- [ ] **Step 5: Run the tests**

Run:
```bash
cargo test --locked -p gateway-runtime --test reload
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo fmt --all --check
```
Expected: all 7 reload tests pass. The prepare-timeout test returns after about 100 ms, not 2 s. The panicking-prepare test prints the panic message and passes.

Mutation checks; restore each change afterwards:
- Replace `self.running.try_lock()` with `.lock()`: `a_concurrent_admin_reload_is_busy…` must fail (it hangs or reports `ok`, so run it with a timeout).
- Remove the `!self.ready.load(…)` check: `reloads_are_refused_before_ready…` must fail.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-runtime/src/reload.rs crates/gateway-runtime/src/events.rs crates/gateway-runtime/src/lib.rs crates/gateway-runtime/tests/reload.rs
git commit -m "Add the reloader: gate, restart check, bounded prepare, publish, retire

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: The admin socket server

**Files:**
- Create: `apps/gatewayd/src/admin.rs`
- Modify: `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/main.rs`

**Interfaces:**
- Consumes: `Reloader`, `ReloadOutcome`, `Trigger`, `GenerationTracker::retained` (Tasks 2–3).
- Produces:
  - `admin::{ADMIN_UNAVAILABLE, AdminSocket, AdminState, AdminServer, bind, serve, MAX_HEAD_BYTES, MAX_CONNECTIONS, IO_TIMEOUT}`.
  - `bind(path: &Path) -> Result<AdminSocket, Problem>`.
  - `serve(socket: AdminSocket, state: Arc<AdminState>) -> std::io::Result<AdminServer>`. The socket file is removed when `AdminServer` drops.
  - `pub struct AdminState { pub reloader: Arc<Reloader>, pub ready: Arc<AtomicBool>, pub shutting_down: Arc<AtomicBool>, pub listeners: serde_json::Value, pub capabilities: Vec<&'static str> }`.

- [ ] **Step 1: Add the dependencies**

In `apps/gatewayd/Cargo.toml` `[dependencies]`, add:

```toml
httparse = "=1.10.1"
openssl.workspace = true
tokio = { workspace = true, features = ["rt", "signal"] }
```

`tokio` is needed in Task 5 and `openssl` in Task 5 Step 1; both are added here so that `Cargo.lock` changes once. Run `cargo build -p gatewayd` once without `--locked`. Then `git diff Cargo.lock` must show only new dependency lines under `gatewayd`.

- [ ] **Step 2: Write the failing tests**

Add the tests at the bottom of the new `apps/gatewayd/src/admin.rs`; they drive a real `UnixListener`. Start the file with `#[cfg(test)] mod tests` only, and put the implementation above it in Step 4.

```rust
#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;
    use std::os::unix::net::UnixStream;

    fn private_dir() -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "zaaf-admin-test-{}-{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::SeqCst)
        ));
        std::fs::create_dir(&dir).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        dir
    }

    #[test]
    fn binds_with_mode_0660_and_refuses_a_live_socket() {
        let dir = private_dir();
        let path = dir.join("admin.sock");
        let socket = bind(&path).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o660);
        let problem = bind(&path).err().unwrap();
        assert_eq!((problem.code, problem.pointer.as_str()), (ADMIN_UNAVAILABLE, POINTER));
        drop(socket);
        assert!(!path.exists(), "the socket file is removed on drop");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_stale_socket_is_replaced() {
        let dir = private_dir();
        let path = dir.join("admin.sock");
        // A socket file nobody listens on.
        drop(std::os::unix::net::UnixListener::bind(&path).unwrap());
        assert!(path.exists());
        let socket = bind(&path).unwrap();
        assert!(UnixStream::connect(&path).is_ok());
        drop(socket);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn refuses_a_regular_file_and_a_world_writable_directory() {
        let dir = private_dir();
        let file = dir.join("admin.sock");
        std::fs::write(&file, b"keep me").unwrap();
        assert_eq!(bind(&file).err().unwrap().code, ADMIN_UNAVAILABLE);
        assert_eq!(std::fs::read(&file).unwrap(), b"keep me", "never deleted");
        let open = dir.join("open");
        std::fs::create_dir(&open).unwrap();
        std::fs::set_permissions(&open, std::fs::Permissions::from_mode(0o777)).unwrap();
        let problem = bind(&open.join("admin.sock")).err().unwrap();
        assert!(!problem.message.contains("open"), "no path in messages");
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn parses_heads_and_rejects_bodies_oversize_heads_and_garbage() {
        let parse = |bytes: &[u8]| parse_head(bytes);
        assert!(matches!(parse(b"GET /health/live HTTP/1.1\r\n\r\n"), Head::Complete(r) if r.method == "GET" && r.path == "/health/live"));
        assert!(matches!(parse(b"GET /health/li"), Head::Partial));
        assert!(matches!(parse(b"POST /v1/reload HTTP/1.1\r\ncontent-length: 3\r\n\r\nabc"), Head::Reject(400, "body_not_allowed")));
        assert!(matches!(parse(b"POST /v1/reload HTTP/1.1\r\nContent-Length: 0\r\n\r\n"), Head::Complete(_)));
        assert!(matches!(parse(b"\x00\x01 nonsense\r\n\r\n"), Head::Reject(400, "bad_request")));
    }

    #[test]
    fn routes_methods_and_unknown_paths() {
        assert_eq!(allowed("/health/live"), Some("GET"));
        assert_eq!(allowed("/v1/reload"), Some("POST"));
        assert_eq!(allowed("/nope"), None);
    }
}
```

In `main.rs`, add `mod admin;`.

- [ ] **Step 3: Run them to verify they fail**

Run: `cargo test --locked -p gatewayd --bin gatewayd admin::`
Expected: compile errors on the missing `bind`, `parse_head`, `allowed`, … items.

- [ ] **Step 4: Implement `admin.rs`**

Put this above the test module:

```rust
//! The admin Unix socket (spec §3.1): `GET /health/live`, `GET /health/ready`,
//! `GET /v1/status`, `POST /v1/reload`. A minimal HTTP/1.1 server on its own
//! threads (not a Pingora service: Pingora's UDS bind deletes whatever file
//! the path names). Access control is the socket file's permissions: mode
//! 0660, the process group.

use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{FileTypeExt, MetadataExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::time::Duration;

use gateway_config::Problem;
use gateway_runtime::{ReloadOutcome, Reloader, Trigger};
use serde_json::{Value, json};

pub const ADMIN_UNAVAILABLE: &str = "ADMIN_UNAVAILABLE";
const POINTER: &str = "/spec/admin/socket_path";
/// Largest request head the admin server reads.
pub const MAX_HEAD_BYTES: usize = 8 * 1024;
/// Read and write timeout per connection.
pub const IO_TIMEOUT: Duration = Duration::from_secs(5);
/// Connections served at once; more get 503 `busy`.
pub const MAX_CONNECTIONS: usize = 8;

static NEXT_ID: AtomicU64 = AtomicU64::new(1);

/// The bound admin socket. The file is removed when this drops.
pub struct AdminSocket {
    listener: UnixListener,
    path: PathBuf,
}

impl Drop for AdminSocket {
    fn drop(&mut self) {
        let is_socket = std::fs::symlink_metadata(&self.path)
            .map(|m| m.file_type().is_socket())
            .unwrap_or(false);
        if is_socket {
            let _ = std::fs::remove_file(&self.path);
        }
    }
}

fn unavailable(message: impl Into<String>) -> Problem {
    Problem::new(ADMIN_UNAVAILABLE, POINTER, message)
}

/// Binds the admin socket: the directory must exist and not be writable by
/// every user; a stale socket file is replaced; a live socket or any other
/// file is refused. Binds a temporary name, sets mode 0660, then renames it
/// into place so the socket is never reachable with wider permissions.
pub fn bind(path: &Path) -> Result<AdminSocket, Problem> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    match std::fs::metadata(parent) {
        Ok(meta) if meta.is_dir() => {
            if meta.mode() & 0o002 != 0 {
                return Err(unavailable(
                    "the admin socket's directory must not be writable by every user",
                ));
            }
        }
        _ => return Err(unavailable("the admin socket's directory does not exist")),
    }
    match std::fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_socket() => match UnixStream::connect(path) {
            Ok(_) => return Err(unavailable("another process is serving this admin socket")),
            Err(e) if e.kind() == ErrorKind::ConnectionRefused => std::fs::remove_file(path)
                .map_err(|e| unavailable(format!("cannot replace a stale admin socket: {}", e.kind())))?,
            Err(e) => return Err(unavailable(format!("cannot check the admin socket: {}", e.kind()))),
        },
        Ok(_) => return Err(unavailable("the admin socket path exists and is not a socket")),
        Err(e) if e.kind() == ErrorKind::NotFound => {}
        Err(e) => return Err(unavailable(format!("cannot check the admin socket: {}", e.kind()))),
    }
    let mut temporary = path.as_os_str().to_owned();
    temporary.push(format!(".tmp.{}", std::process::id()));
    let temporary = PathBuf::from(temporary);
    if let Ok(meta) = std::fs::symlink_metadata(&temporary) {
        if !meta.file_type().is_socket() {
            return Err(unavailable("the admin socket's temporary path exists and is not a socket"));
        }
        let _ = std::fs::remove_file(&temporary);
    }
    let listener = UnixListener::bind(&temporary)
        .map_err(|e| unavailable(format!("cannot bind the admin socket: {}", e.kind())))?;
    let finish = std::fs::set_permissions(&temporary, std::fs::Permissions::from_mode(0o660))
        .and_then(|()| std::fs::rename(&temporary, path));
    if let Err(e) = finish {
        let _ = std::fs::remove_file(&temporary);
        return Err(unavailable(format!("cannot bind the admin socket: {}", e.kind())));
    }
    Ok(AdminSocket {
        listener,
        path: path.to_path_buf(),
    })
}

/// What the admin endpoints read.
pub struct AdminState {
    pub reloader: Arc<Reloader>,
    pub ready: Arc<AtomicBool>,
    pub shutting_down: Arc<AtomicBool>,
    /// `[{ "id", "address" }]` of the listeners.
    pub listeners: Value,
    /// Names of the enforced capabilities.
    pub capabilities: Vec<&'static str>,
}

/// The running admin server; dropping it removes the socket file.
pub struct AdminServer {
    _socket: AdminSocket,
}

/// Starts the accept thread (`admin`). Each connection is served on its own
/// thread (`admin-conn`), at most `MAX_CONNECTIONS` at once.
pub fn serve(socket: AdminSocket, state: Arc<AdminState>) -> std::io::Result<AdminServer> {
    let listener = socket.listener.try_clone()?;
    std::thread::Builder::new()
        .name("admin".into())
        .spawn(move || accept_loop(listener, state))?;
    Ok(AdminServer { _socket: socket })
}

fn accept_loop(listener: UnixListener, state: Arc<AdminState>) {
    let active = Arc::new(AtomicUsize::new(0));
    loop {
        let mut stream = match listener.accept() {
            Ok((stream, _)) => stream,
            Err(_) => {
                // EMFILE and friends: back off instead of spinning.
                std::thread::sleep(Duration::from_millis(100));
                continue;
            }
        };
        let _ = stream.set_read_timeout(Some(IO_TIMEOUT));
        let _ = stream.set_write_timeout(Some(IO_TIMEOUT));
        if active.fetch_add(1, Ordering::SeqCst) >= MAX_CONNECTIONS {
            active.fetch_sub(1, Ordering::SeqCst);
            let _ = stream.write_all(&problem(503, "busy", "too many admin connections", &[]).bytes());
            continue;
        }
        let state = Arc::clone(&state);
        let counter = Arc::clone(&active);
        let spawned = std::thread::Builder::new()
            .name("admin-conn".into())
            .spawn(move || {
                handle(stream, &state);
                counter.fetch_sub(1, Ordering::SeqCst);
            });
        if spawned.is_err() {
            active.fetch_sub(1, Ordering::SeqCst);
        }
    }
}

struct Request {
    method: String,
    path: String,
}

enum Head {
    Complete(Request),
    Partial,
    Reject(u16, &'static str),
}

fn parse_head(bytes: &[u8]) -> Head {
    let mut headers = [httparse::EMPTY_HEADER; 32];
    let mut request = httparse::Request::new(&mut headers);
    match request.parse(bytes) {
        Ok(httparse::Status::Complete(_)) => {
            for header in request.headers.iter() {
                let body = header.name.eq_ignore_ascii_case("transfer-encoding")
                    || (header.name.eq_ignore_ascii_case("content-length") && header.value != b"0");
                if body {
                    return Head::Reject(400, "body_not_allowed");
                }
            }
            Head::Complete(Request {
                method: request.method.unwrap_or("").to_string(),
                path: request.path.unwrap_or("").to_string(),
            })
        }
        Ok(httparse::Status::Partial) => Head::Partial,
        Err(_) => Head::Reject(400, "bad_request"),
    }
}

/// Reads one request head. `None` when the client went away or timed out
/// before sending a complete head.
fn read_head(stream: &mut UnixStream) -> Option<Result<Request, Response>> {
    let mut buffer = vec![0u8; MAX_HEAD_BYTES];
    let mut length = 0;
    loop {
        if length == buffer.len() {
            return Some(Err(problem(431, "head_too_large", "the request head is too large", &[])));
        }
        let read = stream.read(&mut buffer[length..]).ok()?;
        if read == 0 {
            return None;
        }
        length += read;
        match parse_head(&buffer[..length]) {
            Head::Complete(request) => return Some(Ok(request)),
            Head::Partial => continue,
            Head::Reject(status, code) => {
                return Some(Err(problem(status, code, "the request is not acceptable", &[])));
            }
        }
    }
}

fn handle(mut stream: UnixStream, state: &AdminState) {
    let response = match read_head(&mut stream) {
        None => return,
        Some(Err(response)) => response,
        Some(Ok(request)) => route(&request, state),
    };
    // Only the first request of a connection is answered: Connection: close.
    let _ = stream.write_all(&response.bytes());
}

/// The method each known path accepts.
fn allowed(path: &str) -> Option<&'static str> {
    match path {
        "/health/live" | "/health/ready" | "/v1/status" => Some("GET"),
        "/v1/reload" => Some("POST"),
        _ => None,
    }
}

fn route(request: &Request, state: &AdminState) -> Response {
    match allowed(&request.path) {
        None => problem(404, "not_found", "no such admin endpoint", &[]),
        Some(method) if method != request.method => {
            let mut response = problem(405, "method_not_allowed", "method not allowed here", &[]);
            response.allow = Some(method);
            response
        }
        Some(_) => match request.path.as_str() {
            "/health/live" => Response::json(200, json!({ "live": true })),
            "/health/ready" => ready(state),
            "/v1/status" => Response::json(200, status(state)),
            _ => reload(state),
        },
    }
}

fn ready(state: &AdminState) -> Response {
    let mut reasons = Vec::new();
    if !state.ready.load(Ordering::SeqCst) {
        reasons.push("listeners_not_accepting");
    }
    if state.shutting_down.load(Ordering::SeqCst) {
        reasons.push("shutting_down");
    }
    if reasons.is_empty() {
        Response::json(200, json!({ "ready": true }))
    } else {
        Response::json(503, json!({ "ready": false, "reasons": reasons }))
    }
}

fn status(state: &AdminState) -> Value {
    let active = state.reloader.active();
    let retained: Vec<Value> = state
        .reloader
        .tracker()
        .retained()
        .iter()
        .map(|r| json!({ "generation": r.generation, "pinned": r.pinned, "draining": r.draining }))
        .collect();
    let last = state.reloader.last().map(|r| {
        json!({
            "at_ms": r.at_ms,
            "trigger": r.trigger.as_str(),
            "result": r.result,
            "problems": r.problems,
        })
    });
    json!({
        "version": env!("CARGO_PKG_VERSION"),
        "generation": active.generation,
        "config_sha256": active.config_sha256,
        "activated_at_ms": active.activated_at_ms,
        "ready": state.ready.load(Ordering::SeqCst) && !state.shutting_down.load(Ordering::SeqCst),
        "shutting_down": state.shutting_down.load(Ordering::SeqCst),
        "listeners": state.listeners,
        "retained_generations": retained,
        "last_reload": last,
        "capabilities": state.capabilities,
    })
}

fn reload(state: &AdminState) -> Response {
    match state.reloader.reload(Trigger::Admin, false) {
        ReloadOutcome::Applied { generation, previous, changed, warnings } => Response::json(
            200,
            json!({ "generation": generation, "previous": previous, "changed": changed, "warnings": warnings }),
        ),
        ReloadOutcome::Invalid(problems) => {
            problem(422, "CONFIG_INVALID", "the configuration was not applied", &problems)
        }
        ReloadOutcome::RestartRequired(problems) => {
            problem(409, "RESTART_REQUIRED", "these changes need a restart", &problems)
        }
        ReloadOutcome::Busy => problem(409, "reload_in_progress", "another reload is running", &[]),
        ReloadOutcome::NotReady => problem(503, "not_ready", "the gateway is still starting", &[]),
        ReloadOutcome::ShuttingDown => problem(503, "shutting_down", "the gateway is shutting down", &[]),
        ReloadOutcome::Timeout => problem(504, "prepare_timeout", "preparing the configuration took too long", &[]),
        ReloadOutcome::Internal => problem(500, "internal", "the reload failed unexpectedly", &[]),
    }
}

struct Response {
    status: u16,
    content_type: &'static str,
    body: Vec<u8>,
    allow: Option<&'static str>,
}

impl Response {
    fn json(status: u16, body: Value) -> Self {
        Self {
            status,
            content_type: "application/json",
            body: body.to_string().into_bytes(),
            allow: None,
        }
    }

    fn bytes(&self) -> Vec<u8> {
        let mut head = format!(
            "HTTP/1.1 {} {}\r\ncontent-type: {}\r\ncontent-length: {}\r\ncache-control: no-store\r\nconnection: close\r\n",
            self.status,
            reason(self.status),
            self.content_type,
            self.body.len()
        );
        if let Some(allow) = self.allow {
            head.push_str(&format!("allow: {allow}\r\n"));
        }
        head.push_str("\r\n");
        let mut bytes = head.into_bytes();
        bytes.extend_from_slice(&self.body);
        bytes
    }
}

fn problem(status: u16, code: &str, title: &str, errors: &[Problem]) -> Response {
    let body = json!({
        "type": "about:blank",
        "title": title,
        "status": status,
        "code": code,
        "request_id": format!("admin-{}", NEXT_ID.fetch_add(1, Ordering::SeqCst)),
        "errors": errors,
    });
    Response {
        content_type: "application/problem+json",
        ..Response::json(status, body)
    }
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        400 => "Bad Request",
        404 => "Not Found",
        405 => "Method Not Allowed",
        409 => "Conflict",
        422 => "Unprocessable Content",
        431 => "Request Header Fields Too Large",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        504 => "Gateway Timeout",
        _ => "Status",
    }
}
```

- [ ] **Step 5: Run the tests**

Run:
```bash
cargo test --locked -p gatewayd --bin gatewayd admin::
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: the 5 admin tests pass and clippy is clean. `serve`, `AdminState` and `AdminServer` are unused until Task 5; add `#[allow(dead_code)]` only if clippy insists, and remove it in Task 5.

- [ ] **Step 6: Commit**

```bash
git add apps/gatewayd/Cargo.toml Cargo.lock apps/gatewayd/src/admin.rs apps/gatewayd/src/main.rs
git commit -m "Add the admin socket server: safe bind, bounded HTTP, health, status, reload

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Wire reload, admin, SIGHUP and the shutdown flag into `serve`

**Files:**
- Create: `apps/gatewayd/src/sighup.rs`
- Modify:
  - `apps/gatewayd/src/serve.rs`, `apps/gatewayd/src/config_file.rs`, `apps/gatewayd/src/main.rs`
  - `crates/gateway-runtime/src/server.rs`, `crates/gateway-runtime/src/capability.rs`
  - `crates/gateway-runtime/tests/runtime.rs`, `apps/gatewayd/tests/serve_cli.rs`
  - if V7 has merged: `crates/gateway-runtime/src/telemetry.rs`

**Interfaces:**
- Consumes: Tasks 1–4; the seam's `start_admin`, `start_telemetry` and `ServerHooks` *(verify against merged code first)*.
- Produces:
  - `config_file::load_with_digest(path) -> Result<(CompiledConfig, String), LoadError>`.
  - `sighup::{install() -> std::io::Result<Arc<SighupSlot>>, SighupSlot::attach(&self, Arc<Reloader>)}`.
  - `NoUpgradeShutdown { inner, shutting_down }` and `run_args(shutting_down: Arc<AtomicBool>) -> RunArgs`.
  - `admin_warnings` now returns no warnings.

- [ ] **Step 1: Digest in `config_file.rs`**

Add:

```rust
/// Like `load`, and also returns the lower-case hex SHA-256 of the file bytes.
pub fn load_with_digest(path: &Path) -> Result<(CompiledConfig, String), LoadError> {
    let bytes = read_bounded(path)?;
    let digest: String = openssl::sha::sha256(&bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    let native = parse_config(&bytes)?;
    Ok((compile_config(native, &CompileContext::standalone())?, digest))
}
```

Then make `load` delegate to it: `load_with_digest(path).map(|(config, _)| config)`.

- [ ] **Step 2: Shutdown flag in `server.rs`**

Replace `NoUpgradeShutdown` and `run_args`:

```rust
/// Wraps a shutdown watcher so it never asks for a graceful upgrade (SIGQUIT
/// is a plain graceful terminate here: no fd handoff), and raises
/// `shutting_down` as soon as any shutdown signal arrives, so the admin
/// socket reports not-ready for the whole grace period.
pub struct NoUpgradeShutdown<W> {
    pub inner: W,
    pub shutting_down: Arc<AtomicBool>,
}

#[async_trait]
impl<W: ShutdownSignalWatch + Send + Sync> ShutdownSignalWatch for NoUpgradeShutdown<W> {
    async fn recv(&self) -> ShutdownSignal {
        let signal = match self.inner.recv().await {
            ShutdownSignal::GracefulUpgrade => ShutdownSignal::GracefulTerminate,
            other => other,
        };
        self.shutting_down.store(true, Ordering::SeqCst);
        signal
    }
}

/// Run arguments for `Server::run`: SIGTERM and SIGQUIT terminate gracefully,
/// SIGINT shuts down fast, nothing hands file descriptors over, and
/// `shutting_down` is raised on any of them.
pub fn run_args(shutting_down: Arc<AtomicBool>) -> RunArgs {
    #[cfg(unix)]
    {
        RunArgs {
            shutdown_signal: Box::new(NoUpgradeShutdown {
                inner: UnixShutdownSignalWatch,
                shutting_down,
            }),
        }
    }
    #[cfg(not(unix))]
    {
        let _ = shutting_down;
        RunArgs::default()
    }
}
```

Add `use std::sync::atomic::{AtomicBool, Ordering};`.

In the unit tests, change `recv` to:

```rust
    fn recv(signal: fn() -> ShutdownSignal) -> (ShutdownSignal, bool) {
        let flag = Arc::new(AtomicBool::new(false));
        let watch = NoUpgradeShutdown { inner: Fixed(signal), shutting_down: Arc::clone(&flag) };
        let mut future = std::pin::pin!(watch.recv());
        match future.as_mut().poll(&mut Context::from_waker(Waker::noop())) {
            Poll::Ready(signal) => (signal, flag.load(Ordering::SeqCst)),
            Poll::Pending => panic!("stub watcher is always ready"),
        }
    }
```

Each existing assertion then reads `.0` and also asserts `.1 == true`.

- [ ] **Step 3: Admin warnings go away**

In `capability.rs`, `admin_warnings` returns `Vec::new()`; keep the function, since the seam split exposes it. In `crates/gateway-runtime/tests/runtime.rs`:
- `warnings_are_split_by_owner` now expects `admin_warnings(&config)` to be empty.
- In `warnings_name_every_unapplied_setting`, remove `/spec/admin/socket_path` from the expected list.

- [ ] **Step 4: Create `sighup.rs`**

```rust
//! SIGHUP reloads the configuration. Pingora 0.9.1 installs no SIGHUP
//! handler, so without this the default action would end the process.
//! Signals that arrive while a reload runs are coalesced by tokio into one
//! more `recv`, so they cause at most one re-run.

use std::sync::{Arc, OnceLock};

use gateway_runtime::{Level, Reloader, Trigger, emit};
use serde_json::json;
use tokio::signal::unix::{SignalKind, signal};

#[derive(Default)]
pub struct SighupSlot {
    reloader: OnceLock<Arc<Reloader>>,
}

impl SighupSlot {
    /// From now on SIGHUP reloads through `reloader`.
    pub fn attach(&self, reloader: Arc<Reloader>) {
        let _ = self.reloader.set(reloader);
    }
}

/// Registers the SIGHUP handler on thread `sighup` and returns once it is
/// registered. Call before anything slow at startup.
pub fn install() -> std::io::Result<Arc<SighupSlot>> {
    let slot = Arc::new(SighupSlot::default());
    let thread_slot = Arc::clone(&slot);
    let (registered_tx, registered_rx) = std::sync::mpsc::sync_channel(1);
    std::thread::Builder::new().name("sighup".into()).spawn(move || {
        let runtime = match tokio::runtime::Builder::new_current_thread().enable_all().build() {
            Ok(runtime) => runtime,
            Err(error) => {
                let _ = registered_tx.send(Err(error));
                return;
            }
        };
        runtime.block_on(async move {
            let mut hangups = match signal(SignalKind::hangup()) {
                Ok(hangups) => hangups,
                Err(error) => {
                    let _ = registered_tx.send(Err(error));
                    return;
                }
            };
            let _ = registered_tx.send(Ok(()));
            while hangups.recv().await.is_some() {
                match thread_slot.reloader.get() {
                    // Blocking is fine: this runtime runs nothing else.
                    Some(reloader) => {
                        reloader.reload(Trigger::Signal, true);
                    }
                    None => emit(
                        Level::Warn,
                        "reload_ignored",
                        json!({ "trigger": "sighup", "reason": "starting" }),
                    ),
                }
            }
        });
    })?;
    registered_rx
        .recv()
        .map_err(|_| std::io::Error::other("the SIGHUP thread ended early"))??;
    Ok(slot)
}
```

In `main.rs`, add `mod sighup;`.

- [ ] **Step 5: Wire `serve.rs`**

Apply these changes to `run`, keeping the seam's and V4/V5's lines as they are. Every startup problem keeps its exit code; `ADMIN_UNAVAILABLE` maps to `exit::IO`.

1. Install SIGHUP first:
   ```rust
       // Before anything slow: SIGHUP's default action would end the process.
       let sighup = match sighup::install() {
           Ok(slot) => slot,
           Err(_) => {
               output::problems(args.output, &[Problem::new(SIGNAL_UNAVAILABLE, "", "cannot install the SIGHUP handler")]);
               return exit::IO;
           }
       };
   ```
   with `const SIGNAL_UNAVAILABLE: &str = "SIGNAL_UNAVAILABLE";` defined in `serve.rs` (startup thread failures, exit 3).
2. Load with the digest and canonicalise the path:
   ```rust
       let (config, sha256) = match config_file::load_with_digest(&args.config) { … same error handling as today … };
       let config_path = match std::fs::canonicalize(&args.config) {
           Ok(path) => path,
           Err(e) => {
               output::problems(args.output, &[Problem::new(config_file::IO_ERROR, "", format!("cannot resolve the configuration path: {}", e.kind()))]);
               return exit::IO;
           }
       };
   ```
3. `start_admin` (seam stub) now binds:
   ```rust
   /// Binds the admin socket (V6a). Serving starts once the reloader exists.
   fn start_admin(config: &CompiledConfig) -> Result<admin::AdminSocket, Problem> {
       admin::bind(Path::new(&config.native.spec.admin.socket_path))
   }
   ```
   and the call site keeps its place, holding the result in `let admin_socket = match start_admin(…) { Ok(s) => s, Err(problem) => return fail(args, problem) };`. Add `admin::ADMIN_UNAVAILABLE` to the `exit::IO` arm of `exit_code`.
4. Replace the V4/V5 store construction (`SnapshotStore::new(snapshot)` plus V4's `let jwks = JwksRefresher::start(…)`) with:
   ```rust
       let first = Generation::new(snapshot);
       let store = Arc::new(SnapshotStore::new_shared(Arc::clone(&first.snapshot)));
       let tracker = Arc::new(GenerationTracker::new(first));
       if spawn_janitor(Arc::clone(&tracker), Arc::clone(&telemetry)).is_err() {
           output::problems(args.output, &[Problem::new(SIGNAL_UNAVAILABLE, "", "cannot start the generation janitor")]);
           return exit::IO;
       }
       let ready = Arc::new(AtomicBool::new(false));
       let shutting_down = Arc::new(AtomicBool::new(false));
       let reloader = Arc::new(Reloader::new(ReloaderParts {
           path: config_path,
           loader: Box::new(|path: &Path| {
               config_file::load_with_digest(path)
                   .map(|(config, sha256)| Loaded { config, sha256 })
                   .map_err(|error| error.problems)
           }),
           prepare: Box::new(prepare_generation),
           prepare_timeout: PREPARE_TIMEOUT,
           store: Arc::clone(&store),
           tracker: Arc::clone(&tracker),
           telemetry: Arc::clone(&telemetry),
           ready: Arc::clone(&ready),
           shutting_down: Arc::clone(&shutting_down),
           initial_sha256: sha256,
       }));
       sighup.attach(Arc::clone(&reloader));
       let admin_state = Arc::new(admin::AdminState {
           reloader: Arc::clone(&reloader),
           ready: Arc::clone(&ready),
           shutting_down: Arc::clone(&shutting_down),
           listeners: json!(listeners),
           capabilities: CAPABILITIES.to_vec(),
       });
       let _admin = match admin::serve(admin_socket, admin_state) {
           Ok(server) => server,
           Err(e) => return fail(args, Problem::new(admin::ADMIN_UNAVAILABLE, "/spec/admin/socket_path", format!("cannot start the admin server: {}", e.kind()))),
       };
   ```
   with
   ```rust
   /// Capabilities `/v1/status` lists as enforced.
   const CAPABILITIES: [&str; 8] = [
       "routing", "https_listeners", "upstream_tls", "streams",
       "jwt", "local_rate_limit", "lua_plugins", "reload",
   ];
   ```
   The `starting` event keeps `generation: 1`. Drop V4's `drop(jwks);` after `server.run`: the generation owns the refresher now.
5. Readiness sets the flag. Change `spawn_readiness(addresses)` to `spawn_readiness(addresses, Arc::clone(&ready))`, and inside, after the `ready` event, add `ready.store(true, Ordering::SeqCst);`. The admin socket is bound and served before this point, so it is part of readiness.
6. `server.run(run_args(Arc::clone(&shutting_down)));`. After `run` returns, `_admin` drops at the end of `run` and unlinks the socket.

If V7 has merged, implement `config_published` in `crates/gateway-runtime/src/telemetry.rs` for `GatewayTelemetry`. Verify V7's names first.

```rust
    fn config_published(&self, config: &gateway_config::CompiledConfig) {
        let routes: std::collections::HashSet<&str> = config.routes.iter().map(|r| r.id.as_str()).collect();
        self.metrics.retain_routes(&|route| routes.contains(route));
        crate::events::set_level(Level::from(config.native.spec.telemetry.log_level));
    }
```

If V7 has not merged yet, note in the report that V7's merge must add this implementation.

- [ ] **Step 6: Startup tests that pass the admin bind**

In `apps/gatewayd/tests/serve_cli.rs`, find every test whose `serve` gets past snapshot preparation, i.e. one that reaches `start_admin`. For each, set `doc["spec"]["admin"]["socket_path"]` to a path inside a fresh private directory. Add this helper:

```rust
/// A short admin socket path in a fresh 0700 directory under /tmp.
fn private_admin_socket() -> String {
    use std::os::unix::fs::PermissionsExt;
    let dir = std::env::temp_dir().join(format!("zaaf-cli-{}-{}", std::process::id(), rand_suffix()));
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir.join("admin.sock").to_string_lossy().into_owned()
}

fn rand_suffix() -> u128 {
    std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
}
```

Add one new test:

```rust
#[test]
fn serve_reports_an_unusable_admin_socket_with_exit_3() {
    let mut doc: Value =
        serde_json::from_slice(&std::fs::read(example("gateway-minimal.json")).unwrap()).unwrap();
    doc["spec"]["listeners"][0]["address"] = json!("127.0.0.1:0");
    let dir = std::env::temp_dir().join(format!("zaaf-cli-file-{}", rand_suffix()));
    std::fs::create_dir(&dir).unwrap();
    let file = dir.join("admin.sock");
    std::fs::write(&file, b"not a socket").unwrap();
    doc["spec"]["admin"]["socket_path"] = json!(file.to_string_lossy());
    let config = temp_config("admin-file.json", &doc);
    let out = gatewayd(&["serve", "--config", config.to_str().unwrap(), "--output", "json"]);
    assert_eq!(out.status.code(), Some(3));
    let errors = stdout_json(&out)["errors"].clone();
    assert_eq!(errors[0]["code"], "ADMIN_UNAVAILABLE");
    assert_eq!(errors[0]["pointer"], "/spec/admin/socket_path");
    assert_eq!(std::fs::read(&file).unwrap(), b"not a socket");
}
```

Listener port 0 is refused by compile since V2. If it is, use the existing helper the other `serve_cli` tests use to get a listener address. Read `serve_reports_busy_listener_address` for the pattern, and do not add a bind-and-drop port.

- [ ] **Step 7: Run everything**

Run:
```bash
cargo fmt --all
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration -q
```
Expected:
- Clippy is clean and all Rust tests pass, including the new `serve_cli` test and the updated `server.rs` tests.
- The whole E2E suite passes unchanged. The seam's conftest already gives every gateway a private admin socket, so each gateway now really opens it.

- [ ] **Step 8: Commit**

```bash
git add apps/gatewayd/src/sighup.rs apps/gatewayd/src/serve.rs apps/gatewayd/src/config_file.rs apps/gatewayd/src/main.rs crates/gateway-runtime/src/server.rs crates/gateway-runtime/src/capability.rs crates/gateway-runtime/tests/runtime.rs apps/gatewayd/tests/serve_cli.rs
git commit -m "Serve the admin socket, reload on SIGHUP and report not-ready while shutting down

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

If you implemented `config_published`, add `crates/gateway-runtime/src/telemetry.rs` to the `git add` as well.

---

### Task 6: `gatewayd reload` and `gatewayd status`

**Files:**
- Create: `apps/gatewayd/src/admin_client.rs`, `apps/gatewayd/tests/admin_cli.rs`
- Modify: `apps/gatewayd/src/cli.rs`, `apps/gatewayd/src/main.rs`

**Interfaces:**
- Consumes: the admin protocol (Task 4).
- Produces:
  - `Command::Reload(AdminArgs)` and `Command::Status(AdminArgs)`, where `AdminArgs { socket: PathBuf, output: Output }`.
  - `admin_client::run(args: &AdminArgs, method: &str, path: &str) -> u8`.
  - Exit codes: 0 / 1 / 2 / 3 as in the global constraints.

- [ ] **Step 1: Write the failing CLI tests**

Create `apps/gatewayd/tests/admin_cli.rs`. It starts a real `gatewayd serve` against a minimal config, so it needs an upstream address that resolves (`127.0.0.1:9`, which is never contacted), a free listener address and a private admin socket. For the listener address, reuse the helper the other `serve_cli` tests use; read that file first and copy the helper. Do not bind and drop a port.

```rust
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Output, Stdio};
use std::time::{Duration, Instant};

use serde_json::{Value, json};

fn bin() -> &'static str {
    env!("CARGO_BIN_EXE_gatewayd")
}

fn run(args: &[&str]) -> Output {
    Command::new(bin()).args(args).output().unwrap()
}

struct Served {
    child: Child,
    socket: PathBuf,
    config: PathBuf,
    dir: PathBuf,
}

impl Drop for Served {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn private_dir() -> PathBuf {
    use std::os::unix::fs::PermissionsExt;
    let nanos = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos();
    let dir = std::env::temp_dir().join(format!("zaaf-acli-{}-{nanos}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

fn minimal(listener: &str, socket: &Path) -> Value {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/../../examples/standalone/gateway-minimal.json");
    let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    doc["spec"]["listeners"][0]["address"] = json!(listener);
    doc["spec"]["admin"]["socket_path"] = json!(socket.to_string_lossy());
    doc
}

/// `listener` must be a free address obtained the way serve_cli.rs does.
fn serve(listener: &str) -> Served {
    let dir = private_dir();
    let socket = dir.join("admin.sock");
    let config = dir.join("gateway.json");
    std::fs::write(&config, minimal(listener, &socket).to_string()).unwrap();
    let child = Command::new(bin())
        .args(["serve", "--config", config.to_str().unwrap()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let served = Served { child, socket, config, dir };
    let deadline = Instant::now() + Duration::from_secs(40);
    while Instant::now() < deadline {
        let out = run(&["status", "--socket", served.socket.to_str().unwrap(), "--output", "json"]);
        if out.status.code() == Some(0) && serde_json::from_slice::<Value>(&out.stdout).unwrap()["ready"] == true {
            return served;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    panic!("gatewayd did not become ready");
}

#[test]
fn reload_and_status_report_generations_and_exit_codes() {
    let served = serve(&free_listener_address());
    let socket = served.socket.to_str().unwrap();
    let ok = run(&["reload", "--socket", socket, "--output", "json"]);
    assert_eq!(ok.status.code(), Some(0), "{}", String::from_utf8_lossy(&ok.stderr));
    let body: Value = serde_json::from_slice(&ok.stdout).unwrap();
    assert_eq!((body["generation"].as_u64(), body["previous"].as_u64(), body["changed"].as_bool()), (Some(2), Some(1), Some(false)));

    std::fs::write(&served.config, "{ not json").unwrap();
    let rejected = run(&["reload", "--socket", socket]);
    assert_eq!(rejected.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("CONFIG_INVALID"));

    let status = run(&["status", "--socket", socket, "--output", "json"]);
    let body: Value = serde_json::from_slice(&status.stdout).unwrap();
    assert_eq!(body["generation"], 2);
    assert_eq!(body["last_reload"]["result"], "invalid");
}

#[test]
fn an_unreachable_socket_exits_3() {
    let dir = private_dir();
    let out = run(&["status", "--socket", dir.join("missing.sock").to_str().unwrap()]);
    assert_eq!(out.status.code(), Some(3));
    let _ = std::fs::remove_dir_all(dir);
}
```

`free_listener_address()` is the helper copied from `serve_cli.rs`, as noted above.

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test --locked -p gatewayd --test admin_cli`
Expected: both tests fail because clap rejects the unknown subcommands `reload` and `status` with exit 2.

- [ ] **Step 3: Implement**

`cli.rs`: add to `Command`:

```rust
    /// Reload the configuration of a running gateway through its admin socket.
    Reload(AdminArgs),
    /// Show the state of a running gateway through its admin socket.
    Status(AdminArgs),
```

and

```rust
#[derive(Args)]
pub struct AdminArgs {
    /// The gateway's admin socket (`spec.admin.socket_path`).
    #[arg(long)]
    pub socket: PathBuf,
    #[arg(long, value_enum, default_value_t)]
    pub output: Output,
}
```

`main.rs`: add `mod admin_client;` and two match arms:

```rust
        Command::Reload(args) => admin_client::run(&args, "POST", "/v1/reload"),
        Command::Status(args) => admin_client::run(&args, "GET", "/v1/status"),
```

`admin_client.rs`:

```rust
//! Client side of the admin socket for `gatewayd reload` and `gatewayd status`.

use std::io::{ErrorKind, Read, Write};
use std::os::unix::net::UnixStream;
use std::time::Duration;

use serde_json::Value;

use crate::cli::{AdminArgs, Output};
use crate::{exit, output};

/// Longer than the reload's prepare deadline (30 s) plus the JWKS prefetch.
const CLIENT_TIMEOUT: Duration = Duration::from_secs(35);

pub fn run(args: &AdminArgs, method: &str, path: &str) -> u8 {
    let mut stream = match UnixStream::connect(&args.socket) {
        Ok(stream) => stream,
        Err(error) => {
            let hint = if error.kind() == ErrorKind::PermissionDenied {
                " (is this user in the gateway's group?)"
            } else {
                ""
            };
            eprintln!("error: cannot connect to the admin socket: {}{hint}", error.kind());
            return exit::IO;
        }
    };
    let _ = stream.set_read_timeout(Some(CLIENT_TIMEOUT));
    let _ = stream.set_write_timeout(Some(CLIENT_TIMEOUT));
    let request = format!("{method} {path} HTTP/1.1\r\nhost: gatewayd\r\ncontent-length: 0\r\nconnection: close\r\n\r\n");
    let mut response = Vec::new();
    if stream.write_all(request.as_bytes()).is_err() || stream.read_to_end(&mut response).is_err() {
        eprintln!("error: the admin socket did not answer in time");
        return exit::IO;
    }
    let Some(split) = response.windows(4).position(|w| w == b"\r\n\r\n") else {
        eprintln!("error: the admin socket sent a malformed response");
        return exit::IO;
    };
    let status: u16 = std::str::from_utf8(&response[..split])
        .ok()
        .and_then(|head| head.split(' ').nth(1))
        .and_then(|code| code.parse().ok())
        .unwrap_or(0);
    let body: Value = serde_json::from_slice(&response[split + 4..]).unwrap_or(Value::Null);
    match args.output {
        Output::Json => output::json(&body),
        Output::Text => print_text(path, status, &body),
    }
    match status {
        200 => exit::OK,
        409 | 422 => exit::CONFIG,
        _ => exit::IO,
    }
}

fn print_text(path: &str, status: u16, body: &Value) {
    if status != 200 {
        let code = body["code"].as_str().unwrap_or("error");
        eprintln!("error[{code}]: {}", body["title"].as_str().unwrap_or("request failed"));
        for e in body["errors"].as_array().into_iter().flatten() {
            eprintln!("  error[{}] {}: {}", e["code"].as_str().unwrap_or(""), e["pointer"].as_str().unwrap_or(""), e["message"].as_str().unwrap_or(""));
        }
        return;
    }
    if path == "/v1/reload" {
        let unchanged = if body["changed"] == false { ", configuration file unchanged" } else { "" };
        println!("reloaded: generation {} (previous {}){unchanged}", body["generation"], body["previous"]);
        for w in body["warnings"].as_array().into_iter().flatten() {
            eprintln!("warn[{}] {}: {}", w["code"].as_str().unwrap_or(""), w["pointer"].as_str().unwrap_or(""), w["message"].as_str().unwrap_or(""));
        }
    } else {
        println!(
            "generation {}, ready {}, shutting down {}, config sha256 {}",
            body["generation"], body["ready"], body["shutting_down"], body["config_sha256"].as_str().unwrap_or("")
        );
        if let Some(last) = body["last_reload"].as_object() {
            println!("last reload: {} ({})", last["result"].as_str().unwrap_or(""), last["trigger"].as_str().unwrap_or(""));
        }
    }
}
```

- [ ] **Step 4: Run the tests**

Run:
```bash
cargo test --locked -p gatewayd --test admin_cli
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: both CLI tests pass and the workspace is green.

- [ ] **Step 5: Commit**

```bash
git add apps/gatewayd/src/admin_client.rs apps/gatewayd/src/cli.rs apps/gatewayd/src/main.rs apps/gatewayd/tests/admin_cli.rs
git commit -m "Add gatewayd reload and status over the admin socket

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: E2E — admin socket and 100 reloads under load

**Files:**
- Modify: `tests/integration/conftest.py`
- Create: `tests/integration/test_admin.py`, `tests/integration/test_reload.py`

**Interfaces:**
- Consumes: the seam's `admin_socket_path()`, the `Gateway` class and `start_gateway(config, env=None)` *(verify against merged code first)*.
- Produces:
  - `Gateway.config_path`, `Gateway.admin_socket`, `Gateway.write_config(config: dict)`.
  - `Gateway.admin(method: str, path: str, raw: bytes | None = None) -> tuple[int, dict]`.
  - Module-level `admin_request(socket_path, method, path, raw=None, timeout=40) -> tuple[int, dict]`.

- [ ] **Step 1: conftest helpers**

In `Gateway.__init__`, keep `config_path` and the admin socket path on the instance:

```python
        self.config_path = config_path
        self.admin_socket = config["spec"]["admin"]["socket_path"]
```

Add these methods to `Gateway`:

```python
    def write_config(self, config: dict) -> None:
        """Replaces the configuration file in place (for a reload). The admin
        socket path stays the same, since changing it needs a restart."""
        config["spec"]["admin"]["socket_path"] = self.admin_socket
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(config))
        os.replace(tmp, self.config_path)

    def admin(self, method: str, path: str, raw: bytes | None = None) -> tuple[int, dict]:
        return admin_request(self.admin_socket, method, path, raw)
```

Add at module level:

```python
def admin_request(socket_path: str, method: str, path: str, raw: bytes | None = None, timeout: float = 40) -> tuple[int, dict]:
    """One HTTP/1.1 request over the admin Unix socket. `raw` replaces the
    whole request (for malformed-input tests). Returns (status, JSON body)."""
    import socket as _socket

    request = raw or f"{method} {path} HTTP/1.1\r\nhost: gatewayd\r\ncontent-length: 0\r\nconnection: close\r\n\r\n".encode()
    with _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(request)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        return 0, {}
    head, _, body = data.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, json.loads(body) if body else {}
```

- [ ] **Step 2: Write `test_admin.py`**

```python
"""Admin socket: endpoints, file safety, reload rejections, SIGHUP (V6a, spec section 3.1)."""

from __future__ import annotations

import os
import signal
import socket
import stat
import subprocess
import threading
import time

import httpx

from conftest import admin_request, admin_socket_path, backend, gatewayd_bin, make_config

HOST = {"host": "api.localhost"}


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def test_health_status_and_socket_mode(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    assert stat.S_IMODE(os.stat(gw.admin_socket).st_mode) == 0o660
    assert gw.admin("GET", "/health/live") == (200, {"live": True})
    assert gw.admin("GET", "/health/ready") == (200, {"ready": True})
    status, body = gw.admin("GET", "/v1/status")
    assert status == 200
    assert body["generation"] == 1 and body["ready"] is True and body["shutting_down"] is False
    assert len(body["config_sha256"]) == 64
    assert body["retained_generations"] == [] and body["last_reload"] is None
    assert gw.admin("GET", "/nope")[0] == 404
    status, problem = gw.admin("GET", "/v1/reload")
    assert status == 405 and problem["code"] == "method_not_allowed"


def test_reload_applies_rejects_and_keeps_the_generation(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    config = make_config(port, [backend("echo", a.address)])
    gw = start_gateway(config)
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-a"

    gw.write_config(make_config(port, [backend("echo", b.address)]))
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2 and body["previous"] == 1 and body["changed"] is True
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-b"

    gw.config_path.write_text("{ not json")
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 422 and problem["code"] == "CONFIG_INVALID" and problem["errors"]

    moved = make_config(port + 1 if port < 65535 else port - 1, [backend("echo", b.address)])
    gw.write_config(moved)
    status, problem = gw.admin("POST", "/v1/reload")
    assert status == 409 and problem["code"] == "RESTART_REQUIRED"
    assert problem["errors"][0]["pointer"] == "/spec/listeners/0/address"

    status, body = gw.admin("GET", "/v1/status")
    assert body["generation"] == 2 and body["last_reload"]["result"] == "restart_required"
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-b"


def test_concurrent_admin_reload_is_409(start_gateway, echo, port, tmp_path):
    # A JWKS server that accepts TCP but never answers keeps the reload in its
    # 5 s JWKS prefetch, long enough for a second reload to collide.
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(16)
    try:
        gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
        slow = make_config(port, [backend("echo", echo().address)])
        slow["spec"]["policies"] = [{
            "id": "jwt", "kind": "jwt", "algorithm": "RS256", "issuer": "https://issuer.test",
            "audience": "api", "jwks_url": f"https://localhost:{silent.getsockname()[1]}/jwks.json",
            "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 5,
        }]
        slow["spec"]["routes"][0]["policy_ids"] = ["jwt"]
        gw.write_config(slow)
        results = {}
        first = threading.Thread(target=lambda: results.setdefault("first", gw.admin("POST", "/v1/reload")))
        first.start()
        time.sleep(1.0)
        status, problem = gw.admin("POST", "/v1/reload")
        first.join(timeout=40)
        assert status == 409 and problem["code"] == "reload_in_progress"
        assert results["first"][0] == 200
        # Published anyway; the JWT route fails closed (401 without a token or
        # 503 jwks_unavailable, depending on V4's check order), never 200.
        assert httpx.get(f"{gw.url}/api/x", headers=HOST).status_code in (401, 503)
    finally:
        silent.close()


def test_malformed_oversized_slow_and_pipelined_requests(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    status, problem = gw.admin("POST", "/v1/reload", raw=b"POST /v1/reload HTTP/1.1\r\ncontent-length: 4\r\n\r\nabcd")
    assert status == 400 and problem["code"] == "body_not_allowed"
    status, problem = gw.admin("GET", "/", raw=b"GET /v1/status HTTP/1.1\r\nx-pad: " + b"a" * 9000 + b"\r\n\r\n")
    assert status == 431
    # A slow client is cut after the 5 s read timeout; others are still served.
    slow = socket.socket(socket.AF_UNIX)
    slow.connect(gw.admin_socket)
    slow.sendall(b"GET /v1/sta")
    assert gw.admin("GET", "/health/live")[0] == 200
    slow.settimeout(15)
    started = time.monotonic()
    assert slow.recv(1) == b""
    assert time.monotonic() - started < 14
    slow.close()
    # Pipelining: only the first request is answered.
    status, body = gw.admin("GET", "/", raw=b"GET /health/live HTTP/1.1\r\n\r\nGET /v1/status HTTP/1.1\r\n\r\n")
    assert status == 200 and body == {"live": True}


def test_stale_socket_is_reused_and_a_live_one_is_refused(start_gateway, echo, port, tmp_path):
    path = admin_socket_path()
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(path)
    stale.close()  # leaves a socket file nobody listens on
    config = make_config(port, [backend("echo", echo().address)])
    config["spec"]["admin"]["socket_path"] = path
    gw = start_gateway(config)
    assert gw.admin("GET", "/health/live")[0] == 200
    # A second gateway on the same admin socket must refuse to start.
    second = make_config(port + 1 if port < 65535 else port - 1, [backend("echo", echo().address)])
    second["spec"]["admin"]["socket_path"] = path
    config_file = tmp_path / "second.json"
    config_file.write_text(__import__("json").dumps(second))
    out = subprocess.run([str(gatewayd_bin()), "serve", "--config", str(config_file), "--output", "json"],
                         capture_output=True, timeout=60)
    assert out.returncode == 3
    assert b"ADMIN_UNAVAILABLE" in out.stdout
    assert gw.admin("GET", "/health/live")[0] == 200


def test_sighup_reloads_and_coalesces(start_gateway, echo, port):
    a, b = echo("echo-a"), echo("echo-b")
    gw = start_gateway(make_config(port, [backend("echo", a.address)]))
    gw.write_config(make_config(port, [backend("echo", b.address)]))
    gw.proc.send_signal(signal.SIGHUP)
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["generation"] == 2)
    assert httpx.get(f"{gw.url}/api/x", headers=HOST).headers["x-upstream"] == "echo-b"
    for _ in range(5):
        gw.proc.send_signal(signal.SIGHUP)
    wait_for(lambda: gw.admin("GET", "/v1/status")[1]["last_reload"]["trigger"] == "sighup")
    time.sleep(1)
    assert gw.proc.poll() is None, "SIGHUP must not end the process"
    generation = gw.admin("GET", "/v1/status")[1]["generation"]
    assert 3 <= generation <= 7
```

`port + 1` is an address the gateway compares, not one it binds: the reload is rejected before any bind. The second gateway in `test_stale_socket…` fails at the admin bind, before Pingora binds its listener, because `start_admin` runs after the listener probes. If the probe on `port ± 1` can collide with another process, use the existing listener-address helper instead and note it.

- [ ] **Step 3: Write `test_reload.py` (NFR-04)**

```python
"""100 reloads at about 100 requests per second without errors (V6a, NFR-04)."""

from __future__ import annotations

import threading
import time

import httpx

from conftest import backend, make_config

HOST = {"host": "api.localhost"}


def config_for(port: int, generation: int, blue: str, green: str) -> dict:
    """Odd generations route to `blue` (echo-a), even ones to `green` (echo-b)."""
    if generation % 2:
        return make_config(port, [backend("blue", blue)])
    return make_config(port, [backend("green", green)])


def test_100_reloads_under_load_lose_no_request(start_gateway, echo, port):
    a, b = echo("echo-a", quiet=True), echo("echo-b", quiet=True)
    gw = start_gateway(config_for(port, 1, a.address, b.address))
    responses: list[tuple[int, str | None, str | None]] = []
    stop = threading.Event()

    def load():
        with httpx.Client(headers=HOST, timeout=10) as client:
            while not stop.is_set():
                r = client.get(f"{gw.url}/api/x")
                responses.append((r.status_code, r.headers.get("x-request-id"), r.headers.get("x-upstream")))
                time.sleep(0.01)

    worker = threading.Thread(target=load)
    worker.start()
    try:
        for generation in range(2, 102):
            gw.write_config(config_for(port, generation, a.address, b.address))
            status, body = gw.admin("POST", "/v1/reload")
            assert status == 200, body
            assert body["generation"] == generation
    finally:
        stop.set()
        worker.join(timeout=30)

    assert len(responses) >= 100
    assert all(status == 200 for status, _, _ in responses), [r for r in responses if r[0] != 200][:5]
    upstream_by_request = {rid: upstream for _, rid, upstream in responses}
    expected = {"blue": "echo-a", "green": "echo-b"}
    lines = [line for line in gw.access_log() if line["request_id"] in upstream_by_request]
    assert len(lines) == len(responses)
    for line in lines:
        assert line["status"] == 200
        assert line["backend_id"] == ("blue" if line["generation"] % 2 else "green")
        assert upstream_by_request[line["request_id"]] == expected[line["backend_id"]]
```

- [ ] **Step 4: Run, then do the mutation checks**

Run:
```bash
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration/test_admin.py tests/integration/test_reload.py -q
python3 -m pytest tests/integration -q
```
Expected: all pass. `test_reload.py` takes about 10–30 s.

Mutation checks; rebuild the release binary each time, then restore and rebuild:
- (a) In `generation.rs` `prepare_generation`, publish the old config by passing `previous.config().clone()` instead of `config`. `test_reload.py` must fail on `backend_id`.
- (b) In `admin.rs` `reload`, map `Busy` to 200. `test_concurrent_admin_reload_is_409` must fail.

Run `test_admin.py` three times to check stability.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/conftest.py tests/integration/test_admin.py tests/integration/test_reload.py
git commit -m "Test the admin socket, SIGHUP and 100 reloads under load end to end

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: E2E drain and shutdown, then the V6a README

**Files:**
- Create: `tests/integration/test_drain.py`
- Modify: `README.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes: Tasks 2, 5 and 7; the `ws_upstream` fixture and the `ws_connect` helper from `test_streams.py` *(verify the names)*.
- Produces: the V6a PR is complete.

- [ ] **Step 1: Write `test_drain.py`**

```python
"""Drain of retired generations and readiness during shutdown (V6a)."""

from __future__ import annotations

import signal
import time

from conftest import backend, make_config
from test_streams import ws_connect

LONG_STREAMS = {"upstream_header_ms": 500, "stream_idle_ms": 120000}


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def test_a_generation_beyond_the_retained_limit_drains_after_60s(start_gateway, ws_upstream, port):
    config = make_config(port, [backend("ws", ws_upstream.address)], timeouts=LONG_STREAMS)
    gw = start_gateway(config)
    with ws_connect(gw) as ws:
        ws.send("pinned")
        assert ws.recv(timeout=5) == "pinned"
        for idle in (61000, 62000, 63000, 64000):
            gw.write_config(make_config(port, [backend("ws", ws_upstream.address)],
                                        timeouts={**LONG_STREAMS, "idle_ms": idle}))
            assert gw.admin("POST", "/v1/reload")[0] == 200
        drain_started = time.monotonic()
        retained = gw.admin("GET", "/v1/status")[1]["retained_generations"]
        first = next(r for r in retained if r["generation"] == 1)
        assert first["draining"] is True and first["pinned"] >= 1
        # Keep the stream busy so stream_idle_ms never ends it: only the drain can.
        closed_after = None
        while time.monotonic() - drain_started < 90:
            try:
                ws.send("tick")
                ws.recv(timeout=5)
            except Exception:
                closed_after = time.monotonic() - drain_started
                break
            time.sleep(1)
        assert closed_after is not None, "the drained stream was not closed"
        assert 55 <= closed_after <= 75, closed_after
    wait_for(lambda: all(r["generation"] != 1 for r in gw.admin("GET", "/v1/status")[1]["retained_generations"]))
    assert '"event":"generation_drained"' in gw.log_path.read_text()


def test_sigterm_turns_readiness_to_503(start_gateway, echo, port):
    gw = start_gateway(make_config(port, [backend("echo", echo().address)]))
    assert gw.admin("GET", "/health/ready")[0] == 200
    gw.proc.send_signal(signal.SIGTERM)
    status, body = wait_for(lambda: (lambda r: r if r[0] == 503 else None)(gw.admin("GET", "/health/ready")), timeout=10)
    assert body == {"ready": False, "reasons": ["shutting_down"]}
    assert gw.admin("POST", "/v1/reload")[1]["code"] == "shutting_down"
    gw.proc.kill()  # skip the 55 s grace period
```

- [ ] **Step 2: Run it**

Run: `python3 -m pytest tests/integration/test_drain.py -q`
Expected: 2 passed in about 70–80 s.

Mutation check: change `DRAIN_GRACE` to 600 s and rebuild. The first test must fail ("not closed"). Restore and rebuild.

- [ ] **Step 3: README (V6a)**

In `README.md`, verify each statement against the code first, then:

**Status table** — change the reload row to:

| Feature | Status |
|---|---|
| Atomic reload (`POST /v1/reload`, `gatewayd reload`, SIGHUP), admin socket (`/health/live`, `/health/ready`, `/v1/status`), drain of retired generations | Implemented (V6a) |

**Operations section** — new subsection "Reload and admin socket" covering:
- The triggers.
- The socket rules: the parent directory must exist and not be world-writable; mode 0660 for the process group; a stale socket is replaced; a live socket or another file stops startup with `ADMIN_UNAVAILABLE`, exit 3.
- What needs a restart: listeners, the admin socket path, the metrics address, certificate contents.
- "A failed reload keeps the running configuration".
- Generations are process-local and start at 1 after a restart.
- The retained limit (3) and the 60 s drain.
- `/health/ready` turns 503 at SIGTERM for the grace period.
- CLI exit codes.

**Known limitations** — add these statements:
- **V6a reload state:** "In V6a every reload restarts rate-limit buckets full, re-fetches JWKS (up to 5 s before publishing; JWT routes answer 503 until keys arrive) and starts a new Lua executor; V6b keeps unchanged state."
- **Restart-only changes:** "Certificate rotation and listener changes need a restart."
- **Prepare timeout:** "A reload whose prepare exceeds 30 s reports `prepare_timeout` and keeps the old configuration; the stuck prepare thread finishes in the background."
- **Pinned count:** "Pinned-request counts in `/v1/status` are approximate."
- **Idle WebSocket:** "An idle upgraded WebSocket on a drained generation ends at `stream_idle_ms`, not at the 60 s drain."
- **Example socket path:** "`examples/standalone` configs use `/run/gateway/admin.sock`, which needs a root-created directory; for local runs point `admin.socket_path` at a private directory (V8 ships a dev example)."

Remove the old "admin socket is not opened (V6)" statements.

`examples/standalone/README.md`: add the same admin-socket note for local runs, in the file's language.

- [ ] **Step 4: Full verification**

Run:
```bash
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration -q
```
Expected: everything is green.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_drain.py README.md examples/standalone/README.md
git commit -m "Test drain and shutdown readiness; document reload and the admin socket

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**V6a ends here: open the first PR.**

---

# Part V6b — carry state over (second PR)

V6b starts from `main` once V6a has merged. If V7 merged in between, rebase first.

### Task 9: Carry policy state over in `gateway-policy`

**Files:**
- Modify: `crates/gateway-policy/src/policy_set.rs`, `crates/gateway-policy/src/lib.rs`, `crates/gateway-runtime/src/snapshot.rs`, `crates/gateway-runtime/src/generation.rs`
- Test: `crates/gateway-policy/tests/policy_set.rs` (extend), `crates/gateway-runtime/tests/reload.rs` (extend)

**Interfaces:**
- Consumes: V4's `PolicySet { by_id: HashMap<String, Prepared> }`, `Prepared { fingerprint, state: PolicyState }`, `policy_fingerprint`, and the `prepare_policies` filter in `snapshot.rs` *(verify against merged code first, including the v4-fixes changes)*.
- Produces:
  - `gateway_policy::{PolicySet::carry_over(policies: &[Policy], previous: Option<&PolicySet>) -> (PolicySet, Vec<StateReset>), StateReset { kind: &'static str, policy_id: String }}`.
  - `PolicySet::new` delegates to `carry_over(policies, None)`.
  - `Snapshot::prepare_after(config, generation, previous: &Snapshot) -> Result<(Snapshot, Vec<StateReset>), Problem>`.

- [ ] **Step 1: Write the failing tests**

In `crates/gateway-policy/tests/policy_set.rs`, read the existing helpers first and reuse its policy builders and its `RequestFacts`/`Now` setup. Add:

```rust
#[test]
fn unchanged_policies_keep_their_bucket_and_changed_ones_start_fresh() {
    let limit = |burst: u64| limit_policy("ip", "client_ip", 1, burst); // existing helper (verify)
    let first = PolicySet::new(&[limit(2)]);
    let now = Now::current();
    let facts = facts_from_ip("10.0.0.1"); // existing helper (verify)
    assert!(first.evaluate(&["ip".into()], facts, now).is_ok());
    assert!(first.evaluate(&["ip".into()], facts, now).is_ok());
    assert!(first.evaluate(&["ip".into()], facts, now).is_err(), "burst of 2 used up");

    let (kept, resets) = PolicySet::carry_over(&[limit(2)], Some(&first));
    assert!(resets.is_empty());
    assert!(kept.evaluate(&["ip".into()], facts, now).is_err(), "same bucket carried over");

    let (fresh, resets) = PolicySet::carry_over(&[limit(3)], Some(&kept));
    assert_eq!(resets, [StateReset { kind: "rate_limit", policy_id: "ip".into() }]);
    assert!(fresh.evaluate(&["ip".into()], facts, now).is_ok(), "changed policy starts full");
}

#[test]
fn unchanged_jwt_policies_share_their_jwks_cache() {
    let jwt = jwt_policy_for("https://idp.test/jwks.json"); // existing helper (verify)
    let first = PolicySet::new(&[jwt.clone()]);
    let (kept, resets) = PolicySet::carry_over(&[jwt], Some(&first));
    assert!(resets.is_empty());
    let (a, b) = (&first.jwks_sources()[0].cache, &kept.jwks_sources()[0].cache);
    assert!(std::sync::Arc::ptr_eq(a, b));
}
```

- [ ] **Step 2: Run them to verify they fail**

Run: `cargo test --locked -p gateway-policy --test policy_set`
Expected: compile errors: `carry_over` and `StateReset` do not exist.

- [ ] **Step 3: Implement in `policy_set.rs`**

- Change `Prepared::state` to `state: Arc<PolicyState>`. Every place that matches on `&prepared.state` now matches on `prepared.state.as_ref()`.
- Move the per-policy `match policy { … }` body of `new` into `fn build_state(policy: &Policy) -> Option<PolicyState>`.
- Add the following; `new` becomes `Self::carry_over(policies, None).0`.

```rust
/// A policy whose runtime state a reload rebuilt because its settings
/// changed. `kind` is `rate_limit` or `jwks`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StateReset {
    pub kind: &'static str,
    pub policy_id: String,
}

impl PolicySet {
    /// Builds state for `policies`, sharing the state of every policy whose
    /// id and settings fingerprint are unchanged in `previous` (buckets and
    /// JWKS caches survive the reload, and old and new generations use the
    /// same ones). A changed policy gets fresh state and one `StateReset`.
    pub fn carry_over(policies: &[Policy], previous: Option<&PolicySet>) -> (Self, Vec<StateReset>) {
        let mut resets = Vec::new();
        let mut by_id = HashMap::new();
        for policy in policies {
            let id = policy.id().to_string();
            let fingerprint = policy_fingerprint(policy);
            if let Some(prev) = previous.and_then(|p| p.by_id.get(&id)) {
                if prev.fingerprint == fingerprint {
                    by_id.insert(id, Prepared { fingerprint, state: Arc::clone(&prev.state) });
                    continue;
                }
                resets.push(StateReset {
                    kind: match policy {
                        Policy::Jwt(_) => "jwks",
                        Policy::LocalRateLimit(_) => "rate_limit",
                    },
                    policy_id: id.clone(),
                });
            }
            if let Some(state) = build_state(policy) {
                by_id.insert(id, Prepared { fingerprint, state: Arc::new(state) });
            }
        }
        (Self { by_id }, resets)
    }
}
```

Export `StateReset` from `lib.rs`.

- [ ] **Step 4: `Snapshot::prepare_after` and `prepare_generation`**

In `snapshot.rs`:
- Split V4's `prepare` into `bound_policies(&config) -> Vec<Policy>` (the existing filter) and a private `build(config, generation, policies: PolicySet) -> Result<Self, Problem>` holding the rest of today's body.
- `prepare` stays: `Self::build(config, generation, PolicySet::new(&bound_policies(&config)))`.
- Add:

```rust
    /// Like `prepare`, carrying over the state of unchanged policies from
    /// `previous` (V6b).
    pub fn prepare_after(
        config: CompiledConfig,
        generation: u64,
        previous: &Snapshot,
    ) -> Result<(Self, Vec<gateway_policy::StateReset>), Problem> {
        let (policies, resets) =
            PolicySet::carry_over(&bound_policies(&config), Some(previous.policies()));
        Ok((Self::build(config, generation, policies)?, resets))
    }
```

In `generation.rs` `prepare_generation`, use `Snapshot::prepare_after(config, generation, previous)` and map the resets into `Reset`s:

```rust
    let (snapshot, policy_resets) = Snapshot::prepare_after(config, generation, previous)?;
    let resets = policy_resets
        .into_iter()
        .map(|r| Reset { kind: r.kind, id: r.policy_id })
        .collect();
```

Rename the `_previous` parameter to `previous`.

Extend `crates/gateway-runtime/tests/reload.rs` with a reload test whose config adds a `local_rate_limit` policy:
- Reload with an unchanged file: `Applied`, and the active snapshot's `policies().fingerprint("ip")` is unchanged.
- Reload with a changed `burst`: `Applied`, and the `state_reset` event is emitted (the event is checked by E2E in Task 12; here assert only that the outcome is `Applied`).

- [ ] **Step 5: Run the tests**

Run:
```bash
cargo test --locked -p gateway-policy
cargo test --locked -p gateway-runtime --test reload
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
```
Expected: all green. Mutation check: make `carry_over` ignore `previous` (always fresh). `unchanged_policies_keep_their_bucket…` must fail. Restore.

- [ ] **Step 6: Commit**

```bash
git add crates/gateway-policy/src/policy_set.rs crates/gateway-policy/src/lib.rs crates/gateway-policy/tests/policy_set.rs crates/gateway-runtime/src/snapshot.rs crates/gateway-runtime/src/generation.rs crates/gateway-runtime/tests/reload.rs
git commit -m "Carry unchanged rate-limit buckets and JWKS caches across reloads

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 10: One process-wide JWKS refresher

**Files:**
- Modify: `crates/gateway-runtime/src/jwks_refresh.rs`, `crates/gateway-runtime/src/generation.rs`, `crates/gateway-runtime/src/reload.rs`, `crates/gateway-runtime/src/lib.rs`, `apps/gatewayd/src/serve.rs`

**Interfaces:**
- Consumes: V4's `refresh_loop` and `fetch` in `jwks_refresh.rs`, and `JwksSource { policy_id, url, refresh, cache: Arc<JwksCache> }` *(verify against merged code first)*.
- Produces:
  - `JwksRefreshers::start() -> std::io::Result<Arc<JwksRefreshers>>` and `JwksRefreshers::add(&self, Vec<JwksSource>)`.
  - Each cache gets one task. A task holds `Weak<JwksCache>` and ends when the cache is gone. Adding a source whose cache already has a task does nothing.
  - `Generation` loses its `jwks` field.
  - `ReloaderParts` gains `jwks: Arc<JwksRefreshers>`.

- [ ] **Step 1: Write the failing test**

Add a unit test to `jwks_refresh.rs`. It needs no network: the URL points at a port that refuses connections, so fetches fail fast.

```rust
#[cfg(test)]
mod registry_tests {
    use super::*;
    use std::sync::Arc;
    use std::time::Duration;

    fn source(cache: &Arc<gateway_policy::JwksCache>) -> JwksSource {
        JwksSource {
            policy_id: "jwt".into(),
            url: gateway_config::parse_jwks_url("https://localhost:1/jwks.json").unwrap(),
            refresh: Duration::from_secs(300),
            cache: Arc::clone(cache),
        }
    }

    #[test]
    fn one_task_per_cache_and_tasks_end_with_their_cache() {
        let registry = JwksRefreshers::start().unwrap();
        let cache = Arc::new(gateway_policy::JwksCache::new(300, 900));
        registry.add(vec![source(&cache), source(&cache)]);
        registry.add(vec![source(&cache)]);
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        while registry.live() != 1 && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(registry.live(), 1, "duplicates are ignored");
        drop(cache);
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        while registry.live() != 0 && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert_eq!(registry.live(), 0, "the task ends once the cache is gone");
    }
}
```

The test uses `JwksRefreshers::live(&self) -> usize`, which counts the running tasks; add it to the interface.

- [ ] **Step 2: Run it to verify it fails**

Run: `cargo test --locked -p gateway-runtime --lib registry_tests`
Expected: compile error: `JwksRefreshers` not found.

- [ ] **Step 3: Implement**

Replace `JwksRefresher` with the registry. Keep V4's `fetch`, `log` and the outcome handling of `refresh_loop` (including the v4-fixes timing) exactly. Only the ownership changes:

```rust
/// One thread (`jwks-refresh`) refreshing every live JWKS cache of every
/// generation. A cache shared by two generations (carried over by a reload)
/// has one task; a task holds the cache weakly and ends within one tick once
/// the last generation using the cache is gone.
pub struct JwksRefreshers {
    sender: tokio::sync::mpsc::Sender<JwksSource>,
    live: Arc<std::sync::Mutex<std::collections::HashSet<usize>>>,
}

impl JwksRefreshers {
    pub fn start() -> std::io::Result<Arc<Self>> {
        let (sender, mut receiver) = tokio::sync::mpsc::channel::<JwksSource>(256);
        let live: Arc<std::sync::Mutex<std::collections::HashSet<usize>>> = Arc::default();
        let tasks = Arc::clone(&live);
        std::thread::Builder::new()
            .name(JWKS_REFRESH_THREAD.into())
            .spawn(move || {
                let runtime = tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                    .expect("build JWKS refresh runtime");
                runtime.block_on(async move {
                    let connector = Arc::new(Connector::new(None));
                    while let Some(source) = receiver.recv().await {
                        let key = Arc::as_ptr(&source.cache) as usize;
                        if !tasks.lock().unwrap_or_else(|e| e.into_inner()).insert(key) {
                            continue;
                        }
                        let weak = WeakSource::from(source);
                        tokio::spawn(refresh_loop(weak, Arc::clone(&connector), Arc::clone(&tasks), key));
                    }
                });
            })?;
        Ok(Arc::new(Self { sender, live }))
    }

    /// Starts refreshing every source whose cache has no task yet. Blocking
    /// send: call from a startup or reload thread, never from the runtime.
    pub fn add(&self, sources: Vec<JwksSource>) {
        for source in sources {
            let _ = self.sender.blocking_send(source);
        }
    }

    pub fn live(&self) -> usize {
        self.live.lock().unwrap_or_else(|e| e.into_inner()).len()
    }
}

/// A `JwksSource` holding its cache weakly.
struct WeakSource {
    policy_id: String,
    url: JwksUrl,
    refresh: Duration,
    cache: std::sync::Weak<gateway_policy::JwksCache>,
}

impl From<JwksSource> for WeakSource {
    fn from(source: JwksSource) -> Self {
        Self {
            policy_id: source.policy_id,
            url: source.url,
            refresh: source.refresh,
            cache: Arc::downgrade(&source.cache),
        }
    }
}
```

`refresh_loop(source: WeakSource, connector, live, key)`:
- At the top of each iteration, `let Some(cache) = source.cache.upgrade() else { live.lock()…remove(&key); return; };`.
- Use `cache` exactly where V4 used `source.cache`.
- Drop the strong `cache` before the `TICK` sleep.
- The `stop` flag goes away: the registry lives as long as the process.
- `log` takes the policy id from `source.policy_id`.

`generation.rs`:
- Remove `jwks` from `Generation`.
- `Generation::new(snapshot)` just wraps the snapshot.
- `wait_for_jwks` is unchanged. A carried cache already has keys, so it waits only for new caches.

`reload.rs`:
- `ReloaderParts` and `Reloader` gain `jwks: Arc<JwksRefreshers>`.
- In `run`, right after a successful prepare and before `wait_for_jwks`, call `self.jwks.add(prepared.generation.snapshot.policies().jwks_sources());`.

`serve.rs`:
- Create the registry with `let jwks = JwksRefreshers::start()` (exit 3 on error), then call `jwks.add(first.snapshot.policies().jwks_sources())` before building the store.
- Pass `jwks` into `ReloaderParts`.

`lib.rs`: export `JwksRefreshers` instead of `JwksRefresher`.

Update the existing `reload.rs` test fixture so it passes `jwks: JwksRefreshers::start().unwrap()`.

- [ ] **Step 4: Run the tests**

Run:
```bash
cargo test --locked -p gateway-runtime --lib registry_tests
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration/test_policy.py -q
```
Expected: the registry test and the V4 policy E2E tests pass.

Mutation check: remove the `insert` duplicate check. `one_task_per_cache…` must fail. Restore.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/jwks_refresh.rs crates/gateway-runtime/src/generation.rs crates/gateway-runtime/src/reload.rs crates/gateway-runtime/src/lib.rs crates/gateway-runtime/tests/reload.rs apps/gatewayd/src/serve.rs
git commit -m "Refresh every live JWKS cache from one process-wide registry

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 11: Share the Lua executor across reloads

**Files:**
- Modify: `crates/gateway-runtime/src/plugin_step.rs`, `crates/gateway-runtime/src/generation.rs`
- Test: the `plugin_step.rs` unit tests

**Interfaces:**
- Consumes: V5's `PluginSet { executor: LuaExecutor, plugins, bundles: Vec<(String, u64)> }`, `PluginSet::prepare`, `ExecutorConfig` (`PartialEq`) and `LuaExecutor::start` *(verify against merged code first, including the v5-fixes2 bounded shutdown)*.
- Produces:
  - `PluginSet::prepare_after(config, config_dir, previous: Option<&PluginSet>) -> Result<(Option<PluginSet>, bool), Problem>`. The `bool` is true when a previous executor existed and was replaced.
  - `PluginSet::shares_executor_with(&self, other: &PluginSet) -> bool`.
  - `prepare_generation` emits `Reset { kind: "lua_pool", id: "lua_executor" }`.

- [ ] **Step 1: Write the failing test**

Add to the `plugin_step.rs` tests. A temporary plugin root holds one bundle; reuse V5's test helpers that write bundles, if there are any (verify).

```rust
    #[test]
    fn an_unchanged_bundle_list_and_executor_config_share_the_executor() {
        let (config, dir) = config_with_one_plugin(4); // helper: compiled config + plugin root, threads = 4
        let first = PluginSet::prepare(&config, dir.path()).unwrap().unwrap();
        let (same, replaced) = PluginSet::prepare_after(&config, dir.path(), Some(&first)).unwrap();
        assert!(!replaced);
        assert!(same.unwrap().shares_executor_with(&first));
        let (config2, _) = config_with_one_plugin_in(&dir, 2); // same bundle, threads = 2
        let (other, replaced) = PluginSet::prepare_after(&config2, dir.path(), Some(&first)).unwrap();
        assert!(replaced);
        assert!(!other.unwrap().shares_executor_with(&first));
    }
```

Write the two helpers in the test module from V5's existing test setup, after reading it. They must use a fresh temporary directory and no fixed paths.

- [ ] **Step 2: Run it to verify it fails**

Run: `cargo test --locked -p gateway-runtime --lib plugin_step`
Expected: compile errors: `prepare_after` and `shares_executor_with` do not exist.

- [ ] **Step 3: Implement**

In `PluginSet`:
- Change `executor: LuaExecutor` to `executor: Arc<LuaExecutor>`.
- Add an `executor_config: ExecutorConfig` field.
- Move the current body of `prepare` into `prepare_after`, which returns `(Option<Self>, bool)`.
- `prepare` becomes `Self::prepare_after(config, config_dir, None).map(|(set, _)| set)`.

Where the executor is started, replace the `LuaExecutor::start(…)` call with:

```rust
        let fingerprints: Vec<(String, u64)> =
            bundles.iter().map(|b| (b.id().to_string(), b.fingerprint)).collect();
        let reusable = previous.filter(|p| p.bundles == fingerprints && p.executor_config == executor_config);
        let replaced = previous.is_some() && reusable.is_none();
        let executor = match reusable {
            Some(previous) => Arc::clone(&previous.executor),
            None => Arc::new(
                LuaExecutor::start(executor_config, &bundles)
                    .map_err(|message| Problem::new(PLUGIN_UNAVAILABLE, "/spec/lua_executor", message))?,
            ),
        };
```

Return `Ok((Some(Self { executor, executor_config, plugins, bundles: fingerprints }), replaced))`. When no plugin is bound, return `Ok((None, previous.is_some()))`.

`shutdown(self)` stays `drop(self)`: the executor stops when its last `Arc` drops. The generation tracker makes sure that drop happens on the janitor thread.

Add:

```rust
    /// True when both sets run on the same executor (V6b reuse).
    pub fn shares_executor_with(&self, other: &PluginSet) -> bool {
        Arc::ptr_eq(&self.executor, &other.executor)
    }
```

`run` calls `set.executor.call(…)` unchanged; this works through `Arc` deref.

In `generation.rs` `prepare_generation`:

```rust
    let (plugins, lua_replaced) = PluginSet::prepare_after(&config, config_dir, previous.plugins())?;
    let (snapshot, policy_resets) = Snapshot::prepare_after(config, generation, previous)?;
    let snapshot = snapshot.with_plugins(plugins.map(Arc::new));
    let mut resets: Vec<Reset> = policy_resets.into_iter().map(|r| Reset { kind: r.kind, id: r.policy_id }).collect();
    if lua_replaced {
        resets.push(Reset { kind: "lua_pool", id: "lua_executor".into() });
    }
```

- [ ] **Step 4: Run the tests**

Run:
```bash
cargo test --locked -p gateway-runtime --lib plugin_step
cargo test --locked --workspace
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration/test_lua.py -q
```
Expected: all green.

- [ ] **Step 5: Commit**

```bash
git add crates/gateway-runtime/src/plugin_step.rs crates/gateway-runtime/src/generation.rs
git commit -m "Share the Lua executor across reloads when bundles and executor config are unchanged

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 12: E2E carry-over, README, final verification

**Files:**
- Modify: `tests/integration/test_reload.py`, `README.md`, `examples/standalone/README.md`

**Interfaces:**
- Consumes:
  - V4's `test_policy.py` helpers: `jwt_policy`, `limit_policy`, `policy_config`, and the `jwks`, `trust` and `signing_key` fixtures.
  - V5's `test_lua.py` helpers: `write_bundle`, `set_header`, `with_plugin`, `upstream_headers`.
  *(verify the names)*
- Produces: the V6b PR is complete.

- [ ] **Step 1: Add the carry-over tests to `test_reload.py`**

Import the fixtures by adding `from test_policy import jwks, trust, signing_key, jwt_policy, limit_policy, policy_config, get` and `from test_lua import write_bundle, set_header, with_plugin, upstream_headers` (pytest discovers fixtures imported into a module). Then add:

```python
def stderr_events(gw, event: str) -> list[dict]:
    import json as _json
    return [l for l in (_json.loads(x) for x in gw.log_path.read_text().splitlines() if x.startswith("{"))
            if l.get("event") == event]


def test_an_unchanged_rate_limit_keeps_its_bucket_and_a_changed_one_starts_full(start_gateway, echo, port):
    upstream = echo().address
    config = policy_config(port, upstream, [limit_policy("ip", "client_ip", 1, 20)], ["ip"])
    gw = start_gateway(config)
    assert sum(get(gw).status_code == 200 for _ in range(25)) <= 21
    started = time.monotonic()
    same = policy_config(port, upstream, [limit_policy("ip", "client_ip", 1, 20)], ["ip"])
    same["spec"]["timeouts"]["idle_ms"] = 61000  # a real change elsewhere
    gw.write_config(same)
    assert gw.admin("POST", "/v1/reload")[0] == 200
    allowed = sum(get(gw).status_code == 200 for _ in range(20))
    elapsed = time.monotonic() - started
    # Refill is 1 token per second: a carried bucket allows at most about
    # `elapsed` more; a fresh one would allow 20.
    assert allowed <= int(elapsed) + 2, (allowed, elapsed)
    assert not stderr_events(gw, "state_reset")

    changed = policy_config(port, upstream, [limit_policy("ip", "client_ip", 1, 30)], ["ip"])
    gw.write_config(changed)
    assert gw.admin("POST", "/v1/reload")[0] == 200
    assert sum(get(gw).status_code == 200 for _ in range(30)) >= 25
    last = stderr_events(gw, "state_reset")[-1]
    assert (last["kind"], last["id"]) == ("rate_limit", "ip")


def test_an_unchanged_jwks_cache_is_not_refetched(start_gateway, echo, port, jwks, trust, signing_key):
    upstream = echo().address
    config = policy_config(port, upstream, [jwt_policy(jwks.url)], ["jwt"])
    gw = start_gateway(config, env=trust)
    token = signing_key.token()
    wait_for_status = lambda: get(gw, token).status_code == 200
    deadline = time.monotonic() + 20
    while not wait_for_status():
        assert time.monotonic() < deadline
        time.sleep(0.1)
    fetches = jwks.fetches
    same = policy_config(port, upstream, [jwt_policy(jwks.url)], ["jwt"])
    same["spec"]["timeouts"]["idle_ms"] = 61000
    gw.write_config(same)
    assert gw.admin("POST", "/v1/reload")[0] == 200
    assert get(gw, token).status_code == 200, "keys carried over: no 503 window"
    time.sleep(1)
    assert jwks.fetches == fetches


def test_a_new_unreachable_jwks_url_is_published_and_fails_closed(start_gateway, echo, port, ca, trust, signing_key):
    from jwks_server import JwksServer

    issued = ca.issue("gone", ["localhost"])
    gone = JwksServer(issued.cert_file, issued.key_file, [signing_key])
    gone.stop()
    upstream = echo().address
    gw = start_gateway(make_config(port, [backend("echo", upstream)]), env=trust)
    gw.write_config(policy_config(port, upstream, [jwt_policy(gone.url)], ["jwt"]))
    started = time.monotonic()
    status, body = gw.admin("POST", "/v1/reload")
    assert status == 200 and body["generation"] == 2
    assert time.monotonic() - started < 15, "bounded by the 5 s prefetch"
    response = get(gw, signing_key.token())
    assert response.status_code == 503


def test_lua_plugin_config_changes_apply_and_the_executor_is_reused(start_gateway, echo, port, tmp_path):
    write_bundle(tmp_path / "plugins", "hdr", set_header("x-color", "config"))  # V5 helper (verify signature)
    config = with_plugin(make_config(port, [backend("echo", echo().address)]), tmp_path / "plugins", "hdr", {"value": "blue"})
    gw = start_gateway(config)
    assert ["x-color", "blue"] in upstream_headers(httpx.get(f"{gw.url}/api/x", headers=HOST))
    gw.write_config(with_plugin(make_config(port, [backend("echo", echo().address)]), tmp_path / "plugins", "hdr", {"value": "green"}))
    assert gw.admin("POST", "/v1/reload")[0] == 200
    assert ["x-color", "green"] in upstream_headers(httpx.get(f"{gw.url}/api/x", headers=HOST))
    assert not [e for e in stderr_events(gw, "state_reset") if e.get("kind") == "lua_pool"]
    threads = with_plugin(make_config(port, [backend("echo", echo().address)]), tmp_path / "plugins", "hdr", {"value": "green"})
    threads["spec"]["lua_executor"]["threads"] = 2
    gw.write_config(threads)
    assert gw.admin("POST", "/v1/reload")[0] == 200
    assert [e for e in stderr_events(gw, "state_reset") if e.get("kind") == "lua_pool"]
    assert ["x-color", "green"] in upstream_headers(httpx.get(f"{gw.url}/api/x", headers=HOST))
```

`with_plugin` and `set_header` come from V5, and their exact signatures are not known here. If they differ, adapt the calls by meaning: one bundle that sets a header from `config.value`. The plugin root is `tmp_path / "plugins"`. Add `import httpx` and `from conftest import backend, make_config` at the top of the module if they are not already there.

- [ ] **Step 2: Run, then do the mutation check**

Run:
```bash
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration/test_reload.py -q
python3 -m pytest tests/integration -q
```
Expected: all pass.

Mutation check: make `PolicySet::carry_over` always rebuild, then rebuild the binary. `test_an_unchanged_rate_limit_keeps_its_bucket…` must fail on `allowed`, and `test_an_unchanged_jwks_cache_is_not_refetched` must fail on `fetches`. Restore and rebuild. Run `test_reload.py` three times to check stability.

- [ ] **Step 3: README (V6b)**

Verify each statement against the code first.

- Status row: "Implemented (V6a, state carry-over V6b)".
- Replace the V6a known-limitation statement about rebuilt state with the following:
  - **Rate-limit buckets:** "A reload keeps rate-limit buckets of unchanged policies (same id and settings); a changed policy starts full and logs `state_reset`."
  - **JWKS:** "Keys of unchanged JWT policies carry over without a refetch; a new `jwks_url` is fetched for up to 5 s before publishing and its routes answer 503 `jwks_unavailable` until keys arrive."
  - **Lua executor:** "The Lua executor is reused when bundles and `lua_executor` are unchanged; otherwise a new one starts, and while generations overlap both run (peak threads may exceed `lua_executor.threads`)."

- [ ] **Step 4: Full verification**

Run:
```bash
cargo fmt --all --check
cargo clippy --locked --workspace --all-targets -- -D warnings
cargo test --locked --workspace
cargo build --release --locked -p gatewayd
python3 -m pytest tests/integration -q
```
Expected: everything is green.

- [ ] **Step 5: Commit**

```bash
git add tests/integration/test_reload.py README.md examples/standalone/README.md
git commit -m "Test reload state carry-over end to end; document it

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

**V6b ends here: open the second PR.**

---

## Self-review against the spec

- **§1 decisions:**
  - SIGHUP handler: Task 5.
  - Temp-name, chmod and rename bind: Task 4.
  - V6a/V6b split: Parts A and B.
  - Fresh bucket on change: Task 9.
  - JWKS fail-closed publish: Tasks 3, 10 and 12.
  - Fatal admin bind: Tasks 4–5.
  - Deferred items (certificate rotation, ListenFds): Task 8 README.
- **§2 seam:**
  - Consumed by name (Lifecycle, Telemetry, `start_admin`, conftest `admin_socket_path`).
  - The `ServerHooks.extra_services` parameter is not needed by V6, which uses its own admin threads.
  - Ownership:
    - V6 owns `/health/*`, `/v1/*`, the readiness and shutdown flags, and the snapshot drain.
    - V7 reads the generation from the store.
    - `config_published` connects to V7 metrics.
- **§3.1 triggers and pipeline:**
  - Triggers and pipeline: Tasks 3, 5 and 6.
  - Failure keeps the old snapshot, including `catch`-equivalent panic handling through the thread join: Task 3 tests.
  - `RESTART_REQUIRED` list: Task 1.
  - Reload-aware `max_in_flight`: Task 1.
  - Pinned `Arc` per request: unchanged from V2, `new_ctx` pins.
  - Retention and drain: Tasks 2 and 8.
- **§3.1 admin socket:**
  - All bullets: Task 4.
  - Readiness flip at SIGTERM: Task 5, tested in Task 8.
  - CLI: Task 6.
- **§3.1 testing:**
  - 100 reloads at 100 req/s, with generation, route and backend agreement in the access log: Task 7.
  - Admin cases: Tasks 4 and 7.
    - Covered: mode 0660, stale socket, non-socket file, live socket, concurrent 409, invalid and restart-required reloads keeping the generation, oversize head, slow client, pipelining.
  - Drain with 4 reloads and one real 60 s drain: Task 8.
  - Unit tests for the `restart_required` diff and the tracker with an injected clock: Tasks 1–2.
- **§3.2 V6b:**
  - Buckets: Task 9.
  - JWKS: Tasks 9 and 10.
  - Lua pools: Task 11.
  - Round-robin cursors reset per snapshot (unchanged).
  - E2E: Task 12.
- **§6 Pingora facts to verify:**
  - Checked and cited above:
    - SIGHUP is fatal by default.
    - Body filters run on upgraded frames.
    - `Server::run` returns.
    - The UDS bind unlinks.
  - Deferred to V7's plan: `set_min_send_rate`, `EMFILE`, `ServeHttp`.
- **Deviations from the spec text:** listed under "Plan decisions" 1–8. These are the strong-`Arc` retention, the not-ready refusal, the status field names, and the process-wide JWKS registry.

> **Controller note (2026-12-13):** do not use `port ± 1` for the second listener address in `test_stale_socket…`; allocate it the same way as every other listener (the conftest per-test fixture / listener-address helper) so no test races on a guessed port (V3 lesson).
