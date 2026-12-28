//! The process-wide cache runtime and the per-route state a snapshot holds
//! (design sections 4.1, 6.4 and 7.9).

use std::fmt;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use arc_swap::ArcSwap;
use gateway_config::{
    CompiledCache, CompiledCacheStore, CompiledConfig, CompiledRoute, ENTRY_OVERHEAD_BYTES,
};
use pingora::cache::key::hash_key;
use pingora::cache::lock::{CacheKeyLockImpl, CacheLock};
use pingora::cache::predictor::{CacheablePredictor, Predictor};

use super::NotStored;
use super::store::{Limits, ResponseCacheStore, RouteState};

/// Shards of the predictor; its total size is `min(max_entries, 65536)` slots.
const PREDICTOR_SHARDS: usize = 16;

/// Tag of the fingerprint layout; change it to make every older entry
/// unreachable.
const FINGERPRINT_TAG: &[u8] = b"zgf1";

struct LockCell {
    lock: &'static CacheKeyLockImpl,
    fill_timeout: Duration,
}

/// The store, the fill lock and the predictor. Created by the first published
/// generation that needs them and never freed: Pingora takes them as
/// `&'static`.
pub(crate) struct CacheRuntime {
    pub(crate) store: &'static ResponseCacheStore,
    lock: ArcSwap<LockCell>,
    pub(crate) predictor: &'static (dyn CacheablePredictor + Sync),
    /// Whether the last published generation had a route that uses the store;
    /// a store that goes from used to unused is flushed once.
    used: AtomicBool,
}

static RUNTIME: OnceLock<CacheRuntime> = OnceLock::new();

pub(crate) fn limits_of(config: &CompiledCacheStore) -> Limits {
    Limits {
        max_total_bytes: config.max_total_bytes,
        max_entries: config.max_entries,
        max_fill_bytes: config.max_fill_bytes,
        entry_overhead: ENTRY_OVERHEAD_BYTES,
    }
}

fn lock_cell(fill_timeout_ms: u64) -> Arc<LockCell> {
    let fill_timeout = Duration::from_millis(fill_timeout_ms);
    let lock: &'static CacheKeyLockImpl = Box::leak(CacheLock::new_boxed(fill_timeout));
    Arc::new(LockCell { lock, fill_timeout })
}

/// The runtime if a generation has created it.
pub(crate) fn runtime() -> Option<&'static CacheRuntime> {
    RUNTIME.get()
}

/// The runtime, created with `config` if this is the first call. An existing
/// runtime keeps its limits: they change when a generation is published
/// (`CacheRuntime::apply`), never while one is only being prepared.
pub(crate) fn runtime_for(config: &CompiledCacheStore) -> &'static CacheRuntime {
    RUNTIME.get_or_init(|| CacheRuntime::new(config))
}

impl CacheRuntime {
    fn new(config: &CompiledCacheStore) -> Self {
        let store: &'static ResponseCacheStore =
            Box::leak(Box::new(ResponseCacheStore::new(limits_of(config))));
        let slots = config.max_entries.min(65_536) as usize;
        let predictor: &'static (dyn CacheablePredictor + Sync) =
            Box::leak(Box::new(Predictor::<PREDICTOR_SHARDS>::new(
                (slots / PREDICTOR_SHARDS).max(1),
                Some(|reason: &'static str| !NotStored::stable_name(reason)),
            )));
        Self {
            store,
            lock: ArcSwap::new(lock_cell(config.fill_timeout_ms)),
            predictor,
            used: AtomicBool::new(false),
        }
    }

    /// A runtime of its own, so a test does not share the process-wide store
    /// with the tests that run beside it.
    #[cfg(test)]
    pub(crate) fn leaked(config: &CompiledCacheStore) -> &'static CacheRuntime {
        Box::leak(Box::new(Self::new(config)))
    }

    /// Makes `config` the live setting: limits at once, and a new lock object
    /// when the fill timeout changed (the old one stays reachable only by the
    /// requests that already hold it).
    pub(crate) fn apply(&self, config: &CompiledCacheStore) {
        self.store.set_limits(limits_of(config));
        if self.lock.load().fill_timeout != Duration::from_millis(config.fill_timeout_ms) {
            self.lock.store(lock_cell(config.fill_timeout_ms));
        }
    }

    /// The fill lock and its age timeout.
    pub(crate) fn lock(&self) -> (&'static CacheKeyLockImpl, Duration) {
        let cell = self.lock.load();
        (cell.lock, cell.fill_timeout)
    }
}

/// What a snapshot holds of one cached route. The handle is shared with the
/// next snapshot while the fingerprint is unchanged; when the last holder
/// goes (on the janitor, with its generation) the route's entries are swept.
pub(crate) struct RouteCache {
    pub(crate) policy: Arc<CompiledCache>,
    pub(crate) handle: Arc<RouteHandle>,
}

impl fmt::Debug for RouteCache {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RouteCache")
            .field("policy", &self.policy.policy_id)
            .finish_non_exhaustive()
    }
}

pub(crate) struct RouteHandle {
    pub(crate) state: Arc<RouteState>,
    runtime: &'static CacheRuntime,
}

impl Drop for RouteHandle {
    fn drop(&mut self) {
        self.state.retire();
        self.runtime.store.request_sweep();
    }
}

/// The cache state of every route of `config`, in route order. A route whose
/// fingerprint equals the one of the same route in `previous` keeps that
/// state, and with it its entries and its flush epoch.
pub(crate) fn prepare_routes(
    config: &CompiledConfig,
    previous: Option<&[Option<RouteCache>]>,
) -> Vec<Option<RouteCache>> {
    let Some(store_config) = config.cache_store.as_ref() else {
        return config.routes.iter().map(|_| None).collect();
    };
    prepare_routes_in(runtime_for(store_config), config, previous)
}

pub(crate) fn prepare_routes_in(
    runtime: &'static CacheRuntime,
    config: &CompiledConfig,
    previous: Option<&[Option<RouteCache>]>,
) -> Vec<Option<RouteCache>> {
    config
        .routes
        .iter()
        .map(|route| {
            let policy = route.cache.as_ref()?;
            let fingerprint = fingerprint(config, route, policy);
            // The fingerprint starts with the route id, so a route is found by
            // what it is, not by its position: a route inserted before it
            // leaves its entries alone.
            let kept = previous
                .into_iter()
                .flatten()
                .flatten()
                .find(|old| {
                    old.handle.state.fingerprint == fingerprint && !old.handle.state.is_retired()
                })
                .map(|old| Arc::clone(&old.handle));
            let handle = kept.unwrap_or_else(|| {
                Arc::new(RouteHandle {
                    state: runtime.store.new_route(fingerprint, policy.max_bytes),
                    runtime,
                })
            });
            Some(RouteCache {
                policy: Arc::clone(policy),
                handle,
            })
        })
        .collect()
}

/// Applies the settings of a generation that is being published: the store's
/// limits, each route's share, and the flush of a store that no route uses
/// any more.
pub(crate) fn publish(config: &CompiledConfig, routes: &[Option<RouteCache>]) {
    publish_in(runtime(), config, routes);
}

fn publish_in(
    runtime: Option<&'static CacheRuntime>,
    config: &CompiledConfig,
    routes: &[Option<RouteCache>],
) {
    let Some(runtime) = runtime else {
        return;
    };
    match config.cache_store.as_ref() {
        Some(store_config) if routes.iter().any(Option::is_some) => {
            runtime.apply(store_config);
            for cache in routes.iter().flatten() {
                cache.handle.state.set_max_bytes(cache.policy.max_bytes);
            }
            runtime.used.store(true, Ordering::Release);
        }
        _ => {
            // Removing the store or the last policy empties it, once; it
            // stays allocated and dormant.
            if runtime.used.swap(false, Ordering::AcqRel) {
                runtime.store.flush_all();
            }
        }
    }
}

fn put(out: &mut Vec<u8>, bytes: &[u8]) {
    out.extend_from_slice(&(bytes.len() as u32).to_be_bytes());
    out.extend_from_slice(bytes);
}

fn put_list(out: &mut Vec<u8>, items: &[String]) {
    out.extend_from_slice(&(items.len() as u32).to_be_bytes());
    for item in items {
        put(out, item.as_bytes());
    }
}

/// The route fingerprint (design section 6.4): what the route sends upstream,
/// how it stores, and whether it binds `cors`. It leaves out weights, health,
/// listeners, hostnames, other policies and the policy's `max_bytes`.
pub(crate) fn fingerprint(
    config: &CompiledConfig,
    route: &CompiledRoute,
    policy: &CompiledCache,
) -> [u8; 16] {
    let mut out = Vec::with_capacity(256);
    put(&mut out, FINGERPRINT_TAG);
    put(&mut out, route.id.as_bytes());
    for backend_ref in &route.backend_refs {
        let backend = &config.backends[backend_ref.backend_index];
        put(&mut out, backend.id.as_bytes());
        put(&mut out, format!("{:?}", backend.protocol).as_bytes());
        match &backend.tls {
            Some(tls) => {
                put(&mut out, b"tls");
                put(&mut out, tls.server_name.as_bytes());
                put(&mut out, tls.ca_file.as_deref().unwrap_or("").as_bytes());
            }
            None => put(&mut out, b"plain"),
        }
        let endpoints: Vec<String> = backend
            .endpoints
            .iter()
            .map(|e| e.address.clone())
            .collect();
        put_list(&mut out, &endpoints);
    }
    put(&mut out, format!("{:?}", route.filters).as_bytes());
    put(&mut out, &[u8::from(policy.route_binds_cors)]);
    put(
        &mut out,
        &policy.default_ttl_seconds.unwrap_or(u64::MAX).to_be_bytes(),
    );
    for number in [
        policy.max_ttl_seconds,
        policy.negative_max_seconds,
        policy.max_body_bytes,
        policy.max_head_bytes,
        policy.revision,
    ] {
        put(&mut out, &number.to_be_bytes());
    }
    put_list(&mut out, &policy.vary);
    put_list(&mut out, &policy.ignore_request_headers);
    put_list(&mut out, &policy.bypass_request_headers);
    put_list(&mut out, &policy.bypass_query_params);
    put(&mut out, format!("{:?}", policy.partition).as_bytes());
    hash_key(&out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{
        CachePartition, CompileContext, CompiledBackendTls, compile_config, parse_config,
    };
    use serde_json::{Value, json};

    fn base() -> Value {
        serde_json::from_str(include_str!(
            "../../../../examples/standalone/gateway-cache.json"
        ))
        .unwrap()
    }

    fn compile(doc: &Value) -> CompiledConfig {
        let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn print(doc: &Value) -> [u8; 16] {
        let config = compile(doc);
        let route = &config.routes[0];
        fingerprint(&config, route, route.cache.as_ref().unwrap())
    }

    fn edited(f: impl FnOnce(&mut Value)) -> [u8; 16] {
        let mut doc = base();
        f(&mut doc);
        print(&doc)
    }

    #[test]
    fn what_the_route_sends_or_stores_changes_the_fingerprint() {
        let original = print(&base());
        let changes: Vec<(&str, [u8; 16])> = vec![
            (
                "revision",
                edited(|d| d["spec"]["policies"][0]["revision"] = json!(1)),
            ),
            (
                "default ttl",
                edited(|d| d["spec"]["policies"][0]["ttl"]["default_seconds"] = json!(61)),
            ),
            (
                "max ttl",
                edited(|d| d["spec"]["policies"][0]["ttl"]["max_seconds"] = json!(301)),
            ),
            (
                "vary",
                edited(|d| d["spec"]["policies"][0]["vary"] = json!(["accept-language", "accept"])),
            ),
            (
                "max body",
                edited(|d| d["spec"]["policies"][0]["max_body_bytes"] = json!(2048)),
            ),
            (
                "ignored header",
                edited(|d| d["spec"]["policies"][0]["ignore_request_headers"] = json!(["x-trace"])),
            ),
            (
                "bypass query",
                edited(|d| d["spec"]["policies"][0]["bypass_query_params"] = json!(["session"])),
            ),
            (
                "endpoint",
                edited(|d| {
                    d["spec"]["backends"][0]["endpoints"][0]["address"] = json!("127.0.0.1:9001")
                }),
            ),
            (
                "backend protocol",
                edited(|d| d["spec"]["backends"][0]["protocol"] = json!("HTTP2")),
            ),
            (
                "filters",
                edited(|d| {
                    d["spec"]["routes"][0]["filters"] = json!([
                        {"type": "response_header_modifier", "set": [{"name": "x-a", "value": "1"}]}
                    ])
                }),
            ),
            (
                "route id",
                edited(|d| d["spec"]["routes"][0]["id"] = json!("renamed-route")),
            ),
        ];
        for (what, changed) in changes {
            assert_ne!(changed, original, "{what} must change the fingerprint");
        }
    }

    /// The fingerprint of the first route of `config` with its policy replaced
    /// by `change(policy)`.
    fn with_policy(config: &CompiledConfig, change: impl FnOnce(&mut CompiledCache)) -> [u8; 16] {
        let route = &config.routes[0];
        let mut policy = (**route.cache.as_ref().unwrap()).clone();
        change(&mut policy);
        fingerprint(config, route, &policy)
    }

    #[test]
    fn every_policy_field_but_the_share_changes_the_fingerprint() {
        let config = compile(&base());
        let original = with_policy(&config, |_| {});
        let changes: Vec<(&str, [u8; 16])> = vec![
            (
                "default ttl",
                with_policy(&config, |p| p.default_ttl_seconds = Some(1)),
            ),
            (
                "no default ttl",
                with_policy(&config, |p| p.default_ttl_seconds = None),
            ),
            ("max ttl", with_policy(&config, |p| p.max_ttl_seconds += 1)),
            (
                "negative ttl",
                with_policy(&config, |p| p.negative_max_seconds += 1),
            ),
            ("max body", with_policy(&config, |p| p.max_body_bytes += 1)),
            ("max head", with_policy(&config, |p| p.max_head_bytes += 1)),
            ("revision", with_policy(&config, |p| p.revision += 1)),
            (
                "vary",
                with_policy(&config, |p| p.vary.push("accept".into())),
            ),
            (
                "ignored header",
                with_policy(&config, |p| p.ignore_request_headers.push("x-a".into())),
            ),
            (
                "bypass header",
                with_policy(&config, |p| p.bypass_request_headers.push("x-a".into())),
            ),
            (
                "bypass query",
                with_policy(&config, |p| p.bypass_query_params.push("q".into())),
            ),
            (
                "partition",
                with_policy(&config, |p| p.partition = CachePartition::Tenant),
            ),
            (
                "cors binding",
                with_policy(&config, |p| p.route_binds_cors = !p.route_binds_cors),
            ),
        ];
        for (what, changed) in changes {
            assert_ne!(changed, original, "{what} must change the fingerprint");
        }
        assert_eq!(
            with_policy(&config, |p| p.max_bytes = Some(1)),
            original,
            "the share must not change the fingerprint"
        );
    }

    #[test]
    fn what_a_backend_is_changes_the_fingerprint() {
        let config = compile(&base());
        let route = &config.routes[0];
        let policy = route.cache.as_ref().unwrap();
        let original = fingerprint(&config, route, policy);
        let print_with = |change: &dyn Fn(&mut CompiledConfig)| {
            let mut changed = config.clone();
            change(&mut changed);
            fingerprint(&changed, &changed.routes[0], policy)
        };
        let tls = || CompiledBackendTls {
            server_name: "origin.example.com".into(),
            ca_file: None,
        };
        let changes: Vec<(&str, [u8; 16])> = vec![
            (
                "backend id",
                print_with(&|c| c.backends[0].id = "other".into()),
            ),
            ("tls on", print_with(&|c| c.backends[0].tls = Some(tls()))),
            (
                "tls server name",
                print_with(&|c| {
                    c.backends[0].tls = Some(CompiledBackendTls {
                        server_name: "elsewhere.example.com".into(),
                        ..tls()
                    })
                }),
            ),
            (
                "tls ca file",
                print_with(&|c| {
                    c.backends[0].tls = Some(CompiledBackendTls {
                        ca_file: Some("/etc/gateway/ca.pem".into()),
                        ..tls()
                    })
                }),
            ),
        ];
        let with_tls = print_with(&|c| c.backends[0].tls = Some(tls()));
        for (what, changed) in changes {
            assert_ne!(changed, original, "{what} must change the fingerprint");
        }
        let other_ca = print_with(&|c| {
            c.backends[0].tls = Some(CompiledBackendTls {
                ca_file: Some("/etc/gateway/other.pem".into()),
                ..tls()
            })
        });
        let ca = print_with(&|c| {
            c.backends[0].tls = Some(CompiledBackendTls {
                ca_file: Some("/etc/gateway/ca.pem".into()),
                ..tls()
            })
        });
        assert_ne!(ca, other_ca, "the ca_file path must change the fingerprint");
        assert_ne!(ca, with_tls);
    }

    #[test]
    fn health_ip_access_cors_content_and_rate_limits_leave_the_fingerprint() {
        let original = print(&base());
        let same: Vec<(&str, [u8; 16])> = vec![
            (
                "backend health",
                edited(|d| {
                    d["spec"]["backends"][0]["health"] = json!({
                        "active": {
                            "interval_ms": 5000, "timeout_ms": 1000,
                            "healthy_threshold": 2, "unhealthy_threshold": 3,
                            "path": "/healthz"
                        }
                    })
                }),
            ),
            (
                "a bound ip_access policy",
                edited(|d| {
                    d["spec"]["policies"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"id": "lan", "kind": "ip_access", "allow": ["127.0.0.0/8"]}));
                    d["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "lan"]);
                }),
            ),
            (
                "a bound rate limit",
                edited(|d| {
                    d["spec"]["policies"].as_array_mut().unwrap().push(json!({
                        "id": "slow", "kind": "local_rate_limit",
                        "rate_per_second": 10, "burst": 20, "key": "client_ip"
                    }));
                    d["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "slow"]);
                }),
            ),
        ];
        for (what, unchanged) in same {
            assert_eq!(
                unchanged, original,
                "{what} must not change the fingerprint"
            );
        }
        let cors = |origin: &str| {
            edited(|d| {
                d["spec"]["policies"].as_array_mut().unwrap().push(json!({
                    "id": "web", "kind": "cors",
                    "allow_origins": [origin],
                    "allow_methods": ["GET"],
                }));
                d["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "web"]);
            })
        };
        assert_eq!(
            cors("https://a.example.com"),
            cors("https://b.example.com"),
            "the content of the cors policy must not change the fingerprint"
        );
    }

    #[test]
    fn binding_cors_changes_the_fingerprint() {
        let with_cors = edited(|d| {
            d["spec"]["policies"].as_array_mut().unwrap().push(json!({
                "id": "web", "kind": "cors",
                "allow_origins": ["https://app.example.com"],
                "allow_methods": ["GET"],
            }));
            d["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "web"]);
        });
        assert_ne!(with_cors, print(&base()));
    }

    #[test]
    fn what_the_route_does_not_send_or_store_leaves_the_fingerprint() {
        let original = print(&base());
        let same: Vec<(&str, [u8; 16])> = vec![
            (
                "max_bytes",
                edited(|d| d["spec"]["policies"][0]["max_bytes"] = json!(8_000_000)),
            ),
            (
                "an unrelated policy",
                edited(|d| {
                    d["spec"]["policies"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"id": "spare", "kind": "ip_access", "allow": ["127.0.0.0/8"]}))
                }),
            ),
            (
                "hostnames",
                edited(|d| {
                    d["spec"]["routes"][0]["hostnames"] = json!(["api.localhost", "b.localhost"])
                }),
            ),
            (
                "listener address",
                edited(|d| d["spec"]["listeners"][0]["address"] = json!("127.0.0.1:8081")),
            ),
            (
                "backend weight",
                edited(|d| {
                    d["spec"]["routes"][0]["action"]["backend_refs"][0]["weight"] = json!(5)
                }),
            ),
            (
                "store sizes",
                edited(|d| d["spec"]["response_cache_store"] = json!({"max_entries": 100})),
            ),
        ];
        for (what, unchanged) in same {
            assert_eq!(
                unchanged, original,
                "{what} must not change the fingerprint"
            );
        }
    }

    #[test]
    fn a_route_keeps_its_state_while_the_fingerprint_is_unchanged_and_gets_a_new_one_when_it_changes()
     {
        let first_config = compile(&base());
        let first = prepare_routes(&first_config, None);
        let kept = prepare_routes(&first_config, Some(&first));
        assert!(Arc::ptr_eq(
            &first[0].as_ref().unwrap().handle,
            &kept[0].as_ref().unwrap().handle
        ));

        let mut doc = base();
        doc["spec"]["policies"][0]["revision"] = json!(7);
        let changed_config = compile(&doc);
        let changed = prepare_routes(&changed_config, Some(&first));
        let old = &first[0].as_ref().unwrap().handle;
        let new = &changed[0].as_ref().unwrap().handle;
        assert!(!Arc::ptr_eq(old, new));
        assert!(!new.state.is_retired());
    }

    #[test]
    fn a_route_inserted_before_a_cached_route_leaves_its_state_alone() {
        let first_config = compile(&base());
        let first = prepare_routes(&first_config, None);
        let mut doc = base();
        let mut other = doc["spec"]["routes"][0].clone();
        other["id"] = json!("first-route");
        other["hostnames"] = json!(["other.localhost"]);
        other["policy_ids"] = json!([]);
        doc["spec"]["routes"]
            .as_array_mut()
            .unwrap()
            .insert(0, other);
        let config = compile(&doc);
        let next = prepare_routes(&config, Some(&first));
        assert!(next[0].is_none());
        assert!(Arc::ptr_eq(
            &first[0].as_ref().unwrap().handle,
            &next[1].as_ref().unwrap().handle
        ));
    }

    /// A runtime that only this test uses, built from the store settings of
    /// `config`.
    fn private_runtime(config: &CompiledConfig) -> &'static CacheRuntime {
        CacheRuntime::leaked(config.cache_store.as_ref().unwrap())
    }

    fn without_policies() -> CompiledConfig {
        let mut bare = base();
        bare["spec"]["policies"] = json!([]);
        bare["spec"]["routes"][0]["policy_ids"] = json!([]);
        compile(&bare)
    }

    #[test]
    fn the_last_holder_of_a_route_retires_it_and_asks_for_a_sweep() {
        let config = compile(&base());
        let runtime = private_runtime(&config);
        let routes = prepare_routes_in(runtime, &config, None);
        let state = Arc::clone(&routes[0].as_ref().unwrap().handle.state);
        assert!(!state.is_retired());
        let carried = prepare_routes_in(runtime, &config, Some(&routes));
        drop(routes);
        assert!(!state.is_retired(), "the next generation still holds it");
        assert!(
            !runtime.store.sweep_pending(),
            "nothing has asked for a sweep yet"
        );
        drop(carried);
        assert!(state.is_retired());
        assert!(runtime.store.sweep_pending());
    }

    #[test]
    fn a_document_without_a_store_or_policy_has_no_route_state() {
        let mut doc = base();
        doc["spec"]["policies"] = json!([]);
        doc["spec"]["routes"][0]["policy_ids"] = json!([]);
        let config = compile(&doc);
        let routes = prepare_routes(&config, None);
        assert!(routes.iter().all(Option::is_none));
    }

    #[test]
    fn publishing_applies_the_limits_and_flushes_a_store_no_route_uses() {
        let mut doc = base();
        doc["spec"]["response_cache_store"] = json!({"max_entries": 777, "fill_timeout_ms": 1234});
        let config = compile(&doc);
        let runtime = private_runtime(&config);
        let routes = prepare_routes_in(runtime, &config, None);
        publish_in(Some(runtime), &config, &routes);
        assert_eq!(runtime.store.limits().max_entries, 777);
        assert_eq!(runtime.lock().1, Duration::from_millis(1234));

        let bare_config = without_policies();
        let bare_routes = prepare_routes_in(runtime, &bare_config, Some(&routes));
        let epoch = runtime.store.store_epoch();
        publish_in(Some(runtime), &bare_config, &bare_routes);
        assert_ne!(runtime.store.store_epoch(), epoch, "the store is flushed");
    }

    #[test]
    fn a_store_is_flushed_once_when_it_goes_from_used_to_unused() {
        let config = compile(&base());
        let runtime = private_runtime(&config);
        let bare_config = without_policies();
        let bare = prepare_routes_in(runtime, &bare_config, None);

        // A store nothing has used has nothing to flush.
        let epoch = runtime.store.store_epoch();
        publish_in(Some(runtime), &bare_config, &bare);
        publish_in(Some(runtime), &bare_config, &bare);
        assert_eq!(runtime.store.store_epoch(), epoch);

        let routes = prepare_routes_in(runtime, &config, None);
        publish_in(Some(runtime), &config, &routes);
        assert_eq!(
            runtime.store.store_epoch(),
            epoch,
            "using it flushes nothing"
        );

        publish_in(Some(runtime), &bare_config, &bare);
        let flushed = runtime.store.store_epoch();
        assert_ne!(flushed, epoch, "the last use ending flushes");

        publish_in(Some(runtime), &bare_config, &bare);
        publish_in(Some(runtime), &bare_config, &bare);
        assert_eq!(
            runtime.store.store_epoch(),
            flushed,
            "a cache-less publish after a cache-less one does not flush again"
        );

        publish_in(Some(runtime), &config, &routes);
        publish_in(Some(runtime), &bare_config, &bare);
        assert_ne!(
            runtime.store.store_epoch(),
            flushed,
            "using the store again and stopping flushes again"
        );
    }

    #[test]
    fn publishing_without_a_runtime_does_nothing() {
        let config = compile(&base());
        let routes = prepare_routes_in(private_runtime(&config), &config, None);
        publish_in(None, &config, &routes);
    }

    #[test]
    fn publishing_applies_the_share_of_a_route_that_is_carried_over() {
        let with_share = |share: Option<u64>| {
            let mut doc = base();
            match share {
                Some(bytes) => doc["spec"]["policies"][0]["max_bytes"] = json!(bytes),
                None => {
                    doc["spec"]["policies"][0]
                        .as_object_mut()
                        .unwrap()
                        .remove("max_bytes");
                }
            }
            compile(&doc)
        };
        let first_config = with_share(Some(8_000_000));
        let runtime = private_runtime(&first_config);
        let first = prepare_routes_in(runtime, &first_config, None);
        publish_in(Some(runtime), &first_config, &first);
        let state = Arc::clone(&first[0].as_ref().unwrap().handle.state);
        assert_eq!(state.max_bytes(), Some(8_000_000));

        let second_config = with_share(Some(5_000_000));
        let second = prepare_routes_in(runtime, &second_config, Some(&first));
        assert!(
            Arc::ptr_eq(&second[0].as_ref().unwrap().handle.state, &state),
            "the share is outside the fingerprint, so the state is carried over"
        );
        publish_in(Some(runtime), &second_config, &second);
        assert_eq!(state.max_bytes(), Some(5_000_000));

        let third_config = with_share(None);
        let third = prepare_routes_in(runtime, &third_config, Some(&second));
        publish_in(Some(runtime), &third_config, &third);
        assert_eq!(state.max_bytes(), None, "removing the share lifts it");
    }
}
