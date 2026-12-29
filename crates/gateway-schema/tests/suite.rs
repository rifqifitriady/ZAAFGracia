//! The public JSON Schema Test Suite (draft 2020-12 cases), run against our validator.
//!
//! The files in `tests/corpus/suite/` are copies, see `tests/corpus/suite/README.md`. A group
//! whose schema is outside the subset does not compile and is skipped on purpose: the subset
//! is smaller than the draft, and `compile` is what says so. Every group that does compile
//! must agree with the suite on every instance, except the documented differences below.
//!
//! The optional files `optional/ecmascript-regex.json` and `optional/non-bmp-regex.json` hold
//! the ECMA 262 meaning of `pattern`. Their `pattern` groups must all compile: a refused pattern
//! there would hide a difference, so it fails the test. Their `patternProperties` groups are
//! outside the subset and skipped like any other unsupported keyword.

mod corpus_support;

use std::collections::BTreeMap;

use corpus_support::load_suite;
use gateway_schema::{ValidateLimits, Verdict, compile};

/// Places where we knowingly differ from the suite: (file, group, test, reason). A difference
/// that stops being one fails the test, so the list cannot go stale.
const KNOWN_DIFFERENCES: &[(&str, &str, &str, &str)] = &[];

/// The run must not quietly shrink to nothing: how many groups and tests were really run.
const MIN_GROUPS_RUN: usize = 135;
const MIN_TESTS_RUN: usize = 455;

#[test]
fn the_suite_agrees_with_the_validator_on_every_group_in_the_subset() {
    let (groups, other_dialects) = load_suite();
    let mut run_groups = 0;
    let mut run_tests = 0;
    let mut skipped: BTreeMap<String, usize> = BTreeMap::new();
    let mut seen_differences = Vec::new();
    let mut failures = Vec::new();
    for group in &groups {
        let compiled = match compile(&group.schema) {
            Ok(compiled) => compiled,
            Err(rejected) => {
                let why = rejected.problems[0].code.as_str().to_string();
                if group.file.starts_with("optional/") && why != "SCHEMA_UNSUPPORTED_KEYWORD" {
                    failures.push(format!(
                        "{}: {}: refused with {why}\n  schema: {}",
                        group.file, group.description, group.schema
                    ));
                }
                *skipped.entry(why).or_default() += 1;
                continue;
            }
        };
        run_groups += 1;
        for case in &group.tests {
            run_tests += 1;
            let verdict = compiled
                .schema
                .validate(&case.data, &ValidateLimits::default())
                .verdict;
            let ok = match verdict {
                Verdict::Valid => case.valid,
                Verdict::Violation(_) => !case.valid,
                Verdict::Budget(b) => {
                    panic!("{} / {}: budget {b:?}", group.description, case.description)
                }
                Verdict::Internal => panic!(
                    "{} / {}: internal error",
                    group.description, case.description
                ),
            };
            let known = KNOWN_DIFFERENCES.iter().position(|(f, g, t, _)| {
                *f == group.file && *g == group.description && *t == case.description
            });
            match (ok, known) {
                (true, None) => {}
                (false, Some(i)) => seen_differences.push(i),
                (false, None) => failures.push(format!(
                    "{}: {} / {}\n  schema: {}\n  data: {}\n  suite says valid={}",
                    group.file,
                    group.description,
                    case.description,
                    group.schema,
                    case.data,
                    case.valid
                )),
                (true, Some(i)) => failures.push(format!(
                    "{}: {} / {}: listed as a known difference but it now agrees ({})",
                    group.file, group.description, case.description, KNOWN_DIFFERENCES[i].3
                )),
            }
        }
    }
    eprintln!(
        "suite: {run_groups} groups and {run_tests} tests run; skipped (outside the subset) {skipped:?}; \
         {other_dialects} groups are for other drafts; {} known differences",
        seen_differences.len()
    );
    assert!(
        failures.is_empty(),
        "{} disagreements:\n{}",
        failures.len(),
        failures.join("\n")
    );
    assert!(run_groups >= MIN_GROUPS_RUN, "only {run_groups} groups run");
    assert!(run_tests >= MIN_TESTS_RUN, "only {run_tests} tests run");
}
