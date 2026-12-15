//! A one-thread plain HTTP/1.1 server, one connection at a time, with a
//! 2 s budget per connection: the `/metrics` endpoint on
//! `telemetry.metrics_address`, and in managed mode the readiness endpoint
//! on `health.address` (C3 spec §10.7). Only `GET` is served; what a path
//! answers comes from a handler.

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
/// Budget per scrape connection for reading the head and writing the reply
/// together (the drain after the reply has its own).
const IO_TIMEOUT: Duration = Duration::from_secs(2);
/// Most bytes read and discarded after a reply before the connection closes.
const MAX_DRAIN_BYTES: usize = 64 * 1024;
/// `EMFILE` and `ENFILE`: accept keeps failing until descriptors free up.
const FD_EXHAUSTED: [i32; 2] = [24, 23];

/// What a path answers.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Reply {
    pub status: u16,
    pub content_type: &'static str,
    pub body: String,
}

/// The routes: `Some` for a known path (served on `GET`, 405 otherwise),
/// `None` for 404. Called on the server thread; it must not block.
pub type Handler = Arc<dyn Fn(&str) -> Option<Reply> + Send + Sync>;

/// A running one-thread HTTP endpoint.
#[derive(Debug)]
pub struct HttpServer {
    address: SocketAddr,
}

impl HttpServer {
    /// Binds `address` now (so a busy address fails startup at once) and
    /// serves on a background thread named `thread`. Port 0 picks a free
    /// port; `address()` reports the one bound.
    pub fn start(address: SocketAddr, thread: &str, handler: Handler) -> io::Result<Self> {
        let listener = TcpListener::bind(address)?;
        let address = listener.local_addr()?;
        std::thread::Builder::new()
            .name(thread.into())
            .spawn(move || serve(listener, handler))?;
        Ok(Self { address })
    }

    pub fn address(&self) -> SocketAddr {
        self.address
    }
}

/// A running metrics endpoint.
#[derive(Debug)]
pub struct MetricsServer {
    server: HttpServer,
}

impl MetricsServer {
    /// `GET /metrics` on `address` (see `HttpServer::start`).
    pub fn start(address: SocketAddr, metrics: Arc<Metrics>) -> io::Result<Self> {
        let handler: Handler = Arc::new(move |path| {
            (path == "/metrics").then(|| Reply {
                status: 200,
                content_type: "text/plain; version=0.0.4; charset=utf-8",
                body: metrics.render(),
            })
        });
        Ok(Self {
            server: HttpServer::start(address, METRICS_THREAD, handler)?,
        })
    }

    pub fn address(&self) -> SocketAddr {
        self.server.address()
    }
}

fn serve(listener: TcpListener, handler: Handler) {
    for stream in listener.incoming() {
        match stream {
            // A bug in one request must not end the endpoint.
            Ok(stream) => {
                let _ = catch_unwind(AssertUnwindSafe(|| handle(stream, &handler)));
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

fn handle(mut stream: TcpStream, handler: &Handler) -> io::Result<()> {
    // One budget for reading the head and writing the reply. A timeout per
    // read() or write() restarts on every byte, so a client trickling bytes
    // could hold the only serving thread for hours.
    let deadline = Instant::now() + IO_TIMEOUT;
    let response = match read_head(&mut stream, deadline)? {
        Head::Complete(head) => respond(&head, handler),
        Head::BareLf => Response::text(400, "Bad Request", "bad request\n"),
        Head::TooLarge => {
            Response::text(431, "Request Header Fields Too Large", "head too large\n")
        }
    };
    write_all_by(&mut stream, &response.bytes(), deadline)?;
    drain_and_close(&mut stream);
    Ok(())
}

/// Time left until `deadline`; `TimedOut` once it has passed.
fn time_left(deadline: Instant) -> io::Result<Duration> {
    match deadline.checked_duration_since(Instant::now()) {
        Some(left) if !left.is_zero() => Ok(left),
        _ => Err(io::ErrorKind::TimedOut.into()),
    }
}

/// `write_all` within `deadline` in total, not per `write()` call.
fn write_all_by(stream: &mut TcpStream, mut bytes: &[u8], deadline: Instant) -> io::Result<()> {
    while !bytes.is_empty() {
        stream.set_write_timeout(Some(time_left(deadline)?))?;
        match stream.write(bytes) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => bytes = &bytes[n..],
            Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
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
        let Ok(left) = time_left(deadline) else {
            break;
        };
        if stream.set_read_timeout(Some(left)).is_err() {
            break;
        }
        match stream.read(&mut buf) {
            Ok(0) | Err(_) => break,
            Ok(n) => drained += n,
        }
    }
}

enum Head {
    Complete(Vec<u8>),
    /// A line ended in a bare LF: refused rather than guessed at.
    BareLf,
    /// Larger than `MAX_HEAD_BYTES`.
    TooLarge,
}

/// Reads until the blank line that ends the head, within `deadline` in
/// total.
fn read_head(stream: &mut TcpStream, deadline: Instant) -> io::Result<Head> {
    let mut head = Vec::with_capacity(512);
    let mut buf = [0u8; 1024];
    loop {
        if let Some(end) = head_end(&head) {
            return Ok(if end {
                Head::Complete(head)
            } else {
                Head::BareLf
            });
        }
        if head.len() > MAX_HEAD_BYTES {
            return Ok(Head::TooLarge);
        }
        stream.set_read_timeout(Some(time_left(deadline)?))?;
        let n = stream.read(&mut buf)?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        head.extend_from_slice(&buf[..n]);
    }
}

/// `Some(true)` once `head` holds a CRLF blank line, `Some(false)` as soon
/// as a line ends in a bare LF, `None` while more bytes are needed.
fn head_end(head: &[u8]) -> Option<bool> {
    for (i, _) in head.iter().enumerate().filter(|(_, b)| **b == b'\n') {
        if i == 0 || head[i - 1] != b'\r' {
            return Some(false);
        }
        if head[i + 1..].starts_with(b"\r\n") {
            return Some(true);
        }
    }
    None
}

struct Response {
    status: u16,
    reason: &'static str,
    content_type: &'static str,
    allow: Option<&'static str>,
    body: String,
}

/// Reason phrases of the statuses a handler returns.
fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        404 => "Not Found",
        500 => "Internal Server Error",
        503 => "Service Unavailable",
        _ => "Unknown",
    }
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

    fn of(reply: Reply) -> Self {
        Self {
            status: reply.status,
            reason: reason(reply.status),
            content_type: reply.content_type,
            allow: None,
            body: reply.body,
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

/// `GET` on the handler's paths: other paths are 404, other methods 405.
fn respond(head: &[u8], handler: &Handler) -> Response {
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
    let Some(reply) = std::str::from_utf8(path)
        .ok()
        .and_then(|path| handler(path))
    else {
        return Response::text(404, "Not Found", "not found\n");
    };
    if method != b"GET" {
        let mut response = Response::text(405, "Method Not Allowed", "method not allowed\n");
        response.allow = Some("GET");
        return response;
    }
    Response::of(reply)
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
    fn a_trickling_client_is_cut_off_after_the_connection_budget() {
        let s = server();
        let mut trickler = TcpStream::connect(s.address()).unwrap();
        let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let stopped = Arc::clone(&stop);
        // One byte every 500 ms, never a blank line: each read() returns
        // well within IO_TIMEOUT, so only a per-connection budget ends it.
        let feeder = std::thread::spawn(move || {
            while !stopped.load(std::sync::atomic::Ordering::Relaxed) {
                if trickler.write_all(b"x").is_err() {
                    break;
                }
                std::thread::sleep(Duration::from_millis(500));
            }
        });
        std::thread::sleep(Duration::from_millis(200)); // the trickler is served first
        let started = Instant::now();
        let mut scrape = TcpStream::connect(s.address()).unwrap();
        // The scraper gives up after the bound, so a regression fails here
        // instead of hanging the test run.
        scrape.set_read_timeout(Some(IO_TIMEOUT * 3)).unwrap();
        scrape.write_all(b"GET /metrics HTTP/1.1\r\n\r\n").unwrap();
        let mut out = String::new();
        let read = scrape.read_to_string(&mut out);
        let waited = started.elapsed();
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        feeder.join().unwrap();
        assert!(
            read.is_ok(),
            "scrape got no reply within {waited:?}: {read:?}"
        );
        assert!(out.starts_with("HTTP/1.1 200"), "{out}");
        assert!(waited < IO_TIMEOUT * 3, "scrape waited {waited:?}");
    }

    #[test]
    fn bare_lf_heads_get_400_at_once() {
        let s = server();
        let started = Instant::now();
        let out = exchange(s.address(), b"GET /metrics HTTP/1.1\n\n");
        assert!(out.starts_with("HTTP/1.1 400"), "{out}");
        // Not after the read timeout: the head ended at the bare blank line.
        assert!(started.elapsed() < IO_TIMEOUT, "{:?}", started.elapsed());
    }

    #[test]
    fn a_handler_serves_its_own_paths_with_its_status() {
        let handler: Handler = Arc::new(|path| match path {
            "/health/ready" => Some(Reply {
                status: 503,
                content_type: "application/json",
                body: r#"{"ready":false}"#.into(),
            }),
            "/health/live" => Some(Reply {
                status: 200,
                content_type: "application/json",
                body: r#"{"live":true}"#.into(),
            }),
            _ => None,
        });
        let s = HttpServer::start("127.0.0.1:0".parse().unwrap(), "health", handler).unwrap();
        let ready = exchange(s.address(), b"GET /health/ready HTTP/1.1\r\n\r\n");
        assert!(
            ready.starts_with("HTTP/1.1 503 Service Unavailable\r\n"),
            "{ready}"
        );
        assert!(ready.contains("content-type: application/json\r\n"));
        assert!(ready.ends_with(r#"{"ready":false}"#));
        let live = exchange(s.address(), b"GET /health/live?x=1 HTTP/1.1\r\n\r\n");
        assert!(live.starts_with("HTTP/1.1 200 OK\r\n"), "{live}");
        let post = exchange(s.address(), b"POST /health/ready HTTP/1.1\r\n\r\n");
        assert!(post.starts_with("HTTP/1.1 405"), "{post}");
        let other = exchange(s.address(), b"GET /metrics HTTP/1.1\r\n\r\n");
        assert!(other.starts_with("HTTP/1.1 404"), "{other}");
    }

    #[test]
    fn busy_addresses_fail_at_start() {
        let s = server();
        let error = MetricsServer::start(s.address(), Metrics::new("t")).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::AddrInUse);
    }
}
