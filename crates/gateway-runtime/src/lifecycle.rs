//! Per-request lifecycle checks for the reload work (V6).
//!
//! A request pins its generation's `Drain`. When the generation tracker gives
//! that generation a drain deadline and the deadline passes, the next request
//! or response body chunk fails with `generation_drained` and Pingora closes
//! the connection (WebSocket frames included: the seam checks before the
//! upgraded-body early return).

use std::sync::{Arc, OnceLock};
use std::time::Instant;

use pingora::{Error, ErrorType, Result};

/// Error type of a request ended because its generation's drain deadline passed.
pub const GENERATION_DRAINED: &str = "generation_drained";

/// The drain deadline of one generation; set at most once.
#[derive(Debug, Default)]
pub struct Drain {
    deadline: OnceLock<Instant>,
}

impl Drain {
    /// Sets the deadline. Returns false if one was already set.
    pub fn start(&self, deadline: Instant) -> bool {
        self.deadline.set(deadline).is_ok()
    }

    pub fn deadline(&self) -> Option<Instant> {
        self.deadline.get().copied()
    }

    pub fn expired(&self, now: Instant) -> bool {
        self.deadline.get().is_some_and(|deadline| now >= *deadline)
    }
}

/// Lifecycle state of one request.
#[derive(Debug, Default)]
pub struct Lifecycle {
    drain: Option<Arc<Drain>>,
}

impl Lifecycle {
    /// The lifecycle of a request pinned to the generation owning `drain`.
    pub fn pinned(drain: Arc<Drain>) -> Self {
        Self { drain: Some(drain) }
    }

    /// Called before each request and response body chunk.
    pub fn check_chunk(&self) -> Result<()> {
        match &self.drain {
            Some(drain) if drain.expired(Instant::now()) => Err(Error::explain(
                ErrorType::Custom(GENERATION_DRAINED),
                "the request's configuration generation was drained",
            )),
            _ => Ok(()),
        }
    }
}
