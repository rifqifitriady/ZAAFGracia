use serde_path_to_error::Segment;

use crate::duplicate::find_duplicate_key;
use crate::error::{ConfigError, Problem, codes, escape_token};
use crate::model::NativeConfig;
use crate::structure;

/// Parses a native configuration document strictly.
///
/// Rejects invalid JSON, duplicate object keys, unknown fields, missing
/// required fields, wrong types and values outside the schema constraints.
/// Does no I/O and never reads secret material.
pub fn parse_config(bytes: &[u8]) -> Result<NativeConfig, ConfigError> {
    match find_duplicate_key(bytes) {
        Err(error) => {
            return Err(ConfigError::single(Problem::new(
                codes::INVALID_JSON,
                "",
                format!(
                    "invalid JSON at line {} column {}",
                    error.line(),
                    error.column()
                ),
            )));
        }
        Ok(Some(pointer)) => {
            return Err(ConfigError::single(Problem::new(
                codes::DUPLICATE_KEY,
                pointer,
                "object key appears more than once",
            )));
        }
        Ok(None) => {}
    }

    let mut de = serde_json::Deserializer::from_slice(bytes);
    let config: NativeConfig =
        serde_path_to_error::deserialize(&mut de).map_err(|e| ConfigError::single(classify(&e)))?;
    ConfigError::from_problems(structure::check(&config))?;
    Ok(config)
}

fn classify(error: &serde_path_to_error::Error<serde_json::Error>) -> Problem {
    let mut pointer = String::new();
    for segment in error.path().iter() {
        match segment {
            Segment::Seq { index } => pointer.push_str(&format!("/{index}")),
            Segment::Map { key } => pointer.push_str(&format!("/{}", escape_token(key))),
            Segment::Enum { .. } | Segment::Unknown => {}
        }
    }
    let raw = error.inner().to_string();
    let message = raw
        .split(" at line ")
        .next()
        .unwrap_or(raw.as_str())
        .to_string();

    if let Some(field) = backticked(&message, "unknown field `") {
        return Problem::new(
            codes::UNKNOWN_FIELD,
            pointer,
            format!("unknown field `{field}`"),
        );
    }
    if let Some(field) = backticked(&message, "missing field `") {
        return Problem::new(
            codes::MISSING_FIELD,
            format!("{pointer}/{}", escape_token(field)),
            format!("missing required field `{field}`"),
        );
    }
    // Never echo the offending value: it may be a credential or a path.
    let safe = match message.split_once(", expected ") {
        Some((_, expected)) => format!("invalid value, expected {expected}"),
        None => "invalid value".to_string(),
    };
    Problem::new(codes::INVALID_VALUE, pointer, safe)
}

fn backticked<'a>(message: &'a str, prefix: &str) -> Option<&'a str> {
    let rest = message.strip_prefix(prefix)?;
    rest.split('`').next()
}
