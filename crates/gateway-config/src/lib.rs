//! Native configuration for ZAAF Gracia: strict parsing, semantic
//! compilation and pure route selection. No network, filesystem or proxy
//! dependencies live in this crate.

mod api_key;
mod authorization;
mod cidr;
mod client_auth;
mod compile;
mod cors;
mod duplicate;
mod error;
mod filters;
mod model;
mod parse;
mod path;
mod protected;
mod python_plugin;
mod request;
mod response_cache;
mod route;
mod secret;
mod structure;

pub use api_key::{key_header_problem, normalised as normalised_header};
pub use authorization::{consumer_ok, is_consumer_id, is_slug};
pub use cidr::{Cidr, CidrSet};
pub use client_auth::{
    CaSource, CaSourceOwned, CertMapping, CertRevocation, ClientAuth, ClientAuthMode,
    ClientCertIdentity, ClientCertPolicy, CompiledClientAuth, DEFAULT_MAX_CHAIN_DEPTH,
    MAX_CERT_ENTRIES, is_san_dns_name, is_san_uri,
};
pub use compile::{
    CompileContext, CompiledActiveHealth, CompiledBackend, CompiledBackendRef, CompiledBackendTls,
    CompiledClientIp, CompiledConfig, CompiledEndpoint, CompiledHealth, CompiledIpAccess,
    CompiledListener, CompiledMatch, CompiledPassiveHealth, CompiledRoute, ConfigSource, JwksUrl,
    PathRule, compile_config, parse_jwks_url,
};
pub use cors::{
    AllowedOrigins, CompiledCors, Preflight, PreflightDecision, PreflightDenial, normalise_origin,
    request_header_names, select_preflight, single_origin,
};
pub use duplicate::find_duplicate_key;
pub use error::{ConfigError, Problem, codes};
pub use filters::{
    CompiledFilters, CompiledPathRewrite, CompiledRewrite, Effective, MAX_MODIFIER_BYTES,
    Operations,
};
pub use model::*;
pub use parse::{parse_config, parse_config_in};
pub use path::has_dot_segment;
pub use protected::{
    PROTECTED_REQUEST_HEADERS, PROTECTED_RESPONSE_HEADERS, is_protected_request_header,
    is_protected_response_header, is_reserved_identity_header,
};
pub use python_plugin::{
    CREDENTIAL_HEADERS, CompiledPluginServer, CompiledPythonPlugin,
    DEFAULT_CIRCUIT_FAILURE_THRESHOLD, DEFAULT_CIRCUIT_OPEN_MS, DEFAULT_CONNECT_TIMEOUT_MS,
    DEFAULT_DEADLINE_MS, DEFAULT_MAX_IN_FLIGHT, DEFAULT_MAX_REQUEST_BYTES,
    DEFAULT_MAX_RESPONSE_BYTES, DEFAULT_QUEUE_CAPACITY, DEFAULT_QUEUE_TIMEOUT_MS,
    MAX_PLUGIN_HEADER_VALUE_BYTES, MAX_PLUGIN_PATH_BYTES,
};
pub use request::{RequestMeta, RequestMetaError};
pub use response_cache::{
    CompiledCache, CompiledCacheStore, DEFAULT_FILL_TIMEOUT_MS, DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_ENTRIES, DEFAULT_MAX_FILL_BYTES, DEFAULT_MAX_HEAD_BYTES, DEFAULT_MAX_TOTAL_BYTES,
    DEFAULT_MAX_TTL_SECONDS, ENTRY_OVERHEAD_BYTES, is_decided_by_cache,
};
pub use route::{select_route, select_route_match};
pub use secret::{
    DuplicateSecret, MAX_SECRET_BYTES, MAX_SECRET_TOTAL_BYTES, MAX_SECRETS, SECRET_MISSING,
    SECRET_REUSED, SECRET_UNREFERENCED, Secret, SecretBundle, SecretEntry, check_refs,
    is_secret_id, wipe,
};
