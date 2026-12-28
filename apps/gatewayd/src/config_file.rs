use std::fs::File;
use std::io::Read;
use std::path::Path;

use gateway_config::{
    CompileContext, CompiledConfig, ConfigError, Problem, compile_config, parse_config_in,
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
    load_in(path, &CompileContext::standalone())
}

/// `load` for a document that comes from the given source.
pub fn load_in(path: &Path, context: &CompileContext) -> Result<CompiledConfig, LoadError> {
    compile_bytes_in(&read_bounded(path)?, context).map(|(config, _)| config)
}

/// Like `load`, and also returns the lower-case hex SHA-256 of the file bytes.
pub fn load_with_digest(path: &Path) -> Result<(CompiledConfig, String), LoadError> {
    compile_bytes(&read_bounded(path)?)
}

/// Parses and compiles configuration bytes (a file's, or a control-plane
/// snapshot's) and returns them with the lower-case hex SHA-256 of the bytes.
pub fn compile_bytes(bytes: &[u8]) -> Result<(CompiledConfig, String), LoadError> {
    compile_bytes_in(bytes, &CompileContext::standalone())
}

/// `compile_bytes` for a document from the given source. The context decides
/// whether the route and backend tables may be empty.
pub fn compile_bytes_in(
    bytes: &[u8],
    context: &CompileContext,
) -> Result<(CompiledConfig, String), LoadError> {
    if bytes.len() as u64 > MAX_CONFIG_BYTES {
        return Err(too_large());
    }
    let digest = sha256_hex(bytes);
    let native = parse_config_in(bytes, context)?;
    Ok((compile_config(native, context)?, digest))
}

fn too_large() -> LoadError {
    LoadError {
        exit_code: exit::CONFIG,
        problems: vec![Problem::new(
            CONFIG_TOO_LARGE,
            "",
            format!("configuration file is larger than {MAX_CONFIG_BYTES} bytes"),
        )],
    }
}

fn sha256_hex(bytes: &[u8]) -> String {
    openssl::sha::sha256(bytes)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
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
        return Err(too_large());
    }
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A valid configuration whose exact bytes (indent of one space and two
    /// trailing newlines) the digest below was computed from with Python's
    /// `hashlib.sha256`.
    const FIXED: &str = r#"{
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

"#;
    const FIXED_SHA256: &str = "9ff9a69b6171c8fb705d944993da05e0e97cf0e4bf588418476f0c9688a520f6";

    fn temp_file(name: &str, bytes: &[u8]) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("zaaf-config-file-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join(name);
        std::fs::write(&path, bytes).unwrap();
        path
    }

    #[test]
    fn sha256_matches_the_standard_test_vector() {
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
    }

    #[test]
    fn the_digest_covers_the_exact_raw_file_bytes() {
        let path = temp_file("fixed.json", FIXED.as_bytes());
        let (config, digest) = load_with_digest(&path).ok().unwrap();
        assert_eq!(digest, FIXED_SHA256);
        assert_eq!(config.listeners.len(), 1);

        // Whitespace the parser ignores still changes the digest.
        let spaced = temp_file("spaced.json", format!("{FIXED}  \n").as_bytes());
        let (spaced_config, spaced_digest) = load_with_digest(&spaced).ok().unwrap();
        assert_ne!(spaced_digest, FIXED_SHA256);
        assert_eq!(spaced_digest, sha256_hex(format!("{FIXED}  \n").as_bytes()));
        assert_eq!(spaced_config.listeners.len(), config.listeners.len());
    }

    #[test]
    fn load_returns_the_same_configuration() {
        let path = temp_file("same.json", FIXED.as_bytes());
        let plain = load(&path).ok().unwrap();
        let (with_digest, _) = load_with_digest(&path).ok().unwrap();
        assert_eq!(plain.native, with_digest.native);
    }

    #[test]
    fn compile_bytes_matches_the_file_path_and_caps_the_size() {
        let path = temp_file("bytes.json", FIXED.as_bytes());
        let (from_file, file_digest) = load_with_digest(&path).ok().unwrap();
        let (from_bytes, digest) = compile_bytes(FIXED.as_bytes()).ok().unwrap();
        assert_eq!(
            (digest.as_str(), from_bytes.native),
            (file_digest.as_str(), from_file.native)
        );
        let big = vec![b' '; MAX_CONFIG_BYTES as usize + 1];
        let error = compile_bytes(&big).err().unwrap();
        assert_eq!(error.problems[0].code, CONFIG_TOO_LARGE);
    }

    #[test]
    fn only_the_kubernetes_context_loads_an_empty_table() {
        let mut doc: serde_json::Value = serde_json::from_str(FIXED).unwrap();
        doc["spec"]["backends"] = serde_json::json!([]);
        doc["spec"]["routes"] = serde_json::json!([]);
        let empty = serde_json::to_string(&doc).unwrap();
        assert!(compile_bytes(empty.as_bytes()).is_err());
        let context = CompileContext::kubernetes();
        let (config, digest) = compile_bytes_in(empty.as_bytes(), &context).ok().unwrap();
        assert!(config.routes.is_empty() && config.backends.is_empty());
        assert_eq!(digest, sha256_hex(empty.as_bytes()));
        let path = temp_file("empty.json", empty.as_bytes());
        assert!(load(&path).is_err());
        assert!(load_in(&path, &context).is_ok());
    }

    #[test]
    fn an_unreadable_or_invalid_file_has_no_digest() {
        let missing = std::env::temp_dir().join("zaaf-no-such-config.json");
        assert!(load_with_digest(&missing).is_err());
        let bad = temp_file("bad.json", b"{ nope");
        assert!(load_with_digest(&bad).is_err());
    }
}
