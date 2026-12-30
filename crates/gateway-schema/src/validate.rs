//! The validator: checks one parsed JSON value against a `CompiledSchema` and reports the first
//! violation as a closed keyword name and a safe pointer (sections 5.2 and 8.5).

use std::time::{Duration, Instant};

use serde_json::{Number, Value};

use crate::compile::{
    CompiledSchema, Node, NodeId, Scalar, SchemaNode, T_ARRAY, T_BOOLEAN, T_INTEGER, T_NULL,
    T_NUMBER, T_OBJECT, T_STRING,
};
use crate::keyword::Keyword;
use crate::limits::{self, ValidateLimits};
use crate::pointer::{Seg, render};

/// Deepest chain of `eval` calls. A compiled schema has at most `MAX_SCHEMA_DEPTH` levels of
/// schema and `MAX_REF_CHAIN` reference hops on one path, and instance depth never adds a call
/// (a level of the instance is visited only through a level of the schema), so this is twice the
/// most a valid compile can ask for. A graph that goes deeper is broken: the run ends with
/// `Verdict::Internal`, never with a claim about the client's body.
const MAX_EVAL_DEPTH: usize = 2 * (limits::MAX_SCHEMA_DEPTH + limits::MAX_REF_CHAIN + 1);

/// The first thing the instance does wrong.
///
/// `pointer` is an RFC 6901 pointer into the instance, made only of array indexes and of
/// property names that the schema declares; it is cut at whole segments to at most 256 bytes.
/// A failed `allOf`, `anyOf` or `oneOf` is reported at the combinator, never at a branch. A
/// failed `required` is reported at the object, and the missing name is not returned. A
/// violation anywhere below a property the schema does not declare is reported as
/// `additionalProperties` at the object that holds that property.
///
/// The names in `pointer` are the schema's own, taken from the document that defined it, and they
/// are escaped only as RFC 6901 asks (`~0`, `~1`). A name may hold any character, control
/// characters included, so a caller that writes the pointer to a response or a log line escapes
/// or sanitizes it segment by segment first.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Violation {
    pub keyword: Keyword,
    pub pointer: String,
}

/// The budget that ended a validation. `Steps` and `Time` are the gateway's own limits, not a
/// fault of the client's body: the caller answers them with its own code and counts them
/// separately. `Depth` is different: it is the nesting of the client's value, so it is a measure
/// of the body. A caller that already refuses a body that is nested too deep when it reads it
/// (the request body is malformed) treats `Depth` as the same refusal, and uses this limit only
/// as a second guard behind that check.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Budget {
    /// `ValidateLimits::max_steps` was reached.
    Steps,
    /// `ValidateLimits::timeout` was reached.
    Time,
    /// A value was nested deeper than `ValidateLimits::max_depth`.
    Depth,
}

impl Budget {
    pub const fn as_str(self) -> &'static str {
        match self {
            Budget::Steps => "steps",
            Budget::Time => "time",
            Budget::Depth => "depth",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Verdict {
    Valid,
    Violation(Violation),
    /// Neither valid nor invalid: the budget ran out first. Never treat it as a pass.
    Budget(Budget),
    /// The validator could not reach a verdict because its own data was inconsistent (a graph
    /// the compiler never produces, or a number it cannot read). The caller answers with an
    /// internal error and never lets the value through. Not reachable from any accepted schema
    /// and any JSON value.
    Internal,
}

/// The result of one validation and what it cost.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Validation {
    pub verdict: Verdict,
    /// Steps used, never more than `ValidateLimits::max_steps`. One step per (instance node,
    /// schema node) pair that is entered (a `$ref` costs nothing itself), one more per
    /// `allOf`, `anyOf` and `oneOf` branch that is evaluated.
    pub steps: u64,
}

/// How many steps pass between two reads of the clock. The first step always reads it.
const CLOCK_INTERVAL: u64 = 32;

impl CompiledSchema {
    /// Checks `instance` under `limits`. The result depends only on the schema, the instance
    /// and the limits (the deadline aside): properties are visited in the schema's sorted
    /// order and undeclared ones in sorted name order. The validator never panics and never
    /// recurses deeper than the schema's own depth.
    ///
    /// The deadline is checked while walking, on the first step and then after every 32 steps,
    /// never by a signal or a thread.
    pub fn validate(&self, instance: &Value, limits: &ValidateLimits) -> Validation {
        let start = Instant::now();
        self.validate_with_clock(instance, limits, move || start.elapsed())
    }

    /// `validate` with the time source passed in: `elapsed` returns the time spent since the
    /// run began. Tests use it to make the deadline exact.
    pub(crate) fn validate_with_clock<C: FnMut() -> Duration>(
        &self,
        instance: &Value,
        limits: &ValidateLimits,
        elapsed: C,
    ) -> Validation {
        let mut run = Run {
            nodes: &self.nodes,
            path: Vec::new(),
            level: 0,
            steps: 0,
            max_steps: limits.max_steps,
            max_depth: limits.max_depth,
            timeout: limits.timeout,
            elapsed,
            since_clock: CLOCK_INTERVAL,
            halted: None,
        };
        let verdict = match run.eval(self.root, instance, 0) {
            Ok(()) => Verdict::Valid,
            Err(Stop::Violation(fail)) => Verdict::Violation(Violation {
                keyword: fail.keyword,
                pointer: render(&run.path[..fail.path_len]),
            }),
            Err(Stop::Halt(Halt::Budget(budget))) => Verdict::Budget(budget),
            Err(Stop::Halt(Halt::Internal)) => Verdict::Internal,
        };
        Validation {
            verdict,
            steps: run.steps,
        }
    }
}

/// A violation that is still travelling up. `path_len` is how much of `Run::path` belongs to
/// the pointer; the path is not popped on the way up, so the pointer can be built at the end.
struct Fail {
    keyword: Keyword,
    path_len: usize,
}

/// Why a run ended other than by a violation.
#[derive(Clone, Copy)]
enum Halt {
    Budget(Budget),
    Internal,
}

enum Stop {
    Violation(Fail),
    Halt(Halt),
}

struct Run<'a, C> {
    nodes: &'a [Node],
    path: Vec<Seg<'a>>,
    /// Calls of `eval` that are open right now.
    level: usize,
    steps: u64,
    max_steps: u64,
    max_depth: usize,
    timeout: Duration,
    /// Time spent since the run began.
    elapsed: C,
    since_clock: u64,
    /// What ended the run, once something did. It is sticky: every later charge or entry
    /// answers with it, so a caller that wrongly swallows a stop still cannot spend more steps,
    /// see a deadline that has passed come back as time to spare, or read the stop as "this
    /// branch did not match".
    halted: Option<Halt>,
}

impl<'a, C: FnMut() -> Duration> Run<'a, C> {
    fn fail(&self, keyword: Keyword) -> Stop {
        Stop::Violation(Fail {
            keyword,
            path_len: self.path.len(),
        })
    }

    /// Ends the run with `halt` and remembers it.
    fn halt(&mut self, halt: Halt) -> Stop {
        self.halted = Some(halt);
        Stop::Halt(halt)
    }

    /// Ends the run with an internal error.
    fn internal(&mut self) -> Stop {
        self.halt(Halt::Internal)
    }

    /// Spends `cost` steps, or stops with a budget. `steps` never passes `max_steps`.
    fn charge(&mut self, cost: u64) -> Result<(), Stop> {
        if let Some(halt) = self.halted {
            return Err(Stop::Halt(halt));
        }
        if cost > self.max_steps - self.steps {
            return Err(self.halt(Halt::Budget(Budget::Steps)));
        }
        self.steps += cost;
        self.since_clock = self.since_clock.saturating_add(cost);
        if self.since_clock >= CLOCK_INTERVAL {
            self.since_clock = 0;
            if (self.elapsed)() >= self.timeout {
                return Err(self.halt(Halt::Budget(Budget::Time)));
            }
        }
        Ok(())
    }

    /// Enters a (non-`$ref`) node: the depth limit, then one step.
    fn enter(&mut self, instance: &Value, enclosing: usize) -> Result<(), Stop> {
        if let Some(halt) = self.halted {
            return Err(Stop::Halt(halt));
        }
        let level = enclosing + usize::from(matches!(instance, Value::Array(_) | Value::Object(_)));
        if level > self.max_depth {
            return Err(self.halt(Halt::Budget(Budget::Depth)));
        }
        self.charge(1)
    }

    /// `enclosing` is the number of arrays and objects around `instance`.
    fn eval(&mut self, id: NodeId, instance: &Value, enclosing: usize) -> Result<(), Stop> {
        // The compiler guarantees an acyclic graph without unresolved references; if that were
        // ever false, the run ends with an internal error instead of bringing the process down.
        if self.level >= MAX_EVAL_DEPTH {
            return Err(self.internal());
        }
        let nodes = self.nodes;
        let Some(node) = nodes.get(id as usize) else {
            return Err(self.internal());
        };
        self.level += 1;
        let result = match node {
            Node::Ref(target) => self.eval(*target, instance, enclosing),
            Node::Bool(accepts) => self.enter(instance, enclosing).and_then(|()| {
                if *accepts {
                    Ok(())
                } else {
                    Err(self.fail(Keyword::FalseSchema))
                }
            }),
            Node::Schema(node) => self
                .enter(instance, enclosing)
                .and_then(|()| self.schema(node, instance, enclosing)),
        };
        self.level -= 1;
        result
    }

    /// Runs the keywords of one schema in the fixed order of section 5.2.
    fn schema(
        &mut self,
        node: &'a SchemaNode,
        instance: &Value,
        enclosing: usize,
    ) -> Result<(), Stop> {
        if node.types != 0 && !type_matches(node.types, instance) {
            return Err(self.fail(Keyword::Type));
        }
        if let Some(values) = &node.enum_values
            && !values.iter().any(|value| scalar_equals(value, instance))
        {
            return Err(self.fail(Keyword::Enum));
        }
        if let Some(value) = &node.const_value
            && !scalar_equals(value, instance)
        {
            return Err(self.fail(Keyword::Const));
        }
        match instance {
            Value::String(text) => self.string(node, text)?,
            Value::Number(number) => self.number(node, number)?,
            Value::Array(items) => self.array_bounds(node, items.len())?,
            Value::Object(map) => self.object_bounds(node, map.len())?,
            Value::Null | Value::Bool(_) => {}
        }
        if let Value::Object(map) = instance {
            if node
                .required
                .iter()
                .any(|name| !map.contains_key(name.as_ref()))
            {
                return Err(self.fail(Keyword::Required));
            }
            self.properties(node, map, enclosing)?;
        }
        if let (Some(items), Value::Array(values)) = (node.items, instance) {
            for (index, value) in values.iter().enumerate() {
                self.path.push(Seg::Index(index));
                self.eval(items, value, enclosing + 1)?;
                self.path.pop();
            }
        }
        self.combinators(node, instance, enclosing)
    }

    fn string(&mut self, node: &SchemaNode, text: &str) -> Result<(), Stop> {
        if node.min_length.is_some() || node.max_length.is_some() {
            let length = text.chars().count() as u64;
            if node.min_length.is_some_and(|min| length < min) {
                return Err(self.fail(Keyword::MinLength));
            }
            if node.max_length.is_some_and(|max| length > max) {
                return Err(self.fail(Keyword::MaxLength));
            }
        }
        if let Some(pattern) = &node.pattern {
            // A string past the cap is a violation and is not searched: the cost of a search
            // is bounded by the cap, and charged before it runs.
            if text.len() > limits::MAX_PATTERN_INPUT_BYTES {
                return Err(self.fail(Keyword::Pattern));
            }
            self.charge(1 + text.len() as u64 / 64)?;
            if !pattern.is_match(text) {
                return Err(self.fail(Keyword::Pattern));
            }
        }
        Ok(())
    }

    fn number(&mut self, node: &SchemaNode, number: &Number) -> Result<(), Stop> {
        self.number_bounds(node, number.as_f64())
    }

    /// `as_f64` always answers for the numbers serde_json builds by default. If it ever did
    /// not, the value is not accepted unread: the run ends with an internal error.
    fn number_bounds(&mut self, node: &SchemaNode, value: Option<f64>) -> Result<(), Stop> {
        let Some(value) = value else {
            return Err(self.internal());
        };
        if node.minimum.is_some_and(|min| value < min) {
            return Err(self.fail(Keyword::Minimum));
        }
        if node.maximum.is_some_and(|max| value > max) {
            return Err(self.fail(Keyword::Maximum));
        }
        if node.exclusive_minimum.is_some_and(|min| value <= min) {
            return Err(self.fail(Keyword::ExclusiveMinimum));
        }
        if node.exclusive_maximum.is_some_and(|max| value >= max) {
            return Err(self.fail(Keyword::ExclusiveMaximum));
        }
        Ok(())
    }

    fn array_bounds(&mut self, node: &SchemaNode, length: usize) -> Result<(), Stop> {
        if node.min_items.is_some_and(|min| (length as u64) < min) {
            return Err(self.fail(Keyword::MinItems));
        }
        if node.max_items.is_some_and(|max| (length as u64) > max) {
            return Err(self.fail(Keyword::MaxItems));
        }
        Ok(())
    }

    fn object_bounds(&mut self, node: &SchemaNode, length: usize) -> Result<(), Stop> {
        if node.min_properties.is_some_and(|min| (length as u64) < min) {
            return Err(self.fail(Keyword::MinProperties));
        }
        if node.max_properties.is_some_and(|max| (length as u64) > max) {
            return Err(self.fail(Keyword::MaxProperties));
        }
        Ok(())
    }

    fn properties(
        &mut self,
        node: &'a SchemaNode,
        map: &serde_json::Map<String, Value>,
        enclosing: usize,
    ) -> Result<(), Stop> {
        for (name, child) in &node.properties {
            if let Some(value) = map.get(name.as_ref()) {
                self.path.push(Seg::Name(name));
                self.eval(*child, value, enclosing + 1)?;
                self.path.pop();
            }
        }
        let Some(additional) = node.additional else {
            return Ok(());
        };
        let mut undeclared: Vec<&String> = map
            .keys()
            .filter(|key| {
                node.properties
                    .binary_search_by(|(name, _)| name.as_ref().cmp(key.as_str()))
                    .is_err()
            })
            .collect();
        undeclared.sort_unstable();
        let mark = self.path.len();
        for key in undeclared {
            // The name was chosen by the client, so it never goes into the path: anything that
            // fails below it is reported at this object.
            let Some(value) = map.get(key.as_str()) else {
                return Err(self.internal());
            };
            match self.eval(additional, value, enclosing + 1) {
                Ok(()) => {}
                Err(Stop::Violation(_)) => {
                    self.path.truncate(mark);
                    return Err(self.fail(Keyword::AdditionalProperties));
                }
                Err(halt) => return Err(halt),
            }
        }
        Ok(())
    }

    fn combinators(
        &mut self,
        node: &SchemaNode,
        instance: &Value,
        enclosing: usize,
    ) -> Result<(), Stop> {
        let mark = self.path.len();
        for &branch in &node.all_of {
            self.charge(1)?;
            match self.eval(branch, instance, enclosing) {
                Ok(()) => {}
                Err(Stop::Violation(_)) => {
                    self.path.truncate(mark);
                    return Err(self.fail(Keyword::AllOf));
                }
                Err(halt) => return Err(halt),
            }
        }
        if !node.any_of.is_empty() {
            let mut matched = false;
            for &branch in &node.any_of {
                self.charge(1)?;
                match self.eval(branch, instance, enclosing) {
                    Ok(()) => {
                        matched = true;
                        break;
                    }
                    Err(Stop::Violation(_)) => self.path.truncate(mark),
                    Err(halt) => return Err(halt),
                }
            }
            if !matched {
                return Err(self.fail(Keyword::AnyOf));
            }
        }
        if !node.one_of.is_empty() {
            let mut matches = 0usize;
            for &branch in &node.one_of {
                self.charge(1)?;
                match self.eval(branch, instance, enclosing) {
                    Ok(()) => matches += 1,
                    Err(Stop::Violation(_)) => {}
                    Err(halt) => return Err(halt),
                }
                self.path.truncate(mark);
            }
            if matches != 1 {
                return Err(self.fail(Keyword::OneOf));
            }
        }
        Ok(())
    }
}

fn type_matches(types: u8, instance: &Value) -> bool {
    match instance {
        Value::Null => types & T_NULL != 0,
        Value::Bool(_) => types & T_BOOLEAN != 0,
        Value::String(_) => types & T_STRING != 0,
        Value::Array(_) => types & T_ARRAY != 0,
        Value::Object(_) => types & T_OBJECT != 0,
        Value::Number(number) => {
            types & T_NUMBER != 0 || (types & T_INTEGER != 0 && is_integral(number))
        }
    }
}

/// `3`, `3.0` and `1e3` are integers; `3.5` is not.
fn is_integral(number: &Number) -> bool {
    number.is_i64()
        || number.is_u64()
        || number
            .as_f64()
            .is_some_and(|value| value.is_finite() && value.fract() == 0.0)
}

fn scalar_equals(expected: &Scalar, instance: &Value) -> bool {
    match (expected, instance) {
        (Scalar::Null, Value::Null) => true,
        (Scalar::Bool(a), Value::Bool(b)) => a == b,
        (Scalar::Number(a), Value::Number(b)) => b.as_f64() == Some(*a),
        (Scalar::String(a), Value::String(b)) => a.as_ref() == b.as_str(),
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::compile::compile;

    /// A schema whose graph the compiler would never produce.
    fn schema_of(nodes: Vec<Node>, root: NodeId) -> CompiledSchema {
        CompiledSchema {
            nodes,
            root,
            stats: Default::default(),
        }
    }

    /// Limits that never end a run, so only the graph itself can.
    fn unbounded() -> ValidateLimits {
        ValidateLimits {
            max_depth: usize::MAX,
            max_steps: u64::MAX / 2,
            timeout: Duration::MAX,
        }
    }

    fn verdict(schema: &CompiledSchema, instance: &Value) -> Verdict {
        schema.validate(instance, &unbounded()).verdict
    }

    fn violated(schema: &CompiledSchema, instance: &Value) -> bool {
        matches!(verdict(schema, instance), Verdict::Violation(_))
    }

    #[test]
    fn a_reference_that_was_never_resolved_ends_in_an_internal_error() {
        let schema = schema_of(vec![Node::Ref(NodeId::MAX)], 0);
        assert!(!schema.refs_are_resolved());
        assert_eq!(verdict(&schema, &json!(1)), Verdict::Internal);
    }

    #[test]
    fn a_root_or_target_outside_the_arena_ends_in_an_internal_error() {
        let schema = schema_of(vec![Node::Bool(true)], 7);
        assert!(!schema.refs_are_resolved());
        assert_eq!(verdict(&schema, &json!(1)), Verdict::Internal);
        let schema = schema_of(vec![Node::Ref(3)], 0);
        assert!(!schema.refs_are_resolved());
        assert_eq!(verdict(&schema, &json!(1)), Verdict::Internal);
    }

    #[test]
    fn a_cycle_ends_at_the_depth_guard_in_an_internal_error() {
        let schema = schema_of(vec![Node::Ref(1), Node::Ref(0)], 0);
        assert_eq!(verdict(&schema, &json!(1)), Verdict::Internal);
        // a schema that nests through itself: the instance is deeper than the guard allows, and
        // the call chain still ends (the default depth limit would stop it first, so it is lifted)
        let node = SchemaNode {
            items: Some(0),
            ..SchemaNode::default()
        };
        let schema = schema_of(vec![Node::Schema(Box::new(node))], 0);
        let mut deep = json!([]);
        for _ in 0..1_000 {
            deep = Value::Array(vec![deep]);
        }
        let validation = schema.validate(&deep, &unbounded());
        assert_eq!(validation.verdict, Verdict::Internal);
        // the guard is reached after one step per call of the chain, not after the instance
        assert_eq!(validation.steps, MAX_EVAL_DEPTH as u64);
        // the default limits stop the same walk as a depth budget, long before the guard
        assert_eq!(
            schema.validate(&deep, &ValidateLimits::default()).verdict,
            Verdict::Budget(Budget::Depth)
        );
        std::mem::forget(deep);
    }

    #[test]
    fn an_internal_error_in_one_branch_is_not_a_branch_that_did_not_match() {
        // anyOf over a branch that points outside the arena: the run ends, so the second
        // branch (`true`) cannot rescue it
        let node = SchemaNode {
            any_of: vec![9, 1],
            ..SchemaNode::default()
        };
        let schema = schema_of(vec![Node::Schema(Box::new(node)), Node::Bool(true)], 0);
        assert_eq!(verdict(&schema, &json!(1)), Verdict::Internal);
    }

    #[test]
    fn a_number_that_cannot_be_read_is_not_accepted() {
        // serde_json cannot build such a number with its default features, so the step that
        // reads it is driven directly
        let schema = schema_of(vec![Node::Bool(true)], 0);
        let mut run = Run {
            nodes: &schema.nodes,
            path: Vec::new(),
            level: 0,
            steps: 0,
            max_steps: 10,
            max_depth: 10,
            timeout: Duration::MAX,
            elapsed: || Duration::ZERO,
            since_clock: 0,
            halted: None,
        };
        let node = SchemaNode::default();
        assert!(run.number_bounds(&node, Some(1.0)).is_ok());
        assert!(run.halted.is_none());
        assert!(matches!(
            run.number_bounds(&node, None),
            Err(Stop::Halt(Halt::Internal))
        ));
        // and the run stays ended
        assert!(matches!(run.charge(1), Err(Stop::Halt(Halt::Internal))));
    }

    #[test]
    fn the_guard_leaves_room_for_the_deepest_schema_the_compiler_accepts() {
        // 16 levels of schema (the most allowed), each one behind a reference
        let mut defs = serde_json::Map::new();
        let mut inner = json!({ "type": "integer" });
        for level in 0..14 {
            inner = json!({ "items": inner });
            let name = format!("d{level}");
            defs.insert(name.clone(), inner);
            inner = json!({ "$ref": format!("#/$defs/{name}") });
        }
        let schema = json!({ "$defs": defs, "items": inner });
        let compiled = compile(&schema).expect("accepted");
        assert_eq!(compiled.schema.stats().depth, limits::MAX_SCHEMA_DEPTH);
        assert!(compiled.schema.stats().ref_chain <= limits::MAX_REF_CHAIN);
        let mut instance = json!(1);
        for _ in 0..15 {
            instance = json!([instance]);
        }
        assert_eq!(verdict(&compiled.schema, &instance), Verdict::Valid);
        let mut bad = json!("x");
        for _ in 0..15 {
            bad = json!([bad]);
        }
        assert!(violated(&compiled.schema, &bad));
    }

    /// Reads of a clock that says "past the deadline" from the `expire_on`-th read on.
    fn counting_clock(reads: &std::cell::Cell<u64>, expire_on: u64) -> impl FnMut() -> Duration {
        move || {
            reads.set(reads.get() + 1);
            if reads.get() >= expire_on {
                Duration::from_secs(1)
            } else {
                Duration::ZERO
            }
        }
    }

    fn long_array_schema() -> CompiledSchema {
        compile(&json!({ "items": { "type": "integer" } }))
            .expect("accepted")
            .schema
    }

    fn timed(timeout: Duration) -> ValidateLimits {
        ValidateLimits {
            timeout,
            max_steps: u64::MAX / 2,
            ..ValidateLimits::default()
        }
    }

    #[test]
    fn the_clock_is_read_on_the_first_step_and_then_every_32_steps() {
        let schema = long_array_schema();
        let instance = Value::Array(vec![json!(1); 200]);
        // never expires: 201 steps, read at steps 1, 33, 65, 97, 129, 161 and 193
        let reads = std::cell::Cell::new(0);
        let validation = schema.validate_with_clock(
            &instance,
            &timed(Duration::from_secs(1)),
            counting_clock(&reads, u64::MAX),
        );
        assert_eq!(
            (validation.verdict, validation.steps),
            (Verdict::Valid, 201)
        );
        assert_eq!(reads.get(), 7);
    }

    #[test]
    fn a_deadline_that_passes_mid_run_stops_on_the_next_clock_read() {
        let schema = long_array_schema();
        let instance = Value::Array(vec![json!(1); 400]);
        for expire_on in 1..=5u64 {
            let reads = std::cell::Cell::new(0);
            let validation = schema.validate_with_clock(
                &instance,
                &timed(Duration::from_millis(500)),
                counting_clock(&reads, expire_on),
            );
            assert_eq!(validation.verdict, Verdict::Budget(Budget::Time));
            // the k-th read happens on step 1 + 32 * (k - 1), and the step that read it counts
            assert_eq!(
                validation.steps,
                1 + 32 * (expire_on - 1),
                "read {expire_on}"
            );
            assert_eq!(reads.get(), expire_on);
        }
    }

    #[test]
    fn the_deadline_is_a_duration_since_the_start_and_compares_with_at_least() {
        let schema = long_array_schema();
        let instance = json!([1]);
        let at = |elapsed: Duration, timeout: Duration| {
            schema
                .validate_with_clock(&instance, &timed(timeout), move || elapsed)
                .verdict
        };
        let second = Duration::from_secs(1);
        assert_eq!(at(second, second), Verdict::Budget(Budget::Time));
        assert_eq!(at(second - Duration::from_nanos(1), second), Verdict::Valid);
        assert_eq!(
            at(Duration::MAX, Duration::MAX),
            Verdict::Budget(Budget::Time)
        );
    }

    #[test]
    fn no_accepted_schema_keeps_an_unresolved_reference() {
        let schemas = [
            json!({}),
            json!({ "type": "object" }),
            // forward and backward references, a def that uses another, an unused def
            json!({ "$defs": { "b": { "$ref": "#/$defs/a" }, "a": { "type": "string" },
                               "unused": { "minimum": 1 } },
                    "properties": { "x": { "$ref": "#/$defs/b" }, "y": { "$ref": "#/$defs/a" } } }),
            // a reference at the root, and under every kind of parent
            json!({ "$defs": { "t": { "type": "integer" } }, "$ref": "#/$defs/t" }),
            json!({ "$defs": { "t": { "type": "integer" } },
                    "items": { "$ref": "#/$defs/t" },
                    "additionalProperties": { "$ref": "#/$defs/t" },
                    "allOf": [{ "$ref": "#/$defs/t" }],
                    "anyOf": [{ "$ref": "#/$defs/t" }, true],
                    "oneOf": [{ "$ref": "#/$defs/t" }, false] }),
            // annotations beside a reference are allowed
            json!({ "$defs": { "t": { "type": "string" } },
                    "properties": { "a": { "$ref": "#/$defs/t", "description": "d", "x-k": 1,
                                           "title": "t", "format": "uuid" } } }),
            // an escaped name
            json!({ "$defs": { "a/b": { "type": "string" }, "c~d": { "type": "null" } },
                    "properties": { "p": { "$ref": "#/$defs/a~1b" },
                                    "q": { "$ref": "#/$defs/c~0d" } } }),
        ];
        for schema in &schemas {
            let compiled = compile(schema).unwrap_or_else(|r| panic!("{schema}: {:?}", r.problems));
            assert!(compiled.schema.refs_are_resolved(), "{schema}");
        }
    }

    #[test]
    fn a_reference_with_a_sibling_assertion_is_refused_and_fixed_by_a_combinator() {
        let defs = json!({ "t": { "type": "string" } });
        // refused: an assertion beside `$ref`
        let bad = json!({ "$defs": defs, "properties": { "a": { "$ref": "#/$defs/t", "minLength": 2 } } });
        assert!(compile(&bad).is_err());
        // the fix: the reference and the assertion side by side in `allOf`
        let fixed = json!({ "$defs": defs, "properties": { "a": {
            "allOf": [{ "$ref": "#/$defs/t" }, { "minLength": 2 }] } } });
        let compiled = compile(&fixed).expect("accepted");
        assert!(compiled.schema.refs_are_resolved());
        assert_eq!(
            verdict(&compiled.schema, &json!({ "a": "ab" })),
            Verdict::Valid
        );
        assert!(violated(&compiled.schema, &json!({ "a": "a" })));
        // refused: a reference to a name that does not exist, a cycle, an external reference
        for bad in [
            json!({ "$ref": "#/$defs/missing" }),
            json!({ "$defs": { "a": { "$ref": "#/$defs/a" } }, "$ref": "#/$defs/a" }),
            json!({ "$ref": "other.json#/x" }),
        ] {
            assert!(compile(&bad).is_err(), "{bad}");
        }
    }
}
