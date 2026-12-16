//! Python plugins (C4): the compiled form of `spec.plugin_servers[]` and of
//! the Python `spec.plugins[]` entries, with every default resolved.
//!
//! The runtime client (C4b) keys one connection on a `CompiledPluginServer`
//! (two equal values describe the same server, so a reload may carry the
//! connection, queue and circuit over) and reads a binding's per-route
//! choices from a `CompiledPythonPlugin`.

use std::collections::HashSet;

use crate::error::{Problem, codes};
use crate::model::{FailureMode, PluginServer, PythonPlugin};
use crate::protected::is_protected_request_header;

/// `plugin_servers[].max_in_flight` when absent.
pub const DEFAULT_MAX_IN_FLIGHT: u32 = 64;
/// `plugin_servers[].queue_capacity` when absent.
pub const DEFAULT_QUEUE_CAPACITY: u32 = 128;
/// `plugin_servers[].queue_timeout_ms` when absent (the Lua executor's).
pub const DEFAULT_QUEUE_TIMEOUT_MS: u32 = 5;
/// `plugin_servers[].max_request_bytes` when absent.
pub const DEFAULT_MAX_REQUEST_BYTES: u32 = 32_768;
/// `plugin_servers[].max_response_bytes` when absent.
pub const DEFAULT_MAX_RESPONSE_BYTES: u32 = 16_384;
/// `plugin_servers[].connect_timeout_ms` when absent.
pub const DEFAULT_CONNECT_TIMEOUT_MS: u32 = 200;
/// `plugin_servers[].circuit.failure_threshold` when absent.
pub const DEFAULT_CIRCUIT_FAILURE_THRESHOLD: u32 = 5;
/// `plugin_servers[].circuit.open_ms` when absent.
pub const DEFAULT_CIRCUIT_OPEN_MS: u32 = 10_000;
/// `plugins[].deadline_ms` when absent.
pub const DEFAULT_DEADLINE_MS: u32 = 20;

/// The longest effective path the gateway sends to a plugin.
pub const MAX_PLUGIN_PATH_BYTES: usize = 4096;
/// The header value size that spec C4 section 6.3 budgets for each input
/// header when it sizes the worst-case request (32 headers at 4096-byte values
/// plus the 8 KiB config). It is an assumption of that worst case, not a cap
/// the gateway enforces on client header values: `gateway_lua::input` does not
/// cap them (the 4096 in `gateway_lua::output` limits mutation output only).
pub const MAX_PLUGIN_HEADER_VALUE_BYTES: usize = 4096;

/// Request headers that carry credentials. A plugin never receives them.
pub const CREDENTIAL_HEADERS: [&str; 3] = ["authorization", "proxy-authorization", "cookie"];

/// A `plugin_servers[]` entry with its defaults. Equal values describe the
/// same server; `id` is part of the value.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledPluginServer {
    pub id: String,
    pub socket_path: String,
    pub max_in_flight: u32,
    pub queue_capacity: u32,
    pub queue_timeout_ms: u32,
    pub max_request_bytes: u32,
    pub max_response_bytes: u32,
    pub connect_timeout_ms: u32,
    pub circuit_failure_threshold: u32,
    pub circuit_open_ms: u32,
    /// `None`: the socket file's owner.
    pub peer_uid: Option<u32>,
}

/// A Python `plugins[]` entry with its defaults.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledPythonPlugin {
    pub id: String,
    /// The `plugin_servers[]` id, and its index in `CompiledConfig::plugin_servers`.
    pub server: String,
    pub server_index: usize,
    /// The plugin's name inside the server.
    pub plugin: String,
    /// `config` as compact JSON, at most 8 KiB: what `plugin_config_json`
    /// carries on every call.
    pub config_json: Vec<u8>,
    /// Lowercase, in the order written; never a credential header.
    pub input_headers: Vec<String>,
    /// Lowercase, in the order written; never a protected header.
    pub owned_headers: Vec<String>,
    pub deadline_ms: u32,
    pub failure_mode: FailureMode,
    pub allow_reject: bool,
}

impl CompiledPythonPlugin {
    /// The most bytes a call of this binding can carry, counting the path at
    /// its cap, the configuration, and each input header's name and a value
    /// at its cap. Protobuf framing is not counted, so it is a floor of the
    /// worst case: a server whose `max_request_bytes` is below it can refuse
    /// a request that a client built from legal headers.
    pub fn worst_case_request_bytes(&self) -> usize {
        MAX_PLUGIN_PATH_BYTES
            + self.config_json.len()
            + self
                .input_headers
                .iter()
                .map(|name| name.len() + MAX_PLUGIN_HEADER_VALUE_BYTES)
                .sum::<usize>()
    }
}

/// `config` as compact JSON (what the gateway sends on every call).
pub(crate) fn config_json(config: &serde_json::Map<String, serde_json::Value>) -> Vec<u8> {
    serde_json::to_vec(config).unwrap_or_default()
}

/// Resolves a server's defaults. Ranges were checked by `parse_config`, so
/// the narrowing casts cannot truncate.
pub(crate) fn compile_server(server: &PluginServer) -> CompiledPluginServer {
    let circuit = server.circuit.as_ref();
    CompiledPluginServer {
        id: server.id.clone(),
        socket_path: server.socket_path.clone(),
        max_in_flight: server
            .max_in_flight
            .map_or(DEFAULT_MAX_IN_FLIGHT, |v| v as u32),
        queue_capacity: server
            .queue_capacity
            .map_or(DEFAULT_QUEUE_CAPACITY, |v| v as u32),
        queue_timeout_ms: server
            .queue_timeout_ms
            .map_or(DEFAULT_QUEUE_TIMEOUT_MS, |v| v as u32),
        max_request_bytes: server
            .max_request_bytes
            .map_or(DEFAULT_MAX_REQUEST_BYTES, |v| v as u32),
        max_response_bytes: server
            .max_response_bytes
            .map_or(DEFAULT_MAX_RESPONSE_BYTES, |v| v as u32),
        connect_timeout_ms: server
            .connect_timeout_ms
            .map_or(DEFAULT_CONNECT_TIMEOUT_MS, |v| v as u32),
        circuit_failure_threshold: circuit
            .and_then(|c| c.failure_threshold)
            .map_or(DEFAULT_CIRCUIT_FAILURE_THRESHOLD, |v| v as u32),
        circuit_open_ms: circuit
            .and_then(|c| c.open_ms)
            .map_or(DEFAULT_CIRCUIT_OPEN_MS, |v| v as u32),
        peer_uid: server.peer_uid.map(|v| v as u32),
    }
}

/// Resolves a binding's defaults and checks the rules that need more than the
/// entry itself: credential and protected headers, and the fail-open
/// conditions. The caller resolves `server_index` (and reports
/// `UNKNOWN_REFERENCE` when the server does not exist).
pub(crate) fn compile_python_plugin(
    plugin: &PythonPlugin,
    server_index: usize,
    pointer: &str,
    problems: &mut Vec<Problem>,
) -> CompiledPythonPlugin {
    for (j, name) in plugin.input_headers.iter().enumerate() {
        if CREDENTIAL_HEADERS.contains(&name.as_str()) {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{pointer}/input_headers/{j}"),
                "credentials are never sent to a plugin",
            ));
        }
    }
    for (j, name) in plugin.owned_headers.iter().enumerate() {
        if is_protected_request_header(name) {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{pointer}/owned_headers/{j}"),
                "is managed by the gateway and cannot be set by a plugin",
            ));
        }
    }
    let failure_mode = plugin.failure_mode.unwrap_or(FailureMode::Closed);
    let allow_reject = plugin.allow_reject.unwrap_or(false);
    if failure_mode == FailureMode::Open && allow_reject {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{pointer}/failure_mode"),
            "a plugin that may reject cannot be fail-open; set allow_reject to false",
        ));
    }
    CompiledPythonPlugin {
        id: plugin.id.clone(),
        server: plugin.server.clone(),
        server_index,
        plugin: plugin.plugin.clone(),
        config_json: config_json(&plugin.config),
        input_headers: plugin.input_headers.clone(),
        owned_headers: plugin.owned_headers.clone(),
        deadline_ms: plugin.deadline_ms.map_or(DEFAULT_DEADLINE_MS, |v| v as u32),
        failure_mode,
        allow_reject,
    }
}

/// `CONFLICTING_PLUGINS` for one route: two Python entries bound to it that
/// own the same header. `bound` lists the route's Python entries in
/// `plugin_ids` order as `(index in spec.plugins, entry)`. The problem points
/// at the owned header of the later entry; `reported` keeps a pointer that
/// several routes reach from being reported twice.
pub(crate) fn check_owned_conflicts(
    bound: &[(usize, &PythonPlugin)],
    reported: &mut HashSet<String>,
    problems: &mut Vec<Problem>,
) {
    for (n, (index, plugin)) in bound.iter().enumerate() {
        for (m, name) in plugin.owned_headers.iter().enumerate() {
            let taken = bound[..n]
                .iter()
                .any(|(_, earlier)| earlier.owned_headers.contains(name));
            let pointer = format!("/spec/plugins/{index}/owned_headers/{m}");
            if taken && reported.insert(pointer.clone()) {
                problems.push(Problem::new(
                    codes::CONFLICTING_PLUGINS,
                    pointer,
                    "another plugin bound to the same route already owns this header",
                ));
            }
        }
    }
}
