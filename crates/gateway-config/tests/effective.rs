mod common;

use gateway_config::{
    CompileContext, CompiledConfig, PathRule, RequestMeta, compile_config, has_dot_segment,
    parse_config, select_route_match,
};
use serde_json::{Value, json};

fn compile(doc: &Value) -> CompiledConfig {
    compile_config(
        parse_config(&common::bytes(doc)).unwrap(),
        &CompileContext::standalone(),
    )
    .unwrap()
}

fn vectors() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../contracts/config/test-vectors/url-rewrite-v1.json"
    );
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

/// One route on `api.localhost` with one match and the given filters.
fn config(path_match: Value, filters: Value) -> CompiledConfig {
    let mut doc = common::minimal();
    let route = &mut doc["spec"]["routes"][0];
    route["hostnames"] = json!(["api.localhost"]);
    route["matches"] = json!([{ "path": path_match, "methods": ["GET"] }]);
    route["filters"] = filters;
    compile(&doc)
}

/// The effective target (`path?query`) the route's filters produce for `target`.
fn effective_target(config: &CompiledConfig, target: &str) -> String {
    let request = RequestMeta::new("api.localhost", "GET", target).unwrap();
    let (route, index) = select_route_match(config, &request).expect("a route");
    let filters = route.filters.as_ref().expect("filters");
    let effective = filters.effective(&route.matches[index].path, request.path(), request.query());
    assert!(
        !has_dot_segment(&effective.path),
        "{target}: effective path {:?} has a dot segment",
        effective.path
    );
    effective.target()
}

#[test]
fn every_path_vector_gives_its_effective_target() {
    let vectors = vectors();
    assert_eq!(vectors["version"], 1);
    let cases = vectors["path_cases"].as_array().unwrap();
    assert!(cases.len() >= 22);
    for case in cases {
        let config = config(
            case["match"].clone(),
            json!([{ "type": "url_rewrite", "path": case["rewrite"] }]),
        );
        let target = effective_target(&config, case["request"].as_str().unwrap());
        assert_eq!(
            target,
            case["effective"].as_str().unwrap(),
            "{}",
            case["name"]
        );
        // The effective path has no dot segment: the value has none and the rest starts at a boundary.
        let path = target.split('?').next().unwrap();
        assert!(!has_dot_segment(path), "{}: {target}", case["name"]);
    }
}

#[test]
fn every_host_vector_gives_its_effective_target_and_host() {
    let vectors = vectors();
    let cases = vectors["host_cases"].as_array().unwrap();
    assert!(cases.len() >= 2);
    for case in cases {
        let config = config(
            case["match"].clone(),
            json!([{ "type": "url_rewrite", "hostname": case["hostname"] }]),
        );
        let request =
            RequestMeta::new("api.localhost", "GET", case["request"].as_str().unwrap()).unwrap();
        let (route, index) = select_route_match(&config, &request).expect("a route");
        let effective = route.filters.as_ref().unwrap().effective(
            &route.matches[index].path,
            request.path(),
            request.query(),
        );
        assert_eq!(
            effective.target(),
            case["effective"].as_str().unwrap(),
            "{}",
            case["name"]
        );
        assert_eq!(
            effective.host.as_deref(),
            case["effective_host"].as_str(),
            "{}",
            case["name"]
        );
    }
}

#[test]
fn every_query_vector_gives_its_effective_target() {
    let vectors = vectors();
    let cases = vectors["query_cases"].as_array().unwrap();
    assert!(cases.len() >= 26);
    for case in cases {
        let pairs = |key: &str| -> Value {
            Value::Array(
                case["query"][key]
                    .as_array()
                    .map(Vec::as_slice)
                    .unwrap_or_default()
                    .iter()
                    .map(|pair| json!({ "name": pair[0], "value": pair[1] }))
                    .collect(),
            )
        };
        let mut modifier = json!({ "type": "request_query_modifier" });
        for key in ["set", "add"] {
            if case["query"].get(key).is_some() {
                modifier[key] = pairs(key);
            }
        }
        if let Some(remove) = case["query"].get("remove") {
            modifier["remove"] = remove.clone();
        }
        let config = config(
            json!({ "type": "PathPrefix", "value": "/p" }),
            json!([modifier]),
        );
        assert_eq!(
            effective_target(&config, case["request"].as_str().unwrap()),
            case["effective"].as_str().unwrap(),
            "{}",
            case["name"]
        );
    }
}

#[test]
fn the_query_modifier_and_the_url_rewrite_compose() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/v1" }),
        json!([
            { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] },
            { "type": "url_rewrite", "hostname": "Orders.Internal", "path": { "type": "replace_prefix_match", "value": "/orders" } },
        ]),
    );
    let request = RequestMeta::new("api.localhost", "GET", "/v1/7?debug=1&x=2").unwrap();
    let (route, index) = select_route_match(&config, &request).unwrap();
    let effective = route.filters.as_ref().unwrap().effective(
        &route.matches[index].path,
        request.path(),
        request.query(),
    );
    assert_eq!(effective.path, "/orders/7");
    assert_eq!(effective.query.as_deref(), Some("x=2&format=json"));
    assert_eq!(effective.host.as_deref(), Some("orders.internal"));
    assert_eq!(effective.target(), "/orders/7?x=2&format=json");
}

#[test]
fn without_a_rewrite_the_path_and_host_are_untouched() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/p" }),
        json!([{ "type": "request_header_modifier", "remove": ["x-a"] }]),
    );
    let request = RequestMeta::new("api.localhost", "GET", "/p/a%2Fb?x=1").unwrap();
    let (route, index) = select_route_match(&config, &request).unwrap();
    let effective = route.filters.as_ref().unwrap().effective(
        &route.matches[index].path,
        request.path(),
        request.query(),
    );
    assert_eq!(effective.target(), "/p/a%2Fb?x=1");
    assert_eq!(effective.host, None);
    assert!(matches!(route.matches[index].path, PathRule::Prefix(_)));
}

#[test]
fn header_operations_remove_then_set_then_add() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/p" }),
        json!([{
            "type": "request_header_modifier",
            "set": [{ "name": "x-set", "value": "new" }],
            "add": [{ "name": "x-add", "value": "two" }],
            "remove": ["x-remove"]
        }]),
    );
    let operations = config.routes[0]
        .filters
        .as_ref()
        .unwrap()
        .request_headers
        .as_ref()
        .unwrap();
    let mut headers: Vec<(String, String)> = [
        ("x-set", "old1"),
        ("x-keep", "k"),
        ("x-remove", "r1"),
        ("x-add", "one"),
        ("x-set", "old2"),
        ("x-remove", "r2"),
    ]
    .map(|(n, v)| (n.to_string(), v.to_string()))
    .to_vec();
    operations.apply_to_headers(&mut headers);
    let pairs: Vec<(&str, &str)> = headers
        .iter()
        .map(|(n, v)| (n.as_str(), v.as_str()))
        .collect();
    assert_eq!(
        pairs,
        [
            ("x-keep", "k"),
            ("x-add", "one"),
            ("x-set", "new"),
            ("x-add", "two")
        ]
    );
}

#[test]
fn header_names_compare_case_insensitively() {
    let config = config(
        json!({ "type": "PathPrefix", "value": "/p" }),
        json!([{
            "type": "request_header_modifier",
            "set": [{ "name": "x-set", "value": "new" }],
            "remove": ["x-remove"]
        }]),
    );
    let operations = config.routes[0]
        .filters
        .as_ref()
        .unwrap()
        .request_headers
        .as_ref()
        .unwrap();
    let mut headers: Vec<(String, String)> = [("X-Remove", "r"), ("X-SET", "old"), ("x-keep", "k")]
        .map(|(n, v)| (n.to_string(), v.to_string()))
        .to_vec();
    operations.apply_to_headers(&mut headers);
    assert_eq!(
        headers,
        [
            ("x-keep".to_string(), "k".to_string()),
            ("x-set".to_string(), "new".to_string())
        ]
    );
}

#[test]
fn the_selecting_match_of_a_route_is_the_one_whose_prefix_is_replaced() {
    let mut doc = common::minimal();
    let route = &mut doc["spec"]["routes"][0];
    route["hostnames"] = json!(["api.localhost"]);
    // Both matches accept `/a/b/x`; the longer prefix selects, in either order.
    route["matches"] = json!([
        { "path": { "type": "PathPrefix", "value": "/a" }, "methods": ["GET"] },
        { "path": { "type": "PathPrefix", "value": "/a/b" }, "methods": ["GET"] },
    ]);
    route["filters"] = json!([{ "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/z" } }]);
    let config = compile(&doc);
    assert_eq!(effective_target(&config, "/a/b/x"), "/z/x");
    assert_eq!(effective_target(&config, "/a/c"), "/z/c");
}
