//! The `/metrics` endpoint: plain HTTP/1.1 on `telemetry.metrics_address`,
//! served by one dedicated thread, one connection at a time.

use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpListener, TcpStream};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::metrics::Metrics;

/// Name of the thread that serves `/metrics`.
pub const METRICS_THREAD: &str = "metrics";
/// Largest request head accepted.
const MAX_HEAD_BYTES: usize = 8192;
/// Read and write timeout per scrape connection.
const IO_TIMEOUT: Duration = Duration::from_secs(2);
/// Most bytes read and discarded after a reply before the connection closes.
const MAX_DRAIN_BYTES: usize = 64 * 1024;
/// `EMFILE` and `ENFILE`: accept keeps failing until descriptors free up.
const FD_EXHAUSTED: [i32; 2] = [24, 23];

/// A running metrics endpoint.
#[derive(Debug)]
pub struct MetricsServer {
    address: SocketAddr,
}

impl MetricsServer {
    /// Binds `address` now (so a busy address fails startup at once) and
    /// serves scrapes on a background thread. Port 0 picks a free port;
    /// `address()` reports the one bound.
    pub fn start(address: SocketAddr, metrics: Arc<Metrics>) -> io::Result<Self> {
        let listener = TcpListener::bind(address)?;
        let address = listener.local_addr()?;
        std::thread::Builder::new()
            .name(METRICS_THREAD.into())
            .spawn(move || serve(listener, metrics))?;
        Ok(Self { address })
    }

    pub fn address(&self) -> SocketAddr {
        self.address
    }
}

fn serve(listener: TcpListener, metrics: Arc<Metrics>) {
    for stream in listener.incoming() {
        match stream {
            // A bug in one scrape must not end the endpoint.
            Ok(stream) => {
                let _ = catch_unwind(AssertUnwindSafe(|| handle(stream, &metrics)));
            }
            Err(error)
                if error
                    .raw_os_error()
                    .is_some_and(|e| FD_EXHAUSTED.contains(&e)) =>
            {
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(_) => {}
        }
    }
}

fn handle(mut stream: TcpStream, metrics: &Metrics) -> io::Result<()> {
    stream.set_read_timeout(Some(IO_TIMEOUT))?;
    stream.set_write_timeout(Some(IO_TIMEOUT))?;
    let response = match read_head(&mut stream)? {
        Some(head) => respond(&head, metrics),
        None => Response::text(431, "Request Header Fields Too Large", "head too large\n"),
    };
    stream.write_all(&response.bytes())?;
    stream.flush()?;
    drain_and_close(&mut stream);
    Ok(())
}

/// Ends the connection politely after a reply. Closing a socket that still
/// has unread request bytes makes Linux send a TCP RST, which can discard the
/// reply the client has not read yet (the 431 for an oversized head, or a 404
/// for a request with a body). So: half-close the write side (the reply is
/// followed by FIN), then read and discard what the client still sends, for
/// at most `MAX_DRAIN_BYTES` and `IO_TIMEOUT`, then close.
fn drain_and_close(stream: &mut TcpStream) {
    let _ = stream.shutdown(Shutdown::Write);
    let deadline = Instant::now() + IO_TIMEOUT;
    let mut drained = 0;
    let mut buf = [0u8; 4096];
    while drained < MAX_DRAIN_BYTES {
        let Some(left) = deadline.checked_duration_since(Instant::now()) else {
            break;
        };
        if left.is_zero() || stream.set_read_timeout(Some(left)).is_err() {
            break;
        }
        match stream.read(&mut buf) {
            Ok(0) | Err(_) => break,
            Ok(n) => drained += n,
        }
    }
}

/// Reads until the blank line that ends the head. `None` when the head is
/// larger than `MAX_HEAD_BYTES`.
fn read_head(stream: &mut TcpStream) -> io::Result<Option<Vec<u8>>> {
    let mut head = Vec::with_capacity(512);
    let mut buf = [0u8; 1024];
    loop {
        if head.windows(4).any(|w| w == b"\r\n\r\n") {
            return Ok(Some(head));
        }
        if head.len() > MAX_HEAD_BYTES {
            return Ok(None);
        }
        let n = stream.read(&mut buf)?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        head.extend_from_slice(&buf[..n]);
    }
}

struct Response {
    status: u16,
    reason: &'static str,
    content_type: &'static str,
    allow: Option<&'static str>,
    body: String,
}

impl Response {
    fn text(status: u16, reason: &'static str, body: &str) -> Self {
        Self {
            status,
            reason,
            content_type: "text/plain; charset=utf-8",
            allow: None,
            body: body.to_string(),
        }
    }

    fn bytes(&self) -> Vec<u8> {
        let mut head = format!(
            "HTTP/1.1 {} {}\r\ncontent-type: {}\r\ncontent-length: {}\r\ncache-control: no-store\r\nconnection: close\r\n",
            self.status,
            self.reason,
            self.content_type,
            self.body.len()
        );
        if let Some(allow) = self.allow {
            head.push_str(&format!("allow: {allow}\r\n"));
        }
        head.push_str("\r\n");
        let mut bytes = head.into_bytes();
        bytes.extend_from_slice(self.body.as_bytes());
        bytes
    }
}

/// `GET /metrics` only: other paths are 404, other methods 405.
fn respond(head: &[u8], metrics: &Metrics) -> Response {
    let line = head.split(|b| *b == b'\r').next().unwrap_or_default();
    let mut parts = line.split(|b| *b == b' ');
    let (Some(method), Some(target), Some(version)) = (parts.next(), parts.next(), parts.next())
    else {
        return Response::text(400, "Bad Request", "bad request\n");
    };
    if !version.starts_with(b"HTTP/1.") {
        return Response::text(400, "Bad Request", "bad request\n");
    }
    let path = target.split(|b| *b == b'?').next().unwrap_or_default();
    if path != b"/metrics" {
        return Response::text(404, "Not Found", "not found\n");
    }
    if method != b"GET" {
        let mut response = Response::text(405, "Method Not Allowed", "method not allowed\n");
        response.allow = Some("GET");
        return response;
    }
    Response {
        status: 200,
        reason: "OK",
        content_type: "text/plain; version=0.0.4; charset=utf-8",
        allow: None,
        body: metrics.render(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn exchange(address: SocketAddr, request: &[u8]) -> String {
        let mut stream = TcpStream::connect(address).unwrap();
        stream.write_all(request).unwrap();
        let mut out = String::new();
        stream.read_to_string(&mut out).unwrap();
        out
    }

    fn server() -> MetricsServer {
        MetricsServer::start("127.0.0.1:0".parse().unwrap(), Metrics::new("t")).unwrap()
    }

    #[test]
    fn serves_metrics_on_get() {
        let s = server();
        let out = exchange(s.address(), b"GET /metrics HTTP/1.1\r\nhost: x\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 200 OK\r\n"), "{out}");
        assert!(out.contains("content-type: text/plain; version=0.0.4"));
        assert!(out.contains("gatewayd_build_info{version=\"t\"} 1"));
    }

    #[test]
    fn other_methods_and_paths_are_refused() {
        let s = server();
        let post = exchange(s.address(), b"POST /metrics HTTP/1.1\r\n\r\n");
        assert!(post.starts_with("HTTP/1.1 405"), "{post}");
        assert!(post.contains("allow: GET\r\n"));
        let other = exchange(s.address(), b"GET /other HTTP/1.1\r\n\r\n");
        assert!(other.starts_with("HTTP/1.1 404"), "{other}");
    }

    #[test]
    fn oversized_heads_are_refused() {
        let s = server();
        let mut request = b"GET /metrics HTTP/1.1\r\nx: ".to_vec();
        request.extend(std::iter::repeat_n(b'a', 2 * MAX_HEAD_BYTES));
        let mut stream = TcpStream::connect(s.address()).unwrap();
        // The server replies after 8 KiB and drains the rest (see
        // `drain_and_close`), so the whole request is accepted and the 431
        // is not lost to a TCP reset. `let _` keeps the test from failing on
        // a write error if the peer does reset: the assert below catches it.
        let _ = stream.write_all(&request);
        let mut out = String::new();
        let _ = stream.read_to_string(&mut out);
        assert!(out.starts_with("HTTP/1.1 431"), "{out}");
    }

    #[test]
    fn a_silent_client_does_not_block_later_scrapes_for_long() {
        let s = server();
        let _silent = TcpStream::connect(s.address()).unwrap();
        let started = std::time::Instant::now();
        let out = exchange(s.address(), b"GET /metrics HTTP/1.1\r\n\r\n");
        assert!(out.starts_with("HTTP/1.1 200"), "{out}");
        // Bounded by the per-connection read timeout, with slack for slow CI.
        assert!(started.elapsed() < IO_TIMEOUT * 4);
    }

    #[test]
    fn busy_addresses_fail_at_start() {
        let s = server();
        let error = MetricsServer::start(s.address(), Metrics::new("t")).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::AddrInUse);
    }
}
