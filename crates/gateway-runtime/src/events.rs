//! One place that writes gateway events (one JSON line on stderr each), and
//! the hook the reload work (V6) reports through without depending on the
//! telemetry work (V7).

use serde_json::{Map, Value};

/// Severity of an event line.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    Error,
    Warn,
    Info,
    Debug,
}

impl Level {
    pub fn as_str(self) -> &'static str {
        match self {
            Level::Error => "error",
            Level::Warn => "warn",
            Level::Info => "info",
            Level::Debug => "debug",
        }
    }
}

/// Writes `{"level": .., "event": .., ..fields}` as one line on stderr.
/// `fields` must be a JSON object; other values are ignored.
pub fn emit(level: Level, event: &str, fields: Value) {
    eprintln!("{}", line(level, event, fields));
}

fn line(level: Level, event: &str, fields: Value) -> Value {
    let mut map = Map::new();
    map.insert("level".into(), Value::from(level.as_str()));
    map.insert("event".into(), Value::from(event));
    if let Value::Object(fields) = fields {
        for (key, value) in fields {
            map.entry(key).or_insert(value);
        }
    }
    Value::Object(map)
}

/// Receives runtime facts that end up as metrics or events. Every method has
/// a no-op default so callers never depend on which build implements it.
pub trait Telemetry: Send + Sync {
    /// A reload finished; `result` is a closed set (`ok`, `invalid`,
    /// `restart_required`, `not_ready`, `shutting_down`, `timeout`,
    /// `internal`). A `busy` answer is not a reload that ran and is never
    /// reported here.
    fn reload_result(&self, _result: &'static str) {}
    /// Per-config state of `kind` (`rate_limit`, `jwks`, `lua_pool`) with
    /// this id was reset by a reload.
    fn state_reset(&self, _kind: &'static str, _id: &str) {}
    /// Every request pinned to `generation` has finished.
    fn generation_drained(&self, _generation: u64) {}
    /// A reload published `config` (V7 prunes removed routes and applies the
    /// log level here).
    fn config_published(&self, _config: &gateway_config::CompiledConfig) {}
    /// Number of retired configuration generations still held.
    fn retained_generations(&self, _count: u64) {}
}

/// The `Telemetry` used when nothing is wired in.
#[derive(Debug, Default, Clone, Copy)]
pub struct NoTelemetry;

impl Telemetry for NoTelemetry {}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn event_lines_carry_level_event_and_fields() {
        let value = line(Level::Info, "ready", json!({ "listeners": 2 }));
        assert_eq!(
            value,
            json!({ "level": "info", "event": "ready", "listeners": 2 })
        );
    }

    #[test]
    fn fields_cannot_override_level_or_event() {
        let value = line(Level::Warn, "x", json!({ "level": "debug", "event": "y" }));
        assert_eq!(value["level"], "warn");
        assert_eq!(value["event"], "x");
    }

    #[test]
    fn levels_order_from_most_to_least_severe() {
        assert!(
            Level::Error < Level::Warn && Level::Warn < Level::Info && Level::Info < Level::Debug
        );
    }
}
