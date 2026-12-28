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
use super::route::{self, RouteCache};
use super::store::{FillAccount, FillFacts, ResponseCacheStore, RouteState};
use super::{Bypass, NotStored};

/// How many fill timeouts a waiter may wait in total: one per attempt, and
/// Pingora's retry limit allows three attempts.
const WAIT_FILL_TIMEOUTS: u32 = 3;

/// How long one waiter may wait behind fills in all.
fn wait_ceiling(fill_timeout: Duration) -> Duration {
    fill_timeout * WAIT_FILL_TIMEOUTS
}

/// The facts of a 304 the upstream sent to a revalidation, copied before
/// Pingora merges it into the stored head.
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
/// `gatewayd explain`. `effective_target` and `rewritten_host` come from the
/// route's rewrite when it has one.
pub(crate) fn decide(
    route: &CompiledRoute,
    policy: &CompiledCache,
    request: &RequestHeader,
    stream: bool,
    effective_target: Option<&str>,
    rewritten_host: Option<&str>,
) -> Result<Keyed, Bypass> {
    // The key has no partition field yet, so a partitioned policy would share
    // one entry between callers: it is never cached.
    if policy.partition != CachePartition::None {
        return Err(Bypass::PartitionUnavailable);
    }
    let headers = header_lines(request);
    let target = target_of(request, effective_target);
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
            rewritten_host,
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
    session: &mut Session,
    route: &CompiledRoute,
    cache: &RouteCache,
    stream: bool,
    effective_target: Option<&str>,
    rewritten_host: Option<&str>,
    cctx: &mut CacheCtx,
) {
    let Some(runtime) = route::runtime() else {
        return;
    };
    let policy = &cache.policy;
    let keyed = match decide(
        route,
        policy,
        session.req_header(),
        stream,
        effective_target,
        rewritten_host,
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
        let mut overrides = CacheOptionOverrides::default();
        overrides.wait_timeout = Some(wait_ceiling(fill_timeout));
        session.cache.enable(
            runtime.store,
            None,
            Some(runtime.predictor),
            Some(lock),
            Some(overrides),
        );
        // Without this Pingora's size logic and the predictor's marking do not run.
        session
            .cache
            .set_max_file_size_bytes(usize::try_from(policy.max_body_bytes).unwrap_or(usize::MAX));
    }
}

/// `cache_key_callback`.
pub(crate) fn cache_key(cache: &RouteCache, cctx: &mut CacheCtx) -> Result<CacheKey> {
    let Some(runtime) = route::runtime() else {
        return pingora::Error::e_explain(pingora::ErrorType::InternalError, "no cache runtime");
    };
    let Some(prepared) = cctx.prepared.as_ref() else {
        return pingora::Error::e_explain(pingora::ErrorType::InternalError, "no key facts");
    };
    // A HEAD never fills, so it carries no fill account.
    let account =
        (!cctx.head_request).then(|| FillAccount::new(runtime.store, cache.policy.max_body_bytes));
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

/// Called from `upstream_response_filter` for every upstream head: a 304 is
/// copied before Pingora merges it into the stored head.
pub(crate) fn note_upstream_head(head: &ResponseHeader, cctx: &mut CacheCtx) {
    if cctx.enabled && head.status.as_u16() == 304 {
        cctx.raw_304 = Some(Raw304 { head: head.clone() });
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
                if let Some(runtime) = route::runtime() {
                    use pingora::cache::key::CacheHashKey;
                    runtime
                        .store
                        .remove(&session.cache.cache_key().combined_bin());
                }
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
                let length = resp
                    .headers
                    .get("content-length")
                    .and_then(|v| v.to_str().ok())
                    .and_then(|v| v.trim().parse::<u64>().ok());
                account.expect_length(length);
            }
            cctx.storing = true;
            Ok(RespCacheable::Cacheable(meta_for(
                policy, resp, admitted, now,
            )))
        }
        Err(reason) => {
            cctx.not_stored = Some(reason);
            Ok(RespCacheable::Uncacheable(NoCacheReason::Custom(
                reason.as_str(),
            )))
        }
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
/// with the few headers Pingora merges; the decision is made from the raw
/// 304. `None`: the 304 may not refresh the entry. The meta returned is a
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
    let age_seconds = hit.then(|| session.cache.cache_meta().age().as_secs());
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
    let reason = cctx.not_stored.map(NotStored::as_str);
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
        CachePhase::Disabled(why) => (
            CacheResult::Miss,
            reason.or_else(|| disabled_reason(why).map(NotStored::as_str)),
        ),
        CachePhase::Stale | CachePhase::StaleUpdating => (CacheResult::Expired, reason),
        CachePhase::Uninit | CachePhase::CacheKey => (CacheResult::Bypass, None),
    })
}

#[cfg(test)]
mod tests {
    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use pingora::cache::trace::Span;
    use pingora::cache::{HitStatus, HttpCache};
    use serde_json::Value;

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
        let doc: Value = serde_json::from_str(include_str!(
            "../../../../examples/standalone/gateway-cache.json"
        ))
        .unwrap();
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
        let keyed = decide(route, &policy, &get("/a?x=1"), false, None, None).unwrap();
        assert_eq!(keyed.target, "/a?x=1");
        for partition in [CachePartition::Principal, CachePartition::Tenant] {
            policy.partition = partition;
            assert_eq!(
                decide(route, &policy, &get("/a"), false, None, None),
                Err(Bypass::PartitionUnavailable)
            );
        }
        policy.partition = CachePartition::None;
        let mut post = get("/a");
        post.set_method(Method::POST);
        assert_eq!(
            decide(route, &policy, &post, false, None, None),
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
        for reason in all {
            if let Some(mapped) = disabled_reason(reason) {
                assert!(NotStored::ALL.contains(&mapped), "{reason:?}");
            }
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
    }
}
