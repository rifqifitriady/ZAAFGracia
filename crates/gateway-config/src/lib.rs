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
pub use request::{RequestMeta, RequestMetaError};
pub use route::select_route;
