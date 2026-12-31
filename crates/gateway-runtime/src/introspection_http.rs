//! The HTTPS transport of an `introspection` policy: one POST per call through
//! Pingora's client (OpenSSL, certificate and host name verification on), to
//! the one configured endpoint.
//!
//! What it never does: follow a redirect (a 3xx is a failure), read more than
//! `MAX_RESPONSE_BYTES` of a body, accept a response that is not HTTP 200
//! with an `application/json` content type, send the credential anywhere but
//! the configured endpoint, or print the token or the credential. A session is
//! used once and dropped (no connection reuse).

use std::net::{SocketAddr, ToSocketAddrs};
use std::sync::Arc;
use std::time::Duration;

use async_trait::async_trait;
use bytes::Bytes;
use gateway_config::{IntrospectionClientAuth, IntrospectionPolicy, JwksUrl, Problem, Secret};
use gateway_policy::MAX_RESPONSE_BYTES;
use http::HeaderValue;
use pingora::connectors::http::Connector;
use pingora::http::RequestHeader;
use pingora::protocols::{ALPN, Digest};
use pingora::upstreams::peer::HttpPeer;
use tokio::sync::Semaphore;

use crate::introspection::{CallError, Transport};
use crate::tls::CaBundle;

/// The transport of one policy. Problems with the `ca_file` itself are reported
/// by `tls::read_ca_bundle`, before a transport is built.
pub struct HttpsTransport {
    connector: Connector,
    url: JwksUrl,
    ca: Option<CaBundle>,
    /// The whole value of the `Authorization` header (`Basic ...` or
    /// `Bearer ...`), built once and marked sensitive. A call clones it (a
    /// reference-counted buffer, no new copy of the secret); the buffer is a
    /// `Secret`, wiped when the last clone is dropped, and never printed.
    authorization: HeaderValue,
    socket_timeout: Duration,
    /// One slot per call that may be inside a blocking name lookup. A lookup
    /// cannot be cancelled: the slot is returned only when it ends, so
    /// stalled lookups cannot take more than `max_in_flight` blocking threads.
    lookups: Arc<Semaphore>,
}

/// The buffer behind the `Authorization` value: a `Secret`, so it is wiped when
/// the last clone of the header value is dropped.
struct Wiped(Secret);

impl AsRef<[u8]> for Wiped {
    fn as_ref(&self) -> &[u8] {
        self.0.expose()
    }
}

impl std::fmt::Debug for HttpsTransport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("HttpsTransport")
            .field("host", &self.url.host)
            .field("port", &self.url.port)
            .field("custom_ca", &self.ca.is_some())
            .finish_non_exhaustive()
    }
}

impl HttpsTransport {
    /// `url` is `parse_jwks_url(endpoint)`, `ca` the parsed `ca_file`, and
    /// `credential` the value of the client secret or bearer token.
    pub fn new(
        policy: &IntrospectionPolicy,
        url: JwksUrl,
        ca: Option<CaBundle>,
        credential: &[u8],
        pointer: &str,
    ) -> Result<Self, Problem> {
        let unusable = || {
            Problem::new(
                gateway_config::codes::INVALID_VALUE,
                format!("{pointer}/client_auth"),
                "the credential is not usable in an Authorization header",
            )
        };
        let value = authorization_value(&policy.client_auth, credential).ok_or_else(unusable)?;
        let mut authorization = HeaderValue::from_maybe_shared(Bytes::from_owner(Wiped(value)))
            .map_err(|_| unusable())?;
        authorization.set_sensitive(true);
        Ok(Self {
            connector: Connector::new(None),
            url,
            ca,
            authorization,
            socket_timeout: Duration::from_millis(policy.timeout_ms()),
            lookups: Arc::new(Semaphore::new(policy.max_in_flight() as usize)),
        })
    }

    async fn resolve(&self) -> Result<Vec<SocketAddr>, CallError> {
        let slot = Arc::clone(&self.lookups)
            .try_acquire_owned()
            .map_err(|_| CallError::Dns)?;
        let (host, port) = (self.url.host.clone(), self.url.port);
        tokio::task::spawn_blocking(move || {
            let _slot = slot;
            (host.as_str(), port)
                .to_socket_addrs()
                .map(|addresses| addresses.collect::<Vec<_>>())
        })
        .await
        .map_err(|_| CallError::Dns)?
        .map_err(|_| CallError::Dns)
    }

    async fn call(&self, address: SocketAddr, token: &str) -> Result<Vec<u8>, Failure> {
        // A non-empty SNI is what makes Pingora verify the certificate chain
        // and the host name; `parse_jwks_url` guarantees a DNS host.
        let mut peer = HttpPeer::new(address, true, self.url.host.clone());
        peer.options.connection_timeout = Some(self.socket_timeout);
        peer.options.read_timeout = Some(self.socket_timeout);
        peer.options.write_timeout = Some(self.socket_timeout);
        peer.options.alpn = ALPN::H1;
        // A configured bundle replaces the system store for this connection: Pingora
        // 0.9.1 (`connectors/tls/boringssl_openssl/mod.rs`, where `get_ca()` is read)
        // verifies against a new, empty store filled with only these certificates.
        // Re-check that when Pingora is upgraded.
        if let Some(ca) = &self.ca {
            peer.options.ca = Some(Arc::clone(ca));
        }
        let (mut session, _) = self.connector.get_http_session(&peer).await.map_err(|e| {
            Failure::Connect(match e.etype() {
                pingora::ErrorType::TLSHandshakeFailure
                | pingora::ErrorType::InvalidCert
                | pingora::ErrorType::HandshakeError => CallError::Tls,
                _ => CallError::Connect,
            })
        })?;
        // Pingora's client accepts TLS 1.0 and has no setting for a floor, so the version
        // is checked here, before the request (and the credential in it) is written. The
        // version is the connection's own: a session is never reused, so this is a new
        // handshake each time.
        if !connection_may_carry_the_credential(session.digest()) {
            return Err(Failure::Connect(CallError::Tls));
        }
        let io = |_| Failure::Final(CallError::Io);
        let body = form_body(token);
        let mut request =
            RequestHeader::build("POST", self.url.path_and_query.as_bytes(), None).map_err(io)?;
        let host = if self.url.port == 443 {
            self.url.host.clone()
        } else {
            format!("{}:{}", self.url.host, self.url.port)
        };
        request.insert_header("host", host).map_err(io)?;
        request
            .insert_header("accept", "application/json")
            .map_err(io)?;
        request
            .insert_header("content-type", "application/x-www-form-urlencoded")
            .map_err(io)?;
        request
            .insert_header("content-length", body.len().to_string())
            .map_err(io)?;
        request
            .insert_header("user-agent", "zaaf-gracia-gatewayd")
            .map_err(io)?;
        request
            .insert_header("authorization", self.authorization.clone())
            .map_err(io)?;
        session
            .write_request_header(Box::new(request))
            .await
            .map_err(io)?;
        session
            .write_request_body(Bytes::from(body), true)
            .await
            .map_err(io)?;
        session.finish_request_body().await.map_err(io)?;
        session.read_response_header().await.map_err(io)?;
        let head = session
            .response_header()
            .ok_or(Failure::Final(CallError::Io))?;
        match head.status.as_u16() {
            200 => {}
            300..=399 => return Err(Failure::Final(CallError::Redirect)),
            _ => return Err(Failure::Final(CallError::Status)),
        }
        let json = head
            .headers
            .get("content-type")
            .and_then(|v| v.to_str().ok())
            .is_some_and(is_json_media_type);
        if !json {
            return Err(Failure::Final(CallError::ContentType));
        }
        let mut out = Vec::new();
        while let Some(chunk) = session.read_response_body().await.map_err(io)? {
            // The cap is checked while reading: a body of any size is never
            // held, only the bytes up to the cap.
            if out.len() + chunk.len() > MAX_RESPONSE_BYTES {
                return Err(Failure::Final(CallError::TooLarge));
            }
            out.extend_from_slice(&chunk);
        }
        Ok(out)
    }
}

/// Whether the credential may be sent over the connection described by `digest`: it
/// must have negotiated TLS 1.2 or 1.3 (as OpenSSL names them). A connection without
/// a TLS digest, or with a version of another name, is refused.
fn connection_may_carry_the_credential(digest: Option<&Digest>) -> bool {
    digest
        .and_then(|digest| digest.ssl_digest.as_ref())
        .is_some_and(|tls| matches!(tls.version.as_ref(), "TLSv1.2" | "TLSv1.3"))
}

/// A failure that tries the next address, or one that ends the call.
enum Failure {
    Connect(CallError),
    Final(CallError),
}

#[async_trait]
impl Transport for HttpsTransport {
    async fn introspect(&self, token: &str) -> Result<Vec<u8>, CallError> {
        let addresses = self.resolve().await?;
        let mut last = CallError::Dns;
        for address in addresses {
            match self.call(address, token).await {
                Ok(body) => return Ok(body),
                // Not connected (refused, unreachable, TLS refused): try the next address.
                Err(Failure::Connect(error)) => last = error,
                Err(Failure::Final(error)) => return Err(error),
            }
        }
        Err(last)
    }

    #[cfg(test)]
    fn authorization_header(&self) -> Option<Vec<u8>> {
        Some(self.authorization.as_bytes().to_vec())
    }
}

/// `application/json`, with or without parameters, any case.
fn is_json_media_type(value: &str) -> bool {
    value
        .split(';')
        .next()
        .is_some_and(|media| media.trim().eq_ignore_ascii_case("application/json"))
}

/// `token=<token>&token_type_hint=access_token` (RFC 7662 section 2.1).
/// The token is `b64token` (the gate guarantees it), so only `+` and `/`
/// and `=` need encoding.
fn form_body(token: &str) -> Vec<u8> {
    let mut body = b"token=".to_vec();
    form_encode(token.as_bytes(), &mut body);
    body.extend_from_slice(b"&token_type_hint=access_token");
    body
}

/// `application/x-www-form-urlencoded` (RFC 6749 appendix B): everything but
/// `A-Za-z0-9*-._` is `%XX`, a space is `+`.
fn form_encode(bytes: &[u8], out: &mut Vec<u8>) {
    for &b in bytes {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'*' | b'-' | b'.' | b'_' => out.push(b),
            b' ' => out.push(b'+'),
            _ => {
                out.push(b'%');
                out.push(b"0123456789ABCDEF"[(b >> 4) as usize]);
                out.push(b"0123456789ABCDEF"[(b & 15) as usize]);
            }
        }
    }
}

/// The `Authorization` header value of the call, or `None` when the credential
/// cannot be one. `client_secret_basic`: `Basic base64(urlencode(id) ":"
/// urlencode(secret))` (RFC 6749 section 2.3.1). `bearer`: `Bearer <token>`,
/// the token being visible ASCII.
fn authorization_value(auth: &IntrospectionClientAuth, credential: &[u8]) -> Option<Secret> {
    match auth {
        IntrospectionClientAuth::ClientSecretBasic { client_id, .. } => {
            // Both buffers are sized up front, so that growing them never leaves a
            // copy of the secret behind in a freed buffer; the base64 text is
            // wiped before it is dropped.
            let mut pair = Vec::with_capacity(3 * (client_id.len() + credential.len()) + 1);
            form_encode(client_id.as_bytes(), &mut pair);
            pair.push(b':');
            form_encode(credential, &mut pair);
            let encoded = openssl::base64::encode_block(&pair);
            gateway_config::wipe(&mut pair);
            let mut value = Vec::with_capacity("Basic ".len() + encoded.len());
            value.extend_from_slice(b"Basic ");
            let mut encoded = encoded.into_bytes();
            value.extend_from_slice(&encoded);
            gateway_config::wipe(&mut encoded);
            Some(Secret::new(value))
        }
        IntrospectionClientAuth::Bearer { .. } => {
            let visible =
                !credential.is_empty() && credential.iter().all(|b| (b'!'..=b'~').contains(b));
            visible.then(|| {
                let mut value = Vec::with_capacity("Bearer ".len() + credential.len());
                value.extend_from_slice(b"Bearer ");
                value.extend_from_slice(credential);
                Secret::new(value)
            })
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::time::Instant;

    fn basic(id: &str) -> IntrospectionClientAuth {
        IntrospectionClientAuth::ClientSecretBasic {
            client_id: id.into(),
            client_secret_ref: "s".into(),
        }
    }

    #[test]
    fn the_body_is_the_form_of_rfc_7662_with_the_token_encoded() {
        assert_eq!(
            String::from_utf8(form_body("abc.DEF-1_2~")).unwrap(),
            "token=abc.DEF-1_2%7E&token_type_hint=access_token"
        );
        assert_eq!(
            String::from_utf8(form_body("a+b/c==")).unwrap(),
            "token=a%2Bb%2Fc%3D%3D&token_type_hint=access_token"
        );
    }

    #[test]
    fn basic_credentials_are_form_encoded_before_base64_as_rfc_6749_says() {
        // base64("gateway:s3cr%2Bt") with the `+` of the secret encoded.
        let value = authorization_value(&basic("gateway"), b"s3cr+t").unwrap();
        let text = String::from_utf8(value.expose().to_vec()).unwrap();
        assert!(text.starts_with("Basic "));
        let decoded = openssl::base64::decode_block(&text["Basic ".len()..]).unwrap();
        assert_eq!(decoded, b"gateway:s3cr%2Bt");
        // A client id with a colon is encoded, so the split stays unambiguous.
        let value = authorization_value(&basic("a:b"), b"x").unwrap();
        let text = String::from_utf8(value.expose().to_vec()).unwrap();
        let decoded = openssl::base64::decode_block(&text["Basic ".len()..]).unwrap();
        assert_eq!(decoded, b"a%3Ab:x");
    }

    #[test]
    fn a_bearer_credential_is_visible_ascii_or_nothing() {
        let bearer = IntrospectionClientAuth::Bearer {
            token_ref: "t".into(),
        };
        let ok = authorization_value(&bearer, b"abc.def").unwrap();
        assert_eq!(ok.expose(), b"Bearer abc.def");
        for bad in [&b""[..], b"a b", b"a\nb", "caf\u{e9}".as_bytes()] {
            assert!(authorization_value(&bearer, bad).is_none());
        }
    }

    #[test]
    fn only_application_json_is_a_json_response() {
        for ok in [
            "application/json",
            "Application/JSON",
            "application/json; charset=utf-8",
        ] {
            assert!(is_json_media_type(ok), "{ok}");
        }
        for bad in [
            "text/json",
            "application/jsonp",
            "application/jwt",
            "text/html",
            "",
        ] {
            assert!(!is_json_media_type(bad), "{bad}");
        }
    }

    #[test]
    fn the_printed_form_has_no_credential() {
        let policy: IntrospectionPolicy = serde_json::from_value(serde_json::json!({
            "id": "i", "endpoint": "https://idp.example.test/x", "issuer": "i", "audience": "a",
            "client_auth": {"type": "bearer", "token_ref": "t"}
        }))
        .unwrap();
        let url = gateway_config::parse_jwks_url(&policy.endpoint).unwrap();
        let transport =
            HttpsTransport::new(&policy, url, None, b"super-secret-token", "/p").unwrap();
        let printed = format!("{transport:?}");
        assert!(!printed.contains("super-secret-token") && !printed.contains("Bearer"));
        // The value every call sends is sensitive: a `Debug` of a request would not print it either.
        assert!(transport.authorization.is_sensitive());
        let call = transport.authorization.clone();
        assert!(!format!("{call:?}").contains("super-secret-token"));
        assert_eq!(call.as_bytes(), b"Bearer super-secret-token");
    }

    /// No worker thread may be blocked during a 5 s endpoint stall. The runtime
    /// below has ONE thread. The endpoint accepts the connection and never says a word, so
    /// the TLS handshake never completes; the call must still be waiting at the deadline of
    /// its caller, and while it waits the only thread must keep serving other tasks (a
    /// transport that blocked it, in the name lookup, the connect or the handshake, would
    /// leave the ticker with almost no ticks). The name lookup is `localhost`, so the
    /// `spawn_blocking` path is inside the test.
    #[tokio::test(flavor = "current_thread")]
    async fn a_stalled_endpoint_blocks_no_thread_and_the_call_lasts_until_its_deadline() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let held = tokio::spawn(async move {
            let mut sockets = Vec::new();
            while let Ok((socket, _)) = listener.accept().await {
                sockets.push(socket);
            }
        });
        let policy: IntrospectionPolicy = serde_json::from_value(serde_json::json!({
            "id": "i", "endpoint": format!("https://localhost:{port}/introspect"),
            "issuer": "i", "audience": "a", "timeout_ms": 5000,
            "client_auth": {"type": "bearer", "token_ref": "t"}
        }))
        .unwrap();
        let url = gateway_config::parse_jwks_url(&policy.endpoint).unwrap();
        let transport = HttpsTransport::new(&policy, url, None, b"credential", "/p").unwrap();
        let ticks = Arc::new(AtomicUsize::new(0));
        let ticker = {
            let ticks = Arc::clone(&ticks);
            tokio::spawn(async move {
                loop {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                    ticks.fetch_add(1, Ordering::SeqCst);
                }
            })
        };
        let started = Instant::now();
        let outcome =
            tokio::time::timeout(Duration::from_millis(500), transport.introspect("tok")).await;
        let elapsed = started.elapsed();
        assert!(
            outcome.is_err(),
            "the call ended before its deadline: {outcome:?}"
        );
        assert!(elapsed >= Duration::from_millis(500) && elapsed < Duration::from_secs(2));
        // 500 ms of 10 ms ticks is about 50; a blocked thread would show a handful.
        let seen = ticks.load(Ordering::SeqCst);
        assert!(
            seen >= 25,
            "the only thread was blocked: {seen} ticks in 500 ms"
        );
        ticker.abort();
        held.abort();
    }

    /// A TLS endpoint on the loopback interface for the tests below: one certificate for
    /// `localhost` made at run time, one scripted reply, and a record of every request.
    /// The head and the body of one request the endpoint received.
    type Request = (String, Vec<u8>);

    struct Endpoint {
        port: u16,
        ca: CaBundle,
        seen: Arc<std::sync::Mutex<Vec<Request>>>,
    }

    /// A certificate authority made at run time.
    struct TestCa {
        key: openssl::pkey::PKey<openssl::pkey::Private>,
        certificate: openssl::x509::X509,
    }

    fn new_key() -> openssl::pkey::PKey<openssl::pkey::Private> {
        use openssl::ec::{EcGroup, EcKey};
        use openssl::nid::Nid;
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        openssl::pkey::PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap()
    }

    fn name_of(common_name: &str) -> openssl::x509::X509Name {
        let mut name = openssl::x509::X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", common_name).unwrap();
        name.build()
    }

    /// A certificate for `dns_name` (its subject and its only alternative name),
    /// signed by `issuer`, or by its own key when there is none.
    fn certificate(
        key: &openssl::pkey::PKey<openssl::pkey::Private>,
        dns_name: &str,
        issuer: Option<&TestCa>,
        is_ca: bool,
    ) -> openssl::x509::X509 {
        use openssl::asn1::Asn1Time;
        use openssl::hash::MessageDigest;
        use openssl::x509::X509Builder;
        use openssl::x509::extension::{BasicConstraints, SubjectAlternativeName};
        let name = name_of(dns_name);
        let mut builder = X509Builder::new().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        match issuer {
            Some(ca) => builder
                .set_issuer_name(ca.certificate.subject_name())
                .unwrap(),
            None => builder.set_issuer_name(&name).unwrap(),
        }
        builder.set_pubkey(key).unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(2).unwrap())
            .unwrap();
        if is_ca {
            let constraints = BasicConstraints::new().critical().ca().build().unwrap();
            builder.append_extension(constraints).unwrap();
        }
        let san = SubjectAlternativeName::new()
            .dns(dns_name)
            .build(&builder.x509v3_context(issuer.map(|ca| ca.certificate.as_ref()), None))
            .unwrap();
        builder.append_extension(san).unwrap();
        builder
            .sign(issuer.map_or(key, |ca| &ca.key), MessageDigest::sha256())
            .unwrap();
        builder.build()
    }

    fn test_ca(common_name: &str) -> TestCa {
        let key = new_key();
        let certificate = certificate(&key, common_name, None, true);
        TestCa { key, certificate }
    }

    /// An endpoint whose certificate is its own trust anchor and names `localhost`.
    fn endpoint(reply: impl Fn() -> Vec<u8> + Send + Sync + 'static) -> Endpoint {
        let key = new_key();
        let certificate = certificate(&key, "localhost", None, false);
        let ca = Arc::new(vec![certificate.clone()].into_boxed_slice());
        serve(reply, &key, &certificate, ca)
    }

    /// An endpoint whose certificate names `dns_name` and is signed by `ca`; the
    /// bundle it offers to trust is just that authority.
    fn endpoint_signed_by(
        ca: &TestCa,
        dns_name: &str,
        reply: impl Fn() -> Vec<u8> + Send + Sync + 'static,
    ) -> Endpoint {
        let key = new_key();
        let certificate = certificate(&key, dns_name, Some(ca), false);
        let bundle = Arc::new(vec![ca.certificate.clone()].into_boxed_slice());
        serve(reply, &key, &certificate, bundle)
    }

    fn serve(
        reply: impl Fn() -> Vec<u8> + Send + Sync + 'static,
        key: &openssl::pkey::PKey<openssl::pkey::Private>,
        certificate: &openssl::x509::X509,
        ca: CaBundle,
    ) -> Endpoint {
        serve_versions(reply, key, certificate, ca, |_| {})
    }

    /// `serve`, with `tune` applied to the acceptor before it is built (to limit the
    /// protocol versions the endpoint speaks).
    fn serve_versions(
        reply: impl Fn() -> Vec<u8> + Send + Sync + 'static,
        key: &openssl::pkey::PKey<openssl::pkey::Private>,
        certificate: &openssl::x509::X509,
        ca: CaBundle,
        tune: impl FnOnce(&mut openssl::ssl::SslAcceptorBuilder),
    ) -> Endpoint {
        use openssl::ssl::{SslAcceptor, SslMethod};
        use std::io::{Read, Write};

        let mut acceptor = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls()).unwrap();
        tune(&mut acceptor);
        acceptor.set_private_key(key).unwrap();
        acceptor.set_certificate(certificate).unwrap();
        let acceptor = Arc::new(acceptor.build());
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
        let reply = Arc::new(reply);
        let record = Arc::clone(&seen);
        std::thread::spawn(move || {
            for socket in listener.incoming() {
                let Ok(socket) = socket else { continue };
                let (acceptor, reply, record) = (
                    Arc::clone(&acceptor),
                    Arc::clone(&reply),
                    Arc::clone(&record),
                );
                std::thread::spawn(move || {
                    let Ok(mut stream) = acceptor.accept(socket) else {
                        return;
                    };
                    let mut data = Vec::new();
                    let mut chunk = [0u8; 4096];
                    let split = loop {
                        if let Some(at) = data.windows(4).position(|w| w == b"\r\n\r\n") {
                            break at + 4;
                        }
                        match stream.read(&mut chunk) {
                            Ok(0) | Err(_) => return,
                            Ok(n) => data.extend_from_slice(&chunk[..n]),
                        }
                    };
                    let head = String::from_utf8_lossy(&data[..split]).into_owned();
                    let length = head
                        .lines()
                        .find_map(|l| {
                            l.to_ascii_lowercase()
                                .strip_prefix("content-length:")
                                .map(|v| v.trim().parse::<usize>().unwrap())
                        })
                        .unwrap_or(0);
                    while data.len() < split + length {
                        match stream.read(&mut chunk) {
                            Ok(0) | Err(_) => return,
                            Ok(n) => data.extend_from_slice(&chunk[..n]),
                        }
                    }
                    record.lock().unwrap().push((head, data[split..].to_vec()));
                    let _ = stream.write_all(&reply());
                    let _ = stream.flush();
                    let _ = stream.shutdown();
                });
            }
        });
        Endpoint { port, ca, seen }
    }

    fn http_reply(status: &str, headers: &[&str], body: &[u8]) -> Vec<u8> {
        let mut out = format!("HTTP/1.1 {status}\r\n").into_bytes();
        for header in headers {
            out.extend_from_slice(format!("{header}\r\n").as_bytes());
        }
        out.extend_from_slice(
            format!(
                "Content-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            )
            .as_bytes(),
        );
        out.extend_from_slice(body);
        out
    }

    fn transport_to(endpoint: &Endpoint, trust: bool, auth: serde_json::Value) -> HttpsTransport {
        let ca = trust.then(|| Arc::clone(&endpoint.ca));
        transport_trusting(endpoint, ca, auth)
    }

    fn transport_trusting(
        endpoint: &Endpoint,
        ca: Option<CaBundle>,
        auth: serde_json::Value,
    ) -> HttpsTransport {
        let policy: IntrospectionPolicy = serde_json::from_value(serde_json::json!({
            "id": "i", "endpoint": format!("https://localhost:{}/check?x=1", endpoint.port),
            "issuer": "i", "audience": "a", "timeout_ms": 5000, "client_auth": auth
        }))
        .unwrap();
        let url = gateway_config::parse_jwks_url(&policy.endpoint).unwrap();
        HttpsTransport::new(&policy, url, ca, b"the-credential", "/p").unwrap()
    }

    fn bearer() -> serde_json::Value {
        serde_json::json!({"type": "bearer", "token_ref": "t"})
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_call_sends_the_form_to_the_configured_target_and_returns_the_body() {
        let endpoint = endpoint(|| {
            http_reply(
                "200 OK",
                &["Content-Type: application/json; charset=utf-8"],
                br#"{"active":false}"#,
            )
        });
        let transport = transport_to(&endpoint, true, bearer());
        let body = transport.introspect("a+b/c==").await.unwrap();
        assert_eq!(body, br#"{"active":false}"#);
        let seen = endpoint.seen.lock().unwrap();
        assert_eq!(seen.len(), 1);
        let (head, sent) = &seen[0];
        let lines: Vec<String> = head.lines().map(|l| l.to_ascii_lowercase()).collect();
        assert_eq!(lines[0], "post /check?x=1 http/1.1");
        for expected in [
            format!("host: localhost:{}", endpoint.port),
            "accept: application/json".to_string(),
            "content-type: application/x-www-form-urlencoded".to_string(),
            "authorization: bearer the-credential".to_string(),
        ] {
            assert!(lines.contains(&expected), "{expected} in {lines:?}");
        }
        assert_eq!(
            String::from_utf8(sent.clone()).unwrap(),
            "token=a%2Bb%2Fc%3D%3D&token_type_hint=access_token"
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_basic_credential_is_sent_as_the_authorization_header() {
        let endpoint =
            endpoint(|| http_reply("200 OK", &["Content-Type: application/json"], b"{}"));
        let auth = serde_json::json!({
            "type": "client_secret_basic", "client_id": "gw", "client_secret_ref": "s"
        });
        let transport = transport_to(&endpoint, true, auth);
        transport.introspect("tok").await.unwrap();
        let seen = endpoint.seen.lock().unwrap();
        let expected = format!(
            "authorization: Basic {}",
            openssl::base64::encode_block(b"gw:the-credential")
        );
        assert!(
            seen[0].0.lines().any(|l| l == expected),
            "{}",
            seen[0].0.replace(&expected, "<found>")
        );
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_redirect_is_not_followed_and_other_answers_are_failures() {
        let cases: [(&str, Vec<&str>, Vec<u8>, CallError); 5] = [
            (
                "302 Found",
                vec![
                    "Location: https://elsewhere.example.test/",
                    "Content-Type: application/json",
                ],
                b"{}".to_vec(),
                CallError::Redirect,
            ),
            (
                "500 Internal Server Error",
                vec!["Content-Type: application/json"],
                b"{}".to_vec(),
                CallError::Status,
            ),
            (
                "204 No Content",
                vec!["Content-Type: application/json"],
                Vec::new(),
                CallError::Status,
            ),
            (
                "200 OK",
                vec!["Content-Type: text/html"],
                b"<html>".to_vec(),
                CallError::ContentType,
            ),
            ("200 OK", vec![], b"{}".to_vec(), CallError::ContentType),
        ];
        for (status, headers, body, expected) in cases {
            let endpoint = endpoint({
                let (status, headers, body) = (status.to_string(), headers.clone(), body.clone());
                move || http_reply(&status, &headers, &body)
            });
            let transport = transport_to(&endpoint, true, bearer());
            assert_eq!(
                transport.introspect("tok").await,
                Err(expected),
                "{status} {headers:?}"
            );
            // A redirect target is never contacted: one request reached the endpoint.
            assert_eq!(endpoint.seen.lock().unwrap().len(), 1);
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_body_is_read_up_to_the_cap_and_no_further() {
        let at_cap = vec![b' '; MAX_RESPONSE_BYTES];
        let endpoint_ok = endpoint({
            let body = at_cap.clone();
            move || http_reply("200 OK", &["Content-Type: application/json"], &body)
        });
        let transport = transport_to(&endpoint_ok, true, bearer());
        assert_eq!(
            transport.introspect("tok").await.unwrap().len(),
            MAX_RESPONSE_BYTES
        );

        let over = vec![b' '; MAX_RESPONSE_BYTES + 1];
        let endpoint_big =
            endpoint(move || http_reply("200 OK", &["Content-Type: application/json"], &over));
        let transport = transport_to(&endpoint_big, true, bearer());
        assert_eq!(transport.introspect("tok").await, Err(CallError::TooLarge));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_certificate_the_client_does_not_trust_is_refused_before_anything_is_sent() {
        let endpoint =
            endpoint(|| http_reply("200 OK", &["Content-Type: application/json"], b"{}"));
        // No `ca_file`: the system store does not know the endpoint's certificate.
        let transport = transport_to(&endpoint, false, bearer());
        assert_eq!(transport.introspect("tok").await, Err(CallError::Tls));
        assert!(endpoint.seen.lock().unwrap().is_empty());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_certificate_for_another_name_is_refused_even_when_its_authority_is_trusted() {
        let ca = test_ca("test authority");
        let ok = |name: &str| {
            endpoint_signed_by(&ca, name, || {
                http_reply("200 OK", &["Content-Type: application/json"], b"{}")
            })
        };
        // The same authority signs a certificate for the name the endpoint is reached
        // by: accepted. This is what makes the next refusal about the name only.
        let named = ok("localhost");
        let transport = transport_to(&named, true, bearer());
        assert_eq!(transport.introspect("tok").await.unwrap(), b"{}");

        let other = ok("other.test");
        let transport = transport_to(&other, true, bearer());
        assert_eq!(transport.introspect("tok").await, Err(CallError::Tls));
        assert!(other.seen.lock().unwrap().is_empty());
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn a_ca_file_is_the_only_trust_a_server_signed_by_another_authority_is_refused() {
        let trusted = test_ca("trusted authority");
        let other = test_ca("other authority");
        // Both servers name `localhost`; only the signing authority differs.
        let signed_by_trusted = endpoint_signed_by(&trusted, "localhost", || {
            http_reply("200 OK", &["Content-Type: application/json"], b"{}")
        });
        let signed_by_other = endpoint_signed_by(&other, "localhost", || {
            http_reply("200 OK", &["Content-Type: application/json"], b"{}")
        });
        let bundle = Arc::clone(&signed_by_trusted.ca);
        let accepted = transport_trusting(&signed_by_trusted, Some(Arc::clone(&bundle)), bearer());
        assert_eq!(accepted.introspect("tok").await.unwrap(), b"{}");
        let refused = transport_trusting(&signed_by_other, Some(bundle), bearer());
        assert_eq!(refused.introspect("tok").await, Err(CallError::Tls));
        assert!(signed_by_other.seen.lock().unwrap().is_empty());
    }

    fn endpoint_speaking(min: openssl::ssl::SslVersion, max: openssl::ssl::SslVersion) -> Endpoint {
        let key = new_key();
        let certificate = certificate(&key, "localhost", None, false);
        let bundle = Arc::new(vec![certificate.clone()].into_boxed_slice());
        serve_versions(
            || http_reply("200 OK", &["Content-Type: application/json"], b"{}"),
            &key,
            &certificate,
            bundle,
            |acceptor| {
                acceptor.set_min_proto_version(Some(min)).unwrap();
                acceptor.set_max_proto_version(Some(max)).unwrap();
                acceptor.set_cipher_list("ALL:@SECLEVEL=0").unwrap();
            },
        )
    }

    fn digest_of(version: &'static str) -> Digest {
        Digest {
            ssl_digest: Some(Arc::new(pingora::protocols::tls::SslDigest::new(
                "cipher",
                version,
                None,
                None,
                Vec::new(),
            ))),
            ..Default::default()
        }
    }

    #[test]
    fn only_tls_1_2_and_1_3_may_carry_the_credential() {
        for version in ["TLSv1.2", "TLSv1.3"] {
            assert!(
                connection_may_carry_the_credential(Some(&digest_of(version))),
                "{version}"
            );
        }
        for version in ["TLSv1", "TLSv1.1", "SSLv3", "DTLSv1", "", "unknown"] {
            assert!(
                !connection_may_carry_the_credential(Some(&digest_of(version))),
                "{version}"
            );
        }
        // No digest at all, and a digest of a connection without TLS, are refused.
        assert!(!connection_may_carry_the_credential(None));
        assert!(!connection_may_carry_the_credential(Some(
            &Digest::default()
        )));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn an_endpoint_that_speaks_tls_1_2_is_accepted() {
        use openssl::ssl::SslVersion;
        let endpoint = endpoint_speaking(SslVersion::TLS1_2, SslVersion::TLS1_2);
        let transport = transport_to(&endpoint, true, bearer());
        assert_eq!(transport.introspect("tok").await.unwrap(), b"{}");
    }

    /// Pins the outcome (`Tls`, and nothing received by the endpoint) whichever layer
    /// refuses. On a default build OpenSSL's security level refuses the handshake before
    /// the version check runs, so the check itself is pinned by
    /// `only_tls_1_2_and_1_3_may_carry_the_credential`.
    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn an_endpoint_that_speaks_only_a_version_before_tls_1_2_gets_no_credential() {
        use openssl::ssl::SslVersion;
        let endpoint = endpoint_speaking(SslVersion::TLS1, SslVersion::TLS1_1);
        let transport = transport_to(&endpoint, true, bearer());
        assert_eq!(transport.introspect("tok").await, Err(CallError::Tls));
        assert!(endpoint.seen.lock().unwrap().is_empty());
    }
}
