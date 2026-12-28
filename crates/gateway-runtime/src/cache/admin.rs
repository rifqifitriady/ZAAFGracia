//! What the janitor, the status endpoint, the flush endpoint and the metrics
//! need from the cache (design sections 7.9, 10 and 12).

use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering};

use gateway_telemetry::Metrics;
use serde_json::{Value, json};

use super::route::{CacheRuntime, runtime};
use super::store::{Counters, ResponseCacheStore};
use crate::snapshot::{Snapshot, SnapshotStore};

/// One janitor tick: sweeps what became unreachable, then evicts while a
/// lowered limit is still exceeded. Each pass is bounded, so the tick ends
/// quickly even for a large store.
pub fn cache_maintenance() {
    if let Some(runtime) = runtime() {
        maintain(runtime.store);
    }
}

fn maintain(store: &ResponseCacheStore) {
    if store.sweep_pending() {
        store.sweep_begin();
    }
    while store.sweep_step() > 0 {}
    while store.over_limits() && store.shrink_step() > 0 {}
}

/// The `cache` object of `/v1/status`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CacheStatus {
    pub entries: u64,
    pub bytes: u64,
    pub max_total_bytes: u64,
    pub max_entries: u64,
    pub fill_bytes: u64,
    /// Fills in progress: a request counts from the moment the storage starts
    /// its fill, not for a hit or for a request the predictor sent upstream.
    pub fills_in_flight: u64,
    pub routes: Vec<RouteStatus>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RouteStatus {
    pub route_id: String,
    pub policy_id: String,
    pub entries: u64,
    pub bytes: u64,
}

impl CacheStatus {
    pub fn to_json(&self) -> Value {
        json!({
            "entries": self.entries,
            "bytes": self.bytes,
            "max_total_bytes": self.max_total_bytes,
            "max_entries": self.max_entries,
            "fill_bytes": self.fill_bytes,
            "fills_in_flight": self.fills_in_flight,
            "routes": self.routes.iter().map(|r| json!({
                "route_id": r.route_id,
                "policy_id": r.policy_id,
                "entries": r.entries,
                "bytes": r.bytes,
            })).collect::<Vec<_>>(),
        })
    }
}

/// The routes of `snapshot` that cache, with what the store holds for each.
fn route_status(snapshot: &Snapshot) -> Vec<RouteStatus> {
    snapshot
        .config()
        .routes
        .iter()
        .enumerate()
        .filter_map(|(index, route)| {
            let cache = snapshot.cache(index)?;
            Some(RouteStatus {
                route_id: route.id.clone(),
                policy_id: cache.policy.policy_id.clone(),
                entries: cache.handle.state.entries(),
                bytes: cache.handle.state.bytes(),
            })
        })
        .collect()
}

/// `None` when no route of `snapshot` caches.
pub fn cache_status(snapshot: &Snapshot) -> Option<CacheStatus> {
    let routes = route_status(snapshot);
    if routes.is_empty() {
        return None;
    }
    let store = runtime()?.store;
    let limits = store.limits();
    Some(CacheStatus {
        entries: store.entries(),
        bytes: store.bytes(),
        max_total_bytes: limits.max_total_bytes,
        max_entries: limits.max_entries,
        fill_bytes: store.fill_bytes(),
        fills_in_flight: store.fills_in_flight(),
        routes,
    })
}

/// What a flush did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FlushOutcome {
    /// `route_id` names no route that caches in the active generation.
    UnknownRoute,
    /// Nothing caches, so there was nothing to flush.
    NoCache,
    Flushed {
        entries: u64,
        bytes: u64,
    },
}

/// Makes every entry of `route_id`, or of the whole store, unreachable at once.
pub fn flush_cache(snapshot: &Snapshot, route_id: Option<&str>) -> FlushOutcome {
    let caches = (0..snapshot.config().routes.len()).any(|index| snapshot.cache(index).is_some());
    let (Some(runtime), true) = (runtime(), caches) else {
        // Whatever an earlier generation cached was flushed when the last
        // route that used the store went away.
        return match route_id {
            Some(_) => FlushOutcome::UnknownRoute,
            None => FlushOutcome::NoCache,
        };
    };
    let flushed = match route_id {
        None => runtime.store.flush_all(),
        Some(id) => {
            let found = snapshot
                .config()
                .routes
                .iter()
                .position(|r| r.id == id)
                .and_then(|index| snapshot.cache(index));
            match found {
                Some(cache) => runtime.store.flush_route(&cache.handle.state),
                None => return FlushOutcome::UnknownRoute,
            }
        }
    };
    FlushOutcome::Flushed {
        entries: flushed.entries,
        bytes: flushed.bytes,
    }
}

/// Registers the cache gauges and counters. Values are read at scrape time,
/// so a reload that publishes a new snapshot is followed without registering
/// again, and a gateway that never caches exposes zeros.
pub fn register_cache_metrics(metrics: &Metrics, store: &Arc<SnapshotStore>) {
    register_with(metrics, store, runtime);
}

fn register_with(
    metrics: &Metrics,
    snapshots: &Arc<SnapshotStore>,
    runtime: fn() -> Option<&'static CacheRuntime>,
) {
    fn read(
        runtime: fn() -> Option<&'static CacheRuntime>,
        f: impl Fn(&ResponseCacheStore) -> u64,
    ) -> f64 {
        runtime().map_or(0.0, |r| f(r.store) as f64)
    }
    metrics.register_gauge(
        "cache_entries",
        "Entries in the response cache.",
        move || read(runtime, |s| s.entries()),
    );
    metrics.register_gauge(
        "cache_bytes",
        "Bytes the response cache holds, counted with the per-entry overhead.",
        move || read(runtime, |s| s.bytes()),
    );
    metrics.register_gauge(
        "cache_limit_bytes",
        "The configured limit of cache_bytes.",
        move || read(runtime, |s| s.limits().max_total_bytes),
    );
    metrics.register_gauge(
        "cache_limit_entries",
        "The configured limit of cache_entries.",
        move || read(runtime, |s| s.limits().max_entries),
    );
    metrics.register_gauge(
        "cache_fill_bytes",
        "Bytes held by fills in progress.",
        move || read(runtime, |s| s.fill_bytes()),
    );
    metrics.register_gauge("cache_fills_in_flight", "Fills in progress.", move || {
        read(runtime, |s| s.fills_in_flight())
    });
    let routes = Arc::clone(snapshots);
    metrics.register_labelled_gauge(
        "cache_route_bytes",
        "Bytes the cache holds for each route that caches, in the active generation.",
        "route",
        move || {
            route_status(&routes.load())
                .into_iter()
                .map(|r| (r.route_id, r.bytes as f64))
                .collect()
        },
    );
    metrics.register_labelled_counter(
        "cache_evictions_total",
        "Entries removed from the cache, by reason.",
        "reason",
        move || {
            // Zeros without a runtime, like the gauges above.
            let count = |f: fn(&Counters) -> &AtomicU64| {
                runtime().map_or(0.0, |r| f(&r.store.counters).load(Ordering::Relaxed) as f64)
            };
            vec![
                ("capacity".to_string(), count(|c| &c.evicted_capacity)),
                ("route_share".to_string(), count(|c| &c.evicted_share)),
                ("sweep".to_string(), count(|c| &c.evicted_swept)),
            ]
        },
    );
    metrics.register_counter(
        "cache_verifier_mismatch_total",
        "Lookups that found an entry whose key frame differed (a hash collision).",
        move || {
            read(runtime, |s| {
                s.counters.verifier_mismatch.load(Ordering::Relaxed)
            })
        },
    );
}

/// What `gatewayd explain` says about the cache for one request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CacheExplain {
    pub policy_id: String,
    /// `None` when the cache would look the request up.
    pub bypass: Option<&'static str>,
    pub default_ttl_seconds: Option<u64>,
    pub max_ttl_seconds: u64,
    pub max_body_bytes: u64,
    pub vary: Vec<String>,
    pub revision: u64,
}

impl CacheExplain {
    pub fn to_json(&self) -> Value {
        json!({
            "policy_id": self.policy_id,
            "lookup": self.bypass.is_none(),
            "bypass_reason": self.bypass,
            "default_ttl_seconds": self.default_ttl_seconds,
            "max_ttl_seconds": self.max_ttl_seconds,
            "max_body_bytes": self.max_body_bytes,
            "vary": self.vary,
            "revision": self.revision,
        })
    }
}

/// The eligibility decision of the request path, for headers as the client
/// sent them. `effective_target` and `effective_host` come from the route's
/// rewrite when it has one. `None` when the route binds no cache policy.
pub fn explain_cache(
    route: &gateway_config::CompiledRoute,
    method: &str,
    headers: &[(String, String)],
    effective_target: &str,
    effective_host: Option<&str>,
) -> Option<CacheExplain> {
    let policy = route.cache.as_ref()?;
    let lowered: Vec<(String, String)> = headers
        .iter()
        .map(|(n, v)| (n.to_ascii_lowercase(), v.clone()))
        .collect();
    // The request path never caches a partitioned policy; say the same.
    let decision = if policy.partition != gateway_config::CachePartition::None {
        Err(super::Bypass::PartitionUnavailable)
    } else {
        super::eligibility::decide(
            policy,
            &super::eligibility::Request {
                method,
                stream: false,
                headers: &lowered,
                modifier: route
                    .filters
                    .as_ref()
                    .and_then(|f| f.request_headers.as_ref()),
                rewritten_host: effective_host,
                authority: None,
                target: effective_target,
            },
        )
        .map(|_| ())
    };
    Some(CacheExplain {
        policy_id: policy.policy_id.clone(),
        bypass: decision.err().map(|b| b.as_str()),
        default_ttl_seconds: policy.default_ttl_seconds,
        max_ttl_seconds: policy.max_ttl_seconds,
        max_body_bytes: policy.max_body_bytes,
        vary: policy.vary.clone(),
        revision: policy.revision,
    })
}

/// Shared by the tests of this module and of the janitor.
#[cfg(test)]
pub(crate) mod fixtures {
    use std::sync::Arc;
    use std::time::{Duration, SystemTime};

    use bytes::Bytes;
    use gateway_config::{CompileContext, CompiledConfig, compile_config, parse_config};
    use pingora::cache::storage::Storage as _;
    use pingora::cache::trace::Span;
    use pingora::cache::{CacheKey, CacheMeta};
    use pingora::http::ResponseHeader;
    use serde_json::Value;

    use super::super::key::{KeyParts, frame};
    use super::super::store::{FillAccount, FillFacts, ResponseCacheStore, RouteState};

    /// The tests that fill and flush the process-wide store take this, so
    /// one does not sweep what the other is watching.
    pub(crate) static SHARED_STORE: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

    pub(crate) fn config(edit: impl FnOnce(&mut Value)) -> CompiledConfig {
        let mut doc: Value = serde_json::from_str(include_str!(
            "../../../../examples/standalone/gateway-cache.json"
        ))
        .unwrap();
        edit(&mut doc);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn meta() -> CacheMeta {
        let now = SystemTime::now();
        let mut head = ResponseHeader::build(200, None).unwrap();
        head.append_header("content-type", "text/plain").unwrap();
        CacheMeta::new(now + Duration::from_secs(60), now, 0, 0, head)
    }

    /// One whole fill, as the request path does it.
    pub(crate) async fn fill(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
    ) {
        let body = b"hello";
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(body.len() as u64));
        account.charge(body.len()).unwrap();
        let mut key = CacheKey::new(
            frame(&KeyParts {
                fingerprint: route.fingerprint,
                route_epoch: route.epoch(),
                store_epoch: store.store_epoch(),
                host: "h",
                target,
                accept_encoding: 0,
                vary: &[],
                partition: &[0],
            })
            .unwrap(),
            "",
        );
        key.extensions.insert(FillFacts {
            route: Arc::clone(route),
            route_epoch: route.epoch(),
            store_epoch: store.store_epoch(),
            account,
        });
        let span = Span::inactive().handle();
        let mut miss = store.get_miss_handler(&key, &meta(), &span).await.unwrap();
        miss.write_body(Bytes::from_static(body), true)
            .await
            .unwrap();
        miss.finish().await.unwrap();
    }

    pub(crate) async fn fill_many(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        count: usize,
    ) {
        for i in 0..count {
            fill(store, route, &format!("/{i}")).await;
        }
    }
}

#[cfg(test)]
mod tests {
    use std::sync::OnceLock;

    use super::super::store::Limits;
    use super::fixtures::{SHARED_STORE, config, fill_many};
    use super::*;

    fn private_runtime(max_entries: u64) -> &'static CacheRuntime {
        let mut config = config(|_| {});
        let mut store = config.cache_store.take().unwrap();
        store.max_entries = max_entries;
        CacheRuntime::leaked(&store)
    }

    fn swept(store: &ResponseCacheStore) -> u64 {
        store.counters.evicted_swept.load(Ordering::Relaxed)
    }

    #[tokio::test]
    async fn a_tick_sweeps_a_flushed_and_a_retired_route() {
        let store = private_runtime(100).store;
        let kept = store.new_route([1; 16], None);
        let flushed = store.new_route([2; 16], None);
        fill_many(store, &kept, 3).await;
        fill_many(store, &flushed, 4).await;
        assert_eq!(store.entries(), 7);

        store.flush_route(&flushed);
        // Unreachable at once, but still counted until the janitor runs.
        assert_eq!(store.entries(), 7);
        maintain(store);
        assert_eq!((store.entries(), swept(store)), (3, 4));
        assert_eq!(flushed.entries(), 0);
        assert_eq!(kept.entries(), 3);

        kept.retire();
        store.request_sweep();
        maintain(store);
        assert_eq!((store.entries(), store.bytes(), swept(store)), (0, 0, 7));
        assert!(!store.sweep_pending());
    }

    #[tokio::test]
    async fn a_tick_evicts_until_a_lowered_limit_holds() {
        let runtime = private_runtime(100);
        let store = runtime.store;
        let route = store.new_route([3; 16], None);
        fill_many(store, &route, 6).await;
        let mut limits = store.limits();
        limits.max_entries = 2;
        store.set_limits(limits);
        assert!(store.over_limits());
        maintain(store);
        assert!(!store.over_limits());
        assert_eq!(store.entries(), 2);
        // The surplus after a lowered limit is the janitor's work: `sweep`.
        assert_eq!(swept(store), 4);
        assert_eq!(store.counters.evicted_capacity.load(Ordering::Relaxed), 0);

        let mut limits: Limits = store.limits();
        limits.max_total_bytes = 1;
        store.set_limits(limits);
        maintain(store);
        assert_eq!((store.entries(), store.bytes()), (0, 0));
    }

    #[tokio::test]
    async fn a_tick_on_an_idle_store_changes_nothing() {
        let store = private_runtime(100).store;
        let route = store.new_route([4; 16], None);
        fill_many(store, &route, 3).await;
        maintain(store);
        assert_eq!((store.entries(), swept(store)), (3, 0));
    }

    fn the_runtime() -> Option<&'static CacheRuntime> {
        static RUNTIME: OnceLock<&'static CacheRuntime> = OnceLock::new();
        Some(*RUNTIME.get_or_init(|| private_runtime(10)))
    }

    fn sample(text: &str, name: &str) -> f64 {
        text.lines()
            .find_map(|line| line.strip_prefix(&format!("gatewayd_{name} ")))
            .unwrap_or_else(|| panic!("{name} in {text}"))
            .parse()
            .unwrap()
    }

    #[tokio::test]
    async fn the_gauges_and_counters_read_the_store_at_scrape_time() {
        let store = the_runtime().unwrap().store;
        let metrics = Metrics::new("test");
        let snapshots = Arc::new(SnapshotStore::new(
            Snapshot::prepare(config(|_| {}), 1).unwrap(),
        ));
        register_with(&metrics, &snapshots, the_runtime);
        let text = metrics.render();
        assert_eq!(sample(&text, "cache_entries"), 0.0);
        assert_eq!(sample(&text, "cache_limit_entries"), 10.0);

        let route = store.new_route([5; 16], None);
        fill_many(store, &route, 3).await;
        let text = metrics.render();
        assert_eq!(sample(&text, "cache_entries"), 3.0);
        assert_eq!(sample(&text, "cache_bytes"), store.bytes() as f64);
        assert!(sample(&text, "cache_bytes") > 0.0);
        assert_eq!(
            sample(&text, "cache_limit_bytes"),
            store.limits().max_total_bytes as f64
        );
        assert_eq!(sample(&text, "cache_fill_bytes"), 0.0);

        store.flush_route(&route);
        maintain(store);
        let text = metrics.render();
        assert_eq!(sample(&text, "cache_entries"), 0.0);
        assert!(text.contains("gatewayd_cache_evictions_total{reason=\"sweep\"} 3\n"));
        assert!(text.contains("gatewayd_cache_evictions_total{reason=\"capacity\"} 0\n"));
        assert!(text.contains("gatewayd_cache_evictions_total{reason=\"route_share\"} 0\n"));
        assert_eq!(sample(&text, "cache_verifier_mismatch_total"), 0.0);
    }

    #[tokio::test]
    async fn a_gateway_without_a_cache_exposes_zeros() {
        fn none() -> Option<&'static CacheRuntime> {
            None
        }
        let metrics = Metrics::new("test");
        let snapshots = Arc::new(SnapshotStore::new(
            Snapshot::prepare(config(|_| {}), 1).unwrap(),
        ));
        register_with(&metrics, &snapshots, none);
        let text = metrics.render();
        assert_eq!(sample(&text, "cache_entries"), 0.0);
        for reason in ["capacity", "route_share", "sweep"] {
            assert!(
                text.contains(&format!(
                    "gatewayd_cache_evictions_total{{reason=\"{reason}\"}} 0\n"
                )),
                "{reason}\n{text}"
            );
        }
    }

    #[tokio::test]
    async fn status_and_flush_report_what_the_route_held() {
        let _shared = SHARED_STORE.lock().await;
        let snapshot = Snapshot::prepare(
            config(|doc| {
                doc["spec"]["routes"][0]["id"] = serde_json::json!("admin-route");
                let mut second = doc["spec"]["routes"][0].clone();
                second["id"] = serde_json::json!("admin-other");
                second["matches"][0]["path"]["value"] = serde_json::json!("/other");
                doc["spec"]["routes"].as_array_mut().unwrap().push(second);
                doc["spec"]["routes"][1]["policy_ids"] = serde_json::json!(["catalog-cache"]);
            }),
            1,
        )
        .unwrap();
        let store = runtime().expect("the snapshot created the runtime").store;
        let route = Arc::clone(&snapshot.cache(0).unwrap().handle.state);
        let other = Arc::clone(&snapshot.cache(1).unwrap().handle.state);
        fill_many(store, &route, 3).await;
        fill_many(store, &other, 2).await;

        let status = cache_status(&snapshot).unwrap();
        let find = |id: &str| status.routes.iter().find(|r| r.route_id == id).unwrap();
        let held = find("admin-route");
        assert_eq!(
            (held.entries, held.policy_id.as_str()),
            (3, "catalog-cache")
        );
        assert!(held.bytes > 0);
        assert_eq!(find("admin-other").entries, 2);
        assert!(status.entries >= 5 && status.bytes >= held.bytes + find("admin-other").bytes);
        let body = status.to_json();
        assert_eq!(body["routes"][0]["bytes"], held.bytes);

        // One route is flushed; the other keeps its entries.
        let held_bytes = held.bytes;
        assert_eq!(
            flush_cache(&snapshot, Some("admin-route")),
            FlushOutcome::Flushed {
                entries: 3,
                bytes: held_bytes
            }
        );
        // Unreachable at once; the totals fall when the janitor has run. The
        // process's own janitor may be part-way through a sweep, so wait for
        // the totals instead of reading them after one pass.
        settle(|| (route.entries(), route.bytes()) == (0, 0)).await;
        assert_eq!((route.entries(), route.bytes()), (0, 0));
        assert_eq!(other.entries(), 2);
        assert_eq!(
            flush_cache(&snapshot, Some("admin-route")),
            FlushOutcome::Flushed {
                entries: 0,
                bytes: 0
            }
        );

        // The whole store is flushed.
        assert!(matches!(
            flush_cache(&snapshot, None),
            FlushOutcome::Flushed { entries, .. } if entries >= 2
        ));
        settle(|| other.entries() == 0).await;
        assert_eq!(other.entries(), 0);
    }

    /// Runs the maintenance pass until `done`, for at most two seconds.
    async fn settle(done: impl Fn() -> bool) {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        loop {
            cache_maintenance();
            if done() || std::time::Instant::now() >= deadline {
                return;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
    }
}
