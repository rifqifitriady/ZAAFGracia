//! The per-configuration caps: 200 schemas, 1 MiB of schemas, 128 patterns (spec 5.3).

use gateway_schema::{Stats, Total, check_totals, limits};

fn stats(bytes: usize, patterns: usize) -> Stats {
    Stats {
        serialized_bytes: bytes,
        patterns,
        ..Stats::default()
    }
}

#[test]
fn an_empty_configuration_passes() {
    assert_eq!(check_totals(Vec::new()), Ok(()));
}

#[test]
fn the_schema_count_is_capped_at_200() {
    let ok = vec![stats(10, 0); limits::MAX_SCHEMAS];
    assert_eq!(check_totals(ok), Ok(()));
    let over = vec![stats(10, 0); limits::MAX_SCHEMAS + 1];
    assert_eq!(check_totals(over), Err(Total::Schemas));
}

#[test]
fn the_serialized_size_of_all_schemas_is_capped_at_1_mib() {
    let half = limits::MAX_ALL_SCHEMAS_BYTES / 2;
    assert_eq!(check_totals([stats(half, 0), stats(half, 0)]), Ok(()));
    assert_eq!(
        check_totals([stats(half, 0), stats(half + 1, 0)]),
        Err(Total::SchemaBytes)
    );
    // one schema alone cannot be over the sum either
    assert_eq!(
        check_totals([stats(limits::MAX_ALL_SCHEMAS_BYTES + 1, 0)]),
        Err(Total::SchemaBytes)
    );
}

#[test]
fn the_pattern_count_is_capped_at_128_per_configuration() {
    let sixteen = limits::MAX_PATTERNS_PER_SCHEMA;
    let eight = limits::MAX_PATTERNS_PER_CONFIG / sixteen;
    assert_eq!(check_totals(vec![stats(10, sixteen); eight]), Ok(()));
    let mut over = vec![stats(10, sixteen); eight];
    over.push(stats(10, 1));
    assert_eq!(check_totals(over), Err(Total::Patterns));
}

#[test]
fn the_first_cap_passed_is_the_one_reported_and_sums_do_not_overflow() {
    assert_eq!(
        check_totals([stats(usize::MAX, usize::MAX), stats(usize::MAX, usize::MAX)]),
        Err(Total::SchemaBytes)
    );
    assert_eq!(
        check_totals([stats(1, usize::MAX), stats(1, usize::MAX)]),
        Err(Total::Patterns)
    );
}

#[test]
fn the_labels_are_stable() {
    assert_eq!(Total::Schemas.as_str(), "schemas");
    assert_eq!(Total::SchemaBytes.as_str(), "schemas_bytes");
    assert_eq!(Total::Patterns.as_str(), "patterns_total");
}
