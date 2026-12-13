//! Total request deadline (`timeouts.total_ms`, route `total_timeout_ms`).
//!
//! The seam only reserves the place: `check` runs before every request and
//! response body chunk. V7 arms the deadline in `request_filter`.

use std::time::Instant;

use pingora::Result;

/// The deadline of one request; `None` means no deadline applies.
#[derive(Debug, Default)]
pub struct Deadline {
    at: Option<Instant>,
}

impl Deadline {
    /// No deadline: `check` always passes.
    pub fn none() -> Self {
        Self { at: None }
    }

    /// Called before each request and response body chunk.
    pub fn check(&self) -> Result<()> {
        let _ = self.at;
        Ok(())
    }
}
