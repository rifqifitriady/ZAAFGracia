//! The reference JSON Schema library (`jsonschema`, with HTTP and file resolving switched off)
//! must agree with `gateway-schema` on whether an instance is valid, for every schema that is
//! inside the subset. It must also agree with the expected verdict written in the corpus.
//!
//! Three sources of cases: the conformance corpus of `gateway-schema`, the public JSON Schema
//! Test Suite copies and a seeded generator. They are read from the gateway crate's `tests`
//! folder; nothing is copied.
//!
//! A disagreement fails the test unless it is named in `EXCEPTIONS` below, with the side that
//! follows the specification and the reason. The list exists for `pattern`: the reference
//! library translates ECMA 262 regular expressions for its own engine, `gateway-schema` follows
//! ECMA 262 with the `u` flag (an allow-listed syntax, ASCII `\d` `\w` `\b`, the ECMA line
//! terminators and white space), so a difference can be the library's. Each entry says which
//! side Node (`new RegExp(pattern, "u")`) agrees with. An exception that no longer applies
//! fails the test, so the list cannot go stale. Nothing here weakens `gateway-schema` to match
//! the library.

#[path = "../../../crates/gateway-schema/tests/corpus_support/mod.rs"]
mod corpus_support;
#[path = "../../../crates/gateway-schema/tests/generator/mod.rs"]
mod generator;

use std::collections::BTreeMap;

use corpus_support::{Expect, MIN_CASES, load_groups, load_suite};
use gateway_schema::{Compiled, SchemaCode, ValidateLimits, Verdict, compile};
use generator::{Rng, document, instance};
use serde_json::Value;

/// Which side agrees with ECMA 262 (checked with `new RegExp(pattern, "u")` in Node). Both
/// variants are kept although the list below is empty today.
#[allow(dead_code)]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Follows {
    /// `gateway-schema` follows ECMA 262, the reference library deviates.
    Ours,
    /// The reference library follows ECMA 262, `gateway-schema` deviates (a finding).
    Reference,
}

/// A named, justified difference between the two sides. `id` is `source: file / group / case`
/// for the corpus and the suite, `seed N` for a generated schema (all its instances).
struct Exception {
    id: &'static str,
    follows: Follows,
    reason: &'static str,
}

/// Every accepted difference. Empty when the two sides agree on everything they are given.
const EXCEPTIONS: &[Exception] = &[];

/// The generator makes a few schemas that pass a size cap (a node cap, for example); `compile`
/// refuses those with `LimitExceeded` and they are skipped, not compared. The generator is
/// deterministic, so these are exactly the seeds that do it: a change to the generator or to a
/// cap moves this list on purpose, and a seed that starts or stops being refused fails the test.
const OVER_A_CAP: &[u64] = &[111, 2525];

/// Schemas with a `pattern` among the generated ones: a generator that never made one would
/// leave the regular-expression translation of the two sides uncompared.
const MIN_GENERATED_WITH_PATTERN: usize = 100;

fn oracle(schema: &Value) -> Result<jsonschema::Validator, String> {
    jsonschema::draft202012::options()
        .should_validate_formats(false)
        .build(schema)
        .map_err(|e| e.to_string())
}

fn ours(compiled: &Compiled, instance: &Value) -> bool {
    match compiled
        .schema
        .validate(instance, &ValidateLimits::default())
        .verdict
    {
        Verdict::Valid => true,
        Verdict::Violation(_) => false,
        other => panic!("{other:?} on {instance}"),
    }
}

/// Counts how often each exception was used, so that a stale one can be reported.
#[derive(Default)]
struct Used(BTreeMap<&'static str, usize>);

impl Used {
    fn find(id: &str) -> Option<&'static Exception> {
        EXCEPTIONS.iter().find(|e| e.id == id)
    }

    fn take(&mut self, id: &str) -> bool {
        match Self::find(id) {
            Some(e) => {
                *self.0.entry(e.id).or_default() += 1;
                true
            }
            None => false,
        }
    }

    /// Fails for every entry of `EXCEPTIONS` that begins with `prefix` and never applied.
    fn assert_all_used(&self, prefix: &str) {
        for e in EXCEPTIONS.iter().filter(|e| e.id.starts_with(prefix)) {
            assert!(
                self.0.contains_key(e.id),
                "exception `{}` ({:?}: {}) no longer applies; remove it",
                e.id,
                e.follows,
                e.reason
            );
        }
    }
}

#[test]
fn the_reference_library_agrees_on_our_own_corpus() {
    let mut cases = 0;
    let mut agreed = 0;
    let mut excepted = 0;
    let mut used = Used::default();
    let mut failures = Vec::new();
    for group in load_groups("cases") {
        let compiled = compile(&group.schema).unwrap();
        let reference = oracle(&group.schema);
        for case in &group.tests {
            cases += 1;
            let id = format!(
                "corpus: {} / {} / {}",
                group.file, group.description, case.description
            );
            let expected_valid = case.expect == Expect::Valid;
            // our side is held to the corpus without exception
            assert_eq!(ours(&compiled, &case.instance), expected_valid, "{id}");
            let reference_valid = match &reference {
                Ok(validator) => validator.is_valid(&case.instance),
                Err(e) if used.take(&id) => {
                    eprintln!("{id}: the reference library rejects the schema: {e}");
                    excepted += 1;
                    continue;
                }
                Err(e) => panic!("the reference library rejects {}: {e}", group.schema),
            };
            if reference_valid == expected_valid {
                agreed += 1;
            } else if used.take(&id) {
                excepted += 1;
            } else {
                failures.push(format!(
                    "reference disagrees with the corpus: {id}\nschema: {}\ninstance: {}",
                    group.schema, case.instance
                ));
            }
        }
    }
    eprintln!("corpus: {cases} cases, {agreed} agree, {excepted} named exceptions");
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    used.assert_all_used("corpus: ");
    assert!(cases >= MIN_CASES, "only {cases} cases");
}

#[test]
fn the_reference_library_agrees_on_the_public_suite() {
    let (groups, _) = load_suite();
    let mut cases = 0;
    let mut agreed = 0;
    let mut excepted = 0;
    let mut skipped: BTreeMap<&'static str, usize> = BTreeMap::new();
    let mut used = Used::default();
    let mut failures = Vec::new();
    for group in &groups {
        let compiled = match compile(&group.schema) {
            Ok(compiled) => compiled,
            // outside the subset or over a cap: not a case for the comparison
            Err(rejected) => {
                *skipped
                    .entry(rejected.problems[0].code.as_str())
                    .or_default() += 1;
                continue;
            }
        };
        let reference = oracle(&group.schema);
        for case in &group.tests {
            cases += 1;
            let id = format!(
                "suite: {} / {} / {}",
                group.file, group.description, case.description
            );
            let mine = ours(&compiled, &case.data);
            let theirs = match &reference {
                Ok(validator) => validator.is_valid(&case.data),
                Err(e) if used.take(&id) => {
                    eprintln!("{id}: the reference library rejects the schema: {e}");
                    excepted += 1;
                    continue;
                }
                Err(e) => panic!("the reference library rejects {}: {e}", group.schema),
            };
            if mine == theirs {
                agreed += 1;
            } else if used.take(&id) {
                excepted += 1;
            } else {
                failures.push(format!(
                    "{id}: reference={theirs} ours={mine} (suite says {})\nschema: {}\ndata: {}",
                    case.valid, group.schema, case.data
                ));
            }
        }
    }
    eprintln!(
        "suite: {cases} cases compared, {agreed} agree, {excepted} named exceptions; groups \
         skipped because the subset refuses them: {skipped:?}"
    );
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    used.assert_all_used("suite: ");
    // the same floor as the suite test of gateway-schema
    assert!(cases >= 455, "only {cases} cases");
}

#[test]
fn the_reference_library_agrees_on_generated_schemas_and_instances() {
    let mut disagreements = Vec::new();
    let mut valid = 0usize;
    let mut invalid = 0usize;
    let mut compared = 0usize;
    let mut excepted = 0usize;
    let mut with_pattern = 0usize;
    let mut over_a_cap = Vec::new();
    let mut used = Used::default();
    for seed in 0..3_000u64 {
        let mut rng = Rng::new(seed);
        let schema = document(&mut rng);
        let compiled = match compile(&schema) {
            Ok(compiled) => compiled,
            // a big random schema can pass a cap; anything else is a bug in the generator
            Err(rejected)
                if !rejected.problems.is_empty()
                    && rejected
                        .problems
                        .iter()
                        .all(|p| p.code == SchemaCode::LimitExceeded) =>
            {
                over_a_cap.push(seed);
                continue;
            }
            Err(rejected) => panic!(
                "generated schema rejected: {schema}\n{:?}",
                rejected.problems
            ),
        };
        if schema.to_string().contains("\"pattern\":") {
            with_pattern += 1;
        }
        let id = format!("generated: seed {seed}");
        let reference = match oracle(&schema) {
            Ok(reference) => reference,
            Err(e) if used.take(&id) => {
                eprintln!("{id}: the reference library rejects the schema: {e}");
                excepted += 1;
                continue;
            }
            Err(e) => panic!("the reference library rejects {schema}: {e}"),
        };
        for _ in 0..8 {
            let value = instance(&mut rng, 3);
            let (a, b) = (reference.is_valid(&value), ours(&compiled, &value));
            if a {
                valid += 1;
            } else {
                invalid += 1;
            }
            compared += 1;
            if a != b {
                if Used::find(&id).is_some() {
                    used.take(&id);
                    excepted += 1;
                } else {
                    disagreements.push(format!(
                        "seed {seed}: reference={a} ours={b}\nschema: {schema}\ninstance: {value}"
                    ));
                }
            }
        }
    }
    eprintln!(
        "generated: {valid} valid and {invalid} invalid instances compared ({} comparisons, {} \
         agree, {excepted} named exceptions), {} schemas over a cap (skipped, seeds {over_a_cap:?}); {with_pattern} compared schemas have a \
         pattern",
        compared,
        compared - excepted - disagreements.len(),
        over_a_cap.len()
    );
    assert!(
        with_pattern >= MIN_GENERATED_WITH_PATTERN,
        "only {with_pattern} schemas with a pattern"
    );
    assert_eq!(over_a_cap, OVER_A_CAP, "schemas refused for a cap");
    assert!(
        disagreements.is_empty(),
        "{} disagreements, first 3:\n{}",
        disagreements.len(),
        disagreements
            .iter()
            .take(3)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
    used.assert_all_used("generated: ");
    // a generator that only makes one kind of answer would test nothing
    assert!(
        valid > 2_000 && invalid > 2_000,
        "valid={valid} invalid={invalid}"
    );
}
