//! The serve gate (C3 spec §10.6): a process-wide deadline after which new
//! requests get 503 `config_stale`. Managed mode sets it from the staleness
//! limit; standalone never does, so the gate stays open there. A check is
//! one atomic load, plus one clock read only when a deadline is set.

use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Instant;

/// The 503 code of a request refused by a closed gate.
pub const CONFIG_STALE: &str = "config_stale";

/// 0: no deadline. Otherwise nanoseconds after `origin`, plus one, so a
/// deadline at the origin itself is still a deadline.
pub struct ServeGate {
    origin: Instant,
    deadline: AtomicU64,
}

impl ServeGate {
    pub fn new() -> Self {
        Self {
            origin: Instant::now(),
            deadline: AtomicU64::new(0),
        }
    }

    /// `None` opens the gate for good; `Some(at)` closes it from `at` on.
    /// A deadline before the gate existed is already past.
    pub fn set_deadline(&self, at: Option<Instant>) {
        let encoded = match at {
            None => 0,
            Some(at) => {
                let after = at.saturating_duration_since(self.origin).as_nanos();
                u64::try_from(after).unwrap_or(u64::MAX - 1) + 1
            }
        };
        self.deadline.store(encoded, Ordering::Relaxed);
    }

    /// True when a request arriving at `now` may be served.
    pub fn is_open_at(&self, now: Instant) -> bool {
        match self.deadline.load(Ordering::Relaxed) {
            0 => true,
            encoded => {
                let elapsed = now.saturating_duration_since(self.origin).as_nanos();
                u64::try_from(elapsed).unwrap_or(u64::MAX) + 1 < encoded
            }
        }
    }

    pub fn is_open(&self) -> bool {
        self.deadline.load(Ordering::Relaxed) == 0 || self.is_open_at(Instant::now())
    }
}

impl Default for ServeGate {
    fn default() -> Self {
        Self::new()
    }
}

/// The gate the proxy checks.
pub fn serve_gate() -> &'static ServeGate {
    static GATE: OnceLock<ServeGate> = OnceLock::new();
    GATE.get_or_init(ServeGate::new)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn the_gate_closes_at_its_deadline_and_reopens_when_moved() {
        let gate = ServeGate::new();
        let t0 = Instant::now();
        assert!(
            gate.is_open_at(t0 + Duration::from_secs(3600)),
            "no deadline"
        );
        let at = t0 + Duration::from_secs(1800);
        gate.set_deadline(Some(at));
        assert!(gate.is_open_at(at - Duration::from_millis(1)));
        assert!(!gate.is_open_at(at));
        assert!(!gate.is_open_at(at + Duration::from_secs(1)));
        gate.set_deadline(Some(at + Duration::from_secs(1800)));
        assert!(gate.is_open_at(at));
        gate.set_deadline(None);
        assert!(gate.is_open());
    }

    #[test]
    fn a_deadline_before_the_gate_existed_is_past() {
        let early = Instant::now();
        std::thread::sleep(Duration::from_millis(2));
        let gate = ServeGate::new();
        gate.set_deadline(Some(early));
        assert!(!gate.is_open());
        assert!(serve_gate().is_open(), "the process gate starts open");
    }
}
