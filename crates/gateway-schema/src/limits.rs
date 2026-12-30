//! Every number that bounds the subset, its compiler and its validator.
//!
//! The values are copied from section 5.3 of the E5 design. `tests/constants.rs` repeats them as
//! literals. Enforcement code refers to them by path (`limits::MAX_X`, never through a `use` of the
//! single name) so that `scripts/check-schema-limits.sh` can remove one limit at a time and prove
//! that a test fails.

use std::time::Duration;

/// Serialized size of one schema (compact JSON, all of it, annotations included).
pub const MAX_SCHEMA_BYTES: usize = 32 * 1024;
/// Serialized size of all `spec.schemas` in one configuration. Summed by the configuration
/// compiler (E5b1); the constant lives here so there is one list of numbers.
pub const MAX_ALL_SCHEMAS_BYTES: usize = 1024 * 1024;
/// Number of schemas in one configuration. Counted by the configuration compiler (E5b1).
pub const MAX_SCHEMAS: usize = 200;
/// `$ref` occurrences in one schema.
pub const MAX_REFS: usize = 100;
/// Longest chain of `$ref` hops on one expansion path.
pub const MAX_REF_CHAIN: usize = 16;
/// Schema nodes after every `$ref` is expanded, counted from the root.
pub const MAX_EXPANDED_NODES: usize = 1_000;
/// Nesting depth of schemas (the root is level 1). Checked on the source tree and on the
/// expanded tree.
pub const MAX_SCHEMA_DEPTH: usize = 16;
/// Values in one `enum`.
pub const MAX_ENUM_VALUES: usize = 64;
/// Branches of one `allOf`, `anyOf` or `oneOf`.
pub const MAX_BRANCHES: usize = 16;
/// Entries of one `properties` object.
pub const MAX_PROPERTIES: usize = 256;
/// Entries of one `required` array.
pub const MAX_REQUIRED: usize = 128;

/// Bytes of one `pattern`.
pub const MAX_PATTERN_BYTES: usize = 128;
/// `pattern` keywords in one schema.
pub const MAX_PATTERNS_PER_SCHEMA: usize = 16;
/// `pattern` keywords in one configuration. Summed by the configuration compiler (E5b1).
pub const MAX_PATTERNS_PER_CONFIG: usize = 128;
/// `regex` crate `size_limit` of one compiled pattern.
pub const REGEX_SIZE_LIMIT: usize = 256 * 1024;
/// `regex` crate `dfa_size_limit` of one compiled pattern.
pub const REGEX_DFA_SIZE_LIMIT: usize = 256 * 1024;
/// A string longer than this (in bytes) under a `pattern` is a violation of `pattern`.
pub const MAX_PATTERN_INPUT_BYTES: usize = 8_192;

/// Guard, not a spec number: JSON nesting depth of a schema document, checked before any
/// recursive walk. A schema nested 16 levels deep needs at most 35 levels of JSON.
pub const MAX_SOURCE_JSON_DEPTH: usize = 64;
/// Guard, not a spec number: problems kept per compile; more are counted in `truncated`.
pub const MAX_PROBLEMS: usize = 32;
/// Bytes of a pointer in a violation (section 8.5). Whole segments only, so the result is
/// always a valid pointer to an ancestor.
pub const MAX_POINTER_BYTES: usize = 256;
/// Bytes of a document-derived string in a problem or note (section 7).
pub const MAX_TEXT_BYTES: usize = 128;

/// Default instance depth (`spec.limits.validation.max_depth`).
pub const DEFAULT_MAX_DEPTH: usize = 32;
/// Default steps per request (`spec.limits.validation.max_steps`).
pub const DEFAULT_MAX_STEPS: u64 = 100_000;
/// Default validation compute time (`spec.limits.validation.timeout_ms`).
pub const DEFAULT_TIMEOUT: Duration = Duration::from_millis(50);

/// The runtime budget of one validation. The ranges of the configuration fields are checked by
/// the configuration compiler; this type accepts any value and enforces it exactly.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ValidateLimits {
    /// Deepest instance value allowed. A scalar at the root is level 0, a container at the root
    /// is level 1, so the level of a value equals the bracket nesting of the text that holds it.
    pub max_depth: usize,
    /// Steps one validation may use (see `Validation::steps`).
    pub max_steps: u64,
    /// Wall-clock compute time, read from `Instant` every 32 steps and on the first step.
    pub timeout: Duration,
}

impl Default for ValidateLimits {
    fn default() -> Self {
        Self {
            max_depth: DEFAULT_MAX_DEPTH,
            max_steps: DEFAULT_MAX_STEPS,
            timeout: DEFAULT_TIMEOUT,
        }
    }
}

/// An estimate, in bytes, of the regex memory of one configuration that the two configured
/// limits bound, when every pattern is at the size limit: per pattern, a forward and a reverse
/// program of at most `REGEX_SIZE_LIMIT` each, and per thread that matches, a forward and a
/// reverse lazy DFA cache of at most `REGEX_DFA_SIZE_LIMIT` each. It comes from the engine's
/// documented limits, not from a measurement.
///
/// It is not a bound of everything the engine can hold. It leaves out the parts these limits do
/// not cover: the one-pass DFA built for anchored patterns (its own limit, 1 MiB by default,
/// cannot be set through `regex::RegexBuilder`), the bounded backtracker's visited set (256 KiB
/// by default per cache, so per thread), the PikeVM cache (which grows with the program), and
/// the literal prefilters. Real patterns are far smaller (the usual e-mail pattern needs under
/// 1 KiB), and two snapshots overlap while a reload is applied, so a caller that wants a figure
/// for the process doubles the program part.
pub const fn regex_memory_estimate(patterns: usize, threads: usize) -> usize {
    let per_thread = REGEX_DFA_SIZE_LIMIT
        .saturating_mul(2)
        .saturating_mul(threads);
    patterns.saturating_mul((REGEX_SIZE_LIMIT * 2).saturating_add(per_thread))
}
