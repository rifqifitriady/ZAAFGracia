use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use async_trait::async_trait;
use bytes::Bytes;
use gateway_config::{
    BackendProtocol, PreflightDecision, RequestMeta, has_dot_segment, select_preflight,
    select_route_match, single_origin,
};
use gateway_policy::{AuthMethod, Bearer, Identity, Now, Rejection};
use gateway_telemetry::{
    CorsOutcome, Observation, PluginError, PluginOutcome, PolicyOutcome, PythonCall,
    RewriteObservation, StreamGuard, access_line,
};
use pingora::http::{RequestHeader, ResponseHeader};
use pingora::protocols::{ALPN, Digest};
use pingora::proxy::{FailToProxy, ProxyHttp, Session};
use pingora::upstreams::peer::HttpPeer;
use pingora::{Error, ErrorSource, ErrorType, Result, RetryType};
use serde_json::json;

use crate::access_log::AccessLog;
use crate::cache::hooks::{self as cache_hooks, CacheCtx};
use crate::client_ip::{self, Resolved};
use crate::cors::{self, CorsState};
use crate::deadline::{DEADLINE_EXCEEDED, Deadline};
use crate::events::{self, Telemetry};
use crate::health::{self, Cause, HealthTicket, NO_HEALTHY_UPSTREAM, PassiveOutcome};
use crate::identity_headers;
use crate::lifecycle::Lifecycle;
use crate::limits::{InFlight, InFlightPermit, request_head_bytes};
use crate::plugin_step::{self, Stop};
use crate::policy_step;
use crate::python_plugin::output::Rejection as PluginRejection;
use crate::python_set::PythonSet;
use crate::rewrite::{self, Rewrite};
use crate::serve_gate::{CONFIG_STALE, serve_gate};
use crate::snapshot::{Snapshot, SnapshotStore};

/// Pingora adapter for one listener. Every request pins one snapshot in
/// `new_ctx` and makes all decisions from it.
pub struct GatewayProxy {
    listener_id: String,
    store: Arc<SnapshotStore>,
    in_flight: Arc<InFlight>,
    log: AccessLog,
    telemetry: Arc<dyn Telemetry>,
}

impl GatewayProxy {
    pub fn new(
        listener_id: String,
        store: Arc<SnapshotStore>,
        in_flight: Arc<InFlight>,
        log: AccessLog,
        telemetry: Arc<dyn Telemetry>,
    ) -> Self {
        Self {
            listener_id,
            store,
            in_flight,
            log,
            telemetry,
        }
    }
}

pub struct RequestCtx {
    /// Passive-health bookkeeping of the chosen endpoint (E3). Taken when
    /// the final outcome is recorded; dropped otherwise, which returns a
    /// half-open unit. Kept across the stale-connection retry, which reuses
    /// the same endpoint. Declared before `snapshot` so it drops first: a
    /// returned unit lands while the request's generation is still pinned.
    health: Option<HealthTicket>,
    snapshot: Arc<Snapshot>,
    request_id: String,
    started: Instant,
    /// The resolved client (E1a); set first in `request_filter`.
    client: Option<Resolved>,
    route_index: Option<usize>,
    /// CORS headers owed by every final response; `None` when the route
    /// binds no `cors` policy or no route matched yet.
    cors: Option<CorsState>,
    /// The `cors` access-log field.
    cors_outcome: Option<CorsOutcome>,
    backend_id: Option<String>,
    upstream: Option<SocketAddr>,
    /// Gateway error code for the access log; `None` when the upstream answered.
    error: Option<&'static str>,
    body_limit: u64,
    body_bytes: u64,
    /// The request opens a long-lived stream (see `is_stream_request`).
    stream: bool,
    /// The request as the upstream will see it (E1b); `None` when the
    /// route's filters leave the request alone. Computed once, in
    /// `request_filter`.
    rewrite: Option<Rewrite>,
    /// Validated header mutations from the route's plugins.
    header_mutations: Vec<gateway_lua::HeaderMutation>,
    /// Set by the policy step when the route's JWT policy accepted the token.
    identity: Option<Identity>,
    /// Identity headers dropped for size when they were set (E2b1).
    identity_headers_dropped: u8,
    /// The authenticator the request met, for the access log and the
    /// `gatewayd_auth_total` metric.
    auth_attempt: Option<gateway_policy::Attempt>,
    /// A verified JWT policy says `forward_credential: false`, so the
    /// `Authorization` header is removed for the upstream.
    drop_authorization: bool,
    /// The API key headers the route's key policies read: taken out
    /// of the request before the plugins run and out of the upstream request
    /// whatever the shaping added.
    key_names: Vec<String>,
    /// The key headers a policy forwards, with the values the client sent:
    /// put back on the upstream request last.
    key_headers: Vec<(String, Vec<Vec<u8>>)>,
    /// The request carried an API key, which was taken out of it before the
    /// response cache looked at the request: it is a request with a
    /// credential, and the cache must treat it like one.
    key_presented: bool,
    /// What the route's native policies decided; `None` when it binds none.
    policy_outcome: Option<PolicyOutcome>,
    /// What the route's plugins did; `None` when it binds none.
    plugin_outcome: Option<PluginOutcome>,
    /// The Python binding that decided a failure, reject or bypass.
    plugin_id: Option<String>,
    /// Its closed `plugin_error` (spec §11.3).
    plugin_error: Option<PluginError>,
    /// The whole row-10 time, set when the route binds a Python plugin.
    plugin_stage: Option<Duration>,
    /// One entry per Python call of this request.
    python_calls: Vec<PythonCall>,
    /// Reload drain checks (V6).
    lifecycle: Lifecycle,
    /// Total request deadline (V7).
    deadline: Deadline,
    /// Request start until `upstream_peer` returned.
    pre_upstream: Option<Duration>,
    /// When `upstream_peer` returned; the upstream time starts here.
    upstream_started: Option<Instant>,
    /// `upstream_peer` returned until the upstream response head arrived.
    upstream_time: Option<Duration>,
    upstream_status: Option<u16>,
    /// The one stale-connection retry was granted (see `stale_reuse_retry`).
    retried: bool,
    /// The peer of the try that failed, reused by `upstream_peer` for the
    /// retry so it goes to the same backend endpoint without a new pick.
    retry_peer: Option<Box<HttpPeer>>,
    /// The current try ended with the ADR-019 stale-connection signal
    /// (`stale_signal`): neutral for passive health.
    stale_try: bool,
    /// The current try's upstream connection is open (TLS handshake
    /// included): set by `connected_to_upstream`, reset by `upstream_peer`.
    /// Only after that can a client's unfinished body be what failed it.
    upstream_connected: bool,
    /// What the response cache decided for this request.
    cache: CacheCtx,
    _stream_guard: Option<StreamGuard>,
    _permit: Option<InFlightPermit>,
}

impl RequestCtx {
    /// The context of a request that pins `snapshot` for its whole life.
    fn new(snapshot: Arc<Snapshot>) -> Self {
        let lifecycle = Lifecycle::pinned(Arc::clone(snapshot.drain()));
        let body_limit = snapshot.config().native.spec.limits.max_body_bytes;
        RequestCtx {
            health: None,
            snapshot,
            request_id: next_request_id(),
            started: Instant::now(),
            client: None,
            route_index: None,
            cors: None,
            cors_outcome: None,
            backend_id: None,
            upstream: None,
            error: None,
            body_limit,
            body_bytes: 0,
            stream: false,
            rewrite: None,
            header_mutations: Vec::new(),
            identity: None,
            identity_headers_dropped: 0,
            auth_attempt: None,
            drop_authorization: false,
            key_names: Vec::new(),
            key_headers: Vec::new(),
            key_presented: false,
            policy_outcome: None,
            plugin_outcome: None,
            plugin_id: None,
            plugin_error: None,
            plugin_stage: None,
            python_calls: Vec::new(),
            lifecycle,
            deadline: Deadline::none(),
            pre_upstream: None,
            upstream_started: None,
            upstream_time: None,
            upstream_status: None,
            retried: false,
            retry_peer: None,
            stale_try: false,
            upstream_connected: false,
            cache: CacheCtx::default(),
            _stream_guard: None,
            _permit: None,
        }
    }
}

/// Takes an in-flight slot against the limit of the snapshot the request
/// pinned: the count is process-wide, the limit follows the generation.
fn admit(snapshot: &Snapshot, in_flight: &Arc<InFlight>) -> Option<InFlightPermit> {
    in_flight.try_acquire(snapshot.config().native.spec.limits.max_in_flight)
}

#[async_trait]
impl ProxyHttp for GatewayProxy {
    type CTX = RequestCtx;

    fn new_ctx(&self) -> RequestCtx {
        RequestCtx::new(self.store.load())
    }

    async fn request_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<bool> {
        // 1. Client IP (E1 spec §2.5), read from the pinned snapshot's
        // listener so a reload applies to new requests only.
        let snapshot = Arc::clone(&ctx.snapshot);
        let listener = snapshot
            .config()
            .listeners
            .iter()
            .find(|l| l.id == self.listener_id);
        let resolved = client_ip::resolve(
            peer_ip(session),
            listener.and_then(|l| l.client_ip.as_ref()),
            &session.req_header().headers,
        );
        let client = resolved.client;
        let fallback = resolved.fallback.is_some();
        ctx.client = Some(resolved);

        // 1b. The reserved `x-zaaf-auth` request headers are removed in every
        // spelling, on every route and listener, before anything reads the
        // headers: the policies, the plugins and the upstream see only what
        // the gateway itself sets from a validated identity (E2b1).
        identity_headers::strip_reserved(session.req_header_mut());

        // 1a. A managed node past its staleness limit (C3 spec §10.6, E1 spec
        // §7 row 1a) refuses every new request before admission, `ip_access`
        // and a CORS preflight; never closed in standalone mode.
        if !serve_gate().is_open() {
            return respond(session, ctx, 503, CONFIG_STALE).await;
        }

        // 2. Admission, header size, dot segments.
        let Some(permit) = admit(&ctx.snapshot, &self.in_flight) else {
            return respond(session, ctx, 503, "overloaded").await;
        };
        ctx._permit = Some(permit);

        let limits = ctx.snapshot.config().native.spec.limits;
        if request_head_bytes(session.req_header()) > limits.max_header_bytes {
            return respond(session, ctx, 431, "header_too_large").await;
        }

        // Routing matches the raw path and the upstream receives it verbatim,
        // so a dot segment would let the two disagree about where it points.
        if has_dot_segment(session.req_header().uri.path()) {
            return respond(session, ctx, 400, "bad_request").await;
        }

        // 2b. A connection whose certificate was verified under a trust
        // bundle that is no longer the listener's has no standing on any
        // route, whether or not the route binds a `client_cert` policy (spec
        // 8.5). The refusal is a gateway error response, which also ends the
        // connection where the protocol allows it (`respond_with` never
        // reuses a connection).
        if let Some(Err(reason)) =
            client_cert_of(session).map(gateway_policy::ClientCertEvidence::trust_standing)
        {
            let rejection = Rejection::ClientCert(reason);
            ctx.policy_outcome = Some(policy_outcome(&rejection));
            let headers = rejection.headers();
            return respond_with(session, ctx, rejection.status(), rejection.code(), &headers)
                .await;
        }

        let Some(meta) = request_meta(session.req_header(), &self.listener_id) else {
            return respond(session, ctx, 400, "bad_request").await;
        };
        // 3. Route match; a CORS preflight is routed with its
        // Access-Control-Request-Method (§3.4).
        let preflight = select_preflight(snapshot.config(), &meta);
        let selected = match &preflight {
            Some(preflight) => Some((preflight.route, 0)),
            None => select_route_match(snapshot.config(), &meta),
        };
        let Some((route, match_index)) = selected else {
            return respond(session, ctx, 404, "no_route").await;
        };
        ctx.route_index = snapshot
            .config()
            .routes
            .iter()
            .position(|r| std::ptr::eq(r, route));

        // 4. The CORS decision of an actual request (pure; no response yet).
        if preflight.is_some() {
            ctx.cors = Some(CorsState::Preflight);
        } else if let Some(policy) = &route.cors {
            let origin = single_origin(
                session
                    .req_header()
                    .headers
                    .get_all("origin")
                    .iter()
                    .filter_map(|v| v.to_str().ok()),
            );
            let has_origin = session.req_header().headers.contains_key("origin");
            let allow_origin = policy.allow_origin(origin);
            ctx.cors_outcome = has_origin.then_some(if allow_origin.is_some() {
                CorsOutcome::Allowed
            } else {
                CorsOutcome::OriginNotAllowed
            });
            ctx.cors = Some(CorsState::Actual {
                cors: Arc::clone(policy),
                allow_origin,
            });
        }

        // 5. ip_access: every bound policy must admit the client (§2.6).
        if !route.ip_access.iter().all(|p| p.admits(client, fallback)) {
            ctx.policy_outcome = Some(PolicyOutcome::IpDenied);
            return respond(session, ctx, 403, "ip_denied").await;
        }

        // 6. The preflight answer: never forwarded, nothing else runs.
        if let Some(preflight) = preflight {
            return match preflight.decision {
                PreflightDecision::Allowed { allow_origin } => {
                    ctx.cors_outcome = Some(CorsOutcome::Preflight);
                    respond_preflight(session, ctx, preflight.cors, &allow_origin).await
                }
                PreflightDecision::Denied(_) => {
                    ctx.cors_outcome = Some(CorsOutcome::PreflightDenied);
                    respond(session, ctx, 403, "cors_preflight_denied").await
                }
            };
        }

        // 7. Stream and deadline setup, declared body limit.
        if let Some(route_limit) = route.max_body_bytes {
            ctx.body_limit = ctx.body_limit.min(route_limit);
        }
        ctx.stream = is_stream_request(session.req_header());
        let timeouts = snapshot.config().native.spec.timeouts;
        if ctx.stream {
            // Pingora's 60 s default would end a quiet WebSocket client
            // early. No-op for HTTP/2 downstreams, which have no read timeout.
            let idle = timeouts.stream_idle();
            session.set_read_timeout(Some(Duration::from_millis(idle)));
            ctx._stream_guard = self.telemetry.stream_started();
        } else {
            // Streams are exempt from the total deadline (they keep
            // stream_idle_ms); 0 means no deadline.
            let total = route.total_timeout_ms.unwrap_or(timeouts.total_ms);
            ctx.deadline = Deadline::start(ctx.started, total);
        }
        // Pingora has no downstream write timeout by default, so a client
        // that stops reading would hold its in-flight slot forever.
        session.set_write_timeout(Some(write_timeout(&ctx.deadline, ctx.stream, &timeouts)));

        let declared = session
            .req_header()
            .headers
            .get("content-length")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.trim().parse::<u64>().ok());
        if declared.is_some_and(|len| len > ctx.body_limit) {
            return respond(session, ctx, 413, "body_too_large").await;
        }

        // 8. Route filters: the effective request, computed once from the
        // original one (§5.6). Nothing below changes the downstream request.
        ctx.rewrite = rewrite::compute(route, match_index, session.req_header());

        // 9. Authentication (the introspection call is the one async part),
        // authorization, then rate limits; the `client_ip` key is the resolved
        // client. The certificate is the one the handshake of this connection
        // verified, read by the listener's callback; none on a plaintext
        // connection or when the client sent no certificate.
        ctx.policy_outcome = (!route.policy_ids.is_empty()).then_some(PolicyOutcome::Allowed);
        // The step only asks; the policy set decides with its answer. A
        // credential that was presented and not verified is refused there, and
        // one that was not presented is left to the route's other
        // authenticators (spec 7.2).
        //
        // The wait ends with the request's total deadline, as a plugin's does:
        // only this request stops waiting. The call to the endpoint is a task
        // of its own, so it is not cancelled: it ends within its own
        // `timeout_ms`, caches its answer and hands it to the requests that
        // share it and to later ones.
        let Some(bearer) = ctx
            .deadline
            .bound(introspection_step(
                &snapshot,
                route,
                session.req_header(),
                client,
                &*self.telemetry,
            ))
            .await
        else {
            // The request was never authenticated: it is not "allowed".
            ctx.policy_outcome = None;
            return respond(session, ctx, 504, DEADLINE_EXCEEDED).await;
        };
        let evaluation = policy_step::enforce(
            &snapshot,
            route,
            session.req_header(),
            client,
            client_cert_of(session),
            bearer.as_ref(),
        );
        // The identity is kept for a request refused after authentication,
        // so the access log says who was refused.
        ctx.identity = evaluation.identity;
        ctx.auth_attempt = evaluation.attempt;
        ctx.drop_authorization = evaluation.drop_authorization;
        if let Some(rejection) = evaluation.rejection {
            ctx.policy_outcome = Some(policy_outcome(&rejection));
            let headers = snapshot
                .policies()
                .response_headers(&route.policy_ids, rejection);
            return respond_with(session, ctx, rejection.status(), rejection.code(), &headers)
                .await;
        }
        // An API key never reaches a plugin: its header is taken out of the
        // request now, in every spelling, and the plugins run on what is
        // left. A policy that forwards the credential has the values put
        // back on the upstream request, after the shaping
        // (`finish_upstream_request`); otherwise they are gone. Only the
        // header of a bound key policy is touched: a request on a route
        // that binds none keeps a header of that name.
        let policies = snapshot.policies();
        let hidden = policies.hidden_key_headers(&route.policy_ids);
        for name in policies.api_key_headers(&route.policy_ids) {
            let values = identity_headers::take_key_header(session.req_header_mut(), name);
            ctx.key_presented |= !values.is_empty();
            if !hidden.contains(&name) && !values.is_empty() {
                ctx.key_headers.push((name.to_string(), values));
            }
            ctx.key_names.push(name.to_string());
        }

        // Plugins run last, after routing and policies (V5 spec §2, C4 §10).
        let run = plugin_step::run(
            snapshot.plugins(),
            snapshot.python(),
            route,
            session.req_header(),
            &ctx.request_id,
            ctx.rewrite.as_ref(),
            &ctx.deadline,
        )
        .await;
        ctx.plugin_outcome = run.outcome;
        ctx.plugin_id = run.plugin_id;
        ctx.plugin_error = run.plugin_error;
        ctx.plugin_stage = run.stage;
        ctx.python_calls = run.calls;
        match run.stop {
            None => ctx.header_mutations = run.mutations,
            Some(Stop::Error { status, code }) => return respond(session, ctx, status, code).await,
            Some(Stop::Reject(rejection)) => {
                return respond_rejection(session, ctx, rejection).await;
            }
        }
        Ok(false)
    }

    async fn request_body_filter(
        &self,
        session: &mut Session,
        body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        ctx.lifecycle.check_chunk()?;
        ctx.deadline.check()?;
        // After a 101 the bytes are WebSocket frames, not a request body.
        if session.was_upgraded() {
            return Ok(());
        }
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
        let timeouts = snapshot.config().native.spec.timeouts;
        // A new try; `error_while_proxy` says whether it ends with the
        // stale-connection signal, `connected_to_upstream` whether its
        // connection opened.
        ctx.stale_try = false;
        ctx.upstream_connected = false;
        // The stale-connection retry: same endpoint, no new pick, timeouts
        // capped again to what is left of the total deadline. The timings
        // keep the first try's start, so `upstream_ms` covers both tries.
        // `ctx.health` stays: the retry's outcome is the one recorded.
        if let Some(mut peer) = ctx.retry_peer.take() {
            set_peer_timeouts(&mut peer, &ctx.deadline, ctx.stream, &timeouts);
            return Ok(peer);
        }
        let index = ctx.route_index.ok_or_else(|| {
            Error::explain(ErrorType::InternalError, "upstream_peer without a route")
        })?;
        let upstream = match snapshot.pick(&snapshot.config().routes[index]) {
            Ok(upstream) => upstream,
            Err(none) => {
                // No backend of the route has a usable endpoint: refused
                // before any upstream I/O, never retried (spec §4.3).
                ctx.backend_id = Some(none.backend.id.clone());
                ctx.pre_upstream = Some(ctx.started.elapsed());
                let mut e = Error::explain(
                    ErrorType::Custom(NO_HEALTHY_UPSTREAM),
                    "no backend of the route has a usable endpoint",
                );
                e.set_retry(false);
                return Err(e);
            }
        };

        let tls = upstream.backend.tls.as_ref();
        let sni = tls.map(|t| t.server_name.clone()).unwrap_or_default();
        if !tls_sni_is_valid(tls.is_some(), &sni) {
            // Pingora's connector skips verification on an empty SNI.
            return Error::e_explain(ErrorType::InternalError, "TLS backend without an SNI");
        }
        let mut peer = HttpPeer::new(upstream.address, tls.is_some(), sni);
        set_peer_timeouts(&mut peer, &ctx.deadline, ctx.stream, &timeouts);
        peer.options.idle_timeout = Some(Duration::from_millis(timeouts.idle_ms));
        // `verify_cert` and `verify_hostname` keep Pingora's default (true);
        // a non-empty SNI is what turns verification on.
        peer.options.ca = upstream.ca.cloned();
        peer.group_key = upstream.pool_key;
        peer.options.alpn = match upstream.backend.protocol {
            // Plaintext peer with H2-only ALPN: Pingora speaks h2c.
            BackendProtocol::Http2 => ALPN::H2,
            BackendProtocol::Http1 => ALPN::H1,
        };
        ctx.backend_id = Some(upstream.backend.id.clone());
        ctx.upstream = Some(upstream.address);
        ctx.pre_upstream = Some(ctx.started.elapsed());
        ctx.upstream_started = Some(Instant::now());
        ctx.health = upstream.ticket;
        Ok(Box::new(peer))
    }

    async fn connected_to_upstream(
        &self,
        _session: &mut Session,
        _reused: bool,
        _peer: &HttpPeer,
        #[cfg(unix)] _fd: std::os::unix::io::RawFd,
        #[cfg(windows)] _sock: std::os::windows::io::RawSocket,
        _digest: Option<&Digest>,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        ctx.upstream_connected = true;
        Ok(())
    }

    async fn upstream_request_filter(
        &self,
        session: &mut Session,
        upstream_request: &mut RequestHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        let forwarded_for = match &ctx.client {
            Some(resolved) => resolved.forwarded_for(),
            None => peer_ip(session).map(|ip| ip.to_string()),
        };
        let cors_bound = ctx
            .route_index
            .is_some_and(|i| ctx.snapshot.config().routes[i].cors.is_some());
        forward_headers(
            upstream_request,
            forwarded_for.as_deref(),
            ctx.cache.enabled,
            cors_bound,
        )?;
        // Shape the request (route filters, plugins' header changes), then
        // strip the reserved family again, take out every spelling of a
        // bound key header and put the forwarded ones back, remove the
        // `Authorization` header when a verified JWT policy says so and set
        // the identity headers, in that order: nothing the shaping added
        // survives, and each method removes only its own credential.
        let credentials = identity_headers::CredentialPlan {
            remove_authorization: ctx.drop_authorization,
            key_names: &ctx.key_names,
            forwarded_keys: &ctx.key_headers,
        };
        let dropped = identity_headers::finish_upstream_request(
            upstream_request,
            ctx.identity.as_ref(),
            &credentials,
            |request| {
                shape_upstream_request(
                    &ctx.snapshot,
                    ctx.route_index,
                    ctx.rewrite.as_ref(),
                    &ctx.header_mutations,
                    &ctx.request_id,
                    request,
                )
            },
        )?;
        ctx.identity_headers_dropped = dropped;
        Ok(())
    }

    fn request_cache_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<()> {
        let Some(index) = ctx.route_index else {
            return Ok(());
        };
        // The snapshot and the cache state are different fields of the
        // context, so no clone of the snapshot is needed.
        let Some(cache) = ctx.snapshot.cache(index) else {
            return Ok(());
        };
        let Some(runtime) = crate::cache::route::runtime() else {
            return Ok(());
        };
        // A response made for a caller that a certificate identified is not
        // shared: the cache key does not carry the identity and the request
        // carries no header that would say so. It is counted as an
        // `authorization` bypass.
        if ctx
            .identity
            .as_ref()
            .is_some_and(|i| i.method == gateway_policy::AuthMethod::ClientCert)
        {
            ctx.cache.bypass = Some(crate::cache::Bypass::Authorization);
            return Ok(());
        }
        let target = ctx.rewrite.as_ref().map(|r| r.effective.target());
        let host = ctx
            .rewrite
            .as_ref()
            .and_then(|r| r.effective.host.as_deref());
        cache_hooks::enable(
            runtime,
            session,
            &ctx.snapshot.config().routes[index],
            cache,
            ctx.stream,
            cache_hooks::Effective {
                target: target.as_deref(),
                host,
                credential: ctx.key_presented,
            },
            &mut ctx.cache,
        );
        Ok(())
    }

    fn cache_key_callback(
        &self,
        _session: &Session,
        ctx: &mut RequestCtx,
    ) -> Result<pingora::cache::CacheKey> {
        let cache = ctx.route_index.and_then(|i| ctx.snapshot.cache(i));
        match (cache, crate::cache::route::runtime()) {
            (Some(cache), Some(runtime)) => {
                cache_hooks::cache_key(runtime.store, cache, &mut ctx.cache)
            }
            _ => Error::e_explain(ErrorType::InternalError, "cache key without a cached route"),
        }
    }

    fn cache_miss(&self, session: &mut Session, ctx: &mut RequestCtx) {
        cache_hooks::on_miss(session, &ctx.cache);
    }

    async fn cache_hit_filter(
        &self,
        _session: &mut Session,
        _meta: &pingora::cache::CacheMeta,
        _hit: &mut pingora::cache::storage::HitHandler,
        is_fresh: bool,
        ctx: &mut RequestCtx,
    ) -> Result<Option<pingora::cache::ForcedFreshness>> {
        Ok(cache_hooks::hit_filter(&ctx.cache, is_fresh))
    }

    fn response_cache_filter(
        &self,
        session: &Session,
        resp: &ResponseHeader,
        ctx: &mut RequestCtx,
    ) -> Result<pingora::cache::RespCacheable> {
        match ctx.route_index.and_then(|i| ctx.snapshot.cache(i)) {
            Some(cache) => cache_hooks::response_filter(
                session,
                resp,
                cache,
                &mut ctx.cache,
                SystemTime::now(),
            ),
            // Pingora feeds this to `disable`, which refuses `NeverEnabled`.
            None => Ok(pingora::cache::RespCacheable::Uncacheable(
                pingora::cache::NoCacheReason::StorageError,
            )),
        }
    }

    fn upstream_response_body_filter(
        &self,
        session: &mut Session,
        body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut RequestCtx,
    ) -> Result<Option<Duration>> {
        cache_hooks::body_chunk(session, body, &mut ctx.cache);
        Ok(None)
    }

    /// Stale content is never served.
    fn should_serve_stale(
        &self,
        _session: &mut Session,
        _ctx: &mut RequestCtx,
        _error: Option<&Error>,
    ) -> bool {
        false
    }

    async fn upstream_response_filter(
        &self,
        _session: &mut Session,
        upstream_response: &mut ResponseHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        ctx.upstream_status = Some(upstream_response.status.as_u16());
        ctx.upstream_time = ctx.upstream_started.map(|t| t.elapsed());
        // The outcome is fixed at the final head (spec §5): a slow client or
        // a long stream never holds a half-open unit past it. Pingora calls
        // this for every interim head too (`100 Continue`, `103 Early
        // Hints`); those leave the ticket for the final head or an error.
        if let Some(outcome) = head_outcome(upstream_response.status.as_u16())
            && let Some(ticket) = ctx.health.take()
            && let Some((state, transition)) = ticket.record(outcome, Instant::now())
        {
            health::report(&*self.telemetry, &state, &transition);
        }
        // Route filters (§5.5): the response header modifier, before the
        // CORS step in `response_filter` so it cannot undo it (it may not
        // name `access-control-*`). The cache copies a 304 after it, so a
        // revalidation is judged on the head the operator steered.
        if let Some(index) = ctx.route_index {
            cache_hooks::upstream_head(
                &ctx.snapshot.config().routes[index],
                upstream_response,
                &mut ctx.cache,
            )?;
        }
        Ok(())
    }

    async fn response_filter(
        &self,
        session: &mut Session,
        response: &mut ResponseHeader,
        ctx: &mut RequestCtx,
    ) -> Result<()> {
        // Last moment a deadline can still become a 504 for the client.
        ctx.deadline.check()?;
        cache_hooks::note_response(session, response, &mut ctx.cache);
        if let Some(state) = &ctx.cors {
            state.apply(response)?;
        }
        response.insert_header("x-request-id", ctx.request_id.as_str())
    }

    fn response_body_filter(
        &self,
        _session: &mut Session,
        _body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut RequestCtx,
    ) -> Result<Option<Duration>> {
        ctx.lifecycle.check_chunk()?;
        ctx.deadline.check()?;
        Ok(None)
    }

    fn fail_to_connect(
        &self,
        _session: &mut Session,
        _peer: &HttpPeer,
        _ctx: &mut RequestCtx,
        mut e: Box<Error>,
    ) -> Box<Error> {
        // A new connection that fails (refused, timeout, TLS) is never
        // retried: only a reused one can be stale (`error_while_proxy`).
        e.set_retry(false);
        e
    }

    fn error_while_proxy(
        &self,
        peer: &HttpPeer,
        session: &mut Session,
        e: Box<Error>,
        ctx: &mut RequestCtx,
        client_reused: bool,
    ) -> Box<Error> {
        let body_empty = session.as_mut().is_body_empty();
        let facts = RetryFacts {
            reused_only: e.retry == RetryType::ReusedOnly,
            client_reused,
            replayable: replayable_request(session.req_header(), body_empty),
            retry_buffer_truncated: session.as_ref().retry_buffer_truncated(),
            body_bytes_read: session.body_bytes_read(),
            no_head_bytes: no_response_head_bytes(e.context.as_ref().map(|c| c.as_str())),
            response_started: ctx.upstream_status.is_some() || session.response_written().is_some(),
            stream: ctx.stream || session.was_upgraded(),
            already_retried: ctx.retried,
            deadline_expired: ctx.deadline.expired(),
        };
        let retry = stale_reuse_retry(&facts);
        // Retried or not, a try that ended with the stale signal is neutral
        // for passive health (spec §5).
        ctx.stale_try = stale_signal(&facts);
        let mut e = e.more_context(format!("peer: {peer}"));
        e.set_retry(retry);
        if retry {
            ctx.retried = true;
            ctx.retry_peer = Some(Box::new(peer.clone()));
        }
        e
    }

    async fn fail_to_proxy(
        &self,
        session: &mut Session,
        e: &Error,
        ctx: &mut RequestCtx,
    ) -> FailToProxy {
        let (status, mut code) = classify(e);
        // A timeout shortened by the total deadline is the deadline's doing.
        if status == 504 && ctx.deadline.expired() {
            code = DEADLINE_EXCEEDED;
        }
        ctx.error = Some(code);
        // The final try's failure (spec §5). Neutral codes drop the ticket,
        // which returns a half-open unit. So does a failure on an open
        // connection while the client had not sent its whole request body:
        // a client that stalls its upload past `upstream_header_ms` must not
        // eject the endpoint.
        if let Some(ticket) = ctx.health.take()
            && let Some(outcome) = passive_failure(
                e,
                code,
                ctx.stale_try,
                upload_unfinished(ctx.upstream_connected, session.as_mut().is_body_done()),
            )
            && let Some((state, transition)) = ticket.record(outcome, Instant::now())
        {
            health::report(&*self.telemetry, &state, &transition);
        }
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
        let route_filters = ctx
            .route_index
            .and_then(|i| config.routes[i].filters.as_ref());
        let peer = peer_ip(session);
        let client = ctx.client.as_ref();
        let request = session.req_header();
        let obs = Observation {
            request_id: &ctx.request_id,
            generation: ctx.snapshot.generation(),
            listener_id: &self.listener_id,
            protocol: if session.is_http2() {
                "h2"
            } else if request.version == pingora::http::Version::HTTP_10 {
                "http/1.0"
            } else {
                "http/1.1"
            },
            tls: session.digest().is_some_and(|d| d.ssl_digest.is_some()),
            client_ip: client.map_or(peer, |c| c.client),
            peer_ip: peer,
            client_ip_fallback: client.and_then(|c| c.fallback).map(|f| f.as_str()),
            cors: ctx.cors_outcome,
            method: request.method.as_str(),
            path: request.uri.path(),
            route_id,
            backend_id: ctx.backend_id.as_deref(),
            upstream: ctx.upstream,
            status,
            upstream_status: ctx.upstream_status,
            error,
            duration: ctx.started.elapsed(),
            pre_upstream: ctx.pre_upstream,
            upstream_time: ctx.upstream_time,
            bytes_in: session.body_bytes_read() as u64,
            bytes_out: session.body_bytes_sent() as u64,
            stream: ctx.stream,
            deadline_exceeded: error == Some(DEADLINE_EXCEEDED),
            jwt_policy: jwt_policy_id(ctx.identity.as_ref()),
            auth_method: ctx.identity.as_ref().map(|i| i.method.as_str()),
            auth_policy: ctx.auth_attempt.as_ref().map(|a| a.policy_id.as_str()),
            auth_attempt_method: ctx.auth_attempt.as_ref().map(|a| a.method.as_str()),
            credential_id: ctx
                .identity
                .as_ref()
                .and_then(|i| i.credential_id.as_deref()),
            consumer_id: ctx.identity.as_ref().and_then(|i| i.consumer.as_deref()),
            identity_headers_dropped: ctx.identity_headers_dropped,
            policy: ctx.policy_outcome,
            plugin: ctx.plugin_outcome,
            plugin_id: ctx.plugin_id.as_deref(),
            plugin_error: ctx.plugin_error,
            plugin_stage: ctx.plugin_stage,
            python_calls: &ctx.python_calls,
            retried: ctx.retried,
            rewrite: route_filters.is_some_and(|f| f.rewrite.is_some()).then(|| {
                RewriteObservation {
                    original_path: request.uri.path(),
                    effective_path: ctx
                        .rewrite
                        .as_ref()
                        .map_or(request.uri.path(), |r| r.effective.path.as_str()),
                    effective_host: ctx
                        .rewrite
                        .as_ref()
                        .and_then(|r| r.effective.host.as_deref()),
                }
            }),
            cache: cache_hooks::observation(session, &ctx.cache),
        };
        self.telemetry.observe(&obs);
        if let Some(line) = access_line(events::level().into(), &obs) {
            self.log.record(&line);
        }
    }
}

/// The id of the JWT policy that validated the request, for the access
/// log. An identity from another method (an API key) names no JWT policy.
fn jwt_policy_id(identity: Option<&Identity>) -> Option<&str> {
    identity
        .filter(|i| i.method == AuthMethod::Jwt)
        .map(|i| i.policy_id.as_str())
}

/// The introspection step of a request: `None` when the route binds no
/// `introspection` policy. Otherwise what the policy made of the request's
/// credential: absent, verified by the endpoint (cached or fresh) or refused.
/// A route whose policy has no bound client (a snapshot that was never given
/// its secrets) is refused as unavailable, never let through.
async fn introspection_step(
    snapshot: &Snapshot,
    route: &gateway_config::CompiledRoute,
    request: &RequestHeader,
    client: Option<IpAddr>,
    telemetry: &dyn Telemetry,
) -> Option<Bearer> {
    let core = snapshot.policies().introspection_for(&route.policy_ids)?;
    let Some(client_set) = snapshot
        .introspection()
        .and_then(|set| set.for_route(snapshot.policies(), &route.policy_ids))
    else {
        // Counted and reported like an endpoint that cannot answer, so a fault in the
        // binding shows in the metrics and the event stream and not only in the access log.
        telemetry.introspection(
            core.policy_id(),
            crate::introspection::outcome::UNAVAILABLE,
            None,
            0,
        );
        crate::introspection::report_unbound(core.policy_id());
        return Some(Bearer::Failed(
            gateway_policy::Rejection::IntrospectionUnavailable,
        ));
    };
    let authorization = policy_step::authorization_values(request);
    let answer = client_set
        .authenticate(&authorization, client, Now::current())
        .await;
    telemetry.introspection(
        core.policy_id(),
        answer.outcome,
        answer.call,
        answer.cache_entries as u64,
    );
    Some(answer.bearer())
}

/// Closed-set metric label for a V4 rejection.
fn policy_outcome(rejection: &Rejection) -> PolicyOutcome {
    match rejection {
        Rejection::MissingToken => PolicyOutcome::AuthRejected { reason: "missing" },
        Rejection::InvalidToken => PolicyOutcome::AuthRejected { reason: "invalid" },
        Rejection::InvalidIdentity => PolicyOutcome::AuthRejected { reason: "identity" },
        Rejection::InvalidKey(reason) => PolicyOutcome::AuthRejected {
            reason: reason.as_str(),
        },
        Rejection::CredentialsUnavailable => PolicyOutcome::CredentialsUnavailable {
            reason: "unavailable",
        },
        Rejection::CredentialsStale => PolicyOutcome::CredentialsUnavailable {
            reason: "stale_set",
        },
        Rejection::KeysUnavailable => PolicyOutcome::Unavailable,
        Rejection::Forbidden => PolicyOutcome::Forbidden,
        Rejection::RateLimited { .. } => PolicyOutcome::RateLimited,
        Rejection::ClientCert(reason) => PolicyOutcome::AuthRejected {
            reason: reason.as_str(),
        },
        Rejection::MalformedToken => PolicyOutcome::AuthRejected {
            reason: "malformed",
        },
        Rejection::InactiveToken => PolicyOutcome::AuthRejected { reason: "inactive" },
        // An endpoint that cannot answer is counted like a key set that cannot.
        Rejection::IntrospectionUnavailable => PolicyOutcome::CredentialsUnavailable {
            reason: "unavailable",
        },
        // The miss limiter of an introspection policy: a 429 like a route limit, logged as
        // an authentication refusal of its own so the two never share a counter.
        Rejection::IntrospectionLimited { .. } => PolicyOutcome::AuthRejected { reason: "limited" },
    }
}

/// What the listener's TLS callback read from the client certificate of this
/// connection, if the client sent one.
fn client_cert_of(session: &Session) -> Option<&gateway_policy::ClientCertEvidence> {
    session
        .digest()?
        .ssl_digest
        .as_ref()?
        .extension
        .get::<gateway_policy::ClientCertEvidence>()
}

/// The downstream TCP peer, canonical (IPv4-mapped IPv6 written as IPv4,
/// E1 spec §2.5); `None` for non-IP sockets.
fn peer_ip(session: &Session) -> Option<IpAddr> {
    session
        .client_addr()
        .and_then(|a| a.as_inet())
        .map(|a| a.ip().to_canonical())
}

/// What `error_while_proxy` knows about a failed try.
#[derive(Debug, Clone, Copy)]
struct RetryFacts {
    /// Pingora marked the error `RetryType::ReusedOnly`: reading the
    /// response head hit end-of-stream or an OS-level read error, the
    /// typical failure of a pooled connection the upstream had closed.
    reused_only: bool,
    /// The try used a connection taken from the pool. For an HTTP/2 backend
    /// this holds only while Pingora's default `max_h2_streams` is 1
    /// (`pingora-core-0.9.1/src/upstreams/peer.rs:599`): with more streams a
    /// "reused" connection could be one busy with other requests, and the
    /// retry would cover requests the upstream was still processing.
    client_reused: bool,
    /// A bodiless `GET`, `HEAD` or `OPTIONS` (`replayable_request`).
    replayable: bool,
    /// More request body was read than Pingora's retry buffer holds.
    retry_buffer_truncated: bool,
    /// Request body bytes read from the client so far.
    body_bytes_read: usize,
    /// Pingora's error says no byte of the response head had been read
    /// (`no_response_head_bytes`). False for a partial head followed by a
    /// close, which Pingora also marks `ReusedOnly`.
    no_head_bytes: bool,
    /// The upstream response head arrived, or a response was written.
    response_started: bool,
    /// A WebSocket, gRPC or SSE request, or an upgraded connection.
    stream: bool,
    /// This request already had its one retry.
    already_retried: bool,
    deadline_expired: bool,
}

/// The gateway's only retry: once, for a bodiless `GET`, `HEAD` or
/// `OPTIONS` whose reused pooled connection was closed by the upstream
/// before any byte of the response head arrived. `ReusedOnly` resolved by
/// `client_reused` and an untruncated retry buffer are Pingora 0.9.1's own
/// default (`ProxyHttp::error_while_proxy`); every other condition narrows
/// it, and every other failure keeps retries off.
///
/// Defence in depth: `response_started` cannot be true while `ReusedOnly`
/// holds (Pingora sets it only before a response head exists), and
/// `retry_buffer_truncated` implies `body_bytes_read > 0`. They stay so
/// that a Pingora change cannot widen the retry silently.
fn stale_reuse_retry(f: &RetryFacts) -> bool {
    f.reused_only
        && f.client_reused
        && f.replayable
        && !f.retry_buffer_truncated
        && f.body_bytes_read == 0
        && f.no_head_bytes
        && !f.response_started
        && !f.stream
        && !f.already_retried
        && !f.deadline_expired
}

/// The ADR-019 stale-connection signal: a reused pooled connection that
/// Pingora marked `ReusedOnly` and that closed before any byte of the
/// response head. It says nothing about the endpoint, whether or not the
/// request is retried, so passive health ignores the try (spec §5).
fn stale_signal(f: &RetryFacts) -> bool {
    f.reused_only && f.client_reused && f.no_head_bytes
}

/// Passive outcome of an upstream response head: 5xx is a failure, any
/// other final head a success. `None` for an interim head (1xx other than
/// `101`): the ticket stays with the request (spec §5).
fn head_outcome(status: u16) -> Option<PassiveOutcome> {
    match status {
        100..=199 if status != 101 => None,
        500..=599 => Some(PassiveOutcome::Failure(Cause::Status5xx)),
        _ => Some(PassiveOutcome::Success),
    }
}

/// Passive outcome of a final try that failed with error `e`, which the
/// access log reports as `code` (`classify`, after the deadline
/// substitution).
///
/// A failure while `upload_unfinished` (see there) is neutral (spec §5,
/// controller decision 2026-12-14). Otherwise an HTTP/2 stream the upstream
/// reset before the final head is logged `upstream_invalid` but counts as a
/// `connect` failure (spec §5, controller decision 2026-12-14), and
/// `failure_outcome` decides the rest.
fn passive_failure(
    e: &Error,
    code: &str,
    stale_try: bool,
    upload_unfinished: bool,
) -> Option<PassiveOutcome> {
    if upload_unfinished {
        return None;
    }
    if !stale_try && h2_stream_reset_by_upstream(e) {
        return Some(PassiveOutcome::Failure(Cause::Connect));
    }
    failure_outcome(code, stale_try)
}

/// The try failed on an open upstream connection (`connected`) while the
/// gateway had not yet read the client's whole request body (`body_done`
/// is Pingora's `is_body_done()`: true for a bodiless request and for one
/// read to its end). The upstream read timeout runs while the body is
/// still being forwarded, so a client that pauses its upload would
/// otherwise turn its own stall into a `timeout` against a healthy
/// endpoint, and enough such clients could eject every endpoint.
///
/// A connect, TLS-handshake or connect-timeout failure happens before the
/// connection is open, so it counts whatever the body state: no client can
/// cause one, and Pingora has not started reading the body then anyway.
/// Upgrades and streams follow the same rule; a `101` has already taken
/// the ticket at its head.
fn upload_unfinished(connected: bool, body_done: bool) -> bool {
    connected && !body_done
}

/// What h2 0.4 prints for a `RST_STREAM` the peer sent (`h2::Error`'s
/// `Display` for `Kind::Reset(_, _, Initiator::Remote)`). `h2` is not a
/// direct dependency, so the cause is recognised by this text; the E2E test
/// `test_passive_outcomes.py` fails if an h2 upgrade rewords it.
const H2_REMOTE_RESET: &str = "stream error received: ";

/// An upstream `H2Error` whose root cause is a stream reset the upstream
/// sent (Pingora 0.9.1 `v2/client.rs` `handle_read_header_error`, any
/// reason, `REFUSED_STREAM` included). A `GOAWAY`, a reset h2 sent itself
/// and other h2 errors stay neutral. Only called while the ticket is still
/// held, that is before the final head.
fn h2_stream_reset_by_upstream(e: &Error) -> bool {
    matches!(e.etype(), ErrorType::H2Error)
        && matches!(e.esource(), ErrorSource::Upstream)
        && e.root_cause().to_string().starts_with(H2_REMOTE_RESET)
}

/// Passive outcome of a final try that failed with gateway code `code`;
/// `None` is neutral: the total deadline, `upstream_invalid`, a client gone,
/// or a try that ended with the stale signal.
fn failure_outcome(code: &str, stale_try: bool) -> Option<PassiveOutcome> {
    if stale_try {
        return None;
    }
    match code {
        "upstream_unavailable" => Some(PassiveOutcome::Failure(Cause::Connect)),
        "upstream_tls" => Some(PassiveOutcome::Failure(Cause::Tls)),
        "upstream_timeout" => Some(PassiveOutcome::Failure(Cause::Timeout)),
        _ => None,
    }
}

/// A request the stale-connection retry may send again: `GET`, `HEAD` or
/// `OPTIONS` that declares no body in any way. A `Content-Length` (even 0),
/// a `Transfer-Encoding` or an `Expect` header (`100-continue`) rules it
/// out, and so does a body Pingora sees without them (an HTTP/2 request
/// whose HEADERS frame did not end the stream). `PUT`, `DELETE` and `TRACE`
/// are never retried, though RFC 9110 calls the first two idempotent: the
/// project's retry profile (PRD FR-80, ADR-019) allows bodiless reads only.
fn replayable_request(req: &RequestHeader, body_empty: bool) -> bool {
    use pingora::http::Method;
    matches!(req.method, Method::GET | Method::HEAD | Method::OPTIONS)
        && !req.headers.contains_key("content-length")
        && !req.headers.contains_key("transfer-encoding")
        && !req.headers.contains_key("expect")
        && body_empty
}

/// Context Pingora 0.9.1 gives a failed HTTP/1.1 response-head read, both
/// on end-of-stream and on an OS read error, the two `ReusedOnly` sites
/// (`pingora-core-0.9.1/src/protocols/http/v1/client.rs:404-431`). The
/// number after it is `already_read`, the response-head bytes already read
/// from the upstream (`client.rs:368`).
const H1_HEAD_READ_CONTEXT: &str = "while reading response headers, bytes already read: ";
/// Context of the HTTP/2 `ReusedOnly` site, an IO error while waiting for
/// the response HEADERS (`pingora-core-0.9.1/src/protocols/http/v2/client.rs:553-566`).
/// h2 hands over a header block only whole, so there is no partial head.
const H2_HEAD_READ_CONTEXT: &str = "while reading h2 header";

/// True only when Pingora's error context proves that no byte of the
/// response head had been read: exactly `bytes already read: 0` for
/// HTTP/1.1, or the HTTP/2 head-read context. A partial head followed by a
/// close is `ReusedOnly` in Pingora as well, but it shows the upstream had
/// started answering, so it is not retried. Any other or missing context
/// (for example a Pingora upgrade that reworded it) also gives false: the
/// retry fails closed, and `pingora_context_*` unit tests fail loudly.
fn no_response_head_bytes(context: Option<&str>) -> bool {
    match context {
        Some(H2_HEAD_READ_CONTEXT) => true,
        Some(c) => c.strip_prefix(H1_HEAD_READ_CONTEXT) == Some("0"),
        None => false,
    }
}

/// Connect and read timeouts of a try, capped to what is left of the total
/// deadline.
fn set_peer_timeouts(
    peer: &mut HttpPeer,
    deadline: &Deadline,
    stream: bool,
    timeouts: &gateway_config::Timeouts,
) {
    let connect = deadline.cap(Duration::from_millis(timeouts.connect_ms));
    peer.options.connection_timeout = Some(connect);
    if deadline.is_set() {
        peer.options.total_connection_timeout = Some(connect);
    }
    // Pingora 0.9.1 applies one read timeout to the response head and to
    // every body read, fixed before the request is sent, so a stream
    // request gets the stream idle limit for both.
    let read_ms = if stream {
        timeouts.stream_idle()
    } else {
        timeouts.upstream_header_ms
    };
    peer.options.read_timeout = Some(deadline.cap(Duration::from_millis(read_ms)));
}

/// Downstream write timeout: a stream may stay quiet for `stream_idle_ms`;
/// any other request gets `idle_ms`, shortened to what is left of its
/// total deadline.
fn write_timeout(
    deadline: &Deadline,
    stream: bool,
    timeouts: &gateway_config::Timeouts,
) -> Duration {
    if stream {
        Duration::from_millis(timeouts.stream_idle())
    } else {
        deadline.cap(Duration::from_millis(timeouts.idle_ms))
    }
}

/// A TLS peer needs a non-empty SNI: Pingora's connector turns certificate
/// and hostname verification off when the SNI is empty.
fn tls_sni_is_valid(tls: bool, sni: &str) -> bool {
    !tls || !sni.is_empty()
}

/// Maps a proxy failure to the gateway status and error code.
/// Status 0 means the client is gone and no response can be written.
pub fn classify(e: &Error) -> (u16, &'static str) {
    use ErrorType::*;
    let upstream = matches!(e.esource(), ErrorSource::Upstream);
    match e.etype() {
        Custom(crate::lifecycle::GENERATION_DRAINED) => (503, "generation_drained"),
        Custom(code) if *code == NO_HEALTHY_UPSTREAM => (503, NO_HEALTHY_UPSTREAM),
        HTTPStatus(413) => (413, "body_too_large"),
        Custom(code) if *code == DEADLINE_EXCEEDED => (504, DEADLINE_EXCEEDED),
        HTTPStatus(code) => (*code, "gateway_error"),
        TLSHandshakeFailure | InvalidCert | HandshakeError | TLSWantX509Lookup if upstream => {
            (502, "upstream_tls")
        }
        TLSHandshakeTimedout if upstream => (504, "upstream_timeout"),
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

/// Every forwarding header the client sent is removed, and one
/// `x-forwarded-for` is set to `forwarded_for` (omitted when `None`, i.e.
/// the peer is unknown): `client, chain…, peer` when the client was
/// resolved through a trusted proxy (`client_ip::Resolved::forwarded_for`),
/// else the peer. Headers from untrusted peers never reach the upstream.
fn sanitize_forwarding_headers(
    request: &mut RequestHeader,
    forwarded_for: Option<&str>,
) -> Result<()> {
    for name in FORWARDING_HEADERS {
        request.remove_header(name);
    }
    match forwarded_for {
        Some(value) => request.insert_header("x-forwarded-for", value.to_string()),
        None => Ok(()),
    }
}

/// The forwarding headers of the upstream request. A request the cache is
/// enabled for is answered for every caller, so it carries no per-caller
/// address, and on a route that binds `cors` (where the gateway owns CORS) no
/// `Origin` either.
fn forward_headers(
    request: &mut RequestHeader,
    forwarded_for: Option<&str>,
    cache_enabled: bool,
    cors_bound: bool,
) -> Result<()> {
    let caller = if cache_enabled { None } else { forwarded_for };
    sanitize_forwarding_headers(request, caller)?;
    if cache_enabled && cors_bound {
        request.remove_header("origin");
    }
    Ok(())
}

/// The client-supplied forwarding headers the gateway removes (or rewrites)
/// before the upstream sees a request; the cache's eligibility scan skips the
/// same names.
pub(crate) const FORWARDING_HEADERS: [&str; 5] = [
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
];

/// Writes a gateway-generated error and stops processing the request.
async fn respond(
    session: &mut Session,
    ctx: &mut RequestCtx,
    status: u16,
    code: &'static str,
) -> Result<bool> {
    respond_with(session, ctx, status, code, &[]).await
}

/// The head of a gateway error response. The extra headers are appended, not
/// inserted: a refusal on a route with several authenticators carries one
/// `WWW-Authenticate` line per bound method, and each must reach the client.
fn error_head(
    status: u16,
    body_len: usize,
    request_id: &str,
    headers: &[(&'static str, String)],
) -> Result<ResponseHeader> {
    let mut response = ResponseHeader::build(status, Some(4))?;
    response.insert_header("content-type", "application/json")?;
    response.insert_header("content-length", body_len.to_string())?;
    response.insert_header("cache-control", "no-store")?;
    response.insert_header("x-request-id", request_id)?;
    for (name, value) in headers {
        response.append_header(*name, value.as_str())?;
    }
    Ok(response)
}

/// `respond` with extra response headers (`WWW-Authenticate`, `Retry-After`).
async fn respond_with(
    session: &mut Session,
    ctx: &mut RequestCtx,
    status: u16,
    code: &'static str,
    headers: &[(&'static str, String)],
) -> Result<bool> {
    ctx.error = Some(code);
    let body = Bytes::from(json!({ "code": code, "request_id": ctx.request_id }).to_string());
    let head_only = session.req_header().method == "HEAD";
    let mut response = error_head(status, body.len(), ctx.request_id.as_str(), headers)?;
    // Every gateway error after route match carries the route's CORS
    // headers (E1 spec §3.4).
    if let Some(state) = &ctx.cors {
        state.apply(&mut response)?;
    }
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

/// The rest of the upstream request, after the forwarding headers were
/// sanitised: first every header a Python plugin of the route owns is
/// removed, so a client's value never reaches the upstream (spec §10, T8) in
/// any outcome (applied, bypassed, or a plugin that did not write it); then
/// the route filters (§5.6), the request header modifier and the URL and
/// host rewrite, so that only what the administrator's filter or the plugin
/// sets can be seen; then the plugin mutations, which can re-set a header the
/// filter removed; `x-request-id` last.
fn shape_upstream_request(
    snapshot: &Snapshot,
    route_index: Option<usize>,
    rewrite: Option<&Rewrite>,
    mutations: &[gateway_lua::HeaderMutation],
    request_id: &str,
    upstream_request: &mut RequestHeader,
) -> Result<()> {
    if let Some(index) = route_index {
        if let Some(python) = snapshot.python() {
            strip_owned_headers(python, index, upstream_request);
        }
        let route = &snapshot.config().routes[index];
        rewrite::apply(route, rewrite, upstream_request)?;
    }
    plugin_step::apply(upstream_request, mutations)?;
    upstream_request.insert_header("x-request-id", request_id)
}

/// Removes the headers the route's Python entries own.
fn strip_owned_headers(python: &PythonSet, route_index: usize, request: &mut RequestHeader) {
    for name in python.owned_headers(route_index) {
        request.remove_header(name.as_str());
    }
}

/// The response head of a valid Python plugin reject (spec §8, §10): the
/// plugin's status and at most the three allowed headers. The gateway adds
/// `content-length`, `cache-control: no-store`, `x-request-id`,
/// `x-content-type-options: nosniff`, the route's CORS headers, and a
/// `content-type: text/plain; charset=utf-8` when there is a body and the
/// plugin set none.
fn rejection_head(
    rejection: &PluginRejection,
    request_id: &str,
    cors: Option<&CorsState>,
) -> Result<ResponseHeader> {
    let mut response = ResponseHeader::build(rejection.status, Some(8))?;
    let mut typed = false;
    for (name, value) in &rejection.headers {
        typed |= *name == "content-type";
        response.insert_header(*name, value.as_str())?;
    }
    if !rejection.body.is_empty() && !typed {
        response.insert_header("content-type", "text/plain; charset=utf-8")?;
    }
    response.insert_header("x-content-type-options", "nosniff")?;
    response.insert_header("content-length", rejection.body.len().to_string())?;
    response.insert_header("cache-control", "no-store")?;
    response.insert_header("x-request-id", request_id)?;
    if let Some(state) = cors {
        state.apply(&mut response)?;
    }
    Ok(response)
}

/// Answers a valid Python plugin reject: see `rejection_head`. The access log
/// carries `error: plugin_rejected`.
async fn respond_rejection(
    session: &mut Session,
    ctx: &mut RequestCtx,
    rejection: PluginRejection,
) -> Result<bool> {
    ctx.error = Some("plugin_rejected");
    let head_only = session.req_header().method == "HEAD";
    let response = rejection_head(&rejection, &ctx.request_id, ctx.cors.as_ref())?;
    let body = Bytes::from(rejection.body);
    // The request body may be unread; never reuse the connection.
    session.set_keepalive(None);
    let no_body = head_only || body.is_empty();
    session
        .write_response_header(Box::new(response), no_body)
        .await?;
    if !no_body {
        session.write_response_body(Some(body), true).await?;
    }
    Ok(true)
}

/// Answers an allowed CORS preflight: 204 with the configured CORS headers,
/// no body and no `content-length` (RFC 9110 §8.6). The connection is kept
/// alive only when the preflight declared no body.
async fn respond_preflight(
    session: &mut Session,
    ctx: &mut RequestCtx,
    policy: &gateway_config::CompiledCors,
    allow_origin: &str,
) -> Result<bool> {
    let mut response = ResponseHeader::build(204, Some(7))?;
    cors::preflight_headers(&mut response, policy, allow_origin)?;
    response.insert_header("x-request-id", ctx.request_id.as_str())?;
    if declares_body(session.req_header()) {
        session.set_keepalive(None);
    }
    session
        .write_response_header(Box::new(response), true)
        .await?;
    Ok(true)
}

/// True when the request declares a body: any `transfer-encoding`, or a
/// `content-length` other than 0.
fn declares_body(request: &RequestHeader) -> bool {
    let headers = &request.headers;
    headers.contains_key("transfer-encoding")
        || headers
            .get_all("content-length")
            .iter()
            .any(|v| v.as_bytes().iter().any(|b| *b != b'0'))
}

/// True when the request asks for a long-lived stream: a WebSocket upgrade
/// (`Upgrade: websocket`), a gRPC call (`content-type: application/grpc*`)
/// or an SSE subscription (`Accept: text/event-stream`). Decided from the
/// request because the upstream read timeout is fixed before it is sent.
fn is_stream_request(request: &RequestHeader) -> bool {
    let values = |name: &'static str| {
        request
            .headers
            .get_all(name)
            .into_iter()
            .filter_map(|v| v.to_str().ok())
    };
    let has_token = |name: &'static str, token: &str| {
        values(name).any(|v| {
            v.split(',').any(|item| {
                let media = item.split(';').next().unwrap_or("").trim();
                media.eq_ignore_ascii_case(token)
            })
        })
    };
    let grpc = values("content-type").next().is_some_and(|v| {
        v.get(..16)
            .is_some_and(|p| p.eq_ignore_ascii_case("application/grpc"))
    });
    has_token("upgrade", "websocket") || grpc || has_token("accept", "text/event-stream")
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

#[cfg(test)]
mod tests {
    use super::{
        H1_HEAD_READ_CONTEXT, RequestCtx, RetryFacts, admit, classify, declares_body, error_head,
        failure_outcome, forward_headers, head_outcome, is_stream_request, no_response_head_bytes,
        passive_failure, replayable_request, sanitize_forwarding_headers, stale_reuse_retry,
        stale_signal, tls_sni_is_valid, upload_unfinished,
    };
    use crate::health::{Cause, PassiveOutcome};
    use crate::limits::InFlight;
    use crate::snapshot::Snapshot;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use gateway_policy::Rejection;
    use pingora::http::RequestHeader;
    use pingora::{Error, ErrorType, RetryType};
    use serde_json::{Value, json};
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    /// A snapshot of the minimal example with `max_in_flight` set.
    fn snapshot(generation: u64, max_in_flight: u64) -> Arc<Snapshot> {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["limits"]["max_in_flight"] = json!(max_in_flight);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        Arc::new(Snapshot::prepare(config, generation).unwrap())
    }

    #[test]
    fn a_request_pins_the_drain_of_the_snapshot_it_started_on() {
        let old = snapshot(1, 10);
        let new = snapshot(2, 10);
        let ctx = RequestCtx::new(Arc::clone(&old));
        assert!(ctx.lifecycle.check_chunk().is_ok());
        // The reload drains the old generation: its request fails the next
        // chunk. The new generation's drain is a different one.
        new.drain().start(Instant::now() - Duration::from_secs(1));
        assert!(ctx.lifecycle.check_chunk().is_ok());
        old.drain().start(Instant::now() - Duration::from_secs(1));
        let error = ctx.lifecycle.check_chunk().unwrap_err();
        assert_eq!(classify(&error), (503, "generation_drained"));
    }

    #[test]
    fn admission_compares_the_shared_count_with_the_pinned_snapshots_limit() {
        let in_flight = InFlight::new();
        let strict = snapshot(1, 1);
        let roomy = snapshot(2, 3);
        let first = admit(&strict, &in_flight).expect("one slot");
        // A request pinned to the strict generation is turned away at once...
        assert!(admit(&strict, &in_flight).is_none());
        // ...while one pinned to the roomy generation still fits.
        let second = admit(&roomy, &in_flight).expect("limit 3, one in use");
        let third = admit(&roomy, &in_flight).expect("limit 3, two in use");
        assert!(admit(&roomy, &in_flight).is_none());
        assert_eq!(in_flight.current(), 3);
        drop((first, second, third));
        assert_eq!(in_flight.current(), 0);
        assert!(admit(&strict, &in_flight).is_some());
    }

    /// A snapshot whose one route binds an API key policy and an
    /// introspection policy.
    fn key_and_bearer_snapshot() -> Arc<Snapshot> {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["credential_sets"] = json!([{"id": "partners", "kind": "api_key"}]);
        doc["spec"]["policies"] = json!([
            {
                "id": "partners-key", "kind": "api_key", "credential_set": "partners",
                "allow_any_authenticated": true
            },
            {
                "id": "idp", "kind": "introspection",
                "endpoint": "https://idp.example.test/introspect",
                "issuer": "https://idp.example.test", "audience": "orders",
                "client_auth": {"type": "bearer", "token_ref": "idp-token"},
                "allow_any_authenticated": true
            }
        ]);
        doc["spec"]["routes"][0]["policy_ids"] = json!(["partners-key", "idp"]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        Arc::new(Snapshot::prepare(config, 1).unwrap())
    }

    #[test]
    fn a_refusal_sends_one_challenge_line_per_bound_method() {
        let snapshot = key_and_bearer_snapshot();
        let route = &snapshot.config().routes[0];
        let headers = snapshot
            .policies()
            .response_headers(&route.policy_ids, Rejection::MissingToken);
        let head = error_head(401, 2, "req-1", &headers).unwrap();
        let challenges: Vec<&str> = head
            .headers
            .get_all("www-authenticate")
            .iter()
            .map(|value| value.to_str().unwrap())
            .collect();
        assert_eq!(challenges, ["Bearer", "ApiKey header=\"x-api-key\""]);
    }

    #[test]
    fn single_valued_error_headers_are_written_once() {
        let head = error_head(503, 2, "req-1", &[("retry-after", "5".to_string())]).unwrap();
        for (name, expected) in [
            ("content-type", "application/json"),
            ("content-length", "2"),
            ("cache-control", "no-store"),
            ("x-request-id", "req-1"),
            ("retry-after", "5"),
        ] {
            let values: Vec<&str> = head
                .headers
                .get_all(name)
                .iter()
                .map(|value| value.to_str().unwrap())
                .collect();
            assert_eq!(values, [expected], "{name}");
        }
    }

    fn request(headers: &[(&str, &str)]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/api", None).unwrap();
        for (name, value) in headers {
            request.append_header(name.to_string(), *value).unwrap();
        }
        request
    }

    #[test]
    fn stream_requests_are_websocket_grpc_or_sse() {
        for headers in [
            &[("upgrade", "websocket"), ("connection", "upgrade")][..],
            &[("upgrade", "WebSocket")],
            &[("upgrade", "h2c, websocket")],
            &[("content-type", "application/grpc")],
            &[("content-type", "application/grpc+proto")],
            &[("content-type", "Application/GRPC-web")],
            &[("accept", "text/event-stream")],
            &[("accept", "text/html, Text/Event-Stream;q=0.9")],
        ] {
            assert!(is_stream_request(&request(headers)), "{headers:?}");
        }
    }

    #[test]
    fn ordinary_requests_are_not_streams() {
        for headers in [
            &[][..],
            &[("accept", "application/json")],
            &[("accept", "text/event-streamx")],
            &[("content-type", "application/json")],
            &[("content-type", "application/grp")],
            &[("upgrade", "h2c")],
            &[("x-upgrade", "websocket")],
        ] {
            assert!(!is_stream_request(&request(headers)), "{headers:?}");
        }
    }

    #[test]
    fn an_expired_deadline_is_504_deadline_exceeded() {
        let e = Error::explain(
            ErrorType::Custom(crate::deadline::DEADLINE_EXCEEDED),
            "late",
        );
        assert_eq!(classify(&e), (504, "deadline_exceeded"));
    }

    #[test]
    fn upstream_tls_failures_are_502_upstream_tls() {
        for etype in [
            ErrorType::TLSHandshakeFailure,
            ErrorType::InvalidCert,
            ErrorType::HandshakeError,
            ErrorType::TLSWantX509Lookup,
        ] {
            let e = Error::explain(etype, "handshake").into_up();
            assert_eq!(classify(&e), (502, "upstream_tls"));
        }
        let timeout = Error::explain(ErrorType::TLSHandshakeTimedout, "slow").into_up();
        assert_eq!(classify(&timeout), (504, "upstream_timeout"));
    }

    /// A GET whose reused pooled connection closed before any response.
    fn stale_get() -> RetryFacts {
        RetryFacts {
            reused_only: true,
            client_reused: true,
            replayable: true,
            retry_buffer_truncated: false,
            body_bytes_read: 0,
            no_head_bytes: true,
            response_started: false,
            stream: false,
            already_retried: false,
            deadline_expired: false,
        }
    }

    #[test]
    fn a_stale_reused_connection_is_retried() {
        assert!(stale_reuse_retry(&stale_get()));
    }

    #[test]
    fn every_other_failure_is_not_retried() {
        let base = stale_get();
        for (name, facts) in [
            (
                "not ReusedOnly (timeout, TLS, write error, ...)",
                RetryFacts {
                    reused_only: false,
                    ..base
                },
            ),
            (
                "fresh connection",
                RetryFacts {
                    client_reused: false,
                    ..base
                },
            ),
            (
                "not a bodiless GET, HEAD or OPTIONS",
                RetryFacts {
                    replayable: false,
                    ..base
                },
            ),
            (
                "retry buffer truncated",
                RetryFacts {
                    retry_buffer_truncated: true,
                    ..base
                },
            ),
            (
                "request body already read and sent",
                RetryFacts {
                    body_bytes_read: 1,
                    ..base
                },
            ),
            (
                "part of the response head already read",
                RetryFacts {
                    no_head_bytes: false,
                    ..base
                },
            ),
            (
                "response already started",
                RetryFacts {
                    response_started: true,
                    ..base
                },
            ),
            (
                "stream or upgrade",
                RetryFacts {
                    stream: true,
                    ..base
                },
            ),
            (
                "second failure",
                RetryFacts {
                    already_retried: true,
                    ..base
                },
            ),
            (
                "total deadline over",
                RetryFacts {
                    deadline_expired: true,
                    ..base
                },
            ),
        ] {
            assert!(!stale_reuse_retry(&facts), "{name}");
        }
    }

    fn upstream_req(method: &str, headers: &[(&'static str, &str)]) -> RequestHeader {
        let mut req = RequestHeader::build(method, b"/api/x", None).unwrap();
        for (name, value) in headers {
            req.insert_header(*name, *value).unwrap();
        }
        req
    }

    #[test]
    fn only_bodiless_get_head_and_options_are_replayable() {
        for method in ["GET", "HEAD", "OPTIONS"] {
            assert!(
                replayable_request(&upstream_req(method, &[]), true),
                "{method}"
            );
        }
        // Idempotent by RFC 9110 or not, every other method is never retried.
        for method in ["PUT", "DELETE", "TRACE", "POST", "PATCH", "CONNECT"] {
            assert!(
                !replayable_request(&upstream_req(method, &[]), true),
                "{method}"
            );
        }
    }

    #[test]
    fn any_body_framing_or_expect_rules_out_a_replay() {
        for header in [
            ("content-length", "0"),
            ("content-length", "5"),
            ("transfer-encoding", "chunked"),
            ("expect", "100-continue"),
        ] {
            assert!(
                !replayable_request(&upstream_req("GET", &[header]), true),
                "{header:?}"
            );
        }
        // A body Pingora sees without framing headers (h2 DATA frames).
        assert!(!replayable_request(&upstream_req("GET", &[]), false));
    }

    #[test]
    fn only_a_head_read_with_no_byte_read_counts_as_no_response() {
        assert!(no_response_head_bytes(Some(
            "while reading response headers, bytes already read: 0"
        )));
        assert!(no_response_head_bytes(Some("while reading h2 header")));
        for context in [
            Some("while reading response headers, bytes already read: 18"),
            Some("while reading response headers, bytes already read: 01"),
            Some("while reading response headers, bytes already read: 0 "),
            Some("while reading response headers"),
            Some("something else entirely"),
            None,
        ] {
            assert!(!no_response_head_bytes(context), "{context:?}");
        }
    }

    /// The error Pingora 0.9.1 itself returns when an HTTP/1.1 upstream
    /// sends `sent` and then closes the connection.
    fn pingora_head_read_error(sent: &'static [u8]) -> Box<Error> {
        use pingora::protocols::http::v1::client::HttpSession;
        use tokio::io::AsyncWriteExt;
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        rt.block_on(async {
            let (client, mut upstream) = tokio::io::duplex(4096);
            upstream.write_all(sent).await.unwrap();
            drop(upstream);
            let mut session = HttpSession::new(Box::new(client));
            session.read_response().await.unwrap_err()
        })
    }

    fn context(e: &Error) -> Option<&str> {
        e.context.as_ref().map(|c| c.as_str())
    }

    /// Guards the pinned Pingora text: if an upgrade rewords the context,
    /// this fails instead of the retry widening or silently stopping.
    #[test]
    fn pingora_context_of_a_close_before_any_head_byte_allows_the_retry() {
        let e = pingora_head_read_error(b"");
        assert_eq!(e.etype, ErrorType::ConnectionClosed);
        assert_eq!(e.retry, RetryType::ReusedOnly);
        assert_eq!(
            context(&e),
            Some("while reading response headers, bytes already read: 0")
        );
        assert!(no_response_head_bytes(context(&e)));
    }

    #[test]
    fn pingora_context_of_a_partial_head_then_close_refuses_the_retry() {
        let partial: &[u8] = b"HTTP/1.1 200 OK\r\ncontent-";
        let e = pingora_head_read_error(partial);
        assert_eq!(e.etype, ErrorType::ConnectionClosed);
        // Pingora still marks it ReusedOnly: only the context tells them apart.
        assert_eq!(e.retry, RetryType::ReusedOnly);
        let expected = format!("{H1_HEAD_READ_CONTEXT}{}", partial.len());
        assert_eq!(context(&e), Some(expected.as_str()));
        assert!(!no_response_head_bytes(context(&e)));
    }

    #[test]
    fn tls_peer_requires_a_non_empty_sni() {
        assert!(!tls_sni_is_valid(true, ""));
        assert!(tls_sni_is_valid(true, "echo.internal"));
        assert!(tls_sni_is_valid(false, ""));
    }

    #[test]
    fn forwarding_headers_are_replaced_by_the_peer_ip() {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        for (name, value) in [
            ("x-forwarded-for", "6.6.6.6"),
            ("forwarded", "for=6.6.6.6"),
            ("x-forwarded-host", "evil"),
            ("x-forwarded-proto", "https"),
            ("x-real-ip", "6.6.6.6"),
            ("x-other", "kept"),
        ] {
            request.append_header(name, value).unwrap();
        }
        request.append_header("x-forwarded-for", "7.7.7.7").unwrap();
        sanitize_forwarding_headers(&mut request, Some("10.1.2.3")).unwrap();
        let xff: Vec<_> = request.headers.get_all("x-forwarded-for").iter().collect();
        assert_eq!(xff, ["10.1.2.3"]);
        for name in [
            "forwarded",
            "x-forwarded-host",
            "x-forwarded-proto",
            "x-real-ip",
        ] {
            assert!(request.headers.get(name).is_none(), "{name}");
        }
        assert_eq!(request.headers.get("x-other").unwrap(), "kept");
    }

    #[test]
    fn a_cache_enabled_request_carries_no_caller_address_and_no_origin_on_a_cors_route() {
        let request = || {
            let mut request = RequestHeader::build("GET", b"/", None).unwrap();
            request.append_header("x-forwarded-for", "6.6.6.6").unwrap();
            request
                .append_header("origin", "https://a.example")
                .unwrap();
            request
        };
        let seen = |cache_enabled, cors_bound| {
            let mut request = request();
            forward_headers(&mut request, Some("10.1.2.3"), cache_enabled, cors_bound).unwrap();
            (
                request
                    .headers
                    .get("x-forwarded-for")
                    .map(|v| v.to_str().unwrap().to_string()),
                request.headers.contains_key("origin"),
            )
        };
        let caller = Some("10.1.2.3".to_string());
        assert_eq!(seen(false, false), (caller.clone(), true));
        assert_eq!(seen(false, true), (caller, true));
        assert_eq!(seen(true, false), (None, true));
        assert_eq!(seen(true, true), (None, false));
    }

    #[test]
    fn forwarding_headers_are_removed_when_the_peer_is_unknown() {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request.append_header("x-forwarded-for", "6.6.6.6").unwrap();
        sanitize_forwarding_headers(&mut request, None).unwrap();
        assert!(request.headers.get("x-forwarded-for").is_none());
    }

    #[test]
    fn forwarding_headers_carry_a_resolved_chain() {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request
            .append_header("x-forwarded-for", "6.6.6.6, 203.0.113.7")
            .unwrap();
        request.append_header("forwarded", "for=6.6.6.6").unwrap();
        sanitize_forwarding_headers(&mut request, Some("203.0.113.7, 10.0.0.5")).unwrap();
        let xff: Vec<_> = request.headers.get_all("x-forwarded-for").iter().collect();
        assert_eq!(xff, ["203.0.113.7, 10.0.0.5"]);
        assert!(request.headers.get("forwarded").is_none());
    }

    #[test]
    fn a_preflight_declares_a_body_by_length_or_transfer_encoding() {
        assert!(!declares_body(&request(&[])));
        assert!(!declares_body(&request(&[("content-length", "0")])));
        assert!(!declares_body(&request(&[("content-length", "00")])));
        assert!(declares_body(&request(&[("content-length", "5")])));
        assert!(declares_body(&request(&[("transfer-encoding", "chunked")])));
    }

    #[test]
    fn no_healthy_upstream_is_503() {
        let e = Error::explain(
            ErrorType::Custom(crate::health::NO_HEALTHY_UPSTREAM),
            "none",
        );
        assert_eq!(classify(&e), (503, "no_healthy_upstream"));
    }

    #[test]
    fn a_final_response_head_is_a_passive_success_below_500() {
        for status in [101, 200, 304, 404, 499] {
            assert_eq!(
                head_outcome(status),
                Some(PassiveOutcome::Success),
                "{status}"
            );
        }
        for status in [500, 503, 599] {
            assert_eq!(
                head_outcome(status),
                Some(PassiveOutcome::Failure(Cause::Status5xx)),
                "{status}"
            );
        }
    }

    #[test]
    fn an_interim_head_is_no_outcome_and_leaves_the_ticket() {
        // `100 Continue`, `102 Processing`, `103 Early Hints`: the final head
        // (or an error) decides (spec §5). `101` is final: the upgrade.
        for status in [100, 102, 103, 150, 199] {
            assert_eq!(head_outcome(status), None, "{status}");
        }
    }

    #[test]
    fn final_failures_map_to_passive_outcomes() {
        assert_eq!(
            failure_outcome("upstream_unavailable", false),
            Some(PassiveOutcome::Failure(Cause::Connect))
        );
        assert_eq!(
            failure_outcome("upstream_tls", false),
            Some(PassiveOutcome::Failure(Cause::Tls))
        );
        assert_eq!(
            failure_outcome("upstream_timeout", false),
            Some(PassiveOutcome::Failure(Cause::Timeout))
        );
        for neutral in [
            "deadline_exceeded",
            "upstream_invalid",
            "client_closed",
            "generation_drained",
            "body_too_large",
            "internal_error",
            "no_healthy_upstream",
        ] {
            assert_eq!(failure_outcome(neutral, false), None, "{neutral}");
        }
        for code in ["upstream_unavailable", "upstream_tls", "upstream_timeout"] {
            assert_eq!(
                failure_outcome(code, true),
                None,
                "a stale try is neutral: {code}"
            );
        }
    }

    #[test]
    fn the_stale_signal_does_not_depend_on_whether_the_request_is_retried() {
        assert!(stale_signal(&stale_get()));
        // A POST on a stale pooled connection is not retried (ADR-019) and
        // answered 502, but it says nothing about the endpoint either.
        assert!(stale_signal(&RetryFacts {
            replayable: false,
            body_bytes_read: 12,
            ..stale_get()
        }));
        assert!(!stale_signal(&RetryFacts {
            client_reused: false,
            ..stale_get()
        }));
        assert!(!stale_signal(&RetryFacts {
            reused_only: false,
            ..stale_get()
        }));
        assert!(!stale_signal(&RetryFacts {
            no_head_bytes: false,
            ..stale_get()
        }));
    }

    /// Stands in for the `h2::Error` Pingora wraps (the crate is not a
    /// direct dependency); `Display` is what h2 0.4 prints for each kind.
    #[derive(Debug)]
    struct H2Cause(&'static str);

    impl std::fmt::Display for H2Cause {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            f.write_str(self.0)
        }
    }

    impl std::error::Error for H2Cause {}

    fn upstream_error(etype: ErrorType) -> Box<Error> {
        Error::new(etype).into_up()
    }

    fn h2_error(cause: &'static str) -> Box<Error> {
        Error::because(
            ErrorType::H2Error,
            "while reading h2 header",
            H2Cause(cause),
        )
        .into_up()
    }

    #[test]
    fn classify_feeds_the_passive_failure_of_a_final_try() {
        // The codes `classify` gives are the ones `failure_outcome` matches:
        // renaming one in either place breaks this test.
        let connect = Some(PassiveOutcome::Failure(Cause::Connect));
        for (etype, expected) in [
            (ErrorType::ConnectRefused, connect),
            (ErrorType::ConnectNoRoute, connect),
            (ErrorType::ConnectionClosed, connect),
            (ErrorType::ReadError, connect),
            (
                ErrorType::TLSHandshakeFailure,
                Some(PassiveOutcome::Failure(Cause::Tls)),
            ),
            (
                ErrorType::InvalidCert,
                Some(PassiveOutcome::Failure(Cause::Tls)),
            ),
            (
                ErrorType::ConnectTimedout,
                Some(PassiveOutcome::Failure(Cause::Timeout)),
            ),
            (
                ErrorType::ReadTimedout,
                Some(PassiveOutcome::Failure(Cause::Timeout)),
            ),
            (ErrorType::InvalidHTTPHeader, None),
            (ErrorType::H1Error, None),
        ] {
            let e = upstream_error(etype.clone());
            assert_eq!(
                passive_failure(&e, classify(&e).1, false, false),
                expected,
                "{etype:?}"
            );
        }
        // A client gone is never the endpoint's fault.
        let client = Error::new(ErrorType::ConnectionClosed);
        assert_eq!(
            passive_failure(&client, classify(&client).1, false, false),
            None
        );
    }

    #[test]
    fn an_h2_stream_reset_by_the_upstream_is_a_connect_failure_for_passive_health_only() {
        let reset = h2_error("stream error received: unexpected internal error encountered");
        // The access log keeps `upstream_invalid` (spec §5).
        assert_eq!(classify(&reset), (502, "upstream_invalid"));
        assert_eq!(
            passive_failure(&reset, classify(&reset).1, false, false),
            Some(PassiveOutcome::Failure(Cause::Connect))
        );
        let refused = h2_error(
            "stream error received: refused stream before processing any application logic",
        );
        assert_eq!(
            passive_failure(&refused, classify(&refused).1, false, false),
            Some(PassiveOutcome::Failure(Cause::Connect))
        );
        // Kept off: a stale try, and h2 errors that are not a stream reset
        // by the upstream (a GOAWAY, a reset h2 itself sent, a protocol error).
        assert_eq!(
            passive_failure(&reset, classify(&reset).1, true, false),
            None
        );
        for other in [
            "connection error received: unexpected internal error encountered",
            "stream error detected: unspecific protocol error detected",
            "stream error sent by user: stream no longer needed",
            "protocol error: unspecific protocol error detected",
        ] {
            let e = h2_error(other);
            assert_eq!(
                passive_failure(&e, classify(&e).1, false, false),
                None,
                "{other}"
            );
        }
        // The same cause on the client's side is not the upstream's.
        let downstream = Error::because(
            ErrorType::H2Error,
            "while reading h2 header",
            H2Cause("stream error received: x"),
        );
        assert_eq!(
            passive_failure(&downstream, classify(&downstream).1, false, false),
            None
        );
    }

    #[test]
    fn a_failure_on_an_open_connection_before_the_client_finished_its_body_is_neutral() {
        // Only an open connection with an unfinished body is the client's
        // possible doing.
        assert!(upload_unfinished(true, false));
        assert!(!upload_unfinished(true, true), "body complete");
        assert!(!upload_unfinished(false, false), "connect phase");
        assert!(!upload_unfinished(false, true));
        // Failures on an open connection, the 504 of a client that paused
        // its upload past `upstream_header_ms` first: neutral while the body
        // is unfinished, failures once it is complete.
        let timeout = upstream_error(ErrorType::ReadTimedout);
        assert_eq!(classify(&timeout), (504, "upstream_timeout"));
        for e in [
            timeout,
            upstream_error(ErrorType::WriteTimedout),
            upstream_error(ErrorType::WriteError),
            upstream_error(ErrorType::ConnectionClosed),
            upstream_error(ErrorType::ReadError),
            h2_error("stream error received: unexpected internal error encountered"),
        ] {
            let code = classify(&e).1;
            assert_eq!(
                passive_failure(&e, code, false, upload_unfinished(true, false)),
                None,
                "{e}: neutral while the body is unfinished"
            );
            assert!(
                passive_failure(&e, code, false, upload_unfinished(true, true)).is_some(),
                "{e}: a failure once the body is complete"
            );
        }
        // Connect-phase failures count whatever the body state: Pingora has
        // not opened the connection, let alone read the body.
        for (etype, cause) in [
            (ErrorType::ConnectRefused, Cause::Connect),
            (ErrorType::ConnectNoRoute, Cause::Connect),
            (ErrorType::ConnectTimedout, Cause::Timeout),
            (ErrorType::TLSHandshakeFailure, Cause::Tls),
            (ErrorType::InvalidCert, Cause::Tls),
        ] {
            let e = upstream_error(etype.clone());
            assert_eq!(
                passive_failure(&e, classify(&e).1, false, upload_unfinished(false, false)),
                Some(PassiveOutcome::Failure(cause)),
                "{etype:?}"
            );
        }
        // Neutral stays neutral either way.
        let invalid = upstream_error(ErrorType::InvalidHTTPHeader);
        assert_eq!(
            passive_failure(&invalid, classify(&invalid).1, false, false),
            None
        );
    }

    /// A snapshot of the minimal example whose backend has passive health
    /// with one failure to eject and a one-unit half-open period.
    fn passive_snapshot() -> Arc<Snapshot> {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["backends"][0]["health"] = json!({
            "passive": { "consecutive_failures": 1, "ejection_ms": 1000, "half_open_requests": 1 }
        });
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        Arc::new(Snapshot::prepare(config, 1).unwrap())
    }

    #[test]
    fn dropping_a_request_context_returns_its_half_open_unit() {
        let snapshot = passive_snapshot();
        let state = Arc::clone(&snapshot.health().backend(0).unwrap().states()[0]);
        // Ejected long enough ago that the period is over: half-open now.
        let past = Instant::now() - Duration::from_secs(5);
        assert!(
            state
                .record_passive(PassiveOutcome::Failure(Cause::Connect), None, past)
                .is_some()
        );
        let route = &snapshot.config().routes[0];
        let mut ctx = RequestCtx::new(Arc::clone(&snapshot));
        let ticket = snapshot.pick(route).expect("half-open").ticket;
        assert!(ticket.as_ref().is_some_and(|t| t.is_half_open()));
        ctx.health = ticket;
        assert!(snapshot.pick(route).is_err(), "the only unit is taken");
        drop(ctx);
        assert!(snapshot.pick(route).is_ok(), "the unit came back");
    }

    /// A snapshot of the Python example whose entries have no server (both
    /// fail-open, so the configuration is still prepared), owning `x-gateway`
    /// and `x-tier`. `filters` replaces the route's filters when given.
    fn python_snapshot(filters: Option<Value>, with_python: bool) -> Arc<Snapshot> {
        use crate::python_set::PythonSet;
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-python.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["plugin_servers"][0]["socket_path"] = json!("/tmp/zaaf-proxy-nowhere/s.sock");
        doc["spec"]["plugins"][0]["failure_mode"] = json!("open");
        doc["spec"]["routes"][0]["policy_ids"] = json!([]);
        doc["spec"]["policies"] = json!([]);
        // A second route that binds no plugin, so owned headers differ per route.
        let mut plain = doc["spec"]["routes"][0].clone();
        plain["id"] = json!("plain");
        plain["hostnames"] = json!(["plain.localhost"]);
        plain["plugin_ids"] = json!([]);
        doc["spec"]["routes"].as_array_mut().unwrap().push(plain);
        if let Some(filters) = filters {
            doc["spec"]["routes"][0]["filters"] = filters;
        }
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        let python = PythonSet::prepare(&config, None).unwrap().0.unwrap();
        let snapshot = Snapshot::prepare(config, 1).unwrap();
        Arc::new(snapshot.with_python(with_python.then(|| Arc::new(python))))
    }

    fn client_request() -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/api/x", None).unwrap();
        for (name, value) in [
            ("x-tier", "client"),
            ("x-gateway", "client"),
            ("x-keep", "yes"),
            ("x-request-id", "client-id"),
        ] {
            request.append_header(name, value).unwrap();
        }
        request
    }

    fn values(request: &RequestHeader, name: &str) -> Vec<String> {
        request
            .headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    fn mutation(
        op: gateway_lua::MutationOp,
        name: &str,
        values: &[&str],
    ) -> gateway_lua::HeaderMutation {
        gateway_lua::HeaderMutation {
            op,
            name: name.into(),
            values: values.iter().map(|v| v.to_string()).collect(),
        }
    }

    fn shaped(
        snapshot: &Snapshot,
        route_index: Option<usize>,
        mutations: &[gateway_lua::HeaderMutation],
    ) -> RequestHeader {
        let original = client_request();
        let rewrite = route_index
            .and_then(|i| crate::rewrite::compute(&snapshot.config().routes[i], 0, &original));
        let mut upstream = original.clone();
        super::shape_upstream_request(
            snapshot,
            route_index,
            rewrite.as_ref(),
            mutations,
            "gw-id",
            &mut upstream,
        )
        .unwrap();
        upstream
    }

    #[test]
    fn only_a_jwt_identity_fills_the_jwt_policy_log_field() {
        use super::jwt_policy_id;
        use gateway_policy::{AuthMethod, Identity};
        let identity = |method| Identity {
            policy_id: "the-policy".into(),
            method,
            subject: "alice".into(),
            consumer: None,
            tenant: "default".into(),
            scopes: Vec::new().into(),
            roles: Vec::new().into(),
            claims: Vec::new().into(),
            credential_id: None,
            forward: false,
            forward_credential: true,
        };
        assert_eq!(jwt_policy_id(None), None);
        assert_eq!(
            jwt_policy_id(Some(&identity(AuthMethod::ApiKey))),
            None,
            "a key policy is not a JWT policy"
        );
        assert_eq!(
            jwt_policy_id(Some(&identity(AuthMethod::Jwt))),
            Some("the-policy")
        );
    }

    #[test]
    fn a_refusal_by_authorization_is_logged_as_forbidden_not_as_an_auth_failure() {
        use super::policy_outcome;
        use gateway_policy::Rejection;
        use gateway_telemetry::PolicyOutcome;
        assert_eq!(
            policy_outcome(&Rejection::Forbidden),
            PolicyOutcome::Forbidden
        );
        assert_eq!(PolicyOutcome::Forbidden.as_str(), "forbidden");
    }

    #[test]
    fn key_failures_and_unavailable_sets_have_closed_reasons() {
        use super::policy_outcome;
        use gateway_policy::{KeyReason, Rejection};
        use gateway_telemetry::PolicyOutcome;
        assert_eq!(
            policy_outcome(&Rejection::InvalidKey(KeyReason::Revoked)),
            PolicyOutcome::AuthRejected { reason: "revoked" }
        );
        assert_eq!(
            policy_outcome(&Rejection::CredentialsStale),
            PolicyOutcome::CredentialsUnavailable {
                reason: "stale_set"
            }
        );
        assert_eq!(
            policy_outcome(&Rejection::CredentialsUnavailable),
            PolicyOutcome::CredentialsUnavailable {
                reason: "unavailable"
            }
        );
    }

    #[test]
    fn a_token_refused_for_its_identity_is_logged_apart_from_a_forged_one() {
        use super::policy_outcome;
        use gateway_policy::Rejection;
        use gateway_telemetry::PolicyOutcome;
        assert_eq!(
            policy_outcome(&Rejection::InvalidIdentity),
            PolicyOutcome::AuthRejected { reason: "identity" }
        );
        assert_eq!(
            policy_outcome(&Rejection::InvalidToken),
            PolicyOutcome::AuthRejected { reason: "invalid" }
        );
    }

    #[test]
    fn introspection_refusals_have_closed_reasons_of_their_own() {
        use super::policy_outcome;
        use gateway_policy::Rejection;
        use gateway_telemetry::PolicyOutcome;
        for (rejection, reason) in [
            (Rejection::MalformedToken, "malformed"),
            (Rejection::InactiveToken, "inactive"),
            (
                Rejection::IntrospectionLimited {
                    retry_after_secs: 3,
                },
                "limited",
            ),
        ] {
            assert_eq!(
                policy_outcome(&rejection),
                PolicyOutcome::AuthRejected { reason },
                "{rejection:?}"
            );
        }
        // An endpoint that cannot answer counts like a key set that cannot: the credential
        // was not judged, so it is not an authentication failure.
        assert_eq!(
            policy_outcome(&Rejection::IntrospectionUnavailable),
            PolicyOutcome::CredentialsUnavailable {
                reason: "unavailable"
            }
        );
    }

    #[test]
    fn a_client_can_never_pass_an_owned_header_through() {
        let snapshot = python_snapshot(None, true);
        // The plugin never ran or was bypassed: nothing to apply.
        let upstream = shaped(&snapshot, Some(0), &[]);
        assert!(values(&upstream, "x-tier").is_empty());
        assert!(values(&upstream, "x-gateway").is_empty());
        assert_eq!(values(&upstream, "x-keep"), ["yes"]);
        assert_eq!(values(&upstream, "x-request-id"), ["gw-id"]);
        // Applied: only the plugin's value is there, even for an append.
        use gateway_lua::MutationOp::{Append, Remove, Set};
        let upstream = shaped(
            &snapshot,
            Some(0),
            &[
                mutation(Set, "x-tier", &["gold"]),
                mutation(Append, "x-gateway", &["gw"]),
            ],
        );
        assert_eq!(values(&upstream, "x-tier"), ["gold"]);
        assert_eq!(values(&upstream, "x-gateway"), ["gw"]);
        // A remove leaves the header absent, not the client's.
        let upstream = shaped(&snapshot, Some(0), &[mutation(Remove, "x-tier", &[])]);
        assert!(values(&upstream, "x-tier").is_empty());
    }

    #[test]
    fn only_a_route_with_python_entries_strips_anything() {
        // The set is not attached: the client's headers pass as for Lua.
        let snapshot = python_snapshot(None, false);
        let upstream = shaped(&snapshot, Some(0), &[]);
        assert_eq!(values(&upstream, "x-tier"), ["client"]);
        // No matched route: nothing to strip either.
        let snapshot = python_snapshot(None, true);
        let upstream = shaped(&snapshot, None, &[]);
        assert_eq!(values(&upstream, "x-tier"), ["client"]);
        // Owned headers are those of the matched route, not of the set.
        assert_eq!(snapshot.python().unwrap().owned_headers(1).len(), 0);
        let upstream = shaped(&snapshot, Some(1), &[]);
        assert_eq!(values(&upstream, "x-tier"), ["client"]);
        let upstream = shaped(&snapshot, Some(0), &[]);
        assert!(values(&upstream, "x-tier").is_empty());
    }

    #[test]
    fn owned_headers_are_stripped_before_the_route_filter_and_the_plugin() {
        use gateway_lua::MutationOp::{Append, Set};
        let filters = json!([{
            "type": "request_header_modifier",
            "set": [{ "name": "x-tier", "value": "filter" }]
        }]);
        let snapshot = python_snapshot(Some(filters), true);
        // What the administrator's filter sets is seen; the client's is not.
        let upstream = shaped(&snapshot, Some(0), &[]);
        assert_eq!(values(&upstream, "x-tier"), ["filter"]);
        // The plugin's mutation comes after the filter.
        let upstream = shaped(&snapshot, Some(0), &[mutation(Set, "x-tier", &["plugin"])]);
        assert_eq!(values(&upstream, "x-tier"), ["plugin"]);
        let upstream = shaped(
            &snapshot,
            Some(0),
            &[mutation(Append, "x-tier", &["plugin"])],
        );
        assert_eq!(values(&upstream, "x-tier"), ["filter", "plugin"]);
    }

    fn rejection(
        status: u16,
        body: &[u8],
        headers: &[(&'static str, &str)],
    ) -> super::PluginRejection {
        super::PluginRejection {
            status,
            body: body.to_vec(),
            headers: headers.iter().map(|(n, v)| (*n, v.to_string())).collect(),
        }
    }

    fn head_values(head: &pingora::http::ResponseHeader, name: &str) -> Vec<String> {
        head.headers
            .get_all(name)
            .iter()
            .map(|v| v.to_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn a_reject_is_the_plugins_status_and_headers_with_the_gateways_own() {
        let head = super::rejection_head(
            &rejection(
                403,
                b"{\"no\":1}",
                &[("content-type", "application/json"), ("retry-after", "7")],
            ),
            "gw-id",
            None,
        )
        .unwrap();
        assert_eq!(head.status.as_u16(), 403);
        assert_eq!(head_values(&head, "content-type"), ["application/json"]);
        assert_eq!(head_values(&head, "retry-after"), ["7"]);
        assert_eq!(head_values(&head, "content-length"), ["8"]);
        assert_eq!(head_values(&head, "cache-control"), ["no-store"]);
        assert_eq!(head_values(&head, "x-content-type-options"), ["nosniff"]);
        assert_eq!(head_values(&head, "x-request-id"), ["gw-id"]);
        // A body without a type gets the plain one; no body gets none.
        let head = super::rejection_head(&rejection(401, b"no", &[]), "gw-id", None).unwrap();
        assert_eq!(
            head_values(&head, "content-type"),
            ["text/plain; charset=utf-8"]
        );
        let head = super::rejection_head(&rejection(401, b"", &[]), "gw-id", None).unwrap();
        assert!(head_values(&head, "content-type").is_empty());
        assert_eq!(head_values(&head, "content-length"), ["0"]);
    }

    #[test]
    fn a_reject_carries_the_routes_cors_headers() {
        use gateway_config::{AllowedOrigins, CompiledCors, Method};
        let state = crate::cors::CorsState::Actual {
            cors: Arc::new(CompiledCors {
                policy_id: "c".into(),
                origins: AllowedOrigins::List(["https://app.example.com".to_string()].into()),
                methods: vec![Method::GET],
                allow_methods: "GET".into(),
                allow_headers: Vec::new(),
                allow_headers_value: None,
                expose_headers_value: None,
                credentials: false,
                max_age: None,
            }),
            allow_origin: Some("https://app.example.com".into()),
        };
        let head =
            super::rejection_head(&rejection(403, b"no", &[]), "gw-id", Some(&state)).unwrap();
        assert_eq!(
            head_values(&head, "access-control-allow-origin"),
            ["https://app.example.com"]
        );
        assert_eq!(head_values(&head, "vary"), ["Origin"]);
    }

    // --- the introspection step ------------------------------------------

    /// What the fake endpoint says, and how many times it was asked.
    #[derive(Debug)]
    struct Endpoint {
        calls: std::sync::atomic::AtomicUsize,
        answer: Result<Vec<u8>, crate::introspection::CallError>,
    }

    #[async_trait::async_trait]
    impl crate::introspection::Transport for Endpoint {
        async fn introspect(
            &self,
            _token: &str,
        ) -> Result<Vec<u8>, crate::introspection::CallError> {
            self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            self.answer.clone()
        }
    }

    /// Collects the `introspection` hook calls.
    #[derive(Default)]
    struct Seen(std::sync::Mutex<Vec<(String, &'static str, bool, u64)>>);

    impl crate::events::Telemetry for Seen {
        fn introspection(
            &self,
            policy: &str,
            outcome: &'static str,
            call: Option<Duration>,
            cache_entries: u64,
        ) {
            self.0.lock().unwrap().push((
                policy.to_string(),
                outcome,
                call.is_some(),
                cache_entries,
            ));
        }
    }

    /// A snapshot whose route is behind the introspection policy `idp`
    /// (unbound), or behind no introspection policy at all.
    fn introspection_snapshot(bound: bool) -> Snapshot {
        use gateway_config::{CompileContext, compile_config, parse_config};
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        if bound {
            doc["spec"]["policies"] = serde_json::json!([{
                "id": "idp", "kind": "introspection",
                "endpoint": "https://idp.example.test/introspect",
                "issuer": "https://idp.example.test", "audience": "orders",
                "client_auth": {"type": "bearer", "token_ref": "idp-token"},
                "allow_any_authenticated": true
            }]);
            doc["spec"]["routes"][0]["policy_ids"] = serde_json::json!(["idp"]);
        }
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        Snapshot::prepare(config, 1).unwrap()
    }

    /// Installs a client for `idp` that asks `endpoint`.
    fn bind_fake(snapshot: &Snapshot, endpoint: Arc<Endpoint>) {
        let core = snapshot.policies().introspections().remove(0);
        let client = crate::introspection::Client::new(core, endpoint);
        snapshot.install_introspection(crate::introspection::IntrospectionSet::new(vec![client]));
    }

    fn endpoint(answer: Result<Vec<u8>, crate::introspection::CallError>) -> Arc<Endpoint> {
        Arc::new(Endpoint {
            calls: Default::default(),
            answer,
        })
    }

    fn active_answer() -> Vec<u8> {
        let exp = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs()
            + 300;
        serde_json::to_vec(&serde_json::json!({
            "active": true, "iss": "https://idp.example.test", "aud": "orders",
            "sub": "alice", "exp": exp
        }))
        .unwrap()
    }

    fn with_authorization(value: Option<&str>) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/api/orders", None).unwrap();
        if let Some(value) = value {
            request
                .append_header("authorization", value.as_bytes().to_vec())
                .unwrap();
        }
        request
    }

    async fn step(
        snapshot: &Snapshot,
        request: &RequestHeader,
        telemetry: &Seen,
    ) -> Option<gateway_policy::Bearer> {
        let route = &snapshot.config().routes[0];
        super::introspection_step(
            snapshot,
            route,
            request,
            Some("192.0.2.7".parse().unwrap()),
            telemetry,
        )
        .await
    }

    #[tokio::test]
    async fn a_route_without_an_introspection_policy_has_no_step() {
        let snapshot = introspection_snapshot(false);
        let seen = Seen::default();
        let request = with_authorization(Some("Bearer abc.def"));
        assert_eq!(step(&snapshot, &request, &seen).await, None);
        assert!(seen.0.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_route_whose_policy_was_never_bound_refuses_the_credential_it_was_shown() {
        use gateway_policy::Bearer;
        let snapshot = introspection_snapshot(true);
        assert!(snapshot.introspection().is_none());
        let seen = Seen::default();
        let request = with_authorization(Some("Bearer abc.def"));
        assert_eq!(
            step(&snapshot, &request, &seen).await,
            Some(Bearer::Failed(
                gateway_policy::Rejection::IntrospectionUnavailable
            ))
        );
        // A request without a credential is refused too (never admitted).
        let request = with_authorization(None);
        assert_eq!(
            step(&snapshot, &request, &seen).await,
            Some(Bearer::Failed(
                gateway_policy::Rejection::IntrospectionUnavailable
            ))
        );
        // Each refusal is counted as `unavailable`, so a binding fault is seen in the metrics.
        assert_eq!(
            *seen.0.lock().unwrap(),
            [
                ("idp".to_string(), "unavailable", false, 0),
                ("idp".to_string(), "unavailable", false, 0)
            ]
        );
    }

    #[tokio::test]
    async fn the_step_reports_what_the_endpoint_said_and_counts_it() {
        use gateway_policy::{AuthMethod, Bearer};
        let snapshot = introspection_snapshot(true);
        let fake = endpoint(Ok(active_answer()));
        bind_fake(&snapshot, fake.clone());
        let seen = Seen::default();

        // No credential: nothing to say, and no call.
        assert_eq!(
            step(&snapshot, &with_authorization(None), &seen).await,
            Some(Bearer::Absent)
        );
        // A token the endpoint vouches for, then the cached answer.
        let request = with_authorization(Some("Bearer abc.def"));
        for _ in 0..2 {
            let Some(Bearer::Verified(identity)) = step(&snapshot, &request, &seen).await else {
                panic!("an active token verifies")
            };
            assert_eq!(identity.method, AuthMethod::Introspection);
            assert_eq!(identity.policy_id, "idp");
        }
        assert_eq!(fake.calls.load(std::sync::atomic::Ordering::SeqCst), 1);
        let seen = seen.0.lock().unwrap();
        assert_eq!(
            seen.iter()
                .map(|(p, o, c, _)| (p.as_str(), *o, *c))
                .collect::<Vec<_>>(),
            [
                ("idp", "missing", false),
                ("idp", "active", true),
                ("idp", "hit", false)
            ]
        );
        assert_eq!(
            seen.last().unwrap().3,
            1,
            "the cache gauge follows the cache"
        );
    }

    #[tokio::test]
    async fn an_endpoint_that_cannot_answer_and_a_token_that_is_not_one_refuse_the_credential() {
        use gateway_policy::Bearer;
        let snapshot = introspection_snapshot(true);
        bind_fake(
            &snapshot,
            endpoint(Err(crate::introspection::CallError::Connect)),
        );
        let seen = Seen::default();
        assert_eq!(
            step(
                &snapshot,
                &with_authorization(Some("Bearer abc.def")),
                &seen
            )
            .await,
            Some(Bearer::Failed(
                gateway_policy::Rejection::IntrospectionUnavailable
            ))
        );
        // A header that cannot be read is a presented credential, and refused as malformed.
        let mut request = RequestHeader::build("GET", b"/api/orders", None).unwrap();
        request
            .append_header("authorization", b"Bearer \xff\xfe".to_vec())
            .unwrap();
        assert_eq!(
            step(&snapshot, &request, &seen).await,
            Some(Bearer::Failed(gateway_policy::Rejection::MalformedToken))
        );
        let outcomes: Vec<_> = seen.0.lock().unwrap().iter().map(|e| e.1).collect();
        assert_eq!(outcomes, ["unavailable", "malformed"]);
    }
}
