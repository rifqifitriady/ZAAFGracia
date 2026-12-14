//! Per-request lifecycle checks owned by the reload work (V6).
//!
//! The seam only reserves the place: `check_chunk` runs before every request
//! and response body chunk, so V6 can end requests pinned to a generation
//! whose drain deadline has passed without touching `proxy.rs` again.

use pingora::Result;

/// Lifecycle state of one request. The seam version never ends a request.
#[derive(Debug, Default)]
pub struct Lifecycle;

impl Lifecycle {
    /// Called before each request and response body chunk.
    pub fn check_chunk(&self) -> Result<()> {
        Ok(())
    }
}
