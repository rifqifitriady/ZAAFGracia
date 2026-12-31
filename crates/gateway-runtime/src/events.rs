//! One place that writes gateway events (one JSON line on stderr each), and
//! the hook the reload work (V6) reports through without depending on the
//! telemetry work (V7).

use std::collections::HashSet;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU8, Ordering};
use std::time::Duration;

use gateway_telemetry::{Observation, StreamGuard};
use serde_json::{Map, Value};

use crate::access_log::AccessLog;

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

impl From<gateway_config::LogLevel> for Level {
    fn from(level: gateway_config::LogLevel) -> Self {
        match level {
            gateway_config::LogLevel::Error => Level::Error,
            gateway_config::LogLevel::Warn => Level::Warn,
            gateway_config::LogLevel::Info => Level::Info,
            gateway_config::LogLevel::Debug => Level::Debug,
        }
    }
}

impl From<Level> for gateway_telemetry::LogLevel {
    fn from(level: Level) -> Self {
        match level {
            Level::Error => gateway_telemetry::LogLevel::Error,
            Level::Warn => gateway_telemetry::LogLevel::Warn,
            Level::Info => gateway_telemetry::LogLevel::Info,
            Level::Debug => gateway_telemetry::LogLevel::Debug,
        }
    }
}

/// `telemetry.log_level`, process-wide: it applies to every line and a
/// reload may change it. `info` until `set_level` is called.
static LEVEL: AtomicU8 = AtomicU8::new(Level::Info as u8);

pub fn set_level(level: Level) {
    LEVEL.store(level as u8, Ordering::Relaxed);
}

pub fn level() -> Level {
    match LEVEL.load(Ordering::Relaxed) {
        0 => Level::Error,
        1 => Level::Warn,
        2 => Level::Info,
        _ => Level::Debug,
    }
}

/// Where `emit` writes once installed: the bounded access-log queue, so a
/// stderr nobody reads can never block the thread that reports an event
/// (the JWKS refresher, and later the reload thread).
static SINK: OnceLock<AccessLog> = OnceLock::new();

/// Routes `emit` through `log`. The first call wins; later calls do nothing.
/// Before it, `emit` writes straight to stderr. The Lua executor's warning
/// about a worker it detached goes the same way: a retired generation's
/// executor is dropped on the janitor or reload thread, which must not block
/// on stderr.
pub fn install_sink(log: AccessLog) {
    let _ = SINK.set(log);
    gateway_lua::set_detach_reporter(Box::new(|thread, join_timeout| {
        emit(
            Level::Warn,
            "lua_worker_detached",
            serde_json::json!({
                "thread": thread,
                "join_timeout_ms": join_timeout.as_millis() as u64,
            }),
        );
    }));
}

/// Writes `{"level": .., "event": .., ..fields}` as one line on stderr when
/// `level` passes `telemetry.log_level`. `fields` must be a JSON object;
/// other values are ignored. Once `install_sink` has run the line goes
/// through the bounded access-log queue (drops are counted in
/// `gatewayd_access_log_dropped_total`); `emit_lifecycle` always writes
/// directly.
pub fn emit(level: Level, event: &str, fields: Value) {
    if level <= self::level() {
        let line = line(level, event, fields);
        match SINK.get() {
            Some(sink) => sink.record(&line),
            None => eprintln!("{line}"),
        }
    }
}

/// Like `emit` at `info`, but never filtered: `starting` and `ready` are
/// what operators and supervisors wait for.
pub fn emit_lifecycle(event: &str, fields: Value) {
    eprintln!("{}", line(Level::Info, event, fields));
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
    /// Per-config state of `kind` (`rate_limit`, `jwks`, `lua_pool`, `plugin_server`) with
    /// this id was reset by a reload.
    fn state_reset(&self, _kind: &'static str, _id: &str) {}
    /// Every request pinned to `generation` has finished.
    fn generation_drained(&self, _generation: u64) {}
    /// A reload published `config`. Applies only what takes effect at
    /// publish (the log level); series pruning waits for the drain.
    fn config_published(&self, _config: &gateway_config::CompiledConfig) {}
    /// Number of retired configuration generations still held.
    fn retained_generations(&self, _count: u64) {}
    /// The janitor dropped one or more drained generations. `routes` and
    /// `backends` are the ids of every generation still held (the active one
    /// and the retired ones): per-route and per-backend state outside them
    /// can go, since no request can report them any more.
    fn generations_dropped(&self, _routes: &HashSet<String>, _backends: &HashSet<String>) {}
    /// One request finished.
    fn observe(&self, _obs: &Observation<'_>) {}
    /// A stream request started; it counts as active until the guard drops.
    fn stream_started(&self) -> Option<StreamGuard> {
        None
    }
    /// An endpoint of `backend` left traffic (E3); `reason` is `active` or
    /// `passive`. A re-ejection from half-open counts.
    fn upstream_ejection(&self, _backend: &str, _reason: &'static str) {}
    /// One active probe of `backend` ended (E3): `result` is `success`,
    /// `failure` or `skipped`; `duration` is `None` for a skipped round.
    fn upstream_probe(&self, _backend: &str, _result: &'static str, _duration: Option<Duration>) {}
    /// One request asked an `introspection` policy about its token. `outcome`
    /// is a closed set (`introspection::outcome`); `call` is how long the
    /// endpoint call took, for the requests that made one; `cache_entries` is
    /// the size of the policy's answer cache after the request.
    fn introspection(
        &self,
        _policy: &str,
        _outcome: &'static str,
        _call: Option<Duration>,
        _cache_entries: u64,
    ) {
    }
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
    fn level_round_trips_through_the_global() {
        set_level(Level::Warn);
        assert_eq!(level(), Level::Warn);
        set_level(Level::Info);
        assert_eq!(level(), Level::Info);
    }

    #[test]
    fn levels_order_from_most_to_least_severe() {
        assert!(
            Level::Error < Level::Warn && Level::Warn < Level::Info && Level::Info < Level::Debug
        );
    }
}
