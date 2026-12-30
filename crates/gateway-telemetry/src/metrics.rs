//! In-house Prometheus registry (text format 0.0.4). Fixed families, fixed
//! buckets; no dependency. One mutex guards the counters. A scrape holds it
//! only to copy them: text is formatted, scrape-time sources are read and
//! `/proc` is scanned after it is released, so requests are not held up.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt::Write as _;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use crate::observation::{CorsOutcome, Observation, PluginOutcome, PolicyOutcome};
use crate::redaction::label_value;

/// Most labelled series kept across all families, a hard bound. New label
/// sets beyond `MAX_SERIES - OVERFLOW_RESERVE` are counted under the `OTHER`
/// route or backend label instead. A route that already has series keeps
/// them, but a new status class or error for it then goes to `OTHER`, so
/// `requests_total` and `request_duration_seconds_count` for that route can
/// disagree once the budget is used up.
pub const MAX_SERIES: usize = 1024;
/// Label sets kept free for `OTHER` series, so overflow does not take the
/// total past `MAX_SERIES`. Overflow sets differ only by closed enums
/// (status class, error code, reason), so this is far more than they need;
/// should it ever run out, an observation whose `OTHER` set does not exist
/// yet is left out of that family (the access log still has the request).
const OVERFLOW_RESERVE: usize = 64;
/// Route or backend label used once the series budget is reached.
pub const OTHER: &str = "_other";
/// Route label of requests that matched no route.
pub const UNMATCHED: &str = "_none";

const PREFIX: &str = "gatewayd_";
const DURATION_BUCKETS: [f64; 12] = [
    0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0,
];
/// Sub-millisecond resolution for the gateway's own processing time.
const STAGE_BUCKETS: [f64; 10] = [
    0.0001, 0.00025, 0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1,
];
/// Python plugin calls: 0.5 ms to 1 s (the deadline of a binding is at most 1 s).
const PLUGIN_CALL_BUCKETS: [f64; 11] = [
    0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0,
];
/// Most buckets of any histogram: counts are a fixed array, so copying a
/// histogram for a scrape allocates nothing.
const MAX_BUCKETS: usize = 12;

#[derive(Debug, Clone)]
struct Histogram {
    bounds: &'static [f64],
    /// Only the first `bounds.len()` entries are used.
    counts: [u64; MAX_BUCKETS],
    count: u64,
    sum: f64,
}

impl Histogram {
    fn new(bounds: &'static [f64]) -> Self {
        assert!(bounds.len() <= MAX_BUCKETS);
        Self {
            bounds,
            counts: [0; MAX_BUCKETS],
            count: 0,
            sum: 0.0,
        }
    }

    fn observe(&mut self, value: Duration) {
        let seconds = value.as_secs_f64();
        for (bound, count) in self.bounds.iter().zip(self.counts.iter_mut()) {
            if seconds <= *bound {
                *count += 1;
            }
        }
        self.count += 1;
        self.sum += seconds;
    }
}

type Gauge = Arc<dyn Fn() -> f64 + Send + Sync>;
type LabelledGauge = Arc<dyn Fn() -> Vec<(String, f64)> + Send + Sync>;
type PairGauge = Arc<dyn Fn() -> Vec<((String, String), f64)> + Send + Sync>;

#[derive(Clone)]
struct Source {
    name: &'static str,
    help: &'static str,
    kind: &'static str,
    read: Gauge,
}

#[derive(Clone)]
struct LabelledSource {
    name: &'static str,
    help: &'static str,
    /// `gauge` or `counter`.
    kind: &'static str,
    label: &'static str,
    read: LabelledGauge,
}

#[derive(Clone)]
struct PairSource {
    name: &'static str,
    help: &'static str,

    /// `gauge` or `counter`.
    kind: &'static str,
    labels: (&'static str, &'static str),
    read: PairGauge,
}

/// The counters. `Clone` is the scrape's snapshot.
#[derive(Default, Clone)]
struct Inner {
    series: usize,
    requests: BTreeMap<(String, &'static str, &'static str), u64>,
    request_duration: BTreeMap<String, Histogram>,
    stage_pre_upstream: Option<Histogram>,
    upstream_time: BTreeMap<String, Histogram>,
    upstream_responses: BTreeMap<(String, &'static str), u64>,
    upstream_retries: BTreeMap<String, u64>,
    overload: u64,
    identity_headers_dropped: u64,
    reloads: BTreeMap<&'static str, u64>,
    last_reload_seconds: Option<f64>,
    retained_generations: Option<u64>,
    auth_rejections: BTreeMap<(String, &'static str), u64>,

    /// `auth_total{policy,method,outcome}`. Policy ids are not pruned on
    /// reload; the series cap bounds them.
    auth_total: BTreeMap<(String, &'static str, &'static str), u64>,
    rate_limited: BTreeMap<String, u64>,
    ip_denied: BTreeMap<String, u64>,
    cors_preflights: BTreeMap<(String, &'static str), u64>,
    cache_requests: BTreeMap<(String, &'static str), u64>,
    cache_bypass: BTreeMap<&'static str, u64>,
    cache_not_stored: BTreeMap<&'static str, u64>,
    cache_lock_waits: BTreeMap<&'static str, u64>,
    cache_lock_wait: Option<Histogram>,
    client_ip_fallbacks: BTreeMap<(String, &'static str), u64>,
    plugin_failures: BTreeMap<(String, &'static str), u64>,
    plugin_bypassed: BTreeMap<(String, &'static str), u64>,
    plugin_rejections: BTreeMap<String, u64>,
    plugin_call: BTreeMap<String, Histogram>,
    upstream_ejections: BTreeMap<(String, &'static str), u64>,
    upstream_probes: BTreeMap<(String, &'static str), u64>,
    probe_duration: BTreeMap<String, Histogram>,
    /// Introspection requests by policy id and a closed outcome, the duration
    /// of the endpoint calls, and the last seen cache size.
    introspection_requests: BTreeMap<(String, &'static str), u64>,
    introspection_duration: BTreeMap<String, Histogram>,
    introspection_entries: BTreeMap<String, u64>,
    health_backends: HealthBackends,
}

/// The backends whose upstream-health samples are recorded. A probe can end
/// just as the janitor drops the last generation holding its backend; this
/// keeps that late sample from recreating a series the prune removed.
/// Updated under the registry lock, like the series it guards.
#[derive(Default, Clone)]
struct HealthBackends {
    /// `None` until the first `backends_published`: everything is recorded.
    /// Then every backend published since, minus those a prune dropped.
    known: Option<HashSet<String>>,
    /// The backends of the configuration published last. Added back after
    /// every prune: the janitor reads the live ids before it prunes, so a
    /// reload publishing in between must not lose its new backends. Only
    /// two reloads inside that one window could still drop the first one's
    /// new backend while its generation drains, losing its samples until
    /// it is published again.
    active: HashSet<String>,
}

impl HealthBackends {
    fn records(&self, backend: &str) -> bool {
        self.known
            .as_ref()
            .is_none_or(|known| known.contains(backend))
    }
}

/// Family names `render` writes itself (without `PREFIX`).
const BUILT_IN: &[&str] = &[
    "build_info",
    "requests_total",
    "request_duration_seconds",
    "stage_duration_seconds",
    "upstream_response_seconds",
    "upstream_responses_total",
    "upstream_retries_total",
    "upstream_ejections_total",
    "upstream_probes_total",
    "upstream_probe_duration_seconds",
    "overload_rejections_total",
    "identity_headers_dropped_total",
    "active_streams",
    "reload_total",
    "last_reload_timestamp_seconds",
    "retained_generations",
    "auth_rejections_total",
    "auth_total",
    "rate_limited_total",
    "ip_denied_total",
    "cors_preflights_total",
    "client_ip_fallbacks_total",
    "plugin_failures_total",
    "plugin_bypassed_total",
    "plugin_rejections_total",
    "plugin_call_seconds",
    "cache_requests_total",
    "cache_bypass_total",
    "cache_not_stored_total",
    "cache_lock_waits_total",
    "cache_lock_wait_seconds",
    "introspection_requests_total",
    "introspection_duration_seconds",
    "introspection_cache_entries",
];

/// Values read at scrape time. A separate lock: they are copied (cheap
/// `Arc`s) and then called with no lock held.
#[derive(Default, Clone)]
struct Sources {
    plain: Vec<Source>,
    labelled: Vec<LabelledSource>,
    pairs: Vec<PairSource>,
}

impl Sources {
    fn taken(&self, name: &str) -> bool {
        BUILT_IN.contains(&name)
            || self.plain.iter().any(|s| s.name == name)
            || self.labelled.iter().any(|s| s.name == name)
            || self.pairs.iter().any(|s| s.name == name)
    }
}

/// Returns the map entry for `key`, or for `overflow()` once the regular
/// budget (`MAX_SERIES - OVERFLOW_RESERVE`) is used up; `None` when even the
/// overflow set would be a new series past `MAX_SERIES`. `series` counts
/// label sets across all families.
fn slot<'m, K: Ord, V>(
    map: &'m mut BTreeMap<K, V>,
    key: K,
    overflow: impl FnOnce() -> K,
    series: &mut usize,
    new: impl FnOnce() -> V,
) -> Option<&'m mut V> {
    let key = if map.contains_key(&key) || *series < MAX_SERIES - OVERFLOW_RESERVE {
        key
    } else {
        let overflow = overflow();
        if !map.contains_key(&overflow) && *series >= MAX_SERIES {
            return None;
        }
        overflow
    };
    if !map.contains_key(&key) {
        *series += 1;
    }
    Some(map.entry(key).or_insert_with(new))
}

/// The process-wide metrics registry.
pub struct Metrics {
    inner: Mutex<Inner>,
    sources: Mutex<Sources>,
    active_streams: AtomicI64,
    version: &'static str,
}

/// Decrements `active_streams` when the stream ends.
pub struct StreamGuard(Arc<Metrics>);

impl Drop for StreamGuard {
    fn drop(&mut self) {
        self.0.active_streams.fetch_sub(1, Ordering::Relaxed);
    }
}

impl Metrics {
    /// `version` is reported in `gatewayd_build_info`.
    pub fn new(version: &'static str) -> Arc<Self> {
        Arc::new(Self {
            inner: Mutex::new(Inner::default()),
            sources: Mutex::new(Sources::default()),
            active_streams: AtomicI64::new(0),
            version,
        })
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, Inner> {
        // A panic while holding the lock leaves plain counters behind; they
        // are still safe to read and update.
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn sources(&self) -> std::sync::MutexGuard<'_, Sources> {
        self.sources.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Records one finished request.
    pub fn observe(&self, obs: &Observation<'_>) {
        // Allocated before the lock: observe runs on the proxy's workers.
        let route = obs.route_id.unwrap_or(UNMATCHED).to_string();
        let response_backend = obs.backend_id.map(|b| b.to_string());
        let retry_backend = obs.retried.then_some(obs.backend_id).flatten();
        let retry_backend = retry_backend.map(|b| b.to_string());
        let upstream_class = upstream_status_class(obs.upstream_status, obs.error);
        let backend = obs.backend_id.zip(obs.upstream_time);
        let backend = backend.map(|(b, time)| (b.to_string(), time));
        let class = status_class(obs.status);
        let error = obs.error.unwrap_or("none");
        let preflight = match obs.cors {
            Some(CorsOutcome::Preflight) => Some("allowed"),
            Some(CorsOutcome::PreflightDenied) => Some("denied"),
            _ => None,
        };
        let fallback = obs
            .client_ip_fallback
            .map(|reason| (obs.listener_id.to_string(), reason));
        let python_calls: Vec<(String, Duration)> = obs
            .python_calls
            .iter()
            .map(|c| (c.plugin_id.clone(), c.duration))
            .collect();
        let other = || OTHER.to_string();
        let mut inner = self.lock();
        let Inner {
            series,
            requests,
            request_duration,
            stage_pre_upstream,
            upstream_time,
            upstream_responses,
            upstream_retries,
            overload,
            identity_headers_dropped,
            auth_rejections,
            auth_total,
            rate_limited,
            ip_denied,
            cors_preflights,
            cache_requests,
            cache_bypass,
            cache_not_stored,
            cache_lock_waits,
            cache_lock_wait,
            client_ip_fallbacks,
            plugin_failures,
            plugin_bypassed,
            plugin_rejections,
            plugin_call,
            ..
        } = &mut *inner;
        if let Some(count) = slot(
            requests,
            (route.clone(), class, error),
            || (other(), class, error),
            series,
            || 0,
        ) {
            *count += 1;
        }
        if let Some(h) = slot(request_duration, route.clone(), other, series, || {
            Histogram::new(&DURATION_BUCKETS)
        }) {
            h.observe(obs.duration);
        }
        if let Some(pre) = obs.pre_upstream {
            stage_pre_upstream
                .get_or_insert_with(|| Histogram::new(&STAGE_BUCKETS))
                .observe(pre);
        }
        if let Some((backend, time)) = backend
            && let Some(h) = slot(upstream_time, backend, other, series, || {
                Histogram::new(&DURATION_BUCKETS)
            })
        {
            h.observe(time);
        }
        if let Some(backend) = response_backend
            && let Some(upstream_class) = upstream_class
            && let Some(count) = slot(
                upstream_responses,
                (backend, upstream_class),
                || (other(), upstream_class),
                series,
                || 0,
            )
        {
            *count += 1;
        }
        if let Some(backend) = retry_backend
            && let Some(count) = slot(upstream_retries, backend, other, series, || 0)
        {
            *count += 1;
        }
        if obs.error == Some("overloaded") {
            *overload += 1;
        }
        *identity_headers_dropped += u64::from(obs.identity_headers_dropped);
        if let (Some(policy), Some(method)) = (obs.auth_policy, obs.auth_attempt_method) {
            let outcome = match obs.policy {
                Some(PolicyOutcome::AuthRejected { .. }) => "rejected",
                Some(PolicyOutcome::Unavailable | PolicyOutcome::CredentialsUnavailable { .. }) => {
                    "unavailable"
                }
                Some(PolicyOutcome::Forbidden) => "forbidden",
                _ => "ok",
            };
            if let Some(count) = slot(
                auth_total,
                (policy.to_string(), method, outcome),
                || (other(), method, outcome),
                series,
                || 0,
            ) {
                *count += 1;
            }
        }
        let count = match obs.policy {
            Some(PolicyOutcome::AuthRejected { reason }) => slot(
                auth_rejections,
                (route.clone(), reason),
                || (other(), reason),
                series,
                || 0,
            ),
            Some(PolicyOutcome::RateLimited) => {
                slot(rate_limited, route.clone(), other, series, || 0)
            }
            Some(PolicyOutcome::IpDenied) => slot(ip_denied, route.clone(), other, series, || 0),
            _ => None,
        };
        if let Some(count) = count {
            *count += 1;
        }
        if let Some(result) = preflight
            && let Some(count) = slot(
                cors_preflights,
                (route.clone(), result),
                || (other(), result),
                series,
                || 0,
            )
        {
            *count += 1;
        }
        if let Some(cache) = obs.cache {
            if let Some(count) = slot(
                cache_requests,
                (route.clone(), cache.result),
                || (other(), cache.result),
                series,
                || 0,
            ) {
                *count += 1;
            }
            // The reasons are closed sets, so they carry no route label.
            if let Some(reason) = cache.reason {
                let reasons = if cache.result == "bypass" {
                    &mut *cache_bypass
                } else {
                    &mut *cache_not_stored
                };
                if let Some(count) = slot(reasons, reason, || reason, series, || 0) {
                    *count += 1;
                }
            }
            if let Some(wait) = cache.wait {
                let outcome = match (cache.result, cache.reason) {
                    (_, Some("lock_retry_limit")) => "retry_limit",
                    (_, Some("lock_give_up")) => "give_up",
                    ("hit", _) => "done",
                    _ => "retry",
                };
                if let Some(count) = slot(cache_lock_waits, outcome, || outcome, series, || 0) {
                    *count += 1;
                }
                cache_lock_wait
                    .get_or_insert_with(|| Histogram::new(&DURATION_BUCKETS))
                    .observe(wait);
            }
        }
        if let Some((listener, reason)) = fallback
            && let Some(count) = slot(
                client_ip_fallbacks,
                (listener, reason),
                || (other(), reason),
                series,
                || 0,
            )
        {
            *count += 1;
        }
        if let Some(PluginOutcome::Bypassed { code }) = obs.plugin
            && let Some(count) = slot(
                plugin_bypassed,
                (route.clone(), code),
                || (other(), code),
                series,
                || 0,
            )
        {
            *count += 1;
        }
        if matches!(obs.plugin, Some(PluginOutcome::Rejected))
            && let Some(count) = slot(plugin_rejections, route.clone(), other, series, || 0)
        {
            *count += 1;
        }
        for (plugin, duration) in python_calls {
            if let Some(h) = slot(plugin_call, plugin, other, series, || {
                Histogram::new(&PLUGIN_CALL_BUCKETS)
            }) {
                h.observe(duration);
            }
        }
        let failure = match obs.plugin {
            Some(PluginOutcome::Failed { code }) => Some(code),
            Some(PluginOutcome::Overloaded) => Some("plugin_overloaded"),
            _ => None,
        };
        if let Some(code) = failure
            && let Some(count) = slot(
                plugin_failures,
                (route, code),
                || (other(), code),
                series,
                || 0,
            )
        {
            *count += 1;
        }
    }

    /// Counts one more active stream until the guard is dropped.
    pub fn stream_started(self: &Arc<Self>) -> StreamGuard {
        self.active_streams.fetch_add(1, Ordering::Relaxed);
        StreamGuard(Arc::clone(self))
    }

    /// Records a reload outcome (closed set) and its time (Unix seconds).
    pub fn reload_result(&self, result: &'static str, unix_seconds: f64) {
        let mut inner = self.lock();
        *inner.reloads.entry(result).or_insert(0) += 1;
        inner.last_reload_seconds = Some(unix_seconds);
    }

    /// Number of retired configuration generations still held (draining).
    pub fn set_retained_generations(&self, count: u64) {
        self.lock().retained_generations = Some(count);
    }

    /// Drops every series whose route label `keep` rejects (`_none` and
    /// `_other` are always kept), freeing room under `MAX_SERIES`. V6 calls
    /// it with `retain_backends` after a reload, once the old generation has
    /// drained: a request still running on it would recreate a pruned series.
    pub fn retain_routes(&self, keep: &dyn Fn(&str) -> bool) {
        let kept = |route: &str| route == UNMATCHED || route == OTHER || keep(route);
        let mut inner = self.lock();
        let before = inner.requests.len()
            + inner.request_duration.len()
            + inner.auth_rejections.len()
            + inner.rate_limited.len()
            + inner.ip_denied.len()
            + inner.cors_preflights.len()
            + inner.cache_requests.len()
            + inner.plugin_failures.len()
            + inner.plugin_bypassed.len()
            + inner.plugin_rejections.len();
        inner.requests.retain(|(r, _, _), _| kept(r));
        inner.request_duration.retain(|r, _| kept(r));
        inner.auth_rejections.retain(|(r, _), _| kept(r));
        inner.rate_limited.retain(|r, _| kept(r));
        inner.ip_denied.retain(|r, _| kept(r));
        inner.cors_preflights.retain(|(r, _), _| kept(r));
        inner.cache_requests.retain(|(r, _), _| kept(r));
        inner.plugin_failures.retain(|(r, _), _| kept(r));
        inner.plugin_bypassed.retain(|(r, _), _| kept(r));
        inner.plugin_rejections.retain(|r, _| kept(r));
        let after = inner.requests.len()
            + inner.request_duration.len()
            + inner.auth_rejections.len()
            + inner.rate_limited.len()
            + inner.ip_denied.len()
            + inner.cors_preflights.len()
            + inner.cache_requests.len()
            + inner.plugin_failures.len()
            + inner.plugin_bypassed.len()
            + inner.plugin_rejections.len();
        inner.series -= before - after;
    }

    /// The backend ids of a configuration that was just published (at
    /// startup and on every reload). Upstream-health samples are recorded
    /// only for backends published since the last prune or kept by it, so
    /// a probe ending after its backend's last generation was dropped
    /// recreates no series (`retain_backends`).
    pub fn backends_published(&self, ids: impl IntoIterator<Item = String>) {
        let mut inner = self.lock();
        let health = &mut inner.health_backends;
        health.active = ids.into_iter().collect();
        health
            .known
            .get_or_insert_with(HashSet::new)
            .extend(health.active.iter().cloned());
    }

    /// One endpoint of `backend` left traffic (E3); `reason` is `active` or
    /// `passive`. Ignored for a backend outside the retained set (see
    /// `backends_published`).
    pub fn upstream_ejection(&self, backend: &str, reason: &'static str) {
        let backend = backend.to_string();
        let mut inner = self.lock();
        if !inner.health_backends.records(&backend) {
            return;
        }
        let Inner {
            series,
            upstream_ejections,
            ..
        } = &mut *inner;
        if let Some(count) = slot(
            upstream_ejections,
            (backend, reason),
            || (OTHER.to_string(), reason),
            series,
            || 0,
        ) {
            *count += 1;
        }
    }

    /// One active probe of `backend` ended (E3): `result` is `success`,
    /// `failure` or `skipped`; `duration`, absent for `skipped`, feeds the
    /// probe histogram. Ignored for a backend outside the retained set (see
    /// `backends_published`).
    pub fn upstream_probe(&self, backend: &str, result: &'static str, duration: Option<Duration>) {
        let backend = backend.to_string();
        let mut inner = self.lock();
        if !inner.health_backends.records(&backend) {
            return;
        }
        let Inner {
            series,
            upstream_probes,
            probe_duration,
            ..
        } = &mut *inner;
        if let Some(count) = slot(
            upstream_probes,
            (backend.clone(), result),
            || (OTHER.to_string(), result),
            series,
            || 0,
        ) {
            *count += 1;
        }
        if let Some(duration) = duration
            && let Some(h) = slot(
                probe_duration,
                backend,
                || OTHER.to_string(),
                series,
                || Histogram::new(&DURATION_BUCKETS),
            )
        {
            h.observe(duration);
        }
    }

    /// One request asked an `introspection` policy about its token.
    /// `outcome` is a closed set; `call` (the endpoint call, for requests that
    /// made one) feeds the duration histogram; `cache_entries` is the policy's
    /// cache size after the request. Policy ids are bounded by the
    /// configuration; `retain_policies` drops the series of a removed policy.
    pub fn introspection(
        &self,
        policy: &str,
        outcome: &'static str,
        call: Option<Duration>,
        cache_entries: u64,
    ) {
        let policy = policy.to_string();
        let mut inner = self.lock();
        let Inner {
            series,
            introspection_requests,
            introspection_duration,
            introspection_entries,
            ..
        } = &mut *inner;
        if let Some(count) = slot(
            introspection_requests,
            (policy.clone(), outcome),
            || (OTHER.to_string(), outcome),
            series,
            || 0,
        ) {
            *count += 1;
        }
        if let Some(call) = call
            && let Some(h) = slot(
                introspection_duration,
                policy.clone(),
                || OTHER.to_string(),
                series,
                || Histogram::new(&DURATION_BUCKETS),
            )
        {
            h.observe(call);
        }
        if let Some(entries) = slot(
            introspection_entries,
            policy,
            || OTHER.to_string(),
            series,
            || 0,
        ) {
            *entries = cache_entries;
        }
    }

    /// Drops the introspection series of every policy `keep` rejects (`_other`
    /// is always kept). Called when a configuration is published.
    pub fn retain_policies(&self, keep: &dyn Fn(&str) -> bool) {
        let mut inner = self.lock();
        let count = |inner: &Inner| {
            inner.introspection_requests.len()
                + inner.introspection_duration.len()
                + inner.introspection_entries.len()
        };
        let before = count(&inner);
        inner
            .introspection_requests
            .retain(|(p, _), _| p == OTHER || keep(p));
        inner
            .introspection_duration
            .retain(|p, _| p == OTHER || keep(p));
        inner
            .introspection_entries
            .retain(|p, _| p == OTHER || keep(p));
        let after = count(&inner);
        inner.series -= before - after;
    }

    /// Drops every `upstream_response_seconds`, `upstream_responses_total`,
    /// `upstream_retries_total`, `upstream_ejections_total`,
    /// `upstream_probes_total` and `upstream_probe_duration_seconds` series
    /// whose backend label `keep` rejects (`_other` is always kept), freeing room under
    /// `MAX_SERIES`. V6 calls it next to `retain_routes`, after the old
    /// generation has drained. Later upstream-health samples of a rejected
    /// backend are ignored until it is published again.
    pub fn retain_backends(&self, keep: &dyn Fn(&str) -> bool) {
        let mut inner = self.lock();
        let count = |inner: &Inner| {
            inner.upstream_time.len()
                + inner.upstream_responses.len()
                + inner.upstream_retries.len()
                + inner.upstream_ejections.len()
                + inner.upstream_probes.len()
                + inner.probe_duration.len()
        };
        let before = count(&inner);
        inner.upstream_time.retain(|b, _| b == OTHER || keep(b));
        inner
            .upstream_responses
            .retain(|(b, _), _| b == OTHER || keep(b));
        inner.upstream_retries.retain(|b, _| b == OTHER || keep(b));
        inner
            .upstream_ejections
            .retain(|(b, _), _| b == OTHER || keep(b));
        inner
            .upstream_probes
            .retain(|(b, _), _| b == OTHER || keep(b));
        inner.probe_duration.retain(|b, _| b == OTHER || keep(b));
        let after = count(&inner);
        inner.series -= before - after;
        let health = &mut inner.health_backends;
        if let Some(known) = health.known.as_mut() {
            known.retain(|b| keep(b));
            known.extend(health.active.iter().cloned());
        }
    }

    /// Adds an unlabelled gauge read at scrape time. Returns `false`, and
    /// adds nothing, when `name` is already taken (see `register`).
    pub fn register_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) -> bool {
        self.register(name, help, "gauge", read)
    }

    /// Adds an unlabelled counter read at scrape time. Returns `false`, and
    /// adds nothing, when `name` is already taken (see `register`).
    pub fn register_counter(
        &self,
        name: &'static str,
        help: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) -> bool {
        self.register(name, help, "counter", read)
    }

    /// A name registered twice, or one a built-in family uses, would repeat
    /// its HELP/TYPE lines, and Prometheus then rejects the whole scrape. So
    /// the first registration of a name wins and later ones are refused.
    fn register(
        &self,
        name: &'static str,
        help: &'static str,
        kind: &'static str,
        read: impl Fn() -> f64 + Send + Sync + 'static,
    ) -> bool {
        let mut sources = self.sources();
        if sources.taken(name) {
            return false;
        }
        sources.plain.push(Source {
            name,
            help,
            kind,
            read: Arc::new(read),
        });
        true
    }

    /// Adds a gauge with one label (a configuration id) read at scrape time.
    /// Once the scrape would pass `MAX_SERIES`, the rows that do not fit fold
    /// into one `_other` row holding their sum. Returns `false`, and adds nothing, when `name` is already taken (see
    /// `register`).
    pub fn register_labelled_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        label: &'static str,
        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
    ) -> bool {
        self.register_labelled(name, help, "gauge", label, read)
    }

    /// Adds a counter with one label read at scrape time (managed mode's
    /// `managed_apply_total{result}`). Returns `false`, and adds nothing,
    /// when `name` is already taken (see `register`).
    pub fn register_labelled_counter(
        &self,
        name: &'static str,
        help: &'static str,
        label: &'static str,
        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
    ) -> bool {
        self.register_labelled(name, help, "counter", label, read)
    }

    fn register_labelled(
        &self,
        name: &'static str,
        help: &'static str,
        kind: &'static str,
        label: &'static str,
        read: impl Fn() -> Vec<(String, f64)> + Send + Sync + 'static,
    ) -> bool {
        let mut sources = self.sources();
        if sources.taken(name) {
            return false;
        }
        sources.labelled.push(LabelledSource {
            name,
            help,
            kind,
            label,
            read: Arc::new(read),
        });
        true
    }

    /// Adds a gauge with two labels read at scrape time (E3's
    /// `upstream_endpoint_healthy`). It is rendered after every other
    /// labelled family. A label pair the reader returns more than once is
    /// rendered once, holding the sum of its values. Once the scrape would
    /// pass `MAX_SERIES`, the remaining rows fold into one `{_other,_other}`
    /// series holding their sum, so the whole scrape stays within the cap.
    /// Returns `false`, and adds nothing, when `name` is already taken (see
    /// `register`).
    pub fn register_pair_gauge(
        &self,
        name: &'static str,
        help: &'static str,
        labels: (&'static str, &'static str),
        read: impl Fn() -> Vec<((String, String), f64)> + Send + Sync + 'static,
    ) -> bool {
        let mut sources = self.sources();
        if sources.taken(name) {
            return false;
        }
        sources.pairs.push(PairSource {
            name,
            help,
            kind: "gauge",
            labels,
            read: Arc::new(read),
        });
        true
    }

    /// `register_pair_gauge` for a counter (the credential set apply and
    /// delta counters, by key set and result).
    pub fn register_pair_counter(
        &self,
        name: &'static str,
        help: &'static str,
        labels: (&'static str, &'static str),
        read: impl Fn() -> Vec<((String, String), f64)> + Send + Sync + 'static,
    ) -> bool {
        let mut sources = self.sources();
        if sources.taken(name) {
            return false;
        }
        sources.pairs.push(PairSource {
            name,
            help,
            kind: "counter",
            labels,
            read: Arc::new(read),
        });
        true
    }

    /// The Prometheus text exposition (format 0.0.4).
    pub fn render(&self) -> String {
        // Copy under the locks, then release them before any formatting,
        // source read or `/proc` scan.
        let inner = self.lock().clone();
        let sources = self.sources().clone();
        let mut out = String::new();
        header(&mut out, "build_info", "Build information.", "gauge");
        let _ = writeln!(
            out,
            "{PREFIX}build_info{{version=\"{}\"}} 1",
            label_value(self.version)
        );

        header(
            &mut out,
            "requests_total",
            "Requests by route, status class and gateway error code.",
            "counter",
        );
        for ((route, class, error), value) in &inner.requests {
            let _ = writeln!(
                out,
                "{PREFIX}requests_total{{route=\"{}\",status_class=\"{class}\",error=\"{error}\"}} {value}",
                label_value(route)
            );
        }
        histograms(
            &mut out,
            "request_duration_seconds",
            "Request duration by route.",
            "route",
            &inner.request_duration,
        );
        if let Some(stage) = &inner.stage_pre_upstream {
            let mut one = BTreeMap::new();
            one.insert("pre_upstream".to_string(), stage.clone());
            histograms(
                &mut out,
                "stage_duration_seconds",
                "Gateway processing time before the upstream is chosen.",
                "stage",
                &one,
            );
        }
        histograms(
            &mut out,
            "upstream_response_seconds",
            "Time from choosing the upstream to its response head, by backend.",
            "backend",
            &inner.upstream_time,
        );
        labelled_counters(
            &mut out,
            "upstream_responses_total",
            "Upstream outcomes by backend and status class (2xx, 3xx, 4xx, 5xx; error = no response because of a connect, TLS, timeout or protocol failure or the total deadline).",
            &inner
                .upstream_responses
                .iter()
                .map(|((b, class), v)| {
                    (
                        format!("backend=\"{}\",status_class=\"{class}\"", label_value(b)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "upstream_retries_total",
            "Requests sent again on a new try because a reused pooled upstream connection closed before answering; at most one retry per request.",
            &inner
                .upstream_retries
                .iter()
                .map(|(b, v)| (format!("backend=\"{}\"", label_value(b)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "upstream_ejections_total",
            "Endpoints taken out of traffic by upstream health, by backend and reason (active probes or passive outlier detection; a re-ejection from half-open counts).",
            &inner
                .upstream_ejections
                .iter()
                .map(|((b, reason), v)| {
                    (
                        format!("backend=\"{}\",reason=\"{reason}\"", label_value(b)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "upstream_probes_total",
            "Active health probes by backend and result (success, failure, or skipped when no probe slot was free within the interval).",
            &inner
                .upstream_probes
                .iter()
                .map(|((b, result), v)| {
                    (
                        format!("backend=\"{}\",result=\"{result}\"", label_value(b)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        histograms(
            &mut out,
            "upstream_probe_duration_seconds",
            "Duration of each active health probe that ran, by backend; a timed-out probe is observed at its timeout.",
            "backend",
            &inner.probe_duration,
        );
        labelled_counters(
            &mut out,
            "introspection_requests_total",
            "Requests that asked an introspection policy about their token, by policy and outcome. hit: answered from the cache; active, inactive: the endpoint's answer; unreadable: an active answer whose identity cannot be read, refused like an inactive token; unavailable: the endpoint was unreachable, too slow or did not give an answer, counted like an unavailable key set; overloaded: max_in_flight calls were running; rate_limited: the miss limit of the client; malformed, missing: no call was made; coalesced: shared the answer of a call in progress.",
            &inner
                .introspection_requests
                .iter()
                .map(|((p, outcome), v)| {
                    (
                        format!("policy=\"{}\",outcome=\"{outcome}\"", label_value(p)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        histograms(
            &mut out,
            "introspection_duration_seconds",
            "Duration of each call to an introspection endpoint, by policy; a call cut at its deadline is observed at the deadline.",
            "policy",
            &inner.introspection_duration,
        );
        header(
            &mut out,
            "introspection_cache_entries",
            "Entries in the answer cache of an introspection policy as of its last request, by policy.",
            "gauge",
        );
        for (policy, entries) in &inner.introspection_entries {
            let _ = writeln!(
                out,
                "{PREFIX}introspection_cache_entries{{policy=\"{}\"}} {entries}",
                label_value(policy)
            );
        }
        header(
            &mut out,
            "overload_rejections_total",
            "Requests refused because max_in_flight was reached.",
            "counter",
        );
        let _ = writeln!(out, "{PREFIX}overload_rejections_total {}", inner.overload);
        header(
            &mut out,
            "identity_headers_dropped_total",
            "Identity header values left out of an upstream request because they were over their size limit.",
            "counter",
        );
        let _ = writeln!(
            out,
            "{PREFIX}identity_headers_dropped_total {}",
            inner.identity_headers_dropped
        );
        header(&mut out, "active_streams", "Open stream requests.", "gauge");
        let _ = writeln!(
            out,
            "{PREFIX}active_streams {}",
            self.active_streams.load(Ordering::Relaxed).max(0)
        );
        header(&mut out, "reload_total", "Reloads by result.", "counter");
        for (result, value) in &inner.reloads {
            let _ = writeln!(out, "{PREFIX}reload_total{{result=\"{result}\"}} {value}");
        }
        if let Some(seconds) = inner.last_reload_seconds {
            header(
                &mut out,
                "last_reload_timestamp_seconds",
                "Time of the last reload attempt.",
                "gauge",
            );
            let _ = writeln!(
                out,
                "{PREFIX}last_reload_timestamp_seconds {}",
                Number(seconds)
            );
        }
        if let Some(count) = inner.retained_generations {
            header(
                &mut out,
                "retained_generations",
                "Retired configuration generations still held (draining).",
                "gauge",
            );
            let _ = writeln!(out, "{PREFIX}retained_generations {count}");
        }
        labelled_counters(
            &mut out,
            "auth_rejections_total",
            "Requests rejected by a JWT policy, by route and reason.",
            &inner
                .auth_rejections
                .iter()
                .map(|((r, reason), v)| {
                    (
                        format!("route=\"{}\",reason=\"{reason}\"", label_value(r)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "auth_total",
            "Requests met by an authenticator, by policy, method and outcome (ok, rejected, forbidden, unavailable).",
            &inner
                .auth_total
                .iter()
                .map(|((policy, method, outcome), v)| {
                    (
                        format!(
                            "policy=\"{}\",method=\"{method}\",outcome=\"{outcome}\"",
                            label_value(policy)
                        ),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "rate_limited_total",
            "Requests rejected by a local rate limit, by route.",
            &inner
                .rate_limited
                .iter()
                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "ip_denied_total",
            "Requests refused by an ip_access policy, by route.",
            &inner
                .ip_denied
                .iter()
                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "cors_preflights_total",
            "CORS preflights answered by the gateway, by route and result.",
            &inner
                .cors_preflights
                .iter()
                .map(|((r, result), v)| {
                    (
                        format!("route=\"{}\",result=\"{result}\"", label_value(r)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "cache_requests_total",
            "Requests on routes that bind response_cache, by route and result.",
            &inner
                .cache_requests
                .iter()
                .map(|((r, result), v)| {
                    (
                        format!("route=\"{}\",result=\"{result}\"", label_value(r)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "cache_bypass_total",
            "Requests that did not use the cache, by closed reason.",
            &inner
                .cache_bypass
                .iter()
                .map(|(reason, v)| (format!("reason=\"{reason}\""), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "cache_not_stored_total",
            "Responses the cache did not store, by closed reason.",
            &inner
                .cache_not_stored
                .iter()
                .map(|(reason, v)| (format!("reason=\"{reason}\""), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "cache_lock_waits_total",
            "Requests that waited behind another fill, by outcome.",
            &inner
                .cache_lock_waits
                .iter()
                .map(|(outcome, v)| (format!("outcome=\"{outcome}\""), *v))
                .collect::<Vec<_>>(),
        );
        if let Some(wait) = &inner.cache_lock_wait {
            plain_histogram(
                &mut out,
                "cache_lock_wait_seconds",
                "Time requests spent waiting behind a fill.",
                wait,
            );
        }
        labelled_counters(
            &mut out,
            "client_ip_fallbacks_total",
            "Requests whose forwarded client chain was not used, by listener and reason.",
            &inner
                .client_ip_fallbacks
                .iter()
                .map(|((l, reason), v)| {
                    (
                        format!("listener=\"{}\",reason=\"{reason}\"", label_value(l)),
                        *v,
                    )
                })
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "plugin_failures_total",
            "Lua and Python plugin failures by route and code.",
            &inner
                .plugin_failures
                .iter()
                .map(|((r, code), v)| (format!("route=\"{}\",code=\"{code}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "plugin_bypassed_total",
            "Fail-open Python plugin bindings that let the request continue without the plugin, by route and code.",
            &inner
                .plugin_bypassed
                .iter()
                .map(|((r, code), v)| (format!("route=\"{}\",code=\"{code}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        labelled_counters(
            &mut out,
            "plugin_rejections_total",
            "Valid Python plugin rejects by route.",
            &inner
                .plugin_rejections
                .iter()
                .map(|(r, v)| (format!("route=\"{}\"", label_value(r)), *v))
                .collect::<Vec<_>>(),
        );
        histograms(
            &mut out,
            "plugin_call_seconds",
            "Python plugin call time from admission to the validated answer, queue wait included, by plugin.",
            "plugin",
            &inner.plugin_call,
        );
        for source in &sources.plain {
            header(&mut out, source.name, source.help, source.kind);
            let _ = writeln!(out, "{PREFIX}{} {}", source.name, Number((source.read)()));
        }
        // Labelled series written so far: the stored label sets plus the
        // rows of the one-label scrape-time gauges.
        let mut rendered = inner.series;
        for source in &sources.labelled {
            header(&mut out, source.name, source.help, source.kind);
            let mut rows = (source.read)();
            // A scrape-time family has no cap of its own (cached routes, for
            // one). Once its rows would pass `MAX_SERIES`, the ones that do
            // not fit fold into one `_other` row holding their sum.
            if rendered + rows.len() > MAX_SERIES {
                let keep = MAX_SERIES.saturating_sub(rendered + 1).min(rows.len());
                let folded: f64 = rows.split_off(keep).iter().map(|(_, v)| *v).sum();
                match rows.iter_mut().find(|(label, _)| label == OTHER) {
                    Some((_, value)) => *value += folded,
                    None => rows.push((OTHER.to_string(), folded)),
                }
            }
            for (label, value) in rows {
                rendered += 1;
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{}=\"{}\"}} {}",
                    source.name,
                    source.label,
                    label_value(&label),
                    Number(value)
                );
            }
        }
        for source in &sources.pairs {
            header(&mut out, source.name, source.help, source.kind);
            let rows = distinct_pairs((source.read)());
            // At most MAX_SERIES - rendered - 1 rows keep their labels; the
            // rest fold into one `_other` series (spec E3 section 7).
            let keep = rows.len().min(MAX_SERIES.saturating_sub(rendered + 1));
            let (kept, folded) = rows.split_at(keep);
            let mut kept = kept.to_vec();
            if !folded.is_empty() {
                let sum: f64 = folded.iter().map(|(_, v)| *v).sum();
                let other = (OTHER.to_string(), OTHER.to_string());
                // A real row named like the fold takes the sum, so the
                // label pair is still written once.
                match kept.iter_mut().find(|(pair, _)| *pair == other) {
                    Some((_, value)) => *value += sum,
                    None => kept.push((other, sum)),
                }
            }
            let (first, second) = source.labels;
            for ((a, b), value) in &kept {
                let _ = writeln!(
                    out,
                    "{PREFIX}{}{{{first}=\"{}\",{second}=\"{}\"}} {}",
                    source.name,
                    label_value(a),
                    label_value(b),
                    Number(*value)
                );
            }
            rendered += kept.len();
        }
        for (name, help, value) in process_metrics() {
            let _ = writeln!(
                out,
                "# HELP {name} {help}\n# TYPE {name} gauge\n{name} {}",
                Number(value)
            );
        }
        out
    }

    /// Number of labelled series currently kept (for tests and the cap).
    pub fn series(&self) -> usize {
        self.lock().series
    }
}

fn status_class(status: Option<u16>) -> &'static str {
    match status {
        Some(100..=199) => "1xx",
        Some(200..=299) => "2xx",
        Some(300..=399) => "3xx",
        Some(400..=499) => "4xx",
        Some(500..=599) => "5xx",
        _ => "none",
    }
}

/// Closed class of what a backend answered: the status class of its
/// response, or `error` when it gave none because of an upstream failure
/// (`upstream_*` codes, or the total deadline). 1xx (an upgrade's 101)
/// counts as `2xx`: the upstream accepted the request. A request that ended
/// for a client-side or gateway reason without an upstream response
/// (`client_closed`, `body_too_large`, a drained generation) is not an
/// upstream outcome and gets no sample.
fn upstream_status_class(status: Option<u16>, error: Option<&str>) -> Option<&'static str> {
    match status {
        Some(100..=299) => Some("2xx"),
        Some(300..=399) => Some("3xx"),
        Some(400..=499) => Some("4xx"),
        Some(500..=599) => Some("5xx"),
        _ => match error {
            Some(code) if code.starts_with("upstream_") || code == "deadline_exceeded" => {
                Some("error")
            }
            _ => None,
        },
    }
}

/// `rows` with each label pair once, in first-seen order, holding the sum of
/// its values: two endpoints of a backend may share an address, and a scrape
/// that repeats a label set is rejected by Prometheus. For a 0/1 gauge the
/// sum is the number of usable endpoints among them, the rule of plan
/// decision 15, `HealthSelector::gauge` and the `_other` fold.
fn distinct_pairs(rows: Vec<((String, String), f64)>) -> Vec<((String, String), f64)> {
    let mut index: HashMap<(String, String), usize> = HashMap::with_capacity(rows.len());
    let mut out: Vec<((String, String), f64)> = Vec::with_capacity(rows.len());
    for (pair, value) in rows {
        match index.get(&pair) {
            Some(&at) => out[at].1 += value,
            None => {
                index.insert(pair.clone(), out.len());
                out.push((pair, value));
            }
        }
    }
    out
}

/// A sample value in the exposition's spelling: `+Inf`, `-Inf` and `NaN`
/// where Rust would write `inf`, `-inf` and `NaN`.
struct Number(f64);

impl std::fmt::Display for Number {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self.0 {
            v if v.is_nan() => f.write_str("NaN"),
            f64::INFINITY => f.write_str("+Inf"),
            f64::NEG_INFINITY => f.write_str("-Inf"),
            v => write!(f, "{v}"),
        }
    }
}

fn header(out: &mut String, name: &str, help: &str, kind: &str) {
    let _ = writeln!(
        out,
        "# HELP {PREFIX}{name} {help}\n# TYPE {PREFIX}{name} {kind}"
    );
}

fn labelled_counters(out: &mut String, name: &str, help: &str, rows: &[(String, u64)]) {
    header(out, name, help, "counter");
    for (labels, value) in rows {
        let _ = writeln!(out, "{PREFIX}{name}{{{labels}}} {value}");
    }
}

fn histograms(
    out: &mut String,
    name: &str,
    help: &str,
    label: &str,
    series: &BTreeMap<String, Histogram>,
) {
    header(out, name, help, "histogram");
    for (key, h) in series {
        let key = label_value(key);
        for (bound, count) in h.bounds.iter().zip(&h.counts) {
            let _ = writeln!(
                out,
                "{PREFIX}{name}_bucket{{{label}=\"{key}\",le=\"{bound}\"}} {count}"
            );
        }
        let _ = writeln!(
            out,
            "{PREFIX}{name}_bucket{{{label}=\"{key}\",le=\"+Inf\"}} {}\n{PREFIX}{name}_sum{{{label}=\"{key}\"}} {}\n{PREFIX}{name}_count{{{label}=\"{key}\"}} {}",
            h.count,
            Number(h.sum),
            h.count
        );
    }
}

/// A histogram with no label.
fn plain_histogram(out: &mut String, name: &str, help: &str, h: &Histogram) {
    header(out, name, help, "histogram");
    for (bound, count) in h.bounds.iter().zip(&h.counts) {
        let _ = writeln!(out, "{PREFIX}{name}_bucket{{le=\"{bound}\"}} {count}");
    }
    let _ = writeln!(
        out,
        "{PREFIX}{name}_bucket{{le=\"+Inf\"}} {}\n{PREFIX}{name}_sum {}\n{PREFIX}{name}_count {}",
        h.count,
        Number(h.sum),
        h.count
    );
}

/// Resident memory and open file descriptors, read from `/proc` at scrape
/// time. Empty where `/proc` does not exist (macOS).
fn process_metrics() -> Vec<(&'static str, &'static str, f64)> {
    let mut out = Vec::new();
    if let Ok(statm) = std::fs::read_to_string("/proc/self/statm")
        && let Some(pages) = statm
            .split_whitespace()
            .nth(1)
            .and_then(|p| p.parse::<f64>().ok())
    {
        out.push((
            "process_resident_memory_bytes",
            "Resident memory size in bytes.",
            pages * 4096.0,
        ));
    }
    if let Ok(entries) = std::fs::read_dir("/proc/self/fd") {
        out.push((
            "process_open_fds",
            "Number of open file descriptors.",
            entries.count() as f64,
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::observation::{CacheObservation, PythonCall};

    fn obs(route: Option<&'static str>, status: u16) -> Observation<'static> {
        Observation {
            route_id: route,
            status: Some(status),
            duration: Duration::from_millis(3),
            ..Observation::default()
        }
    }

    #[test]
    fn requests_are_counted_by_route_class_and_error() {
        let m = Metrics::new("0.1.0");
        m.observe(&obs(Some("api"), 200));
        m.observe(&obs(Some("api"), 201));
        m.observe(&Observation {
            error: Some("no_route"),
            ..obs(None, 404)
        });
        let text = m.render();
        assert!(text.contains(
            "gatewayd_requests_total{route=\"api\",status_class=\"2xx\",error=\"none\"} 2"
        ));
        assert!(text.contains(
            "gatewayd_requests_total{route=\"_none\",status_class=\"4xx\",error=\"no_route\"} 1"
        ));
        assert!(text.contains("gatewayd_build_info{version=\"0.1.0\"} 1"));
    }

    #[test]
    fn histogram_buckets_are_cumulative() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("api"), 200)); // 3 ms
        let text = m.render();
        assert!(
            text.contains("gatewayd_request_duration_seconds_bucket{route=\"api\",le=\"0.005\"} 1")
        );
        assert!(
            text.contains("gatewayd_request_duration_seconds_bucket{route=\"api\",le=\"+Inf\"} 1")
        );
        assert!(text.contains("gatewayd_request_duration_seconds_count{route=\"api\"} 1"));
    }

    #[test]
    fn series_are_capped_and_overflow_to_other() {
        let m = Metrics::new("t");
        let routes: Vec<String> = (0..2 * MAX_SERIES).map(|i| format!("r{i}")).collect();
        for route in &routes {
            let route: &'static str = Box::leak(route.clone().into_boxed_str());
            m.observe(&obs(Some(route), 200));
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        let text = m.render();
        assert!(text.contains("route=\"_other\""));
        assert!(!text.contains(&format!("route=\"r{}\"", 2 * MAX_SERIES - 1)));
    }

    #[test]
    fn removed_routes_are_pruned() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("old"), 200));
        m.observe(&obs(Some("new"), 200));
        let before = m.series();
        m.retain_routes(&|r| r == "new");
        assert!(m.series() < before);
        let text = m.render();
        assert!(!text.contains("route=\"old\""));
        assert!(text.contains("route=\"new\""));
    }

    fn leak(s: String) -> &'static str {
        Box::leak(s.into_boxed_str())
    }

    #[test]
    fn removed_backends_are_pruned() {
        let m = Metrics::new("t");
        for i in 0..1100 {
            m.observe(&Observation {
                backend_id: Some(leak(format!("b{i}"))),
                upstream_time: Some(Duration::from_millis(1)),
                ..obs(Some("api"), 200)
            });
        }
        let full = m.series();
        assert!(m.render().contains("backend=\"_other\""));
        m.retain_backends(&|b| b == "b0" || b == "b1");
        assert!(m.series() < full / 2, "{} of {full}", m.series());
        let text = m.render();
        assert!(!text.contains("backend=\"b2\""));
        assert!(text.contains("backend=\"b1\""));
        // The freed room is usable again: a new route gets its own series.
        m.observe(&obs(Some("fresh"), 200));
        assert!(m.render().contains("route=\"fresh\""));
    }

    #[test]
    fn the_series_cap_is_a_hard_bound() {
        let m = Metrics::new("t");
        let statuses = [200, 301, 404, 503, 101];
        let errors = ["none", "a", "b", "c", "d", "e", "f", "g"];
        for i in 0..2 * MAX_SERIES {
            let route = leak(format!("r{i}"));
            for status in statuses {
                for error in errors {
                    m.observe(&Observation {
                        error: Some(error),
                        ..obs(Some(route), status)
                    });
                }
            }
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        let text = m.render();
        let labelled = text
            .lines()
            .filter(|l| l.starts_with("gatewayd_requests_total{"))
            .count();
        assert!(labelled > 0 && labelled <= MAX_SERIES);
        // Overflow traffic is still counted, under `_other`.
        assert!(text.contains(
            "gatewayd_requests_total{route=\"_other\",status_class=\"5xx\",error=\"g\"}"
        ));
    }

    #[test]
    fn cache_results_reasons_and_waits_have_their_own_families_under_the_cap() {
        let m = Metrics::new("t");
        let cached = |route, result, reason, wait: Option<u64>| Observation {
            cache: Some(CacheObservation {
                result,
                reason,
                age_seconds: None,
                wait: wait.map(Duration::from_millis),
            }),
            ..obs(Some(route), 200)
        };
        m.observe(&cached("a", "miss", None, None));
        m.observe(&cached("a", "hit", None, Some(40)));
        m.observe(&cached("a", "bypass", Some("authorization"), None));
        m.observe(&cached("a", "miss", Some("set_cookie"), None));
        m.observe(&cached("a", "miss", Some("lock_give_up"), Some(900)));
        m.observe(&obs(Some("b"), 200));
        let text = m.render();
        for series in [
            "gatewayd_cache_requests_total{route=\"a\",result=\"miss\"} 3",
            "gatewayd_cache_requests_total{route=\"a\",result=\"hit\"} 1",
            "gatewayd_cache_requests_total{route=\"a\",result=\"bypass\"} 1",
            "gatewayd_cache_bypass_total{reason=\"authorization\"} 1",
            "gatewayd_cache_not_stored_total{reason=\"set_cookie\"} 1",
            "gatewayd_cache_lock_waits_total{outcome=\"done\"} 1",
            "gatewayd_cache_lock_waits_total{outcome=\"give_up\"} 1",
            "gatewayd_cache_lock_wait_seconds_count 2",
        ] {
            assert!(text.contains(series), "{series}\n{text}");
        }
        // A route without a cache has no cache series.
        assert!(!text.contains("route=\"b\",result="));

        // The route label obeys the series cap like every other family.
        let m = Metrics::new("t");
        for i in 0..2 * MAX_SERIES {
            m.observe(&cached(leak(format!("r{i}")), "hit", None, None));
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        assert!(
            m.render()
                .contains("gatewayd_cache_requests_total{route=\"_other\",result=\"hit\"}")
        );
    }

    #[test]
    fn cache_lock_wait_outcomes_and_every_reason_class_are_counted_and_routes_pruned() {
        let m = Metrics::new("t");
        let cached = |route, result, reason, wait: Option<u64>| Observation {
            cache: Some(CacheObservation {
                result,
                reason,
                age_seconds: None,
                wait: wait.map(Duration::from_millis),
            }),
            ..obs(Some(route), 200)
        };
        m.observe(&cached("a", "miss", Some("lock_retry_limit"), Some(5)));
        m.observe(&cached("a", "miss", Some("lock_give_up"), Some(5)));
        m.observe(&cached("a", "expired", None, Some(5)));
        m.observe(&cached("a", "miss", Some("encoding_not_accepted"), None));
        m.observe(&cached("a", "bypass", Some("authorization"), None));
        let text = m.render();
        for series in [
            "gatewayd_cache_lock_waits_total{outcome=\"retry_limit\"} 1",
            "gatewayd_cache_lock_waits_total{outcome=\"give_up\"} 1",
            "gatewayd_cache_lock_waits_total{outcome=\"retry\"} 1",
            "gatewayd_cache_lock_wait_seconds_count 3",
            "gatewayd_cache_not_stored_total{reason=\"encoding_not_accepted\"} 1",
            "gatewayd_cache_bypass_total{reason=\"authorization\"} 1",
        ] {
            assert!(text.contains(series), "{series}\n{text}");
        }
        assert!(!text.contains("gatewayd_cache_lock_waits_total{outcome=\"done\"}"));
        // The route family is pruned with the route and the series count
        // stays consistent; the closed-reason families have no route label.
        m.retain_routes(&|_| false);
        let text = m.render();
        assert!(!text.contains("gatewayd_cache_requests_total{"));
        assert!(text.contains("gatewayd_cache_bypass_total{reason=\"authorization\"} 1"));
        // What is left carries no route: 3 lock-wait outcomes, 1 bypass
        // reason and 3 not-stored reasons (a miss that waited names one).
        assert_eq!(m.series(), 7);
    }

    #[test]
    fn auth_total_counts_by_policy_method_and_a_closed_outcome() {
        let m = Metrics::new("t");
        let met = |policy: Option<PolicyOutcome>, status| Observation {
            auth_policy: Some("partners-key"),
            auth_attempt_method: Some("api_key"),
            policy,
            ..obs(Some("api"), status)
        };
        m.observe(&met(Some(PolicyOutcome::Allowed), 200));
        m.observe(&met(Some(PolicyOutcome::Allowed), 200));
        m.observe(&met(
            Some(PolicyOutcome::AuthRejected { reason: "unknown" }),
            401,
        ));
        m.observe(&met(
            Some(PolicyOutcome::CredentialsUnavailable {
                reason: "stale_set",
            }),
            503,
        ));
        m.observe(&met(Some(PolicyOutcome::Forbidden), 403));
        m.observe(&obs(Some("api"), 200));
        let text = m.render();
        for (outcome, count) in [
            ("ok", 2),
            ("rejected", 1),
            ("unavailable", 1),
            ("forbidden", 1),
        ] {
            let line = format!(
                "gatewayd_auth_total{{policy=\"partners-key\",method=\"api_key\",outcome=\"{outcome}\"}} {count}"
            );
            assert!(text.contains(&line), "{line}\n{text}");
        }
        assert_eq!(
            text.matches("gatewayd_auth_total{").count(),
            4,
            "a request with no authenticator adds no series"
        );
        assert!(text.contains("# TYPE gatewayd_auth_total counter"));
    }

    #[test]
    fn a_pair_counter_is_typed_as_a_counter() {
        let m = Metrics::new("t");
        assert!(m.register_pair_counter(
            "credential_set_apply_total",
            "Credential messages applied, by key set and result.",
            ("key_set", "result"),
            || vec![(("partners".into(), "ack".into()), 3.0)],
        ));
        let text = m.render();
        assert!(
            text.contains("# TYPE gatewayd_credential_set_apply_total counter"),
            "{text}"
        );
        assert!(text.contains(
            "gatewayd_credential_set_apply_total{key_set=\"partners\",result=\"ack\"} 3"
        ));
    }

    #[test]
    fn policy_and_plugin_outcomes_have_their_own_families() {
        let m = Metrics::new("t");
        m.observe(&Observation {
            policy: Some(PolicyOutcome::AuthRejected { reason: "expired" }),
            ..obs(Some("api"), 401)
        });
        m.observe(&Observation {
            policy: Some(PolicyOutcome::RateLimited),
            ..obs(Some("api"), 429)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Overloaded),
            ..obs(Some("api"), 503)
        });
        let text = m.render();
        assert!(
            text.contains("gatewayd_auth_rejections_total{route=\"api\",reason=\"expired\"} 1")
        );
        assert!(text.contains("gatewayd_rate_limited_total{route=\"api\"} 1"));
        assert!(text.contains(
            "gatewayd_plugin_failures_total{route=\"api\",code=\"plugin_overloaded\"} 1"
        ));
    }

    #[test]
    fn dropped_identity_headers_are_counted_without_labels() {
        let m = Metrics::new("t");
        assert!(
            m.render()
                .contains("gatewayd_identity_headers_dropped_total 0")
        );
        m.observe(&Observation {
            identity_headers_dropped: 2,
            ..obs(Some("api"), 200)
        });
        m.observe(&Observation {
            identity_headers_dropped: 1,
            ..obs(Some("other"), 200)
        });
        m.observe(&obs(Some("api"), 200));
        let text = m.render();
        assert!(
            text.contains("gatewayd_identity_headers_dropped_total 3"),
            "{text}"
        );
        assert!(text.contains("# TYPE gatewayd_identity_headers_dropped_total counter"));
    }

    #[test]
    fn a_forbidden_request_is_counted_in_requests_total_by_its_error() {
        let m = Metrics::new("t");
        m.observe(&Observation {
            policy: Some(PolicyOutcome::Forbidden),
            error: Some("forbidden"),
            ..obs(Some("api"), 403)
        });
        assert!(m.render().contains(
            "gatewayd_requests_total{route=\"api\",status_class=\"4xx\",error=\"forbidden\"} 1"
        ));
    }

    #[test]
    fn edge_outcomes_have_their_own_families() {
        let m = Metrics::new("t");
        m.observe(&Observation {
            policy: Some(PolicyOutcome::IpDenied),
            error: Some("ip_denied"),
            ..obs(Some("api"), 403)
        });
        m.observe(&Observation {
            cors: Some(CorsOutcome::Preflight),
            ..obs(Some("api"), 204)
        });
        m.observe(&Observation {
            cors: Some(CorsOutcome::PreflightDenied),
            error: Some("cors_preflight_denied"),
            ..obs(Some("api"), 403)
        });
        // An actual request's CORS result is not a preflight.
        m.observe(&Observation {
            cors: Some(CorsOutcome::Allowed),
            ..obs(Some("api"), 200)
        });
        m.observe(&Observation {
            listener_id: "public",
            client_ip_fallback: Some("malformed"),
            ..obs(Some("api"), 200)
        });
        let text = m.render();
        assert!(text.contains("gatewayd_ip_denied_total{route=\"api\"} 1\n"));
        assert!(
            text.contains("gatewayd_cors_preflights_total{route=\"api\",result=\"allowed\"} 1\n")
        );
        assert!(
            text.contains("gatewayd_cors_preflights_total{route=\"api\",result=\"denied\"} 1\n")
        );
        assert_eq!(text.matches("gatewayd_cors_preflights_total{").count(), 2);
        assert!(text.contains(
            "gatewayd_client_ip_fallbacks_total{listener=\"public\",reason=\"malformed\"} 1\n"
        ));
        assert!(text.contains(
            "gatewayd_requests_total{route=\"api\",status_class=\"4xx\",error=\"ip_denied\"} 1"
        ));
        // Route families are pruned with the route; listener ids change only
        // with a restart, so their family is kept.
        m.retain_routes(&|_| false);
        let text = m.render();
        assert!(!text.contains("gatewayd_ip_denied_total{"));
        assert!(!text.contains("gatewayd_cors_preflights_total{"));
        assert!(text.contains("gatewayd_client_ip_fallbacks_total{listener=\"public\""));
    }

    #[test]
    fn upstream_responses_are_counted_by_backend_and_class() {
        let m = Metrics::new("t");
        let one = |backend, upstream_status: Option<u16>| Observation {
            backend_id: Some(backend),
            upstream_status,
            ..obs(Some("api"), upstream_status.unwrap_or(502))
        };
        for status in [Some(200), Some(204), Some(101), Some(301), Some(404)] {
            m.observe(&one("a", status));
        }
        m.observe(&one("a", Some(503)));
        m.observe(&Observation {
            error: Some("upstream_unavailable"),
            ..one("a", None)
        });
        m.observe(&one("b", Some(200)));
        m.observe(&obs(Some("api"), 404)); // no backend chosen: not counted
        let text = m.render();
        let count = |b: &str, c: &str| {
            text.lines()
                .find_map(|l| {
                    l.strip_prefix(&format!(
                        "gatewayd_upstream_responses_total{{backend=\"{b}\",status_class=\"{c}\"}} "
                    ))
                })
                .map(|v| v.parse::<u64>().unwrap())
        };
        assert_eq!(count("a", "2xx"), Some(3));
        assert_eq!(count("a", "3xx"), Some(1));
        assert_eq!(count("a", "4xx"), Some(1));
        assert_eq!(count("a", "5xx"), Some(1));
        assert_eq!(count("a", "error"), Some(1));
        assert_eq!(count("b", "2xx"), Some(1));
        assert_eq!(
            text.matches("gatewayd_upstream_responses_total{").count(),
            6
        );
    }

    #[test]
    fn a_retried_request_is_one_response_and_one_retry() {
        let m = Metrics::new("t");
        let one = |retried, upstream_status: Option<u16>, error| Observation {
            backend_id: Some("a"),
            upstream_status,
            error,
            retried,
            ..obs(Some("api"), upstream_status.unwrap_or(502))
        };
        m.observe(&one(false, Some(200), None));
        m.observe(&one(true, Some(200), None));
        m.observe(&one(true, None, Some("upstream_unavailable")));
        m.observe(&Observation {
            retried: true,
            ..obs(Some("api"), 502) // no backend: never counted
        });
        let text = m.render();
        assert!(text.contains("gatewayd_upstream_retries_total{backend=\"a\"} 2\n"));
        assert_eq!(text.matches("gatewayd_upstream_retries_total{").count(), 1);
        // The final outcome is counted once per request, retried or not.
        assert!(
            text.contains(
                "gatewayd_upstream_responses_total{backend=\"a\",status_class=\"2xx\"} 2\n"
            )
        );
        assert!(text.contains(
            "gatewayd_upstream_responses_total{backend=\"a\",status_class=\"error\"} 1\n"
        ));
        m.retain_backends(&|_| false);
        assert!(!m.render().contains("gatewayd_upstream_retries_total{"));
    }

    #[test]
    fn client_outcomes_are_not_backend_errors() {
        let m = Metrics::new("t");
        let one = |error: &'static str| Observation {
            backend_id: Some("b"),
            upstream_status: None,
            error: Some(error),
            ..obs(Some("api"), 503)
        };
        for error in ["client_closed", "body_too_large", "generation_drained"] {
            m.observe(&one(error));
        }
        assert!(!m.render().contains("gatewayd_upstream_responses_total{"));
        for error in [
            "upstream_unavailable",
            "upstream_timeout",
            "upstream_tls",
            "upstream_invalid",
            "deadline_exceeded",
        ] {
            m.observe(&one(error));
        }
        assert!(
            m.render().contains(
                "gatewayd_upstream_responses_total{backend=\"b\",status_class=\"error\"} 5"
            )
        );
    }

    #[test]
    fn upstream_responses_obey_the_series_cap_and_pruning() {
        let m = Metrics::new("t");
        for i in 0..2 * MAX_SERIES {
            for status in [200, 404, 503] {
                m.observe(&Observation {
                    backend_id: Some(leak(format!("b{i}"))),
                    upstream_status: Some(status),
                    ..obs(None, status)
                });
            }
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        let text = m.render();
        assert!(text.contains(
            "gatewayd_upstream_responses_total{backend=\"_other\",status_class=\"5xx\"}"
        ));
        m.retain_backends(&|b| b == "b0");
        let text = m.render();
        assert!(!text.contains("backend=\"b1\""));
        assert!(
            text.contains(
                "gatewayd_upstream_responses_total{backend=\"b0\",status_class=\"2xx\"} 1"
            )
        );
        assert!(m.series() < 16, "{}", m.series());
    }

    #[test]
    fn active_streams_follow_their_guards() {
        let m = Metrics::new("t");
        let a = m.stream_started();
        let _b = m.stream_started();
        assert!(m.render().contains("gatewayd_active_streams 2"));
        drop(a);
        assert!(m.render().contains("gatewayd_active_streams 1"));
    }

    #[test]
    fn registered_sources_are_read_at_scrape() {
        let m = Metrics::new("t");
        let value = Arc::new(AtomicI64::new(3));
        let read = Arc::clone(&value);
        m.register_gauge("in_flight", "Requests in flight.", move || {
            read.load(Ordering::Relaxed) as f64
        });
        assert!(m.render().contains("gatewayd_in_flight 3"));
        value.store(5, Ordering::Relaxed);
        assert!(m.render().contains("gatewayd_in_flight 5"));
    }

    #[test]
    fn requests_are_recorded_while_a_scrape_reads_its_sources() {
        let m = Metrics::new("t");
        let observer = Arc::clone(&m);
        // Read in the middle of a scrape: records a request on another
        // thread and waits for it. Were the registry lock held while sources
        // are read, that request could not be recorded until the scrape
        // ended, and the gauge would read 0 after the 5 s wait.
        m.register_gauge("probe", "Test probe.", move || {
            let (done, recorded) = std::sync::mpsc::channel();
            let observer = Arc::clone(&observer);
            std::thread::spawn(move || {
                observer.observe(&obs(Some("api"), 200));
                let _ = done.send(());
            });
            f64::from(u8::from(
                recorded.recv_timeout(Duration::from_secs(5)).is_ok(),
            ))
        });
        let text = m.render();
        assert!(
            text.contains("gatewayd_probe 1"),
            "observe waited for the scrape"
        );
    }

    /// Run with `cargo test --release -p gateway-telemetry -- --ignored
    /// --nocapture observe_latency`: prints `observe` latency with and
    /// without a client scraping in a loop.
    #[test]
    #[ignore = "benchmark"]
    fn observe_latency_under_a_looping_scraper() {
        fn run(scrape: bool) -> [Duration; 5] {
            let m = Metrics::new("t");
            for i in 0..MAX_SERIES {
                m.observe(&Observation {
                    backend_id: Some("b"),
                    upstream_time: Some(Duration::from_millis(1)),
                    ..obs(Some(leak(format!("r{i}"))), 200)
                });
            }
            let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
            let scraper = scrape.then(|| {
                let (m, stop) = (Arc::clone(&m), Arc::clone(&stop));
                std::thread::spawn(move || {
                    while !stop.load(Ordering::Relaxed) {
                        std::hint::black_box(m.render());
                    }
                })
            });
            let started = std::time::Instant::now();
            let observers: Vec<_> = (0..4)
                .map(|t| {
                    let m = Arc::clone(&m);
                    std::thread::spawn(move || {
                        let route = leak(format!("r{t}"));
                        (0..50_000)
                            .map(|_| {
                                let started = std::time::Instant::now();
                                m.observe(&obs(Some(route), 200));
                                started.elapsed()
                            })
                            .collect::<Vec<_>>()
                    })
                })
                .collect();
            let mut all: Vec<Duration> = observers
                .into_iter()
                .flat_map(|o| o.join().unwrap())
                .collect();
            let wall = started.elapsed();
            stop.store(true, Ordering::Relaxed);
            if let Some(s) = scraper {
                s.join().unwrap();
            }
            all.sort();
            let at = |q: f64| all[((all.len() - 1) as f64 * q) as usize];
            [at(0.5), at(0.99), at(0.999), at(1.0), wall]
        }
        for scrape in [false, true] {
            let [p50, p99, p999, max, wall] = run(scrape);
            println!(
                "scraper={scrape}: observe p50={p50:?} p99={p99:?} p999={p999:?} \
                 max={max:?}; 4x50k observes took {wall:?}"
            );
        }
    }

    #[test]
    fn introspection_series_carry_the_policy_and_a_closed_outcome_and_never_a_token() {
        let m = Metrics::new("t");
        m.introspection("idp", "active", Some(Duration::from_millis(20)), 1);
        m.introspection("idp", "hit", None, 1);
        m.introspection("idp", "hit", None, 1);
        m.introspection("idp", "unavailable", Some(Duration::from_secs(2)), 1);
        let text = m.render();
        for line in [
            "# TYPE gatewayd_introspection_requests_total counter",
            "gatewayd_introspection_requests_total{policy=\"idp\",outcome=\"active\"} 1",
            "gatewayd_introspection_requests_total{policy=\"idp\",outcome=\"hit\"} 2",
            "gatewayd_introspection_requests_total{policy=\"idp\",outcome=\"unavailable\"} 1",
            "# TYPE gatewayd_introspection_duration_seconds histogram",
            "gatewayd_introspection_duration_seconds_count{policy=\"idp\"} 2",
            "# TYPE gatewayd_introspection_cache_entries gauge",
            "gatewayd_introspection_cache_entries{policy=\"idp\"} 1",
        ] {
            assert!(text.contains(line), "{line}\n{text}");
        }
    }

    #[test]
    fn the_introspection_outcomes_are_described_the_way_requests_are_refused() {
        let m = Metrics::new("t");
        m.introspection("idp", "unreadable", Some(Duration::from_millis(5)), 0);
        let text = m.render();
        let help = text
            .lines()
            .find(|l| l.starts_with("# HELP gatewayd_introspection_requests_total"))
            .expect("the help line");
        // An endpoint that cannot be reached is counted like a key set that cannot
        // (`unavailable`); an answer whose identity cannot be read is refused like an
        // inactive token (`unreadable` here, `rejected` in `gatewayd_auth_total`).
        for outcome in [
            "hit",
            "active",
            "inactive",
            "unreadable",
            "unavailable",
            "overloaded",
            "rate_limited",
            "malformed",
            "missing",
            "coalesced",
        ] {
            assert!(help.contains(outcome), "{outcome} in {help}");
        }
        assert!(help.contains("unreachable"), "{help}");
    }

    #[test]
    fn a_removed_introspection_policy_loses_its_series_and_frees_its_budget() {
        let m = Metrics::new("t");
        m.introspection("old", "hit", Some(Duration::from_millis(1)), 3);
        m.introspection("new", "hit", None, 1);
        m.retain_policies(&|p| p == "new");
        let text = m.render();
        assert!(!text.contains("policy=\"old\""), "{text}");
        assert!(text.contains("policy=\"new\""));
        // The built-in names are reserved: an extension cannot register them.
        assert!(!m.register_gauge("introspection_cache_entries", "Clash.", || 1.0));
    }

    #[test]
    fn labelled_counters_render_with_the_counter_type() {
        let m = Metrics::new("t");
        assert!(m.register_labelled_counter(
            "managed_apply_total",
            "Snapshots answered.",
            "result",
            || { vec![("ack".into(), 2.0), ("nack".into(), 1.0)] }
        ));
        let text = m.render();
        assert!(text.contains("# TYPE gatewayd_managed_apply_total counter\n"));
        assert!(text.contains("gatewayd_managed_apply_total{result=\"ack\"} 2\n"));
        assert!(text.contains("gatewayd_managed_apply_total{result=\"nack\"} 1\n"));
        assert!(!m.register_labelled_counter("managed_apply_total", "Again.", "result", Vec::new));
    }

    #[test]
    fn duplicate_metric_names_are_rejected() {
        let m = Metrics::new("t");
        m.register_gauge("in_flight", "Requests in flight.", || 1.0);
        m.register_counter("in_flight", "Again.", || 2.0);
        m.register_labelled_gauge("in_flight", "Again.", "id", Vec::new);
        // A built-in family name is taken too.
        m.register_gauge("requests_total", "Clash.", || 3.0);
        let text = m.render();
        // A second HELP/TYPE for one name fails the whole scrape.
        assert_eq!(text.matches("# TYPE gatewayd_in_flight ").count(), 1);
        assert!(text.contains("gatewayd_in_flight 1\n"));
        assert_eq!(text.matches("# TYPE gatewayd_requests_total ").count(), 1);
        assert!(!text.contains("gatewayd_requests_total 3"));
    }

    #[test]
    fn special_values_use_the_prometheus_spelling() {
        let m = Metrics::new("t");
        m.register_gauge("up_inf", "Test.", || f64::INFINITY);
        m.register_gauge("down_inf", "Test.", || f64::NEG_INFINITY);
        m.register_gauge("nan", "Test.", || f64::NAN);
        let text = m.render();
        assert!(text.contains("gatewayd_up_inf +Inf\n"), "{text}");
        assert!(text.contains("gatewayd_down_inf -Inf\n"));
        assert!(text.contains("gatewayd_nan NaN\n"));
    }

    #[test]
    fn every_series_line_belongs_to_a_declared_family() {
        let m = Metrics::new("t");
        m.observe(&obs(Some("api"), 200));
        m.reload_result("ok", 1.0);
        let text = m.render();
        let declared: Vec<&str> = text
            .lines()
            .filter_map(|l| l.strip_prefix("# TYPE "))
            .map(|l| l.split(' ').next().unwrap())
            .collect();
        for line in text.lines().filter(|l| !l.starts_with('#')) {
            let name = line.split(['{', ' ']).next().unwrap();
            let family = ["_bucket", "_sum", "_count"]
                .iter()
                .find_map(|s| name.strip_suffix(s))
                .filter(|f| declared.contains(f))
                .unwrap_or(name);
            assert!(declared.contains(&family), "undeclared: {line}");
        }
    }

    #[test]
    fn upstream_health_families_count_by_backend_and_reason_or_result() {
        let m = Metrics::new("t");
        m.upstream_ejection("api", "active");
        m.upstream_ejection("api", "passive");
        m.upstream_ejection("api", "passive");
        m.upstream_probe("api", "success", Some(Duration::from_millis(20)));
        m.upstream_probe("api", "failure", Some(Duration::from_secs(1)));
        m.upstream_probe("api", "skipped", None);
        let text = m.render();
        for line in [
            "# TYPE gatewayd_upstream_ejections_total counter",
            "gatewayd_upstream_ejections_total{backend=\"api\",reason=\"active\"} 1",
            "gatewayd_upstream_ejections_total{backend=\"api\",reason=\"passive\"} 2",
            "# TYPE gatewayd_upstream_probes_total counter",
            "gatewayd_upstream_probes_total{backend=\"api\",result=\"success\"} 1",
            "gatewayd_upstream_probes_total{backend=\"api\",result=\"failure\"} 1",
            "gatewayd_upstream_probes_total{backend=\"api\",result=\"skipped\"} 1",
            "# TYPE gatewayd_upstream_probe_duration_seconds histogram",
            "gatewayd_upstream_probe_duration_seconds_bucket{backend=\"api\",le=\"0.025\"} 1",
            "gatewayd_upstream_probe_duration_seconds_bucket{backend=\"api\",le=\"1\"} 2",
            "gatewayd_upstream_probe_duration_seconds_count{backend=\"api\"} 2",
        ] {
            assert!(
                text.contains(&format!("{line}\n")),
                "missing {line}\n{text}"
            );
        }
    }

    #[test]
    fn health_series_are_pruned_with_their_backend() {
        let m = Metrics::new("t");
        for backend in ["keep", "gone"] {
            m.upstream_ejection(backend, "active");
            m.upstream_probe(backend, "success", Some(Duration::from_millis(5)));
        }
        assert_eq!(m.series(), 6);
        m.retain_backends(&|b| b == "keep");
        assert_eq!(m.series(), 3);
        let text = m.render();
        assert!(text.contains("backend=\"keep\""));
        assert!(!text.contains("backend=\"gone\""));
    }

    fn ids(ids: &[&str]) -> Vec<String> {
        ids.iter().map(|id| id.to_string()).collect()
    }

    /// A probe that ends just as the janitor
    /// drops the last generation holding its backend must not recreate the
    /// series the prune just removed.
    #[test]
    fn health_samples_of_a_backend_outside_the_retained_set_are_ignored() {
        let m = Metrics::new("t");
        // Before any configuration is announced, everything is recorded.
        m.upstream_probe("early", "success", None);
        m.backends_published(ids(&["keep", "gone"]));
        // A reload removes `gone`; a retained generation still probes it.
        m.backends_published(ids(&["keep"]));
        m.upstream_probe("gone", "failure", Some(Duration::from_millis(5)));
        assert!(m.render().contains("backend=\"gone\""));
        // Its last generation is dropped and its series pruned.
        m.retain_backends(&|b| b == "keep");
        assert_eq!(m.series(), 0);
        // A late sample of the dropped backend recreates nothing.
        m.upstream_probe("gone", "success", Some(Duration::from_millis(5)));
        m.upstream_ejection("gone", "active");
        m.upstream_probe("early", "success", None);
        m.upstream_probe("keep", "success", Some(Duration::from_millis(5)));
        m.upstream_ejection("keep", "passive");
        assert_eq!(m.series(), 3);
        let text = m.render();
        assert!(text.contains("backend=\"keep\""));
        assert!(!text.contains("backend=\"gone\""));
        assert!(!text.contains("backend=\"early\""));
        // Published again: recorded again.
        m.backends_published(ids(&["keep", "gone"]));
        m.upstream_probe("gone", "success", None);
        assert!(m.render().contains("backend=\"gone\""));
    }

    /// The janitor reads the live ids before it prunes. A reload that
    /// publishes a new backend in between must not lose that backend.
    #[test]
    fn a_prune_computed_before_a_publish_keeps_the_new_backends() {
        let m = Metrics::new("t");
        m.backends_published(ids(&["a"]));
        // The janitor read {a}; then a reload published `b`.
        m.backends_published(ids(&["a", "b"]));
        m.retain_backends(&|x| x == "a");
        m.upstream_probe("b", "success", None);
        assert!(m.render().contains("backend=\"b\""));
    }

    #[test]
    fn health_series_share_the_cap_and_overflow_to_other() {
        let m = Metrics::new("t");
        for i in 0..2 * MAX_SERIES {
            m.upstream_probe(
                leak(format!("b{i}")),
                "failure",
                Some(Duration::from_millis(1)),
            );
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        assert!(
            m.render()
                .contains("gatewayd_upstream_probes_total{backend=\"_other\",result=\"failure\"}")
        );
    }

    #[test]
    fn the_endpoint_gauge_has_two_labels_and_folds_past_the_series_cap() {
        let m = Metrics::new("t");
        for i in 0..5 {
            m.observe(&obs(Some(leak(format!("r{i}"))), 200));
        }
        assert_eq!(m.series(), 10);
        assert!(m.register_pair_gauge(
            "upstream_endpoint_healthy",
            "Test.",
            ("backend", "endpoint"),
            || {
                (0..2000)
                    .map(|i| {
                        (
                            (format!("b{:04}", i / 2), format!("10.0.0.{}:{i}", i % 2)),
                            1.0,
                        )
                    })
                    .collect()
            },
        ));
        let text = m.render();
        let rows: Vec<&str> = text
            .lines()
            .filter(|l| l.starts_with("gatewayd_upstream_endpoint_healthy{"))
            .collect();
        // 1024 - 10 stored series - 1 = 1013 rows keep their labels; the
        // other 987 fold into one series holding their sum.
        assert_eq!(rows.len(), MAX_SERIES - 10);
        assert_eq!(
            rows[0],
            "gatewayd_upstream_endpoint_healthy{backend=\"b0000\",endpoint=\"10.0.0.0:0\"} 1"
        );
        assert_eq!(
            *rows.last().unwrap(),
            "gatewayd_upstream_endpoint_healthy{backend=\"_other\",endpoint=\"_other\"} 987"
        );
    }

    #[test]
    fn a_few_endpoints_are_not_folded() {
        let m = Metrics::new("t");
        m.register_pair_gauge(
            "upstream_endpoint_healthy",
            "Test.",
            ("backend", "endpoint"),
            || {
                vec![
                    (("api".into(), "10.0.0.1:80".into()), 1.0),
                    (("api".into(), "10.0.0.2:80".into()), 0.0),
                ]
            },
        );
        let text = m.render();
        assert!(text.contains("# TYPE gatewayd_upstream_endpoint_healthy gauge\n"));
        assert!(text.contains(
            "gatewayd_upstream_endpoint_healthy{backend=\"api\",endpoint=\"10.0.0.1:80\"} 1\n"
        ));
        assert!(text.contains(
            "gatewayd_upstream_endpoint_healthy{backend=\"api\",endpoint=\"10.0.0.2:80\"} 0\n"
        ));
        assert!(!text.contains("_other"));
    }

    #[test]
    fn pair_gauges_share_the_name_space() {
        let m = Metrics::new("t");
        assert!(m.register_gauge("in_flight", "x", || 1.0));
        assert!(!m.register_pair_gauge("in_flight", "x", ("a", "b"), Vec::new));
        assert!(!m.register_pair_gauge("upstream_probes_total", "x", ("a", "b"), Vec::new));
        assert!(m.register_pair_gauge("upstream_endpoint_healthy", "x", ("a", "b"), Vec::new));
        assert!(!m.register_gauge("upstream_endpoint_healthy", "x", || 1.0));
    }

    /// Two endpoints of one backend may share an address, and a scrape with
    /// the same label set twice is rejected by Prometheus: a repeated pair is
    /// rendered once, holding the sum of its rows (the number of usable
    /// endpoints among them, plan decision 15), like the `_other` fold.
    #[test]
    fn a_repeated_label_pair_is_rendered_once_with_the_sum_of_its_rows() {
        let m = Metrics::new("t");
        m.register_pair_gauge("endpoint_up", "Test.", ("backend", "endpoint"), || {
            vec![
                (("api".into(), "10.0.0.1:80".into()), 0.0),
                (("api".into(), "10.0.0.2:80".into()), 1.0),
                (("api".into(), "10.0.0.1:80".into()), 1.0),
                (("api".into(), "10.0.0.1:80".into()), 0.0),
                (("api".into(), "10.0.0.1:80".into()), 1.0),
            ]
        });
        let text = m.render();
        let rows: Vec<&str> = text
            .lines()
            .filter(|l| l.starts_with("gatewayd_endpoint_up{"))
            .collect();
        assert_eq!(
            rows,
            [
                "gatewayd_endpoint_up{backend=\"api\",endpoint=\"10.0.0.1:80\"} 2",
                "gatewayd_endpoint_up{backend=\"api\",endpoint=\"10.0.0.2:80\"} 1",
            ]
        );
    }

    /// A row that is literally `{_other,_other}` must not collide with the
    /// fold's own series.
    #[test]
    fn the_fold_never_repeats_a_label_pair() {
        for rows_before in [0, MAX_SERIES] {
            let m = Metrics::new("t");
            for i in 0..rows_before {
                m.upstream_probe(leak(format!("b{i}")), "failure", None);
            }
            m.register_pair_gauge("endpoint_up", "Test.", ("backend", "endpoint"), || {
                let mut rows: Vec<((String, String), f64)> =
                    vec![(("_other".into(), "_other".into()), 1.0)];
                rows.extend((0..2000).map(|i| ((format!("b{i}"), "e".to_string()), 1.0)));
                rows
            });
            let text = m.render();
            let mut seen = std::collections::HashSet::new();
            for line in text.lines().filter(|l| !l.starts_with('#')) {
                let series = line.rsplit_once(' ').unwrap().0;
                assert!(seen.insert(series.to_string()), "repeated: {line}");
            }
        }
    }

    /// A one-label gauge read at scrape time (the cache's bytes per route)
    /// has as many rows as the reader returns; past the budget the rest fold
    /// into one `_other` row, so the scrape stays within `MAX_SERIES` and
    /// nothing is lost from the total.
    #[test]
    fn a_labelled_family_past_the_budget_folds_into_other() {
        for rows_before in [0, MAX_SERIES / 2] {
            let m = Metrics::new("t");
            for i in 0..rows_before {
                m.upstream_probe(leak(format!("b{i}")), "failure", None);
            }
            let base = m.series();
            m.register_labelled_gauge("route_bytes", "Test.", "route", || {
                (0..2 * MAX_SERIES)
                    .map(|i| (format!("r{i}"), 2.0))
                    .collect()
            });
            let text = m.render();
            let rows: Vec<&str> = text
                .lines()
                .filter(|l| l.starts_with("gatewayd_route_bytes{"))
                .collect();
            assert!(base + rows.len() <= MAX_SERIES, "{base} + {}", rows.len());
            let total: f64 = rows
                .iter()
                .map(|l| l.rsplit_once(' ').unwrap().1.parse::<f64>().unwrap())
                .sum();
            assert_eq!(total, 4.0 * MAX_SERIES as f64);
            assert_eq!(
                rows.iter()
                    .filter(|l| l.contains("route=\"_other\""))
                    .count(),
                1
            );
            let mut seen = std::collections::HashSet::new();
            assert!(
                rows.iter()
                    .all(|l| seen.insert(l.rsplit_once(' ').unwrap().0))
            );
        }
    }

    #[test]
    fn python_plugin_outcomes_have_their_own_families() {
        let m = Metrics::new("t");
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: Duration::from_millis(2),
        }];
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Bypassed {
                code: "plugin_timeout",
            }),
            python_calls: &calls,
            ..obs(Some("api"), 200)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Rejected),
            ..obs(Some("api"), 403)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Failed {
                code: "plugin_timeout",
            }),
            ..obs(Some("api"), 503)
        });
        let text = m.render();
        for line in [
            "gatewayd_plugin_bypassed_total{route=\"api\",code=\"plugin_timeout\"} 1",
            "gatewayd_plugin_rejections_total{route=\"api\"} 1",
            "gatewayd_plugin_failures_total{route=\"api\",code=\"plugin_timeout\"} 1",
            "gatewayd_plugin_call_seconds_bucket{plugin=\"tier-enrich\",le=\"0.001\"} 0",
            "gatewayd_plugin_call_seconds_bucket{plugin=\"tier-enrich\",le=\"0.0025\"} 1",
            "gatewayd_plugin_call_seconds_count{plugin=\"tier-enrich\"} 1",
            "# HELP gatewayd_plugin_failures_total Lua and Python plugin failures by route and code.",
        ] {
            assert!(text.contains(line), "missing: {line}\n{text}");
        }
    }

    #[test]
    fn pruning_routes_drops_the_route_keyed_python_series_only() {
        let m = Metrics::new("t");
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: Duration::from_millis(2),
        }];
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Bypassed {
                code: "plugin_timeout",
            }),
            python_calls: &calls,
            ..obs(Some("gone"), 200)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Rejected),
            ..obs(Some("gone"), 403)
        });
        m.retain_routes(&|_| false);
        let text = m.render();
        assert!(!text.contains("plugin_bypassed_total{route=\"gone\""));
        assert!(!text.contains("plugin_rejections_total{route=\"gone\""));
        // The plugin-id series is bounded by the series cap and kept (O8).
        assert!(text.contains("gatewayd_plugin_call_seconds_count{plugin=\"tier-enrich\"} 1"));
    }

    #[test]
    fn the_python_families_count_toward_the_series_cap_and_the_prune_frees_them() {
        let m = Metrics::new("t");
        let before = m.series();
        let calls = [PythonCall {
            plugin_id: "p".into(),
            duration: Duration::from_millis(1),
        }];
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Bypassed {
                code: "plugin_timeout",
            }),
            python_calls: &calls,
            ..obs(Some("r"), 200)
        });
        // requests + request_duration + bypassed + call histogram
        assert_eq!(m.series() - before, 4);
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Rejected),
            ..obs(Some("r"), 403)
        });
        // requests (403) + rejections
        assert_eq!(m.series() - before, 6);
        m.retain_routes(&|_| false);
        // Only the plugin-id histogram stays.
        assert_eq!(m.series() - before, 1);
    }

    #[test]
    fn many_plugin_ids_stay_under_the_series_cap() {
        let m = Metrics::new("t");
        for i in 0..2 * MAX_SERIES {
            let calls = [PythonCall {
                plugin_id: format!("p{i}"),
                duration: Duration::from_millis(1),
            }];
            m.observe(&Observation {
                python_calls: &calls,
                ..obs(Some("api"), 200)
            });
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        let text = m.render();
        assert!(text.contains("gatewayd_plugin_call_seconds_count{plugin=\"_other\"}"));
        assert!(!text.contains("plugin=\"p2047\""));
    }

    #[test]
    fn the_python_family_names_are_reserved_against_scrape_time_sources() {
        let sources = Sources::default();
        for name in [
            "plugin_bypassed_total",
            "plugin_rejections_total",
            "plugin_call_seconds",
        ] {
            assert!(sources.taken(name), "{name}");
        }
        // The list has no pinned size: every name is unique and the E2b1 counter is reserved against
        // scrape-time sources.
        let mut names = BUILT_IN.to_vec();
        names.sort_unstable();
        names.dedup();
        assert_eq!(names.len(), BUILT_IN.len(), "a family is listed twice");
        assert!(sources.taken("identity_headers_dropped_total"));
    }

    #[test]
    fn the_call_histogram_has_exactly_the_eleven_edges_and_the_new_families_have_help_and_type() {
        let m = Metrics::new("t");
        let calls = [PythonCall {
            plugin_id: "tier-enrich".into(),
            duration: Duration::from_millis(2),
        }];
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Bypassed {
                code: "plugin_timeout",
            }),
            python_calls: &calls,
            ..obs(Some("api"), 200)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Rejected),
            ..obs(Some("api"), 403)
        });
        m.observe(&Observation {
            plugin: Some(PluginOutcome::Overloaded),
            ..obs(Some("api"), 503)
        });
        let text = m.render();
        let edges: Vec<&str> = text
            .lines()
            .filter_map(|l| {
                l.strip_prefix("gatewayd_plugin_call_seconds_bucket{plugin=\"tier-enrich\",le=\"")
            })
            .filter_map(|rest| rest.split('"').next())
            .collect();
        assert_eq!(
            edges,
            [
                "0.0005", "0.001", "0.0025", "0.005", "0.01", "0.025", "0.05", "0.1", "0.25",
                "0.5", "1", "+Inf"
            ]
        );
        for line in [
            "# HELP gatewayd_plugin_failures_total Lua and Python plugin failures by route and code.",
            "# TYPE gatewayd_plugin_failures_total counter",
            "# HELP gatewayd_plugin_bypassed_total Fail-open Python plugin bindings that let the request continue without the plugin, by route and code.",
            "# TYPE gatewayd_plugin_bypassed_total counter",
            "# HELP gatewayd_plugin_rejections_total Valid Python plugin rejects by route.",
            "# TYPE gatewayd_plugin_rejections_total counter",
            "# HELP gatewayd_plugin_call_seconds Python plugin call time from admission to the validated answer, queue wait included, by plugin.",
            "# TYPE gatewayd_plugin_call_seconds histogram",
        ] {
            assert!(text.lines().any(|l| l == line), "missing: {line}\n{text}");
        }
    }

    #[test]
    fn bypassed_and_rejected_routes_overflow_to_other_under_the_cap() {
        let m = Metrics::new("t");
        for i in 0..2 * MAX_SERIES {
            let route = leak(format!("r{i}"));
            m.observe(&Observation {
                plugin: Some(PluginOutcome::Bypassed {
                    code: "plugin_timeout",
                }),
                ..obs(Some(route), 200)
            });
            m.observe(&Observation {
                plugin: Some(PluginOutcome::Rejected),
                ..obs(Some(route), 403)
            });
        }
        assert!(m.series() <= MAX_SERIES, "{}", m.series());
        let text = m.render();
        assert!(
            text.contains(
                "gatewayd_plugin_bypassed_total{route=\"_other\",code=\"plugin_timeout\"}"
            ),
            "{text}"
        );
        assert!(text.contains("gatewayd_plugin_rejections_total{route=\"_other\"}"));
        assert!(!text.contains("plugin_bypassed_total{route=\"r2047\""));
        assert!(!text.contains("plugin_rejections_total{route=\"r2047\""));
    }
}
