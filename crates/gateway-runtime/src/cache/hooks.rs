//! The Pingora cache hooks of the gateway (design sections 4.1, 4.2 and 7),
//! as functions of explicit inputs so the request context stays private to
//! `proxy.rs`.

use std::sync::Arc;
use std::time::{Duration, SystemTime};

use bytes::Bytes;
use gateway_config::{CachePartition, CompiledCache, CompiledRoute};
use gateway_telemetry::CacheObservation;
use pingora::Result;
use pingora::cache::{
    CacheKey, CacheMeta, CacheOptionOverrides, CachePhase, ForcedFreshness, NoCacheReason,
    RespCacheable,
};
use pingora::http::{Method, RequestHeader, ResponseHeader};
use pingora::proxy::Session;

use super::admission::{self, Admitted};
use super::eligibility::{self, Keyed, Request};
use super::key::{self, KeyParts};
use super::route::{self, CacheRuntime, RouteCache};
use super::store::{FillAccount, FillFacts, ResponseCacheStore, RouteState};
use super::{Bypass, NotStored};

/// How many fill timeouts a waiter may wait in total: one per attempt, and
/// Pingora's retry limit allows three attempts.
const WAIT_FILL_TIMEOUTS: u32 = 3;

/// How long one waiter may wait behind fills in all.
fn wait_ceiling(fill_timeout: Duration) -> Duration {
    fill_timeout * WAIT_FILL_TIMEOUTS
}

/// The per-request options of a `GET` that may wait behind a fill.
fn lock_options(fill_timeout: Duration) -> CacheOptionOverrides {
    let mut options = CacheOptionOverrides::default();
    options.wait_timeout = Some(wait_ceiling(fill_timeout));
    options
}

/// The path and the `Host` the route's rewrite sends, when it has one.
#[derive(Clone, Copy, Default)]
pub(crate) struct Effective<'a> {
    pub target: Option<&'a str>,
    pub host: Option<&'a str>,
    /// The request carried an API key that the policy step took out of it
    /// before the cache looked at the request.
    pub credential: bool,
}

/// The facts of a 304 the upstream sent to a revalidation, as the route's
/// response header modifier left them, copied before Pingora merges it into
/// the stored head.
#[derive(Debug, Clone)]
pub(crate) struct Raw304 {
    head: ResponseHeader,
}

/// The key of a request and the epochs it was built under, read together so
/// a flush that happens afterwards makes the commit of the fill fail.
struct Prepared {
    frame: Vec<u8>,
    route_epoch: u64,
    store_epoch: u64,
}

/// The phase a request was in when its response head reached the cache
/// filter. Pingora replaces the phase with `Disabled` as soon as it decides
/// not to store, so the end phase cannot say whether the request was
/// bypassed by the predictor or was refreshing a stale entry.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Entered {
    Bypass,
    Stale,
    Miss,
}

impl Entered {
    fn of(phase: CachePhase) -> Option<Self> {
        match phase {
            CachePhase::Bypass => Some(Entered::Bypass),
            CachePhase::Stale | CachePhase::StaleUpdating | CachePhase::Expired => {
                Some(Entered::Stale)
            }
            CachePhase::Miss => Some(Entered::Miss),
            _ => None,
        }
    }
}

/// What the cache knows about one request, kept in the request context.
#[derive(Default)]
pub(crate) struct CacheCtx {
    /// Why the request does not use the cache, when it does not.
    pub(crate) bypass: Option<Bypass>,
    /// `enable` was called: the upstream request is shaped for sharing.
    pub(crate) enabled: bool,
    keyed: Option<Keyed>,
    prepared: Option<Prepared>,
    head_request: bool,
    account: Option<Arc<FillAccount>>,
    storing: bool,
    not_stored: Option<NotStored>,
    raw_304: Option<Raw304>,
    entered: Option<Entered>,
    /// The sequence of the stale entry this request found, so that removing
    /// it later cannot remove an entry a waiter stored in between.
    stale_version: Option<u64>,
    /// The `Age` of the response a hit sent.
    age_sent: Option<u64>,
}

/// The closed `cache` and `cache_reason` fields of the access log.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum CacheResult {
    Hit,
    Miss,
    Expired,
    Revalidated,
    Bypass,
}

impl CacheResult {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            CacheResult::Hit => "hit",
            CacheResult::Miss => "miss",
            CacheResult::Expired => "expired",
            CacheResult::Revalidated => "revalidated",
            CacheResult::Bypass => "bypass",
        }
    }
}

/// The request's header lines as text, with the bytes of a value that is not
/// UTF-8 kept apart (`eligibility::header_text`).
fn header_lines(request: &RequestHeader) -> Vec<(String, String)> {
    request
        .headers
        .iter()
        .map(|(name, value)| {
            (
                name.as_str().to_string(),
                eligibility::header_text(value.as_bytes()),
            )
        })
        .collect()
}

fn target_of(request: &RequestHeader, effective: Option<&str>) -> String {
    match effective {
        Some(target) => target.to_string(),
        None => request
            .uri
            .path_and_query()
            .map_or_else(|| "/".to_string(), |p| p.as_str().to_string()),
    }
}

/// The eligibility decision for a request, shared by the request path and
/// `gatewayd explain`. `effective` comes from the route's rewrite when it has
/// one. `body_present` is the transport's own answer to "did the client send
/// a body" (HTTP/2 announces one with DATA frames, not with a header).
pub(crate) fn decide(
    route: &CompiledRoute,
    policy: &CompiledCache,
    request: &RequestHeader,
    stream: bool,
    body_present: bool,
    effective: Effective<'_>,
) -> Result<Keyed, Bypass> {
    // The key has no partition field yet, so a partitioned policy would share
    // one entry between callers: it is never cached.
    if policy.partition != CachePartition::None {
        return Err(Bypass::PartitionUnavailable);
    }
    // The cheap rules come first: a request that cannot be cached allocates
    // nothing.
    if request.method != Method::GET && request.method != Method::HEAD {
        return Err(Bypass::Method);
    }
    if stream {
        return Err(Bypass::Stream);
    }
    if body_present {
        return Err(Bypass::RequestBody);
    }
    // The key header is gone from `request` by now: a request that had one
    // is a request with a credential all the same.
    if effective.credential {
        return Err(Bypass::Authorization);
    }
    let headers = header_lines(request);
    let target = target_of(request, effective.target);
    eligibility::decide(
        policy,
        &Request {
            method: request.method.as_str(),
            stream,
            headers: &headers,
            modifier: route
                .filters
                .as_ref()
                .and_then(|f| f.request_headers.as_ref()),
            rewritten_host: effective.host,
            authority: request.uri.authority().map(|a| a.as_str()),
            target: &target,
        },
    )
}

/// The key bytes under epochs read now. A request whose key cannot be framed
/// (a field longer than `u32::MAX`) has no key and bypasses the cache.
fn prepare(
    store: &ResponseCacheStore,
    state: &RouteState,
    keyed: &Keyed,
) -> Result<Prepared, Bypass> {
    let route_epoch = state.epoch();
    let store_epoch = store.store_epoch();
    let frame = key::frame(&KeyParts {
        fingerprint: state.fingerprint,
        route_epoch,
        store_epoch,
        host: &keyed.host,
        target: &keyed.target,
        accept_encoding: keyed.accept_encoding,
        vary: &keyed.vary,
        partition: &[0],
    });
    prepared(frame, route_epoch, store_epoch)
}

fn prepared(
    frame: Option<Vec<u8>>,
    route_epoch: u64,
    store_epoch: u64,
) -> Result<Prepared, Bypass> {
    // The closed set of the design (section 7.1) has no reason of its own for
    // a key that cannot be framed; `vary_value_too_long` is the one it gives
    // for "a keyed value above its bound", which is what an unframeable field
    // is. Header limits keep this from happening in practice.
    frame
        .map(|frame| Prepared {
            frame,
            route_epoch,
            store_epoch,
        })
        .ok_or(Bypass::VaryValueTooLong)
}

/// The Pingora key of a prepared request. The fill facts carry the epochs the
/// key was built under, not the ones of the moment of the commit.
fn key_from(
    prepared: &Prepared,
    state: &Arc<RouteState>,
    account: Option<Arc<FillAccount>>,
) -> CacheKey {
    let mut cache_key = CacheKey::new(prepared.frame.clone(), "");
    if let Some(account) = account {
        cache_key.extensions.insert(FillFacts {
            route: Arc::clone(state),
            route_epoch: prepared.route_epoch,
            store_epoch: prepared.store_epoch,
            account,
        });
    }
    cache_key
}

/// `request_cache_filter`: decides, and enables the cache for an eligible
/// request. Not eligible: nothing changes, and the request costs the cache
/// nothing. The key and its epochs are read here, in one place; Pingora asks
/// for the key right after.
pub(crate) fn enable(
    runtime: &'static CacheRuntime,
    session: &mut Session,
    route: &CompiledRoute,
    cache: &RouteCache,
    stream: bool,
    effective: Effective<'_>,
    cctx: &mut CacheCtx,
) {
    let policy = &cache.policy;
    let body_present = !session.is_body_empty();
    let keyed = match decide(
        route,
        policy,
        session.req_header(),
        stream,
        body_present,
        effective,
    ) {
        Ok(keyed) => keyed,
        Err(reason) => {
            cctx.bypass = Some(reason);
            return;
        }
    };
    let prepared = match prepare(runtime.store, &cache.handle.state, &keyed) {
        Ok(prepared) => prepared,
        Err(reason) => {
            cctx.bypass = Some(reason);
            return;
        }
    };
    cctx.keyed = Some(keyed);
    cctx.prepared = Some(prepared);
    cctx.enabled = true;
    cctx.head_request = session.req_header().method == Method::HEAD;
    if cctx.head_request {
        // No lock and no predictor: a HEAD must not take a lock that GET
        // waiters wait on, and a HEAD miss goes upstream as a HEAD.
        session.cache.enable(runtime.store, None, None, None, None);
    } else {
        let (lock, fill_timeout) = runtime.lock();
        session.cache.enable(
            runtime.store,
            None,
            Some(runtime.predictor),
            Some(lock),
            Some(lock_options(fill_timeout)),
        );
        // Without this Pingora's size logic and the predictor's marking do not run.
        session
            .cache
            .set_max_file_size_bytes(usize::try_from(policy.max_body_bytes).unwrap_or(usize::MAX));
    }
}

/// `cache_key_callback`. The store is a parameter so the epochs the key was
/// framed with (read in `enable`) are the ones the fill carries: nothing here
/// reads the live epochs again.
pub(crate) fn cache_key(
    store: &'static ResponseCacheStore,
    cache: &RouteCache,
    cctx: &mut CacheCtx,
) -> Result<CacheKey> {
    let Some(prepared) = cctx.prepared.as_ref() else {
        return pingora::Error::e_explain(pingora::ErrorType::InternalError, "no key facts");
    };
    // A HEAD never fills, so it carries no fill account. The account counts
    // as a fill only when the storage starts one.
    let account =
        (!cctx.head_request).then(|| FillAccount::new(store, cache.policy.max_body_bytes));
    cctx.account = account.clone();
    Ok(key_from(prepared, &cache.handle.state, account))
}

/// `cache_miss`: a HEAD never fills the cache.
pub(crate) fn on_miss(session: &mut Session, cctx: &CacheCtx) {
    if cctx.head_request {
        session.cache.disable(NoCacheReason::Custom("head_miss"));
    } else {
        session.cache.cache_miss();
    }
}

/// `cache_hit_filter`: a HEAD on an expired entry is a miss, so it is
/// forwarded as a HEAD instead of revalidating with a GET.
pub(crate) fn hit_filter(cctx: &CacheCtx, is_fresh: bool) -> Option<ForcedFreshness> {
    (!is_fresh && cctx.head_request).then_some(ForcedFreshness::ForceMiss)
}

/// A 304 is copied before Pingora merges it into the stored head (the merge
/// takes only a few of its headers; the decision needs the rest).
fn note_upstream_head(head: &ResponseHeader, cctx: &mut CacheCtx) {
    if cctx.enabled && head.status.as_u16() == 304 {
        cctx.raw_304 = Some(Raw304 { head: head.clone() });
    }
}

/// Called from `upstream_response_filter` for every upstream head, once: the
/// route's response header modifier runs here, and a 304 is copied after it,
/// so the revalidation is judged on the head an operator steered, as a 200
/// is, and the modifier is never applied to the copy again.
pub(crate) fn upstream_head(
    route: &CompiledRoute,
    head: &mut ResponseHeader,
    cctx: &mut CacheCtx,
) -> Result<()> {
    crate::rewrite::apply_response(route, head)?;
    note_upstream_head(head, cctx);
    Ok(())
}

/// Called from `response_filter` with the head the client gets: a hit carries
/// the `Age` Pingora set, which is what the access log reports.
pub(crate) fn note_response(session: &Session, response: &ResponseHeader, cctx: &mut CacheCtx) {
    if cctx.enabled && matches!(session.cache.phase(), CachePhase::Hit) {
        cctx.age_sent = response
            .headers
            .get("age")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.trim().parse().ok());
    }
}

/// `response_cache_filter`.
pub(crate) fn response_filter(
    session: &Session,
    resp: &ResponseHeader,
    cache: &RouteCache,
    cctx: &mut CacheCtx,
    now: SystemTime,
) -> Result<RespCacheable> {
    let policy = &cache.policy;
    // Pingora decides what to do with this answer after we return, and
    // replaces the phase when it does; this is the last look at where the
    // request came in.
    if cctx.entered.is_none() {
        cctx.entered = Entered::of(session.cache.phase());
        if cctx.entered == Some(Entered::Stale) {
            cctx.stale_version = session
                .cache
                .maybe_cache_meta()
                .and_then(ResponseCacheStore::entry_version);
        }
    }
    if let Some(raw) = cctx.raw_304.take()
        && matches!(session.cache.phase(), CachePhase::Stale)
    {
        return Ok(match revalidated(policy, resp, &raw, now) {
            Some(meta) => RespCacheable::Cacheable(meta),
            None => {
                cctx.not_stored = Some(NotStored::Uncacheable304);
                // Pingora serves the stored body once and leaves the old
                // entry; the next request must be a plain miss, not another
                // revalidation.
                drop_stale_entry(session, cctx);
                RespCacheable::Uncacheable(NoCacheReason::Custom(
                    NotStored::Uncacheable304.as_str(),
                ))
            }
        });
    }
    let Some(class) = cctx.keyed.as_ref().map(|keyed| keyed.accept_encoding) else {
        cctx.not_stored = Some(NotStored::StorageError);
        return Ok(RespCacheable::Uncacheable(NoCacheReason::Custom(
            NotStored::StorageError.as_str(),
        )));
    };
    match judge(policy, class, resp, now) {
        Ok(admitted) => {
            if let Some(account) = &cctx.account {
                // The length admission judged, read by the same parser.
                account.expect_length(admission::content_length(resp).ok().flatten());
            }
            cctx.storing = true;
            Ok(RespCacheable::Cacheable(meta_for(
                policy, resp, admitted, now,
            )))
        }
        Err(reason) => {
            cctx.not_stored = Some(reason);
            if reason.retires_stale_entry(resp.status.as_u16()) {
                drop_stale_entry(session, cctx);
            }
            Ok(RespCacheable::Uncacheable(NoCacheReason::Custom(
                reason.as_str(),
            )))
        }
    }
}

/// Removes the entry a request found stale, when the origin's answer shows it
/// is no longer the resource's answer, so the next request is a plain miss
/// instead of another revalidation. Does nothing for a request that did not
/// find a stale entry.
fn drop_stale_entry(session: &Session, cctx: &CacheCtx) {
    use pingora::cache::key::CacheHashKey;
    if cctx.entered != Some(Entered::Stale) {
        return;
    }
    let store = cctx
        .account
        .as_ref()
        .map(|account| account.store())
        .or_else(|| route::runtime().map(|runtime| runtime.store));
    // Only the entry this request found: one a waiter stored since is fresh.
    if let (Some(store), Some(version)) = (store, cctx.stale_version) {
        store.remove_version(&session.cache.cache_key().combined_bin(), version);
    }
}

/// Whether a fresh response may be stored for a request of the given
/// `Accept-Encoding` class: the admission rules, then the rule that an entry
/// never carries a `Content-Encoding` the request did not accept (the key
/// holds only the class, so every request of the class would receive it).
fn judge(
    policy: &CompiledCache,
    accept_encoding_class: u32,
    resp: &ResponseHeader,
    now: SystemTime,
) -> Result<Admitted, NotStored> {
    let admitted = admission::admit(policy, resp, now)?;
    admission::encoding_accepted(accept_encoding_class, resp)?;
    Ok(admitted)
}

fn meta_for(
    policy: &CompiledCache,
    resp: &ResponseHeader,
    admitted: Admitted,
    now: SystemTime,
) -> CacheMeta {
    let head = admission::stored_head(resp, policy.route_binds_cors);
    let mut meta = CacheMeta::new(now + admitted.fresh_for, now, 0, 0, head);
    meta.set_epoch_override(now - admitted.initial_age);
    meta
}

/// A 304 to a revalidation (design section 7.4). `resp` is the stored head
/// with the few headers Pingora merges; the decision is made from the copy of
/// the 304 taken after the route's response header modifier. `None`: the 304 may not refresh the entry. The meta returned is a
/// new one; Pingora merges the extensions of the meta it read (the entry
/// sequence `update_meta` checks) into it before it calls the storage.
fn revalidated(
    policy: &CompiledCache,
    resp: &ResponseHeader,
    raw: &Raw304,
    now: SystemTime,
) -> Option<CacheMeta> {
    admission::refresh(policy, resp, &raw.head, now)
        .map(|admitted| meta_for(policy, resp, admitted, now))
}

/// `upstream_response_body_filter`: charges the body to the fill before the
/// storage sees it. An oversized or over-budget fill is abandoned with a
/// reason that releases the waiters together, and the client keeps
/// receiving the response untouched.
pub(crate) fn body_chunk(session: &mut Session, body: &Option<Bytes>, cctx: &mut CacheCtx) {
    if !cctx.storing || !session.cache.enabled() {
        return;
    }
    if !matches!(
        session.cache.phase(),
        CachePhase::Miss | CachePhase::Expired
    ) {
        return;
    }
    let Some(account) = cctx.account.as_ref() else {
        return;
    };
    let Some(chunk) = body else {
        return;
    };
    if let Err(reason) = account.charge(chunk.len()) {
        cctx.not_stored = Some(reason);
        cctx.storing = false;
        if reason.retires_stale_entry(0) {
            drop_stale_entry(session, cctx);
        }
        let no_cache = match reason {
            NotStored::TooLargeStreamed => NoCacheReason::ResponseTooLarge,
            other => NoCacheReason::Custom(other.as_str()),
        };
        session.cache.response_became_uncacheable(no_cache);
        session.cache.disable(no_cache);
    }
}

/// The reason Pingora gave for not caching, as a closed name. A waiter that
/// gave up (the writer found the response uncacheable, or the wait ceiling
/// ran out) is `lock_give_up`: the closed set has no separate timeout name.
/// Reasons that say nothing about the response (a HEAD that is forwarded, an
/// upstream that failed) name nothing.
fn disabled_reason(reason: NoCacheReason) -> Option<NotStored> {
    match reason {
        NoCacheReason::NeverEnabled
        | NoCacheReason::OriginNotCache
        | NoCacheReason::Deferred
        | NoCacheReason::DeclinedToUpstream
        | NoCacheReason::UpstreamError => None,
        NoCacheReason::CacheLockGiveUp | NoCacheReason::CacheLockTimeout => {
            Some(NotStored::LockGiveUp)
        }
        NoCacheReason::CacheLockRetryLimit => Some(NotStored::LockRetryLimit),
        NoCacheReason::ResponseTooLarge | NoCacheReason::PredictedResponseTooLarge => {
            Some(NotStored::TooLarge)
        }
        NoCacheReason::StorageError | NoCacheReason::InternalError => Some(NotStored::StorageError),
        NoCacheReason::Custom("head_miss") => None,
        // A 304 answered a request that carried no validator: not a response
        // that can be stored.
        NoCacheReason::Custom("304 on miss") => Some(NotStored::Status),
        NoCacheReason::Custom(name) => Some(
            NotStored::ALL
                .iter()
                .copied()
                .find(|known| known.as_str() == name)
                .unwrap_or(NotStored::StorageError),
        ),
    }
}

/// The `cache` result and `cache_reason` of the access log; `None` when the
/// route does not cache at all.
pub(crate) fn observation(session: &Session, cctx: &CacheCtx) -> Option<CacheObservation> {
    let (result, reason) = outcome(session.cache.phase(), cctx)?;
    let hit = matches!(result, CacheResult::Hit);
    let wait = session.cache.lock_duration().filter(|d| !d.is_zero());
    let age_seconds = if hit { cctx.age_sent } else { None };
    Some(CacheObservation {
        result: result.as_str(),
        reason,
        age_seconds,
        wait,
    })
}

fn outcome(phase: CachePhase, cctx: &CacheCtx) -> Option<(CacheResult, Option<&'static str>)> {
    if let Some(reason) = cctx.bypass {
        return Some((CacheResult::Bypass, Some(reason.as_str())));
    }
    if !cctx.enabled {
        return None;
    }
    // What the request path recorded, else why the commit of the fill was
    // refused (a flush, an incomplete body, a store that cannot fit it).
    let reason = cctx
        .not_stored
        .or_else(|| cctx.account.as_ref().and_then(|a| a.refusal()))
        .map(NotStored::as_str);
    Some(match phase {
        CachePhase::Hit => (CacheResult::Hit, None),
        CachePhase::Miss => (CacheResult::Miss, reason),
        CachePhase::Expired => (CacheResult::Expired, reason),
        CachePhase::Revalidated => (CacheResult::Revalidated, None),
        CachePhase::RevalidatedNoCache(_) => (CacheResult::Revalidated, reason),
        CachePhase::Bypass => (
            CacheResult::Bypass,
            Some(Bypass::PredictedUncacheable.as_str()),
        ),
        CachePhase::Disabled(why) => {
            let named = reason.or_else(|| disabled_reason(why).map(NotStored::as_str));
            match cctx.entered {
                // The predictor sent it upstream and Pingora disabled the
                // cache for the answer: still the bypass it began as.
                Some(Entered::Bypass) => (
                    CacheResult::Bypass,
                    Some(Bypass::PredictedUncacheable.as_str()),
                ),
                Some(Entered::Stale) => (CacheResult::Expired, named),
                _ => (CacheResult::Miss, named),
            }
        }
        CachePhase::Stale | CachePhase::StaleUpdating => (CacheResult::Expired, reason),
        CachePhase::Uninit | CachePhase::CacheKey => (CacheResult::Bypass, None),
    })
}

#[cfg(test)]
mod tests {
    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use pingora::cache::trace::Span;
    use pingora::cache::{HitStatus, HttpCache};
    use serde_json::{Value, json};

    use super::super::key::{BR, GZIP, STAR};
    use super::super::store::Limits;
    use super::*;

    fn request_with(value: &[u8]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request.insert_header("host", "h").unwrap();
        request.insert_header("x-v", value).unwrap();
        request
    }

    fn value_of(request: &RequestHeader) -> String {
        header_lines(request)
            .into_iter()
            .find(|(name, _)| name == "x-v")
            .unwrap()
            .1
    }

    #[test]
    fn different_byte_values_of_a_header_stay_different() {
        let (a, b) = (
            value_of(&request_with(b"caf\xe9")),
            value_of(&request_with(b"caf\xe8")),
        );
        assert_ne!(a, b, "a lossy reading would make these equal");
        assert_eq!(value_of(&request_with(b"plain")), "plain");
        assert_eq!(value_of(&request_with("caf\u{e9}".as_bytes())), "caf\u{e9}");
    }

    fn policy() -> CompiledCache {
        CompiledCache {
            policy_id: "c".into(),
            default_ttl_seconds: Some(60),
            max_ttl_seconds: 300,
            negative_max_seconds: 0,
            max_body_bytes: 1_000,
            max_head_bytes: 1_024,
            max_bytes: None,
            vary: Vec::new(),
            ignore_request_headers: Vec::new(),
            bypass_request_headers: Vec::new(),
            bypass_query_params: Vec::new(),
            revision: 0,
            partition: CachePartition::None,
            route_binds_cors: false,
            credential_headers: Vec::new(),
        }
    }

    fn head(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut head = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            head.append_header(name.to_string(), *value).unwrap();
        }
        head
    }

    fn at() -> SystemTime {
        SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000)
    }

    fn leak_store() -> &'static ResponseCacheStore {
        Box::leak(Box::new(ResponseCacheStore::new(Limits {
            max_total_bytes: 1 << 20,
            max_entries: 100,
            max_fill_bytes: 1 << 20,
            entry_overhead: 512,
        })))
    }

    fn keyed(target: &str) -> Keyed {
        Keyed {
            host: "h".into(),
            target: target.into(),
            accept_encoding: 0,
            vary: Vec::new(),
        }
    }

    fn compiled() -> CompiledConfig {
        compiled_with(None)
    }

    /// The example route with `filters` on it, when given.
    fn compiled_with(filters: Option<Value>) -> CompiledConfig {
        let mut doc: Value = serde_json::from_str(include_str!(
            "../../../../examples/standalone/gateway-cache.json"
        ))
        .unwrap();
        if let Some(filters) = filters {
            doc["spec"]["routes"][0]["filters"] = filters;
        }
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn get(path: &str) -> RequestHeader {
        let mut request = RequestHeader::build("GET", path.as_bytes(), None).unwrap();
        request.insert_header("host", "h").unwrap();
        request
    }

    #[test]
    fn a_request_is_keyed_and_a_partitioned_policy_is_never_cached() {
        let config = compiled();
        let route = &config.routes[0];
        let mut policy = policy();
        let keyed = decide(
            route,
            &policy,
            &get("/a?x=1"),
            false,
            false,
            Effective::default(),
        )
        .unwrap();
        assert_eq!(keyed.target, "/a?x=1");
        for partition in [CachePartition::Principal, CachePartition::Tenant] {
            policy.partition = partition;
            assert_eq!(
                decide(
                    route,
                    &policy,
                    &get("/a"),
                    false,
                    false,
                    Effective::default()
                ),
                Err(Bypass::PartitionUnavailable)
            );
        }
        policy.partition = CachePartition::None;
        let mut post = get("/a");
        post.set_method(Method::POST);
        assert_eq!(
            decide(route, &policy, &post, false, false, Effective::default()),
            Err(Bypass::Method)
        );
    }

    #[test]
    fn a_key_that_cannot_be_framed_makes_the_request_bypass() {
        assert!(matches!(
            prepared(None, 1, 2),
            Err(Bypass::VaryValueTooLong)
        ));
        let ok = prepared(Some(vec![1, 2, 3]), 7, 9).unwrap();
        assert_eq!((ok.route_epoch, ok.store_epoch), (7, 9));
        // A key of ordinary fields frames.
        let store = leak_store();
        let state = store.new_route([1; 16], None);
        let built = prepare(store, &state, &keyed("/a")).unwrap();
        assert_eq!(built.route_epoch, state.epoch());
        assert_eq!(built.store_epoch, store.store_epoch());
    }

    #[test]
    fn a_response_the_request_did_not_accept_the_coding_of_is_not_stored() {
        let p = policy();
        let gzip = head(
            200,
            &[("content-length", "10"), ("content-encoding", "gzip")],
        );
        let plain = head(200, &[("content-length", "10")]);
        let unknown = head(
            200,
            &[("content-length", "10"), ("content-encoding", "x-gzip")],
        );
        // A request that named no coding (class 0) or one it cannot decode
        // is refused a gzip entry, whatever the response says elsewhere.
        assert_eq!(
            judge(&p, 0, &gzip, at()).map(|a| a.fresh_for),
            Err(NotStored::EncodingNotAccepted)
        );
        assert_eq!(
            judge(&p, BR, &gzip, at()).map(|a| a.fresh_for),
            Err(NotStored::EncodingNotAccepted)
        );
        assert_eq!(
            judge(&p, 0, &unknown, at()).map(|a| a.fresh_for),
            Err(NotStored::EncodingNotAccepted)
        );
        assert!(judge(&p, GZIP, &gzip, at()).is_ok());
        assert!(judge(&p, STAR, &gzip, at()).is_ok());
        assert!(judge(&p, 0, &plain, at()).is_ok());
        // The admission rules still come first.
        let cookie = head(
            200,
            &[
                ("content-length", "10"),
                ("set-cookie", "a=b"),
                ("content-encoding", "gzip"),
            ],
        );
        assert_eq!(
            judge(&p, 0, &cookie, at()).map(|a| a.fresh_for),
            Err(NotStored::SetCookie)
        );
    }

    fn miss_key(state: &Arc<RouteState>, built: &Prepared, account: &Arc<FillAccount>) -> CacheKey {
        key_from(built, state, Some(Arc::clone(account)))
    }

    #[tokio::test]
    async fn a_flush_between_the_key_and_the_commit_refuses_the_commit() {
        use pingora::cache::storage::Storage;
        let store = leak_store();
        let state = store.new_route([2; 16], None);
        let built = prepare(store, &state, &keyed("/f")).unwrap();
        // The fill account is made, and the key handed out, under the epochs
        // read with the key.
        let account = FillAccount::new(store, 1 << 10);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        store.flush_route(&state);
        assert_ne!(state.epoch(), built.route_epoch);
        let key = miss_key(&state, &built, &account);
        let facts = key.extensions.get::<FillFacts>().unwrap().clone();
        assert_eq!(
            (facts.route_epoch, facts.store_epoch),
            (built.route_epoch, built.store_epoch),
            "the facts hold the epochs the key was built under"
        );
        let meta = CacheMeta::new(
            SystemTime::now() + Duration::from_secs(60),
            SystemTime::now(),
            0,
            0,
            head(200, &[("content-length", "3")]),
        );
        let mut miss = store
            .get_miss_handler(&key, &meta, &Span::inactive().handle())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Flushed));
        assert_eq!(store.entries(), 0);
    }

    #[tokio::test]
    async fn a_flush_of_the_whole_store_between_the_key_and_the_commit_refuses_the_commit() {
        use pingora::cache::storage::Storage;
        let store = leak_store();
        let state = store.new_route([5; 16], None);
        let built = prepare(store, &state, &keyed("/g")).unwrap();
        let account = FillAccount::new(store, 1 << 10);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        store.flush_all();
        assert_ne!(store.store_epoch(), built.store_epoch);
        let key = miss_key(&state, &built, &account);
        let meta = CacheMeta::new(
            SystemTime::now() + Duration::from_secs(60),
            SystemTime::now(),
            0,
            0,
            head(200, &[("content-length", "3")]),
        );
        let mut miss = store
            .get_miss_handler(&key, &meta, &Span::inactive().handle())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Flushed));
    }

    #[test]
    fn a_304_refreshes_the_entry_only_when_it_may() {
        let p = policy();
        let stored = head(
            200,
            &[
                ("content-length", "10"),
                ("cache-control", "max-age=60"),
                ("etag", "\"v1\""),
            ],
        );
        let raw = |headers: &[(&str, &str)]| Raw304 {
            head: head(304, headers),
        };
        assert!(revalidated(&p, &stored, &raw(&[("etag", "\"v1\"")]), at()).is_some());
        for (name, value) in [
            ("set-cookie", "a=b"),
            ("cache-control", "no-store"),
            ("cache-control", "private"),
            ("cache-control", "max-age=0"),
        ] {
            assert!(
                revalidated(&p, &stored, &raw(&[(name, value)]), at()).is_none(),
                "{name}: {value}"
            );
        }
    }

    #[tokio::test]
    async fn a_revalidated_head_updates_the_entry_it_was_read_from() {
        use pingora::cache::storage::Storage;
        let store = leak_store();
        let state = store.new_route([4; 16], None);
        let p = policy();
        let built = prepare(store, &state, &keyed("/r")).unwrap();
        // An entry that is already stale.
        let now = SystemTime::now();
        let date = httpdate::fmt_http_date(now);
        let stored = head(
            200,
            &[
                ("content-length", "3"),
                ("cache-control", "max-age=60"),
                ("etag", "\"v1\""),
                ("date", &date),
            ],
        );
        let account = FillAccount::new(store, 1 << 10);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let key = miss_key(&state, &built, &account);
        let old = CacheMeta::new(
            now - Duration::from_secs(5),
            now - Duration::from_secs(100),
            0,
            0,
            stored,
        );
        let mut miss = store
            .get_miss_handler(&key, &old, &Span::inactive().handle())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        miss.finish().await.unwrap();

        // What Pingora does: look the entry up, find it stale, merge the 304
        // into the stored head, and hand the storage the meta the filter made.
        let mut cache = HttpCache::new();
        cache.enable(store, None, None, None, None);
        cache.set_cache_key(CacheKey::new(built.frame.clone(), ""));
        let (found, handler) = cache.cache_lookup().await.unwrap().expect("a stored entry");
        assert!(!found.is_fresh(now));
        cache.cache_found(found, handler, HitStatus::Expired);
        let raw_304 = head(304, &[("etag", "\"v1\"")]);
        let merged = cache.revalidate_merge_header(&raw_304);
        let meta = revalidated(&p, &merged, &Raw304 { head: raw_304 }, now).expect("refreshable");
        assert!(cache.revalidate_cache_meta(meta).await.unwrap());

        let fresh = CacheKey::new(built.frame.clone(), "");
        let (after, _) = store
            .lookup(&fresh, &Span::inactive().handle())
            .await
            .unwrap()
            .expect("the entry stays");
        assert!(after.is_fresh(now), "the refreshed head is fresh");
    }

    #[test]
    fn every_reason_pingora_gives_maps_into_the_closed_sets() {
        use NoCacheReason::*;
        let all = [
            NeverEnabled,
            OriginNotCache,
            ResponseTooLarge,
            PredictedResponseTooLarge,
            StorageError,
            InternalError,
            Deferred,
            DeclinedToUpstream,
            UpstreamError,
            CacheLockGiveUp,
            CacheLockTimeout,
            CacheLockRetryLimit,
            Custom("head_miss"),
            Custom("fill_budget"),
            Custom("nonsense"),
        ];
        // `disabled_reason` returns a `NotStored`, so a label outside the
        // closed set cannot compile; what matters is that every reason of
        // Pingora is named, and named as the design names it.
        for reason in all {
            let _ = disabled_reason(reason);
        }
        // A lock wait that ended is named like the closed sets name it: a
        // timeout is a give-up, and no `lock_timeout` label exists.
        let name = |reason| disabled_reason(reason).map(NotStored::as_str);
        assert_eq!(name(CacheLockGiveUp), Some("lock_give_up"));
        assert_eq!(name(CacheLockTimeout), Some("lock_give_up"));
        assert_eq!(name(CacheLockRetryLimit), Some("lock_retry_limit"));
        assert_eq!(name(ResponseTooLarge), Some("too_large"));
        assert_eq!(name(Custom("fill_budget")), Some("fill_budget"));
        assert_eq!(name(Custom("nonsense")), Some("storage_error"));
        // A HEAD that is forwarded is a plain miss.
        assert_eq!(name(Custom("head_miss")), None);
        // A 304 to a request that was not conditional is an uncacheable status.
        assert_eq!(name(Custom("304 on miss")), Some("status"));
        assert_eq!(name(UpstreamError), None);
        for name in NotStored::ALL.iter().map(|r| r.as_str()) {
            assert_ne!(name, "lock_timeout");
        }
    }

    fn enabled() -> CacheCtx {
        CacheCtx {
            enabled: true,
            ..CacheCtx::default()
        }
    }

    #[test]
    fn the_access_log_result_follows_the_phase_and_the_recorded_reason() {
        let result =
            |phase, cctx: &CacheCtx| outcome(phase, cctx).map(|(r, why)| (r.as_str(), why));
        // A route that does not cache says nothing.
        assert_eq!(result(CachePhase::Hit, &CacheCtx::default()), None);
        let bypassed = CacheCtx {
            bypass: Some(Bypass::Cookie),
            ..CacheCtx::default()
        };
        assert_eq!(
            result(CachePhase::Disabled(NoCacheReason::NeverEnabled), &bypassed),
            Some(("bypass", Some("cookie")))
        );
        let cctx = enabled();
        assert_eq!(result(CachePhase::Hit, &cctx), Some(("hit", None)));
        assert_eq!(result(CachePhase::Miss, &cctx), Some(("miss", None)));
        assert_eq!(result(CachePhase::Expired, &cctx), Some(("expired", None)));
        assert_eq!(
            result(CachePhase::Revalidated, &cctx),
            Some(("revalidated", None))
        );
        assert_eq!(
            result(CachePhase::Bypass, &cctx),
            Some(("bypass", Some("predicted_uncacheable")))
        );
        // Lock waits that ended are misses with their closed reason.
        for (why, name) in [
            (NoCacheReason::CacheLockGiveUp, "lock_give_up"),
            (NoCacheReason::CacheLockTimeout, "lock_give_up"),
            (NoCacheReason::CacheLockRetryLimit, "lock_retry_limit"),
        ] {
            assert_eq!(
                result(CachePhase::Disabled(why), &cctx),
                Some(("miss", Some(name)))
            );
        }
        assert_eq!(
            result(
                CachePhase::Disabled(NoCacheReason::Custom("head_miss")),
                &cctx
            ),
            Some(("miss", None))
        );
        // The reason the response was refused wins over Pingora's.
        let refused = CacheCtx {
            not_stored: Some(NotStored::EncodingNotAccepted),
            ..enabled()
        };
        assert_eq!(
            result(
                CachePhase::Disabled(NoCacheReason::Custom("encoding_not_accepted")),
                &refused
            ),
            Some(("miss", Some("encoding_not_accepted")))
        );
        assert_eq!(
            result(CachePhase::Miss, &refused),
            Some(("miss", Some("encoding_not_accepted")))
        );
    }

    #[test]
    fn a_head_on_an_expired_entry_is_a_forced_miss() {
        let head_ctx = CacheCtx {
            head_request: true,
            ..enabled()
        };
        assert!(matches!(
            hit_filter(&head_ctx, false),
            Some(ForcedFreshness::ForceMiss)
        ));
        assert!(hit_filter(&head_ctx, true).is_none());
        assert!(hit_filter(&enabled(), false).is_none());
    }

    #[test]
    fn only_a_304_of_a_request_the_cache_is_enabled_for_is_copied() {
        let mut cctx = CacheCtx::default();
        note_upstream_head(&head(304, &[]), &mut cctx);
        assert!(cctx.raw_304.is_none());
        let mut cctx = enabled();
        note_upstream_head(&head(200, &[]), &mut cctx);
        assert!(cctx.raw_304.is_none());
        note_upstream_head(&head(304, &[("etag", "x")]), &mut cctx);
        assert!(cctx.raw_304.is_some());
    }

    #[test]
    fn a_waiter_waits_at_most_three_fill_timeouts() {
        assert_eq!(
            wait_ceiling(Duration::from_millis(2_000)),
            Duration::from_secs(6)
        );
        // The options `enable` hands Pingora carry the ceiling and nothing
        // that would change the retry limit.
        let options = lock_options(Duration::from_millis(2_000));
        assert_eq!(options.wait_timeout, Some(Duration::from_secs(6)));
        assert_eq!(options.max_lock_retries, None);
    }

    // ---- tests that drive the hooks the way Pingora does ---------------------

    use gateway_config::CompiledCacheStore;
    use tokio::io::{AsyncWriteExt, DuplexStream};

    /// A leaked cache runtime of its own, and the compiled example route bound
    /// to it.
    struct Fixture {
        config: CompiledConfig,
        runtime: &'static CacheRuntime,
        routes: Vec<Option<RouteCache>>,
    }

    impl Fixture {
        fn new() -> Self {
            Self::with_store(|_| {})
        }

        fn with_store(edit: impl FnOnce(&mut CompiledCacheStore)) -> Self {
            Self::built(None, edit)
        }

        /// The route carries a response header modifier.
        fn with_modifier(modifier: Value) -> Self {
            let mut modifier = modifier;
            modifier["type"] = json!("response_header_modifier");
            Self::built(Some(json!([modifier])), |_| {})
        }

        fn built(filters: Option<Value>, edit: impl FnOnce(&mut CompiledCacheStore)) -> Self {
            let mut config = compiled_with(filters);
            let mut store = config.cache_store.take().unwrap();
            edit(&mut store);
            let runtime = CacheRuntime::leaked(&store);
            let routes = route::prepare_routes_in(runtime, &config, None);
            Self {
                config,
                runtime,
                routes,
            }
        }

        fn route(&self) -> &CompiledRoute {
            &self.config.routes[0]
        }

        fn cache(&self) -> &RouteCache {
            self.routes[0].as_ref().unwrap()
        }

        fn store(&self) -> &'static ResponseCacheStore {
            self.runtime.store
        }
    }

    /// An HTTP/1 downstream session that has read `raw`.
    async fn session_of(raw: &str) -> (Session, DuplexStream) {
        let (mut client, server) = tokio::io::duplex(1 << 16);
        client.write_all(raw.as_bytes()).await.unwrap();
        let mut session = Session::new_h1(Box::new(server));
        assert!(session.read_request().await.unwrap());
        (session, client)
    }

    async fn get_session(path: &str) -> (Session, DuplexStream) {
        session_of(&format!("GET {path} HTTP/1.1\r\nHost: h\r\n\r\n")).await
    }

    /// `request_cache_filter`, then `cache_key_callback` and the key being
    /// set, as `proxy_cache` does them.
    fn start(fx: &Fixture, session: &mut Session, cctx: &mut CacheCtx) {
        enable(
            fx.runtime,
            session,
            fx.route(),
            fx.cache(),
            false,
            Effective::default(),
            cctx,
        );
        if session.cache.enabled() {
            let key = cache_key(fx.store(), fx.cache(), cctx).unwrap();
            session.cache.set_cache_key(key);
        }
    }

    fn cacheable_head(length: usize) -> ResponseHeader {
        head(
            200,
            &[
                ("content-length", &length.to_string()),
                ("cache-control", "max-age=60"),
            ],
        )
    }

    /// A whole miss: the cache filter judges `resp`, the body is charged and
    /// written, and the commit runs after `before_commit`. On a refused commit
    /// Pingora disables the cache with `StorageError`; so does this.
    async fn miss(
        fx: &Fixture,
        session: &mut Session,
        cctx: &mut CacheCtx,
        resp: &ResponseHeader,
        body: &[u8],
        before_commit: impl FnOnce(),
    ) -> bool {
        use pingora::cache::storage::Storage;
        session.cache.cache_miss();
        let RespCacheable::Cacheable(meta) =
            response_filter(session, resp, fx.cache(), cctx, SystemTime::now()).unwrap()
        else {
            return false;
        };
        body_chunk(session, &Some(Bytes::copy_from_slice(body)), cctx);
        let mut handler = fx
            .store()
            .get_miss_handler(session.cache.cache_key(), &meta, &Span::inactive().handle())
            .await
            .unwrap();
        handler
            .write_body(Bytes::copy_from_slice(body), true)
            .await
            .unwrap();
        before_commit();
        let committed = handler.finish().await.is_ok();
        if !committed {
            session.cache.disable(NoCacheReason::StorageError);
        }
        committed
    }

    fn log(session: &Session, cctx: &CacheCtx) -> (&'static str, Option<&'static str>) {
        let (result, reason) = outcome(session.cache.phase(), cctx).unwrap();
        (result.as_str(), reason)
    }

    #[test]
    fn a_body_the_headers_do_not_announce_bypasses_with_request_body() {
        let config = compiled();
        let route = &config.routes[0];
        let p = policy();
        let request = get("/a");
        assert!(decide(route, &p, &request, false, false, Effective::default()).is_ok());
        assert_eq!(
            decide(route, &p, &request, false, true, Effective::default()),
            Err(Bypass::RequestBody)
        );
        // The method and stream rules still come first, and cost nothing.
        let mut post = get("/a");
        post.set_method(Method::POST);
        assert_eq!(
            decide(route, &p, &post, false, true, Effective::default()),
            Err(Bypass::Method)
        );
        assert_eq!(
            decide(route, &p, &request, true, true, Effective::default()),
            Err(Bypass::Stream)
        );
    }

    #[test]
    fn a_request_whose_api_key_was_taken_out_still_bypasses_as_a_credential() {
        let config = compiled();
        let route = &config.routes[0];
        let p = policy();
        let request = get("/a");
        let taken = Effective {
            credential: true,
            ..Effective::default()
        };
        assert_eq!(
            decide(route, &p, &request, false, false, taken),
            Err(Bypass::Authorization)
        );
        // The cheap rules still come first, and a request without a key is still keyed.
        assert_eq!(
            decide(route, &p, &request, true, false, taken),
            Err(Bypass::Stream)
        );
        assert!(decide(route, &p, &request, false, false, Effective::default()).is_ok());
    }

    /// The bytes of an HTTP/2 client: the preface, empty settings, and a GET
    /// of `/` for authority `h` on stream 1 with `flags` on its HEADERS frame,
    /// then `data` as DATA frames ending the stream.
    fn h2_get(headers_flags: u8, data: &[&[u8]]) -> Vec<u8> {
        let mut out = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n".to_vec();
        out.extend_from_slice(&[0, 0, 0, 4, 0, 0, 0, 0, 0]);
        // :method GET, :scheme http, :path /, :authority h
        let block = [0x82, 0x86, 0x84, 0x41, 0x01, b'h'];
        out.extend_from_slice(&[0, 0, block.len() as u8, 1, headers_flags, 0, 0, 0, 1]);
        out.extend_from_slice(&block);
        for (i, chunk) in data.iter().enumerate() {
            let flags = u8::from(i + 1 == data.len());
            out.extend_from_slice(&[0, 0, chunk.len() as u8, 0, flags, 0, 0, 0, 1]);
            out.extend_from_slice(chunk);
        }
        out
    }

    /// A downstream session that an HTTP/2 client opened with `frames`.
    async fn h2_session(frames: Vec<u8>) -> (Session, DuplexStream) {
        use pingora::protocols::http::ServerSession;
        use pingora::protocols::http::v2::server::{H2Accept, HttpSession, handshake};
        let (mut client, server) = tokio::io::duplex(1 << 16);
        client.write_all(&frames).await.unwrap();
        let mut conn = handshake(Box::new(server), None).await.unwrap();
        let digest = Arc::new(pingora::protocols::Digest::default());
        let Some(H2Accept::Session(stream)) =
            HttpSession::from_h2_conn(&mut conn, digest).await.unwrap()
        else {
            panic!("the request was not accepted");
        };
        // The connection task is not needed again: the stream owns what it reads.
        std::mem::forget(conn);
        let (mut session, _unused) = get_session("/").await;
        session.downstream_session = Box::new(ServerSession::new_http2(stream));
        (session, client)
    }

    #[tokio::test]
    async fn an_http2_get_with_data_frames_and_no_length_is_not_cached() {
        let fx = Fixture::new();
        // END_STREAM on the HEADERS frame: no body.
        let (mut plain, _client) = h2_session(h2_get(0x5, &[])).await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut plain, &mut cctx);
        assert_eq!(cctx.bypass, None);
        assert!(cctx.enabled && plain.cache.enabled());
        // The same request with DATA frames and no Content-Length.
        let (mut body, _client) = h2_session(h2_get(0x4, &[b"{\"q\":\"a\"}"])).await;
        assert!(body.req_header().headers.get("content-length").is_none());
        assert!(body.req_header().headers.get("transfer-encoding").is_none());
        let mut cctx = CacheCtx::default();
        start(&fx, &mut body, &mut cctx);
        assert_eq!(cctx.bypass, Some(Bypass::RequestBody));
        assert!(!cctx.enabled && !body.cache.enabled());
        assert_eq!(
            outcome(body.cache.phase(), &cctx).map(|(r, why)| (r.as_str(), why)),
            Some(("bypass", Some("request_body")))
        );
    }

    #[tokio::test]
    async fn a_hit_and_a_request_the_predictor_skipped_hold_no_fill() {
        use pingora::cache::storage::Storage;
        let fx = Fixture::new();
        let (mut first, _c1) = get_session("/a").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut first, &mut cctx);
        assert!(cctx.account.is_some());
        assert_eq!(fx.store().fills_in_flight(), 0, "a key is not a fill");
        // The predictor sent it upstream: still no fill.
        first.cache.bypass();
        assert_eq!(fx.store().fills_in_flight(), 0);
        drop((first, cctx));
        // A fill counts from the moment its storage handler exists.
        let (mut second, _c2) = get_session("/b").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut second, &mut cctx);
        second.cache.cache_miss();
        let RespCacheable::Cacheable(meta) = response_filter(
            &second,
            &cacheable_head(3),
            fx.cache(),
            &mut cctx,
            SystemTime::now(),
        )
        .unwrap() else {
            panic!("cacheable");
        };
        assert_eq!(fx.store().fills_in_flight(), 0);
        let handler = fx
            .store()
            .get_miss_handler(second.cache.cache_key(), &meta, &Span::inactive().handle())
            .await
            .unwrap();
        assert_eq!(fx.store().fills_in_flight(), 1);
        drop(handler);
        drop((second, cctx));
        assert_eq!(fx.store().fills_in_flight(), 0);
        // A HEAD never fills and holds no account at all.
        let (mut head_session, _c3) = session_of("HEAD /a HTTP/1.1\r\nHost: h\r\n\r\n").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut head_session, &mut cctx);
        assert!(cctx.enabled && cctx.head_request);
        assert!(cctx.account.is_none());
        assert!(
            head_session
                .cache
                .cache_key()
                .extensions
                .get::<FillFacts>()
                .is_none()
        );
        assert_eq!(fx.store().fills_in_flight(), 0);
    }

    #[tokio::test]
    async fn the_key_handed_to_pingora_carries_the_epochs_read_when_the_cache_was_enabled() {
        for whole_store in [false, true] {
            let fx = Fixture::new();
            let (mut session, _client) = get_session("/e").await;
            let mut cctx = CacheCtx::default();
            enable(
                fx.runtime,
                &mut session,
                fx.route(),
                fx.cache(),
                false,
                Effective::default(),
                &mut cctx,
            );
            assert!(cctx.enabled);
            // A flush between `request_cache_filter` and `cache_key_callback`.
            if whole_store {
                fx.store().flush_all();
            } else {
                fx.store().flush_route(&fx.cache().handle.state);
            }
            let key = cache_key(fx.store(), fx.cache(), &mut cctx).unwrap();
            session.cache.set_cache_key(key);
            let committed = miss(
                &fx,
                &mut session,
                &mut cctx,
                &cacheable_head(3),
                b"abc",
                || {},
            )
            .await;
            assert!(!committed, "whole store: {whole_store}");
            assert_eq!(
                cctx.account.as_ref().unwrap().refusal(),
                Some(NotStored::Flushed)
            );
            assert_eq!(fx.store().entries(), 0);
        }
    }

    #[tokio::test]
    async fn a_commit_the_store_refuses_is_logged_with_its_own_reason() {
        let fx = Fixture::new();
        // A flush during the fill.
        let (mut session, _c) = get_session("/f").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        let committed = miss(
            &fx,
            &mut session,
            &mut cctx,
            &cacheable_head(3),
            b"abc",
            || {
                fx.store().flush_route(&fx.cache().handle.state);
            },
        )
        .await;
        assert!(!committed);
        assert_eq!(log(&session, &cctx), ("miss", Some("flushed")));

        // A body shorter than the length the response announced, written as
        // `Content-Length: 3, 3`, which admission accepts.
        let (mut session, _c) = get_session("/i").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        let announced = head(
            200,
            &[("content-length", "3, 3"), ("cache-control", "max-age=60")],
        );
        assert!(!miss(&fx, &mut session, &mut cctx, &announced, b"ab", || {}).await);
        assert_eq!(log(&session, &cctx), ("miss", Some("incomplete")));

        // A reload that left no generation holding the route.
        let (mut session, _c) = get_session("/r").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        let committed = miss(
            &fx,
            &mut session,
            &mut cctx,
            &cacheable_head(3),
            b"abc",
            || {
                fx.cache().handle.state.retire();
            },
        )
        .await;
        assert!(!committed);
        assert_eq!(log(&session, &cctx), ("miss", Some("fingerprint")));
    }

    #[tokio::test]
    async fn a_request_the_predictor_skipped_is_logged_as_that_bypass() {
        let fx = Fixture::new();
        let (mut session, _c) = get_session("/p").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        // `proxy_cache`: the predictor says uncacheable, the lookup is skipped.
        session.cache.bypass();
        // The answer sets a cookie: the filter says so, Pingora disables.
        let cookie = head(200, &[("content-length", "3"), ("set-cookie", "a=b")]);
        let RespCacheable::Uncacheable(why) =
            response_filter(&session, &cookie, fx.cache(), &mut cctx, SystemTime::now()).unwrap()
        else {
            panic!("a cookie is not stored");
        };
        session.cache.disable(why);
        assert!(matches!(session.cache.phase(), CachePhase::Disabled(_)));
        assert_eq!(
            log(&session, &cctx),
            ("bypass", Some("predicted_uncacheable"))
        );
        // The same request, never bypassed, is a plain miss with its reason.
        let (mut plain, _c) = get_session("/q").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut plain, &mut cctx);
        plain.cache.cache_miss();
        let RespCacheable::Uncacheable(why) =
            response_filter(&plain, &cookie, fx.cache(), &mut cctx, SystemTime::now()).unwrap()
        else {
            panic!("a cookie is not stored");
        };
        plain.cache.disable(why);
        assert_eq!(log(&plain, &cctx), ("miss", Some("set_cookie")));
    }

    /// Stores an entry for `path` that is already stale, under the key the
    /// request path builds for it.
    async fn stale_entry(fx: &Fixture, path: &str, fresh_for: Duration) {
        use pingora::cache::storage::Storage;
        let (mut session, _c) = get_session(path).await;
        let mut cctx = CacheCtx::default();
        start(fx, &mut session, &mut cctx);
        let account = cctx.account.clone().unwrap();
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let now = SystemTime::now();
        let meta = CacheMeta::new(
            now - Duration::from_secs(5) + fresh_for,
            now - Duration::from_secs(100),
            0,
            0,
            cacheable_head(3),
        );
        let mut handler = fx
            .store()
            .get_miss_handler(session.cache.cache_key(), &meta, &Span::inactive().handle())
            .await
            .unwrap();
        handler
            .write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        handler.finish().await.unwrap();
    }

    /// The lookup of Pingora, ending in `status`.
    async fn found(session: &mut Session, status: HitStatus) {
        let (meta, handler) = session
            .cache
            .cache_lookup()
            .await
            .unwrap()
            .expect("a stored entry");
        session.cache.cache_found(meta, handler, status);
    }

    #[tokio::test]
    async fn a_stale_entry_replaced_by_an_uncacheable_answer_is_logged_as_expired() {
        let fx = Fixture::new();
        stale_entry(&fx, "/s", Duration::ZERO).await;
        let (mut session, _c) = get_session("/s").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        found(&mut session, HitStatus::Expired).await;
        assert!(matches!(session.cache.phase(), CachePhase::Stale));
        let private = head(
            200,
            &[
                ("content-length", "3"),
                ("cache-control", "private, max-age=60"),
            ],
        );
        let RespCacheable::Uncacheable(why) =
            response_filter(&session, &private, fx.cache(), &mut cctx, SystemTime::now()).unwrap()
        else {
            panic!("private is not stored");
        };
        session.cache.disable(why);
        assert!(matches!(session.cache.phase(), CachePhase::Disabled(_)));
        assert_eq!(log(&session, &cctx), ("expired", Some("private")));
    }

    #[tokio::test]
    async fn a_hit_reports_the_age_it_sent() {
        let fx = Fixture::new();
        stale_entry(&fx, "/h", Duration::from_secs(3_600)).await;
        let (mut session, _c) = get_session("/h").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        found(&mut session, HitStatus::Fresh).await;
        assert!(matches!(session.cache.phase(), CachePhase::Hit));
        // Pingora puts `Age` into the head the client gets before the proxy's
        // response filter runs; the log reports that number.
        let mut sent = ResponseHeader::build(200, None).unwrap();
        sent.insert_header("age", "7").unwrap();
        note_response(&session, &sent, &mut cctx);
        let observed = observation(&session, &cctx).unwrap();
        assert_eq!((observed.result, observed.age_seconds), ("hit", Some(7)));
        // An `Age` on an answer that was not a hit is the upstream's.
        let (mut missed, _c) = get_session("/m").await;
        let mut other = CacheCtx::default();
        start(&fx, &mut missed, &mut other);
        missed.cache.cache_miss();
        note_response(&missed, &sent, &mut other);
        assert_eq!(other.age_sent, None);
    }

    #[tokio::test]
    async fn a_body_over_the_cap_or_the_budget_abandons_the_fill_and_keeps_the_reason() {
        // Over `max_body_bytes`, with no `Content-Length` to say so early.
        let fx = Fixture::new();
        let (mut session, _c) = get_session("/big").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        session.cache.cache_miss();
        let chunked = head(
            200,
            &[
                ("transfer-encoding", "chunked"),
                ("cache-control", "max-age=60"),
            ],
        );
        assert!(matches!(
            response_filter(&session, &chunked, fx.cache(), &mut cctx, SystemTime::now()).unwrap(),
            RespCacheable::Cacheable(_)
        ));
        assert!(cctx.storing);
        let cap = fx.cache().policy.max_body_bytes as usize;
        body_chunk(&mut session, &Some(Bytes::from(vec![0; cap])), &mut cctx);
        assert!(cctx.storing, "a body at the cap is still a fill");
        body_chunk(&mut session, &Some(Bytes::from_static(b"x")), &mut cctx);
        assert!(!cctx.storing);
        assert_eq!(cctx.not_stored, Some(NotStored::TooLargeStreamed));
        assert_eq!(
            session.cache.phase(),
            CachePhase::Disabled(NoCacheReason::ResponseTooLarge)
        );
        assert_eq!(log(&session, &cctx), ("miss", Some("too_large_streamed")));

        // Over the fill budget of the store.
        let fx = Fixture::with_store(|store| store.max_fill_bytes = 5_000);
        let (mut session, _c) = get_session("/budget").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        session.cache.cache_miss();
        assert!(matches!(
            response_filter(&session, &chunked, fx.cache(), &mut cctx, SystemTime::now()).unwrap(),
            RespCacheable::Cacheable(_)
        ));
        body_chunk(&mut session, &Some(Bytes::from(vec![0; 4_000])), &mut cctx);
        assert!(cctx.storing);
        body_chunk(&mut session, &Some(Bytes::from(vec![0; 4_000])), &mut cctx);
        assert_eq!(cctx.not_stored, Some(NotStored::FillBudget));
        assert_eq!(
            session.cache.phase(),
            CachePhase::Disabled(NoCacheReason::Custom("fill_budget"))
        );
        assert_eq!(log(&session, &cctx), ("miss", Some("fill_budget")));

        // Nothing is charged when the request is not filling.
        let (mut idle, _c) = get_session("/idle").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut idle, &mut cctx);
        idle.cache.cache_miss();
        body_chunk(&mut idle, &Some(Bytes::from(vec![0; 4_000])), &mut cctx);
        assert_eq!(cctx.not_stored, None);
        assert_eq!(idle.cache.phase(), CachePhase::Miss);
    }

    #[tokio::test]
    async fn a_raw_304_is_used_only_while_the_entry_is_being_revalidated() {
        let fx = Fixture::new();
        let (mut session, _c) = get_session("/n").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        session.cache.cache_miss();
        cctx.raw_304 = Some(Raw304 {
            head: head(304, &[("set-cookie", "a=b")]),
        });
        // A miss is judged as the 200 it is: the copy neither refuses nor
        // refreshes it, and it is dropped.
        assert!(matches!(
            response_filter(
                &session,
                &cacheable_head(3),
                fx.cache(),
                &mut cctx,
                SystemTime::now()
            )
            .unwrap(),
            RespCacheable::Cacheable(_)
        ));
        assert!(cctx.raw_304.is_none());
        assert_eq!(cctx.not_stored, None);
    }

    /// What Pingora does with an upstream 304 for a stale entry: the head goes
    /// through the upstream response filter, is merged into the stored head,
    /// the cache filter judges the merge, and the verdict is carried out.
    struct Revalidation {
        session: Session,
        _client: DuplexStream,
        cctx: CacheCtx,
        upstream: ResponseHeader,
        refreshed: bool,
    }

    async fn revalidate(fx: &Fixture, path: &str, mut upstream: ResponseHeader) -> Revalidation {
        let (mut session, client) = get_session(path).await;
        let mut cctx = CacheCtx::default();
        start(fx, &mut session, &mut cctx);
        found(&mut session, HitStatus::Expired).await;
        upstream_head(fx.route(), &mut upstream, &mut cctx).unwrap();
        let merged = session.cache.revalidate_merge_header(&upstream);
        let refreshed =
            match response_filter(&session, &merged, fx.cache(), &mut cctx, SystemTime::now())
                .unwrap()
            {
                RespCacheable::Cacheable(meta) => {
                    assert!(session.cache.revalidate_cache_meta(meta).await.unwrap());
                    true
                }
                RespCacheable::Uncacheable(reason) => {
                    session.cache.response_became_uncacheable(reason);
                    session.cache.revalidate_uncacheable(merged, reason);
                    false
                }
            };
        Revalidation {
            session,
            _client: client,
            cctx,
            upstream,
            refreshed,
        }
    }

    /// The entry the store holds for the key of `session`.
    async fn stored_meta(fx: &Fixture, session: &Session) -> Option<CacheMeta> {
        use pingora::cache::storage::Storage;
        fx.store()
            .lookup(session.cache.cache_key(), &Span::inactive().handle())
            .await
            .unwrap()
            .map(|(meta, _)| meta)
    }

    fn public_for_a_minute() -> Value {
        json!({ "set": [{ "name": "cache-control", "value": "public, max-age=60" }] })
    }

    #[tokio::test]
    async fn a_304_the_modifier_made_storable_refreshes_the_entry() {
        let fx = Fixture::with_modifier(public_for_a_minute());
        stale_entry(&fx, "/m", Duration::ZERO).await;
        let raw = head(304, &[("cache-control", "private"), ("etag", "\"v1\"")]);
        let r = revalidate(&fx, "/m", raw).await;
        assert!(
            r.refreshed,
            "the modifier steers the 304 as it steers a 200"
        );
        assert_eq!(r.cctx.not_stored, None);
        assert_eq!(fx.store().entries(), 1);
        let meta = stored_meta(&fx, &r.session).await.expect("the entry stays");
        assert!(meta.is_fresh(SystemTime::now()));
    }

    #[tokio::test]
    async fn a_304_without_a_modifier_is_judged_as_the_upstream_sent_it() {
        let fx = Fixture::new();
        stale_entry(&fx, "/p", Duration::ZERO).await;
        let r = revalidate(
            &fx,
            "/p",
            head(304, &[("cache-control", "private"), ("etag", "\"v1\"")]),
        )
        .await;
        assert!(!r.refreshed);
        assert_eq!(r.cctx.not_stored, Some(NotStored::Uncacheable304));

        stale_entry(&fx, "/q", Duration::ZERO).await;
        let r = revalidate(&fx, "/q", head(304, &[("etag", "\"v1\"")])).await;
        assert!(r.refreshed);
        assert_eq!(r.cctx.not_stored, None);
    }

    #[tokio::test]
    async fn a_304_that_may_not_refresh_takes_its_entry_away() {
        let fx = Fixture::new();
        stale_entry(&fx, "/gone", Duration::ZERO).await;
        assert_eq!(fx.store().entries(), 1);
        let r = revalidate(&fx, "/gone", head(304, &[("set-cookie", "a=b")])).await;
        assert!(!r.refreshed);
        assert_eq!(fx.store().entries(), 0);
        let (mut next, _c) = get_session("/gone").await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut next, &mut cctx);
        assert!(next.cache.cache_lookup().await.unwrap().is_none());
        // The miss holds the fill lock; the request ends here.
        next.cache.disable(NoCacheReason::Custom("test"));
    }

    #[tokio::test]
    async fn the_modifier_runs_once_and_the_client_gets_its_result_once() {
        let fx = Fixture::with_modifier(json!({
            "set": [{ "name": "cache-control", "value": "public, max-age=60" }],
            "add": [{ "name": "x-tier", "value": "edge" }],
        }));
        stale_entry(&fx, "/once", Duration::ZERO).await;
        let raw = head(304, &[("x-tier", "origin"), ("etag", "\"v1\"")]);
        let r = revalidate(&fx, "/once", raw).await;
        let values = |head: &ResponseHeader, name: &str| -> Vec<String> {
            head.headers
                .get_all(name)
                .iter()
                .map(|v| v.to_str().unwrap().to_string())
                .collect()
        };
        assert_eq!(values(&r.upstream, "x-tier"), ["origin", "edge"]);
        assert_eq!(values(&r.upstream, "cache-control"), ["public, max-age=60"]);
        // The decision was made from that very head, not from a second pass.
        assert!(r.cctx.raw_304.is_none(), "the copy was used up");
        assert!(r.refreshed);
        // What the client is sent next is the stored head.
        let stored = stored_meta(&fx, &r.session).await.expect("the entry stays");
        assert_eq!(
            values(stored.response_header(), "cache-control"),
            ["public, max-age=60"]
        );
    }

    #[test]
    fn the_copy_of_a_304_is_the_head_after_the_modifier() {
        let fx = Fixture::with_modifier(public_for_a_minute());
        let mut cctx = enabled();
        let mut upstream = head(304, &[("cache-control", "private")]);
        upstream_head(fx.route(), &mut upstream, &mut cctx).unwrap();
        let copy = cctx.raw_304.expect("copied").head;
        assert_eq!(
            copy.headers.get("cache-control").unwrap(),
            "public, max-age=60"
        );
        // A 200 is not copied, and a 304 of another cache state neither.
        let mut other = enabled();
        upstream_head(fx.route(), &mut head(200, &[]), &mut other).unwrap();
        assert!(other.raw_304.is_none());
    }

    #[tokio::test]
    async fn a_modifier_makes_a_304_storable_only_where_it_would_a_200() {
        // (modifier, headers of the upstream answer): the 304 may refresh the
        // entry exactly when the same headers on a 200 may be stored.
        let steer = |extra: Value| {
            let mut modifier = public_for_a_minute();
            for (key, value) in extra.as_object().unwrap() {
                modifier[key] = value.clone();
            }
            modifier
        };
        let cases = [
            // The modifier does not touch the cookie: refused either way.
            (steer(json!({})), vec![("set-cookie", "a=b")], false),
            // It removes it: the client never gets it, either way is stored.
            (
                steer(json!({ "remove": ["set-cookie"] })),
                vec![("set-cookie", "a=b")],
                true,
            ),
            // A modifier cannot hide what it does not name.
            (
                json!({ "set": [{ "name": "x-tag", "value": "1" }] }),
                vec![("cache-control", "private")],
                false,
            ),
            (
                json!({ "set": [{ "name": "x-tag", "value": "1" }] }),
                vec![("cache-control", "no-store")],
                false,
            ),
            // A `Vary` the keyed headers do not cover stays refused.
            (steer(json!({})), vec![("vary", "cookie")], false),
        ];
        for (index, (modifier, headers, storable)) in cases.into_iter().enumerate() {
            let fx = Fixture::with_modifier(modifier);
            let mut ok = vec![("content-length", "3")];
            ok.extend_from_slice(&headers);
            let mut as_200 = head(200, &ok);
            upstream_head(fx.route(), &mut as_200, &mut enabled()).unwrap();
            let on_200 = judge(&fx.cache().policy, 0, &as_200, SystemTime::now()).is_ok();

            let path = format!("/sym{index}");
            stale_entry(&fx, &path, Duration::ZERO).await;
            let r = revalidate(&fx, &path, head(304, &headers)).await;
            assert_eq!(on_200, storable, "case {index}: the 200");
            assert_eq!(r.refreshed, storable, "case {index}: the 304");
        }
    }

    /// A stale entry for `path`, then the origin's answer `resp` to the
    /// request that found it; the cache filter judges it and Pingora disables
    /// the cache when it is refused.
    async fn answer_for_stale(fx: &Fixture, path: &str, resp: &ResponseHeader) -> bool {
        stale_entry(fx, path, Duration::ZERO).await;
        let (mut session, _c) = get_session(path).await;
        let mut cctx = CacheCtx::default();
        start(fx, &mut session, &mut cctx);
        found(&mut session, HitStatus::Expired).await;
        match response_filter(&session, resp, fx.cache(), &mut cctx, SystemTime::now()).unwrap() {
            RespCacheable::Uncacheable(why) => {
                session.cache.disable(why);
                false
            }
            RespCacheable::Cacheable(meta) => {
                session.cache.set_cache_meta(meta);
                session.cache.set_miss_handler().await.unwrap();
                body_chunk(&mut session, &Some(Bytes::from_static(b"abc")), &mut cctx);
                let handler = session.cache.miss_handler().unwrap();
                handler
                    .write_body(Bytes::from_static(b"abc"), true)
                    .await
                    .unwrap();
                session.cache.finish_miss_handler().await.unwrap();
                true
            }
        }
    }

    async fn the_key_is_stored(fx: &Fixture, path: &str) -> bool {
        let (mut next, _c) = get_session(path).await;
        let mut cctx = CacheCtx::default();
        start(fx, &mut next, &mut cctx);
        let found = next.cache.cache_lookup().await.unwrap().is_some();
        if !found {
            next.cache.disable(NoCacheReason::Custom("test"));
        }
        found
    }

    #[tokio::test]
    async fn a_stale_entry_goes_when_the_answer_is_uncacheable_for_a_stable_reason() {
        let fx = Fixture::new();
        let sized = |status: u16, headers: &[(&str, &str)]| {
            let mut all = vec![("content-length", "3")];
            all.extend_from_slice(headers);
            head(status, &all)
        };
        let answers = [
            sized(200, &[("cache-control", "no-store")]),
            sized(200, &[("cache-control", "private, max-age=60")]),
            sized(
                200,
                &[("cache-control", "max-age=60"), ("set-cookie", "a=b")],
            ),
            sized(200, &[("cache-control", "no-cache")]),
            sized(200, &[("cache-control", "max-age=60"), ("vary", "*")]),
            sized(200, &[("cache-control", "max-age=60"), ("vary", "cookie")]),
            sized(
                200,
                &[("cache-control", "max-age=60"), ("vary", "authorization")],
            ),
            sized(404, &[("cache-control", "max-age=60")]),
            sized(302, &[("cache-control", "max-age=60")]),
        ];
        for (index, answer) in answers.iter().enumerate() {
            let path = format!("/stable{index}");
            assert!(!answer_for_stale(&fx, &path, answer).await);
            assert!(
                !the_key_is_stored(&fx, &path).await,
                "answer {index} leaves no stale entry: the next request is a miss"
            );
        }
        assert_eq!(fx.store().entries(), 0);
    }

    /// A waiter that recompeted after the lock aged out may store a fresh
    /// entry between this request's lookup and its uncacheable answer; that
    /// entry is not the one the request found and must stay.
    #[tokio::test]
    async fn a_stale_removal_leaves_an_entry_stored_since_the_lookup() {
        let fx = Fixture::new();
        let path = "/raced";
        stale_entry(&fx, path, Duration::ZERO).await;
        let (mut session, _c) = get_session(path).await;
        let mut cctx = CacheCtx::default();
        start(&fx, &mut session, &mut cctx);
        found(&mut session, HitStatus::Expired).await;

        // The fresh entry takes the key over while the request is upstream.
        stale_entry(&fx, path, Duration::from_secs(60)).await;

        let refused = head(
            200,
            &[("content-length", "3"), ("cache-control", "no-store")],
        );
        let RespCacheable::Uncacheable(why) =
            response_filter(&session, &refused, fx.cache(), &mut cctx, SystemTime::now()).unwrap()
        else {
            panic!("a no-store answer is not cacheable");
        };
        session.cache.disable(why);
        assert_eq!(cctx.not_stored, Some(NotStored::NoStore));
        assert!(the_key_is_stored(&fx, path).await);
        assert_eq!(fx.store().entries(), 1);
    }

    #[tokio::test]
    async fn a_stale_entry_stays_when_the_answer_failed_for_a_reason_of_the_moment() {
        let fx = Fixture::new();
        // A server error or a throttle says nothing about the resource.
        for (index, status) in [500u16, 502, 503, 429].into_iter().enumerate() {
            let path = format!("/moment{index}");
            let answer = head(status, &[("content-length", "3")]);
            assert!(!answer_for_stale(&fx, &path, &answer).await);
            assert!(the_key_is_stored(&fx, &path).await, "{status}");
        }
        // A cacheable answer replaces the entry only when it is committed.
        let cacheable = cacheable_head(3);
        assert!(answer_for_stale(&fx, "/replaced", &cacheable).await);
        assert!(the_key_is_stored(&fx, "/replaced").await);
        assert_eq!(fx.store().entries(), 5);
    }

    /// A stale entry, a chunked 200 that is cacheable at head time, and a body
    /// of `chunks`; the fill runs as Pingora runs it.
    async fn streamed_over_a_stale_entry(
        fx: &Fixture,
        path: &str,
        chunks: &[usize],
    ) -> (Session, DuplexStream, CacheCtx) {
        stale_entry(fx, path, Duration::ZERO).await;
        let (mut session, client) = get_session(path).await;
        let mut cctx = CacheCtx::default();
        start(fx, &mut session, &mut cctx);
        found(&mut session, HitStatus::Expired).await;
        let chunked = head(
            200,
            &[
                ("transfer-encoding", "chunked"),
                ("cache-control", "max-age=60"),
            ],
        );
        let RespCacheable::Cacheable(meta) =
            response_filter(&session, &chunked, fx.cache(), &mut cctx, SystemTime::now()).unwrap()
        else {
            panic!("cacheable at head time");
        };
        session.cache.set_cache_meta(meta);
        session.cache.set_miss_handler().await.unwrap();
        assert!(matches!(session.cache.phase(), CachePhase::Expired));
        for size in chunks {
            body_chunk(&mut session, &Some(Bytes::from(vec![0; *size])), &mut cctx);
        }
        (session, client, cctx)
    }

    #[tokio::test]
    async fn a_stale_entry_goes_when_the_body_proves_too_large_but_stays_over_the_fill_budget() {
        let fx = Fixture::new();
        let cap = fx.cache().policy.max_body_bytes as usize;
        let (session, _client, cctx) = streamed_over_a_stale_entry(&fx, "/big", &[cap, 1]).await;
        assert_eq!(cctx.not_stored, Some(NotStored::TooLargeStreamed));
        assert!(matches!(session.cache.phase(), CachePhase::Disabled(_)));
        assert!(!the_key_is_stored(&fx, "/big").await);

        let fx = Fixture::with_store(|store| store.max_fill_bytes = 5_000);
        let (session, _client, cctx) =
            streamed_over_a_stale_entry(&fx, "/budget", &[4_000, 4_000]).await;
        assert_eq!(cctx.not_stored, Some(NotStored::FillBudget));
        assert!(matches!(session.cache.phase(), CachePhase::Disabled(_)));
        assert!(
            the_key_is_stored(&fx, "/budget").await,
            "a fill the budget refused says nothing about the resource"
        );
    }
}
