//! Native configuration for ZAAF Gracia: strict parsing, semantic
//! compilation and pure route selection. No network, filesystem or proxy
//! dependencies live in this crate.

mod compile;
mod duplicate;
mod error;
mod model;
mod parse;
mod structure;

pub use compile::{
    CompileContext, CompiledBackend, CompiledBackendRef, CompiledConfig, CompiledEndpoint,
    CompiledListener, CompiledMatch, CompiledRoute, PathRule, compile_config,
};
pub use error::{ConfigError, Problem, codes};
pub use model::*;
pub use parse::parse_config;
