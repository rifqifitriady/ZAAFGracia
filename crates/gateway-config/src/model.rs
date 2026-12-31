//! Serde model of `contracts/config/native-v1alpha1.schema.json`.
//!
//! Every struct denies unknown fields. Value constraints that serde cannot
//! express (patterns, ranges, lengths) are checked in `structure.rs`.

use serde::{Deserialize, Serialize};

use crate::client_auth::{ClientAuth, ClientCertPolicy};
use crate::error::nested;

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NativeConfig {
    #[serde(rename = "apiVersion")]
    pub api_version: ApiVersion,
    pub kind: Kind,
    pub metadata: Metadata,
    pub spec: Spec,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum ApiVersion {
    #[serde(rename = "gateway.example.org/v1alpha1")]
    V1Alpha1,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum Kind {
    GatewayConfig,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Metadata {
    pub name: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Spec {
    pub listeners: Vec<Listener>,
    pub admin: Admin,
    pub telemetry: Telemetry,
    pub limits: Limits,
    pub timeouts: Timeouts,
    pub backends: Vec<Backend>,
    pub routes: Vec<Route>,
    pub policies: Vec<Policy>,
    pub plugins: Vec<Plugin>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub plugin_root: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub lua_executor: Option<LuaExecutor>,
    /// External plugin servers (C4). Never written when empty.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub plugin_servers: Vec<PluginServer>,
    /// Sizing of the process-wide response cache (E4). Absent: no cache.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub response_cache_store: Option<ResponseCacheStore>,
    /// The key sets this document uses and how stale each may get.
    /// Never written when empty.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub credential_sets: Vec<CredentialSetDecl>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Listener {
    pub id: String,
    pub address: String,
    pub protocol: ListenerProtocol,
    pub http2: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tls: Option<ListenerTls>,
    /// Trusted proxies whose forwarding header names the client (E1a).
    /// Absent: the TCP peer is the client.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub client_ip: Option<ClientIp>,
    /// Which client certificates the TLS handshake accepts. Absent: the
    /// listener asks for none.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub client_auth: Option<ClientAuth>,
}

/// `listeners[].client_ip`. `compile_config` resolves the defaults
/// (`CompiledClientIp`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClientIp {
    pub trusted_proxies: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub header: Option<ForwardedHeader>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_hops: Option<u64>,
}

/// Which request header carries the forwarding chain.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ForwardedHeader {
    /// `X-Forwarded-For`, comma-separated addresses.
    XForwardedFor,
    /// RFC 7239 `Forwarded`, the `for=` parameter of each element.
    Forwarded,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum ListenerProtocol {
    #[serde(rename = "HTTP")]
    Http,
    #[serde(rename = "HTTPS")]
    Https,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ListenerTls {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub certificate_file: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub private_key_file: Option<String>,
    /// Id of a secret holding the certificate chain (managed mode only).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub certificate_ref: Option<String>,
    /// Id of a secret holding the private key (managed mode only).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub private_key_ref: Option<String>,
}

/// Where a listener's certificate and key come from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TlsSource<'a> {
    Files {
        certificate: &'a str,
        private_key: &'a str,
    },
    Refs {
        certificate: &'a str,
        private_key: &'a str,
    },
}

impl ListenerTls {
    /// `None` only for a combination the structure check refuses.
    pub fn source(&self) -> Option<TlsSource<'_>> {
        match (
            self.certificate_file.as_deref(),
            self.private_key_file.as_deref(),
            self.certificate_ref.as_deref(),
            self.private_key_ref.as_deref(),
        ) {
            (Some(certificate), Some(private_key), None, None) => Some(TlsSource::Files {
                certificate,
                private_key,
            }),
            (None, None, Some(certificate), Some(private_key)) => Some(TlsSource::Refs {
                certificate,
                private_key,
            }),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Admin {
    pub socket_path: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Telemetry {
    pub metrics_address: String,
    pub log_level: LogLevel,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum LogLevel {
    Error,
    Warn,
    Info,
    Debug,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    pub max_in_flight: u64,
    pub max_header_bytes: u64,
    pub max_body_bytes: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Timeouts {
    pub connect_ms: u64,
    pub upstream_header_ms: u64,
    pub idle_ms: u64,
    pub total_ms: u64,
    /// Longest silence allowed between reads once a request is a stream
    /// (WebSocket, gRPC, SSE). `None` means [`DEFAULT_STREAM_IDLE_MS`].
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stream_idle_ms: Option<u64>,
}

/// `timeouts.stream_idle_ms` when the field is absent.
pub const DEFAULT_STREAM_IDLE_MS: u64 = 300_000;

impl Timeouts {
    /// `stream_idle_ms`, or its default when absent.
    pub fn stream_idle(&self) -> u64 {
        self.stream_idle_ms.unwrap_or(DEFAULT_STREAM_IDLE_MS)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    pub id: String,
    pub protocol: BackendProtocol,
    pub load_balancing: LoadBalancing,
    pub endpoints: Vec<Endpoint>,
    pub tls: BackendTls,
    /// Active probes and passive outlier detection (E3). Absent: the
    /// backend behaves as before E3.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub health: Option<BackendHealth>,
}

/// `backends[].health`. Every field is optional; `compile_config` resolves
/// the defaults (`CompiledHealth`). `structure.rs` requires `active`,
/// `passive` or both.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BackendHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active: Option<ActiveHealth>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub passive: Option<PassiveHealth>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_ejected_percent: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ActiveHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub interval_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub healthy_threshold: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub unhealthy_threshold: Option<u64>,
    /// Present: HTTP probe `GET path`. Absent: TCP (and TLS) connect probe.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expected_status: Option<ExpectedStatus>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host: Option<String>,
}

/// Inclusive range of probe statuses that count as success.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ExpectedStatus {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub min: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PassiveHealth {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub consecutive_failures: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ejection_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_ejection_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub half_open_requests: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum BackendProtocol {
    #[serde(rename = "HTTP1")]
    Http1,
    #[serde(rename = "HTTP2")]
    Http2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum LoadBalancing {
    #[serde(rename = "round_robin")]
    RoundRobin,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Endpoint {
    pub address: String,
    pub weight: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BackendTls {
    pub enabled: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub server_name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_file: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Route {
    pub id: String,
    pub listener_id: String,
    pub hostnames: Vec<String>,
    pub matches: Vec<RouteMatch>,
    pub action: RouteAction,
    pub policy_ids: Vec<String>,
    pub plugin_ids: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub total_timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_body_bytes: Option<u64>,
    /// Bounded request and response rewriting (E1b): at most four, each
    /// `type` once. Never written when empty.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub filters: Vec<RouteFilter>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RouteMatch {
    pub path: PathMatch,
    pub methods: Vec<Method>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub headers: Vec<NameValue>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub query_params: Vec<NameValue>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PathMatch {
    #[serde(rename = "type")]
    pub kind: PathMatchType,
    pub value: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum PathMatchType {
    Exact,
    PathPrefix,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize, Serialize)]
#[allow(clippy::upper_case_acronyms)]
pub enum Method {
    GET,
    HEAD,
    POST,
    PUT,
    PATCH,
    DELETE,
    OPTIONS,
    CONNECT,
    TRACE,
}

impl Method {
    pub fn as_str(self) -> &'static str {
        match self {
            Method::GET => "GET",
            Method::HEAD => "HEAD",
            Method::POST => "POST",
            Method::PUT => "PUT",
            Method::PATCH => "PATCH",
            Method::DELETE => "DELETE",
            Method::OPTIONS => "OPTIONS",
            Method::CONNECT => "CONNECT",
            Method::TRACE => "TRACE",
        }
    }

    /// The method named exactly `name` (methods are case-sensitive).
    pub fn from_name(name: &str) -> Option<Method> {
        ALL_METHODS.into_iter().find(|m| m.as_str() == name)
    }
}

/// Every `Method`, in schema order.
pub const ALL_METHODS: [Method; 9] = [
    Method::GET,
    Method::HEAD,
    Method::POST,
    Method::PUT,
    Method::PATCH,
    Method::DELETE,
    Method::OPTIONS,
    Method::CONNECT,
    Method::TRACE,
];

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NameValue {
    pub name: String,
    pub value: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct RouteAction {
    #[serde(rename = "type")]
    pub kind: ActionType,
    pub backend_refs: Vec<BackendRef>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum ActionType {
    #[serde(rename = "forward")]
    Forward,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct BackendRef {
    pub backend_id: String,
    pub weight: u64,
}

/// `routes[].filters[]` (E1b), internally tagged by `type`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "type")]
pub enum RouteFilter {
    #[serde(rename = "url_rewrite")]
    UrlRewrite(UrlRewrite),
    #[serde(rename = "request_header_modifier")]
    RequestHeaderModifier(HeaderModifier),
    #[serde(rename = "response_header_modifier")]
    ResponseHeaderModifier(HeaderModifier),
    #[serde(rename = "request_query_modifier")]
    RequestQueryModifier(QueryModifier),
}

impl RouteFilter {
    /// The `type` tag as written in the document.
    pub fn type_name(&self) -> &'static str {
        match self {
            RouteFilter::UrlRewrite(_) => "url_rewrite",
            RouteFilter::RequestHeaderModifier(_) => "request_header_modifier",
            RouteFilter::ResponseHeaderModifier(_) => "response_header_modifier",
            RouteFilter::RequestQueryModifier(_) => "request_query_modifier",
        }
    }
}

/// Reads `type` first and deserializes the matching struct on its own, like
/// `Policy`, so the error path below `/spec/routes/N/filters/K` survives.
impl<'de> Deserialize<'de> for RouteFilter {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        use serde::de::Error;
        use serde_json::Value;

        const TYPES: &[&str] = &[
            "url_rewrite",
            "request_header_modifier",
            "response_header_modifier",
            "request_query_modifier",
        ];

        let Value::Object(mut object) = Value::deserialize(deserializer)? else {
            return Err(D::Error::custom("invalid value, expected a filter object"));
        };
        let kind = match object.remove("type") {
            None => return Err(D::Error::missing_field("type")),
            Some(Value::String(kind)) => kind,
            Some(_) => {
                return Err(D::Error::custom(nested(
                    "/type",
                    "invalid value, expected a string",
                )));
            }
        };
        let value = Value::Object(object);
        match kind.as_str() {
            "url_rewrite" => from_value(value).map(RouteFilter::UrlRewrite),
            "request_header_modifier" => from_value(value).map(RouteFilter::RequestHeaderModifier),
            "response_header_modifier" => {
                from_value(value).map(RouteFilter::ResponseHeaderModifier)
            }
            "request_query_modifier" => from_value(value).map(RouteFilter::RequestQueryModifier),
            other => Err(nested(
                "/type",
                &D::Error::unknown_variant(other, TYPES).to_string(),
            )),
        }
        .map_err(D::Error::custom)
    }
}

/// `type: url_rewrite`: the host and/or path sent upstream. `structure.rs`
/// requires at least one.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct UrlRewrite {
    /// The `Host` (or `:authority`) sent upstream; never changes backend
    /// selection, SNI or the verified name.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hostname: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<PathRewrite>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PathRewrite {
    #[serde(rename = "type")]
    pub kind: PathRewriteType,
    pub value: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum PathRewriteType {
    /// Replaces the matched prefix; only with `PathPrefix` matches.
    #[serde(rename = "replace_prefix_match")]
    ReplacePrefixMatch,
    /// Replaces the whole path.
    #[serde(rename = "replace_full_path")]
    ReplaceFullPath,
}

/// `request_header_modifier` and `response_header_modifier`: at most 16
/// operations in all, and a name appears once (`compile.rs`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct HeaderModifier {
    /// Replaces every value of the name, or adds it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub set: Vec<NameValue>,
    /// Appends one value.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub add: Vec<NameValue>,
    /// Removes every value of the name.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub remove: Vec<String>,
}

/// `request_query_modifier`: the same operations on raw, percent-encoded
/// query parameters.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct QueryModifier {
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub set: Vec<NameValue>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub add: Vec<NameValue>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub remove: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "kind")]
pub enum Policy {
    #[serde(rename = "local_rate_limit")]
    LocalRateLimit(LocalRateLimit),
    #[serde(rename = "jwt")]
    Jwt(JwtPolicy),
    #[serde(rename = "ip_access")]
    IpAccess(IpAccessPolicy),
    #[serde(rename = "cors")]
    Cors(CorsPolicy),
    #[serde(rename = "authorization")]
    Authorization(AuthorizationPolicy),
    #[serde(rename = "response_cache")]
    ResponseCache(ResponseCachePolicy),
    #[serde(rename = "api_key")]
    ApiKey(ApiKeyPolicy),
    #[serde(rename = "client_cert")]
    ClientCert(ClientCertPolicy),
    #[serde(rename = "introspection")]
    Introspection(IntrospectionPolicy),
}

/// Reads `kind` first, then deserializes the matching struct on its own so the
/// error path below `/spec/policies/N` survives (serde's internally tagged
/// enums buffer the object and lose it). See `crate::error::nested`.
impl<'de> Deserialize<'de> for Policy {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        use serde::de::Error;
        use serde_json::Value;

        const KINDS: &[&str] = &[
            "local_rate_limit",
            "jwt",
            "ip_access",
            "cors",
            "authorization",
            "response_cache",
            "api_key",
            "client_cert",
            "introspection",
        ];

        let Value::Object(mut object) = Value::deserialize(deserializer)? else {
            return Err(D::Error::custom("invalid value, expected a policy object"));
        };
        let kind = match object.remove("kind") {
            None => return Err(D::Error::missing_field("kind")),
            Some(Value::String(kind)) => kind,
            Some(_) => {
                return Err(D::Error::custom(nested(
                    "/kind",
                    "invalid value, expected a string",
                )));
            }
        };
        let value = Value::Object(object);
        match kind.as_str() {
            "local_rate_limit" => from_value(value).map(Policy::LocalRateLimit),
            "jwt" => from_value(value).map(Policy::Jwt),
            "ip_access" => from_value(value).map(Policy::IpAccess),
            "cors" => from_value(value).map(Policy::Cors),
            "authorization" => from_value(value).map(Policy::Authorization),
            "response_cache" => from_value(value).map(Policy::ResponseCache),
            "api_key" => from_value(value).map(Policy::ApiKey),
            "client_cert" => from_value(value).map(Policy::ClientCert),
            "introspection" => from_value(value).map(Policy::Introspection),
            other => Err(nested(
                "/kind",
                &D::Error::unknown_variant(other, KINDS).to_string(),
            )),
        }
        .map_err(D::Error::custom)
    }
}

fn from_value<T: serde::de::DeserializeOwned>(value: serde_json::Value) -> Result<T, String> {
    serde_path_to_error::deserialize(value).map_err(|error| {
        let pointer = crate::error::pointer_from_path(error.path());
        let message = error.inner().to_string();
        nested(&pointer, &message)
    })
}

impl Policy {
    pub fn id(&self) -> &str {
        match self {
            Policy::LocalRateLimit(p) => &p.id,
            Policy::Jwt(p) => &p.id,
            Policy::IpAccess(p) => &p.id,
            Policy::Cors(p) => &p.id,
            Policy::Authorization(p) => &p.id,
            Policy::ResponseCache(p) => &p.id,
            Policy::ApiKey(p) => &p.id,
            Policy::ClientCert(p) => &p.id,
            Policy::Introspection(p) => &p.id,
        }
    }
}

/// The header an `api_key` policy reads when it names none.
pub const DEFAULT_API_KEY_HEADER: &str = "x-api-key";
/// `credential_sets[].max_stale_seconds` when absent.
pub const DEFAULT_CREDENTIAL_MAX_STALE_SECONDS: u64 = 900;
/// `credential_sets[].stale_grace_seconds` when absent.
pub const DEFAULT_CREDENTIAL_STALE_GRACE_SECONDS: u64 = 86_400;

/// `kind: api_key`: authenticates a caller by an API key issued by the
/// control plane and verified against the node's copy of one key set.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ApiKeyPolicy {
    pub id: String,
    /// The `credential_sets[].id` of the key set this policy verifies against.
    pub credential_set: String,
    /// The request header that carries the key. Absent: `x-api-key`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub header: Option<String>,
    /// Whether the key header reaches the upstream. Absent or false: the
    /// gateway removes it, so a backend never holds a caller's key.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forward_credential: Option<bool>,
    /// A route may bind this policy without an `authorization` policy: any
    /// holder of a valid key passes. Absent or false: such a route is refused.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub allow_any_authenticated: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub identity: Option<ApiKeyIdentity>,
}

impl ApiKeyPolicy {
    /// The configured header, or the default.
    pub fn header_name(&self) -> &str {
        self.header.as_deref().unwrap_or(DEFAULT_API_KEY_HEADER)
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ApiKeyIdentity {
    /// Send the identity upstream as `x-zaaf-auth-*` request headers.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forward: Option<bool>,
}

/// `spec.credential_sets[]`: one key set the document uses, and what
/// a node does when its copy of the set gets old. The posture lives here and
/// nowhere else, so it rolls out, rolls back and is audited as a revision.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CredentialSetDecl {
    pub id: String,
    pub kind: CredentialSetKind,
    /// 120 to 86400; absent: 900.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_stale_seconds: Option<u64>,
    /// Absent: `reject`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub when_stale: Option<WhenStale>,
    /// 0 to 604800; absent: 86400. Used only with `accept_last_known`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stale_grace_seconds: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CredentialSetKind {
    ApiKey,
    ClientCert,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum WhenStale {
    Reject,
    AcceptLastKnown,
}

impl CredentialSetDecl {
    pub fn max_stale_seconds(&self) -> u64 {
        self.max_stale_seconds
            .unwrap_or(DEFAULT_CREDENTIAL_MAX_STALE_SECONDS)
    }
    pub fn stale_grace_seconds(&self) -> u64 {
        self.stale_grace_seconds
            .unwrap_or(DEFAULT_CREDENTIAL_STALE_GRACE_SECONDS)
    }
    pub fn accepts_last_known(&self) -> bool {
        self.when_stale == Some(WhenStale::AcceptLastKnown)
    }
}

/// `kind: authorization` (E2b1): what a validated caller may do. Reads the
/// identity only; it never sees the token. A request is allowed when no
/// `deny` condition holds and every `require` condition does.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AuthorizationPolicy {
    pub id: String,
    /// Every listed field must match (AND).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub require: Option<AuthorizationRule>,
    /// Any listed field that matches refuses the request (OR); it wins over
    /// `require`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deny: Option<AuthorizationRule>,
}

/// The conditions of one side of an authorization policy. A field that is
/// present has at least one value; `structure.rs` refuses an empty list and
/// a rule with no field.
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct AuthorizationRule {
    /// The identity holds every one of these scopes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scopes_all: Option<Vec<String>>,
    /// The identity holds at least one of these scopes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scopes_any: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub roles_any: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tenants_any: Option<Vec<String>>,
    /// Method-qualified consumers such as `jwt:alice`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub consumers_any: Option<Vec<String>>,
    /// Retained claims (`jwt.identity.claims`): the claim has one of the
    /// values.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub claims: Option<Vec<ClaimMatch>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimMatch {
    pub name: String,
    pub one_of: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct LocalRateLimit {
    pub id: String,
    pub rate_per_second: u64,
    pub burst: u64,
    pub key: RateLimitKey,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RateLimitKey {
    ClientIp,
    JwtSubject,
    /// The method-qualified consumer of the validated identity (E2b1).
    Consumer,
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct JwtPolicy {
    pub id: String,
    pub algorithm: JwtAlgorithm,
    pub issuer: String,
    pub audience: String,
    pub jwks_url: String,
    pub refresh_seconds: u64,
    pub max_stale_seconds: u64,
    pub clock_skew_seconds: u64,
    /// What the validated token tells the gateway about the caller (E2b1).
    /// Absent: nothing but the subject is read from the claims, as before.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub identity: Option<JwtIdentity>,
    /// Says that a route may bind this policy without an `authorization`
    /// policy: any valid token passes (E2b1). Absent or false: `serve` and
    /// `check` warn about such a route.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub allow_any_authenticated: Option<bool>,
    /// Whether the `Authorization` header (the token) reaches the upstream
    /// (E2b1, spec 7.5). Absent or true: it does, as before. False: the
    /// gateway removes it after the identity is taken, before the plugins'
    /// header changes are applied and before the upstream sees the request.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forward_credential: Option<bool>,
    /// Which token kind the policy accepts (spec 6.2). Absent: `generic`, the
    /// rule that applied before this field existed.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub token_profile: Option<TokenProfile>,
    /// Top-level claims that must have one of the listed values (spec 6.2):
    /// how an operator refuses the ID and refresh tokens that the same issuer
    /// signs with the same keys. Absent: no extra claim is required.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub required_claims: Option<Vec<ClaimMatch>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum JwtAlgorithm {
    RS256,
}

/// `jwt.token_profile`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TokenProfile {
    /// The original rule: `typ` absent, `JWT` or `at+jwt`.
    Generic,
    /// RFC 9068: `typ` is `at+jwt`, and `client_id` and `jti` are
    /// non-empty strings.
    Rfc9068,
}

/// What an `introspection` policy uses when a field is absent (spec 6.3).
pub const INTROSPECTION_TIMEOUT_MS: u64 = 1500;
pub const INTROSPECTION_CACHE_TTL_SECONDS: u64 = 30;
pub const INTROSPECTION_NEGATIVE_CACHE_SECONDS: u64 = 5;
pub const INTROSPECTION_MAX_CACHE_ENTRIES: u64 = 10_000;
pub const INTROSPECTION_MAX_IN_FLIGHT: u64 = 32;
pub const INTROSPECTION_MISS_LIMIT_PER_IP: u64 = 60;
/// The claims an introspection response is read for scopes when
/// `identity.scope_claims` is absent: RFC 7662 has `scope`, not `scp`.
pub const DEFAULT_INTROSPECTION_SCOPE_CLAIMS: [&str; 1] = ["scope"];

/// `kind: introspection` (spec 6.3): the opaque bearer token is sent to one
/// configured RFC 7662 endpoint over HTTPS and only an `active` answer that
/// names this policy's issuer and audience is trusted.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct IntrospectionPolicy {
    pub id: String,
    /// `https://host[:port]/path`, a DNS host (the rules of `jwks_url`).
    pub endpoint: String,
    /// A PEM bundle that replaces the system trust store for this endpoint.
    /// A path under `files.allowed_roots` on a managed node.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ca_file: Option<String>,
    /// The response must carry this `iss` and an `aud` containing `audience`.
    pub issuer: String,
    pub audience: String,
    pub client_auth: IntrospectionClientAuth,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cache_ttl_seconds: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub negative_cache_seconds: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_cache_entries: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_in_flight: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub miss_limit_per_ip: Option<u64>,
    /// Read from the introspection response, as `jwt.identity` is read from
    /// the claims. `scope_claims` defaults to `["scope"]`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub identity: Option<JwtIdentity>,
    /// Says that a route may bind this policy without an `authorization`
    /// policy: any active token passes. Absent or false: such a route is
    /// refused (`MISSING_DEPENDENCY`), as for every other authenticator that
    /// takes the field.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub allow_any_authenticated: Option<bool>,
    /// Whether the `Authorization` header reaches the upstream. Absent or
    /// true: it does, as for `jwt`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forward_credential: Option<bool>,
    /// Top-level members of an active answer that must have one of the listed
    /// values, the match of `jwt.required_claims`: how an operator refuses the
    /// ID and refresh tokens of an identity provider that marks the kind of a
    /// token in a member other than `token_type` (Keycloak `typ`, Cognito
    /// `token_use`). Absent: nothing more is required.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub required_claims: Option<Vec<ClaimMatch>>,
}

impl IntrospectionPolicy {
    pub fn timeout_ms(&self) -> u64 {
        self.timeout_ms.unwrap_or(INTROSPECTION_TIMEOUT_MS)
    }

    pub fn cache_ttl_seconds(&self) -> u64 {
        self.cache_ttl_seconds
            .unwrap_or(INTROSPECTION_CACHE_TTL_SECONDS)
    }

    pub fn negative_cache_seconds(&self) -> u64 {
        self.negative_cache_seconds
            .unwrap_or(INTROSPECTION_NEGATIVE_CACHE_SECONDS)
    }

    pub fn max_cache_entries(&self) -> u64 {
        self.max_cache_entries
            .unwrap_or(INTROSPECTION_MAX_CACHE_ENTRIES)
    }

    pub fn max_in_flight(&self) -> u64 {
        self.max_in_flight.unwrap_or(INTROSPECTION_MAX_IN_FLIGHT)
    }

    pub fn miss_limit_per_ip(&self) -> u64 {
        self.miss_limit_per_ip
            .unwrap_or(INTROSPECTION_MISS_LIMIT_PER_IP)
    }

    /// The secret ids the policy names, with the field each one is in.
    pub fn secret_refs(&self) -> Vec<(&'static str, &str)> {
        match &self.client_auth {
            IntrospectionClientAuth::ClientSecretBasic {
                client_secret_ref, ..
            } => vec![("client_secret_ref", client_secret_ref.as_str())],
            IntrospectionClientAuth::Bearer { token_ref } => {
                vec![("token_ref", token_ref.as_str())]
            }
        }
    }
}

/// How the gateway authenticates itself to the introspection endpoint
/// (spec 6.3): always a secret reference, never a literal.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(tag = "type", deny_unknown_fields)]
pub enum IntrospectionClientAuth {
    /// RFC 6749 section 2.3.1: HTTP Basic with the client id and secret.
    #[serde(rename = "client_secret_basic")]
    ClientSecretBasic {
        client_id: String,
        client_secret_ref: String,
    },
    /// A static bearer token for the endpoint.
    #[serde(rename = "bearer")]
    Bearer { token_ref: String },
}

/// `jwt.identity` (E2b1): where scopes, roles, the tenant and a few claims
/// come from. Defaults are resolved by the runtime (`DEFAULT_SCOPE_CLAIMS`).
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct JwtIdentity {
    /// Claims that hold scopes: a space-delimited string or an array of
    /// strings. Absent: `scope` and `scp`. Empty: no scopes are read.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scope_claims: Option<Vec<String>>,
    /// Path to an array of role strings, one claim name per level (at most
    /// four), for example `["realm_access", "roles"]`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_claim: Option<Vec<String>>,
    /// The claim that holds the tenant slug. Absent: every caller is in the
    /// tenant `default`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tenant_claim: Option<String>,
    /// Top-level string claims kept for `authorization` rules; nothing else
    /// of the token is kept.
    /// An empty list is not written back (it is the default).
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub claims: Vec<String>,
    /// Whether the gateway sets identity headers for the upstream. Absent:
    /// false. Kept as read, so an explicit `false` is written back.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub forward: Option<bool>,
}

/// The claims `jwt.identity.scope_claims` reads when it is not set.
pub const DEFAULT_SCOPE_CLAIMS: [&str; 2] = ["scope", "scp"];
/// The tenant of a caller whose token carries none.
pub const DEFAULT_TENANT: &str = "default";

/// `kind: ip_access` (E1a). `structure.rs` requires a non-empty `allow`,
/// `deny` or both.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct IpAccessPolicy {
    pub id: String,
    /// Empty: everyone not denied.
    #[serde(default)]
    pub allow: Vec<String>,
    /// Always wins over `allow`.
    #[serde(default)]
    pub deny: Vec<String>,
}

/// `kind: cors` (E1a).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CorsPolicy {
    pub id: String,
    /// Exact origins, or the single entry `*`.
    pub allow_origins: Vec<String>,
    pub allow_methods: Vec<Method>,
    /// Lowercase header names a preflight may request.
    #[serde(default)]
    pub allow_headers: Vec<String>,
    /// Lowercase header names sent as `Access-Control-Expose-Headers`.
    #[serde(default)]
    pub expose_headers: Vec<String>,
    #[serde(default)]
    pub allow_credentials: bool,
    /// Absent: no `Access-Control-Max-Age` header.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_age_seconds: Option<u64>,
}

/// `spec.response_cache_store` (E4): the sizing of the one process-wide
/// store. Absent fields take the defaults of `compile_config`.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ResponseCacheStore {
    /// Default 67108864.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_total_bytes: Option<u64>,
    /// Default 10000.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_entries: Option<u64>,
    /// Default `min(16 MiB, max_total_bytes)`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_fill_bytes: Option<u64>,
    /// Default 2000.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fill_timeout_ms: Option<u64>,
}

/// `kind: response_cache` (E4a): the opt-in cache of one route.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ResponseCachePolicy {
    pub id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ttl: Option<CacheTtl>,
    /// Default 1048576.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_body_bytes: Option<u64>,
    /// Default 16384.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_head_bytes: Option<u64>,
    /// Optional byte share of this route in the store.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_bytes: Option<u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub vary: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub ignore_request_headers: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub bypass_request_headers: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub bypass_query_params: Vec<String>,
    /// Default 0. Part of the route fingerprint.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub revision: Option<u64>,
    /// Default `none`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub partition: Option<CachePartition>,
}

/// `response_cache.ttl`.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct CacheTtl {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub default_seconds: Option<u64>,
    /// Default 300.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_seconds: Option<u64>,
    /// Default 0: 404 and 410 are not stored.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub negative_max_seconds: Option<u64>,
}

/// Who may share an entry. E4a runs `none` only; the others are E4b.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum CachePartition {
    None,
    Principal,
    Tenant,
}

/// One `spec.plugins[]` entry: a Lua bundle (the original form, `kind` absent
/// or `"lua"`) or a Python plugin served by a `plugin_servers` entry (C4).
///
/// The kind is read first and the matching struct deserialized on its own,
/// so an unknown or misplaced field is reported at its own pointer, like
/// `Policy` (see `crate::error::nested`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(untagged)]
pub enum Plugin {
    Lua(LuaPlugin),
    Python(PythonPlugin),
}

impl<'de> Deserialize<'de> for Plugin {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        use serde::de::Error;
        use serde_json::Value;

        const KINDS: &[&str] = &["lua", "python"];

        let value = Value::deserialize(deserializer)?;
        let Value::Object(object) = &value else {
            return Err(D::Error::custom("invalid value, expected a plugin object"));
        };
        match object.get("kind") {
            None => from_value(value).map(Plugin::Lua),
            Some(Value::String(kind)) if kind == "lua" => from_value(value).map(Plugin::Lua),
            Some(Value::String(kind)) if kind == "python" => from_value(value).map(Plugin::Python),
            Some(Value::String(other)) => Err(nested(
                "/kind",
                &D::Error::unknown_variant(other, KINDS).to_string(),
            )),
            Some(_) => Err(nested("/kind", "invalid value, expected a string")),
        }
        .map_err(D::Error::custom)
    }
}

impl Plugin {
    pub fn id(&self) -> &str {
        match self {
            Plugin::Lua(p) => &p.id,
            Plugin::Python(p) => &p.id,
        }
    }

    pub fn as_lua(&self) -> Option<&LuaPlugin> {
        match self {
            Plugin::Lua(p) => Some(p),
            Plugin::Python(_) => None,
        }
    }

    pub fn as_python(&self) -> Option<&PythonPlugin> {
        match self {
            Plugin::Python(p) => Some(p),
            Plugin::Lua(_) => None,
        }
    }
}

/// `kind: "lua"`, the only value of the Lua form's optional `kind`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum LuaKind {
    #[serde(rename = "lua")]
    Lua,
}

/// A Lua bundle plugin (V5). `kind` is written back only when the document
/// had it.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct LuaPlugin {
    pub id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<LuaKind>,
    pub bundle: String,
    pub config: serde_json::Map<String, serde_json::Value>,
}

/// `kind: "python"`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
pub enum PythonKind {
    #[serde(rename = "python")]
    Python,
}

/// Whether a plugin failure stops the request or lets it continue without
/// the plugin.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum FailureMode {
    Closed,
    Open,
}

/// A Python plugin binding (C4). `compile_config` resolves the defaults
/// (`CompiledPythonPlugin`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PythonPlugin {
    pub id: String,
    pub kind: PythonKind,
    /// The `plugin_servers` entry that serves the plugin.
    pub server: String,
    /// The plugin's name inside that server.
    pub plugin: String,
    /// Sent on every call; at most 8 KiB serialized, never a secret.
    pub config: serde_json::Map<String, serde_json::Value>,
    /// The only request headers the plugin receives. Default: none.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub input_headers: Vec<String>,
    /// The only request headers the plugin may set, append or remove.
    pub owned_headers: Vec<String>,
    /// Default 20.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub deadline_ms: Option<u64>,
    /// Default `closed`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub failure_mode: Option<FailureMode>,
    /// Default `false`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub allow_reject: Option<bool>,
}

/// `spec.plugin_servers[]` (C4): a plugin server that `gatewayd` connects to
/// over a Unix domain socket. The gateway never starts it. Every number has
/// a default that `compile_config` resolves (`CompiledPluginServer`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PluginServer {
    pub id: String,
    pub socket_path: String,
    /// Default 64.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_in_flight: Option<u64>,
    /// Default 128.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub queue_capacity: Option<u64>,
    /// Default 5.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub queue_timeout_ms: Option<u64>,
    /// Default 32768.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_request_bytes: Option<u64>,
    /// Default 16384.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_response_bytes: Option<u64>,
    /// Default 200.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub connect_timeout_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub circuit: Option<PluginCircuit>,
    /// The user id the socket's peer must have. Absent: the socket file's
    /// owner.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub peer_uid: Option<u64>,
}

/// `plugin_servers[].circuit`.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct PluginCircuit {
    /// Consecutive counted failures that open the circuit. Default 5.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub failure_threshold: Option<u64>,
    /// Default 10000.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_ms: Option<u64>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct LuaExecutor {
    pub threads: u64,
    pub queue_capacity: u64,
    pub queue_timeout_ms: u64,
}
