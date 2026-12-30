//! Hostile input: generated schemas and instances that are deep, wide or repetitive. The
//! validator must stay inside its budget, never panic, never reach an internal error from client
//! input, and finish in bounded time; the compiler must either accept a schema within every cap
//! or say why not.

mod common;
mod generator;

use std::time::{Duration, Instant};

use common::check_with;
use gateway_schema::{Budget, ValidateLimits, Verdict, compile, limits};
use generator::{Rng, document, instance};
use serde_json::{Value, json};

// `json!([value])` would copy `value` recursively on every level; build the nesting by hand.
fn nested_arrays(levels: usize) -> Value {
    let mut value = json!(1);
    for _ in 0..levels {
        value = Value::Array(vec![value]);
    }
    value
}

fn nested_objects(levels: usize) -> Value {
    let mut value = json!(1);
    for _ in 0..levels {
        value = Value::Object(std::iter::once(("a".to_string(), value)).collect());
    }
    value
}

/// The steps of one validation never pass the budget, whatever the schema and the instance, and
/// no instance of any shape reaches the internal-error verdict of an accepted schema.
#[test]
fn generated_schemas_against_hostile_instances_stay_inside_the_budget() {
    let tight = ValidateLimits {
        max_steps: 300,
        max_depth: 8,
        timeout: Duration::from_secs(5),
    };
    let started = Instant::now();
    let mut budgets = 0;
    for seed in 0..600u64 {
        let mut rng = Rng::new(seed ^ 0xABCD);
        let schema = document(&mut rng);
        // a random schema can pass a cap (more than 16 patterns); it is simply not a case here
        let Ok(compiled) = compile(&schema) else {
            continue;
        };
        let hostile = [
            nested_arrays(150),
            nested_objects(150),
            Value::Array(vec![instance(&mut rng, 2); 400]),
            Value::Object((0..400).map(|i| (format!("k{i}"), json!(i))).collect()),
            Value::Object(
                (0..60)
                    .map(|i| (format!("k{i}"), Value::Array(vec![json!("x"); 60])))
                    .collect(),
            ),
            instance(&mut rng, 3),
        ];
        for value in &hostile {
            for limits in [&tight, &ValidateLimits::default()] {
                let validation = compiled.schema.validate(value, limits);
                assert!(
                    validation.steps <= limits.max_steps,
                    "seed {seed}: {} steps over {}",
                    validation.steps,
                    limits.max_steps
                );
                assert_ne!(
                    validation.verdict,
                    Verdict::Internal,
                    "seed {seed}: client input reached an internal error"
                );
                if matches!(validation.verdict, Verdict::Budget(_)) {
                    budgets += 1;
                }
            }
        }
    }
    // the generator must really push against the budget, or the test proves nothing
    assert!(budgets > 30, "only {budgets} budget stops");
    assert!(
        started.elapsed() < Duration::from_secs(60),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn deep_instances_cost_only_what_the_schema_looks_at() {
    let schema = json!({ "items": { "items": { "items": { "type": "array" } } } });
    let value = nested_arrays(50_000);
    let started = Instant::now();
    let validation = check_with(&schema, &value, &ValidateLimits::default());
    // dropping 50,000 nested arrays on this thread would overflow its stack, so it is leaked
    // before any assertion: a failure then shows its message and not a crash
    std::mem::forget(value);
    assert!(started.elapsed() < Duration::from_secs(1));
    assert_ne!(validation.verdict, Verdict::Internal);
    // the schema looks three levels down; nothing deeper is visited
    assert_eq!(validation.steps, 4);
}

#[test]
fn the_worst_case_at_the_default_budget_finishes_quickly() {
    // the widest allowed `allOf` (16 branches) whose every branch matches, on an array wide
    // enough to use every step: the run ends on the step budget, and takes a small, bounded time
    let schema = json!({ "items": { "allOf": [true, true, true, true, true, true, true, true,
                                              true, true, true, true, true, true, true, true] } });
    let value = Value::Array(vec![json!(1); 10_000]);
    let started = Instant::now();
    let validation = check_with(&schema, &value, &ValidateLimits::default());
    assert_eq!(validation.verdict, Verdict::Budget(Budget::Steps));
    assert!(validation.steps <= limits::DEFAULT_MAX_STEPS);
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn the_deadline_stops_a_run_that_is_still_inside_the_step_budget() {
    let schema = json!({ "items": { "type": "integer" } });
    let value = Value::Array(vec![json!(1); 400_000]);
    let limits = ValidateLimits {
        max_steps: u64::MAX / 2,
        max_depth: 32,
        timeout: Duration::from_micros(200),
    };
    let started = Instant::now();
    let validation = check_with(&schema, &value, &limits);
    assert_eq!(validation.verdict, Verdict::Budget(Budget::Time));
    assert!(validation.steps < 400_000);
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
}

/// A random JSON value, many of them the kind a careless or hostile author writes into a schema.
fn awkward(rng: &mut Rng) -> Value {
    match rng.below(16) {
        0 => json!(-1),
        1 => json!(1e300),
        2 => json!(u64::MAX),
        3 => json!(-1.5),
        4 => json!([]),
        5 => json!({}),
        6 => Value::Null,
        7 => json!("#/$defs/x"),
        8 => json!(""),
        9 => nested_arrays(70),
        10 => Value::Array(vec![json!("a"); 70]),
        11 => json!({ "$ref": "#/$defs/missing" }),
        12 => json!([true, {}, 3]),
        13 => json!(true),
        14 => json!({ "type": "string", "maxLength": 3 }),
        _ => instance(rng, 3),
    }
}

/// Replaces one randomly chosen node of `value`, at any depth, with `with`.
fn replace_random_node(rng: &mut Rng, value: &mut Value, with: Value) {
    match value {
        Value::Array(items) if !items.is_empty() && rng.below(5) != 0 => {
            let at = rng.below(items.len());
            replace_random_node(rng, &mut items[at], with);
        }
        Value::Object(map) if !map.is_empty() && rng.below(5) != 0 => {
            let at = rng.below(map.len());
            if let Some(child) = map.values_mut().nth(at) {
                replace_random_node(rng, child, with);
            }
        }
        _ => *value = with,
    }
}

/// A valid schema document with one node replaced by awkward values: the compiler
/// answers, and what it accepts is inside every cap and can be validated without a panic.
#[test]
fn damaged_schemas_never_panic_and_respect_the_caps() {
    let mut accepted = 0;
    let mut rejected = 0;
    for seed in 0..4_000u64 {
        let mut rng = Rng::new(seed ^ 0x5151);
        let mut value = document(&mut rng);
        let with = awkward(&mut rng);
        replace_random_node(&mut rng, &mut value, with);
        match compile(&value) {
            Ok(compiled) => {
                accepted += 1;
                let stats = compiled.schema.stats();
                assert!(stats.expanded_nodes <= limits::MAX_EXPANDED_NODES);
                assert!(stats.depth <= limits::MAX_SCHEMA_DEPTH);
                assert!(stats.serialized_bytes <= limits::MAX_SCHEMA_BYTES);
                let sample = instance(&mut rng, 3);
                let validation = compiled
                    .schema
                    .validate(&sample, &ValidateLimits::default());
                assert!(validation.steps <= limits::DEFAULT_MAX_STEPS);
                assert_ne!(
                    validation.verdict,
                    Verdict::Internal,
                    "seed {seed}: client input reached an internal error"
                );
            }
            Err(rejection) => {
                rejected += 1;
                assert!(!rejection.problems.is_empty());
                assert!(rejection.problems.len() <= limits::MAX_PROBLEMS);
            }
        }
    }
    eprintln!("damaged schemas: {accepted} accepted, {rejected} rejected");
    // about one in seven damaged documents is still a schema (551 of 4,000 when written): the
    // accepted path, which builds nodes and is walked by the validator, is exercised, and the
    // refusals are many
    assert!(
        accepted >= 300 && rejected >= 1_000,
        "accepted={accepted} rejected={rejected}"
    );
}

#[test]
fn a_large_flat_schema_compiles_in_bounded_time() {
    // 200 properties and 128 required names, well inside the caps of 256 and 128 and of 1,000
    // expanded nodes
    let props: serde_json::Map<String, Value> = (0..200)
        .map(|i| {
            (
                format!("p{i:03}"),
                json!({ "type": "string", "maxLength": 10 }),
            )
        })
        .collect();
    let schema = json!({
        "type": "object",
        "properties": props,
        "required": (0..128).map(|i| format!("p{i:03}")).collect::<Vec<_>>(),
        "additionalProperties": false
    });
    let started = Instant::now();
    let compiled = compile(&schema).unwrap();
    assert!(started.elapsed() < Duration::from_secs(1));
    assert_eq!(compiled.schema.stats().expanded_nodes, 202);
}

/// The gateway shares one compiled schema between all in-flight requests, so it must be `Send + Sync` and
/// give the same answer from any thread at the same time.
#[test]
fn a_compiled_schema_is_shared_between_threads() {
    fn assert_shareable<T: Send + Sync>() {}
    assert_shareable::<gateway_schema::CompiledSchema>();

    let schema = json!({
        "type": "object",
        "required": ["id"],
        "properties": { "id": { "type": "integer", "minimum": 1 } },
        "additionalProperties": false
    });
    let compiled = compile(&schema).unwrap().schema;
    let good = json!({ "id": 7 });
    let bad = json!({ "id": 0 });
    let limits = ValidateLimits::default();
    let expected_bad = compiled.validate(&bad, &limits);
    assert!(matches!(expected_bad.verdict, Verdict::Violation(_)));
    std::thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                for _ in 0..200 {
                    assert_eq!(compiled.validate(&good, &limits).verdict, Verdict::Valid);
                    assert_eq!(compiled.validate(&bad, &limits), expected_bad);
                }
            });
        }
    });
}
