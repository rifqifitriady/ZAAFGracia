/// The stable codes of section 6.1 that a schema can raise. Changing a string is a contract
/// change.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum SchemaCode {
    Invalid,
    UnsupportedKeyword,
    RefUnresolved,
    RefExternal,
    RefCycle,
    LimitExceeded,
    PatternInvalid,
}

impl SchemaCode {
    pub const fn as_str(self) -> &'static str {
        match self {
            SchemaCode::Invalid => "SCHEMA_INVALID",
            SchemaCode::UnsupportedKeyword => "SCHEMA_UNSUPPORTED_KEYWORD",
            SchemaCode::RefUnresolved => "SCHEMA_REF_UNRESOLVED",
            SchemaCode::RefExternal => "SCHEMA_REF_EXTERNAL",
            SchemaCode::RefCycle => "SCHEMA_REF_CYCLE",
            SchemaCode::LimitExceeded => "SCHEMA_LIMIT_EXCEEDED",
            SchemaCode::PatternInvalid => "SCHEMA_PATTERN_INVALID",
        }
    }
}

/// One reason a schema cannot be used.
///
/// `pointer` is an RFC 6901 pointer into the schema document (`""` is the schema itself); the
/// caller prefixes it with the location of the schema in its own document. It is cut to
/// `limits::MAX_POINTER_BYTES` on a segment boundary, so a deep problem points at an ancestor.
/// The segments are the document's own keys, unchanged apart from the RFC 6901 escapes, so a key
/// may hold any character, control characters included: a caller that prints a pointer in a
/// report or a log line escapes or sanitizes it segment by segment first (see `sanitize_text`).
///
/// `keyword` names the keyword the problem is about: for `UnsupportedKeyword` it is the keyword
/// as written (cut at 128 bytes, control characters replaced), for `LimitExceeded` it is the
/// label of the limit (`size`, `enum`, `properties`, `required`, `allOf`, `anyOf`, `oneOf`,
/// `depth`, `$ref`, `ref_chain`, `nodes`, `pattern`, `pattern_size`, `patterns`, `json_depth`).
/// A problem never carries a value from the document.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SchemaProblem {
    pub code: SchemaCode,
    pub pointer: String,
    pub keyword: Option<String>,
}

/// The codes of section 6.1 that are reported and do not stop a schema.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum NoteCode {
    FormatNotEnforced,
    AnnotationNotEnforced,
    PatternUnicodeClass,
}

impl NoteCode {
    pub const fn as_str(self) -> &'static str {
        match self {
            NoteCode::FormatNotEnforced => "FORMAT_NOT_ENFORCED",
            NoteCode::AnnotationNotEnforced => "ANNOTATION_NOT_ENFORCED",
            NoteCode::PatternUnicodeClass => "PATTERN_UNICODE_CLASS",
        }
    }
}

/// Something the schema says that the validator does not enforce, or enforces differently from
/// ECMA 262. Nothing is dropped silently: each note reaches the importer's report or the
/// `check` warnings.
///
/// `keyword` is the keyword (`format`, `discriminator`, `readOnly`, `writeOnly`, `pattern`).
/// `value` is the `format` value (cut and sanitized) and is `None` for the others.
///
/// `pointer` is built like the pointer of a [`SchemaProblem`]: it carries the document's own keys,
/// so a caller that prints it escapes or sanitizes it segment by segment first.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Note {
    pub code: NoteCode,
    pub pointer: String,
    pub keyword: &'static str,
    pub value: Option<String>,
}
