use std::collections::HashMap;
use std::net::{SocketAddr, ToSocketAddrs};
use std::sync::{Arc, Mutex};

use arc_swap::ArcSwap;
use gateway_config::{CompiledBackend, CompiledConfig, CompiledRoute, Problem};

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
}

/// The upstream chosen for one request.
#[derive(Debug, Clone, Copy)]
pub struct Upstream<'a> {
    pub backend: &'a CompiledBackend,
    pub address: SocketAddr,
    /// The backend's `ca_file` bundle; `None` means the system trust store.
    pub ca: Option<&'a CaBundle>,
}

impl Snapshot {
    /// Loads every backend CA bundle and resolves every endpoint once, before
    /// traffic, so the request path never reads files or performs DNS
    /// lookups. Blocking: call at startup only. Errors carry
    /// `TLS_UNAVAILABLE`, `TLS_INVALID` or `ENDPOINT_UNRESOLVED`.
    pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
        let cas = backend_cas(&config.backends)?;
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
        })
    }

    pub fn generation(&self) -> u64 {
        self.generation
    }

    pub fn config(&self) -> &CompiledConfig {
        &self.config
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
        }
    }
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
        Self {
            current: ArcSwap::from_pointee(initial),
            publish: Mutex::new(()),
        }
    }

    pub fn load(&self) -> Arc<Snapshot> {
        self.current.load_full()
    }

    /// Activates `next` if its generation is newer than the active one.
    pub fn publish(&self, next: Snapshot) -> Result<(), StaleGeneration> {
        let _guard = self.publish.lock().unwrap_or_else(|e| e.into_inner());
        let active = self.current.load().generation;
        if next.generation <= active {
            return Err(StaleGeneration {
                active,
                offered: next.generation,
            });
        }
        self.current.store(Arc::new(next));
        Ok(())
    }
}
