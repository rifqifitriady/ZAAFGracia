//! The managed bootstrap file (spec §3.1,
//! `contracts/config/managed-bootstrap-v1alpha1.schema.json`): where the
//! control plane is, which identity files to use, and the two sockets the
//! node owns. Routes and listeners never come from here. C3 adds the disk
//! cache, `files.allowed_roots` and the optional readiness endpoint.

use std::io::Read;
use std::net::SocketAddr;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use gateway_config::Problem;
use serde_json::{Map, Value};

use crate::paths::{AllowedRoot, normalize};
use crate::source::SourceKind;

pub const BOOTSTRAP_INVALID: &str = "BOOTSTRAP_INVALID";
/// Same code `gatewayd` uses for an unreadable configuration file.
pub const IO_ERROR: &str = "IO_ERROR";
pub const MAX_BOOTSTRAP_BYTES: u64 = 64 * 1024;
pub const API_VERSION: &str = "gateway.example.org/v1alpha1";
pub const KIND: &str = "ManagedBootstrap";

pub const DEFAULT_CACHE_DIRECTORY: &str = "/var/lib/gateway/managed";
pub const DEFAULT_STARTUP_WAIT_SECONDS: u64 = 15;
pub const MAX_STARTUP_WAIT_SECONDS: u64 = 120;
pub const MAX_ALLOWED_ROOTS: usize = 16;

/// Top-level keys and the keys of each section, exactly as the schema lists them.
pub const TOP_KEYS: [&str; 10] = [
    "apiVersion",
    "kind",
    "control_plane",
    "identity",
    "admin",
    "telemetry",
    "cache",
    "files",
    "health",
    "source",
];
pub const REQUIRED_KEYS: [&str; 6] = [
    "apiVersion",
    "kind",
    "control_plane",
    "identity",
    "admin",
    "telemetry",
];
pub const CONTROL_PLANE_KEYS: [&str; 2] = ["endpoint", "server_name"];
pub const IDENTITY_KEYS: [&str; 3] = ["certificate_file", "private_key_file", "ca_file"];
pub const ADMIN_KEYS: [&str; 1] = ["socket_path"];
pub const TELEMETRY_KEYS: [&str; 1] = ["metrics_address"];
pub const CACHE_KEYS: [&str; 3] = ["enabled", "directory", "startup_wait_seconds"];
pub const FILES_KEYS: [&str; 1] = ["allowed_roots"];
pub const HEALTH_KEYS: [&str; 1] = ["address"];

/// The disk cache (C3 §10.1–§10.4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CacheSettings {
    /// False: no cache files, no persisted fencing state (C2's behaviour).
    pub enabled: bool,
    pub directory: PathBuf,
    /// How long startup waits for a control-plane snapshot before it
    /// serves the cache.
    pub startup_wait: Duration,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Bootstrap {
    /// Canonical path of the bootstrap file; relative paths in snapshots
    /// (`plugin_root`) resolve against its directory.
    pub path: PathBuf,
    /// `https://host:port`, as written.
    pub endpoint: String,
    pub host: String,
    pub port: u16,
    /// Verified in the distributor certificate and sent as SNI.
    pub server_name: String,
    pub certificate_file: PathBuf,
    pub private_key_file: PathBuf,
    pub ca_file: PathBuf,
    pub admin_socket: PathBuf,
    pub metrics_address: SocketAddr,
    pub cache: CacheSettings,
    /// Where snapshot paths may point (C3 §10.8). Default: the bootstrap
    /// file's directory.
    pub allowed_roots: Vec<AllowedRoot>,
    /// The plain-HTTP readiness endpoint; `None`: not served.
    pub health_address: Option<SocketAddr>,
    /// Who may publish to this node: `control-plane` (default) or
    /// `kubernetes`.
    pub source: SourceKind,
}

impl Bootstrap {
    /// The directory snapshot-relative paths resolve against.
    pub fn directory(&self) -> &Path {
        self.path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("/"))
    }
}

#[derive(Debug)]
pub enum BootstrapError {
    /// The file cannot be read (exit 3).
    Unreadable(Problem),
    /// The file is not a valid bootstrap (exit 1).
    Invalid(Vec<Problem>),
}

impl BootstrapError {
    pub fn problems(&self) -> Vec<Problem> {
        match self {
            BootstrapError::Unreadable(problem) => vec![problem.clone()],
            BootstrapError::Invalid(problems) => problems.clone(),
        }
    }
}

/// Reads (64 KiB cap), parses and validates the bootstrap file, then
/// checks what needs the disk: the file mode (no group or world write bit)
/// and each allowed root (an existing directory, stored with its canonical
/// form).
pub fn load(path: &Path) -> Result<Bootstrap, BootstrapError> {
    let unreadable = |error: std::io::Error| {
        BootstrapError::Unreadable(Problem::new(
            IO_ERROR,
            "",
            format!("cannot read the bootstrap file: {}", error.kind()),
        ))
    };
    let canonical = std::fs::canonicalize(path).map_err(unreadable)?;
    let file = std::fs::File::open(&canonical).map_err(unreadable)?;
    let mode = file.metadata().map_err(unreadable)?.permissions().mode();
    if mode & 0o022 != 0 {
        return Err(BootstrapError::Invalid(vec![invalid(
            "",
            "the bootstrap file must not be writable by group or other users",
        )]));
    }
    let mut bytes = Vec::new();
    file.take(MAX_BOOTSTRAP_BYTES + 1)
        .read_to_end(&mut bytes)
        .map_err(unreadable)?;
    if bytes.len() as u64 > MAX_BOOTSTRAP_BYTES {
        return Err(BootstrapError::Invalid(vec![invalid(
            "",
            "the bootstrap file is larger than 64 KiB",
        )]));
    }
    let (mut bootstrap, explicit_roots) =
        parse_inner(&bytes, canonical.clone()).map_err(BootstrapError::Invalid)?;
    if explicit_roots {
        let mut problems = Vec::new();
        for (i, root) in bootstrap.allowed_roots.iter_mut().enumerate() {
            match std::fs::metadata(&root.written) {
                Ok(meta) if meta.is_dir() => {
                    root.canonical = std::fs::canonicalize(&root.written).ok();
                }
                _ => problems.push(invalid(
                    &format!("/files/allowed_roots/{i}"),
                    "must name an existing directory",
                )),
            }
        }
        if !problems.is_empty() {
            return Err(BootstrapError::Invalid(problems));
        }
    } else {
        // The directory as the operator wrote the path, and as resolved.
        let written = std::path::absolute(path)
            .ok()
            .and_then(|p| p.parent().map(normalize))
            .unwrap_or_else(|| bootstrap.directory().to_path_buf());
        bootstrap.allowed_roots = vec![AllowedRoot {
            written,
            canonical: Some(bootstrap.directory().to_path_buf()),
        }];
    }
    Ok(bootstrap)
}

fn invalid(pointer: &str, message: &str) -> Problem {
    Problem::new(BOOTSTRAP_INVALID, pointer, message)
}

/// Validates the document. Every problem names a pointer; messages never
/// echo a value from the file. Nothing here touches the disk: allowed
/// roots have no canonical form yet (`load` adds it).
pub fn parse(bytes: &[u8], path: PathBuf) -> Result<Bootstrap, Vec<Problem>> {
    parse_inner(bytes, path).map(|(bootstrap, _)| bootstrap)
}

/// `parse`, and whether `files.allowed_roots` was given.
fn parse_inner(bytes: &[u8], path: PathBuf) -> Result<(Bootstrap, bool), Vec<Problem>> {
    let document: Value = serde_json::from_slice(bytes)
        .map_err(|_| vec![invalid("", "the bootstrap file is not valid JSON")])?;
    // As in the native config: every reader must see the same document.
    if let Ok(Some(pointer)) = gateway_config::find_duplicate_key(bytes) {
        return Err(vec![invalid(&pointer, "duplicate key")]);
    }
    let mut problems = Vec::new();
    let top = object(&document, "", &TOP_KEYS, &REQUIRED_KEYS, &mut problems);
    let Some(top) = top else {
        return Err(problems);
    };
    if top.get("apiVersion").is_some_and(|v| v != API_VERSION) {
        problems.push(invalid(
            "/apiVersion",
            "apiVersion must be gateway.example.org/v1alpha1",
        ));
    }
    if top.get("kind").is_some_and(|v| v != KIND) {
        problems.push(invalid("/kind", "kind must be ManagedBootstrap"));
    }
    let control = top.get("control_plane").and_then(|v| {
        object(
            v,
            "/control_plane",
            &CONTROL_PLANE_KEYS,
            &["endpoint"],
            &mut problems,
        )
    });
    let identity = top.get("identity").and_then(|v| {
        object(
            v,
            "/identity",
            &IDENTITY_KEYS,
            &IDENTITY_KEYS,
            &mut problems,
        )
    });
    let admin = top
        .get("admin")
        .and_then(|v| object(v, "/admin", &ADMIN_KEYS, &ADMIN_KEYS, &mut problems));
    let telemetry = top.get("telemetry").and_then(|v| {
        object(
            v,
            "/telemetry",
            &TELEMETRY_KEYS,
            &TELEMETRY_KEYS,
            &mut problems,
        )
    });

    let endpoint = control
        .and_then(|c| c.get("endpoint"))
        .and_then(|v| endpoint(v, &mut problems));
    let server_name = control.and_then(|c| c.get("server_name")).map(|v| {
        string(v, "/control_plane/server_name", 1, 253, &mut problems).unwrap_or_default()
    });
    let file = |key: &str, problems: &mut Vec<Problem>| {
        identity
            .and_then(|i| i.get(key))
            .and_then(|v| absolute_path(v, &format!("/identity/{key}"), problems))
    };
    let certificate_file = file("certificate_file", &mut problems);
    let private_key_file = file("private_key_file", &mut problems);
    let ca_file = file("ca_file", &mut problems);
    let admin_socket = admin
        .and_then(|a| a.get("socket_path"))
        .and_then(|v| string(v, "/admin/socket_path", 1, 512, &mut problems));
    let metrics_address = telemetry
        .and_then(|t| t.get("metrics_address"))
        .and_then(|v| string(v, "/telemetry/metrics_address", 1, 512, &mut problems))
        .and_then(|text| match text.parse::<SocketAddr>() {
            Ok(address) => Some(address),
            Err(_) => {
                problems.push(invalid(
                    "/telemetry/metrics_address",
                    "metrics_address must be an IP address and port",
                ));
                None
            }
        });
    let cache = top
        .get("cache")
        .and_then(|v| object(v, "/cache", &CACHE_KEYS, &[], &mut problems))
        .map(|c| cache_settings(c, &mut problems))
        .unwrap_or_else(default_cache);
    let roots = top
        .get("files")
        .and_then(|v| object(v, "/files", &FILES_KEYS, &[], &mut problems))
        .and_then(|f| f.get("allowed_roots"))
        .map(|v| allowed_roots(v, &mut problems));
    let health_address = top
        .get("health")
        .and_then(|v| object(v, "/health", &HEALTH_KEYS, &HEALTH_KEYS, &mut problems))
        .and_then(|h| h.get("address"))
        .and_then(|v| socket_address(v, "/health/address", &mut problems));
    let source = top
        .get("source")
        .map(|v| source_kind(v, &mut problems))
        .unwrap_or_default();
    if !problems.is_empty() {
        return Err(problems);
    }
    let (endpoint, host, port) = endpoint.expect("checked above");
    let explicit = roots.is_some();
    let directory = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("/"))
        .to_path_buf();
    let allowed_roots = roots.flatten().unwrap_or_else(|| {
        vec![AllowedRoot {
            written: directory,
            canonical: None,
        }]
    });
    Ok((
        Bootstrap {
            path,
            server_name: server_name.unwrap_or_else(|| host.clone()),
            endpoint,
            host,
            port,
            certificate_file: certificate_file.expect("checked above"),
            private_key_file: private_key_file.expect("checked above"),
            ca_file: ca_file.expect("checked above"),
            admin_socket: PathBuf::from(admin_socket.expect("checked above")),
            metrics_address: metrics_address.expect("checked above"),
            cache,
            allowed_roots,
            health_address,
            source,
        },
        explicit,
    ))
}

/// `control-plane` or `kubernetes`.
fn source_kind(value: &Value, problems: &mut Vec<Problem>) -> SourceKind {
    match value.as_str().and_then(SourceKind::parse) {
        Some(kind) => kind,
        None => {
            problems.push(invalid(
                "/source",
                "must be \"control-plane\" or \"kubernetes\"",
            ));
            SourceKind::default()
        }
    }
}

fn default_cache() -> CacheSettings {
    CacheSettings {
        enabled: true,
        directory: PathBuf::from(DEFAULT_CACHE_DIRECTORY),
        startup_wait: Duration::from_secs(DEFAULT_STARTUP_WAIT_SECONDS),
    }
}

fn cache_settings(section: &Map<String, Value>, problems: &mut Vec<Problem>) -> CacheSettings {
    let mut cache = default_cache();
    if let Some(value) = section.get("enabled") {
        match value.as_bool() {
            Some(enabled) => cache.enabled = enabled,
            None => problems.push(invalid("/cache/enabled", "must be a boolean")),
        }
    }
    if let Some(value) = section.get("directory")
        && let Some(directory) = absolute_path(value, "/cache/directory", problems)
    {
        cache.directory = directory;
    }
    if let Some(value) = section.get("startup_wait_seconds") {
        match value.as_u64().filter(|s| *s <= MAX_STARTUP_WAIT_SECONDS) {
            Some(seconds) => cache.startup_wait = Duration::from_secs(seconds),
            None => problems.push(invalid(
                "/cache/startup_wait_seconds",
                "must be an integer from 0 to 120",
            )),
        }
    }
    cache
}

/// 1 to 16 absolute paths, each at most 4096 characters, normalised.
/// `None` inside when any entry is invalid (the problems say which).
fn allowed_roots(value: &Value, problems: &mut Vec<Problem>) -> Option<Vec<AllowedRoot>> {
    const POINTER: &str = "/files/allowed_roots";
    let Some(items) = value.as_array() else {
        problems.push(invalid(POINTER, "must be an array"));
        return None;
    };
    if items.is_empty() || items.len() > MAX_ALLOWED_ROOTS {
        problems.push(invalid(POINTER, "must hold 1 to 16 directories"));
        return None;
    }
    let before = problems.len();
    let roots: Vec<AllowedRoot> = items
        .iter()
        .enumerate()
        .filter_map(|(i, item)| absolute_path(item, &format!("{POINTER}/{i}"), problems))
        .map(|path| AllowedRoot {
            written: normalize(&path),
            canonical: None,
        })
        .collect();
    (problems.len() == before).then_some(roots)
}

fn socket_address(value: &Value, pointer: &str, problems: &mut Vec<Problem>) -> Option<SocketAddr> {
    let text = string(value, pointer, 1, 512, problems)?;
    match text.parse::<SocketAddr>() {
        Ok(address) => Some(address),
        Err(_) => {
            problems.push(invalid(pointer, "must be an IP address and port"));
            None
        }
    }
}

/// An object with only `allowed` keys and every `required` key.
fn object<'a>(
    value: &'a Value,
    pointer: &str,
    allowed: &[&str],
    required: &[&str],
    problems: &mut Vec<Problem>,
) -> Option<&'a Map<String, Value>> {
    let Some(map) = value.as_object() else {
        problems.push(invalid(pointer, "must be an object"));
        return None;
    };
    for key in map.keys() {
        if !allowed.contains(&key.as_str()) {
            problems.push(invalid(
                &format!("{pointer}/{}", escape(key)),
                "unknown field",
            ));
        }
    }
    for key in required {
        if !map.contains_key(*key) {
            problems.push(invalid(
                &format!("{pointer}/{key}"),
                "missing required field",
            ));
        }
    }
    Some(map)
}

/// RFC 6901 escaping for a key in a pointer.
fn escape(key: &str) -> String {
    key.replace('~', "~0").replace('/', "~1")
}

fn string(
    value: &Value,
    pointer: &str,
    min: usize,
    max: usize,
    problems: &mut Vec<Problem>,
) -> Option<String> {
    match value.as_str() {
        Some(s) if (min..=max).contains(&s.chars().count()) => Some(s.to_string()),
        Some(_) => {
            problems.push(invalid(
                pointer,
                &format!("must be {min} to {max} characters"),
            ));
            None
        }
        None => {
            problems.push(invalid(pointer, "must be a string"));
            None
        }
    }
}

fn absolute_path(value: &Value, pointer: &str, problems: &mut Vec<Problem>) -> Option<PathBuf> {
    let text = string(value, pointer, 1, 4096, problems)?;
    let path = PathBuf::from(text);
    if path.is_absolute() {
        Some(path)
    } else {
        problems.push(invalid(pointer, "must be an absolute path"));
        None
    }
}

/// `https://<host>:<port>`, at most 255 characters, exactly the schema's
/// pattern: the host is letters, digits, `.` and `-`, or a bracketed IPv6
/// address (which must also parse); the port is 1 to 65535 in decimal with
/// no sign and no leading zero; no path, query, fragment or userinfo.
fn endpoint(value: &Value, problems: &mut Vec<Problem>) -> Option<(String, String, u16)> {
    const POINTER: &str = "/control_plane/endpoint";
    let text = string(value, POINTER, 1, 255, problems)?;
    let parsed = text.strip_prefix("https://").and_then(|authority| {
        let (host, port) = authority.rsplit_once(':')?;
        let digits = !port.is_empty()
            && port.len() <= 5
            && !port.starts_with('0')
            && port.bytes().all(|b| b.is_ascii_digit());
        let port: u16 = port.parse().ok().filter(|_| digits)?;
        let bare = host.strip_prefix('[').and_then(|h| h.strip_suffix(']'));
        let host = match bare {
            Some(v6)
                if v6
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() || b == b':' || b == b'.') =>
            {
                v6.parse::<std::net::Ipv6Addr>().ok()?.to_string()
            }
            Some(_) => return None,
            None if !host.is_empty()
                && host
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-') =>
            {
                host.to_string()
            }
            None => return None,
        };
        Some((host, port))
    });
    match parsed {
        Some((host, port)) => Some((text, host, port)),
        None => {
            problems.push(invalid(
                POINTER,
                "endpoint must be https://<host>:<port> with no path, query or userinfo",
            ));
            None
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn doc() -> Value {
        json!({
            "apiVersion": "gateway.example.org/v1alpha1",
            "kind": "ManagedBootstrap",
            "control_plane": { "endpoint": "https://cp.example:8471" },
            "identity": {
                "certificate_file": "/etc/gateway/node.crt",
                "private_key_file": "/etc/gateway/node.key",
                "ca_file": "/etc/gateway/ca.pem"
            },
            "admin": { "socket_path": "/run/gateway/admin.sock" },
            "telemetry": { "metrics_address": "127.0.0.1:9090" }
        })
    }

    fn parse_doc(doc: &Value) -> Result<Bootstrap, Vec<Problem>> {
        parse(
            &serde_json::to_vec(doc).unwrap(),
            PathBuf::from("/etc/gateway/bootstrap.json"),
        )
    }

    fn pointers(doc: &Value) -> Vec<String> {
        let problems = parse_doc(doc).unwrap_err();
        assert!(problems.iter().all(|p| p.code == BOOTSTRAP_INVALID));
        problems.into_iter().map(|p| p.pointer).collect()
    }

    #[test]
    fn a_valid_bootstrap_parses_and_defaults_the_server_name() {
        let bootstrap = parse_doc(&doc()).unwrap();
        assert_eq!(bootstrap.endpoint, "https://cp.example:8471");
        assert_eq!(
            (bootstrap.host.as_str(), bootstrap.port),
            ("cp.example", 8471)
        );
        assert_eq!(bootstrap.server_name, "cp.example");
        assert_eq!(bootstrap.metrics_address, "127.0.0.1:9090".parse().unwrap());
        assert_eq!(
            bootstrap.admin_socket,
            PathBuf::from("/run/gateway/admin.sock")
        );
        assert_eq!(bootstrap.directory(), Path::new("/etc/gateway"));
    }

    #[test]
    fn an_explicit_server_name_and_an_ipv6_endpoint_are_kept() {
        let mut d = doc();
        d["control_plane"] =
            json!({ "endpoint": "https://[::1]:8471", "server_name": "cp.internal" });
        let bootstrap = parse_doc(&d).unwrap();
        assert_eq!(
            (bootstrap.host.as_str(), bootstrap.server_name.as_str()),
            ("::1", "cp.internal")
        );
    }

    #[test]
    fn endpoints_need_https_a_port_and_nothing_else() {
        for bad in [
            "http://cp.example:8471",
            "https://cp.example",
            "https://cp.example:0",
            "https://cp.example:8471/",
            "https://cp.example:8471/v1",
            "https://cp.example:8471?x=1",
            "https://user@cp.example:8471",
            "https://::1:8471",
            "https://:8471",
        ] {
            let mut d = doc();
            d["control_plane"]["endpoint"] = json!(bad);
            assert_eq!(pointers(&d), ["/control_plane/endpoint"], "{bad}");
        }
        let mut long = doc();
        long["control_plane"]["endpoint"] = json!(format!("https://{}.example:1", "a".repeat(250)));
        assert_eq!(pointers(&long), ["/control_plane/endpoint"]);
    }

    #[test]
    fn duplicate_keys_are_refused_at_the_repeated_key() {
        let base = serde_json::to_string(&doc()).unwrap();
        for (text, pointer) in [
            (
                base.replace(
                    r#""ca_file":"/etc/gateway/ca.pem""#,
                    r#""ca_file":"/etc/gateway/ca.pem","ca_file":"/tmp/other.pem""#,
                ),
                "/identity/ca_file",
            ),
            (
                base.replacen('{', r#"{"kind":"ManagedBootstrap","#, 1),
                "/kind",
            ),
        ] {
            assert_ne!(text, base);
            let problems = parse(text.as_bytes(), PathBuf::from("/x")).unwrap_err();
            assert_eq!(problems.len(), 1, "{text}");
            assert_eq!(
                (problems[0].code, problems[0].pointer.as_str()),
                (BOOTSTRAP_INVALID, pointer)
            );
            assert_eq!(problems[0].message, "duplicate key");
        }
    }

    #[test]
    fn unknown_and_missing_fields_have_pointers() {
        let mut d = doc();
        d["extra"] = json!(1);
        d["identity"]["pin"] = json!("x");
        d["admin"].as_object_mut().unwrap().remove("socket_path");
        assert_eq!(
            pointers(&d),
            ["/extra", "/identity/pin", "/admin/socket_path"]
        );
    }

    #[test]
    fn constants_paths_and_addresses_are_checked() {
        let mut d = doc();
        d["apiVersion"] = json!("v2");
        d["kind"] = json!("GatewayConfig");
        d["identity"]["ca_file"] = json!("relative/ca.pem");
        d["telemetry"]["metrics_address"] = json!("localhost:9090");
        assert_eq!(
            pointers(&d),
            [
                "/apiVersion",
                "/kind",
                "/identity/ca_file",
                "/telemetry/metrics_address"
            ]
        );
    }

    #[test]
    fn invalid_json_and_oversize_files_are_invalid_not_unreadable() {
        let problems = parse(b"{ nope", PathBuf::from("/x")).unwrap_err();
        assert_eq!(
            (problems[0].code, problems[0].pointer.as_str()),
            (BOOTSTRAP_INVALID, "")
        );
        let dir = std::env::temp_dir().join(format!("zaaf-bootstrap-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let big = dir.join("big.json");
        std::fs::write(&big, vec![b' '; 64 * 1024 + 1]).unwrap();
        assert!(matches!(load(&big), Err(BootstrapError::Invalid(_))));
        assert!(matches!(
            load(&dir.join("missing.json")),
            Err(BootstrapError::Unreadable(_))
        ));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn messages_never_echo_values() {
        let mut d = doc();
        d["control_plane"]["endpoint"] = json!("http://secret-host:1");
        d["telemetry"]["metrics_address"] = json!("secret-host:9090");
        let problems = parse_doc(&d).unwrap_err();
        assert!(problems.iter().all(|p| !p.message.contains("secret-host")));
    }

    fn schema() -> Value {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../contracts/config/managed-bootstrap-v1alpha1.schema.json"
        );
        serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
    }

    /// The endpoint rule agrees with the schema's pattern on every vector.
    /// gatewayd additionally parses a bracketed host as IPv6, which a
    /// pattern cannot fully express.
    #[test]
    fn the_endpoint_rule_matches_the_schema_pattern() {
        let schema = schema();
        let endpoint = &schema["properties"]["control_plane"]["properties"]["endpoint"];
        assert_eq!(endpoint["maxLength"], json!(255));
        let pattern = regex::Regex::new(endpoint["pattern"].as_str().unwrap()).unwrap();
        let rust = |text: &str| {
            let mut d = doc();
            d["control_plane"]["endpoint"] = json!(text);
            parse_doc(&d).is_ok()
        };
        for good in [
            "https://cp.example:8471",
            "https://CP-1.Example:443",
            "https://10.0.0.1:1",
            "https://cp:65535",
            "https://[::1]:8471",
            "https://[2001:db8::1]:8471",
            "https://[::ffff:10.0.0.1]:8471",
        ] {
            assert!(pattern.is_match(good), "schema refuses {good}");
            assert!(rust(good), "gatewayd refuses {good}");
        }
        for bad in [
            "http://cp.example:8471",
            "HTTPS://cp.example:8471",
            " https://cp.example:8471",
            "https://cp.example",
            "https://cp.example:",
            "https://cp.example:0",
            "https://cp.example:08471",
            "https://cp.example:0008471",
            "https://cp.example:+8471",
            "https://cp.example:-1",
            "https://cp.example:65536",
            "https://cp.example:99999",
            "https://cp.example:84 71",
            "https://cp.example:8471/",
            "https://cp.example:8471/v1",
            "https://cp.example:8471?x=1",
            "https://cp.example:8471#f",
            "https://user@cp.example:8471",
            "https://::1:8471",
            "https://:8471",
            "https://cp example:8471",
            "https://cp\texample:8471",
            "https://cp_example:8471",
            "https://cp.ex\u{e4}mple:8471",
            "https://cp%2eexample:8471",
            "https://[fe80::1%25en0]:8471",
            "https://[cp.example]:8471",
        ] {
            assert!(!pattern.is_match(bad), "schema accepts {bad}");
            assert!(!rust(bad), "gatewayd accepts {bad}");
        }
        for ipv6_only in ["https://[1::2::3]:8471", "https://[:]:8471"] {
            assert!(pattern.is_match(ipv6_only), "{ipv6_only}");
            assert!(!rust(ipv6_only), "{ipv6_only}");
        }
    }

    /// String bounds in the schema are the ones the parser enforces.
    #[test]
    fn the_schema_bounds_match_the_parser() {
        let schema = schema();
        let props = &schema["properties"];
        for key in IDENTITY_KEYS {
            let node = &props["identity"]["properties"][key];
            assert_eq!(node["pattern"], json!("^/"), "{key}");
            assert_eq!(node["maxLength"], json!(4096), "{key}");
            let mut d = doc();
            d["identity"][key] = json!(format!("/{}", "a".repeat(4095)));
            assert!(parse_doc(&d).is_ok(), "{key}");
            d["identity"][key] = json!(format!("/{}", "a".repeat(4096)));
            assert_eq!(pointers(&d), [format!("/identity/{key}")]);
        }
        let server_name = &props["control_plane"]["properties"]["server_name"];
        assert_eq!(
            (&server_name["minLength"], &server_name["maxLength"]),
            (&json!(1), &json!(253))
        );
        for (section, key) in [("admin", "socket_path"), ("telemetry", "metrics_address")] {
            let node = &props[section]["properties"][key];
            assert_eq!(
                (&node["minLength"], &node["maxLength"]),
                (&json!(1), &json!(512)),
                "{key}"
            );
        }
    }

    /// The Rust parser and the committed schema list the same keys.
    #[test]
    fn the_schema_lists_the_same_keys() {
        let schema = schema();
        let keys = |v: &Value| -> Vec<String> {
            let mut k: Vec<String> = v["properties"]
                .as_object()
                .unwrap()
                .keys()
                .cloned()
                .collect();
            k.sort();
            k
        };
        let sorted = |k: &[&str]| -> Vec<String> {
            let mut k: Vec<String> = k.iter().map(|s| s.to_string()).collect();
            k.sort();
            k
        };
        assert_eq!(keys(&schema), sorted(&TOP_KEYS));
        assert_eq!(
            keys(&schema["properties"]["control_plane"]),
            sorted(&CONTROL_PLANE_KEYS)
        );
        assert_eq!(
            keys(&schema["properties"]["identity"]),
            sorted(&IDENTITY_KEYS)
        );
        assert_eq!(keys(&schema["properties"]["admin"]), sorted(&ADMIN_KEYS));
        assert_eq!(
            keys(&schema["properties"]["telemetry"]),
            sorted(&TELEMETRY_KEYS)
        );
        assert_eq!(keys(&schema["properties"]["cache"]), sorted(&CACHE_KEYS));
        assert_eq!(keys(&schema["properties"]["files"]), sorted(&FILES_KEYS));
        assert_eq!(keys(&schema["properties"]["health"]), sorted(&HEALTH_KEYS));
        assert_eq!(schema["required"], json!(REQUIRED_KEYS));
        for section in [
            "",
            "control_plane",
            "identity",
            "admin",
            "telemetry",
            "cache",
            "files",
            "health",
        ] {
            let node = if section.is_empty() {
                &schema
            } else {
                &schema["properties"][section]
            };
            assert_eq!(node["additionalProperties"], json!(false), "{section}");
        }
        assert_eq!(
            schema["properties"]["control_plane"]["required"],
            json!(["endpoint"])
        );
    }

    // ---- C3: cache, allowed roots, readiness endpoint, file modes ----

    #[test]
    fn the_c3_sections_default_when_absent() {
        let bootstrap = parse_doc(&doc()).unwrap();
        assert_eq!(
            bootstrap.cache,
            CacheSettings {
                enabled: true,
                directory: PathBuf::from("/var/lib/gateway/managed"),
                startup_wait: Duration::from_secs(15),
            }
        );
        assert_eq!(
            bootstrap.allowed_roots,
            [AllowedRoot {
                written: PathBuf::from("/etc/gateway"),
                canonical: None
            }]
        );
        assert_eq!(bootstrap.health_address, None);
    }

    #[test]
    fn the_source_defaults_to_the_control_plane_and_names_the_kubernetes_source() {
        assert_eq!(parse_doc(&doc()).unwrap().source, SourceKind::ControlPlane);
        for (text, kind) in [
            ("control-plane", SourceKind::ControlPlane),
            ("kubernetes", SourceKind::Kubernetes),
        ] {
            let mut d = doc();
            d["source"] = json!(text);
            assert_eq!(parse_doc(&d).unwrap().source, kind, "{text}");
        }
        for bad in [json!("Kubernetes"), json!(""), json!(1), json!(null)] {
            let mut d = doc();
            d["source"] = bad;
            assert_eq!(pointers(&d), ["/source"]);
        }
    }

    #[test]
    fn the_c3_sections_parse() {
        let mut d = doc();
        d["cache"] =
            json!({ "enabled": false, "directory": "/srv/cache", "startup_wait_seconds": 0 });
        d["files"] = json!({ "allowed_roots": ["/etc/gateway/tls/", "/srv/./plugins/../lua"] });
        d["health"] = json!({ "address": "0.0.0.0:8081" });
        let bootstrap = parse_doc(&d).unwrap();
        assert!(!bootstrap.cache.enabled);
        assert_eq!(bootstrap.cache.directory, PathBuf::from("/srv/cache"));
        assert_eq!(bootstrap.cache.startup_wait, Duration::ZERO);
        let written: Vec<_> = bootstrap
            .allowed_roots
            .iter()
            .map(|r| r.written.clone())
            .collect();
        assert_eq!(
            written,
            [PathBuf::from("/etc/gateway/tls"), PathBuf::from("/srv/lua")]
        );
        assert_eq!(
            bootstrap.health_address,
            Some("0.0.0.0:8081".parse().unwrap())
        );
    }

    #[test]
    fn the_c3_sections_are_checked_with_pointers() {
        let mut d = doc();
        d["cache"] =
            json!({ "enabled": "yes", "directory": "cache", "startup_wait_seconds": 121, "x": 1 });
        d["files"] = json!({ "allowed_roots": ["/ok", "relative"] });
        d["health"] = json!({ "address": "localhost:8081" });
        assert_eq!(
            pointers(&d),
            [
                "/cache/x",
                "/cache/enabled",
                "/cache/directory",
                "/cache/startup_wait_seconds",
                "/files/allowed_roots/1",
                "/health/address"
            ]
        );
        for bad in [json!([]), json!("/etc"), json!(vec!["/r"; 17])] {
            let mut d = doc();
            d["files"] = json!({ "allowed_roots": bad });
            assert_eq!(pointers(&d), ["/files/allowed_roots"]);
        }
        let mut d = doc();
        d["cache"] = json!({ "startup_wait_seconds": 1.5 });
        d["health"] = json!({});
        assert_eq!(
            pointers(&d),
            ["/cache/startup_wait_seconds", "/health/address"]
        );
    }

    fn write_private(dir: &Path, name: &str, doc: &Value, mode: u32) -> PathBuf {
        let file = dir.join(name);
        std::fs::write(&file, serde_json::to_vec(doc).unwrap()).unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(mode)).unwrap();
        file
    }

    #[test]
    fn load_checks_the_file_mode_and_each_root_on_disk() {
        let dir = std::env::temp_dir().join(format!("zaaf-bootstrap-c3-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("tls")).unwrap();
        let canonical_dir = std::fs::canonicalize(&dir).unwrap();

        let plain = write_private(&dir, "plain.json", &doc(), 0o644);
        let bootstrap = load(&plain).unwrap();
        assert_eq!(bootstrap.allowed_roots.len(), 1);
        assert_eq!(bootstrap.allowed_roots[0].written, dir);
        assert_eq!(
            bootstrap.allowed_roots[0].canonical,
            Some(canonical_dir.clone())
        );

        for mode in [0o664, 0o646] {
            let writable = write_private(&dir, "writable.json", &doc(), mode);
            let Err(BootstrapError::Invalid(problems)) = load(&writable) else {
                panic!("mode {mode:o} must be refused")
            };
            assert_eq!(problems[0].pointer, "", "{mode:o}");
        }

        let mut d = doc();
        d["files"] = json!({ "allowed_roots": [dir.join("tls"), dir.join("missing"), dir.join("plain.json")] });
        let rooted = write_private(&dir, "rooted.json", &d, 0o600);
        let Err(BootstrapError::Invalid(problems)) = load(&rooted) else {
            panic!("missing roots must be refused")
        };
        let pointers: Vec<_> = problems.iter().map(|p| p.pointer.as_str()).collect();
        assert_eq!(
            pointers,
            ["/files/allowed_roots/1", "/files/allowed_roots/2"]
        );

        d["files"] = json!({ "allowed_roots": [dir.join("tls")] });
        let rooted = write_private(&dir, "rooted.json", &d, 0o600);
        let bootstrap = load(&rooted).unwrap();
        assert_eq!(
            bootstrap.allowed_roots,
            [AllowedRoot {
                written: dir.join("tls"),
                canonical: Some(canonical_dir.join("tls")),
            }]
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}
