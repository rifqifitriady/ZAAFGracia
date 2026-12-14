//! Background JWKS refresh for every live JWKS cache of the process.
//!
//! One named thread runs a small tokio runtime. Each JWKS cache has a task
//! that fetches its `jwks_url` over HTTPS through Pingora's client (OpenSSL,
//! certificate and hostname verification on, system trust store), parses it
//! and stores the keys in the policy's `JwksCache`. Requests only read that
//! cache: nothing on the request path waits for a fetch. A fetch is due when
//! nothing has been fetched yet, `refresh_seconds` have passed, or a token
//! named an unknown `kid`; one task per cache means concurrent triggers
//! collapse into one fetch. A failed fetch is retried after
//! `min(refresh_seconds, 5 s)` while the last good keys stay usable until
//! `max_stale_seconds`.

use std::collections::HashSet;
use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Mutex, Weak};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use gateway_config::JwksUrl;
use gateway_policy::{JwksCache, JwksSource, KeySet, MAX_JWKS_BYTES};
use pingora::connectors::http::Connector;
use pingora::http::RequestHeader;
use pingora::protocols::ALPN;
use pingora::upstreams::peer::HttpPeer;
use serde_json::json;

use crate::events::{self, Level};

/// Name of the refresh thread.
pub const JWKS_REFRESH_THREAD: &str = "jwks-refresh";
/// How often each task checks whether a fetch is due.
const TICK: Duration = Duration::from_millis(250);
const FAILURE_RETRY: Duration = Duration::from_secs(5);
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);
const READ_TIMEOUT: Duration = Duration::from_secs(5);
/// Bound on one whole fetch: DNS, every address tried, TLS, request, body.
const FETCH_TIMEOUT: Duration = Duration::from_secs(10);

/// One thread (`jwks-refresh`) refreshing every live JWKS cache of every
/// generation. A cache shared by two generations (carried over by a reload)
/// has one task; a task holds the cache weakly and ends within one tick once
/// the last generation using the cache is gone. Dropping the registry closes
/// the channel, which ends the thread (and with it every task) and joins it.
pub struct JwksRefreshers {
    sender: Option<tokio::sync::mpsc::UnboundedSender<JwksSource>>,
    /// Tasks actually running, counted independently of the dedup set.
    running: Arc<AtomicUsize>,
    thread: Option<JoinHandle<()>>,
}

impl JwksRefreshers {
    /// Starts the refresher thread. Fails if the thread or its runtime cannot
    /// be built, so a refresher that never ran is reported at startup rather
    /// than leaving every JWT policy to fail closed silently.
    pub fn start() -> std::io::Result<Arc<Self>> {
        // Unbounded so `add` never blocks and is legal from any context: a
        // reload thread, or a SIGHUP reload running inside `block_on`. The
        // volume is bounded by the number of policies per reload.
        let (sender, mut receiver) = tokio::sync::mpsc::unbounded_channel::<JwksSource>();
        let (ready_tx, ready_rx) = std::sync::mpsc::sync_channel::<Result<(), String>>(1);
        let live: Arc<Mutex<HashSet<usize>>> = Arc::default();
        let tasks = Arc::clone(&live);
        let running: Arc<AtomicUsize> = Arc::default();
        let counter = Arc::clone(&running);
        let thread = std::thread::Builder::new()
            .name(JWKS_REFRESH_THREAD.into())
            .spawn(move || {
                let runtime = match tokio::runtime::Builder::new_current_thread()
                    .enable_all()
                    .build()
                {
                    Ok(runtime) => runtime,
                    Err(error) => {
                        let _ = ready_tx.send(Err(error.to_string()));
                        return;
                    }
                };
                let _ = ready_tx.send(Ok(()));
                runtime.block_on(async move {
                    let connector = Arc::new(Connector::new(None));
                    while let Some(source) = receiver.recv().await {
                        // The key is the cache's address. The task keeps a
                        // `Weak`, which keeps the allocation reserved, so the
                        // address cannot be reused by another cache until the
                        // task has removed its key.
                        let key = Arc::as_ptr(&source.cache) as usize;
                        if !lock(&tasks).insert(key) {
                            continue;
                        }
                        let guard = TaskGuard::new(&counter, &tasks, key);
                        tokio::spawn(refresh_loop(
                            WeakSource::from(source),
                            Arc::clone(&connector),
                            guard,
                        ));
                    }
                });
            })?;
        match ready_rx.recv() {
            Ok(Ok(())) => {}
            Ok(Err(error)) => {
                let _ = thread.join();
                return Err(std::io::Error::other(format!(
                    "build JWKS refresh runtime: {error}"
                )));
            }
            Err(_) => {
                let _ = thread.join();
                return Err(std::io::Error::other(
                    "JWKS refresh thread ended at startup",
                ));
            }
        }
        Ok(Arc::new(Self {
            sender: Some(sender),
            running,
            thread: Some(thread),
        }))
    }

    /// Starts refreshing every source whose cache has no task yet. Never
    /// blocks, so it may be called from any thread, inside a tokio runtime or
    /// not.
    pub fn add(&self, sources: Vec<JwksSource>) {
        let Some(sender) = &self.sender else { return };
        for source in sources {
            if let Err(rejected) = sender.send(source) {
                // The refresher thread is gone: say so, since this cache will
                // never be fetched and its policy fails closed. Through the
                // bounded, non-blocking event queue, never a direct stderr
                // write.
                events::emit(
                    Level::Error,
                    "jwks_refresher_unavailable",
                    json!({ "policy_id": rejected.0.policy_id }),
                );
            }
        }
    }

    /// Number of running refresh tasks.
    pub fn live(&self) -> usize {
        self.running.load(Ordering::SeqCst)
    }
}

impl Drop for JwksRefreshers {
    fn drop(&mut self) {
        // Closing the channel ends the receive loop; the runtime then drops
        // every task, aborting any fetch in flight.
        self.sender = None;
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

/// Owns one running task's bookkeeping: counts it, and on every exit path
/// (return, panic, or the task being dropped) removes the task's dedup key and
/// then decrements the count. The key must go before the task's `Weak` is
/// released, so the guard is the last parameter of the task, which drops first.
struct TaskGuard {
    counter: Arc<AtomicUsize>,
    live: Arc<Mutex<HashSet<usize>>>,
    key: usize,
}

impl TaskGuard {
    fn new(counter: &Arc<AtomicUsize>, live: &Arc<Mutex<HashSet<usize>>>, key: usize) -> Self {
        counter.fetch_add(1, Ordering::SeqCst);
        Self {
            counter: Arc::clone(counter),
            live: Arc::clone(live),
            key,
        }
    }
}

impl Drop for TaskGuard {
    fn drop(&mut self) {
        // Key first: once the count shows the task gone, a new cache at the
        // same address must be accepted.
        lock(&self.live).remove(&self.key);
        self.counter.fetch_sub(1, Ordering::SeqCst);
    }
}

fn lock(live: &Mutex<HashSet<usize>>) -> std::sync::MutexGuard<'_, HashSet<usize>> {
    live.lock().unwrap_or_else(|e| e.into_inner())
}

/// A `JwksSource` holding its cache weakly.
struct WeakSource {
    policy_id: String,
    url: JwksUrl,
    refresh: Duration,
    cache: Weak<JwksCache>,
}

impl From<JwksSource> for WeakSource {
    fn from(source: JwksSource) -> Self {
        Self {
            policy_id: source.policy_id,
            url: source.url,
            refresh: source.refresh,
            cache: Arc::downgrade(&source.cache),
        }
    }
}

async fn refresh_loop(source: WeakSource, connector: Arc<Connector>, _guard: TaskGuard) {
    let mut next_attempt = Instant::now();
    loop {
        // The guard removes the dedup key on return while `source` (and so
        // the allocation) is still alive.
        let Some(cache) = source.cache.upgrade() else {
            return;
        };
        let now = Instant::now();
        if now >= next_attempt && cache.refresh_due(now) {
            // A panic inside one fetch ends that task only, not the thread.
            let fetch = tokio::spawn(fetch(Arc::clone(&connector), source.url.clone()));
            let outcome = bounded(fetch, FETCH_TIMEOUT).await;
            match outcome {
                Ok(keys) => {
                    let count = keys.len();
                    cache.store(keys, Instant::now());
                    log(
                        Level::Info,
                        "jwks_refreshed",
                        &source,
                        json!({ "keys": count }),
                    );
                }
                Err(reason) => {
                    next_attempt = Instant::now() + source.refresh.min(FAILURE_RETRY);
                    log(
                        Level::Warn,
                        "jwks_refresh_failed",
                        &source,
                        json!({ "reason": reason }),
                    );
                }
            }
            cache.clear_early_request();
        }
        // Do not keep the cache alive across the sleep.
        drop(cache);
        tokio::time::sleep(TICK).await;
    }
}

/// Waits for `task` at most `limit`. A task that overruns is aborted:
/// dropping a `JoinHandle` only detaches the task, which would leave the
/// fetch (and its socket) running, so overlapping fetches would pile up.
async fn bounded<T>(
    mut task: tokio::task::JoinHandle<Result<T, &'static str>>,
    limit: Duration,
) -> Result<T, &'static str> {
    match tokio::time::timeout(limit, &mut task).await {
        Ok(Ok(outcome)) => outcome,
        Ok(Err(_)) => Err("internal"),
        Err(_) => {
            task.abort();
            Err("timeout")
        }
    }
}

/// One event per fetch outcome, filtered by `telemetry.log_level` like
/// every other line. Never includes the URL, keys or bodies.
fn log(level: Level, event: &str, source: &WeakSource, extra: serde_json::Value) {
    let mut fields = json!({ "policy_id": source.policy_id });
    if let (Some(fields), Some(extra)) = (fields.as_object_mut(), extra.as_object()) {
        fields.extend(extra.clone());
    }
    events::emit(level, event, fields);
}

/// Fetches and parses the JWKS, trying each resolved address in order.
/// Errors are short fixed reasons for the log.
async fn fetch(connector: Arc<Connector>, url: JwksUrl) -> Result<KeySet, &'static str> {
    let addresses: Vec<SocketAddr> = tokio::net::lookup_host((url.host.as_str(), url.port))
        .await
        .map_err(|_| "dns")?
        .collect();
    let mut last = "dns";
    for address in addresses {
        match fetch_from(&connector, &url, address).await {
            Ok(keys) => return Ok(keys),
            // Not connected (refused, unreachable, TLS refused): try the next address.
            Err(Failure::Connect(reason)) => last = reason,
            Err(Failure::Response(reason)) => return Err(reason),
        }
    }
    Err(last)
}

enum Failure {
    Connect(&'static str),
    Response(&'static str),
}

async fn fetch_from(
    connector: &Connector,
    url: &JwksUrl,
    address: SocketAddr,
) -> Result<KeySet, Failure> {
    // A non-empty SNI is what makes Pingora verify the certificate chain and
    // the host name; `parse_jwks_url` guarantees a DNS host.
    let mut peer = HttpPeer::new(address, true, url.host.clone());
    peer.options.connection_timeout = Some(CONNECT_TIMEOUT);
    peer.options.read_timeout = Some(READ_TIMEOUT);
    peer.options.write_timeout = Some(READ_TIMEOUT);
    peer.options.alpn = ALPN::H1;
    let (mut session, _) = connector.get_http_session(&peer).await.map_err(|e| {
        Failure::Connect(match e.etype() {
            pingora::ErrorType::TLSHandshakeFailure
            | pingora::ErrorType::InvalidCert
            | pingora::ErrorType::HandshakeError => "tls",
            _ => "connect",
        })
    })?;
    let response = |_| Failure::Response("http");
    let mut request =
        RequestHeader::build("GET", url.path_and_query.as_bytes(), None).map_err(response)?;
    let host = if url.port == 443 {
        url.host.clone()
    } else {
        format!("{}:{}", url.host, url.port)
    };
    request.insert_header("host", host).map_err(response)?;
    request
        .insert_header("accept", "application/jwk-set+json, application/json")
        .map_err(response)?;
    request
        .insert_header("user-agent", "zaaf-gracia-gatewayd")
        .map_err(response)?;
    session
        .write_request_header(Box::new(request))
        .await
        .map_err(response)?;
    session.finish_request_body().await.map_err(response)?;
    session.read_response_header().await.map_err(response)?;
    if session.response_header().map(|r| r.status.as_u16()) != Some(200) {
        return Err(Failure::Response("status"));
    }
    let mut body = Vec::new();
    while let Some(chunk) = session.read_response_body().await.map_err(response)? {
        if body.len() + chunk.len() > MAX_JWKS_BYTES {
            return Err(Failure::Response("too_large"));
        }
        body.extend_from_slice(&chunk);
    }
    KeySet::parse(&body).map_err(|_| Failure::Response("invalid_jwks"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::AtomicBool;

    struct DropFlag(Arc<AtomicBool>);

    impl Drop for DropFlag {
        fn drop(&mut self) {
            self.0.store(true, Ordering::SeqCst);
        }
    }

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("test runtime")
    }

    #[test]
    fn a_task_that_overruns_is_aborted_not_detached() {
        runtime().block_on(async {
            let dropped = Arc::new(AtomicBool::new(false));
            let guard = DropFlag(Arc::clone(&dropped));
            let task = tokio::spawn(async move {
                let _guard = guard;
                std::future::pending::<()>().await;
                Ok::<(), &'static str>(())
            });
            // Let the task start so it owns the guard.
            tokio::task::yield_now().await;
            let outcome = bounded(task, Duration::from_millis(50)).await;
            assert_eq!(outcome, Err("timeout"));
            tokio::task::yield_now().await;
            assert!(
                dropped.load(Ordering::SeqCst),
                "the timed-out task must be cancelled"
            );
        });
    }

    #[test]
    fn a_task_that_finishes_in_time_returns_its_outcome() {
        runtime().block_on(async {
            let ok = tokio::spawn(async { Ok::<u8, &'static str>(7) });
            assert_eq!(bounded(ok, Duration::from_secs(5)).await, Ok(7));
            let failed = tokio::spawn(async { Err::<u8, &'static str>("http") });
            assert_eq!(bounded(failed, Duration::from_secs(5)).await, Err("http"));
        });
    }

    #[test]
    fn a_panicking_task_is_reported_as_internal() {
        runtime().block_on(async {
            let task = tokio::spawn(async {
                if true {
                    panic!("fetch panicked");
                }
                Ok::<(), &'static str>(())
            });
            assert_eq!(bounded(task, Duration::from_secs(5)).await, Err("internal"));
        });
    }
}

#[cfg(test)]
mod registry_tests {
    use super::*;
    use std::sync::Arc;
    use std::time::Duration;

    fn source(cache: &Arc<gateway_policy::JwksCache>) -> JwksSource {
        JwksSource {
            policy_id: "jwt".into(),
            url: gateway_config::parse_jwks_url("https://localhost:1/jwks.json").unwrap(),
            refresh: Duration::from_secs(300),
            cache: Arc::clone(cache),
        }
    }

    fn wait_for(registry: &JwksRefreshers, live: usize) {
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        while registry.live() != live && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    #[test]
    fn one_task_per_cache_and_tasks_end_with_their_cache() {
        let registry = JwksRefreshers::start().unwrap();
        let cache = Arc::new(gateway_policy::JwksCache::new(300, 900));
        registry.add(vec![source(&cache), source(&cache)]);
        registry.add(vec![source(&cache)]);
        wait_for(&registry, 1);
        assert_eq!(registry.live(), 1, "duplicates are ignored");
        // Give a duplicate task time to show up before judging.
        std::thread::sleep(Duration::from_millis(300));
        assert_eq!(registry.live(), 1, "duplicates are ignored");
        drop(cache);
        wait_for(&registry, 0);
        assert_eq!(registry.live(), 0, "the task ends once the cache is gone");
    }

    #[test]
    fn add_is_safe_inside_a_running_runtime() {
        // A SIGHUP reload calls `add` from inside `runtime.block_on`; a
        // blocking send would panic there.
        let registry = JwksRefreshers::start().unwrap();
        let cache = Arc::new(gateway_policy::JwksCache::new(300, 900));
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(async {
                registry.add(vec![source(&cache)]);
            });
        wait_for(&registry, 1);
        assert_eq!(registry.live(), 1);
    }

    #[test]
    fn a_carried_cache_keeps_exactly_one_task_across_reloads() {
        let registry = JwksRefreshers::start().unwrap();
        let cache = Arc::new(gateway_policy::JwksCache::new(300, 900));
        // Generation 1.
        registry.add(vec![source(&cache)]);
        wait_for(&registry, 1);
        // Generation 2 carries the same cache; a later reload adds it again
        // after generation 1 is gone.
        registry.add(vec![source(&cache)]);
        std::thread::sleep(Duration::from_millis(600));
        registry.add(vec![source(&cache)]);
        std::thread::sleep(Duration::from_millis(600));
        assert_eq!(registry.live(), 1, "no second task for a carried cache");
    }

    #[test]
    fn a_new_cache_added_after_an_old_one_died_gets_a_task() {
        let registry = JwksRefreshers::start().unwrap();
        // Repeat so the allocator has every chance to hand the new cache the
        // address of the dead one.
        for _ in 0..20 {
            let old = Arc::new(gateway_policy::JwksCache::new(300, 900));
            registry.add(vec![source(&old)]);
            wait_for(&registry, 1);
            assert_eq!(registry.live(), 1);
            drop(old);
            wait_for(&registry, 0);
            assert_eq!(registry.live(), 0, "the old task ended");
            let fresh = Arc::new(gateway_policy::JwksCache::new(300, 900));
            registry.add(vec![source(&fresh)]);
            wait_for(&registry, 1);
            assert_eq!(registry.live(), 1, "the new cache must get a task");
            drop(fresh);
            wait_for(&registry, 0);
        }
    }

    #[test]
    fn the_dedup_key_is_removed_even_when_the_task_panics() {
        let counter: Arc<AtomicUsize> = Arc::default();
        let live: Arc<Mutex<HashSet<usize>>> = Arc::default();
        lock(&live).insert(42);
        let guard = TaskGuard::new(&counter, &live, 42);
        let outcome = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
            let _guard = guard;
            panic!("task panicked");
        }));
        assert!(outcome.is_err());
        assert!(!lock(&live).contains(&42), "key removed on panic");
        assert_eq!(counter.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn two_caches_get_two_tasks() {
        let registry = JwksRefreshers::start().unwrap();
        let a = Arc::new(gateway_policy::JwksCache::new(300, 900));
        let b = Arc::new(gateway_policy::JwksCache::new(300, 900));
        registry.add(vec![source(&a), source(&b)]);
        wait_for(&registry, 2);
        assert_eq!(registry.live(), 2);
        drop(a);
        wait_for(&registry, 1);
        assert_eq!(registry.live(), 1, "only the dropped cache's task ends");
    }

    #[test]
    fn the_refresher_thread_stops_when_the_registry_is_dropped() {
        let registry = JwksRefreshers::start().unwrap();
        let cache = Arc::new(gateway_policy::JwksCache::new(300, 900));
        registry.add(vec![source(&cache)]);
        wait_for(&registry, 1);
        let started = std::time::Instant::now();
        drop(registry);
        assert!(
            started.elapsed() < Duration::from_secs(3),
            "dropping the registry joins the thread promptly"
        );
        // The cache outlives the registry without a fetching task.
        assert!(cache.keys(std::time::Instant::now()).is_none());
    }
}
