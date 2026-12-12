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
