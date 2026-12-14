use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use pingora::http::RequestHeader;

/// Process-wide count of concurrently handled requests. The limit comes from
/// the snapshot each request pins (`limits.max_in_flight`), so a reload that
/// changes it applies to the next request without a restart.
#[derive(Debug, Default)]
pub struct InFlight {
    current: AtomicU64,
}

/// Releases its slot when dropped, i.e. when the request context ends.
#[derive(Debug)]
pub struct InFlightPermit(Arc<InFlight>);

impl InFlight {
    pub fn new() -> Arc<Self> {
        Arc::new(Self::default())
    }

    /// Takes a slot if fewer than `max` are in use.
    pub fn try_acquire(self: &Arc<Self>, max: u64) -> Option<InFlightPermit> {
        let previous = self.current.fetch_add(1, Ordering::AcqRel);
        if previous >= max {
            self.current.fetch_sub(1, Ordering::AcqRel);
            return None;
        }
        Some(InFlightPermit(Arc::clone(self)))
    }

    pub fn current(&self) -> u64 {
        self.current.load(Ordering::Acquire)
    }
}

impl Drop for InFlightPermit {
    fn drop(&mut self) {
        self.0.current.fetch_sub(1, Ordering::AcqRel);
    }
}

/// Approximate size of the request head as sent on the wire: request line
/// plus `name: value\r\n` per header. Pingora's own hard cap is 1 MiB.
pub fn request_head_bytes(request: &RequestHeader) -> u64 {
    let line = request.method.as_str().len() + request.uri.to_string().len() + 12;
    let headers: usize = request
        .headers
        .iter()
        .map(|(name, value)| name.as_str().len() + value.len() + 4)
        .sum();
    (line + headers) as u64
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn permits_are_bounded_by_the_callers_limit_and_released_on_drop() {
        let limit = InFlight::new();
        let a = limit.try_acquire(2).unwrap();
        let _b = limit.try_acquire(2).unwrap();
        assert!(limit.try_acquire(2).is_none());
        // A reload that raises the limit applies to the next request.
        let c = limit.try_acquire(3).unwrap();
        assert_eq!(limit.current(), 3);
        drop(a);
        drop(c);
        assert!(limit.try_acquire(2).is_some());
    }

    #[test]
    fn head_size_counts_request_line_and_headers() {
        let mut request = RequestHeader::build("GET", b"/api", None).unwrap();
        request.insert_header("host", "api.localhost").unwrap();
        // "GET" + "/api" + 12, then "host" + "api.localhost" + 4
        assert_eq!(request_head_bytes(&request), 3 + 4 + 12 + 4 + 13 + 4);
    }
}
