//! The budget of one validation: steps, instance depth and the deadline (sections 5.2, 5.3 and
//! 8.5 of the E5 design). The accounting rules are pinned with exact numbers.

mod common;

use std::time::Duration;

use common::{check_with, compiled, steps};
use gateway_schema::{Budget, ValidateLimits, Verdict};
use serde_json::{Value, json};

fn limits(max_steps: u64) -> ValidateLimits {
    ValidateLimits {
        max_steps,
        ..ValidateLimits::default()
    }
}

#[test]
fn one_step_per_instance_and_schema_node_pair() {
    assert_eq!(steps(&json!({}), &json!(1)), 1);
    assert_eq!(steps(&json!({ "type": "string" }), &json!("x")), 1);
    // root + two declared properties that are present; an absent one costs nothing
    let schema = json!({ "properties": { "a": true, "b": true, "c": true } });
    assert_eq!(steps(&schema, &json!({ "a": 1, "b": 2 })), 3);
    // root + three elements
    let schema = json!({ "items": { "type": "integer" } });
    assert_eq!(steps(&schema, &json!([1, 2, 3])), 4);
    // boolean schemas are nodes too
    assert_eq!(steps(&json!({ "items": false }), &json!([])), 1);
    // each undeclared property is a pair with the additionalProperties schema
    let schema = json!({ "properties": { "a": true }, "additionalProperties": true });
    assert_eq!(steps(&schema, &json!({ "a": 1, "x": 2, "y": 3 })), 4);
}

#[test]
fn a_ref_costs_nothing_by_itself() {
    let schema = json!({ "$defs": { "t": { "type": "string" } },
                         "properties": { "a": { "$ref": "#/$defs/t" } } });
    assert_eq!(steps(&schema, &json!({ "a": "x" })), 2);
    let root_ref = json!({ "$defs": { "t": { "type": "string" } }, "$ref": "#/$defs/t" });
    assert_eq!(steps(&root_ref, &json!("x")), 1);
}

#[test]
fn every_branch_evaluated_costs_one_more_step() {
    // node pair 1, then for each branch: 1 for the branch and 1 for its node
    assert_eq!(steps(&json!({ "allOf": [true, true] }), &json!(1)), 5);
    // anyOf stops at the first branch that matches
    assert_eq!(steps(&json!({ "anyOf": [true, false] }), &json!(1)), 3);
    assert_eq!(steps(&json!({ "anyOf": [false, true] }), &json!(1)), 5);
    // oneOf evaluates all of them
    assert_eq!(steps(&json!({ "oneOf": [true, true, true] }), &json!(1)), 7);
    // allOf stops at the first branch that fails
    assert_eq!(steps(&json!({ "allOf": [false, true] }), &json!(1)), 3);
}

#[test]
fn the_step_budget_is_exact_and_never_exceeded() {
    let schema = json!({ "items": { "type": "integer" } });
    let instance = json!([1, 2, 3]);
    let ok = check_with(&schema, &instance, &limits(4));
    assert_eq!((ok.verdict, ok.steps), (Verdict::Valid, 4));
    let over = check_with(&schema, &instance, &limits(3));
    assert_eq!(over.verdict, Verdict::Budget(Budget::Steps));
    assert_eq!(over.steps, 3);
    let none = check_with(&schema, &instance, &limits(0));
    assert_eq!(none.verdict, Verdict::Budget(Budget::Steps));
    assert_eq!(none.steps, 0);
}

#[test]
fn a_budget_hit_is_not_a_violation_and_not_a_pass() {
    // the instance is wrong at the second element, but the budget runs out first
    let schema = json!({ "items": { "type": "integer" } });
    let over = check_with(&schema, &json!([1, "x", 3]), &limits(2));
    assert_eq!(over.verdict, Verdict::Budget(Budget::Steps));
    let found = check_with(&schema, &json!([1, "x", 3]), &limits(3));
    assert!(matches!(found.verdict, Verdict::Violation(_)));
}

#[test]
fn a_wide_instance_cannot_exceed_the_step_budget() {
    let schema = json!({ "items": { "type": "integer" } });
    let instance = Value::Array(vec![json!(1); 250_000]);
    let validation = check_with(&schema, &instance, &ValidateLimits::default());
    assert_eq!(validation.verdict, Verdict::Budget(Budget::Steps));
    assert_eq!(validation.steps, 100_000);
}

#[test]
fn a_wide_object_with_additional_properties_is_bounded_too() {
    let schema = json!({ "additionalProperties": { "type": "integer" } });
    let instance = Value::Object(
        (0..50_000)
            .map(|i| (format!("k{i:05}"), json!(i)))
            .collect(),
    );
    let validation = check_with(&schema, &instance, &limits(10_000));
    assert_eq!(validation.verdict, Verdict::Budget(Budget::Steps));
    assert!(validation.steps <= 10_000);
}

#[test]
fn the_validator_never_walks_deeper_than_the_schema() {
    // an instance nested 200 levels, a schema that looks at the top only: one step
    let mut deep = json!(1);
    for _ in 0..200 {
        deep = json!([deep]);
    }
    let schema = json!({ "type": "array", "maxItems": 1 });
    let validation = check_with(&schema, &deep, &ValidateLimits::default());
    assert_eq!((validation.verdict, validation.steps), (Verdict::Valid, 1));
}

#[test]
fn the_depth_limit_counts_enclosing_containers() {
    let schema = json!({ "properties": { "a": { "properties": { "b": { "type": "integer" } } } } });
    let instance = json!({ "a": { "b": 1 } });
    let at = |max_depth: usize| {
        let limits = ValidateLimits {
            max_depth,
            ..ValidateLimits::default()
        };
        check_with(&schema, &instance, &limits).verdict
    };
    // the root object is level 1, `a` level 2, and the scalar `b` sits inside two containers
    assert_eq!(at(2), Verdict::Valid);
    assert_eq!(at(1), Verdict::Budget(Budget::Depth));
    assert_eq!(at(0), Verdict::Budget(Budget::Depth));
    assert_eq!(
        check_with(
            &json!({}),
            &json!(1),
            &ValidateLimits {
                max_depth: 0,
                ..ValidateLimits::default()
            }
        )
        .verdict,
        Verdict::Valid
    );
}

#[test]
fn an_empty_container_is_a_level_of_its_own() {
    // `[[]]` is two brackets deep even though nothing sits inside the inner array
    let schema = json!({ "items": true });
    let at = |max_depth: usize| {
        let limits = ValidateLimits {
            max_depth,
            ..ValidateLimits::default()
        };
        check_with(&schema, &json!([[]]), &limits).verdict
    };
    assert_eq!(at(2), Verdict::Valid);
    assert_eq!(at(1), Verdict::Budget(Budget::Depth));
}

#[test]
fn a_zero_deadline_is_hit_on_the_first_step_and_a_long_one_never() {
    let schema = json!({ "type": "string" });
    let zero = ValidateLimits {
        timeout: Duration::ZERO,
        ..ValidateLimits::default()
    };
    let validation = check_with(&schema, &json!("x"), &zero);
    assert_eq!(validation.verdict, Verdict::Budget(Budget::Time));
    let long = ValidateLimits {
        timeout: Duration::from_secs(3_600),
        ..ValidateLimits::default()
    };
    assert_eq!(
        check_with(&schema, &json!("x"), &long).verdict,
        Verdict::Valid
    );
    // a deadline that cannot be represented is no deadline
    let huge = ValidateLimits {
        timeout: Duration::MAX,
        ..ValidateLimits::default()
    };
    assert_eq!(
        check_with(&schema, &json!("x"), &huge).verdict,
        Verdict::Valid
    );
}

#[test]
fn the_first_step_reads_the_clock_even_with_a_long_run_ahead() {
    let schema = json!({ "items": { "type": "integer" } });
    let instance = Value::Array(vec![json!(1); 90_000]);
    let limits = ValidateLimits {
        timeout: Duration::ZERO,
        max_steps: u64::MAX / 2,
        ..ValidateLimits::default()
    };
    let validation = check_with(&schema, &instance, &limits);
    assert_eq!(validation.verdict, Verdict::Budget(Budget::Time));
    // the very first step reads the clock
    assert_eq!(validation.steps, 1);
}

// The deadline that passes in the middle of a run, and the rule that the clock is read after
// every 32 steps, are tested with an injected clock inside `src/validate.rs`: a real clock would
// make the step count of such a test depend on the machine.

/// A budget that runs out inside a branch, a property or an element is a budget. It is never
/// read as "this branch did not match" (which could turn exhaustion into a violation) or as
/// "this branch passed" (which could turn it into a pass). One branch only, so that no later
/// charge could hide a swallowed stop.
#[test]
fn a_budget_hit_inside_a_branch_is_still_a_budget() {
    let long = Value::Array(vec![json!(1); 6]);
    let branch = json!({ "items": { "type": "integer" } });
    for combinator in ["allOf", "anyOf", "oneOf"] {
        let schema = json!({ combinator: [branch.clone()] });
        let validation = check_with(&schema, &long, &limits(5));
        assert_eq!(
            validation.verdict,
            Verdict::Budget(Budget::Steps),
            "{combinator}"
        );
        // with room to spare the same schema is valid
        assert_eq!(
            check_with(&schema, &long, &limits(100)).verdict,
            Verdict::Valid,
            "{combinator}"
        );
    }
    // the same for the schema of an undeclared property
    let schema = json!({ "additionalProperties": branch });
    let object = json!({ "k": [1, 1, 1, 1, 1, 1] });
    assert_eq!(
        check_with(&schema, &object, &limits(4)).verdict,
        Verdict::Budget(Budget::Steps)
    );
}

#[test]
fn a_schema_at_the_node_cap_stays_inside_the_default_budget() {
    // 1,000 nodes in allOf groups: every node is visited once plus once per branch
    fn build(n: usize) -> Value {
        if n == 1 {
            return json!({});
        }
        let mut remaining = n - 1;
        let mut slots = 16usize.min(remaining);
        let mut branches = Vec::new();
        while remaining > 0 {
            let take = remaining.div_ceil(slots);
            branches.push(build(take));
            remaining -= take;
            slots -= 1;
        }
        json!({ "allOf": branches })
    }
    let schema = build(1_000);
    let used = steps(&schema, &json!(1));
    assert!(used <= 2 * 1_000, "{used}");
    compiled(&schema);
}

#[test]
fn budget_names_are_stable() {
    assert_eq!(Budget::Steps.as_str(), "steps");
    assert_eq!(Budget::Time.as_str(), "time");
    assert_eq!(Budget::Depth.as_str(), "depth");
}
