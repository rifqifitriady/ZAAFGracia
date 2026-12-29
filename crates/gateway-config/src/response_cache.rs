//! The response cache (E4): the compiled form of `spec.response_cache_store`
//! and of the `response_cache` policy, and the cross-field rules that
//! `structure.rs` (shapes and ranges) leaves to compilation.

use crate::error::{Problem, codes};
use crate::model::{CachePartition, Policy, ResponseCachePolicy, ResponseCacheStore, Route, Spec};
use crate::protected::is_protected_request_header;
use std::collections::{HashMap, HashSet};

pub const DEFAULT_MAX_TOTAL_BYTES: u64 = 67_108_864;
pub const DEFAULT_MAX_ENTRIES: u64 = 10_000;
pub const DEFAULT_MAX_FILL_BYTES: u64 = 16_777_216;
pub const DEFAULT_FILL_TIMEOUT_MS: u64 = 2_000;
pub const DEFAULT_MAX_TTL_SECONDS: u64 = 300;
pub const DEFAULT_MAX_BODY_BYTES: u64 = 1_048_576;
pub const DEFAULT_MAX_HEAD_BYTES: u64 = 16_384;
/// What an entry costs besides its body and head: the entry itself, its slot
/// in the map and in the eviction ring, and the allocator's bookkeeping. The
/// store tests measure it with a counting allocator (263 to 285 bytes) and fail
/// when this is below the measured value or more than 10 % above an entry's
/// real size. The constant is the largest measured overhead plus 64 bytes of
/// headroom for the map, the ring and the queue growing, rounded up to a
/// multiple of 32.
pub const ENTRY_OVERHEAD_BYTES: u64 = 352;

/// `spec.response_cache_store` with every default resolved.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CompiledCacheStore {
    pub max_total_bytes: u64,
    pub max_entries: u64,
    pub max_fill_bytes: u64,
    pub fill_timeout_ms: u64,
}

/// The `response_cache` policy of one route with every default resolved.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledCache {
    pub policy_id: String,
    pub default_ttl_seconds: Option<u64>,
    pub max_ttl_seconds: u64,
    pub negative_max_seconds: u64,
    pub max_body_bytes: u64,
    pub max_head_bytes: u64,
    pub max_bytes: Option<u64>,
    pub vary: Vec<String>,
    pub ignore_request_headers: Vec<String>,
    pub bypass_request_headers: Vec<String>,
    pub bypass_query_params: Vec<String>,
    pub revision: u64,
    pub partition: CachePartition,
    /// Whether the route binds a `cors` policy: it changes what is stored and
    /// what is sent upstream, so it is part of the route fingerprint.
    pub route_binds_cors: bool,
    /// The request headers that carry an API key on this route (lower case),
    /// from the `api_key` policies it binds (E2b2). A request that has one is
    /// a request with a credential, so the cache neither answers it nor
    /// stores its answer, whatever the route's header modifier does to it.
    pub credential_headers: Vec<String>,
}

pub(crate) fn compile_store(store: &ResponseCacheStore) -> CompiledCacheStore {
    let max_total_bytes = store.max_total_bytes.unwrap_or(DEFAULT_MAX_TOTAL_BYTES);
    CompiledCacheStore {
        max_total_bytes,
        max_entries: store.max_entries.unwrap_or(DEFAULT_MAX_ENTRIES),
        max_fill_bytes: store
            .max_fill_bytes
            .unwrap_or_else(|| DEFAULT_MAX_FILL_BYTES.min(max_total_bytes)),
        fill_timeout_ms: store.fill_timeout_ms.unwrap_or(DEFAULT_FILL_TIMEOUT_MS),
    }
}

pub(crate) fn compile_policy(
    policy: &ResponseCachePolicy,
    route_binds_cors: bool,
    credential_headers: Vec<String>,
) -> CompiledCache {
    let ttl = policy.ttl.as_ref();
    CompiledCache {
        policy_id: policy.id.clone(),
        default_ttl_seconds: ttl.and_then(|t| t.default_seconds),
        max_ttl_seconds: ttl
            .and_then(|t| t.max_seconds)
            .unwrap_or(DEFAULT_MAX_TTL_SECONDS),
        negative_max_seconds: ttl.and_then(|t| t.negative_max_seconds).unwrap_or(0),
        max_body_bytes: policy.max_body_bytes.unwrap_or(DEFAULT_MAX_BODY_BYTES),
        max_head_bytes: policy.max_head_bytes.unwrap_or(DEFAULT_MAX_HEAD_BYTES),
        max_bytes: policy.max_bytes,
        vary: policy.vary.clone(),
        ignore_request_headers: policy.ignore_request_headers.clone(),
        bypass_request_headers: policy.bypass_request_headers.clone(),
        bypass_query_params: policy.bypass_query_params.clone(),
        revision: policy.revision.unwrap_or(0),
        partition: policy.partition.unwrap_or(CachePartition::None),
        route_binds_cors,
        credential_headers,
    }
}

/// True for a request header the cache decides on itself, so an operator can
/// neither key nor ignore it (the protected request headers of E1b plus the
/// ones that select a representation, a method or an origin).
pub fn is_decided_by_cache(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    is_protected_request_header(&name)
        || matches!(
            name.as_str(),
            "range" | "origin" | "cookie2" | "x-method-override" | "x-http-method-override"
        )
        || name.starts_with("if-")
        || name.starts_with("x-http-method")
        || name.starts_with("x-zaaf-auth")
}

/// The cross-field and cross-object rules of the design (section 5.3).
/// `policy_index` maps a policy id to its position in `spec.policies`.
pub(crate) fn check(
    spec: &Spec,
    store: Option<&CompiledCacheStore>,
    policy_index: &HashMap<&str, usize>,
    problems: &mut Vec<Problem>,
) {
    if let Some(store) = store
        && spec
            .response_cache_store
            .as_ref()
            .is_some_and(|raw| raw.max_fill_bytes.is_some())
        && store.max_fill_bytes > store.max_total_bytes
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            "/spec/response_cache_store/max_fill_bytes",
            "max_fill_bytes must not exceed max_total_bytes",
        ));
    }
    let mut bound_total_ms: Vec<u64> = Vec::new();
    for (i, route) in spec.routes.iter().enumerate() {
        let cache_policies = bound_policies(route, spec, policy_index);
        let pointer = format!("/spec/routes/{i}/policy_ids");
        if cache_policies.len() > 1 {
            problems.push(Problem::new(
                codes::CONFLICTING_POLICIES,
                pointer.clone(),
                "a route can bind at most one response_cache policy",
            ));
        }
        let Some(&(position, _)) = cache_policies.first() else {
            continue;
        };
        if store.is_none() {
            problems.push(Problem::new(
                codes::MISSING_DEPENDENCY,
                format!("{pointer}/{position}"),
                "response_cache needs spec.response_cache_store",
            ));
        }
        if !route.plugin_ids.is_empty() {
            problems.push(Problem::new(
                codes::CONFLICTING_PLUGINS,
                format!("/spec/routes/{i}/plugin_ids"),
                "a route with response_cache cannot bind plugins",
            ));
        }
        let total = route.total_timeout_ms.unwrap_or(spec.timeouts.total_ms);
        if total > 0 {
            bound_total_ms.push(total);
        }
    }
    if let Some(store) = store
        && bound_total_ms
            .iter()
            .any(|total| store.fill_timeout_ms.saturating_mul(3) > total / 2)
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            "/spec/response_cache_store/fill_timeout_ms",
            "three fill timeouts must fit in half of the total timeout of a route that binds response_cache",
        ));
    }
    for (i, policy) in spec.policies.iter().enumerate() {
        let Policy::ResponseCache(policy) = policy else {
            continue;
        };
        check_policy(policy, i, store, problems);
    }
}

/// The `response_cache` policies a route binds, once each, as
/// `(position in policy_ids, policy)`.
fn bound_policies<'a>(
    route: &Route,
    spec: &'a Spec,
    policy_index: &HashMap<&str, usize>,
) -> Vec<(usize, &'a ResponseCachePolicy)> {
    let mut seen = HashSet::new();
    route
        .policy_ids
        .iter()
        .enumerate()
        .filter_map(|(j, id)| {
            let &p = policy_index.get(id.as_str())?;
            let Policy::ResponseCache(policy) = &spec.policies[p] else {
                return None;
            };
            seen.insert(p).then_some((j, policy))
        })
        .collect()
}

fn check_policy(
    policy: &ResponseCachePolicy,
    index: usize,
    store: Option<&CompiledCacheStore>,
    problems: &mut Vec<Problem>,
) {
    let p = format!("/spec/policies/{index}");
    let compiled = compile_policy(policy, false, Vec::new());
    if let Some(default) = compiled.default_ttl_seconds
        && default > compiled.max_ttl_seconds
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{p}/ttl/default_seconds"),
            "default_seconds must not exceed max_seconds",
        ));
    }
    if compiled.negative_max_seconds > compiled.max_ttl_seconds {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{p}/ttl/negative_max_seconds"),
            "negative_max_seconds must not exceed max_seconds",
        ));
    }
    let object = compiled
        .max_body_bytes
        .saturating_add(compiled.max_head_bytes)
        .saturating_add(ENTRY_OVERHEAD_BYTES);
    if let Some(store) = store {
        let room = compiled
            .max_bytes
            .unwrap_or(store.max_total_bytes)
            .min(store.max_total_bytes);
        if object > room / 4 {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/max_body_bytes"),
                "an object must not exceed a quarter of response_cache_store.max_total_bytes (or of max_bytes)",
            ));
        }
        // A chunked body grows by doubling, so a fill can hold twice the body.
        let fill = compiled
            .max_body_bytes
            .saturating_mul(2)
            .saturating_add(compiled.max_head_bytes);
        if fill > store.max_fill_bytes {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/max_body_bytes"),
                "a fill of this size cannot fit in response_cache_store.max_fill_bytes",
            ));
        }
        if compiled
            .max_bytes
            .is_some_and(|m| m > store.max_total_bytes)
        {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/max_bytes"),
                "max_bytes must not exceed response_cache_store.max_total_bytes",
            ));
        }
    }
    let lists: [(&str, &Vec<String>); 3] = [
        ("vary", &policy.vary),
        ("ignore_request_headers", &policy.ignore_request_headers),
        ("bypass_request_headers", &policy.bypass_request_headers),
    ];
    let mut owner: HashMap<&str, &str> = HashMap::new();
    for (field, names) in lists {
        for (j, name) in names.iter().enumerate() {
            if field != "bypass_request_headers" && is_decided_by_cache(name) {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{p}/{field}/{j}"),
                    "is decided by the cache and cannot be keyed or ignored",
                ));
            }
            match owner.get(name.as_str()) {
                Some(first) if *first != field => {
                    problems.push(Problem::new(
                        codes::CONFLICTING_POLICIES,
                        format!("{p}/{field}/{j}"),
                        "a header can be listed in only one of vary, ignore_request_headers, bypass_request_headers",
                    ));
                }
                Some(_) => {}
                None => {
                    owner.insert(name.as_str(), field);
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn huge_sizes_are_refused_not_wrapped() {
        let policy = ResponseCachePolicy {
            id: "c".into(),
            ttl: None,
            max_body_bytes: Some(u64::MAX),
            max_head_bytes: Some(u64::MAX),
            max_bytes: None,
            vary: Vec::new(),
            ignore_request_headers: Vec::new(),
            bypass_request_headers: Vec::new(),
            bypass_query_params: Vec::new(),
            revision: None,
            partition: None,
        };
        let store = compile_store(&ResponseCacheStore {
            max_total_bytes: None,
            max_entries: None,
            max_fill_bytes: None,
            fill_timeout_ms: None,
        });
        let mut problems = Vec::new();
        check_policy(&policy, 0, Some(&store), &mut problems);
        let found: Vec<_> = problems.iter().map(|p| p.pointer.as_str()).collect();
        assert_eq!(
            found,
            [
                "/spec/policies/0/max_body_bytes",
                "/spec/policies/0/max_body_bytes"
            ]
        );
    }
}
