//! The subset checker: turns a schema document into an immutable `CompiledSchema`, or into the
//! list of reasons it cannot (section 5.2 and 5.3 of the E5 design).

use std::collections::{BTreeMap, BTreeSet};
use std::io;

use regex::{Regex, RegexBuilder};
use serde_json::{Map, Value};

use crate::limits;
use crate::pattern;
use crate::pointer::{cut_to_segments, push_index, push_segment};
use crate::problem::{Note, NoteCode, SchemaCode, SchemaProblem};
use crate::text::sanitize_text;

/// Index of a node in `CompiledSchema::nodes`.
pub(crate) type NodeId = u32;

pub(crate) const T_STRING: u8 = 1;
pub(crate) const T_NUMBER: u8 = 2;
pub(crate) const T_INTEGER: u8 = 4;
pub(crate) const T_BOOLEAN: u8 = 8;
pub(crate) const T_OBJECT: u8 = 16;
pub(crate) const T_ARRAY: u8 = 32;
pub(crate) const T_NULL: u8 = 64;

/// The target of a `Ref` node whose `$ref` has not been resolved yet.
const UNRESOLVED: NodeId = NodeId::MAX;

const DIALECT: &str = "https://json-schema.org/draft/2020-12/schema";

/// A value allowed in `enum` and `const`: scalars and `null` only. Numbers compare as 64-bit
/// floats, so `1` and `1.0` are equal.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Scalar {
    Null,
    Bool(bool),
    Number(f64),
    String(Box<str>),
}

#[derive(Debug)]
pub(crate) enum Node {
    /// The boolean schemas `true` and `false`.
    Bool(bool),
    /// A `$ref` to a `$defs` entry. The target is evaluated in place of this node.
    Ref(NodeId),
    Schema(Box<SchemaNode>),
}

#[derive(Debug, Default)]
pub(crate) struct SchemaNode {
    /// Bit set of `T_*`; 0 means no `type` keyword.
    pub types: u8,
    pub enum_values: Option<Vec<Scalar>>,
    pub const_value: Option<Scalar>,
    pub min_length: Option<u64>,
    pub max_length: Option<u64>,
    /// Compiled once, when the schema is. Matching is an unanchored search.
    pub pattern: Option<Regex>,
    pub minimum: Option<f64>,
    pub maximum: Option<f64>,
    pub exclusive_minimum: Option<f64>,
    pub exclusive_maximum: Option<f64>,
    pub min_items: Option<u64>,
    pub max_items: Option<u64>,
    pub min_properties: Option<u64>,
    pub max_properties: Option<u64>,
    /// Sorted by name.
    pub required: Vec<Box<str>>,
    /// Sorted by name: the order in which properties are visited.
    pub properties: Vec<(Box<str>, NodeId)>,
    pub additional: Option<NodeId>,
    pub items: Option<NodeId>,
    pub all_of: Vec<NodeId>,
    pub any_of: Vec<NodeId>,
    pub one_of: Vec<NodeId>,
}

/// What a compiled schema measures, for reports and for the configuration's own totals.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct Stats {
    /// Compact serialized size of the schema document.
    pub serialized_bytes: usize,
    /// Schema nodes after every `$ref` is expanded.
    pub expanded_nodes: usize,
    /// Depth of the expanded tree (the root is level 1).
    pub depth: usize,
    /// Longest chain of `$ref` hops.
    pub ref_chain: usize,
    /// `$ref` occurrences.
    pub refs: usize,
    /// `pattern` keywords (each is compiled once).
    pub patterns: usize,
    /// Annotation keywords that were accepted and ignored.
    pub ignored_annotations: usize,
}

/// A schema that passed the subset check. It is immutable and holds no state, so one value can
/// be shared by every request.
#[derive(Debug)]
pub struct CompiledSchema {
    pub(crate) nodes: Vec<Node>,
    pub(crate) root: NodeId,
    pub(crate) stats: Stats,
}

impl CompiledSchema {
    pub fn stats(&self) -> Stats {
        self.stats
    }

    /// True when the root and every `Ref` target point at a node of the arena, and none is
    /// still waiting for its definition. The compiler only returns schemas for which this holds;
    /// the validator does not rely on it for memory safety, it fails closed when it is false.
    pub(crate) fn refs_are_resolved(&self) -> bool {
        let known = |id: NodeId| id != UNRESOLVED && (id as usize) < self.nodes.len();
        known(self.root)
            && self.nodes.iter().all(|node| match node {
                Node::Ref(target) => known(*target),
                Node::Bool(_) | Node::Schema(_) => true,
            })
    }
}

/// A schema that passed, with what it says that is not enforced.
#[derive(Debug)]
pub struct Compiled {
    pub schema: CompiledSchema,
    /// At most `limits::MAX_PROBLEMS` entries, each with a pointer cut to
    /// `limits::MAX_POINTER_BYTES` on a segment boundary.
    pub notes: Vec<Note>,
    /// Notes found beyond the cap and not kept.
    pub dropped_notes: usize,
}

/// A schema that did not pass. `problems` is never empty and holds at most
/// `limits::MAX_PROBLEMS` entries in a fixed order (keys are visited in sorted order);
/// `truncated` is true when more were found. `notes` follows the same rule as
/// [`Compiled::notes`]; `dropped_notes` counts the ones beyond the cap.
#[derive(Debug)]
pub struct Rejected {
    pub problems: Vec<SchemaProblem>,
    pub notes: Vec<Note>,
    pub dropped_notes: usize,
    pub truncated: bool,
}

/// Checks `schema` against the subset and its caps.
pub fn compile(schema: &Value) -> Result<Compiled, Rejected> {
    let mut builder = Builder::new();
    if !schema.is_object() {
        builder.problem(SchemaCode::Invalid, None);
        return Err(builder.reject());
    }
    if json_depth_exceeds(schema, limits::MAX_SOURCE_JSON_DEPTH) {
        builder.problem(SchemaCode::LimitExceeded, Some("json_depth"));
        return Err(builder.reject());
    }
    let Some(serialized_bytes) = serialized_len(schema, limits::MAX_SCHEMA_BYTES) else {
        builder.problem(SchemaCode::LimitExceeded, Some("size"));
        return Err(builder.reject());
    };
    if let Some(defs) = schema.get("$defs") {
        builder.defs(defs);
    }
    let root = builder.subschema(schema, 1, true);
    builder.resolve();
    builder.find_cycles(root);
    let metrics = if builder.problems.is_empty() {
        let mut memo = vec![None; builder.nodes.len()];
        let metrics = builder.metrics(root, &mut memo, 0, 0);
        builder.check_expansion(&metrics);
        Some(metrics)
    } else {
        None
    };
    match metrics {
        Some(metrics) if builder.problems.is_empty() => {
            let stats = Stats {
                serialized_bytes,
                expanded_nodes: metrics.nodes,
                depth: metrics.depth,
                ref_chain: metrics.chain,
                refs: builder.refs,
                patterns: builder.patterns,
                ignored_annotations: builder.ignored,
            };
            let schema = CompiledSchema {
                nodes: builder.nodes,
                root,
                stats,
            };
            debug_assert!(schema.refs_are_resolved());
            Ok(Compiled {
                schema,
                notes: builder.notes,
                dropped_notes: builder.dropped_notes,
            })
        }
        _ => Err(builder.reject()),
    }
}

#[derive(Debug, Clone, Copy)]
struct Metrics {
    nodes: usize,
    depth: usize,
    chain: usize,
}

struct Builder {
    nodes: Vec<Node>,
    problems: Vec<SchemaProblem>,
    /// Problems found, also those past `limits::MAX_PROBLEMS` that were not kept.
    seen: usize,
    truncated: bool,
    notes: Vec<Note>,
    dropped_notes: usize,
    formats_seen: BTreeSet<String>,
    annotations_seen: BTreeSet<&'static str>,
    ignored: usize,
    /// `$defs` entries by name. Filled before the root is walked, so `$ref` can point forward.
    defs: BTreeMap<String, NodeId>,
    /// `Ref` nodes waiting for their target, with the def name they name.
    pending: Vec<(NodeId, String)>,
    /// Pointer of the `$ref` keyword of every pending or resolved `Ref` node, cut to
    /// `limits::MAX_POINTER_BYTES`, for the cycle problems.
    ref_sites: BTreeMap<NodeId, String>,
    /// `$ref` occurrences.
    refs: usize,
    /// `pattern` keywords within the byte cap, compiled or not (a longer one is refused before
    /// it is counted).
    patterns: usize,
    /// Pointer of the keyword being processed.
    pointer: String,
}

impl Builder {
    fn new() -> Self {
        Self {
            nodes: Vec::new(),
            problems: Vec::new(),
            seen: 0,
            truncated: false,
            notes: Vec::new(),
            dropped_notes: 0,
            formats_seen: BTreeSet::new(),
            annotations_seen: BTreeSet::new(),
            ignored: 0,
            defs: BTreeMap::new(),
            pending: Vec::new(),
            ref_sites: BTreeMap::new(),
            refs: 0,
            patterns: 0,
            pointer: String::new(),
        }
    }

    fn reject(self) -> Rejected {
        Rejected {
            problems: self.problems,
            notes: self.notes,
            dropped_notes: self.dropped_notes,
            truncated: self.truncated,
        }
    }

    fn problem(&mut self, code: SchemaCode, keyword: Option<&str>) {
        let pointer = self.pointer.clone();
        self.problem_at(code, pointer, keyword);
    }

    fn problem_at(&mut self, code: SchemaCode, pointer: String, keyword: Option<&str>) {
        self.seen += 1;
        if self.problems.len() >= limits::MAX_PROBLEMS {
            self.truncated = true;
            return;
        }
        let pointer = cut_to_segments(&pointer, limits::MAX_POINTER_BYTES).to_owned();
        self.problems.push(SchemaProblem {
            code,
            pointer,
            keyword: keyword.map(|k| sanitize_text(k, limits::MAX_TEXT_BYTES)),
        });
    }

    /// Keeps a note unless `limits::MAX_PROBLEMS` are already kept (then it is only counted). The
    /// pointer is cut to `limits::MAX_POINTER_BYTES` on a segment boundary, so the notes of a
    /// hostile schema stay bounded.
    fn note(&mut self, code: NoteCode, keyword: &'static str, value: Option<String>) {
        if self.notes.len() >= limits::MAX_PROBLEMS {
            self.dropped_notes += 1;
            return;
        }
        let pointer = cut_to_segments(&self.pointer, limits::MAX_POINTER_BYTES).to_owned();
        self.notes.push(Note {
            code,
            pointer,
            keyword,
            value,
        });
    }

    fn push(&mut self, node: Node) -> NodeId {
        let id = self.nodes.len() as NodeId;
        self.nodes.push(node);
        id
    }

    /// A placeholder for a subschema that could not be built, so that the walk can go on and
    /// report every problem.
    fn placeholder(&mut self) -> NodeId {
        self.push(Node::Bool(true))
    }

    fn subschema(&mut self, value: &Value, depth: usize, root: bool) -> NodeId {
        if depth > limits::MAX_SCHEMA_DEPTH {
            self.problem(SchemaCode::LimitExceeded, Some("depth"));
            return self.placeholder();
        }
        match value {
            Value::Bool(b) => self.push(Node::Bool(*b)),
            Value::Object(map) => self.object(map, depth, root),
            _ => {
                self.problem(SchemaCode::Invalid, None);
                self.placeholder()
            }
        }
    }

    /// Builds the child at `segment` (a property name or `additionalProperties`-style key).
    fn child(&mut self, segment: &str, value: &Value, depth: usize) -> NodeId {
        let mark = self.pointer.len();
        push_segment(&mut self.pointer, segment);
        let id = self.subschema(value, depth, false);
        self.pointer.truncate(mark);
        id
    }

    fn object(&mut self, map: &Map<String, Value>, depth: usize, root: bool) -> NodeId {
        if map.contains_key("$ref") {
            return self.reference(map, depth, root);
        }
        let mut node = SchemaNode::default();
        let mut keys: Vec<&String> = map.keys().collect();
        keys.sort();
        for key in keys {
            let mark = self.pointer.len();
            push_segment(&mut self.pointer, key);
            self.keyword(&mut node, key, &map[key.as_str()], depth, root);
            self.pointer.truncate(mark);
        }
        self.check_bounds(&node);
        self.push(Node::Schema(Box::new(node)))
    }

    /// Refuses bounds that no value can satisfy, at the pointer of the schema node (one problem
    /// per family of bounds). Equal inclusive bounds are valid: they allow exactly one value.
    ///
    /// Counts (`minLength`, `minItems`, `minProperties`) are impossible when the minimum is above
    /// the maximum. For numbers the rule is whether any real number satisfies both bounds: each
    /// lower bound is compared with each upper bound, and the pair is impossible when the lower
    /// is above the upper, or when they are equal and either one is exclusive. The check does not
    /// look at `type`, so `{"type": "integer", "exclusiveMinimum": 1, "exclusiveMaximum": 2}`
    /// is accepted although no integer fits.
    fn check_bounds(&mut self, node: &SchemaNode) {
        let reversed =
            |min: Option<u64>, max: Option<u64>| matches!((min, max), (Some(a), Some(b)) if a > b);
        for (min, max) in [
            (node.min_length, node.max_length),
            (node.min_items, node.max_items),
            (node.min_properties, node.max_properties),
        ] {
            if reversed(min, max) {
                self.problem(SchemaCode::Invalid, None);
            }
        }
        let lowers = [(node.minimum, false), (node.exclusive_minimum, true)];
        let uppers = [(node.maximum, false), (node.exclusive_maximum, true)];
        let impossible = lowers.iter().any(|(lower, lower_exclusive)| {
            uppers.iter().any(|(upper, upper_exclusive)| {
                matches!((lower, upper), (Some(l), Some(u))
                    if l > u || (l == u && (*lower_exclusive || *upper_exclusive)))
            })
        });
        if impossible {
            self.problem(SchemaCode::Invalid, None);
        }
    }

    fn keyword(
        &mut self,
        node: &mut SchemaNode,
        key: &str,
        value: &Value,
        depth: usize,
        root: bool,
    ) {
        match key {
            "type" => node.types = self.type_names(value),
            "enum" => node.enum_values = self.enum_values(value),
            "const" => node.const_value = self.scalar(value),
            "minLength" => node.min_length = self.count(value),
            "maxLength" => node.max_length = self.count(value),
            "pattern" => node.pattern = self.pattern(value),
            "minItems" => node.min_items = self.count(value),
            "maxItems" => node.max_items = self.count(value),
            "minProperties" => node.min_properties = self.count(value),
            "maxProperties" => node.max_properties = self.count(value),
            "minimum" => node.minimum = self.number(value),
            "maximum" => node.maximum = self.number(value),
            "exclusiveMinimum" => node.exclusive_minimum = self.number(value),
            "exclusiveMaximum" => node.exclusive_maximum = self.number(value),
            "required" => node.required = self.required(value),
            "properties" => self.properties(node, value, depth),
            "additionalProperties" => {
                let id = self.subschema(value, depth + 1, false);
                node.additional = Some(id);
            }
            "items" => {
                if value.is_array() {
                    // The array form of `items` belongs to an older dialect (`prefixItems`).
                    self.problem(SchemaCode::UnsupportedKeyword, Some("items"));
                } else {
                    let id = self.subschema(value, depth + 1, false);
                    node.items = Some(id);
                }
            }
            "allOf" => node.all_of = self.branches(value, depth, "allOf"),
            "anyOf" => node.any_of = self.branches(value, depth, "anyOf"),
            "oneOf" => node.one_of = self.branches(value, depth, "oneOf"),
            "format" => self.format(value),
            "discriminator" => self.annotation_note("discriminator"),
            "readOnly" => self.annotation_note("readOnly"),
            "writeOnly" => self.annotation_note("writeOnly"),
            "uniqueItems" => match value {
                // `false` asserts nothing; `true` is an assertion the subset does not have.
                Value::Bool(false) => self.ignored += 1,
                Value::Bool(true) => {
                    self.problem(SchemaCode::UnsupportedKeyword, Some("uniqueItems"))
                }
                _ => self.problem(SchemaCode::Invalid, None),
            },
            // The entries of the root's `$defs` were built before the root was walked.
            "$defs" if root => {}
            "$schema" if root => {
                if value.as_str() != Some(DIALECT) {
                    self.problem(SchemaCode::Invalid, None);
                }
            }
            "title" | "description" | "$comment" | "deprecated" | "contentMediaType"
            | "contentEncoding" | "default" | "example" | "examples" => self.ignored += 1,
            other if other.starts_with("x-") => self.ignored += 1,
            // Any keyword that is not named in the subset is an assertion we do not know:
            // assertions are never dropped silently.
            other => self.problem(SchemaCode::UnsupportedKeyword, Some(other)),
        }
    }

    fn type_names(&mut self, value: &Value) -> u8 {
        let names: Vec<&Value> = match value {
            Value::String(_) => vec![value],
            Value::Array(items) if !items.is_empty() && items.len() <= 7 => items.iter().collect(),
            _ => {
                self.problem(SchemaCode::Invalid, None);
                return 0;
            }
        };
        let mut bits = 0u8;
        for name in names {
            let bit = match name.as_str() {
                Some("string") => T_STRING,
                Some("number") => T_NUMBER,
                Some("integer") => T_INTEGER,
                Some("boolean") => T_BOOLEAN,
                Some("object") => T_OBJECT,
                Some("array") => T_ARRAY,
                Some("null") => T_NULL,
                _ => {
                    self.problem(SchemaCode::Invalid, None);
                    return 0;
                }
            };
            if bits & bit != 0 {
                self.problem(SchemaCode::Invalid, None);
                return 0;
            }
            bits |= bit;
        }
        bits
    }

    fn scalar(&mut self, value: &Value) -> Option<Scalar> {
        match value {
            Value::Null => Some(Scalar::Null),
            Value::Bool(b) => Some(Scalar::Bool(*b)),
            // A number that cannot be read as a 64-bit float is not dropped: an assertion is
            // never lost without a word.
            Value::Number(n) => {
                let number = n.as_f64().map(Scalar::Number);
                if number.is_none() {
                    self.problem(SchemaCode::Invalid, None);
                }
                number
            }
            Value::String(s) => Some(Scalar::String(s.as_str().into())),
            _ => {
                self.problem(SchemaCode::Invalid, None);
                None
            }
        }
    }

    fn enum_values(&mut self, value: &Value) -> Option<Vec<Scalar>> {
        let Value::Array(items) = value else {
            self.problem(SchemaCode::Invalid, None);
            return None;
        };
        if items.len() > limits::MAX_ENUM_VALUES {
            self.problem(SchemaCode::LimitExceeded, Some("enum"));
            return None;
        }
        let mut out = Vec::with_capacity(items.len());
        for (index, item) in items.iter().enumerate() {
            let mark = self.pointer.len();
            push_index(&mut self.pointer, index);
            if let Some(scalar) = self.scalar(item) {
                out.push(scalar);
            }
            self.pointer.truncate(mark);
        }
        Some(out)
    }

    /// Compiles one `pattern` with the linear-time engine under the size limits. A construct
    /// outside the accepted subset of ECMA 262 (see `pattern`), look-around and back-references
    /// among them, is reported as an invalid pattern.
    fn pattern(&mut self, value: &Value) -> Option<Regex> {
        let Some(text) = value.as_str() else {
            self.problem(SchemaCode::Invalid, None);
            return None;
        };
        if text.len() > limits::MAX_PATTERN_BYTES {
            self.problem(SchemaCode::LimitExceeded, Some("pattern"));
            return None;
        }
        self.patterns += 1;
        if self.patterns > limits::MAX_PATTERNS_PER_SCHEMA {
            if self.patterns == limits::MAX_PATTERNS_PER_SCHEMA + 1 {
                self.problem(SchemaCode::LimitExceeded, Some("patterns"));
            }
            return None;
        }
        let Ok(prepared) = pattern::prepare(text) else {
            self.problem(SchemaCode::PatternInvalid, Some("pattern"));
            return None;
        };
        let built = RegexBuilder::new(&prepared.text)
            .size_limit(limits::REGEX_SIZE_LIMIT)
            .dfa_size_limit(limits::REGEX_DFA_SIZE_LIMIT)
            .build();
        match built {
            Ok(regex) => {
                if prepared.unicode_property {
                    self.note(NoteCode::PatternUnicodeClass, "pattern", None);
                }
                Some(regex)
            }
            Err(regex::Error::CompiledTooBig(_)) => {
                self.problem(SchemaCode::LimitExceeded, Some("pattern_size"));
                None
            }
            Err(_) => {
                self.problem(SchemaCode::PatternInvalid, Some("pattern"));
                None
            }
        }
    }

    /// A non-negative integer (`5` or `5.0`).
    fn count(&mut self, value: &Value) -> Option<u64> {
        let count = match value {
            Value::Number(n) => n.as_u64().or_else(|| {
                n.as_f64()
                    .filter(|f| f.fract() == 0.0 && *f >= 0.0 && *f <= 9_007_199_254_740_992.0)
                    .map(|f| f as u64)
            }),
            _ => None,
        };
        if count.is_none() {
            self.problem(SchemaCode::Invalid, None);
        }
        count
    }

    fn number(&mut self, value: &Value) -> Option<f64> {
        let number = match value {
            Value::Number(n) => n.as_f64(),
            _ => None,
        };
        if number.is_none() {
            self.problem(SchemaCode::Invalid, None);
        }
        number
    }

    fn required(&mut self, value: &Value) -> Vec<Box<str>> {
        let Value::Array(items) = value else {
            self.problem(SchemaCode::Invalid, None);
            return Vec::new();
        };
        if items.len() > limits::MAX_REQUIRED {
            self.problem(SchemaCode::LimitExceeded, Some("required"));
            return Vec::new();
        }
        let mut names: Vec<Box<str>> = Vec::with_capacity(items.len());
        for (index, item) in items.iter().enumerate() {
            match item.as_str() {
                Some(name) => names.push(name.into()),
                None => {
                    let mark = self.pointer.len();
                    push_index(&mut self.pointer, index);
                    self.problem(SchemaCode::Invalid, None);
                    self.pointer.truncate(mark);
                }
            }
        }
        names.sort();
        if names.windows(2).any(|pair| pair[0] == pair[1]) {
            self.problem(SchemaCode::Invalid, None);
        }
        names
    }

    fn properties(&mut self, node: &mut SchemaNode, value: &Value, depth: usize) {
        let Value::Object(map) = value else {
            self.problem(SchemaCode::Invalid, None);
            return;
        };
        if map.len() > limits::MAX_PROPERTIES {
            self.problem(SchemaCode::LimitExceeded, Some("properties"));
            return;
        }
        let mut names: Vec<&String> = map.keys().collect();
        names.sort();
        for name in names {
            let id = self.child(name, &map[name.as_str()], depth + 1);
            node.properties.push((name.as_str().into(), id));
        }
    }

    fn branches(&mut self, value: &Value, depth: usize, label: &str) -> Vec<NodeId> {
        let Value::Array(items) = value else {
            self.problem(SchemaCode::Invalid, None);
            return Vec::new();
        };
        if items.is_empty() {
            self.problem(SchemaCode::Invalid, None);
            return Vec::new();
        }
        if items.len() > limits::MAX_BRANCHES {
            self.problem(SchemaCode::LimitExceeded, Some(label));
            return Vec::new();
        }
        let mut ids = Vec::with_capacity(items.len());
        for (index, item) in items.iter().enumerate() {
            let mark = self.pointer.len();
            push_index(&mut self.pointer, index);
            ids.push(self.subschema(item, depth + 1, false));
            self.pointer.truncate(mark);
        }
        ids
    }

    fn format(&mut self, value: &Value) {
        let Some(text) = value.as_str() else {
            self.problem(SchemaCode::Invalid, None);
            return;
        };
        let text = sanitize_text(text, limits::MAX_TEXT_BYTES);
        if self.formats_seen.insert(text.clone()) {
            self.note(NoteCode::FormatNotEnforced, "format", Some(text));
        }
    }

    fn annotation_note(&mut self, keyword: &'static str) {
        if self.annotations_seen.insert(keyword) {
            self.note(NoteCode::AnnotationNotEnforced, keyword, None);
        }
    }

    /// The schemas a node leads to: its subschemas, or the target of a `$ref`.
    fn children(&self, id: NodeId) -> Vec<NodeId> {
        match &self.nodes[id as usize] {
            Node::Bool(_) => Vec::new(),
            Node::Ref(target) if *target == UNRESOLVED => Vec::new(),
            Node::Ref(target) => vec![*target],
            Node::Schema(node) => node
                .properties
                .iter()
                .map(|(_, id)| *id)
                .chain(node.additional)
                .chain(node.items)
                .chain(node.all_of.iter().copied())
                .chain(node.any_of.iter().copied())
                .chain(node.one_of.iter().copied())
                .collect(),
        }
    }

    /// Builds the entries of the root's `$defs` (the pointer is still empty).
    fn defs(&mut self, value: &Value) {
        push_segment(&mut self.pointer, "$defs");
        match value {
            Value::Object(map) => {
                let mut names: Vec<&String> = map.keys().collect();
                names.sort();
                for name in names {
                    let mark = self.pointer.len();
                    push_segment(&mut self.pointer, name);
                    let id = self.subschema(&map[name.as_str()], 1, false);
                    self.pointer.truncate(mark);
                    self.defs.insert(name.clone(), id);
                }
            }
            _ => self.problem(SchemaCode::Invalid, None),
        }
        self.pointer.clear();
    }

    /// A schema object with a `$ref`. The reference stands alone: annotations may sit next to
    /// it, an assertion may not (the importer rewrites a 3.1 `$ref` with siblings into `allOf`).
    fn reference(&mut self, map: &Map<String, Value>, depth: usize, root: bool) -> NodeId {
        let mut ignored = SchemaNode::default();
        let mut keys: Vec<&String> = map.keys().collect();
        keys.sort();
        let mut id = None;
        for key in keys {
            let mark = self.pointer.len();
            push_segment(&mut self.pointer, key);
            let value = &map[key.as_str()];
            if key == "$ref" {
                id = Some(self.reference_target(value));
            } else if is_annotation_key(key) || (root && (key == "$defs" || key == "$schema")) {
                self.keyword(&mut ignored, key, value, depth, root);
            } else {
                // A sibling that asserts is not allowed next to `$ref`. A keyword the subset does
                // not know is reported as such by `keyword`; one it knows is `Invalid` here.
                let before = self.seen;
                self.keyword(&mut ignored, key, value, depth, root);
                if self.seen == before {
                    self.problem(SchemaCode::Invalid, Some(key));
                }
            }
            self.pointer.truncate(mark);
        }
        id.unwrap_or_else(|| self.placeholder())
    }

    /// Handles the value of a `$ref` (the pointer is at the `$ref` keyword).
    fn reference_target(&mut self, value: &Value) -> NodeId {
        let Some(text) = value.as_str() else {
            self.problem(SchemaCode::Invalid, None);
            return self.placeholder();
        };
        self.refs = self.refs.saturating_add(1);
        if self.refs > limits::MAX_REFS {
            // Past the cap only the first excess reference is reported, and none is kept, so the
            // memory a hostile schema can make us hold stays bounded.
            if self.refs == limits::MAX_REFS + 1 {
                self.problem(SchemaCode::LimitExceeded, Some("$ref"));
            }
            return self.placeholder();
        }
        if !text.starts_with('#') {
            // Another file, a URL, a URN, an empty string: never followed, never opened.
            self.problem(SchemaCode::RefExternal, Some("$ref"));
            return self.placeholder();
        }
        let name = text
            .strip_prefix("#/$defs/")
            .filter(|name| !name.is_empty() && !name.contains('/'));
        let Some(name) = name else {
            self.problem(SchemaCode::RefUnresolved, Some("$ref"));
            return self.placeholder();
        };
        let name = name.replace("~1", "/").replace("~0", "~");
        let id = self.push(Node::Ref(UNRESOLVED));
        let site = cut_to_segments(&self.pointer, limits::MAX_POINTER_BYTES).to_owned();
        self.ref_sites.insert(id, site);
        self.pending.push((id, name));
        id
    }

    /// Points every `Ref` node at its def, or reports the name that has no def.
    fn resolve(&mut self) {
        for (id, name) in std::mem::take(&mut self.pending) {
            match self.defs.get(&name) {
                Some(target) => self.nodes[id as usize] = Node::Ref(*target),
                None => {
                    let pointer = self.ref_sites.remove(&id).unwrap_or_default();
                    self.problem_at(SchemaCode::RefUnresolved, pointer, Some("$ref"));
                }
            }
        }
    }

    /// Reports every `$ref` that leads back to a schema it is inside of. Starts at the root and
    /// then at every def, so a cycle in a def that nothing uses is found too. Iterative: the
    /// graph can be as long as the references allowed, and no recursion depth is assumed.
    fn find_cycles(&mut self, root: NodeId) {
        // 0 unseen, 1 on the current path, 2 done.
        let mut state = vec![0u8; self.nodes.len()];
        let mut closing = Vec::new();
        let starts: Vec<NodeId> = std::iter::once(root)
            .chain(self.defs.values().copied())
            .collect();
        for start in starts {
            if state[start as usize] != 0 {
                continue;
            }
            state[start as usize] = 1;
            let mut path = vec![(start, self.children(start), 0usize)];
            while let Some((id, children, next)) = path.last_mut() {
                let Some(child) = children.get(*next).copied() else {
                    state[*id as usize] = 2;
                    path.pop();
                    continue;
                };
                *next += 1;
                match state[child as usize] {
                    0 => {
                        state[child as usize] = 1;
                        let grandchildren = self.children(child);
                        path.push((child, grandchildren, 0));
                    }
                    // An edge back to the path closes a cycle; only a `Ref` edge can do that,
                    // because every other subschema has one parent.
                    1 => closing.push(*id),
                    _ => {}
                }
            }
        }
        for id in closing {
            // Every cycle is reported. A site is always stored for a `Ref` that can close one;
            // were it ever missing, the problem still stands, pointing at the root.
            let pointer = self.ref_sites.get(&id).cloned().unwrap_or_default();
            self.problem_at(SchemaCode::RefCycle, pointer, Some("$ref"));
        }
    }

    /// Size of the expanded tree under `id`: nodes, depth and `$ref` chain. Memoised, and all
    /// arithmetic saturates, so a diamond of references is measured without being expanded.
    /// Only called on a graph without cycles and with at most `limits::MAX_REFS` references.
    ///
    /// `depth` and `chain` are the schema levels and the references on the way down from the
    /// root. Once either passes its cap the walk does not go deeper and reports that measure as
    /// saturated: the schema is refused for it anyway, so how deep it really goes does not matter.
    /// This keeps the recursion to at most `MAX_SCHEMA_DEPTH + MAX_REF_CHAIN + 1` frames, whatever
    /// a hostile document does with its defs.
    fn metrics(
        &self,
        id: NodeId,
        memo: &mut [Option<Metrics>],
        depth: usize,
        chain: usize,
    ) -> Metrics {
        if let Some(done) = memo[id as usize] {
            return done;
        }
        let (depth, chain) = match &self.nodes[id as usize] {
            Node::Ref(_) => (depth, chain + 1),
            _ => (depth + 1, chain),
        };
        let too_deep = depth > limits::MAX_SCHEMA_DEPTH;
        let too_long = chain > limits::MAX_REF_CHAIN;
        if too_deep || too_long {
            return Metrics {
                nodes: 1,
                depth: if too_deep { usize::MAX } else { 0 },
                chain: if too_long { usize::MAX } else { 0 },
            };
        }
        let metrics = match &self.nodes[id as usize] {
            Node::Bool(_) => Metrics {
                nodes: 1,
                depth: 1,
                chain: 0,
            },
            Node::Ref(target) => {
                let inner = self.metrics(*target, memo, depth, chain);
                Metrics {
                    chain: inner.chain.saturating_add(1),
                    ..inner
                }
            }
            Node::Schema(_) => {
                let mut total = Metrics {
                    nodes: 1,
                    depth: 0,
                    chain: 0,
                };
                for child in self.children(id) {
                    let inner = self.metrics(child, memo, depth, chain);
                    total.nodes = total.nodes.saturating_add(inner.nodes);
                    total.depth = total.depth.max(inner.depth);
                    total.chain = total.chain.max(inner.chain);
                }
                total.depth = total.depth.saturating_add(1);
                total
            }
        };
        memo[id as usize] = Some(metrics);
        metrics
    }

    fn check_expansion(&mut self, metrics: &Metrics) {
        self.pointer.clear();
        if metrics.nodes > limits::MAX_EXPANDED_NODES {
            self.problem(SchemaCode::LimitExceeded, Some("nodes"));
        }
        if metrics.depth > limits::MAX_SCHEMA_DEPTH {
            self.problem(SchemaCode::LimitExceeded, Some("depth"));
        }
        if metrics.chain > limits::MAX_REF_CHAIN {
            self.problem(SchemaCode::LimitExceeded, Some("ref_chain"));
        }
    }
}

/// Keywords that never assert anything. They may sit next to a `$ref`.
fn is_annotation_key(key: &str) -> bool {
    matches!(
        key,
        "title"
            | "description"
            | "$comment"
            | "deprecated"
            | "contentMediaType"
            | "contentEncoding"
            | "default"
            | "example"
            | "examples"
            | "format"
            | "discriminator"
            | "readOnly"
            | "writeOnly"
    ) || key.starts_with("x-")
}

/// True when some array or object in `root` is nested deeper than `max` (the root is level 1).
/// Iterative, so a hostile document cannot overflow the stack here.
fn json_depth_exceeds(root: &Value, max: usize) -> bool {
    let mut stack = vec![(root, 1usize)];
    while let Some((value, depth)) = stack.pop() {
        match value {
            Value::Array(items) => {
                if depth > max {
                    return true;
                }
                stack.extend(items.iter().map(|v| (v, depth + 1)));
            }
            Value::Object(map) => {
                if depth > max {
                    return true;
                }
                stack.extend(map.values().map(|v| (v, depth + 1)));
            }
            _ => {}
        }
    }
    false
}

/// Compact serialized size of `value`, or `None` as soon as it passes `max` bytes.
fn serialized_len(value: &Value, max: usize) -> Option<usize> {
    struct Counter {
        len: usize,
        max: usize,
    }
    impl io::Write for Counter {
        fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
            self.len += buf.len();
            if self.len > self.max {
                return Err(io::Error::other("schema too large"));
            }
            Ok(buf.len())
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    let mut counter = Counter { len: 0, max };
    serde_json::to_writer(&mut counter, value).ok()?;
    Some(counter.len)
}
