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
    std::fs::write(
        dir.join("manifest.json"),
        serde_json::to_vec(manifest).unwrap(),
    )
    .unwrap();
    std::fs::write(dir.join("plugin.lua"), script).unwrap();
}
