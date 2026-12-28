//! The real prober (spec §3): one fresh connection per probe through
//! Pingora's connectors, never the proxy's upstream pool, never DNS.
//! - TCP probe: connect, plus a verified TLS handshake on a TLS backend.
//! - HTTP/1.1 probe: the request is written and the head read on the raw
//!   stream, so the 8 KiB head cap holds (Pingora's HTTP/1 client accepts
//!   1 MiB); `Connection: close`, body never read.
//! - HTTP/2 probe: Pingora's h2 client (ALPN h2 over TLS, prior-knowledge
//!   h2c in plaintext); the head is bounded by h2's header-list limit.
//!
//! Certificate and hostname verification are always on: a non-empty SNI
//! turns them on, and `ca` sets the trust roots for this connect. An empty
//! `server_name` (Pingora would then verify nothing) is refused as `tls`.
//!
//! The `active.path` pattern allows `<`, `>` and `` ` ``, which the `http`
//! crate refuses in a URI (so in an h2 `:path`). Both protocols send them
//! percent-encoded (`%3C`, `%3E`, `%60`), which RFC 3986 requires anyway
//! and servers decode to the same path, so an `HTTP1` and an `HTTP2`
//! backend probe the same target.

use std::borrow::Cow;

use async_trait::async_trait;
use pingora::connectors::TransportConnector;
use pingora::connectors::http::Connector;
use pingora::http::RequestHeader;
use pingora::protocols::ALPN;
use pingora::upstreams::peer::HttpPeer;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};

use super::Cause;
use super::registry::{ProbeTarget, Prober};

/// Most response-head bytes an HTTP/1.1 probe reads.
pub const MAX_PROBE_HEAD_BYTES: usize = 8 * 1024;
const USER_AGENT: &str = concat!("zaaf-gracia-health/", env!("CARGO_PKG_VERSION"));

/// Probes over Pingora's connectors, owned by the `upstream-health` thread.
pub struct PingoraProber {
    transport: TransportConnector,
    http: Connector,
}

impl PingoraProber {
    pub fn new() -> Self {
        Self {
            transport: TransportConnector::new(None),
            http: Connector::new(None),
        }
    }

    async fn http1(&self, peer: &HttpPeer, target: &ProbeTarget, path: &str) -> Result<(), Cause> {
        let mut stream = self
            .transport
            .new_stream(peer)
            .await
            .map_err(|e| connect_cause(&e))?;
        let request = format!(
            "GET {} HTTP/1.1\r\nHost: {}\r\nUser-Agent: {USER_AGENT}\r\nConnection: close\r\n\r\n",
            request_target(path),
            target.host
        );
        stream
            .write_all(request.as_bytes())
            .await
            .map_err(|_| Cause::Connect)?;
        stream.flush().await.map_err(|_| Cause::Connect)?;
        let status = read_status(&mut stream).await?;
        in_range(status, target.status)
    }

    async fn http2(&self, peer: &HttpPeer, target: &ProbeTarget, path: &str) -> Result<(), Cause> {
        let (mut session, _) = self
            .http
            .get_http_session(peer)
            .await
            .map_err(|e| connect_cause(&e))?;
        // The request cannot fail to build for any `path` or `host` the
        // schema accepts (tested for every allowed byte). Should it, that is
        // not the upstream's answer, so it is not `status`.
        let mut request = RequestHeader::build("GET", request_target(path).as_bytes(), None)
            .map_err(|_| Cause::Connect)?;
        // h2: the `Host` header becomes `:authority`.
        request
            .insert_header("host", target.host.as_str())
            .map_err(|_| Cause::Connect)?;
        request
            .insert_header("user-agent", USER_AGENT)
            .map_err(|_| Cause::Connect)?;
        session
            .write_request_header(Box::new(request))
            .await
            .map_err(|_| Cause::Connect)?;
        session
            .finish_request_body()
            .await
            .map_err(|_| Cause::Connect)?;
        session
            .read_response_header()
            .await
            .map_err(|_| Cause::Connect)?;
        let status = session
            .response_header()
            .map(|r| r.status.as_u16())
            .ok_or(Cause::Status)?;
        in_range(status, target.status)
    }
}

impl Default for PingoraProber {
    fn default() -> Self {
        Self::new()
    }
}

#[async_trait]
impl Prober for PingoraProber {
    async fn probe(&self, target: &ProbeTarget) -> Result<(), Cause> {
        // Compile never yields an empty name on a TLS backend; refuse one
        // here rather than connect with verification off.
        if target.server_name.as_deref() == Some("") {
            return Err(Cause::Tls);
        }
        let peer = peer(target);
        match (&target.path, target.http2) {
            (None, _) => self
                .transport
                .new_stream(&peer)
                .await
                .map(drop)
                .map_err(|e| connect_cause(&e)),
            (Some(path), false) => self.http1(&peer, target, path).await,
            (Some(path), true) => self.http2(&peer, target, path).await,
        }
    }
}

fn peer(target: &ProbeTarget) -> HttpPeer {
    let sni = target.server_name.clone().unwrap_or_default();
    let mut peer = HttpPeer::new(target.address, target.server_name.is_some(), sni);
    // Connect and TLS time out as `timeout` (cause `timeout` either way).
    // No read or write timeout: the scheduler's `timeout_ms` bounds the
    // whole probe, so a hanging head is `timeout`, never a read error.
    peer.options.connection_timeout = Some(target.timeout);
    peer.options.total_connection_timeout = Some(target.timeout);
    peer.options.ca = target.ca.clone();
    peer.options.alpn = if target.http2 { ALPN::H2 } else { ALPN::H1 };
    peer
}

/// The request target as sent: `<`, `>` and `` ` `` percent-encoded, the
/// only bytes of the `active.path` pattern that a URI may not carry raw.
fn request_target(path: &str) -> Cow<'_, str> {
    if !path.contains(['<', '>', '`']) {
        return Cow::Borrowed(path);
    }
    let mut encoded = String::with_capacity(path.len() + 8);
    for c in path.chars() {
        match c {
            '<' => encoded.push_str("%3C"),
            '>' => encoded.push_str("%3E"),
            '`' => encoded.push_str("%60"),
            c => encoded.push(c),
        }
    }
    Cow::Owned(encoded)
}

/// The probe `cause` of a failure to get a connection.
fn connect_cause(error: &pingora::Error) -> Cause {
    use pingora::ErrorType::*;
    match error.etype() {
        TLSHandshakeFailure | InvalidCert | HandshakeError | TLSWantX509Lookup => Cause::Tls,
        TLSHandshakeTimedout | ConnectTimedout => Cause::Timeout,
        _ => Cause::Connect,
    }
}

fn in_range(status: u16, (min, max): (u16, u16)) -> Result<(), Cause> {
    if (min..=max).contains(&status) {
        Ok(())
    } else {
        Err(Cause::Status)
    }
}

/// Reads the final HTTP/1.x response head and returns its status. Interim
/// `1xx` heads (other than `101`, which is final) are skipped; every head
/// read counts against one `MAX_PROBE_HEAD_BYTES` budget. A head that does
/// not end within it, or a bad status line, is `Status`; a connection that
/// ends first is `Connect`. A head may end in `CRLF CRLF` or bare `LF LF`.
async fn read_status<R: AsyncRead + Unpin>(reader: &mut R) -> Result<u16, Cause> {
    let mut head = Vec::with_capacity(1024);
    let mut skipped = 0;
    let mut buf = [0u8; 1024];
    loop {
        if let Some((end, terminator)) = head_end(&head) {
            let status = parse_status_line(&head[..end]).ok_or(Cause::Status)?;
            if (100..200).contains(&status) && status != 101 {
                head.drain(..end + terminator);
                skipped += end + terminator;
                continue;
            }
            return Ok(status);
        }
        let used = skipped + head.len();
        if used >= MAX_PROBE_HEAD_BYTES {
            return Err(Cause::Status);
        }
        let room = (MAX_PROBE_HEAD_BYTES - used).min(buf.len());
        let read = reader
            .read(&mut buf[..room])
            .await
            .map_err(|_| Cause::Connect)?;
        if read == 0 {
            return Err(Cause::Connect);
        }
        head.extend_from_slice(&buf[..read]);
    }
}

/// Where the first head in `bytes` ends: `(offset, terminator length)`.
fn head_end(bytes: &[u8]) -> Option<(usize, usize)> {
    let crlf = bytes.windows(4).position(|w| w == b"\r\n\r\n");
    let lf = bytes.windows(2).position(|w| w == b"\n\n");
    match (crlf, lf) {
        (Some(c), Some(l)) if l < c => Some((l, 2)),
        (Some(c), _) => Some((c, 4)),
        (None, Some(l)) => Some((l, 2)),
        (None, None) => None,
    }
}

/// `HTTP/1.x SSS ...` to `SSS` (100 to 599).
fn parse_status_line(head: &[u8]) -> Option<u16> {
    let line = head.split(|&b| b == b'\r' || b == b'\n').next()?;
    let line = std::str::from_utf8(line).ok()?;
    let mut parts = line.splitn(3, ' ');
    let version = parts.next()?;
    if version != "HTTP/1.1" && version != "HTTP/1.0" {
        return None;
    }
    let code = parts.next()?;
    if code.len() != 3 {
        return None;
    }
    code.parse::<u16>().ok().filter(|c| (100..=599).contains(c))
}

#[cfg(test)]
mod tests {
    use std::io::{Read, Write};
    use std::net::{SocketAddr, TcpListener};
    use std::time::Duration;

    use pingora::upstreams::peer::Peer;

    use super::*;
    use crate::tls::CaBundle;

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
    }

    fn target(address: SocketAddr, path: Option<&str>, status: (u16, u16)) -> ProbeTarget {
        ProbeTarget {
            backend: "api".into(),
            address,
            server_name: None,
            ca: None,
            http2: false,
            path: path.map(str::to_string),
            host: "api.internal".into(),
            status,
            interval: Duration::from_secs(1),
            timeout: Duration::from_secs(2),
        }
    }

    fn probe(target: ProbeTarget) -> Result<(), Cause> {
        runtime().block_on(async move { PingoraProber::new().probe(&target).await })
    }

    /// Accepts one connection, reads a request head, answers `reply`, then
    /// checks that the client closes the connection. Returns the request.
    fn serve_once(reply: &'static [u8]) -> (SocketAddr, std::thread::JoinHandle<String>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let server = std::thread::spawn(move || {
            let (mut conn, _) = listener.accept().unwrap();
            conn.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            while !seen.windows(4).any(|w| w == b"\r\n\r\n") {
                let n = conn.read(&mut buf).unwrap();
                assert!(n > 0, "the probe closed before sending its request");
                seen.extend_from_slice(&buf[..n]);
            }
            conn.write_all(reply).unwrap();
            match conn.read(&mut buf) {
                Ok(0) | Err(_) => {}
                Ok(n) => panic!("unexpected {n} more bytes from the probe"),
            }
            String::from_utf8(seen).unwrap()
        });
        (address, server)
    }

    #[test]
    fn status_lines_are_parsed_strictly() {
        assert_eq!(parse_status_line(b"HTTP/1.1 204 No Content"), Some(204));
        assert_eq!(parse_status_line(b"HTTP/1.0 503"), Some(503));
        for bad in [
            &b"HTTP/2 200 OK"[..],
            b"HTTP/1.1 20 OK",
            b"HTTP/1.1 2000 OK",
            b"HTTP/1.1 600 Nope",
            b"HTTP/1.1 099 Nope",
            b"ICY 200 OK",
            b"",
            b"HTTP/1.1 abc",
        ] {
            assert_eq!(
                parse_status_line(bad),
                None,
                "{:?}",
                String::from_utf8_lossy(bad)
            );
        }
    }

    #[test]
    fn a_response_head_is_read_up_to_8_kib() {
        runtime().block_on(async {
            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server
                .write_all(b"HTTP/1.1 200 OK\r\nx: y\r\n")
                .await
                .unwrap();
            server.write_all(b"\r\nbody never read").await.unwrap();
            assert_eq!(read_status(&mut client).await, Ok(200));

            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            let mut exact = b"HTTP/1.1 200 OK\r\n".to_vec();
            exact.resize(MAX_PROBE_HEAD_BYTES - 4, b'a');
            exact.extend_from_slice(b"\r\n\r\n");
            server.write_all(&exact).await.unwrap();
            assert_eq!(
                read_status(&mut client).await,
                Ok(200),
                "exactly 8 KiB is fine"
            );

            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            let mut big = b"HTTP/1.1 200 OK\r\n".to_vec();
            big.resize(MAX_PROBE_HEAD_BYTES + 10, b'a');
            server.write_all(&big).await.unwrap();
            assert_eq!(read_status(&mut client).await, Err(Cause::Status));

            let (mut client, server) = tokio::io::duplex(1024);
            drop(server);
            assert_eq!(read_status(&mut client).await, Err(Cause::Connect));
        });
    }

    #[test]
    fn an_http1_probe_sends_get_with_host_and_user_agent_and_checks_the_status() {
        let reply: &'static [u8] = b"HTTP/1.1 503 Service Unavailable\r\ncontent-length: 0\r\n\r\n";
        let (address, server) = serve_once(reply);
        assert_eq!(
            probe(target(address, Some("/healthz?full=1"), (200, 399))),
            Err(Cause::Status)
        );
        let request = server.join().unwrap();
        assert!(
            request.starts_with("GET /healthz?full=1 HTTP/1.1\r\n"),
            "{request}"
        );
        assert!(request.contains("\r\nHost: api.internal\r\n"), "{request}");
        assert!(
            request.contains(&format!(
                "\r\nUser-Agent: zaaf-gracia-health/{}\r\n",
                env!("CARGO_PKG_VERSION")
            )),
            "{request}"
        );
        assert!(request.contains("\r\nConnection: close\r\n"), "{request}");

        let (address, server) = serve_once(reply);
        assert_eq!(probe(target(address, Some("/healthz"), (500, 599))), Ok(()));
        server.join().unwrap();
    }

    #[test]
    fn every_path_the_schema_accepts_builds_an_http2_request() {
        // The `active.path` pattern: `/` then `[!-"$-~]`, so every visible
        // ASCII byte but `#`.
        for byte in (b'!'..=b'~').filter(|b| *b != b'#') {
            let path = format!("/a{}b", byte as char);
            let wire = request_target(&path);
            assert!(
                RequestHeader::build("GET", wire.as_bytes(), None).is_ok(),
                "{path} as {wire}"
            );
        }
        assert_eq!(request_target("/h?x=<a>`"), "/h?x=%3Ca%3E%60");
        assert_eq!(request_target("/healthz?full=1"), "/healthz?full=1");
    }

    #[test]
    fn an_http1_probe_sends_the_same_encoded_path() {
        let (address, server) = serve_once(b"HTTP/1.1 200 OK\r\ncontent-length: 0\r\n\r\n");
        assert_eq!(
            probe(target(address, Some("/h?x=<a>`"), (200, 399))),
            Ok(())
        );
        let request = server.join().unwrap();
        assert!(
            request.starts_with("GET /h?x=%3Ca%3E%60 HTTP/1.1\r\n"),
            "{request}"
        );
    }

    #[test]
    fn interim_heads_are_skipped_within_the_same_8_kib() {
        runtime().block_on(async {
            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server
                .write_all(b"HTTP/1.1 103 Early Hints\r\nlink: </a>\r\n\r\nHTTP/1.1 503 No\r\n\r\n")
                .await
                .unwrap();
            assert_eq!(read_status(&mut client).await, Ok(503));

            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server
                .write_all(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n\r\n")
                .await
                .unwrap();
            assert_eq!(read_status(&mut client).await, Ok(200));

            // 101 is final: nothing follows it on this connection.
            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server
                .write_all(b"HTTP/1.1 101 Switching\r\n\r\nHTTP/1.1 200 OK\r\n\r\n")
                .await
                .unwrap();
            assert_eq!(read_status(&mut client).await, Ok(101));

            // The cap covers every head read, interim ones included.
            let mut interim = b"HTTP/1.1 103 Early Hints\r\n".to_vec();
            interim.resize(MAX_PROBE_HEAD_BYTES / 2 - 4, b'a');
            interim.extend_from_slice(b"\r\n\r\n");
            let mut last = b"HTTP/1.1 200 OK\r\n".to_vec();
            last.resize(MAX_PROBE_HEAD_BYTES / 2 - 4, b'a');
            last.extend_from_slice(b"\r\n\r\n");
            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server.write_all(&interim).await.unwrap();
            server.write_all(&last).await.unwrap();
            assert_eq!(read_status(&mut client).await, Ok(200), "8 KiB in all");
            let mut longer = interim[..interim.len() - 4].to_vec();
            longer.extend_from_slice(b"a\r\n\r\n");
            let (mut client, mut server) = tokio::io::duplex(64 * 1024);
            server.write_all(&longer).await.unwrap();
            server.write_all(&last).await.unwrap();
            assert_eq!(read_status(&mut client).await, Err(Cause::Status));
        });
    }

    #[test]
    fn a_head_ending_in_bare_line_feeds_is_read() {
        runtime().block_on(async {
            let (mut client, mut server) = tokio::io::duplex(1024);
            server
                .write_all(b"HTTP/1.1 204 OK\nx: y\n\n")
                .await
                .unwrap();
            drop(server);
            assert_eq!(read_status(&mut client).await, Ok(204));
        });
    }

    #[test]
    fn a_tls_probe_peer_always_verifies_the_server_name() {
        let address: SocketAddr = "127.0.0.1:443".parse().unwrap();
        let ca: CaBundle = std::sync::Arc::new(Vec::new().into_boxed_slice());
        let mut tls = target(address, Some("/h"), (200, 399));
        tls.server_name = Some("api.internal".into());
        tls.ca = Some(ca.clone());
        tls.http2 = true;
        let p = peer(&tls);
        assert!(p.tls());
        assert_eq!(p.sni(), "api.internal");
        assert!(p.options.verify_cert && p.options.verify_hostname);
        assert!(std::sync::Arc::ptr_eq(p.options.ca.as_ref().unwrap(), &ca));
        assert_eq!(p.options.connection_timeout, Some(tls.timeout));
        assert_eq!(p.options.total_connection_timeout, Some(tls.timeout));
        assert_eq!(p.options.read_timeout, None);
        assert_eq!(p.options.alpn, ALPN::H2);

        tls.http2 = false;
        tls.ca = None;
        let p = peer(&tls);
        assert!(p.tls() && p.options.verify_cert && p.options.verify_hostname);
        assert!(p.options.ca.is_none(), "the system trust store");
        assert_eq!(p.options.alpn, ALPN::H1);

        let plain = peer(&target(address, None, (200, 399)));
        assert!(!plain.tls());
    }

    #[test]
    fn an_empty_server_name_is_refused_before_connecting() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let mut t = target(listener.local_addr().unwrap(), None, (200, 399));
        // Pingora turns verification off for an empty SNI.
        t.server_name = Some(String::new());
        assert_eq!(probe(t), Err(Cause::Tls));
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock,
            "no connection was opened"
        );
    }

    #[test]
    fn a_tcp_probe_succeeds_on_connect_and_fails_on_refusal() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let open = listener.local_addr().unwrap();
        assert_eq!(probe(target(open, None, (200, 399))), Ok(()));
        // Port 1 is outside the ephemeral range every test listener binds
        // from, so no test running in parallel can be listening there.
        // Dropping the listener above and probing its port again would let a
        // parallel test take that port and accept the probe.
        let refused: SocketAddr = "127.0.0.1:1".parse().unwrap();
        assert_eq!(
            probe(target(refused, None, (200, 399))),
            Err(Cause::Connect)
        );
    }
}
