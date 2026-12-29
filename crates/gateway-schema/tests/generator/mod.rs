//! A small deterministic generator of schemas and instances inside the subset, for the
//! differential test of `tools/schema-oracle` and the hostile-input tests. No `rand` crate: a
//! fixed seed must give the same cases on every machine and every run.
#![allow(dead_code)]

use serde_json::{Map, Value, json};

/// xorshift64*: tiny, fast, and good enough to spread test cases.
pub struct Rng(u64);

impl Rng {
    pub fn new(seed: u64) -> Self {
        Rng(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1)
    }

    pub fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        x.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }

    /// A number in `0..n`.
    pub fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }

    pub fn chance(&mut self, one_in: usize) -> bool {
        self.below(one_in) == 0
    }

    pub fn pick<'a, T>(&mut self, items: &'a [T]) -> &'a T {
        &items[self.below(items.len())]
    }
}

const NAMES: [&str; 5] = ["a", "b", "c", "d", "e"];
const STRINGS: [&str; 8] = ["", "a", "b", "ab", "abc", "abcd", "é€", "\u{1F600}x"];
/// Patterns in the accepted subset of ECMA 262 (`.` is any character but a line terminator).
const PATTERNS: [&str; 9] = [
    "^a", "b$", "^[ab]*$", "a.c", "^$", "\u{e9}", "^.$", "c|d", "^(ab)+$",
];
const TYPES: [&str; 7] = [
    "string", "number", "integer", "boolean", "object", "array", "null",
];

fn scalar(rng: &mut Rng) -> Value {
    match rng.below(9) {
        0 => Value::Null,
        1 => json!(true),
        2 => json!(false),
        3 => json!(0),
        4 => json!(1),
        5 => json!(2.0),
        6 => json!(2.5),
        _ => json!(rng.pick(&STRINGS)),
    }
}

fn bound(rng: &mut Rng) -> Value {
    rng.pick(&[
        json!(-1),
        json!(0),
        json!(1),
        json!(2),
        json!(2.5),
        json!(3),
    ])
    .clone()
}

/// A schema inside the subset. `defs` is the number of `$defs` entries that may be referenced
/// (`x0`, `x1`, ...); a def only refers to defs with a higher number, so there is no cycle.
pub fn schema(rng: &mut Rng, depth: usize, defs: usize, first_def: usize) -> Value {
    if depth > 0 && rng.chance(12) {
        return json!(rng.chance(2));
    }
    if defs > first_def && rng.chance(8) {
        return json!({ "$ref": format!("#/$defs/x{}", first_def + rng.below(defs - first_def)) });
    }
    let mut map = Map::new();
    if rng.chance(2) {
        let count = 1 + rng.below(2);
        let mut names: Vec<&str> = Vec::new();
        for _ in 0..count {
            let name = *rng.pick(&TYPES);
            if !names.contains(&name) {
                names.push(name);
            }
        }
        map.insert(
            "type".into(),
            if names.len() == 1 && rng.chance(2) {
                json!(names[0])
            } else {
                json!(names)
            },
        );
    }
    if rng.chance(8) {
        let n = 1 + rng.below(3);
        map.insert(
            "enum".into(),
            Value::Array((0..n).map(|_| scalar(rng)).collect()),
        );
    }
    if rng.chance(10) {
        map.insert("const".into(), scalar(rng));
    }
    if rng.chance(8) {
        map.insert("pattern".into(), json!(rng.pick(&PATTERNS)));
    }
    for (key, one_in) in [
        ("minLength", 6),
        ("maxLength", 6),
        ("minItems", 6),
        ("maxItems", 6),
        ("minProperties", 8),
        ("maxProperties", 8),
    ] {
        if rng.chance(one_in) {
            map.insert(key.into(), json!(rng.below(4)));
        }
    }
    for (key, one_in) in [
        ("minimum", 8),
        ("maximum", 8),
        ("exclusiveMinimum", 10),
        ("exclusiveMaximum", 10),
    ] {
        if rng.chance(one_in) {
            map.insert(key.into(), bound(rng));
        }
    }
    if rng.chance(4) {
        let mut required: Vec<&str> = Vec::new();
        for name in NAMES.iter().take(4) {
            if rng.chance(3) {
                required.push(name);
            }
        }
        if !required.is_empty() {
            map.insert("required".into(), json!(required));
        }
    }
    if depth < 3 {
        if rng.chance(2) {
            let mut props = Map::new();
            for name in NAMES.iter().take(4) {
                if rng.chance(2) {
                    props.insert((*name).into(), schema(rng, depth + 1, defs, first_def));
                }
            }
            map.insert("properties".into(), Value::Object(props));
        }
        if rng.chance(4) {
            let value = if rng.chance(3) {
                json!(rng.chance(2))
            } else {
                schema(rng, depth + 1, defs, first_def)
            };
            map.insert("additionalProperties".into(), value);
        }
        if rng.chance(4) {
            map.insert("items".into(), schema(rng, depth + 1, defs, first_def));
        }
        for key in ["allOf", "anyOf", "oneOf"] {
            if rng.chance(6) {
                let n = 1 + rng.below(3);
                let branches: Vec<Value> = (0..n)
                    .map(|_| schema(rng, depth + 1, defs, first_def))
                    .collect();
                map.insert(key.into(), Value::Array(branches));
            }
        }
    }
    keep_ranges_possible(&mut map);
    Value::Object(map)
}

/// The compiler refuses a schema whose bounds contradict each other, so the generator, which
/// promises schemas inside the subset, repairs a draw like that: a reversed `min`/`max` pair is
/// swapped, and when no number can satisfy the numeric bounds the upper bounds are dropped.
fn keep_ranges_possible(map: &mut Map<String, Value>) {
    for (low, high) in [
        ("minLength", "maxLength"),
        ("minItems", "maxItems"),
        ("minProperties", "maxProperties"),
    ] {
        if let (Some(a), Some(b)) = (
            map.get(low).and_then(Value::as_u64),
            map.get(high).and_then(Value::as_u64),
        ) && a > b
        {
            map.insert(low.into(), json!(b));
            map.insert(high.into(), json!(a));
        }
    }
    let number = |map: &Map<String, Value>, key: &str| map.get(key).and_then(Value::as_f64);
    let impossible =
        [("minimum", false), ("exclusiveMinimum", true)]
            .iter()
            .any(|(low, low_exclusive)| {
                [("maximum", false), ("exclusiveMaximum", true)].iter().any(
                    |(high, high_exclusive)| {
                        matches!((number(map, low), number(map, high)), (Some(l), Some(u))
                        if l > u || (l == u && (*low_exclusive || *high_exclusive)))
                    },
                )
            });
    if impossible {
        map.remove("maximum");
        map.remove("exclusiveMaximum");
    }
}

/// A whole schema document, sometimes with `$defs`.
pub fn document(rng: &mut Rng) -> Value {
    let defs = if rng.chance(3) { 1 + rng.below(3) } else { 0 };
    let mut root = schema(rng, 0, defs, 0);
    if defs > 0 {
        let mut entries = Map::new();
        for i in 0..defs {
            // a def refers only to defs after it
            entries.insert(format!("x{i}"), schema(rng, 1, defs, i + 1));
        }
        if let Value::Object(map) = &mut root {
            map.insert("$defs".into(), Value::Object(entries));
        }
    }
    root
}

/// A JSON value of at most `depth` levels of nesting.
pub fn instance(rng: &mut Rng, depth: usize) -> Value {
    let choices = if depth == 0 { 9 } else { 12 };
    match rng.below(choices) {
        0..=8 => scalar(rng),
        9 => json!(rng.below(4) as i64 - 1),
        10 => {
            let n = rng.below(4);
            Value::Array((0..n).map(|_| instance(rng, depth - 1)).collect())
        }
        _ => {
            let mut map = Map::new();
            for name in NAMES.iter() {
                if rng.chance(3) {
                    map.insert((*name).into(), instance(rng, depth - 1));
                }
            }
            Value::Object(map)
        }
    }
}
