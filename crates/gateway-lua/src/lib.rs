//! Bounded Lua 5.4 header plugins (SDK `gateway.lua/v1`).
//!
//! Plugins are trusted administrator code, but every invocation still runs
//! on a dedicated thread pool with a bounded queue, a fresh environment, an
//! instruction budget, a deadline and a memory limit, and its output is a
//! validated list of request-header mutations. No Pingora types appear here.

mod input;
mod output;

pub use input::{CREDENTIAL_HEADERS, PluginInput};
pub use output::{
    HeaderMutation, MAX_MUTATION_BYTES, MAX_MUTATIONS, MAX_NAME_BYTES, MAX_VALUE_BYTES,
    MAX_VALUES_PER_MUTATION, MutationOp, OutputError, RawMutation, is_protected, validate,
};
