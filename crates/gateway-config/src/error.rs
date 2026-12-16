use std::fmt;

use serde::Serialize;

/// Stable machine-readable error codes. Changing a value is a contract change.
pub mod codes {
    pub const INVALID_JSON: &str = "INVALID_JSON";
    pub const DUPLICATE_KEY: &str = "DUPLICATE_KEY";
    pub const UNKNOWN_FIELD: &str = "UNKNOWN_FIELD";
    pub const MISSING_FIELD: &str = "MISSING_FIELD";
    pub const INVALID_VALUE: &str = "INVALID_VALUE";
    pub const SCHEMA_VIOLATION: &str = "SCHEMA_VIOLATION";
    pub const DUPLICATE_ID: &str = "DUPLICATE_ID";
    pub const UNKNOWN_REFERENCE: &str = "UNKNOWN_REFERENCE";
    pub const DUPLICATE_REFERENCE: &str = "DUPLICATE_REFERENCE";
    pub const INVALID_ADDRESS: &str = "INVALID_ADDRESS";
    pub const ADDRESS_CONFLICT: &str = "ADDRESS_CONFLICT";
    pub const INVALID_HOSTNAME: &str = "INVALID_HOSTNAME";
    pub const INVALID_MATCH: &str = "INVALID_MATCH";
    pub const MISSING_DEPENDENCY: &str = "MISSING_DEPENDENCY";
    pub const CONFLICTING_POLICIES: &str = "CONFLICTING_POLICIES";
    pub const CONFLICTING_PLUGINS: &str = "CONFLICTING_PLUGINS";
}

/// One problem found in a configuration document.
///
/// `pointer` is an RFC 6901 JSON pointer into the submitted document
/// (`""` means the whole document). `message` never contains values taken
/// from the document, so it is safe to log.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Problem {
    pub code: &'static str,
    pub pointer: String,
    pub message: String,
}

impl Problem {
    pub fn new(code: &'static str, pointer: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            code,
            pointer: pointer.into(),
            message: message.into(),
        }
    }
}

impl fmt::Display for Problem {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {}: {}", self.code, self.pointer, self.message)
    }
}

/// A configuration that cannot be used. Always holds at least one problem.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigError {
    pub problems: Vec<Problem>,
}

impl ConfigError {
    pub fn single(problem: Problem) -> Self {
        Self {
            problems: vec![problem],
        }
    }

    /// Returns `Ok(())` when `problems` is empty, otherwise an error holding them.
    pub fn from_problems(problems: Vec<Problem>) -> Result<(), Self> {
        if problems.is_empty() {
            Ok(())
        } else {
            Err(Self { problems })
        }
    }
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for (i, problem) in self.problems.iter().enumerate() {
            if i > 0 {
                writeln!(f)?;
            }
            write!(f, "{problem}")?;
        }
        Ok(())
    }
}

impl std::error::Error for ConfigError {}

/// Escapes one JSON pointer reference token (RFC 6901 section 3).
pub(crate) fn escape_token(token: &str) -> String {
    token.replace('~', "~0").replace('/', "~1")
}

/// Marker joining a nested pointer to a message when a hand-written
/// `Deserialize` has to report an error below the position serde_path_to_error
/// can see. The parser decodes it in `split_nested`.
const NESTED: char = '\u{1f}';

/// Encodes `pointer` (relative to the value being deserialized) and `message`
/// into one error string for `serde::de::Error::custom`.
pub(crate) fn nested(pointer: &str, message: &str) -> String {
    format!("{NESTED}{pointer}{NESTED}{message}")
}

/// Inverse of [`nested`]: `(relative pointer, message)`, or `("", message)`
/// when the error carries no nested pointer.
pub(crate) fn split_nested(raw: &str) -> (&str, &str) {
    raw.strip_prefix(NESTED)
        .and_then(|rest| rest.split_once(NESTED))
        .unwrap_or(("", raw))
}

/// Renders a serde_path_to_error path as an RFC 6901 pointer.
pub(crate) fn pointer_from_path(path: &serde_path_to_error::Path) -> String {
    use serde_path_to_error::Segment;
    let mut pointer = String::new();
    for segment in path.iter() {
        match segment {
            Segment::Seq { index } => pointer.push_str(&format!("/{index}")),
            Segment::Map { key } => pointer.push_str(&format!("/{}", escape_token(key))),
            Segment::Enum { .. } | Segment::Unknown => {}
        }
    }
    pointer
}
