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
            return Err(format!(
                "manifest hooks must be [\"{HOOK_BEFORE_UPSTREAM}\"]"
            ));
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
