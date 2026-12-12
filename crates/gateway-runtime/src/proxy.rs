use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use async_trait::async_trait;
use bytes::Bytes;
use gateway_config::{BackendProtocol, RequestMeta, select_route};
use pingora::http::{RequestHeader, ResponseHeader};
use pingora::protocols::ALPN;
use pingora::proxy::{FailToProxy, ProxyHttp, Session};
use pingora::upstreams::peer::HttpPeer;
use pingora::{Error, ErrorSource, ErrorType, Result};
use serde_json::json;

use crate::access_log::AccessLog;
use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
use crate::snapshot::{Snapshot, SnapshotStore};

/// Pingora adapter for one listener. Every request pins one snapshot in
/// `new_ctx` and makes all decisions from it.
pub struct GatewayProxy {
    listener_id: String,
    store: Arc<SnapshotStore>,
    in_flight: Arc<InFlight>,
    log: AccessLog,
}

impl GatewayProxy {
    pub fn new(
        listener_id: String,
        store: Arc<SnapshotStore>,
        in_flight: Arc<InFlight>,
        log: AccessLog,
    ) -> Self {
        Self {
            listener_id,
            store,
            in_flight,
            log,
        }
    }
}

pub struct RequestCtx {
    snapshot: Arc<Snapshot>,
    request_id: String,
    started: Instant,
    route_index: Option<usize>,
    backend_id: Option<String>,
    upstream: Option<SocketAddr>,
    /// Gateway error code for the access log; `None` when the upstream answered.
    error: Option<&'static str>,
    body_limit: u64,
    body_bytes: u64,
    _permit: Option<InFlightPermit>,
}

#[async_trait]
impl ProxyHttp for GatewayProxy {
    type CTX = RequestCtx;

    fn new_ctx(&self) -> RequestCtx {
        let snapshot = self.store.load();
        let body_limit = snapshot.config().native.spec.limits.max_body_bytes;
        RequestCtx {
            snapshot,
            request_id: next_request_id(),
            started: Instant::now(),
            route_index: None,
            backend_id: None,
            upstream: None,
            error: None,
            body_limit,
            body_bytes: 0,
            _permit: None,
        }
    }

    async fn request_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<bool> {
        let Some(permit) = self.in_flight.try_acquire() else {
            return respond(session, ctx, 503, "overloaded").await;
        };
        ctx._permit = Some(permit);

        let limits = ctx.snapshot.config().native.spec.limits;
        if request_head_bytes(session.req_header()) > limits.max_header_bytes {
            return respond(session, ctx, 431, "header_too_large").await;
        }

        let Some(meta) = request_meta(session.req_header(), &self.listener_id) else {
            return respond(session, ctx, 400, "bad_request").await;
        };
        let snapshot = Arc::clone(&ctx.snapshot);
        let Some(route) = select_route(snapshot.config(), &meta) else {
            return respond(session, ctx, 404, "no_route").await;
        };
        ctx.route_index = snapshot
            .config()
            .routes
            .iter()
            .position(|r| std::ptr::eq(r, route));
        if let Some(route_limit) = route.max_body_bytes {
            ctx.body_limit = ctx.body_limit.min(route_limit);
        }

        let declared = session
            .req_header()
            .headers
            .get("content-length")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.trim().parse::<u64>().ok());
        if declared.is_some_and(|len| len > ctx.body_limit) {
            return respond(session, ctx, 413, "body_too_large").await;
        }
        Ok(false)
    }

    async fn request_body_filter(
        &self,
        _session: &mut Session,
        body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        if let Some(chunk) = body {
            ctx.body_bytes += chunk.len() as u64;
            if ctx.body_bytes > ctx.body_limit {
                ctx.error = Some("body_too_large");
                return Error::e_explain(ErrorType::HTTPStatus(413), "request body exceeds limit");
            }
        }
        Ok(())
    }

    async fn upstream_peer(
        &self,
        _session: &mut Session,
        ctx: &mut RequestCtx,
    ) -> Result<Box<HttpPeer>> {
        let snapshot = Arc::clone(&ctx.snapshot);
        let index = ctx.route_index.ok_or_else(|| {
            Error::explain(ErrorType::InternalError, "upstream_peer without a route")
        })?;
        let upstream = snapshot.pick(&snapshot.config().routes[index]);
        let timeouts = snapshot.config().native.spec.timeouts;

        let mut peer = HttpPeer::new(upstream.address, false, String::new());
        peer.options.connection_timeout = Some(Duration::from_millis(timeouts.connect_ms));
        peer.options.read_timeout = Some(Duration::from_millis(timeouts.upstream_header_ms));
        peer.options.idle_timeout = Some(Duration::from_millis(timeouts.idle_ms));
        if upstream.backend.protocol == BackendProtocol::Http2 {
            // Plaintext peer with H2-only ALPN: Pingora speaks h2c.
            peer.options.alpn = ALPN::H2;
        }
        ctx.backend_id = Some(upstream.backend.id.clone());
        ctx.upstream = Some(upstream.address);
        Ok(Box::new(peer))
    }

    async fn upstream_request_filter(
        &self,
        _session: &mut Session,
        upstream_request: &mut RequestHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        upstream_request.insert_header("x-request-id", ctx.request_id.as_str())
    }

    async fn response_filter(
        &self,
        _session: &mut Session,
        response: &mut ResponseHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        response.insert_header("x-request-id", ctx.request_id.as_str())
    }

    fn fail_to_connect(
        &self,
        _session: &mut Session,
        _peer: &HttpPeer,
        _ctx: &mut RequestCtx,
        mut e: Box<Error>,
    ) -> Box<Error> {
        // Retries are off in V2.
        e.set_retry(false);
        e
    }

    fn error_while_proxy(
        &self,
        peer: &HttpPeer,
        _session: &mut Session,
        e: Box<Error>,
        _ctx: &mut RequestCtx,
        _client_reused: bool,
    ) -> Box<Error> {
        let mut e = e.more_context(format!("peer: {peer}"));
        e.set_retry(false);
        e
    }

    async fn fail_to_proxy(
        &self,
        session: &mut Session,
        e: &Error,
        ctx: &mut RequestCtx,
    ) -> FailToProxy {
        let (status, code) = classify(e);
        ctx.error = Some(code);
        if status != 0 && session.response_written().is_none() {
            let _ = respond(session, ctx, status, code).await;
        }
        FailToProxy {
            error_code: status,
            can_reuse_downstream: false,
        }
    }

    async fn logging(&self, session: &mut Session, e: Option<&Error>, ctx: &mut RequestCtx) {
        let status = session.response_written().map(|r| r.status.as_u16());
        let error = ctx.error.or_else(|| e.map(|e| classify(e).1));
        let config = ctx.snapshot.config();
        let route_id = ctx.route_index.map(|i| config.routes[i].id.as_str());
        self.log.record(&json!({
            "ts_ms": SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_millis()).unwrap_or(0),
            "request_id": ctx.request_id,
            "generation": ctx.snapshot.generation(),
            "listener_id": self.listener_id,
            "method": session.req_header().method.as_str(),
            "path": session.req_header().uri.path(),
            "route_id": route_id,
            "backend_id": ctx.backend_id,
            "upstream": ctx.upstream.map(|a| a.to_string()),
            "status": status,
            "error": error,
            "duration_ms": ctx.started.elapsed().as_secs_f64() * 1000.0,
        }));
    }
}

/// Maps a proxy failure to the gateway status and error code.
/// Status 0 means the client is gone and no response can be written.
pub fn classify(e: &Error) -> (u16, &'static str) {
    use ErrorType::*;
    let upstream = matches!(e.esource(), ErrorSource::Upstream);
    match e.etype() {
        HTTPStatus(413) => (413, "body_too_large"),
        HTTPStatus(code) => (*code, "gateway_error"),
        ConnectTimedout | ReadTimedout | WriteTimedout if upstream => (504, "upstream_timeout"),
        ConnectRefused | ConnectNoRoute | ConnectError | SocketError | ConnectionClosed
        | ReadError | WriteError
            if upstream =>
        {
            (502, "upstream_unavailable")
        }
        InvalidHTTPHeader | H1Error | H2Error | InvalidH2 | H2Downgrade if upstream => {
            (502, "upstream_invalid")
        }
        ReadError | WriteError | ConnectionClosed | ReadTimedout | WriteTimedout => {
            (0, "client_closed")
        }
        _ if matches!(e.esource(), ErrorSource::Downstream) => (400, "bad_request"),
        _ => (500, "internal_error"),
    }
}

/// Writes a gateway-generated error and stops processing the request.
async fn respond(
    session: &mut Session,
    ctx: &mut RequestCtx,
    status: u16,
    code: &'static str,
) -> Result<bool> {
    ctx.error = Some(code);
    let body = Bytes::from(json!({ "code": code, "request_id": ctx.request_id }).to_string());
    let head_only = session.req_header().method == "HEAD";
    let mut response = ResponseHeader::build(status, Some(4))?;
    response.insert_header("content-type", "application/json")?;
    response.insert_header("content-length", body.len().to_string())?;
    response.insert_header("cache-control", "no-store")?;
    response.insert_header("x-request-id", ctx.request_id.as_str())?;
    // The request body may be unread; never reuse the connection.
    session.set_keepalive(None);
    session
        .write_response_header(Box::new(response), head_only)
        .await?;
    if !head_only {
        session.write_response_body(Some(body), true).await?;
    }
    Ok(true)
}

fn request_meta(request: &RequestHeader, listener_id: &str) -> Option<RequestMeta> {
    let host = request
        .uri
        .authority()
        .map(|a| a.as_str().to_string())
        .or_else(|| {
            request
                .headers
                .get("host")
                .and_then(|h| h.to_str().ok())
                .map(str::to_string)
        })
        .unwrap_or_default();
    let target = request
        .uri
        .path_and_query()
        .map(|pq| pq.as_str())
        .unwrap_or("/");
    let mut meta = RequestMeta::new(&host, request.method.as_str(), target)
        .ok()?
        .with_listener(listener_id);
    for (name, value) in &request.headers {
        if let Ok(value) = value.to_str() {
            meta = meta.with_header(name.as_str(), value);
        }
    }
    Some(meta)
}

fn next_request_id() -> String {
    static PREFIX: OnceLock<u32> = OnceLock::new();
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let prefix = PREFIX.get_or_init(|| {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.subsec_nanos())
            .unwrap_or(0);
        nanos ^ std::process::id().rotate_left(16)
    });
    format!(
        "{prefix:08x}{:012x}",
        COUNTER.fetch_add(1, Ordering::Relaxed)
    )
}
