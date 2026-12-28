//! Configuration generations: what one published configuration owns, how a
//! new one is prepared, and how retired ones are kept until no request pins
//! them. The tracker is always the last owner of a retired generation, so the
//! final drop (which joins Lua executor threads) runs on the
//! janitor thread, never on a Pingora worker.

use std::collections::HashSet;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::Path;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use gateway_config::{CompiledConfig, Problem};
use serde_json::json;

use crate::events::{Level, Telemetry, emit};
use crate::plugin_step::PluginSet;
use crate::python_set::PythonSet;
use crate::snapshot::Snapshot;

/// Retired generations kept without a drain deadline.
pub const RETAINED_LIMIT: usize = 3;
/// How long a generation beyond `RETAINED_LIMIT` may keep serving requests.
pub const DRAIN_GRACE: Duration = Duration::from_secs(60);
/// How often the janitor drops unpinned retired generations.
pub const JANITOR_TICK: Duration = Duration::from_secs(1);

/// One published configuration. JWKS refreshing is not owned here: the
/// process-wide `JwksRefreshers` serves every live cache.
pub struct Generation {
    pub snapshot: Arc<Snapshot>,
}

impl Generation {
    /// Wraps a prepared snapshot.
    pub fn new(snapshot: Snapshot) -> Self {
        Self {
            snapshot: Arc::new(snapshot),
        }
    }
}

/// Per-config state a reload replaced instead of carrying it over (V6b, E3).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Reset {
    /// `rate_limit`, `jwks`, `lua_pool`, `plugin_server` or `upstream_health`.
    pub kind: &'static str,
    /// The policy id, `lua_executor`, the plugin server id, or the backend id.
    pub id: String,
    /// The endpoint's configured address; `upstream_health` only.
    pub endpoint: Option<String>,
}

/// The result of preparing a candidate configuration.
pub struct Prepared {
    pub generation: Generation,
    pub resets: Vec<Reset>,
}

/// Prepares `config` as generation `generation`. Blocking (file reads, DNS,
/// Lua compilation): call on a reload thread. Policy state (rate-limit
/// buckets, JWKS caches) of unchanged policies is carried over from `previous`
/// (V6b). The Lua executor is shared when the bundle list and the executor
/// configuration are unchanged; otherwise a new one starts and a `lua_pool`
/// reset is reported. Endpoint health state is carried over by endpoint key
/// (E3); a replaced one is an upstream_health reset. A Python plugin server
/// whose definition is unchanged keeps its client (connection and circuit
/// state) and skips the handshake; a changed one gets a new client and a
/// `plugin_server` reset, and a removed one is dropped.
pub fn prepare_generation(
    config: CompiledConfig,
    generation: u64,
    config_dir: &Path,
    previous: &Arc<Snapshot>,
) -> Result<Prepared, Problem> {
    let (plugins, lua_replaced) =
        PluginSet::prepare_after(&config, config_dir, previous.plugins())?;
    let (python, python_resets) = PythonSet::prepare(&config, previous.python())?;
    let (snapshot, policy_resets, health_resets) =
        Snapshot::prepare_after(config, generation, previous)?;
    let snapshot = snapshot
        .with_plugins(plugins.map(Arc::new))
        .with_python(python.map(Arc::new));
    let mut resets: Vec<Reset> = policy_resets
        .into_iter()
        .map(|r| Reset {
            kind: r.kind,
            id: r.policy_id,
            endpoint: None,
        })
        .collect();
    if lua_replaced {
        resets.push(Reset {
            kind: "lua_pool",
            id: "lua_executor".into(),
            endpoint: None,
        });
    }
    resets.extend(python_resets.into_iter().map(|r| Reset {
        kind: "plugin_server",
        id: r.server,
        endpoint: None,
    }));
    resets.extend(health_resets.into_iter().map(|r| Reset {
        kind: "upstream_health",
        id: r.backend,
        endpoint: Some(r.endpoint),
    }));
    Ok(Prepared {
        generation: Generation::new(snapshot),
        resets,
    })
}

/// Waits until every JWKS cache of `generation` has keys, or `limit` passes.
/// Publishing proceeds either way: a JWT route without keys fails closed.
pub fn wait_for_jwks(generation: &Generation, limit: Duration) {
    let sources = generation.snapshot.policies().jwks_sources();
    let deadline = Instant::now() + limit;
    while Instant::now() < deadline {
        if sources
            .iter()
            .all(|s| s.cache.keys(Instant::now()).is_some())
        {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

/// What `/v1/status` reports for one retired generation.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RetainedInfo {
    pub generation: u64,
    /// Requests still pinning it (approximate: `strong_count - 1`).
    pub pinned: usize,
    pub draining: bool,
}

struct TrackerState {
    active: Generation,
    retired: Vec<Generation>,
}

/// Owner of the active generation and of every retired one.
pub struct GenerationTracker {
    state: Mutex<TrackerState>,
}

impl GenerationTracker {
    pub fn new(active: Generation) -> Self {
        Self {
            state: Mutex::new(TrackerState {
                active,
                retired: Vec::new(),
            }),
        }
    }

    fn lock(&self) -> std::sync::MutexGuard<'_, TrackerState> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn active_snapshot(&self) -> Arc<Snapshot> {
        Arc::clone(&self.lock().active.snapshot)
    }

    /// Makes `next` the active generation (after `SnapshotStore::publish_shared`)
    /// and retires the previous one. Of the retired generations a request still
    /// pins, every one beyond the newest `RETAINED_LIMIT` gets a drain deadline
    /// `now + DRAIN_GRACE`. Unpinned ones (waiting for the janitor) do not count.
    pub fn activate(&self, next: Generation, now: Instant) {
        let mut state = self.lock();
        let previous = std::mem::replace(&mut state.active, next);
        state.retired.push(previous);
        let pinned: Vec<&Generation> = state
            .retired
            .iter()
            .filter(|g| Arc::strong_count(&g.snapshot) > 1)
            .collect();
        let excess = pinned.len().saturating_sub(RETAINED_LIMIT);
        for generation in &pinned[..excess] {
            generation.snapshot.drain().start(now + DRAIN_GRACE);
        }
    }

    /// Removes the retired generations no request pins any more and returns
    /// them. The caller drops them outside the lock: dropping joins threads.
    pub fn sweep(&self) -> Vec<Generation> {
        let mut state = self.lock();
        let (done, kept): (Vec<Generation>, Vec<Generation>) = std::mem::take(&mut state.retired)
            .into_iter()
            .partition(|g| Arc::strong_count(&g.snapshot) == 1);
        state.retired = kept;
        done
    }

    /// The route and backend ids of every generation held (the active one
    /// and the retired ones). A reload publishes to the store just before it
    /// activates here, so a request on a route new in that generation that
    /// finishes inside that window, while the janitor prunes, loses its
    /// samples (the series starts again with the next request).
    pub fn live_ids(&self) -> (HashSet<String>, HashSet<String>) {
        let state = self.lock();
        let mut routes = HashSet::new();
        let mut backends = HashSet::new();
        for generation in std::iter::once(&state.active).chain(&state.retired) {
            let config = generation.snapshot.config();
            routes.extend(config.routes.iter().map(|r| r.id.clone()));
            backends.extend(config.backends.iter().map(|b| b.id.clone()));
        }
        (routes, backends)
    }

    pub fn retained(&self) -> Vec<RetainedInfo> {
        self.lock()
            .retired
            .iter()
            .map(|g| RetainedInfo {
                generation: g.snapshot.generation(),
                pinned: Arc::strong_count(&g.snapshot) - 1,
                draining: g.snapshot.drain().deadline().is_some(),
            })
            .collect()
    }
}

/// Starts the thread that drops drained generations every `JANITOR_TICK`.
pub fn spawn_janitor(
    tracker: Arc<GenerationTracker>,
    telemetry: Arc<dyn Telemetry>,
) -> std::io::Result<()> {
    std::thread::Builder::new()
        .name("generations".into())
        .spawn(move || {
            loop {
                std::thread::sleep(JANITOR_TICK);
                let dropped = tracker.sweep();
                let any_dropped = !dropped.is_empty();
                for generation in dropped {
                    let number = generation.snapshot.generation();
                    // Dropping releases the generation's hold on state it may
                    // share with others (rate-limit buckets, JWKS caches, the
                    // Lua executor). It joins a Lua executor's threads only
                    // when this generation held its last reference; a JWKS
                    // cache's refresh task ends on its own once the cache is
                    // gone. A panic there must not end the janitor: nothing
                    // would be swept again.
                    guarded("generation_drop", || drop(generation));
                    emit(
                        Level::Info,
                        "generation_drained",
                        json!({ "generation": number }),
                    );
                    guarded("generation_drained", || {
                        telemetry.generation_drained(number)
                    });
                }
                // After the drop, not at publish: a request still running on
                // a retired generation would recreate what was pruned.
                if any_dropped {
                    guarded("generations_dropped", || {
                        let (routes, backends) = tracker.live_ids();
                        telemetry.generations_dropped(&routes, &backends)
                    });
                }
                guarded("cache_maintenance", crate::cache::admin::cache_maintenance);
                guarded("retained_generations", || {
                    telemetry.retained_generations(tracker.retained().len() as u64)
                });
            }
        })
        .map(|_| ())
}

/// Runs a hook or a drop; a panic in it is logged (event `telemetry_hook_panicked`
/// with the hook's name) and does not unwind into the caller's thread.
pub(crate) fn guarded(hook: &'static str, call: impl FnOnce()) {
    if catch_unwind(AssertUnwindSafe(call)).is_err() {
        emit(
            Level::Error,
            "telemetry_hook_panicked",
            json!({ "hook": hook }),
        );
    }
}

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use super::*;
    use crate::cache::admin::fixtures::{SHARED_STORE, config, fill_many};
    use crate::cache::route::runtime;
    use crate::events::NoTelemetry;

    #[tokio::test]
    async fn the_janitor_sweeps_what_a_flush_made_unreachable() {
        let _shared = SHARED_STORE.lock().await;
        let snapshot = Snapshot::prepare(
            config(|doc| doc["spec"]["routes"][0]["id"] = json!("janitor-route")),
            1,
        )
        .unwrap();
        let store = runtime().expect("the snapshot created the cache").store;
        let route = Arc::clone(&snapshot.cache(0).unwrap().handle.state);
        fill_many(store, &route, 3).await;
        assert_eq!(route.entries(), 3);

        let tracker = Arc::new(GenerationTracker::new(Generation::new(snapshot)));
        spawn_janitor(tracker, Arc::new(NoTelemetry)).unwrap();
        store.flush_route(&route);

        let deadline = Instant::now() + 20 * JANITOR_TICK;
        while route.entries() > 0 {
            assert!(Instant::now() < deadline, "the janitor did not sweep");
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert_eq!(route.bytes(), 0);
    }
}
