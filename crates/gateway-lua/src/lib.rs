//! Bounded Lua 5.4 header plugins (SDK `gateway.lua/v1`).
//!
//! Plugins are trusted administrator code, but every invocation still runs
//! on a dedicated thread pool with a bounded queue, a fresh environment, an
//! instruction budget, a deadline and a memory limit, and its output is a
//! validated list of request-header mutations. No Pingora types appear here.

mod bundle;
mod input;
mod manifest;
mod output;
// Used by the executor (next task); only the pool's own tests use it now.
#[cfg_attr(not(test), allow(dead_code))]
mod pool;
mod sandbox;
mod schema;

pub use bundle::{
    Bundle, BundleError, BundleErrorKind, MAX_CONFIG_BYTES, MAX_MANIFEST_BYTES, MAX_SCRIPT_BYTES,
    check_config, load_bundle, resolve_root,
};
pub use input::{CREDENTIAL_HEADERS, PluginInput};
pub use manifest::{
    Limits, MAX_EXECUTION_MS, MAX_INSTRUCTIONS, MAX_MEMORY_BYTES, MIN_MEMORY_BYTES, Manifest,
};
pub use output::{
    HeaderMutation, MAX_MUTATION_BYTES, MAX_MUTATIONS, MAX_NAME_BYTES, MAX_VALUE_BYTES,
    MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation, is_protected, validate,
};
