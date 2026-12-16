//! Native configuration for ZAAF Gracia: strict parsing, semantic
//! compilation and pure route selection. No network, filesystem or proxy
//! dependencies live in this crate.

mod cidr;
mod compile;
mod cors;
mod duplicate;
mod error;
mod model;
mod parse;
mod protected;
mod python_plugin;
mod request;
mod route;
mod structure;

pub use cidr::{Cidr, CidrSet};
pub use compile::{
    CompileContext, CompiledActiveHealth, CompiledBackend, CompiledBackendRef, CompiledBackendTls,
    CompiledClientIp, CompiledConfig, CompiledEndpoint, CompiledHealth, CompiledIpAccess,
    CompiledListener, CompiledMatch, CompiledPassiveHealth, CompiledRoute, JwksUrl, PathRule,
    compile_config, parse_jwks_url,
};
pub use cors::{
    AllowedOrigins, CompiledCors, Preflight, PreflightDecision, PreflightDenial, normalise_origin,
    request_header_names, select_preflight, single_origin,
};
pub use duplicate::find_duplicate_key;
pub use error::{ConfigError, Problem, codes};
pub use model::*;
pub use parse::parse_config;
pub use protected::{PROTECTED_REQUEST_HEADERS, is_protected_request_header};
pub use python_plugin::{
    CREDENTIAL_HEADERS, CompiledPluginServer, CompiledPythonPlugin,
    DEFAULT_CIRCUIT_FAILURE_THRESHOLD, DEFAULT_CIRCUIT_OPEN_MS, DEFAULT_CONNECT_TIMEOUT_MS,
    DEFAULT_DEADLINE_MS, DEFAULT_MAX_IN_FLIGHT, DEFAULT_MAX_REQUEST_BYTES,
    DEFAULT_MAX_RESPONSE_BYTES, DEFAULT_QUEUE_CAPACITY, DEFAULT_QUEUE_TIMEOUT_MS,
    MAX_PLUGIN_HEADER_VALUE_BYTES, MAX_PLUGIN_PATH_BYTES,
};
pub use request::{RequestMeta, RequestMetaError};
pub use route::select_route;
