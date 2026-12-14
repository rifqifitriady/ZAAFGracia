use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::net::{SocketAddr, ToSocketAddrs};
use std::sync::{Arc, Mutex};

use arc_swap::ArcSwap;
use gateway_config::{CompiledBackend, CompiledConfig, CompiledRoute, Policy, Problem};
use gateway_policy::{PolicySet, StateReset};

use crate::lifecycle::Drain;
use crate::plugin_step::PluginSet;
use crate::tls::{CaBundle, backend_cas};
use crate::weighted::WeightedCursor;

pub const ENDPOINT_UNRESOLVED: &str = "ENDPOINT_UNRESOLVED";

/// One immutable, prepared configuration generation. A request holds an
/// `Arc<Snapshot>` from start to finish, so route, backend and endpoint
/// choices always come from the same generation.
#[derive(Debug)]
pub struct Snapshot {
    generation: u64,
    config: CompiledConfig,
    route_cursors: HashMap<String, WeightedCursor>,
    backend_cursors: Vec<WeightedCursor>,
    /// Resolved socket address per backend endpoint.
    addresses: Vec<Vec<SocketAddr>>,
    /// Trusted CAs per backend (`None`: plaintext or system trust store).
    cas: Vec<Option<CaBundle>>,
    /// Connection-pool group per backend, see `pool_keys`.
    pool_keys: Vec<u64>,
    /// Bound Lua plugins and their executor; `None` when no route binds one.
    plugins: Option<Arc<PluginSet>>,
    /// State of every policy bound to a route (JWKS caches, rate-limit
    /// buckets). Owned by the snapshot, never process-global.
    policies: Arc<PolicySet>,
    /// Set by the generation tracker when this generation must drain.
    drain: Arc<Drain>,
}

/// The upstream chosen for one request.
#[derive(Debug, Clone, Copy)]
pub struct Upstream<'a> {
    pub backend: &'a CompiledBackend,
    pub address: SocketAddr,
    /// The backend's `ca_file` bundle; `None` means the system trust store.
    pub ca: Option<&'a CaBundle>,
    /// Splits Pingora's upstream connection pool per backend and trust root
    /// (`HttpPeer::group_key`). Pingora's pool key ignores `options.ca`, so
    /// without this a connection verified against one backend's CA could be
    /// reused by another backend with the same address and SNI.
    pub pool_key: u64,
}

impl Snapshot {
    /// Loads every backend CA bundle and resolves every endpoint once, before
    /// traffic, so the request path never reads files or performs DNS
    /// lookups. Blocking: call at startup only. Errors carry
    /// `TLS_UNAVAILABLE`, `TLS_INVALID` or `ENDPOINT_UNRESOLVED`.
    pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
        let policies = PolicySet::new(&bound_policies(&config));
        Self::build(config, generation, policies)
    }

    /// Like `prepare`, carrying over the state of unchanged policies from
    /// `previous` (rate-limit buckets, JWKS caches), V6b. Returns one
    /// `StateReset` per policy whose settings changed.
    pub fn prepare_after(
        config: CompiledConfig,
        generation: u64,
        previous: &Snapshot,
    ) -> Result<(Self, Vec<StateReset>), Problem> {
        let (policies, resets) =
            PolicySet::carry_over(&bound_policies(&config), Some(previous.policies()));
        Ok((Self::build(config, generation, policies)?, resets))
    }

    fn build(
        config: CompiledConfig,
        generation: u64,
        policies: PolicySet,
    ) -> Result<Self, Problem> {
        let cas = backend_cas(&config.backends)?;
        let pool_keys = pool_keys(&config.backends, &cas);
        let policies = Arc::new(policies);
        let mut addresses = Vec::new();
        for (i, backend) in config.backends.iter().enumerate() {
            let mut resolved = Vec::new();
            for (j, endpoint) in backend.endpoints.iter().enumerate() {
                let address = (endpoint.host.as_str(), endpoint.port)
                    .to_socket_addrs()
                    .ok()
                    .and_then(|mut addrs| addrs.next())
                    .ok_or_else(|| {
                        Problem::new(
                            ENDPOINT_UNRESOLVED,
                            format!("/spec/backends/{i}/endpoints/{j}/address"),
                            "endpoint host could not be resolved",
                        )
                    })?;
                resolved.push(address);
            }
            addresses.push(resolved);
        }
        let route_cursors = config
            .routes
            .iter()
            .map(|r| {
                (
                    r.id.clone(),
                    WeightedCursor::new(r.backend_refs.iter().map(|b| b.weight)),
                )
            })
            .collect();
        let backend_cursors = config
            .backends
            .iter()
            .map(|b| WeightedCursor::new(b.endpoints.iter().map(|e| e.weight)))
            .collect();
        Ok(Self {
            generation,
            config,
            route_cursors,
            backend_cursors,
            addresses,
            cas,
            pool_keys,
            plugins: None,
            policies,
            drain: Arc::new(Drain::default()),
        })
    }

    /// Attaches the plugin set prepared for this configuration
    /// (`PluginSet::prepare`).
    pub fn with_plugins(mut self, plugins: Option<Arc<PluginSet>>) -> Self {
        self.plugins = plugins;
        self
    }

    pub fn plugins(&self) -> Option<&PluginSet> {
        self.plugins.as_deref()
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn config(&self) -> &CompiledConfig {
        &self.config
    }

    pub fn policies(&self) -> &Arc<PolicySet> {
        &self.policies
    }

    pub fn drain(&self) -> &Arc<Drain> {
        &self.drain
    }

    /// Picks a backend by the route's weights, then an endpoint by the
    /// backend's weights. `route` must belong to this snapshot.
    pub fn pick(&self, route: &CompiledRoute) -> Upstream<'_> {
        let backend_ref = &route.backend_refs[self.route_cursors[&route.id].next_index()];
        let index = backend_ref.backend_index;
        let endpoint = self.backend_cursors[index].next_index();
        Upstream {
            backend: &self.config.backends[index],
            address: self.addresses[index][endpoint],
            ca: self.cas[index].as_ref(),
            pool_key: self.pool_keys[index],
        }
    }
}

/// Builds state only for policies a route binds: an unbound JWT policy must
/// not cause JWKS fetches.
fn bound_policies(config: &CompiledConfig) -> Vec<Policy> {
    config
        .native
        .spec
        .policies
        .iter()
        .filter(|p| {
            config
                .routes
                .iter()
                .any(|r| r.policy_ids.iter().any(|id| id == p.id()))
        })
        .cloned()
        .collect()
}

/// One connection-pool group per backend: a deterministic hash of the backend
/// id and its CA certificates, so a reload that changes a backend's trust
/// roots also stops reusing connections verified against the old ones.
fn pool_keys(backends: &[CompiledBackend], cas: &[Option<CaBundle>]) -> Vec<u64> {
    backends
        .iter()
        .zip(cas)
        .map(|(backend, ca)| {
            let mut hasher = DefaultHasher::new();
            backend.id.hash(&mut hasher);
            for cert in ca.iter().flat_map(|bundle| bundle.iter()) {
                cert.to_der().unwrap_or_default().hash(&mut hasher);
            }
            hasher.finish()
        })
        .collect()
}

/// Holder of the active snapshot. Readers never block; publishing is
/// serialised and generations only move forward.
#[derive(Debug)]
pub struct SnapshotStore {
    current: ArcSwap<Snapshot>,
    publish: Mutex<()>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct StaleGeneration {
    pub active: u64,
    pub offered: u64,
}

impl SnapshotStore {
    pub fn new(initial: Snapshot) -> Self {
        Self::new_shared(Arc::new(initial))
    }

    pub fn new_shared(initial: Arc<Snapshot>) -> Self {
        Self {
            current: ArcSwap::new(initial),
            publish: Mutex::new(()),
        }
    }

    pub fn load(&self) -> Arc<Snapshot> {
        self.current.load_full()
    }

    /// Activates `next` if its generation is newer than the active one.
    pub fn publish(&self, next: Snapshot) -> Result<(), StaleGeneration> {
        self.publish_shared(Arc::new(next))
    }

    /// Like `publish`, for a snapshot the caller keeps a handle to.
    pub fn publish_shared(&self, next: Arc<Snapshot>) -> Result<(), StaleGeneration> {
        let _guard = self.publish.lock().unwrap_or_else(|e| e.into_inner());
        let active = self.current.load().generation;
        if next.generation <= active {
            return Err(StaleGeneration {
                active,
                offered: next.generation,
            });
        }
        self.current.store(next);
        Ok(())
    }
}
