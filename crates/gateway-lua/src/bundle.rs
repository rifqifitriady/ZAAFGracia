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
        return Err(BundleError::invalid(
            "bundle name is not a valid identifier",
        ));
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
    let size = serde_json::to_vec(config)
        .map(|b| b.len())
        .unwrap_or(usize::MAX);
    if size > MAX_CONFIG_BYTES {
        return Err((
            format!("plugin config is larger than {MAX_CONFIG_BYTES} bytes"),
            String::new(),
        ));
    }
    schema::validate(
        &bundle.manifest.config_schema,
        &Value::Object(config.clone()),
    )
    .map_err(|pointer| {
        (
            "plugin config does not match the bundle's config_schema".into(),
            pointer,
        )
    })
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
        return Err(BundleError::invalid(format!(
            "{name} is not a regular file"
        )));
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
        return Err(BundleError::invalid(format!(
            "{name} is larger than {limit} bytes"
        )));
    }
    Ok(bytes)
}

fn is_identifier(s: &str) -> bool {
    let mut chars = s.chars();
    matches!(chars.next(), Some('a'..='z'))
        && s.len() <= 63
        && chars.all(|c| matches!(c, 'a'..='z' | '0'..='9' | '-'))
}
