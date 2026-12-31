use gateway_config::{
    CompiledConfig, CompiledRoute, FailureMode, Operations, Policy, PreflightDecision, Problem,
    RequestMeta, has_dot_segment, select_preflight, select_route_match,
};
use gateway_runtime::explain_cache;
use serde_json::{Value, json};

use crate::cli::{ExplainArgs, Output};
use crate::{config_file, exit, output};

pub const INVALID_REQUEST: &str = "INVALID_REQUEST";
pub const UNKNOWN_LISTENER: &str = "UNKNOWN_LISTENER";

pub fn run(args: &ExplainArgs) -> u8 {
    let config = match config_file::load(&args.config) {
        Ok(config) => config,
        Err(error) => {
            output::problems(args.output, &error.problems);
            return error.exit_code;
        }
    };
    let request = match build_request(args) {
        Ok(request) => request,
        Err(problem) => {
            output::problems(args.output, &[problem]);
            return exit::USAGE;
        }
    };
    if let Some(listener) = &args.listener
        && !config.listeners.iter().any(|l| &l.id == listener)
    {
        let problem = Problem::new(UNKNOWN_LISTENER, "", "no listener has this ID");
        output::problems(args.output, &[problem]);
        return exit::USAGE;
    }

    // A CORS preflight is routed with its Access-Control-Request-Method,
    // exactly as at runtime (E1 spec §3.4); anything else as given.
    let preflight = select_preflight(&config, &request);
    let selected = match &preflight {
        Some(preflight) => Some((preflight.route, 0)),
        None => select_route_match(&config, &request),
    };
    let route = selected.map(|(route, _)| route);
    // What the route's filters do to the request (E1b); a preflight is
    // answered by the gateway and never forwarded, so it has none.
    let rewrite = match (&preflight, selected) {
        (None, Some((route, index))) => rewrite_block(route, index, &request),
        _ => None,
    };
    // The response cache's decision for the request as given; a preflight is
    // answered by the gateway and never cached.
    let cache = match (&preflight, selected) {
        (None, Some((route, _))) => {
            let (target, host) = match &rewrite {
                Some(r) => (r.effective_target.clone(), r.effective_host.clone()),
                None => (
                    match request.query() {
                        Some(query) => format!("{}?{query}", request.path()),
                        None => request.path().to_string(),
                    },
                    None,
                ),
            };
            // The proxy sees the Host the client sent; `--host` stands for it.
            let mut headers = request.headers().to_vec();
            if !headers.iter().any(|(name, _)| name == "host") {
                headers.push(("host".to_string(), request.host().to_string()));
            }
            explain_cache(route, request.method(), &headers, &target, host.as_deref())
        }
        _ => None,
    };
    let cors_preflight = preflight.as_ref().map(|p| match &p.decision {
        PreflightDecision::Allowed { .. } => json!({
            "policy_id": p.cors.policy_id, "status": 204, "reason": Value::Null,
        }),
        PreflightDecision::Denied(denial) => json!({
            "policy_id": p.cors.policy_id, "status": 403, "reason": denial.as_str(),
        }),
    });
    match args.output {
        Output::Json => output::json(&match route {
            Some(route) => {
                let mut body = json!({
                "matched": true,
                "evaluation_scope": "static-routing-only",
                "listener_id": route.listener_id,
                "route_id": route.id,
                "action": {
                    "type": "forward",
                    "backend_refs": route.backend_refs.iter().map(|b| json!({
                        "backend_id": b.backend_id,
                        "weight": b.weight,
                    })).collect::<Vec<Value>>(),
                },
                "policy_ids": route.policy_ids,
                "plugin_ids": route.plugin_ids,
                "plugins": plugins_json(&config, route),
                });
                if let Some(cors_preflight) = cors_preflight {
                    body["cors_preflight"] = cors_preflight;
                }
                if let Some(authentication) = authentication_json(&config, route) {
                    body["authentication"] = authentication;
                }
                if let Some(rewrite) = &rewrite {
                    body["rewrite"] = rewrite.json();
                }
                if let Some(cache) = &cache {
                    body["cache"] = cache.to_json();
                }
                body
            }
            None => json!({
                "matched": false,
                "evaluation_scope": "static-routing-only",
                "listener_id": Value::Null,
                "route_id": Value::Null,
                "action": Value::Null,
            }),
        }),
        Output::Text => match route {
            Some(route) => {
                let targets: Vec<String> = route
                    .backend_refs
                    .iter()
                    .map(|b| format!("{} (weight {})", b.backend_id, b.weight))
                    .collect();
                println!(
                    "route `{}` on listener `{}` -> forward to {}",
                    route.id,
                    route.listener_id,
                    targets.join(", ")
                );
                if let Some(p) = &preflight {
                    match &p.decision {
                        PreflightDecision::Allowed { .. } => println!(
                            "CORS preflight answered by the gateway: 204 (policy `{}`)",
                            p.cors.policy_id
                        ),
                        PreflightDecision::Denied(denial) => println!(
                            "CORS preflight refused: 403, {} (policy `{}`)",
                            denial.as_str().replace('_', " "),
                            p.cors.policy_id
                        ),
                    }
                }
                if let Some(rewrite) = &rewrite {
                    println!(
                        "rewrite: {} -> {}",
                        rewrite.original_target, rewrite.effective_target
                    );
                    if let Some(host) = &rewrite.effective_host {
                        println!("rewrite host: {host}");
                    }
                }
                for line in authentication_lines(&config, route) {
                    println!("{line}");
                }
                if let Some(cache) = &cache {
                    match cache.bypass {
                        None => println!(
                            "cache: the request would be looked up (policy `{}`)",
                            cache.policy_id
                        ),
                        Some(reason) => println!(
                            "cache: the request would not use the cache, {} (policy `{}`)",
                            reason.replace('_', " "),
                            cache.policy_id
                        ),
                    }
                }
                for plugin in &route.plugin_ids {
                    if let Some(line) = plugin_line(&config, plugin) {
                        println!("{line}");
                    }
                }
                println!("static routing only: policies and plugins were not evaluated");
            }
            None => println!(
                "no route matches {} {} {}",
                args.method, args.host, args.path
            ),
        },
    }
    exit::OK
}

/// What a route authenticates and authorizes with: the authenticators in
/// policy order, with the header and the key set of an API key policy, and
/// the authorization policies. Ids and header names only: nothing here reads
/// a credential, a consumer or a secret. `None` for a route that binds none
/// of these, so the output of such a route is unchanged.
fn authentication_json(config: &CompiledConfig, route: &CompiledRoute) -> Option<Value> {
    let (authenticators, authorization) = route_auth(config, route);
    if authenticators.is_empty() && authorization.is_empty() {
        return None;
    }
    Some(json!({
        "authenticators": authenticators,
        "authorization_policy_ids": authorization,
    }))
}

fn authentication_lines(config: &CompiledConfig, route: &CompiledRoute) -> Vec<String> {
    let (authenticators, authorization) = route_auth(config, route);
    let mut lines: Vec<String> = authenticators
        .iter()
        .map(|a| match a["method"].as_str() {
            Some("api_key") => format!(
                "authentication: API key `{}` in header `{}` (key set `{}`)",
                a["policy_id"].as_str().unwrap_or(""),
                a["header"].as_str().unwrap_or(""),
                a["credential_set"].as_str().unwrap_or("")
            ),
            Some("client_cert") => match a["credential_set"].as_str() {
                Some(set) => format!(
                    "authentication: client certificate `{}` (key set `{set}`)",
                    a["policy_id"].as_str().unwrap_or("")
                ),
                None => format!(
                    "authentication: client certificate `{}`",
                    a["policy_id"].as_str().unwrap_or("")
                ),
            },
            Some("introspection") => format!(
                "authentication: token introspection `{}`",
                a["policy_id"].as_str().unwrap_or("")
            ),
            _ => format!(
                "authentication: JWT `{}`",
                a["policy_id"].as_str().unwrap_or("")
            ),
        })
        .collect();
    if !authorization.is_empty() {
        lines.push(format!("authorization: {}", authorization.join(", ")));
    }
    lines
}

fn route_auth(config: &CompiledConfig, route: &CompiledRoute) -> (Vec<Value>, Vec<String>) {
    let mut authenticators = Vec::new();
    let mut authorization = Vec::new();
    for id in &route.policy_ids {
        match config.native.spec.policies.iter().find(|p| p.id() == id) {
            Some(Policy::Jwt(_)) => {
                authenticators.push(json!({ "policy_id": id, "method": "jwt" }));
            }
            Some(Policy::ApiKey(key)) => authenticators.push(json!({
                "policy_id": id,
                "method": "api_key",
                "header": key.header_name(),
                "credential_set": key.credential_set,
                "forward_credential": key.forward_credential.unwrap_or(false),
            })),
            Some(Policy::ClientCert(cert)) => {
                let mut entry = json!({ "policy_id": id, "method": "client_cert" });
                if let Some(set) = &cert.credential_set {
                    entry["credential_set"] = json!(set);
                }
                authenticators.push(entry);
            }
            Some(Policy::Introspection(_)) => {
                authenticators.push(json!({ "policy_id": id, "method": "introspection" }));
            }
            Some(Policy::Authorization(_)) => authorization.push(id.clone()),
            _ => {}
        }
    }
    (authenticators, authorization)
}

/// One entry per plugin the route binds, in `plugin_ids` order. Python
/// entries show their defaults resolved; nothing here calls a plugin.
fn plugins_json(config: &CompiledConfig, route: &CompiledRoute) -> Vec<Value> {
    route
        .plugin_ids
        .iter()
        .filter_map(|id| {
            if let Some(plugin) = config.python_plugin(id) {
                return Some(json!({
                    "id": plugin.id,
                    "kind": "python",
                    "server": plugin.server,
                    "plugin": plugin.plugin,
                    "failure_mode": failure_mode_name(plugin.failure_mode),
                    "deadline_ms": plugin.deadline_ms,
                    "allow_reject": plugin.allow_reject,
                }));
            }
            let lua = config
                .native
                .spec
                .plugins
                .iter()
                .find(|p| p.id() == id)
                .and_then(|p| p.as_lua());
            // Compilation guarantees a bound id is a Python or a Lua plugin; never drop one silently.
            debug_assert!(
                lua.is_some(),
                "route binds plugin `{id}`, which is neither Python nor Lua"
            );
            let lua = lua?;
            Some(json!({ "id": lua.id, "kind": "lua", "bundle": lua.bundle }))
        })
        .collect()
}

fn plugin_line(config: &CompiledConfig, id: &str) -> Option<String> {
    let plugin = config.python_plugin(id)?;
    Some(format!(
        "plugin `{}`: Python `{}` on server `{}` (fail {}, deadline {} ms)",
        plugin.id,
        plugin.plugin,
        plugin.server,
        failure_mode_name(plugin.failure_mode),
        plugin.deadline_ms
    ))
}

fn failure_mode_name(mode: FailureMode) -> &'static str {
    match mode {
        FailureMode::Closed => "closed",
        FailureMode::Open => "open",
    }
}

/// The `rewrite` block of the explain output (E1 spec §10.2): targets
/// include the query, so the query modifier is visible.
struct Rewrite {
    original_target: String,
    effective_target: String,
    effective_host: Option<String>,
    request_headers: Option<Value>,
    response_headers: Option<Value>,
}

impl Rewrite {
    fn json(&self) -> Value {
        json!({
            "original_target": self.original_target,
            "effective_target": self.effective_target,
            "effective_host": self.effective_host,
            "request_headers": self.request_headers,
            "response_headers": self.response_headers,
        })
    }
}

fn rewrite_block(
    route: &CompiledRoute,
    match_index: usize,
    request: &RequestMeta,
) -> Option<Rewrite> {
    let filters = route.filters.as_ref()?;
    // The proxy refuses a dot segment (400) and a target it cannot parse
    // before it routes; describing a rewrite of one would show a request
    // that is never forwarded, with an effective path that has a dot segment.
    if has_dot_segment(request.path()) || !forwardable(request) {
        return None;
    }
    let effective = filters.effective(
        &route.matches[match_index].path,
        request.path(),
        request.query(),
    );
    let original_target = match request.query() {
        Some(query) => format!("{}?{query}", request.path()),
        None => request.path().to_string(),
    };
    Some(Rewrite {
        original_target,
        effective_target: effective.target(),
        effective_host: effective.host,
        request_headers: filters.request_headers.as_ref().map(operations_json),
        response_headers: filters.response_headers.as_ref().map(operations_json),
    })
}

/// Whether the path and query are visible ASCII without `#`: what the proxy
/// can put in a request target.
fn forwardable(request: &RequestMeta) -> bool {
    let visible = |text: &str| {
        text.bytes()
            .all(|b| (0x21..=0x7e).contains(&b) && b != b'#')
    };
    visible(request.path()) && request.query().is_none_or(visible)
}

fn operations_json(operations: &Operations) -> Value {
    let pairs = |list: &[(String, String)]| -> Vec<Value> {
        list.iter()
            .map(|(name, value)| json!({ "name": name, "value": value }))
            .collect()
    };
    json!({
        "set": pairs(&operations.set),
        "add": pairs(&operations.add),
        "remove": operations.remove,
    })
}

fn build_request(args: &ExplainArgs) -> Result<RequestMeta, Problem> {
    let mut request = RequestMeta::new(&args.host, &args.method, &args.path)
        .map_err(|e| Problem::new(INVALID_REQUEST, "", e.to_string()))?;
    for header in &args.headers {
        let (name, value) = header.split_once(':').ok_or_else(|| {
            Problem::new(INVALID_REQUEST, "", "--header must look like `Name: Value`")
        })?;
        request = request.with_header(name.trim(), value.trim());
    }
    if let Some(listener) = &args.listener {
        request = request.with_listener(listener.clone());
    }
    Ok(request)
}
