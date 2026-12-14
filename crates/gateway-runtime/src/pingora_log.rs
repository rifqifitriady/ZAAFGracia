//! Pingora reports its own errors through the `log` crate. Without a logger
//! they are discarded; with `log_level: debug` they become JSON lines on the
//! access-log queue (bounded, never blocking a request). Only the level and
//! target are kept: Pingora's messages include the request summary (method,
//! path, host) and peer addresses.

use log::{LevelFilter, Log, Metadata, Record};
use serde_json::{Value, json};

use crate::access_log::AccessLog;
use crate::events::{self, Level};

struct PingoraLog {
    log: AccessLog,
}

fn line(record: &Record<'_>) -> Value {
    json!({
        "level": if record.level() == log::Level::Error { "error" } else { "warn" },
        "event": "pingora",
        "target": record.target(),
    })
}

impl Log for PingoraLog {
    fn enabled(&self, metadata: &Metadata<'_>) -> bool {
        metadata.level() <= log::Level::Warn && events::level() == Level::Debug
    }

    fn log(&self, record: &Record<'_>) {
        if self.enabled(record.metadata()) {
            self.log.record(&line(record));
        }
    }

    fn flush(&self) {}
}

/// Installs the sink once per process; later calls do nothing.
pub fn install_pingora_log(log: AccessLog) {
    if log::set_boxed_logger(Box::new(PingoraLog { log })).is_ok() {
        log::set_max_level(LevelFilter::Warn);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lines_keep_level_and_target_but_never_the_message() {
        let args = format_args!("Fail to proxy: GET /secret-path, host: api.localhost");
        let record = Record::builder()
            .level(log::Level::Error)
            .target("pingora_proxy")
            .args(args)
            .build();
        let value = line(&record);
        assert_eq!(
            value,
            json!({ "level": "error", "event": "pingora", "target": "pingora_proxy" })
        );
        assert!(!value.to_string().contains("secret-path"));
    }
}
