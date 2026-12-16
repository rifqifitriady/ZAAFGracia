mod common;

use gateway_config::{
    CompileContext, CompiledConfig, PreflightDecision, PreflightDenial, RequestMeta,
    RequestMetaError, compile_config, parse_config, select_preflight, select_route,
    select_route_match,
};
use serde_json::{Value, json};

fn compile(doc: &Value) -> CompiledConfig {
    compile_config(
        parse_config(&common::bytes(doc)).unwrap(),
        &CompileContext::standalone(),
    )
    .unwrap()
}

fn selected<'a>(config: &'a CompiledConfig, request: &RequestMeta) -> Option<&'a str> {
    select_route(config, request).map(|r| r.id.as_str())
}

fn get(host: &str, target: &str) -> RequestMeta {
    RequestMeta::new(host, "GET", target).unwrap()
}

fn route(id: &str, path_type: &str, path: &str) -> Value {
    json!({
        "id": id,
        "listener_id": "http",
        "hostnames": ["api.localhost"],
        "matches": [ { "path": { "type": path_type, "value": path }, "methods": ["GET"] } ],
        "action": { "type": "forward", "backend_refs": [ { "backend_id": "echo", "weight": 1 } ] },
        "policy_ids": [],
        "plugin_ids": []
    })
}

fn with_routes(routes: Vec<Value>) -> CompiledConfig {
    let mut doc = common::minimal();
    doc["spec"]["routes"] = Value::Array(routes);
    compile(&doc)
}

#[test]
fn path_prefix_obeys_segment_boundary() {
    let config = compile(&common::minimal());
    assert_eq!(
        selected(&config, &get("api.localhost", "/api")),
        Some("echo-route")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/orders")),
        Some("echo-route")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/")),
        Some("echo-route")
    );
    assert_eq!(selected(&config, &get("api.localhost", "/apix")), None);
    assert_eq!(selected(&config, &get("api.localhost", "/")), None);
}

#[test]
fn trailing_slash_in_prefix_is_ignored() {
    let config = with_routes(vec![route("r", "PathPrefix", "/api/")]);
    assert_eq!(selected(&config, &get("api.localhost", "/api")), Some("r"));
    assert_eq!(selected(&config, &get("api.localhost", "/apix")), None);
}

#[test]
fn root_prefix_matches_everything() {
    let config = with_routes(vec![route("r", "PathPrefix", "/")]);
    assert_eq!(selected(&config, &get("api.localhost", "/")), Some("r"));
    assert_eq!(
        selected(&config, &get("api.localhost", "/anything/else")),
        Some("r")
    );
}

#[test]
fn exact_is_byte_equal_on_the_raw_path() {
    let config = with_routes(vec![route("r", "Exact", "/a%2Fb")]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/a%2Fb")),
        Some("r")
    );
    assert_eq!(selected(&config, &get("api.localhost", "/a/b")), None);
    assert_eq!(selected(&config, &get("api.localhost", "/a%2fb")), None);
}

#[test]
fn method_must_be_listed() {
    let config = compile(&common::minimal());
    let delete = RequestMeta::new("api.localhost", "DELETE", "/api").unwrap();
    let post = RequestMeta::new("api.localhost", "POST", "/api").unwrap();
    assert_eq!(selected(&config, &delete), None);
    assert_eq!(selected(&config, &post), Some("echo-route"));
}

#[test]
fn host_ignores_port_case_and_trailing_dot() {
    let config = compile(&common::minimal());
    assert_eq!(
        selected(&config, &get("API.localhost:8080", "/api")),
        Some("echo-route")
    );
    assert_eq!(
        selected(&config, &get("api.localhost.", "/api")),
        Some("echo-route")
    );
    assert_eq!(selected(&config, &get("other.localhost", "/api")), None);
    assert_eq!(selected(&config, &get("", "/api")), None);
}

#[test]
fn listener_restricts_candidates() {
    let config = compile(&common::minimal());
    assert_eq!(
        selected(&config, &get("api.localhost", "/api").with_listener("http")),
        Some("echo-route")
    );
    assert_eq!(
        selected(
            &config,
            &get("api.localhost", "/api").with_listener("other")
        ),
        None
    );
}

#[test]
fn exact_beats_prefix_then_longer_path_wins() {
    let config = with_routes(vec![
        route("short-prefix", "PathPrefix", "/api"),
        route("long-prefix", "PathPrefix", "/api/orders"),
        route("exact", "Exact", "/api/orders"),
    ]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/orders")),
        Some("exact")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/orders/7")),
        Some("long-prefix")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/api/users")),
        Some("short-prefix")
    );
}

#[test]
fn more_predicates_win_then_configuration_order() {
    let mut versioned = route("versioned", "PathPrefix", "/api");
    versioned["matches"][0]["headers"] = json!([{ "name": "X-Version", "value": "v2" }]);
    let config = with_routes(vec![
        route("first", "PathPrefix", "/api"),
        route("second", "PathPrefix", "/api"),
        versioned,
    ]);
    let plain = get("api.localhost", "/api/x");
    let v2 = get("api.localhost", "/api/x").with_header("x-version", "v2");
    assert_eq!(selected(&config, &plain), Some("first"));
    assert_eq!(selected(&config, &v2), Some("versioned"));
}

#[test]
fn header_names_are_case_insensitive_values_exact_and_any_value_counts() {
    let mut r = route("r", "PathPrefix", "/");
    r["matches"][0]["headers"] = json!([{ "name": "X-Tenant", "value": "Blue" }]);
    let config = with_routes(vec![r]);
    let hit = get("api.localhost", "/")
        .with_header("x-tenant", "red")
        .with_header("X-TENANT", "Blue");
    let miss = get("api.localhost", "/").with_header("x-tenant", "blue");
    assert_eq!(selected(&config, &hit), Some("r"));
    assert_eq!(selected(&config, &miss), None);
}

#[test]
fn query_predicates_use_raw_encoded_pairs() {
    let mut r = route("r", "PathPrefix", "/");
    r["matches"][0]["query_params"] = json!([{ "name": "version", "value": "a%20b=c" }]);
    let config = with_routes(vec![r]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/x?y=1&version=a%20b=c")),
        Some("r")
    );
    assert_eq!(
        selected(&config, &get("api.localhost", "/x?version=a b=c")),
        None
    );
    assert_eq!(selected(&config, &get("api.localhost", "/x")), None);
}

#[test]
fn request_meta_rejects_bad_method_and_target() {
    assert_eq!(
        RequestMeta::new("h", "", "/").unwrap_err(),
        RequestMetaError::InvalidMethod
    );
    assert_eq!(
        RequestMeta::new("h", "GE T", "/").unwrap_err(),
        RequestMetaError::InvalidMethod
    );
    assert_eq!(
        RequestMeta::new("h", "GET", "*").unwrap_err(),
        RequestMetaError::InvalidTarget
    );
    assert_eq!(
        RequestMeta::new("h", "GET", "http://h/").unwrap_err(),
        RequestMetaError::InvalidTarget
    );
}

#[test]
fn request_and_compiled_host_normalisation_agree() {
    let mut r = route("r", "PathPrefix", "/");
    r["hostnames"] = json!(["API.Localhost."]);
    let config = with_routes(vec![r]);
    for host in ["api.localhost", "API.LOCALHOST:8080", "api.localhost.:80"] {
        assert_eq!(selected(&config, &get(host, "/")), Some("r"), "{host}");
    }
}

#[test]
fn global_order_is_filtered_by_listener_and_host() {
    // The higher-precedence Exact route belongs to another host; it must not
    // shadow the prefix route that matches this host.
    let mut other = route("other-exact", "Exact", "/api");
    other["hostnames"] = json!(["other.localhost"]);
    let config = with_routes(vec![route("mine", "PathPrefix", "/api"), other]);
    assert_eq!(
        selected(&config, &get("api.localhost", "/api")),
        Some("mine")
    );
    assert_eq!(
        selected(&config, &get("other.localhost", "/api")),
        Some("other-exact")
    );
}

// --- E1a: CORS preflight route selection --------------------------------------

/// Two routes on `/api`: `reads` (GET, with CORS) and `writes` (POST, no CORS).
fn cors_config() -> CompiledConfig {
    let mut doc = common::minimal();
    let mut reads = route("reads", "PathPrefix", "/api");
    reads["policy_ids"] = json!(["web"]);
    let mut writes = route("writes", "PathPrefix", "/api");
    writes["matches"][0]["methods"] = json!(["POST", "OPTIONS"]);
    doc["spec"]["routes"] = json!([reads, writes]);
    doc["spec"]["policies"] = json!([{
        "id": "web", "kind": "cors", "allow_origins": ["https://app.example.com"],
        "allow_methods": ["GET"], "allow_headers": ["x-api-version"]
    }]);
    compile(&doc)
}

fn options(headers: &[(&str, &str)]) -> RequestMeta {
    headers.iter().fold(
        RequestMeta::new("api.localhost", "OPTIONS", "/api/orders").unwrap(),
        |meta, (name, value)| meta.with_header(name, value),
    )
}

#[test]
fn a_preflight_is_routed_with_its_requested_method() {
    let config = cors_config();
    let preflight = select_preflight(
        &config,
        &options(&[
            ("Origin", "https://app.example.com"),
            ("Access-Control-Request-Method", "GET"),
            ("Access-Control-Request-Headers", "X-Api-Version"),
        ]),
    )
    .unwrap();
    assert_eq!(preflight.route.id, "reads");
    assert_eq!(preflight.cors.policy_id, "web");
    assert_eq!(
        preflight.decision,
        PreflightDecision::Allowed {
            allow_origin: "https://app.example.com".into()
        }
    );
    let denied = select_preflight(
        &config,
        &options(&[
            ("Origin", "https://evil.example"),
            ("Access-Control-Request-Method", "GET"),
        ]),
    )
    .unwrap();
    assert_eq!(
        denied.decision,
        PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
    );
    let two_origins = select_preflight(
        &config,
        &options(&[
            ("Origin", "https://app.example.com"),
            ("Origin", "https://app.example.com"),
            ("Access-Control-Request-Method", "GET"),
        ]),
    )
    .unwrap();
    assert_eq!(
        two_origins.decision,
        PreflightDecision::Denied(PreflightDenial::OriginNotAllowed)
    );
}

#[test]
fn anything_else_is_an_ordinary_options_request() {
    let config = cors_config();
    let acrm = ("Access-Control-Request-Method", "GET");
    let origin = ("Origin", "https://app.example.com");
    // No Origin, no or a repeated or unknown ACRM.
    assert!(select_preflight(&config, &options(&[acrm])).is_none());
    assert!(select_preflight(&config, &options(&[origin])).is_none());
    assert!(select_preflight(&config, &options(&[origin, acrm, acrm])).is_none());
    assert!(
        select_preflight(
            &config,
            &options(&[origin, ("Access-Control-Request-Method", "get")])
        )
        .is_none()
    );
    // The requested method's route binds no CORS policy: ordinary OPTIONS,
    // which here selects `writes` (it lists OPTIONS).
    let post = options(&[origin, ("Access-Control-Request-Method", "POST")]);
    assert!(select_preflight(&config, &post).is_none());
    assert_eq!(selected(&config, &post), Some("writes"));
    // Not OPTIONS.
    let get = get("api.localhost", "/api/x").with_header("origin", "https://app.example.com");
    assert!(
        select_preflight(
            &config,
            &get.with_header("access-control-request-method", "GET")
        )
        .is_none()
    );
}

#[test]
fn select_route_match_returns_the_index_of_the_selecting_match() {
    let mut doc = common::minimal();
    doc["spec"]["routes"][0]["hostnames"] = json!(["api.localhost"]);
    doc["spec"]["routes"][0]["matches"] = json!([
        { "path": { "type": "PathPrefix", "value": "/a" }, "methods": ["GET"] },
        { "path": { "type": "Exact", "value": "/b" }, "methods": ["GET"] },
        { "path": { "type": "PathPrefix", "value": "/c" }, "methods": ["POST"] },
    ]);
    let config = compile(&doc);
    let found = |method: &str, target: &str| {
        let request = RequestMeta::new("api.localhost", method, target).unwrap();
        select_route_match(&config, &request).map(|(route, index)| (route.id.clone(), index))
    };
    assert_eq!(found("GET", "/a/x"), Some(("echo-route".to_string(), 0)));
    assert_eq!(found("GET", "/b"), Some(("echo-route".to_string(), 1)));
    assert_eq!(found("POST", "/c"), Some(("echo-route".to_string(), 2)));
    assert_eq!(found("GET", "/c"), None);
    // `select_route` agrees on the route.
    let request = RequestMeta::new("api.localhost", "GET", "/b").unwrap();
    assert_eq!(selected(&config, &request), Some("echo-route"));
}
