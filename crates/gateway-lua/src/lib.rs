//! Bounded Lua 5.4 header plugins (SDK `gateway.lua/v1`).
//!
//! Plugins are trusted administrator code, but every invocation still runs
//! on a dedicated thread pool with a bounded queue, a fresh environment, an
//! instruction budget, a deadline and a memory limit, and its output is a
//! validated list of request-header mutations. No Pingora types appear here.

mod bundle;
mod executor;
mod input;
mod manifest;
mod natives;
mod output;
mod pool;
mod sandbox;
mod schema;

pub use bundle::{
    Bundle, BundleError, BundleErrorKind, MAX_CONFIG_BYTES, MAX_MANIFEST_BYTES, MAX_SCRIPT_BYTES,
    check_config, load_bundle, resolve_root,
};
pub use executor::{ExecutorConfig, LuaExecutor, PluginCall, PluginFailure};
pub use input::{CREDENTIAL_HEADERS, PluginInput};
pub use manifest::{
    Limits, MAX_EXECUTION_MS, MAX_INSTRUCTIONS, MAX_MEMORY_BYTES, MIN_MEMORY_BYTES, Manifest,
};
pub use output::{
    HeaderMutation, MAX_MUTATION_BYTES, MAX_MUTATIONS, MAX_NAME_BYTES, MAX_VALUE_BYTES,
    MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation, is_protected, validate,
};
pub use pool::{DetachReporter, set_detach_reporter};
/// The JSON Schema subset checker and validator, shared with the Python
/// plugin handshake (a plugin's `config_schema_json` is the same subset).
pub use schema::{check_schema as check_config_schema, validate as validate_config_schema};
