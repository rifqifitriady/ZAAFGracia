//! The limits of the pinned subset, written out as literals.
//!
//! `src/limits.rs` holds the values; this file repeats them as numbers copied from section 5.3
//! of the E5 design, so a changed constant fails here and not silently in production.

use gateway_schema::limits;

#[test]
fn compiler_limits_are_the_pinned_numbers() {
    assert_eq!(limits::MAX_SCHEMA_BYTES, 32 * 1024);
    assert_eq!(limits::MAX_ALL_SCHEMAS_BYTES, 1024 * 1024);
    assert_eq!(limits::MAX_SCHEMAS, 200);
    assert_eq!(limits::MAX_REFS, 100);
    assert_eq!(limits::MAX_REF_CHAIN, 16);
    assert_eq!(limits::MAX_EXPANDED_NODES, 1_000);
    assert_eq!(limits::MAX_SCHEMA_DEPTH, 16);
    assert_eq!(limits::MAX_ENUM_VALUES, 64);
    assert_eq!(limits::MAX_BRANCHES, 16);
    assert_eq!(limits::MAX_PROPERTIES, 256);
    assert_eq!(limits::MAX_REQUIRED, 128);
}

#[test]
fn pattern_limits_are_the_pinned_numbers() {
    assert_eq!(limits::MAX_PATTERN_BYTES, 128);
    assert_eq!(limits::MAX_PATTERNS_PER_SCHEMA, 16);
    assert_eq!(limits::MAX_PATTERNS_PER_CONFIG, 128);
    assert_eq!(limits::REGEX_SIZE_LIMIT, 256 * 1024);
    assert_eq!(limits::REGEX_DFA_SIZE_LIMIT, 256 * 1024);
    assert_eq!(limits::MAX_PATTERN_INPUT_BYTES, 8_192);
}

#[test]
fn runtime_defaults_are_the_pinned_numbers() {
    let defaults = limits::ValidateLimits::default();
    assert_eq!(defaults.max_depth, 32);
    assert_eq!(defaults.max_steps, 100_000);
    assert_eq!(defaults.timeout, std::time::Duration::from_millis(50));
}

#[test]
fn report_limits_are_the_pinned_numbers() {
    assert_eq!(limits::MAX_POINTER_BYTES, 256);
    assert_eq!(limits::MAX_TEXT_BYTES, 128);
}
