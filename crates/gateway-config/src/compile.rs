//! Semantic compilation: resolves references, validates addresses and match
//! predicates, and precomputes the deterministic route precedence order.

use std::collections::{HashMap, HashSet};
use std::net::{IpAddr, Ipv6Addr, SocketAddr};
use std::sync::Arc;

use crate::api_key;
use crate::authorization;
use crate::cidr::{Cidr, CidrSet};
use crate::client_auth::{self, CompiledClientAuth};
use crate::cors::{CompiledCors, compile_cors};
use crate::error::{ConfigError, Problem, codes};
use crate::filters::{CompiledFilters, compile_filters};
use crate::model::*;
use crate::python_plugin::{
    CompiledPluginServer, CompiledPythonPlugin, check_owned_conflicts, compile_python_plugin,
    compile_server,
};
use crate::response_cache::{
    self, CompiledCache, CompiledCacheStore, compile_policy, compile_store,
};

/// Where a configuration document comes from. It decides which rules the
/// document must satisfy: only the Kubernetes source may send an empty route
/// and backend table, because a Gateway without routes is a valid state there.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum ConfigSource {
    /// A file read by `gatewayd serve --config`.
    #[default]
    Standalone,
    /// A snapshot from the control plane through a managed node.
    Managed,
    /// A snapshot from the Kubernetes controller through a managed node.
    Kubernetes,
}

/// Inputs that change how a configuration compiles. Standalone file mode is
/// the default; managed and Kubernetes contexts name the source of a snapshot.
#[derive(Debug, Clone, Default)]
pub struct CompileContext {
    source: ConfigSource,
}

impl CompileContext {
    pub fn standalone() -> Self {
        Self::default()
    }

    pub fn managed() -> Self {
        Self {
            source: ConfigSource::Managed,
        }
    }

    pub fn kubernetes() -> Self {
        Self {
            source: ConfigSource::Kubernetes,
        }
    }

    pub fn source(&self) -> ConfigSource {
        self.source
    }

    /// Whether `spec.routes` and `spec.backends` may be empty. Only the
    /// Kubernetes source may send an empty table: a Gateway whose routes are
    /// not attached yet is served as listeners that answer 404.
    pub fn allows_empty_tables(&self) -> bool {
        self.source == ConfigSource::Kubernetes
    }
}

#[derive(Debug, Clone)]
pub struct CompiledConfig {
    pub name: String,
    /// The validated source document, kept for capability checks and limits.
    pub native: NativeConfig,
    pub listeners: Vec<CompiledListener>,
    pub backends: Vec<CompiledBackend>,
    pub routes: Vec<CompiledRoute>,
    /// `(route index, match index)` pairs, highest precedence first:
    /// Exact before PathPrefix, then longer path, then more header and
    /// query predicates, then configuration order. `select_route` walks it.
    pub order: Vec<(usize, usize)>,
    /// `spec.plugin_servers`, defaults resolved, in document order (C4).
    pub plugin_servers: Vec<CompiledPluginServer>,
    /// The Python entries of `spec.plugins`, defaults resolved, in document
    /// order (C4). A route's `plugin_ids` mixes Lua and Python ids: look an
    /// id up with `python_plugin`.
    pub python_plugins: Vec<CompiledPythonPlugin>,
    /// `spec.response_cache_store`, defaults resolved (E4).
    pub cache_store: Option<CompiledCacheStore>,
}

impl CompiledConfig {
    /// The Python entry with this plugin id; `None` for a Lua entry or an
    /// unknown id.
    pub fn python_plugin(&self, id: &str) -> Option<&CompiledPythonPlugin> {
        self.python_plugins.iter().find(|p| p.id == id)
    }

    /// The plugin server with this id.
    pub fn plugin_server(&self, id: &str) -> Option<&CompiledPluginServer> {
        self.plugin_servers.iter().find(|s| s.id == id)
    }
}

#[derive(Debug, Clone)]
pub struct CompiledListener {
    pub id: String,
    pub address: SocketAddr,
    pub protocol: ListenerProtocol,
    pub http2: bool,
    /// Certificate and key file paths; `Some` exactly when `protocol` is HTTPS.
    pub tls: Option<ListenerTls>,
    /// `client_ip` with its defaults resolved (E1a); `None`: the TCP peer
    /// is the client.
    pub client_ip: Option<CompiledClientIp>,
    /// `client_auth` with its defaults resolved; `None`: the listener
    /// asks for no client certificate.
    pub client_auth: Option<CompiledClientAuth>,
}

/// Resolved `listeners[].client_ip` (E1a).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledClientIp {
    pub trusted: CidrSet,
    pub header: ForwardedHeader,
    /// 1 to 10.
    pub max_hops: u8,
}

/// A compiled `ip_access` policy (E1a).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledIpAccess {
    pub id: String,
    pub allow: CidrSet,
    pub deny: CidrSet,
}

impl CompiledIpAccess {
    /// Whether the policy admits `client` (spec §2.6): deny wins, then a
    /// non-empty `allow` must hold the client. `fallback` marks a client
    /// that is the trusted peer itself because its forwarding chain could
    /// not be used; like a request without a client IP (non-IP socket), it
    /// is refused by every policy, deny-only included.
    pub fn admits(&self, client: Option<IpAddr>, fallback: bool) -> bool {
        match client {
            Some(client) if !fallback => {
                !self.deny.contains(client)
                    && (self.allow.is_empty() || self.allow.contains(client))
            }
            _ => false,
        }
    }
}

#[derive(Debug, Clone)]
pub struct CompiledBackend {
    pub id: String,
    pub protocol: BackendProtocol,
    /// `Some` when `tls.enabled` is true.
    pub tls: Option<CompiledBackendTls>,
    pub endpoints: Vec<CompiledEndpoint>,
    /// `health` with every default resolved (E3); `None` without it.
    pub health: Option<CompiledHealth>,
}

/// How to reach a backend over TLS. Certificate and hostname verification
/// are always on; there is no way to turn them off.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledBackendTls {
    /// SNI and the name the certificate must match. Lowercase DNS name.
    pub server_name: String,
    /// PEM bundle of trusted CAs; `None` means the system trust store.
    pub ca_file: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledEndpoint {
    /// `address` exactly as written in the document (E3 keys, metric
    /// labels and the default probe `Host` use it).
    pub address: String,
    /// Hostname, IPv4 literal, or IPv6 literal without brackets.
    pub host: String,
    pub port: u16,
    pub weight: u64,
}

impl CompiledEndpoint {
    /// `host:port`, with brackets around IPv6 literals.
    pub fn authority(&self) -> String {
        if self.host.contains(':') {
            format!("[{}]:{}", self.host, self.port)
        } else {
            format!("{}:{}", self.host, self.port)
        }
    }
}

/// Resolved `backends[].health` (E3): every default applied, `host`
/// lowercased. Part of the endpoint key that carries health state across
/// reloads, hence `Hash`.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledHealth {
    pub active: Option<CompiledActiveHealth>,
    pub passive: Option<CompiledPassiveHealth>,
    /// 0 to 100.
    pub max_ejected_percent: u8,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledActiveHealth {
    pub interval_ms: u64,
    pub timeout_ms: u64,
    pub healthy_threshold: u32,
    pub unhealthy_threshold: u32,
    /// `Some`: HTTP probe `GET path`; `None`: TCP (and TLS) connect probe.
    pub path: Option<String>,
    pub status_min: u16,
    pub status_max: u16,
    /// Lowercased `active.host`; `None` uses the default `Host` (spec §4.4).
    pub host: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct CompiledPassiveHealth {
    pub consecutive_failures: u32,
    pub ejection_ms: u64,
    pub max_ejection_ms: u64,
    pub half_open_requests: u32,
}

#[derive(Debug, Clone)]
pub struct CompiledRoute {
    pub id: String,
    pub listener_id: String,
    /// Lowercase, without ports.
    pub hostnames: Vec<String>,
    pub matches: Vec<CompiledMatch>,
    pub backend_refs: Vec<CompiledBackendRef>,
    pub policy_ids: Vec<String>,
    pub plugin_ids: Vec<String>,
    pub total_timeout_ms: Option<u64>,
    pub max_body_bytes: Option<u64>,
    /// The `ip_access` policies the route binds, in `policy_ids` order.
    pub ip_access: Vec<Arc<CompiledIpAccess>>,
    /// The route's `cors` policy (at most one).
    pub cors: Option<Arc<CompiledCors>>,
    /// `None` when the route has no `filters` (E1b).
    pub filters: Option<CompiledFilters>,
    /// The route's `response_cache` policy (at most one; E4).
    pub cache: Option<Arc<CompiledCache>>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledBackendRef {
    pub backend_index: usize,
    pub backend_id: String,
    pub weight: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledMatch {
    pub path: PathRule,
    pub methods: Vec<Method>,
    /// Lowercase header name and exact value.
    pub headers: Vec<(String, String)>,
    /// Raw (percent-encoded) query name and value.
    pub query: Vec<(String, String)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PathRule {
    Exact(String),
    /// Normalised without a trailing slash, except the root prefix `/`.
    Prefix(String),
}

impl PathRule {
    fn rank(&self) -> (u8, usize) {
        match self {
            PathRule::Exact(p) => (1, p.len()),
            PathRule::Prefix(p) => (0, p.len()),
        }
    }
}

/// Compiles a parsed configuration. Collects every semantic problem rather
/// than stopping at the first one.
pub fn compile_config(
    config: NativeConfig,
    _context: &CompileContext,
) -> Result<CompiledConfig, ConfigError> {
    let mut problems = Vec::new();
    let spec = &config.spec;

    let listener_ids = unique_ids(
        spec.listeners.iter().map(|l| l.id.as_str()),
        "/spec/listeners",
        &mut problems,
    );
    let backend_ids = unique_ids(
        spec.backends.iter().map(|b| b.id.as_str()),
        "/spec/backends",
        &mut problems,
    );
    unique_ids(
        spec.routes.iter().map(|r| r.id.as_str()),
        "/spec/routes",
        &mut problems,
    );
    let policy_ids = unique_ids(
        spec.policies.iter().map(Policy::id),
        "/spec/policies",
        &mut problems,
    );
    let plugin_ids = unique_ids(
        spec.plugins.iter().map(Plugin::id),
        "/spec/plugins",
        &mut problems,
    );
    let server_ids = unique_ids(
        spec.plugin_servers.iter().map(|s| s.id.as_str()),
        "/spec/plugin_servers",
        &mut problems,
    );

    let mut listeners = Vec::new();
    let mut bound: HashSet<SocketAddr> = HashSet::new();
    for (i, l) in spec.listeners.iter().enumerate() {
        problems.extend(client_auth::check_protocol(i, l));
        let pointer = format!("/spec/listeners/{i}/address");
        match l.address.parse::<SocketAddr>() {
            Ok(address) if address.port() == 0 => problems.push(Problem::new(
                codes::INVALID_ADDRESS,
                pointer,
                "listener port must be between 1 and 65535",
            )),
            Ok(address) => {
                if !bound.insert(address) {
                    problems.push(Problem::new(
                        codes::ADDRESS_CONFLICT,
                        pointer,
                        "another listener already binds this address",
                    ));
                }
                listeners.push(CompiledListener {
                    id: l.id.clone(),
                    address,
                    protocol: l.protocol,
                    http2: l.http2,
                    tls: match l.protocol {
                        ListenerProtocol::Https => l.tls.clone(),
                        ListenerProtocol::Http => None,
                    },
                    client_ip: l.client_ip.as_ref().map(|c| {
                        compile_client_ip(
                            c,
                            &format!("/spec/listeners/{i}/client_ip"),
                            &mut problems,
                        )
                    }),
                    client_auth: l
                        .client_auth
                        .as_ref()
                        .and_then(CompiledClientAuth::from_config),
                });
            }
            Err(_) => problems.push(Problem::new(
                codes::INVALID_ADDRESS,
                pointer,
                "listener address must be an IP literal and port, for example 127.0.0.1:8080",
            )),
        }
    }

    let mut backends = Vec::new();
    for (i, b) in spec.backends.iter().enumerate() {
        let mut endpoints = Vec::new();
        for (j, e) in b.endpoints.iter().enumerate() {
            match parse_host_port(&e.address) {
                Some((host, port)) => endpoints.push(CompiledEndpoint {
                    address: e.address.clone(),
                    host,
                    port,
                    weight: e.weight,
                }),
                None => problems.push(Problem::new(
                    codes::INVALID_ADDRESS,
                    format!("/spec/backends/{i}/endpoints/{j}/address"),
                    "endpoint address must be host:port with a port between 1 and 65535",
                )),
            }
        }
        let tls = match b.tls.server_name.as_deref() {
            Some(name) if b.tls.enabled => match normalise_sni(name) {
                Ok(server_name) => Some(CompiledBackendTls {
                    server_name,
                    ca_file: b.tls.ca_file.clone(),
                }),
                Err(_) => {
                    problems.push(Problem::new(
                        codes::INVALID_HOSTNAME,
                        format!("/spec/backends/{i}/tls/server_name"),
                        "server_name must be a DNS name without a port or wildcard",
                    ));
                    None
                }
            },
            // `parse_config` already requires server_name when TLS is enabled.
            _ => None,
        };
        let health = b
            .health
            .as_ref()
            .map(|h| compile_health(h, &format!("/spec/backends/{i}/health"), &mut problems));
        backends.push(CompiledBackend {
            id: b.id.clone(),
            protocol: b.protocol,
            tls,
            endpoints,
            health,
        });
    }

    // `ip_access` and `cors` policies compile once and are shared by the
    // routes that bind them.
    let mut ip_policies: HashMap<&str, Arc<CompiledIpAccess>> = HashMap::new();
    let mut cors_policies: HashMap<&str, Arc<CompiledCors>> = HashMap::new();
    for (i, policy) in spec.policies.iter().enumerate() {
        let p = format!("/spec/policies/{i}");
        match policy {
            Policy::IpAccess(a) => {
                let compiled = CompiledIpAccess {
                    id: a.id.clone(),
                    allow: cidr_set(&a.allow, &format!("{p}/allow"), &mut problems),
                    deny: cidr_set(&a.deny, &format!("{p}/deny"), &mut problems),
                };
                ip_policies.insert(&a.id, Arc::new(compiled));
            }
            Policy::Cors(c) => {
                cors_policies.insert(&c.id, Arc::new(compile_cors(c, &p, &mut problems)));
            }
            Policy::Authorization(a) => authorization::check_values(i, a, &mut problems),
            Policy::LocalRateLimit(_)
            | Policy::Jwt(_)
            | Policy::ResponseCache(_)
            | Policy::ApiKey(_)
            | Policy::ClientCert(_)
            | Policy::Introspection(_) => {}
        }
    }
    let cache_store = spec.response_cache_store.as_ref().map(compile_store);
    response_cache::check(spec, cache_store.as_ref(), &policy_ids, &mut problems);

    // Plugin servers and the Python entries that use them (C4).
    let mut plugin_servers = Vec::new();
    let mut sockets: HashSet<&str> = HashSet::new();
    for (i, server) in spec.plugin_servers.iter().enumerate() {
        if !sockets.insert(server.socket_path.as_str()) {
            problems.push(Problem::new(
                codes::ADDRESS_CONFLICT,
                format!("/spec/plugin_servers/{i}/socket_path"),
                "another plugin server already uses this socket path",
            ));
        } else if server.socket_path == spec.admin.socket_path {
            // The gateway would otherwise dial its own admin socket as a plugin server.
            problems.push(Problem::new(
                codes::ADDRESS_CONFLICT,
                format!("/spec/plugin_servers/{i}/socket_path"),
                "the admin API already uses this socket path",
            ));
        }
        plugin_servers.push(compile_server(server));
    }
    let mut python_plugins = Vec::new();
    for (i, plugin) in spec.plugins.iter().enumerate() {
        let Plugin::Python(python) = plugin else {
            continue;
        };
        let p = format!("/spec/plugins/{i}");
        match server_ids.get(python.server.as_str()) {
            Some(&server_index) => {
                python_plugins.push(compile_python_plugin(
                    python,
                    server_index,
                    &p,
                    &mut problems,
                ));
            }
            None => problems.push(unknown_reference(format!("{p}/server"), "plugin server")),
        }
    }

    let mut routes = Vec::new();
    for (i, r) in spec.routes.iter().enumerate() {
        let p = format!("/spec/routes/{i}");
        if !listener_ids.contains_key(r.listener_id.as_str()) {
            problems.push(unknown_reference(format!("{p}/listener_id"), "listener"));
        }
        let mut hostnames = Vec::new();
        for (j, h) in r.hostnames.iter().enumerate() {
            match normalise_route_hostname(h) {
                Ok(h) => hostnames.push(h),
                Err(message) => problems.push(Problem::new(
                    codes::INVALID_HOSTNAME,
                    format!("{p}/hostnames/{j}"),
                    message,
                )),
            }
        }
        let mut matches = Vec::new();
        for (j, m) in r.matches.iter().enumerate() {
            matches.push(compile_match(m, &format!("{p}/matches/{j}"), &mut problems));
        }
        let mut backend_refs: Vec<CompiledBackendRef> = Vec::new();
        for (j, b) in r.action.backend_refs.iter().enumerate() {
            let pointer = format!("{p}/action/backend_refs/{j}/backend_id");
            match backend_ids.get(b.backend_id.as_str()) {
                // A route tries each backend at most once per request (E3),
                // so a repeated backend is refused, not merged.
                Some(&backend_index)
                    if backend_refs
                        .iter()
                        .any(|r| r.backend_index == backend_index) =>
                {
                    problems.push(Problem::new(
                        codes::DUPLICATE_REFERENCE,
                        pointer,
                        "backend is listed more than once",
                    ))
                }
                Some(&backend_index) => backend_refs.push(CompiledBackendRef {
                    backend_index,
                    backend_id: b.backend_id.clone(),
                    weight: b.weight,
                }),
                None => problems.push(unknown_reference(pointer, "backend")),
            }
        }
        check_refs(
            &r.policy_ids,
            &policy_ids,
            &format!("{p}/policy_ids"),
            "policy",
            &mut problems,
        );
        check_refs(
            &r.plugin_ids,
            &plugin_ids,
            &format!("{p}/plugin_ids"),
            "plugin",
            &mut problems,
        );
        routes.push(CompiledRoute {
            id: r.id.clone(),
            listener_id: r.listener_id.clone(),
            hostnames,
            matches,
            backend_refs,
            policy_ids: r.policy_ids.clone(),
            plugin_ids: r.plugin_ids.clone(),
            total_timeout_ms: r.total_timeout_ms,
            max_body_bytes: r.max_body_bytes,
            ip_access: dedup_ids(&r.policy_ids)
                .filter_map(|id| ip_policies.get(id).cloned())
                .collect(),
            cors: dedup_ids(&r.policy_ids).find_map(|id| cors_policies.get(id).cloned()),
            filters: compile_filters(r, &p, &mut problems),
            cache: dedup_ids(&r.policy_ids).find_map(|id| {
                let &index = policy_ids.get(id)?;
                let Policy::ResponseCache(policy) = &spec.policies[index] else {
                    return None;
                };
                let binds_cors = dedup_ids(&r.policy_ids).any(|other| {
                    policy_ids
                        .get(other)
                        .is_some_and(|&k| matches!(spec.policies[k], Policy::Cors(_)))
                });
                // The headers that carry an API key on this route: a request
                // with one is never answered from, or stored in, the cache.
                let credential_headers = dedup_ids(&r.policy_ids)
                    .filter_map(|other| match &spec.policies[*policy_ids.get(other)?] {
                        Policy::ApiKey(key) => Some(key.header_name().to_ascii_lowercase()),
                        _ => None,
                    })
                    .collect();
                Some(Arc::new(compile_policy(
                    policy,
                    binds_cors,
                    credential_headers,
                )))
            }),
        });
    }

    for (i, policy) in spec.policies.iter().enumerate() {
        if let Policy::Jwt(jwt) = policy
            && parse_jwks_url(&jwt.jwks_url).is_none()
        {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("/spec/policies/{i}/jwks_url"),
                "jwks_url must be an https URL with a DNS host name, an optional port, and no user info or fragment",
            ));
        }
        // The endpoint follows the rules of `jwks_url` (spec 6.3): no IP literal, no user
        // info, no fragment. It is never derived from a request.
        if let Policy::Introspection(introspection) = policy
            && parse_jwks_url(&introspection.endpoint).is_none()
        {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("/spec/policies/{i}/endpoint"),
                "endpoint must be an https URL with a DNS host name, an optional port, and no user info or fragment",
            ));
        }
    }
    for (i, r) in spec.routes.iter().enumerate() {
        check_policy_binding(r, i, spec, &policy_ids, &mut problems);
    }
    api_key::check_policies(spec, &mut problems);
    api_key::check_route_filters(spec, &policy_ids, &mut problems);
    authorization::check_bindings(spec, &policy_ids, &mut problems);

    // `plugin_root` and `lua_executor` serve Lua bundles only; a document
    // whose plugins are all Python needs neither (C4).
    if spec.plugins.iter().any(|p| p.as_lua().is_some()) {
        if spec.plugin_root.is_none() {
            problems.push(Problem::new(
                codes::MISSING_DEPENDENCY,
                "/spec/plugin_root",
                "required when Lua plugins are configured",
            ));
        }
        if spec.lua_executor.is_none() {
            problems.push(Problem::new(
                codes::MISSING_DEPENDENCY,
                "/spec/lua_executor",
                "required when Lua plugins are configured",
            ));
        }
    }
    // Two Python plugins on one route may not own the same header.
    let mut reported = HashSet::new();
    for route in &spec.routes {
        let bound: Vec<(usize, &PythonPlugin)> = dedup_ids(&route.plugin_ids)
            .filter_map(|id| {
                let &index = plugin_ids.get(id)?;
                Some((index, spec.plugins[index].as_python()?))
            })
            .collect();
        check_owned_conflicts(&bound, &mut reported, &mut problems);
    }

    ConfigError::from_problems(problems)?;

    let mut order: Vec<(usize, usize)> = routes
        .iter()
        .enumerate()
        .flat_map(|(r, route)| (0..route.matches.len()).map(move |m| (r, m)))
        .collect();
    // Exact before PathPrefix, then longer path, then more header/query
    // predicates, then configuration order (the sort is stable).
    order.sort_by_key(|&(r, m)| {
        let rule = &routes[r].matches[m];
        let (exact, len) = rule.path.rank();
        let predicates = rule.headers.len() + rule.query.len();
        std::cmp::Reverse((exact, len, predicates))
    });

    Ok(CompiledConfig {
        name: config.metadata.name.clone(),
        native: config,
        listeners,
        backends,
        routes,
        order,
        plugin_servers,
        python_plugins,
        cache_store,
    })
}

/// `ids` without repeats, first occurrence first (a repeat is reported as
/// `DUPLICATE_REFERENCE`).
fn dedup_ids(ids: &[String]) -> impl Iterator<Item = &str> {
    let mut seen = HashSet::new();
    ids.iter()
        .map(String::as_str)
        .filter(move |id| seen.insert(*id))
}

/// Compiles an address list; every bad entry is an `INVALID_VALUE` at
/// `{pointer}/{index}`. Entries failing the `$defs/cidr` shape were already
/// refused by `parse_config`.
fn cidr_set(entries: &[String], pointer: &str, problems: &mut Vec<Problem>) -> CidrSet {
    CidrSet::parse(entries).unwrap_or_else(|errors| {
        for (j, message) in errors {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{pointer}/{j}"),
                message,
            ));
        }
        CidrSet::default()
    })
}

/// Resolves `client_ip` defaults (spec §2.1) and refuses a `/0` trusted
/// range (spec §2.2).
fn compile_client_ip(
    client_ip: &ClientIp,
    pointer: &str,
    problems: &mut Vec<Problem>,
) -> CompiledClientIp {
    let list = format!("{pointer}/trusted_proxies");
    for (j, entry) in client_ip.trusted_proxies.iter().enumerate() {
        if Cidr::parse(entry).is_ok_and(|cidr| cidr.prefix() == 0) {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{list}/{j}"),
                "trusting every address would let any client choose its IP; list the proxies' ranges",
            ));
        }
    }
    CompiledClientIp {
        trusted: cidr_set(&client_ip.trusted_proxies, &list, problems),
        header: client_ip.header.unwrap_or(ForwardedHeader::XForwardedFor),
        // 1 to 10, checked by `parse_config`.
        max_hops: client_ip.max_hops.unwrap_or(1) as u8,
    }
}

fn unique_ids<'a>(
    ids: impl Iterator<Item = &'a str>,
    collection: &str,
    problems: &mut Vec<Problem>,
) -> HashMap<&'a str, usize> {
    let mut index = HashMap::new();
    for (i, id) in ids.enumerate() {
        if index.contains_key(id) {
            problems.push(Problem::new(
                codes::DUPLICATE_ID,
                format!("{collection}/{i}/id"),
                "id is already used by another item in this list",
            ));
        } else {
            index.insert(id, i);
        }
    }
    index
}

fn unknown_reference(pointer: String, what: &str) -> Problem {
    Problem::new(
        codes::UNKNOWN_REFERENCE,
        pointer,
        format!("refers to a {what} that does not exist"),
    )
}

fn check_refs(
    refs: &[String],
    known: &HashMap<&str, usize>,
    pointer: &str,
    what: &str,
    problems: &mut Vec<Problem>,
) {
    let mut seen = HashSet::new();
    for (j, id) in refs.iter().enumerate() {
        if !known.contains_key(id.as_str()) {
            problems.push(unknown_reference(format!("{pointer}/{j}"), what));
        } else if !seen.insert(id.as_str()) {
            problems.push(Problem::new(
                codes::DUPLICATE_REFERENCE,
                format!("{pointer}/{j}"),
                format!("{what} is listed more than once"),
            ));
        }
    }
}

/// Resolves `health` defaults and checks the cross-field rules of spec §2
/// (ranges, lengths and patterns were checked by `parse_config`, so the
/// narrowing casts cannot truncate).
fn compile_health(health: &BackendHealth, p: &str, problems: &mut Vec<Problem>) -> CompiledHealth {
    let active = health.active.as_ref().map(|a| {
        let interval_ms = a.interval_ms.unwrap_or(5_000);
        let timeout_ms = a.timeout_ms.unwrap_or(1_000);
        if timeout_ms > interval_ms {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/active/timeout_ms"),
                "timeout_ms must not exceed interval_ms",
            ));
        }
        let status = a.expected_status.as_ref();
        let status_min = status.and_then(|s| s.min).unwrap_or(200);
        let status_max = status.and_then(|s| s.max).unwrap_or(399);
        if status_min > status_max {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/active/expected_status/min"),
                "min must not exceed max",
            ));
        }
        if let Some(host) = &a.host
            && !probe_port_ok(host)
        {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/active/host"),
                "port must be between 1 and 65535",
            ));
        }
        CompiledActiveHealth {
            interval_ms,
            timeout_ms,
            healthy_threshold: a.healthy_threshold.unwrap_or(2) as u32,
            unhealthy_threshold: a.unhealthy_threshold.unwrap_or(3) as u32,
            path: a.path.clone(),
            status_min: status_min as u16,
            status_max: status_max as u16,
            host: a.host.as_ref().map(|h| h.to_ascii_lowercase()),
        }
    });
    let passive = health.passive.as_ref().map(|q| {
        let ejection_ms = q.ejection_ms.unwrap_or(30_000);
        let max_ejection_ms = q.max_ejection_ms.unwrap_or(300_000);
        if ejection_ms > max_ejection_ms {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/passive/ejection_ms"),
                "ejection_ms must not exceed max_ejection_ms",
            ));
        }
        CompiledPassiveHealth {
            consecutive_failures: q.consecutive_failures.unwrap_or(5) as u32,
            ejection_ms,
            max_ejection_ms,
            half_open_requests: q.half_open_requests.unwrap_or(1) as u32,
        }
    });
    CompiledHealth {
        active,
        passive,
        max_ejected_percent: health.max_ejected_percent.unwrap_or(100) as u8,
    }
}

/// The optional `:port` of a probe `host` is 1 to 65535.
fn probe_port_ok(host: &str) -> bool {
    match host.split_once(':') {
        None => true,
        Some((_, port)) => port.parse::<u32>().is_ok_and(|p| (1..=65_535).contains(&p)),
    }
}

/// A route evaluates its authenticators before its rate limits, so it may
/// bind at most one bearer-type policy (`jwt` or `introspection`, both read
/// `Authorization: Bearer`), one api_key policy and one client_cert policy. A
/// `jwt_subject` rate limit needs a JWT policy to produce the subject, a
/// `consumer` one needs any authenticator. A new authenticator is never
/// silently "any holder of a token": an `introspection` route needs an
/// `authorization` policy or the policy's own `allow_any_authenticated: true`.
fn check_policy_binding(
    route: &Route,
    index: usize,
    spec: &Spec,
    known: &HashMap<&str, usize>,
    problems: &mut Vec<Problem>,
) {
    let pointer = format!("/spec/routes/{index}/policy_ids");
    // Each distinct policy counts once; a repeat is DUPLICATE_REFERENCE.
    let mut seen = HashSet::new();
    let bound: Vec<(usize, &Policy)> = route
        .policy_ids
        .iter()
        .enumerate()
        .filter_map(|(j, id)| {
            let &p = known.get(id.as_str())?;
            seen.insert(p).then(|| (j, &spec.policies[p]))
        })
        .collect();
    let jwt_count = bound
        .iter()
        .filter(|(_, p)| matches!(p, Policy::Jwt(_)))
        .count();
    let bearer_count = bound
        .iter()
        .filter(|(_, p)| matches!(p, Policy::Jwt(_) | Policy::Introspection(_)))
        .count();
    if bearer_count > 1 {
        problems.push(Problem::new(
            codes::CONFLICTING_POLICIES,
            pointer.clone(),
            "a route can bind at most one bearer-type policy (jwt or introspection): both read the Authorization header",
        ));
    }
    if let Some(introspection) = bound.iter().find_map(|(_, p)| match p {
        Policy::Introspection(i) => Some(i),
        _ => None,
    }) && introspection.allow_any_authenticated != Some(true)
        && !bound
            .iter()
            .any(|(_, p)| matches!(p, Policy::Authorization(_)))
    {
        problems.push(Problem::new(
            codes::MISSING_DEPENDENCY,
            pointer.clone(),
            "a route that binds an introspection policy needs an authorization policy, or allow_any_authenticated: true on the introspection policy",
        ));
    }
    let api_key_count = bound
        .iter()
        .filter(|(_, p)| matches!(p, Policy::ApiKey(_)))
        .count();
    if api_key_count > 1 {
        problems.push(Problem::new(
            codes::CONFLICTING_POLICIES,
            pointer.clone(),
            "a route can bind at most one api_key policy",
        ));
    }
    let cert_count = bound
        .iter()
        .filter(|(_, p)| matches!(p, Policy::ClientCert(_)))
        .count();
    if cert_count > 1 {
        problems.push(Problem::new(
            codes::CONFLICTING_POLICIES,
            pointer.clone(),
            "a route can bind at most one client_cert policy",
        ));
    }
    if cert_count > 0 {
        let has_client_auth = spec
            .listeners
            .iter()
            .find(|l| l.id == route.listener_id)
            .is_some_and(|l| l.client_auth.is_some());
        let has_authorization = bound
            .iter()
            .any(|(_, p)| matches!(p, Policy::Authorization(_)));
        for (j, policy) in &bound {
            let Policy::ClientCert(cert) = policy else {
                continue;
            };
            if !has_client_auth {
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    format!("{pointer}/{j}"),
                    "a client_cert policy needs client_auth on the route's listener",
                ));
            }
            // A new authenticator is never silently "any holder of a certificate".
            if !has_authorization && cert.allow_any_authenticated != Some(true) {
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    pointer.clone(),
                    "a route that binds a client_cert policy also binds an authorization policy, or the policy sets allow_any_authenticated: true",
                ));
            }
        }
    }
    let cors_count = bound
        .iter()
        .filter(|(_, p)| matches!(p, Policy::Cors(_)))
        .count();
    if cors_count > 1 {
        problems.push(Problem::new(
            codes::CONFLICTING_POLICIES,
            pointer.clone(),
            "a route can bind at most one CORS policy",
        ));
    }
    for (j, policy) in &bound {
        if let Policy::LocalRateLimit(limit) = policy {
            let missing = match limit.key {
                RateLimitKey::ClientIp => None,
                RateLimitKey::Consumer if bearer_count + api_key_count + cert_count == 0 => Some(
                    "a consumer rate limit needs a JWT, introspection, api_key or client_cert policy on the same route",
                ),
                RateLimitKey::JwtSubject if jwt_count == 0 => {
                    Some("a jwt_subject rate limit needs a JWT policy on the same route")
                }
                _ => None,
            };
            if let Some(message) = missing {
                problems.push(Problem::new(
                    codes::MISSING_DEPENDENCY,
                    format!("{pointer}/{j}"),
                    message,
                ));
            }
        }
    }
}

/// Where to fetch a JWKS document from: `https://host[:port]/path?query`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JwksUrl {
    /// Lowercase DNS name, used for DNS resolution, SNI and verification.
    pub host: String,
    pub port: u16,
    /// Origin-form request target, starting with `/`.
    pub path_and_query: String,
}

/// Parses a `jwks_url`. Only `https` URLs with a DNS host name are accepted:
/// no IP literal (certificate host checks are DNS-only), no user info, no
/// fragment, and ASCII only (non-ASCII must be percent-encoded).
pub fn parse_jwks_url(raw: &str) -> Option<JwksUrl> {
    let rest = raw.strip_prefix("https://")?;
    if !rest.is_ascii()
        || rest.contains('#')
        || rest.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return None;
    }
    let split = rest.find(['/', '?']).unwrap_or(rest.len());
    let (authority, target) = rest.split_at(split);
    if authority.contains('@') {
        return None;
    }
    let (host, port) = match authority.rsplit_once(':') {
        Some((host, port)) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => {
            (host, port.parse::<u16>().ok().filter(|p| *p != 0)?)
        }
        Some(_) => return None,
        None => (authority, 443),
    };
    let host = normalise_sni(host).ok()?;
    let path_and_query = match target {
        "" => "/".to_string(),
        t if t.starts_with('?') => format!("/{t}"),
        t => t.to_string(),
    };
    Some(JwksUrl {
        host,
        port,
        path_and_query,
    })
}

fn compile_match(m: &RouteMatch, pointer: &str, problems: &mut Vec<Problem>) -> CompiledMatch {
    let value = &m.path.value;
    if value
        .chars()
        .any(|c| c == '?' || c == '#' || c.is_whitespace() || c.is_control())
    {
        problems.push(Problem::new(
            codes::INVALID_MATCH,
            format!("{pointer}/path/value"),
            "path must not contain `?`, `#`, whitespace or control characters",
        ));
    }
    let path = match m.path.kind {
        PathMatchType::Exact => PathRule::Exact(value.clone()),
        PathMatchType::PathPrefix => {
            let trimmed = value.trim_end_matches('/');
            PathRule::Prefix(if trimmed.is_empty() {
                "/".into()
            } else {
                trimmed.into()
            })
        }
    };
    let mut headers = Vec::new();
    for (k, h) in m.headers.iter().enumerate() {
        if !h.name.bytes().all(is_tchar) {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/headers/{k}/name"),
                "header name must be an HTTP token",
            ));
        }
        if h.value.bytes().any(|b| b == b'\r' || b == b'\n' || b == 0) {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/headers/{k}/value"),
                "header value must not contain CR, LF or NUL",
            ));
        }
        headers.push((h.name.to_ascii_lowercase(), h.value.clone()));
    }
    let mut query = Vec::new();
    for (k, q) in m.query_params.iter().enumerate() {
        if q.name
            .chars()
            .any(|c| matches!(c, '&' | '=' | '#') || c.is_whitespace() || c.is_control())
        {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/query_params/{k}/name"),
                "query name must be percent-encoded: no `&`, `=`, `#` or whitespace",
            ));
        }
        if q.value
            .chars()
            .any(|c| matches!(c, '&' | '#') || c.is_whitespace() || c.is_control())
        {
            problems.push(Problem::new(
                codes::INVALID_MATCH,
                format!("{pointer}/query_params/{k}/value"),
                "query value must be percent-encoded: no `&`, `#` or whitespace",
            ));
        }
        query.push((q.name.clone(), q.value.clone()));
    }
    CompiledMatch {
        path,
        methods: m.methods.clone(),
        headers,
        query,
    }
}

/// RFC 9110 `tchar`.
fn is_tchar(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b)
}

pub(crate) fn normalise_route_hostname(raw: &str) -> Result<String, &'static str> {
    let host = raw.to_ascii_lowercase();
    if host.contains('*') {
        return Err("wildcard hostnames are not supported");
    }
    if host.contains(':') {
        return Err("hostname must not include a port or be an IPv6 literal");
    }
    let host = host.strip_suffix('.').unwrap_or(&host);
    let valid = !host.is_empty()
        && host.split('.').all(|label| {
            !label.is_empty()
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        });
    if valid {
        Ok(host.to_string())
    } else {
        Err("hostname must be DNS labels of letters, digits and hyphens")
    }
}

/// SNI is a DNS name only (RFC 6066 forbids IP literals, and OpenSSL host
/// matching checks DNS names), so IPv4 literals are refused on top of the
/// route-hostname rules. That includes the short, decimal, octal and hex
/// forms resolvers accept (`127.1`, `2130706433`, `0x7f.1`): like the WHATWG
/// URL standard, a host whose last label is all digits or `0x` plus hex
/// digits is an IPv4 address, never a DNS name (no top-level domain is
/// numeric). Numeric labels elsewhere, as in `1.idp.test`, stay valid.
fn normalise_sni(raw: &str) -> Result<String, &'static str> {
    let host = normalise_route_hostname(raw)?;
    let last = host.rsplit('.').next().unwrap_or_default();
    let decimal = last.bytes().all(|b| b.is_ascii_digit());
    let hex = last
        .strip_prefix("0x")
        .is_some_and(|digits| digits.bytes().all(|b| b.is_ascii_hexdigit()));
    if decimal || hex {
        return Err("server_name must not be an IP address");
    }
    Ok(host)
}

/// Parses `host:port` where host is a DNS name, IPv4 literal or bracketed
/// IPv6 literal. Returns the host without brackets.
pub(crate) fn parse_host_port(raw: &str) -> Option<(String, u16)> {
    let (host, port) = if let Some(rest) = raw.strip_prefix('[') {
        let (host, port) = rest.split_once("]:")?;
        host.parse::<Ipv6Addr>().ok()?;
        (host.to_string(), port)
    } else {
        let (host, port) = raw.rsplit_once(':')?;
        let ok = !host.is_empty()
            && host
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'.' || b == b'-');
        if !ok {
            return None;
        }
        (host.to_ascii_lowercase(), port)
    };
    let port: u16 = port.parse().ok()?;
    (port != 0).then_some((host, port))
}

#[cfg(test)]
mod tests {
    use super::parse_host_port;

    #[test]
    fn host_port_forms() {
        assert_eq!(
            parse_host_port("127.0.0.1:9000"),
            Some(("127.0.0.1".into(), 9000))
        );
        assert_eq!(
            parse_host_port("Echo.Internal:80"),
            Some(("echo.internal".into(), 80))
        );
        assert_eq!(parse_host_port("[::1]:8080"), Some(("::1".into(), 8080)));
        assert_eq!(parse_host_port("::1:8080"), None);
        assert_eq!(parse_host_port("127.0.0.1"), None);
        assert_eq!(parse_host_port("127.0.0.1:0"), None);
        assert_eq!(parse_host_port("127.0.0.1:65536"), None);
        assert_eq!(parse_host_port("http://x:80"), None);
        assert_eq!(parse_host_port("x/y:80"), None);
    }
}
