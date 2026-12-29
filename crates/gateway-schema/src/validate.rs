//! The validator: checks one parsed JSON value against a `CompiledSchema` and reports the first
//! violation as a closed keyword name and a safe pointer (sections 5.2 and 8.5).

use serde_json::{Number, Value};

use crate::compile::{
    CompiledSchema, Node, NodeId, Scalar, SchemaNode, T_ARRAY, T_BOOLEAN, T_INTEGER, T_NULL,
    T_NUMBER, T_OBJECT, T_STRING,
};
use crate::keyword::Keyword;
use crate::limits;
use crate::pointer::{Seg, render};

/// Deepest chain of `eval` calls. A compiled schema has at most `MAX_SCHEMA_DEPTH` levels of
/// schema and `MAX_REF_CHAIN` reference hops on one path, and instance depth never adds a call
/// (a level of the instance is visited only through a level of the schema), so this is twice the
/// most a valid compile can ask for. A graph that goes deeper is broken, and fails closed.
const MAX_EVAL_DEPTH: usize = 2 * (limits::MAX_SCHEMA_DEPTH + limits::MAX_REF_CHAIN + 1);

/// The first thing the instance does wrong.
///
/// `pointer` is an RFC 6901 pointer into the instance, made only of array indexes and of
/// property names that the schema declares; it is cut at whole segments to at most 256 bytes.
/// A failed `allOf`, `anyOf` or `oneOf` is reported at the combinator, never at a branch. A
/// failed `required` is reported at the object, and the missing name is not returned. A
/// violation anywhere below a property the schema does not declare is reported as
/// `additionalProperties` at the object that holds that property.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Violation {
    pub keyword: Keyword,
    pub pointer: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Verdict {
    Valid,
    Violation(Violation),
}

impl CompiledSchema {
    /// Checks `instance`. The result depends only on the schema and the instance: properties
    /// are visited in the schema's sorted order and undeclared ones in sorted name order.
    pub fn validate(&self, instance: &Value) -> Verdict {
        let mut run = Run {
            nodes: &self.nodes,
            path: Vec::new(),
            level: 0,
        };
        match run.eval(self.root, instance) {
            Ok(()) => Verdict::Valid,
            Err(fail) => Verdict::Violation(Violation {
                keyword: fail.keyword,
                pointer: render(&run.path[..fail.path_len]),
            }),
        }
    }
}

/// A violation that is still travelling up. `path_len` is how much of `Run::path` belongs to
/// the pointer; the path is not popped on the way up, so the pointer can be built at the end.
struct Fail {
    keyword: Keyword,
    path_len: usize,
}

struct Run<'a> {
    nodes: &'a [Node],
    path: Vec<Seg<'a>>,
    /// Calls of `eval` that are open right now.
    level: usize,
}

impl<'a> Run<'a> {
    fn fail(&self, keyword: Keyword) -> Fail {
        Fail {
            keyword,
            path_len: self.path.len(),
        }
    }

    fn eval(&mut self, id: NodeId, instance: &Value) -> Result<(), Fail> {
        // The compiler guarantees an acyclic graph without unresolved references; if that were
        // ever false, the value is refused instead of the process being brought down.
        if self.level >= MAX_EVAL_DEPTH {
            return Err(self.fail(Keyword::FalseSchema));
        }
        let nodes = self.nodes;
        let Some(node) = nodes.get(id as usize) else {
            return Err(self.fail(Keyword::FalseSchema));
        };
        self.level += 1;
        let result = match node {
            Node::Bool(true) => Ok(()),
            Node::Bool(false) => Err(self.fail(Keyword::FalseSchema)),
            Node::Ref(target) => self.eval(*target, instance),
            Node::Schema(node) => self.schema(node, instance),
        };
        self.level -= 1;
        result
    }

    /// Runs the keywords of one schema in the fixed order of section 5.2.
    fn schema(&mut self, node: &'a SchemaNode, instance: &Value) -> Result<(), Fail> {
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
            self.properties(node, map)?;
        }
        if let (Some(items), Value::Array(values)) = (node.items, instance) {
            for (index, value) in values.iter().enumerate() {
                self.path.push(Seg::Index(index));
                self.eval(items, value)?;
                self.path.pop();
            }
        }
        self.combinators(node, instance)
    }

    fn string(&mut self, node: &SchemaNode, text: &str) -> Result<(), Fail> {
        if node.min_length.is_some() || node.max_length.is_some() {
            let length = text.chars().count() as u64;
            if node.min_length.is_some_and(|min| length < min) {
                return Err(self.fail(Keyword::MinLength));
            }
            if node.max_length.is_some_and(|max| length > max) {
                return Err(self.fail(Keyword::MaxLength));
            }
        }
        Ok(())
    }

    fn number(&mut self, node: &SchemaNode, number: &Number) -> Result<(), Fail> {
        let Some(value) = number.as_f64() else {
            return Ok(());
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

    fn array_bounds(&mut self, node: &SchemaNode, length: usize) -> Result<(), Fail> {
        if node.min_items.is_some_and(|min| (length as u64) < min) {
            return Err(self.fail(Keyword::MinItems));
        }
        if node.max_items.is_some_and(|max| (length as u64) > max) {
            return Err(self.fail(Keyword::MaxItems));
        }
        Ok(())
    }

    fn object_bounds(&mut self, node: &SchemaNode, length: usize) -> Result<(), Fail> {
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
    ) -> Result<(), Fail> {
        for (name, child) in &node.properties {
            if let Some(value) = map.get(name.as_ref()) {
                self.path.push(Seg::Name(name));
                self.eval(*child, value)?;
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
                continue;
            };
            if self.eval(additional, value).is_err() {
                self.path.truncate(mark);
                return Err(self.fail(Keyword::AdditionalProperties));
            }
        }
        Ok(())
    }

    fn combinators(&mut self, node: &SchemaNode, instance: &Value) -> Result<(), Fail> {
        let mark = self.path.len();
        for &branch in &node.all_of {
            if self.eval(branch, instance).is_err() {
                self.path.truncate(mark);
                return Err(self.fail(Keyword::AllOf));
            }
        }
        if !node.any_of.is_empty() {
            let mut matched = false;
            for &branch in &node.any_of {
                if self.eval(branch, instance).is_ok() {
                    matched = true;
                    break;
                }
                self.path.truncate(mark);
            }
            if !matched {
                return Err(self.fail(Keyword::AnyOf));
            }
        }
        if !node.one_of.is_empty() {
            let mut matches = 0usize;
            for &branch in &node.one_of {
                if self.eval(branch, instance).is_ok() {
                    matches += 1;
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

    fn refused(schema: &CompiledSchema, instance: &Value) -> bool {
        matches!(schema.validate(instance), Verdict::Violation(_))
    }

    #[test]
    fn a_reference_that_was_never_resolved_refuses_the_value() {
        let schema = schema_of(vec![Node::Ref(NodeId::MAX)], 0);
        assert!(!schema.refs_are_resolved());
        assert!(refused(&schema, &json!(1)));
    }

    #[test]
    fn a_root_or_target_outside_the_arena_refuses_the_value() {
        let schema = schema_of(vec![Node::Bool(true)], 7);
        assert!(!schema.refs_are_resolved());
        assert!(refused(&schema, &json!(1)));
        let schema = schema_of(vec![Node::Ref(3)], 0);
        assert!(!schema.refs_are_resolved());
        assert!(refused(&schema, &json!(1)));
    }

    #[test]
    fn a_cycle_ends_at_the_depth_guard_and_refuses_the_value() {
        let schema = schema_of(vec![Node::Ref(1), Node::Ref(0)], 0);
        assert!(refused(&schema, &json!(1)));
        // a schema that nests through itself: the instance is as deep as the guard allows, and
        // the call chain still ends
        let node = SchemaNode {
            items: Some(0),
            ..SchemaNode::default()
        };
        let schema = schema_of(vec![Node::Schema(Box::new(node))], 0);
        let mut deep = json!([]);
        for _ in 0..1_000 {
            deep = Value::Array(vec![deep]);
        }
        assert!(refused(&schema, &deep));
        // the pointer of a refusal at the guard is a valid, short pointer
        match schema.validate(&deep) {
            Verdict::Violation(v) => assert!(v.pointer.len() <= limits::MAX_POINTER_BYTES),
            Verdict::Valid => panic!("accepted"),
        }
        std::mem::forget(deep);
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
        assert_eq!(compiled.schema.validate(&instance), Verdict::Valid);
        let mut bad = json!("x");
        for _ in 0..15 {
            bad = json!([bad]);
        }
        assert!(refused(&compiled.schema, &bad));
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
            compiled.schema.validate(&json!({ "a": "ab" })),
            Verdict::Valid
        );
        assert!(refused(&compiled.schema, &json!({ "a": "a" })));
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
