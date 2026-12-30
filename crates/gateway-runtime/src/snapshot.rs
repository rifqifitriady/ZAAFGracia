use std::collections::HashMap;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::net::{SocketAddr, ToSocketAddrs};
use std::sync::{Arc, Mutex, OnceLock, Weak};
use std::time::{Duration, Instant};

use arc_swap::ArcSwap;
use gateway_config::{
    BackendProtocol, CompiledActiveHealth, CompiledBackend, CompiledConfig, CompiledEndpoint,
    CompiledRoute, Policy, Problem, SecretBundle, parse_jwks_url,
};
use gateway_policy::registry::credential_registry;
use gateway_policy::{PolicySet, StateReset};

use crate::cache::route::{self as cache_route, RouteCache};
use crate::health::{EndpointState, HealthReset, HealthTicket, ProbeTarget, UpstreamHealth};
use crate::introspection::{Client as IntrospectionClient, IntrospectionSet};
use crate::introspection_http::HttpsTransport;
use crate::lifecycle::Drain;
use crate::plugin_step::PluginSet;
use crate::python_set::PythonSet;
use crate::tls::{CaBundle, backend_cas, read_ca_bundle};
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
    /// Bound Python plugin entries and their clients; `None` when no route
    /// binds one.
    python: Option<Arc<PythonSet>>,
    /// State of every policy bound to a route (JWKS caches, rate-limit
    /// buckets). Owned by the snapshot, never process-global, with one
    /// exception: the credential sets of `api_key` policies live in the
    /// process registry of `gateway-policy`, because a set changes on its own
    /// channel between two generations. This state holds handles to them.
    policies: Arc<PolicySet>,
    /// The introspection clients of this generation: the transports, which
    /// hold the client credentials, and the calls in progress. Bound once after
    /// `prepare`, when the secret bundle is known (`bind_introspection`); a
    /// route that binds an `introspection` policy of a snapshot that was never
    /// bound refuses every request (fail closed).
    introspection: OnceLock<Arc<IntrospectionSet>>,
    /// Upstream health of every backend with `health` (E3); endpoint states
    /// are shared with other generations by key.
    health: UpstreamHealth,
    /// The response cache state of every route, in route order (E4); `None`
    /// for a route that binds no `response_cache` policy.
    cache: Vec<Option<RouteCache>>,
    /// Set by the generation tracker when this generation must drain.
    drain: Arc<Drain>,
}

/// The upstream chosen for one request.
#[derive(Debug)]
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
    /// Passive-health bookkeeping of the chosen endpoint (E3); `None` when
    /// the backend has no `passive` health.
    pub ticket: Option<HealthTicket>,
}

/// No backend of the route has a usable endpoint (spec §4.2 step 4).
#[derive(Debug)]
pub struct NoHealthyUpstream<'a> {
    /// The backend the route's weighted pick chose first (access log).
    pub backend: &'a CompiledBackend,
}

impl Snapshot {
    /// Loads every backend CA bundle and resolves every endpoint once, before
    /// traffic, so the request path never reads files or performs DNS
    /// lookups. Blocking: call at startup only. Errors carry
    /// `TLS_UNAVAILABLE`, `TLS_INVALID` or `ENDPOINT_UNRESOLVED`.
    pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
        let policies = PolicySet::new(&bound_policies(&config))
            .with_credential_sets(&config.native.spec.credential_sets, credential_registry());
        Self::build(config, generation, policies, None, None).map(|(snapshot, _)| snapshot)
    }

    /// Like `prepare`, carrying over the state of unchanged policies from
    /// `previous` (rate-limit buckets, JWKS caches, V6b) and of endpoints
    /// whose health key is unchanged (E3). Returns one `StateReset` per
    /// policy whose settings changed and one `HealthReset` per endpoint
    /// state replaced.
    pub fn prepare_after(
        config: CompiledConfig,
        generation: u64,
        previous: &Snapshot,
    ) -> Result<(Self, Vec<StateReset>, Vec<HealthReset>), Problem> {
        let (policies, resets) =
            PolicySet::carry_over(&bound_policies(&config), Some(previous.policies()));
        let policies = policies
            .with_credential_sets(&config.native.spec.credential_sets, credential_registry());
        let (snapshot, health_resets) = Self::build(
            config,
            generation,
            policies,
            Some(previous.health()),
            Some(&previous.cache),
        )?;
        // A key set that a generation once used and no generation uses now
        // is released; the previous generation still holds its own handles.
        credential_registry().collect();
        Ok((snapshot, resets, health_resets))
    }

    fn build(
        config: CompiledConfig,
        generation: u64,
        policies: PolicySet,
        previous_health: Option<&UpstreamHealth>,
        previous_cache: Option<&[Option<RouteCache>]>,
    ) -> Result<(Self, Vec<HealthReset>), Problem> {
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
        let (health, health_resets) =
            UpstreamHealth::carry_over(&config, &addresses, &pool_keys, previous_health);
        let cache = cache_route::prepare_routes(&config, previous_cache);
        Ok((
            Self {
                generation,
                config,
                route_cursors,
                backend_cursors,
                addresses,
                cas,
                pool_keys,
                plugins: None,
                python: None,
                policies,
                introspection: OnceLock::new(),
                health,
                cache,
                drain: Arc::new(Drain::default()),
            },
            health_resets,
        ))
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

    /// Attaches the Python plugin set prepared for this configuration
    /// (`PythonSet::prepare`).
    pub fn with_python(mut self, python: Option<Arc<PythonSet>>) -> Self {
        self.python = python;
        self
    }

    pub fn python(&self) -> Option<&PythonSet> {
        self.python.as_deref()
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

    /// Builds the introspection clients of the policies a route binds, from the
    /// bundle of this generation: parses each `endpoint`, reads each `ca_file`
    /// (a PEM bundle that replaces the system trust store for that endpoint;
    /// a file that cannot be used is an error, never a fall back to the system
    /// store) and takes the client secret or token out of `secrets`. Blocking
    /// file I/O: call it from the prepare or reload thread, never from the
    /// request path. Errors carry `TLS_UNAVAILABLE`, `TLS_INVALID`,
    /// `SECRET_MISSING` or `INVALID_VALUE` with the pointer of the policy
    /// field.
    ///
    /// A snapshot is bound once, before it is published. Calling this again on a
    /// bound snapshot changes nothing (the first clients stay) and is a
    /// programming error that a debug build stops: a new secret needs a new
    /// snapshot, never a second bind of a published one.
    pub fn bind_introspection(&self, secrets: &SecretBundle) -> Result<(), Problem> {
        debug_assert!(
            self.introspection.get().is_none(),
            "an introspection set is bound once: a new secret needs a new snapshot"
        );
        if self.introspection.get().is_some() {
            return Ok(());
        }
        let mut clients = Vec::new();
        for core in self.policies.introspections() {
            let (i, policy) =
                native_introspection(&self.config.native.spec.policies, core.policy_id())?;
            let pointer = format!("/spec/policies/{i}");
            let url = parse_jwks_url(&policy.endpoint).ok_or_else(|| {
                Problem::new(
                    gateway_config::codes::INVALID_VALUE,
                    format!("{pointer}/endpoint"),
                    "endpoint is not an https URL with a DNS host",
                )
            })?;
            let ca = match &policy.ca_file {
                None => None,
                Some(ca_file) => Some(read_ca_bundle(ca_file, &format!("{pointer}/ca_file"))?),
            };
            let (name, reference) = policy.secret_refs().into_iter().next().ok_or_else(|| {
                Problem::new(
                    gateway_config::codes::INVALID_VALUE,
                    format!("{pointer}/client_auth"),
                    "client_auth names no secret",
                )
            })?;
            let secret = secrets.get(reference).ok_or_else(|| {
                Problem::new(
                    gateway_config::SECRET_MISSING,
                    format!("{pointer}/client_auth/{name}"),
                    "the secret this reference names is not in the bundle",
                )
            })?;
            let transport = HttpsTransport::new(policy, url, ca, secret.value.expose(), &pointer)?;
            clients.push(IntrospectionClient::new(core, Arc::new(transport)));
        }
        self.install_introspection(IntrospectionSet::new(clients));
        Ok(())
    }

    /// Installs the clients of this generation; the first set stays.
    pub(crate) fn install_introspection(&self, set: IntrospectionSet) {
        let _ = self.introspection.set(Arc::new(set));
    }

    /// The introspection clients, once bound.
    pub fn introspection(&self) -> Option<&Arc<IntrospectionSet>> {
        self.introspection.get()
    }

    pub fn health(&self) -> &UpstreamHealth {
        &self.health
    }

    /// The cache state of route `index`, when it binds a `response_cache` policy.
    pub(crate) fn cache(&self, index: usize) -> Option<&RouteCache> {
        self.cache.get(index).and_then(Option::as_ref)
    }

    /// The probe target of every endpoint with `active` health, its state
    /// held weakly, for `HealthProbes::add` once this generation is
    /// published (spec §3, §6). A carried-over state already has its task
    /// and is ignored there.
    pub fn probe_targets(&self) -> Vec<(Weak<EndpointState>, ProbeTarget)> {
        let mut targets = Vec::new();
        for (b, backend) in self.config.backends.iter().enumerate() {
            let (Some(active), Some(selector)) = (
                backend.health.as_ref().and_then(|h| h.active.as_ref()),
                self.health.backend(b),
            ) else {
                continue;
            };
            for (j, state) in selector.states().iter().enumerate() {
                targets.push((
                    Arc::downgrade(state),
                    ProbeTarget {
                        backend: backend.id.clone(),
                        address: self.addresses[b][j],
                        server_name: backend.tls.as_ref().map(|t| t.server_name.clone()),
                        ca: self.cas[b].clone(),
                        http2: backend.protocol == BackendProtocol::Http2,
                        path: active.path.clone(),
                        host: probe_host(active, backend, &backend.endpoints[j]),
                        status: (active.status_min, active.status_max),
                        interval: Duration::from_millis(active.interval_ms),
                        timeout: Duration::from_millis(active.timeout_ms),
                    },
                ));
            }
        }
        targets
    }

    pub fn drain(&self) -> &Arc<Drain> {
        &self.drain
    }

    /// Picks a backend by the route's weights, then an endpoint of it. A
    /// backend whose `health` leaves no usable or admittable endpoint is
    /// skipped (spec §4.2 step 4; selection before any upstream I/O, not a
    /// retry). `Err` only when no backend of the route has one. `route` must
    /// belong to this snapshot.
    ///
    /// When the route's first pick is skipped, the set of backends it may
    /// fall back to is built once: every other backend without `health` or
    /// with `HealthSelector::available`. One draw from that set, with the
    /// weights renormalised over it on that set's own rotation
    /// (`WeightedCursor::next_index_among`), chooses the backend. While
    /// health is stable every fallback draws from the same set, so the
    /// shares are exact. Only if the drawn backend lost its last endpoint
    /// in between (a race) is it removed and the draw repeated. Each backend
    /// is tried at most once (`backend_refs` never repeats a backend; the
    /// set is keyed by backend anyway).
    pub fn pick(&self, route: &CompiledRoute) -> Result<Upstream<'_>, NoHealthyUpstream<'_>> {
        // The clock is read only for a backend with `health`.
        let mut now = None;
        let cursor = &self.route_cursors[&route.id];
        let first = route.backend_refs[cursor.next_index()].backend_index;
        if let Some(upstream) = self.pick_backend(first, &mut now) {
            return Ok(upstream);
        }
        let at = *now.get_or_insert_with(Instant::now);
        let mut allowed: Vec<bool> = route
            .backend_refs
            .iter()
            .map(|r| {
                r.backend_index != first
                    && self
                        .health
                        .backend(r.backend_index)
                        .is_none_or(|selector| selector.available(at))
            })
            .collect();
        while let Some(i) = cursor.next_index_among(&allowed) {
            let index = route.backend_refs[i].backend_index;
            if let Some(upstream) = self.pick_backend(index, &mut now) {
                return Ok(upstream);
            }
            for (flag, r) in allowed.iter_mut().zip(&route.backend_refs) {
                if r.backend_index == index {
                    *flag = false;
                }
            }
        }
        Err(NoHealthyUpstream {
            backend: &self.config.backends[first],
        })
    }

    /// An endpoint of backend `index`: by its weights without `health`, or
    /// through its `HealthSelector` at `now` (read on first use).
    fn pick_backend(&self, index: usize, now: &mut Option<Instant>) -> Option<Upstream<'_>> {
        let (endpoint, ticket) = match self.health.backend(index) {
            None => (self.backend_cursors[index].next_index(), None),
            Some(selector) => {
                let chosen = selector.pick(*now.get_or_insert_with(Instant::now))?;
                (chosen.index, chosen.ticket)
            }
        };
        Some(Upstream {
            backend: &self.config.backends[index],
            address: self.addresses[index][endpoint],
            ca: self.cas[index].as_ref(),
            pool_key: self.pool_keys[index],
            ticket,
        })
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

/// `Host` of an HTTP probe (spec §4.4): `active.host`, else the TLS
/// `server_name`, else the endpoint's `host:port` as written.
fn probe_host(
    active: &CompiledActiveHealth,
    backend: &CompiledBackend,
    endpoint: &CompiledEndpoint,
) -> String {
    active
        .host
        .clone()
        .or_else(|| backend.tls.as_ref().map(|t| t.server_name.clone()))
        .unwrap_or_else(|| endpoint.address.clone())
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
        cache_route::publish(initial.config(), &initial.cache);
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
        cache_route::publish(next.config(), &next.cache);
        self.current.store(next);
        Ok(())
    }
}

/// The document entry (index and policy) of the introspection policy `id`. A
/// policy the compiled set holds always has one; if that ever stops being true
/// the bind fails, so a reload is refused with a pointer and never published
/// with a route that answers 503 to every request.
fn native_introspection<'a>(
    policies: &'a [Policy],
    id: &str,
) -> Result<(usize, &'a gateway_config::IntrospectionPolicy), Problem> {
    policies
        .iter()
        .enumerate()
        .find_map(|(i, p)| match p {
            Policy::Introspection(p) if p.id == id => Some((i, p)),
            _ => None,
        })
        .ok_or_else(|| {
            Problem::new(
                gateway_config::codes::INVALID_VALUE,
                "/spec/policies",
                "an introspection policy of the compiled set has no entry in the document",
            )
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, Secret, SecretEntry, compile_config, parse_config};
    use serde_json::{Value, json};

    /// The minimal example with its route behind an introspection policy
    /// `idp`; `extra` is merged into the policy.
    fn config(extra: Value) -> CompiledConfig {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        let mut policy = json!({
            "id": "idp", "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
            "issuer": "https://idp.example.test", "audience": "orders",
            "client_auth": {"type": "client_secret_basic", "client_id": "gateway",
                            "client_secret_ref": "idp-client-secret"},
            "allow_any_authenticated": true
        });
        for (key, value) in extra.as_object().unwrap() {
            policy[key] = value.clone();
        }
        doc["spec"]["policies"] = json!([policy]);
        doc["spec"]["routes"][0]["policy_ids"] = json!(["idp"]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn bundle(value: &[u8]) -> SecretBundle {
        SecretBundle::from_entries(vec![SecretEntry {
            id: "idp-client-secret".into(),
            version: "1".into(),
            media_type: "text/plain".into(),
            sha256: openssl::sha::sha256(value),
            value: Secret::new(value.to_vec()),
        }])
        .unwrap()
    }

    fn certificate_pem() -> Vec<u8> {
        use openssl::asn1::Asn1Time;
        use openssl::ec::{EcGroup, EcKey};
        use openssl::hash::MessageDigest;
        use openssl::nid::Nid;
        use openssl::pkey::PKey;
        use openssl::x509::{X509Builder, X509NameBuilder};
        let group = EcGroup::from_curve_name(Nid::X9_62_PRIME256V1).unwrap();
        let key = PKey::from_ec_key(EcKey::generate(&group).unwrap()).unwrap();
        let mut name = X509NameBuilder::new().unwrap();
        name.append_entry_by_text("CN", "idp.example.test").unwrap();
        let name = name.build();
        let mut builder = X509Builder::new().unwrap();
        builder.set_version(2).unwrap();
        builder.set_subject_name(&name).unwrap();
        builder.set_issuer_name(&name).unwrap();
        builder.set_pubkey(&key).unwrap();
        builder
            .set_not_before(&Asn1Time::days_from_now(0).unwrap())
            .unwrap();
        builder
            .set_not_after(&Asn1Time::days_from_now(1).unwrap())
            .unwrap();
        builder.sign(&key, MessageDigest::sha256()).unwrap();
        builder.build().to_pem().unwrap()
    }

    fn scratch(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("zaaf-snapshot-{name}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn problem(result: Result<(), Problem>) -> (&'static str, String) {
        let problem = result.unwrap_err();
        (problem.code, problem.pointer)
    }

    #[test]
    fn a_snapshot_has_no_introspection_clients_until_they_are_bound() {
        let snapshot = Snapshot::prepare(config(json!({})), 1).unwrap();
        assert!(snapshot.introspection().is_none());
        snapshot
            .bind_introspection(&bundle(b"s3cret-value"))
            .unwrap();
        let set = snapshot.introspection().expect("bound");
        assert_eq!(set.len(), 1);
        let route = &snapshot.config().routes[0];
        assert!(
            set.for_route(snapshot.policies(), &route.policy_ids)
                .is_some()
        );
    }

    #[cfg(debug_assertions)]
    #[test]
    #[should_panic(expected = "bound once")]
    fn binding_a_bound_snapshot_again_is_stopped_in_a_debug_build() {
        let snapshot = Snapshot::prepare(config(json!({})), 1).unwrap();
        snapshot
            .bind_introspection(&bundle(b"s3cret-value"))
            .unwrap();
        let _ = snapshot.bind_introspection(&bundle(b"another-secret"));
    }

    #[cfg(not(debug_assertions))]
    #[test]
    fn binding_twice_keeps_the_first_clients() {
        let snapshot = Snapshot::prepare(config(json!({})), 1).unwrap();
        snapshot
            .bind_introspection(&bundle(b"s3cret-value"))
            .unwrap();
        let first = Arc::as_ptr(snapshot.introspection().unwrap());
        // The second bundle lacks the secret: it is not even looked at.
        snapshot.bind_introspection(&SecretBundle::empty()).unwrap();
        assert_eq!(Arc::as_ptr(snapshot.introspection().unwrap()), first);
    }

    #[test]
    fn a_compiled_policy_without_a_document_entry_refuses_the_bind() {
        // The compiled set and the document agree today; if they ever stop agreeing the
        // bind must fail, never skip the policy and leave its route answering 503.
        let error = native_introspection(&[], "idp").unwrap_err();
        assert_eq!(
            (error.code, error.pointer.as_str()),
            (gateway_config::codes::INVALID_VALUE, "/spec/policies")
        );
        let snapshot = Snapshot::prepare(config(json!({})), 1).unwrap();
        let (i, policy) =
            native_introspection(&snapshot.config().native.spec.policies, "idp").unwrap();
        assert_eq!((i, policy.id.as_str()), (0, "idp"));
        assert!(native_introspection(&snapshot.config().native.spec.policies, "other").is_err());
    }

    #[test]
    fn a_secret_the_bundle_lacks_refuses_the_bind_and_leaves_the_snapshot_unbound() {
        let snapshot = Snapshot::prepare(config(json!({})), 1).unwrap();
        assert_eq!(
            problem(snapshot.bind_introspection(&SecretBundle::empty())),
            (
                gateway_config::SECRET_MISSING,
                "/spec/policies/0/client_auth/client_secret_ref".to_string()
            )
        );
        assert!(snapshot.introspection().is_none());
    }

    #[test]
    fn a_credential_that_cannot_be_a_header_value_refuses_the_bind() {
        let doc = json!({"client_auth": {"type": "bearer", "token_ref": "idp-client-secret"}});
        let snapshot = Snapshot::prepare(config(doc), 1).unwrap();
        let problem = problem(snapshot.bind_introspection(&bundle(b"has a space")));
        assert_eq!(
            problem,
            (
                gateway_config::codes::INVALID_VALUE,
                "/spec/policies/0/client_auth".to_string()
            )
        );
        assert!(snapshot.introspection().is_none());
    }

    #[test]
    fn a_ca_file_that_cannot_be_used_refuses_the_bind_and_never_falls_back_to_the_system_store() {
        let dir = scratch("ca");
        let missing = dir.join("missing.pem");
        let snapshot =
            Snapshot::prepare(config(json!({"ca_file": missing.to_str().unwrap()})), 1).unwrap();
        assert_eq!(
            problem(snapshot.bind_introspection(&bundle(b"s3cret-value"))),
            (
                crate::tls::TLS_UNAVAILABLE,
                "/spec/policies/0/ca_file".to_string()
            )
        );
        assert!(snapshot.introspection().is_none());

        let junk = dir.join("junk.pem");
        std::fs::write(&junk, b"not pem").unwrap();
        let snapshot =
            Snapshot::prepare(config(json!({"ca_file": junk.to_str().unwrap()})), 1).unwrap();
        assert_eq!(
            problem(snapshot.bind_introspection(&bundle(b"s3cret-value"))),
            (
                crate::tls::TLS_INVALID,
                "/spec/policies/0/ca_file".to_string()
            )
        );
        assert!(snapshot.introspection().is_none());

        let good = dir.join("ca.pem");
        std::fs::write(&good, certificate_pem()).unwrap();
        let snapshot =
            Snapshot::prepare(config(json!({"ca_file": good.to_str().unwrap()})), 1).unwrap();
        snapshot
            .bind_introspection(&bundle(b"s3cret-value"))
            .unwrap();
        assert_eq!(snapshot.introspection().map(|set| set.len()), Some(1));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_policy_no_route_binds_is_not_built() {
        let mut config = config(json!({}));
        for route in &mut config.routes {
            route.policy_ids.clear();
        }
        let snapshot = Snapshot::prepare(config, 1).unwrap();
        // Its secret is not in the bundle, and nothing asks for it.
        snapshot.bind_introspection(&SecretBundle::empty()).unwrap();
        assert_eq!(snapshot.introspection().map(|set| set.len()), Some(0));
    }
}
