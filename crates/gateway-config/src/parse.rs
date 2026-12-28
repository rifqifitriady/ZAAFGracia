use crate::compile::CompileContext;
use crate::duplicate::find_duplicate_key;
use crate::error::{ConfigError, Problem, codes, escape_token, pointer_from_path, split_nested};
use crate::model::NativeConfig;
use crate::structure;

/// Parses a native configuration document strictly.
///
/// Rejects invalid JSON, duplicate object keys, unknown fields, missing
/// required fields, wrong types and values outside the schema constraints.
/// Does no I/O and never reads secret material.
pub fn parse_config(bytes: &[u8]) -> Result<NativeConfig, ConfigError> {
    parse_config_in(bytes, &CompileContext::standalone())
}

/// `parse_config` for a document from the given source: the context decides
/// whether the route and backend tables may be empty.
pub fn parse_config_in(
    bytes: &[u8],
    context: &CompileContext,
) -> Result<NativeConfig, ConfigError> {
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
    ConfigError::from_problems(structure::check(&config, context.allows_empty_tables()))?;
    Ok(config)
}

fn classify(error: &serde_path_to_error::Error<serde_json::Error>) -> Problem {
    let mut pointer = pointer_from_path(error.path());
    let raw = error.inner().to_string();
    let raw = raw.split(" at line ").next().unwrap_or(raw.as_str());
    let (nested_pointer, message) = split_nested(raw);
    pointer.push_str(nested_pointer);

    if let Some(field) = backticked(message, "unknown field `") {
        return Problem::new(
            codes::UNKNOWN_FIELD,
            pointer,
            format!("unknown field `{field}`"),
        );
    }
    if let Some(field) = backticked(message, "missing field `") {
        return Problem::new(
            codes::MISSING_FIELD,
            format!("{pointer}/{}", escape_token(field)),
            format!("missing required field `{field}`"),
        );
    }
    // Never echo the offending value: it may be a credential or a path.
    // The offending value precedes serde's trailing ", expected ..." and may
    // itself contain that text, so split at the last occurrence.
    let safe = match message.rsplit_once(", expected ") {
        Some((_, expected)) => format!("invalid value, expected {expected}"),
        None => "invalid value".to_string(),
    };
    Problem::new(codes::INVALID_VALUE, pointer, safe)
}

fn backticked<'a>(message: &'a str, prefix: &str) -> Option<&'a str> {
    let rest = message.strip_prefix(prefix)?;
    rest.split('`').next()
}
