//! `api_key` policies and `credential_sets`: what the parser, the structure
//! check and the compiler accept and refuse.

mod common;

use gateway_config::{CompileContext, ConfigError, compile_config, parse_config};
use serde_json::{Value, json};

fn key_policy(id: &str, extra: Value) -> Value {
    let mut policy = json!({"id": id, "kind": "api_key", "credential_set": "partners"});
    for (k, v) in extra.as_object().cloned().unwrap_or_default() {
        policy[k] = v;
    }
    policy
}

fn authz(id: &str, body: Value) -> Value {
    let mut policy = body;
    policy["id"] = json!(id);
    policy["kind"] = json!("authorization");
    policy
}

fn jwt(id: &str) -> Value {
    json!({
        "id": id, "kind": "jwt", "algorithm": "RS256", "issuer": "https://issuer.example.test",
        "audience": "orders", "jwks_url": "https://issuer.example.test/jwks",
        "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 30
    })
}

fn doc(policies: Value, bound: &[&str]) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["credential_sets"] = json!([{"id": "partners", "kind": "api_key"}]);
    doc["spec"]["policies"] = policies;
    doc["spec"]["routes"][0]["policy_ids"] = json!(bound);
    doc
}

fn problems(doc: &Value) -> Vec<(&'static str, String)> {
    let result: Result<_, ConfigError> = parse_config(&common::bytes(doc))
        .and_then(|c| compile_config(c, &CompileContext::standalone()));
    match result {
        Ok(_) => Vec::new(),
        Err(e) => e
            .problems
            .into_iter()
            .map(|p| (p.code, p.pointer))
            .collect(),
    }
}

fn scoped() -> Value {
    authz("authz", json!({"require": {"scopes_any": ["orders:read"]}}))
}

#[test]
fn a_key_policy_with_an_authorization_policy_compiles() {
    let policies = json!([key_policy("key", json!({})), scoped()]);
    assert_eq!(problems(&doc(policies, &["key", "authz"])), []);
}

#[test]
fn a_route_without_authorization_needs_allow_any_authenticated() {
    let bare = json!([key_policy("key", json!({}))]);
    assert_eq!(
        problems(&doc(bare, &["key"])),
        [(
            "MISSING_DEPENDENCY",
            "/spec/routes/0/policy_ids".to_string()
        )]
    );
    let open = json!([key_policy("key", json!({"allow_any_authenticated": true}))]);
    assert_eq!(problems(&doc(open, &["key"])), []);
}

#[test]
fn the_key_set_must_be_declared_with_the_right_kind() {
    let mut d = doc(
        json!([
            key_policy("key", json!({"credential_set": "other"})),
            scoped()
        ]),
        &["key", "authz"],
    );
    assert_eq!(
        problems(&d),
        [(
            "UNKNOWN_REFERENCE",
            "/spec/policies/0/credential_set".to_string()
        )]
    );
    d["spec"]["credential_sets"] = json!([{"id": "partners", "kind": "client_cert"}]);
    d["spec"]["policies"][0]["credential_set"] = json!("partners");
    assert_eq!(
        problems(&d),
        [(
            "UNKNOWN_REFERENCE",
            "/spec/policies/0/credential_set".to_string()
        )]
    );
}

#[test]
fn duplicate_key_sets_and_out_of_range_posture_are_refused() {
    let mut d = doc(
        json!([key_policy("key", json!({})), scoped()]),
        &["key", "authz"],
    );
    d["spec"]["credential_sets"] = json!([
        {"id": "partners", "kind": "api_key", "max_stale_seconds": 119},
        {"id": "other", "kind": "api_key", "stale_grace_seconds": 604801}
    ]);
    let found = problems(&d);
    assert!(
        found.contains(&(
            "SCHEMA_VIOLATION",
            "/spec/credential_sets/0/max_stale_seconds".to_string()
        )),
        "{found:?}"
    );
    assert!(
        found.contains(&(
            "SCHEMA_VIOLATION",
            "/spec/credential_sets/1/stale_grace_seconds".to_string()
        )),
        "{found:?}"
    );
    d["spec"]["credential_sets"] = json!([
        {"id": "partners", "kind": "api_key"},
        {"id": "partners", "kind": "api_key"}
    ]);
    assert_eq!(
        problems(&d),
        [("DUPLICATE_ID", "/spec/credential_sets/1/id".to_string())]
    );
}

#[test]
fn key_headers_are_checked() {
    for header in [
        "authorization",
        "x_api_key",
        "X-Api-Key",
        "x-zaaf-auth-consumer",
        "cookie",
    ] {
        let d = doc(
            json!([key_policy("key", json!({"header": header})), scoped()]),
            &["key", "authz"],
        );
        assert_eq!(
            problems(&d),
            [("INVALID_VALUE", "/spec/policies/0/header".to_string())],
            "{header}"
        );
    }
    let ok = doc(
        json!([
            key_policy("key", json!({"header": "x-partner-key"})),
            scoped()
        ]),
        &["key", "authz"],
    );
    assert_eq!(problems(&ok), []);
}

#[test]
fn two_key_policies_on_one_route_conflict() {
    let policies = json!([
        key_policy("a", json!({})),
        key_policy("b", json!({"header": "x-other-key"})),
        scoped()
    ]);
    assert_eq!(
        problems(&doc(policies, &["a", "b", "authz"])),
        [(
            "CONFLICTING_POLICIES",
            "/spec/routes/0/policy_ids".to_string()
        )]
    );
}

#[test]
fn a_header_modifier_may_not_name_the_bound_key_header() {
    let mut d = doc(
        json!([key_policy("key", json!({})), scoped()]),
        &["key", "authz"],
    );
    d["spec"]["routes"][0]["filters"] = json!([
        {"type": "request_header_modifier", "set": [{"name": "x-api-key", "value": "v"}], "remove": ["x_api_key"]}
    ]);
    assert_eq!(
        problems(&d),
        [
            (
                "INVALID_VALUE",
                "/spec/routes/0/filters/0/set/0/name".to_string()
            ),
            (
                "INVALID_VALUE",
                "/spec/routes/0/filters/0/remove/0".to_string()
            ),
        ]
    );
}

#[test]
fn a_plugin_may_not_be_given_the_bound_key_header() {
    let mut d = doc(
        json!([key_policy("key", json!({})), scoped()]),
        &["key", "authz"],
    );
    d["spec"]["plugins"] = json!([{
        "id": "tier", "kind": "python", "server": "enrich", "plugin": "tier",
        "config": {}, "input_headers": ["x-request-source", "x_api_key"], "owned_headers": ["x-tier"]
    }]);
    d["spec"]["plugin_servers"] =
        json!([{ "id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock" }]);
    d["spec"]["routes"][0]["plugin_ids"] = json!(["tier"]);
    assert_eq!(
        problems(&d),
        [(
            "INVALID_VALUE",
            "/spec/plugins/0/input_headers/1".to_string()
        )]
    );
    // The same plugin on a route that binds no key policy is unaffected.
    d["spec"]["routes"][0]["policy_ids"] = json!([]);
    assert_eq!(problems(&d), []);
}

#[test]
fn claims_rules_need_a_jwt_policy() {
    let claims = authz(
        "authz",
        json!({"require": {"claims": [{"name": "region", "one_of": ["eu"]}]}}),
    );
    let d = doc(
        json!([key_policy("key", json!({})), claims.clone()]),
        &["key", "authz"],
    );
    assert_eq!(
        problems(&d),
        [(
            "MISSING_DEPENDENCY",
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
    // With a JWT policy that retains the claim the rule can match.
    let mut with_jwt = jwt("jwt");
    with_jwt["identity"] = json!({"claims": ["region"]});
    let d = doc(
        json!([key_policy("key", json!({})), with_jwt, claims]),
        &["key", "jwt", "authz"],
    );
    assert_eq!(problems(&d), []);
}

#[test]
fn consumer_rate_limits_accept_an_api_key_policy() {
    let limit = json!({"id": "per-consumer", "kind": "local_rate_limit", "rate_per_second": 5, "burst": 5, "key": "consumer"});
    let d = doc(
        json!([key_policy("key", json!({})), scoped(), limit.clone()]),
        &["key", "authz", "per-consumer"],
    );
    assert_eq!(problems(&d), []);
    let d = doc(json!([limit]), &["per-consumer"]);
    assert_eq!(
        problems(&d),
        [(
            "MISSING_DEPENDENCY",
            "/spec/routes/0/policy_ids/0".to_string()
        )]
    );
}

#[test]
fn a_document_without_key_sets_round_trips_without_the_field() {
    let d = common::minimal();
    let config = parse_config(&common::bytes(&d)).unwrap();
    let written = serde_json::to_value(&config.spec).unwrap();
    assert!(written.get("credential_sets").is_none());
}

#[test]
fn a_key_only_route_refuses_consumers_of_methods_it_does_not_produce() {
    let at = (
        "MISSING_DEPENDENCY",
        "/spec/routes/0/policy_ids/1".to_string(),
    );
    for method in ["jwt", "introspection", "client_cert"] {
        for side in ["require", "deny"] {
            let rule = authz(
                "authz",
                json!({ side: {"consumers_any": [format!("{method}:mallory")]} }),
            );
            let d = doc(
                json!([key_policy("key", json!({})), rule]),
                &["key", "authz"],
            );
            assert_eq!(problems(&d), std::slice::from_ref(&at), "{side} {method}");
        }
    }
    // One dead entry among live ones is still a dead entry.
    let rule = authz(
        "authz",
        json!({"deny": {"consumers_any": ["api_key:alice", "jwt:mallory"]}}),
    );
    let d = doc(
        json!([key_policy("key", json!({})), rule]),
        &["key", "authz"],
    );
    assert_eq!(problems(&d), [at]);
}

#[test]
fn a_key_only_route_accepts_api_key_consumers() {
    for side in ["require", "deny"] {
        let rule = authz(
            "authz",
            json!({ side: {"consumers_any": ["api_key:alice", "api_key:svc-1"]} }),
        );
        let d = doc(
            json!([key_policy("key", json!({})), rule]),
            &["key", "authz"],
        );
        assert_eq!(problems(&d), [], "{side}");
    }
}

#[test]
fn a_route_with_both_policies_accepts_both_kinds_of_consumer_and_refuses_the_rest() {
    let both = |entries: Value| {
        let rule = authz("authz", json!({"deny": {"consumers_any": entries}}));
        doc(
            json!([key_policy("key", json!({})), jwt("jwt"), rule]),
            &["key", "jwt", "authz"],
        )
    };
    assert_eq!(problems(&both(json!(["api_key:alice", "jwt:mallory"]))), []);
    for entry in ["introspection:x", "client_cert:x"] {
        assert_eq!(
            problems(&both(json!(["api_key:alice", entry]))),
            [(
                "MISSING_DEPENDENCY",
                "/spec/routes/0/policy_ids/2".to_string()
            )],
            "{entry}"
        );
    }
}
