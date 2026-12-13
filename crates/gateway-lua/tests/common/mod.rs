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
    std::fs::write(
        dir.join("manifest.json"),
        serde_json::to_vec(manifest).unwrap(),
    )
    .unwrap();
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
    executor
        .call(0, input(), Arc::new(config))
        .blocking_result()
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
