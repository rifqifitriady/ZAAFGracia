//! The JSON Schema subset a manifest's `config_schema` may use. Anything
//! outside it is refused, so a plugin's config is never accepted against a
//! schema the gateway only partly understood.
//!
//! Supported keywords: `type` (one of object, string, integer, number,
//! boolean, array), `properties`, `required`, `additionalProperties`
//! (boolean), `minLength`, `maxLength`, `minimum`, `maximum`, `enum`,
//! `items`, `minItems`, `maxItems`, plus the annotations `title`,
//! `description` and `$comment`.

use serde_json::{Map, Value};

const MAX_SCHEMA_DEPTH: usize = 16;

const TYPES: [&str; 6] = ["object", "string", "integer", "number", "boolean", "array"];

/// Refuses a schema that uses anything outside the subset.
pub fn check_schema(schema: &Map<String, Value>) -> Result<(), String> {
    check_node(schema, 0)
}

fn check_node(schema: &Map<String, Value>, depth: usize) -> Result<(), String> {
    let bad = || Err("manifest config_schema uses an unsupported JSON Schema feature".to_string());
    if depth > MAX_SCHEMA_DEPTH {
        return bad();
    }
    for (key, value) in schema {
        let ok = match key.as_str() {
            "type" => value.as_str().is_some_and(|t| TYPES.contains(&t)),
            "properties" => match value.as_object() {
                Some(props) => {
                    for sub in props.values() {
                        match sub.as_object() {
                            Some(sub) => check_node(sub, depth + 1)?,
                            None => return bad(),
                        }
                    }
                    true
                }
                None => false,
            },
            "items" => match value.as_object() {
                Some(sub) => {
                    check_node(sub, depth + 1)?;
                    true
                }
                None => false,
            },
            "required" => value
                .as_array()
                .is_some_and(|a| a.iter().all(Value::is_string)),
            "additionalProperties" => value.is_boolean(),
            "minLength" | "maxLength" | "minItems" | "maxItems" => value.is_u64(),
            "minimum" | "maximum" => value.is_number(),
            "enum" => value.as_array().is_some_and(|a| !a.is_empty()),
            "title" | "description" | "$comment" => value.is_string(),
            _ => false,
        };
        if !ok {
            return bad();
        }
    }
    Ok(())
}

/// Checks `value` against a schema already accepted by `check_schema`.
/// On failure returns the RFC 6901 pointer of the offending location inside
/// the value (`""` for the root); never the value itself.
pub fn validate(schema: &Map<String, Value>, value: &Value) -> Result<(), String> {
    validate_at(schema, value, String::new())
}

fn validate_at(schema: &Map<String, Value>, value: &Value, at: String) -> Result<(), String> {
    let fail = || Err(at.clone());
    if let Some(t) = schema.get("type").and_then(Value::as_str) {
        let ok = match t {
            "object" => value.is_object(),
            "string" => value.is_string(),
            "integer" => value.is_i64() || value.is_u64(),
            "number" => value.is_number(),
            "boolean" => value.is_boolean(),
            "array" => value.is_array(),
            _ => false,
        };
        if !ok {
            return fail();
        }
    }
    if let Some(options) = schema.get("enum").and_then(Value::as_array)
        && !options.contains(value)
    {
        return fail();
    }
    if let Some(s) = value.as_str() {
        let len = s.chars().count() as u64;
        if schema
            .get("minLength")
            .and_then(Value::as_u64)
            .is_some_and(|m| len < m)
            || schema
                .get("maxLength")
                .and_then(Value::as_u64)
                .is_some_and(|m| len > m)
        {
            return fail();
        }
    }
    if let Some(n) = value.as_f64()
        && (schema
            .get("minimum")
            .and_then(Value::as_f64)
            .is_some_and(|m| n < m)
            || schema
                .get("maximum")
                .and_then(Value::as_f64)
                .is_some_and(|m| n > m))
    {
        return fail();
    }
    if let Some(items) = value.as_array() {
        let len = items.len() as u64;
        if schema
            .get("minItems")
            .and_then(Value::as_u64)
            .is_some_and(|m| len < m)
            || schema
                .get("maxItems")
                .and_then(Value::as_u64)
                .is_some_and(|m| len > m)
        {
            return fail();
        }
        if let Some(item_schema) = schema.get("items").and_then(Value::as_object) {
            for (i, item) in items.iter().enumerate() {
                validate_at(item_schema, item, format!("{at}/{i}"))?;
            }
        }
    }
    if let Some(object) = value.as_object() {
        let props = schema.get("properties").and_then(Value::as_object);
        if let Some(required) = schema.get("required").and_then(Value::as_array) {
            for name in required.iter().filter_map(Value::as_str) {
                if !object.contains_key(name) {
                    return Err(format!("{at}/{}", escape(name)));
                }
            }
        }
        for (name, member) in object {
            let pointer = format!("{at}/{}", escape(name));
            match props.and_then(|p| p.get(name)).and_then(Value::as_object) {
                Some(sub) => validate_at(sub, member, pointer)?,
                None if schema.get("additionalProperties") == Some(&Value::Bool(false)) => {
                    return Err(pointer);
                }
                None => {}
            }
        }
    }
    Ok(())
}

fn escape(token: &str) -> String {
    token.replace('~', "~0").replace('/', "~1")
}
