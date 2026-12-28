//! `jwt.identity` and `authorization` policies: what the parser, the
//! structure check and the compiler accept and refuse.

mod common;

use gateway_config::{CompileContext, ConfigError, codes, compile_config, parse_config};
use serde_json::{Value, json};

fn jwt(id: &str, issuer: &str, identity: Option<Value>) -> Value {
    let mut policy = json!({
        "id": id, "kind": "jwt", "algorithm": "RS256", "issuer": issuer, "audience": "orders",
        "jwks_url": "https://issuer.example.test/jwks",
        "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 30
    });
    if let Some(identity) = identity {
        policy["identity"] = identity;
    }
    policy
}

fn authz(id: &str, body: Value) -> Value {
    let mut policy = body;
    policy["id"] = json!(id);
    policy["kind"] = json!("authorization");
    policy
}

fn doc(policies: Value, bound: &[&str]) -> Value {
    let mut doc = common::minimal();
    doc["spec"]["policies"] = policies;
    doc["spec"]["routes"][0]["policy_ids"] = json!(bound);
    doc
}

/// The problems of a document, parse and compile together, as
/// `(code, pointer)`.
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

fn full_identity() -> Value {
    json!({
        "role_claim": ["roles"], "tenant_claim": "tid", "claims": ["dept"]
    })
}

#[test]
fn a_jwt_policy_with_an_identity_block_and_an_authorization_policy_compile() {
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", Some(full_identity())),
        authz(
            "authz",
            json!({
                "require": {"scopes_any": ["orders:read"], "roles_any": ["ops"], "tenants_any": ["acme"],
                            "claims": [{"name": "dept", "one_of": ["billing"]}]},
                "deny": {"consumers_any": ["jwt:mallory"]}
            })
        )
    ]);
    assert_eq!(problems(&doc(policies, &["jwt", "authz"])), []);
}

#[test]
fn identity_blocks_are_checked_for_names_and_sizes() {
    for (identity, pointer) in [
        (
            json!({"scope_claims": ["a", "a"]}),
            "/spec/policies/0/identity/scope_claims/1",
        ),
        (
            json!({"scope_claims": ["a","b","c","d","e"]}),
            "/spec/policies/0/identity/scope_claims",
        ),
        (
            json!({"role_claim": []}),
            "/spec/policies/0/identity/role_claim",
        ),
        (
            json!({"role_claim": ["a b"]}),
            "/spec/policies/0/identity/role_claim/0",
        ),
        (
            json!({"tenant_claim": ""}),
            "/spec/policies/0/identity/tenant_claim",
        ),
        (
            json!({"claims": ["a","b","c","d","e","f","g","h","i"]}),
            "/spec/policies/0/identity/claims",
        ),
    ] {
        let found = problems(&doc(
            json!([jwt(
                "jwt",
                "https://issuer.example.test",
                Some(identity.clone())
            )]),
            &["jwt"],
        ));
        assert!(
            found.contains(&(codes::SCHEMA_VIOLATION, pointer.to_string())),
            "{identity}: {found:?}"
        );
    }
}

#[test]
fn an_unknown_identity_field_is_refused() {
    let found = problems(&doc(
        json!([jwt(
            "jwt",
            "https://issuer.example.test",
            Some(json!({"scopes": []}))
        )]),
        &["jwt"],
    ));
    assert_eq!(found[0].0, codes::UNKNOWN_FIELD, "{found:?}");
}

#[test]
fn an_empty_authorization_policy_or_side_is_refused() {
    let base = jwt("jwt", "https://issuer.example.test", Some(json!({})));
    for (body, pointer) in [
        (json!({}), "/spec/policies/1"),
        (json!({"require": {}}), "/spec/policies/1/require"),
        (json!({"deny": {}}), "/spec/policies/1/deny"),
        (
            json!({"require": {"scopes_any": []}}),
            "/spec/policies/1/require/scopes_any",
        ),
        (
            json!({"require": {"claims": []}}),
            "/spec/policies/1/require/claims",
        ),
        (
            json!({"require": {"claims": [{"name": "dept", "one_of": []}]}}),
            "/spec/policies/1/require/claims/0/one_of",
        ),
    ] {
        let found = problems(&doc(
            json!([base.clone(), authz("authz", body.clone())]),
            &["jwt", "authz"],
        ));
        assert!(
            found.contains(&(codes::SCHEMA_VIOLATION, pointer.to_string())),
            "{body}: {found:?}"
        );
    }
}

#[test]
fn authorization_lists_are_bounded_and_values_are_visible_ascii() {
    let base = jwt("jwt", "https://issuer.example.test", Some(json!({})));
    let many: Vec<String> = (0..33).map(|n| format!("s{n}")).collect();
    for (body, pointer) in [
        (
            json!({"require": {"scopes_any": many}}),
            "/spec/policies/1/require/scopes_any",
        ),
        (
            json!({"require": {"scopes_any": ["a", "a"]}}),
            "/spec/policies/1/require/scopes_any/1",
        ),
        (
            json!({"require": {"scopes_any": ["has space"]}}),
            "/spec/policies/1/require/scopes_any/0",
        ),
        (
            json!({"require": {"scopes_any": ["x".repeat(129)]}}),
            "/spec/policies/1/require/scopes_any/0",
        ),
        (json!({"unknown": 1}), "/spec/policies/1/unknown"),
    ] {
        let found = problems(&doc(
            json!([base.clone(), authz("authz", body.clone())]),
            &["jwt", "authz"],
        ));
        assert!(found.iter().any(|(_, p)| p == pointer), "{body}: {found:?}");
    }
}

#[test]
fn consumers_and_tenants_must_use_their_grammar() {
    let base = jwt(
        "jwt",
        "https://issuer.example.test",
        Some(json!({"tenant_claim": "tid"})),
    );
    for (body, pointer) in [
        (
            json!({"require": {"consumers_any": ["alice"]}}),
            "/spec/policies/1/require/consumers_any/0",
        ),
        (
            json!({"require": {"consumers_any": ["ldap:alice"]}}),
            "/spec/policies/1/require/consumers_any/0",
        ),
        (
            json!({"deny": {"consumers_any": ["jwt:Alice"]}}),
            "/spec/policies/1/deny/consumers_any/0",
        ),
        // Only the first character widened: upper case, other characters, a leading hyphen and
        // 64 characters are still refused, with or without a leading digit.
        (
            json!({"deny": {"consumers_any": ["jwt:123E4567-E89B-12D3-A456-426614174000"]}}),
            "/spec/policies/1/deny/consumers_any/0",
        ),
        (
            json!({"deny": {"consumers_any": ["jwt:1_a"]}}),
            "/spec/policies/1/deny/consumers_any/0",
        ),
        (
            json!({"deny": {"consumers_any": ["jwt:-a"]}}),
            "/spec/policies/1/deny/consumers_any/0",
        ),
        (
            json!({"deny": {"consumers_any": [format!("jwt:1{}", "a".repeat(63))]}}),
            "/spec/policies/1/deny/consumers_any/0",
        ),
        (
            json!({"require": {"tenants_any": ["Acme-Corp"]}}),
            "/spec/policies/1/require/tenants_any/0",
        ),
        // A tenant is still a slug: the widening is for consumer ids only.
        (
            json!({"require": {"tenants_any": ["1acme"]}}),
            "/spec/policies/1/require/tenants_any/0",
        ),
    ] {
        let found = problems(&doc(
            json!([base.clone(), authz("authz", body.clone())]),
            &["jwt", "authz"],
        ));
        assert!(
            found.contains(&(codes::INVALID_VALUE, pointer.to_string())),
            "{body}: {found:?}"
        );
    }
    let ok = authz(
        "authz",
        json!({"require": {"consumers_any": [
            // A leading digit is allowed: lower-case UUID subjects have a consumer.
            "jwt:1alice", "jwt:123e4567-e89b-12d3-a456-426614174000", "jwt:0",
        ]}}),
    );
    assert_eq!(
        problems(&doc(json!([base.clone(), ok]), &["jwt", "authz"])),
        []
    );
    // The other methods have the same grammar; a route that authenticates only with a JWT cannot
    // produce them, which is refused on its own (see the dead-consumer test below).
    for entry in ["api_key:svc-1", "client_cert:edge"] {
        let dead = authz("authz", json!({"require": {"consumers_any": [entry]}}));
        let found = problems(&doc(json!([base.clone(), dead]), &["jwt", "authz"]));
        assert!(
            found
                .iter()
                .all(|(code, _)| *code == codes::MISSING_DEPENDENCY),
            "{entry}: {found:?}"
        );
    }
}

#[test]
fn an_authorization_policy_needs_a_jwt_policy_on_the_route() {
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", Some(json!({}))),
        authz("authz", json!({"deny": {"consumers_any": ["jwt:mallory"]}}))
    ]);
    assert_eq!(
        problems(&doc(policies, &["authz"])),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/0".to_string()
        )]
    );
}

#[test]
fn a_rule_the_jwt_policy_cannot_feed_is_refused_so_a_deny_cannot_be_dead() {
    let at = (
        codes::MISSING_DEPENDENCY,
        "/spec/routes/0/policy_ids/1".to_string(),
    );
    let cases: [(Option<Value>, Value); 8] = [
        (None, json!({"deny": {"scopes_any": ["admin"]}})),
        (
            Some(json!({"scope_claims": []})),
            json!({"deny": {"scopes_all": ["admin"]}}),
        ),
        (Some(json!({})), json!({"deny": {"roles_any": ["admin"]}})),
        (
            Some(json!({})),
            json!({"require": {"tenants_any": ["acme"]}}),
        ),
        (
            Some(json!({"claims": ["tier"]})),
            json!({"deny": {"claims": [{"name": "dept", "one_of": ["hr"]}]}}),
        ),
        (None, json!({"require": {"roles_any": ["admin"]}})),
        (
            Some(json!({"role_claim": ["roles"]})),
            json!({"require": {"scopes_any": ["a"]}, "deny": {"tenants_any": ["x"]}}),
        ),
        (
            None,
            json!({"require": {"claims": [{"name": "dept", "one_of": ["hr"]}]}}),
        ),
    ];
    for (identity, body) in cases {
        let policies = json!([
            jwt("jwt", "https://issuer.example.test", identity.clone()),
            authz("authz", body.clone())
        ]);
        let found = problems(&doc(policies, &["jwt", "authz"]));
        assert!(found.contains(&at), "{identity:?} {body}: {found:?}");
    }
    // Scopes are readable by default once an identity block exists.
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", Some(json!({}))),
        authz("authz", json!({"deny": {"scopes_any": ["admin"]}}))
    ]);
    assert_eq!(problems(&doc(policies, &["jwt", "authz"])), []);
}

#[test]
fn a_consumer_rule_needs_no_identity_block() {
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", None),
        authz("authz", json!({"deny": {"consumers_any": ["jwt:mallory"]}}))
    ]);
    assert_eq!(problems(&doc(policies, &["jwt", "authz"])), []);
}

#[test]
fn a_consumer_of_a_method_the_route_cannot_authenticate_is_refused_on_both_sides() {
    let at = (
        codes::MISSING_DEPENDENCY,
        "/spec/routes/0/policy_ids/1".to_string(),
    );
    for method in ["api_key", "introspection", "client_cert"] {
        for side in ["require", "deny"] {
            let entry = format!("{method}:alice");
            let policies = json!([
                jwt("jwt", "https://issuer.example.test", None),
                authz("authz", json!({ side: {"consumers_any": [entry]} }))
            ]);
            let found = problems(&doc(policies, &["jwt", "authz"]));
            assert_eq!(found, std::slice::from_ref(&at), "{side} {method}");
        }
    }
    // One dead entry among live ones is still a dead entry.
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", None),
        authz(
            "authz",
            json!({"deny": {"consumers_any": ["jwt:mallory", "api_key:alice"]}})
        )
    ]);
    assert_eq!(
        problems(&doc(policies, &["jwt", "authz"])),
        std::slice::from_ref(&at)
    );
    // A `jwt` consumer is live, and a route without a JWT policy refuses the policy whatever it names.
    for side in ["require", "deny"] {
        let policies = json!([
            jwt("jwt", "https://issuer.example.test", None),
            authz("authz", json!({ side: {"consumers_any": ["jwt:alice"]} }))
        ]);
        assert_eq!(problems(&doc(policies.clone(), &["jwt", "authz"])), []);
        let without_jwt = problems(&doc(policies, &["authz"]));
        assert_eq!(
            without_jwt,
            [(
                codes::MISSING_DEPENDENCY,
                "/spec/routes/0/policy_ids/0".to_string()
            )]
        );
    }
}

/// The schema's `authorization` branch with the `title` keys removed (the
/// generated TypeScript types add them).
fn without_titles(value: &Value) -> Value {
    match value {
        Value::Object(map) => Value::Object(
            map.iter()
                .filter(|(key, _)| key.as_str() != "title")
                .map(|(key, value)| (key.clone(), without_titles(value)))
                .collect(),
        ),
        Value::Array(items) => Value::Array(items.iter().map(without_titles).collect()),
        other => other.clone(),
    }
}

#[test]
fn require_and_deny_are_the_same_rule_in_the_schema() {
    let path = format!(
        "{}/../../contracts/config/native-v1alpha1.schema.json",
        env!("CARGO_MANIFEST_DIR")
    );
    let schema: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let branch = schema["$defs"]["policy"]["oneOf"]
        .as_array()
        .unwrap()
        .iter()
        .find(|branch| branch["properties"]["kind"]["const"] == "authorization")
        .expect("authorization branch");
    let require = without_titles(&branch["properties"]["require"]);
    let deny = without_titles(&branch["properties"]["deny"]);
    assert!(
        require["properties"]
            .as_object()
            .is_some_and(|p| p.len() == 6)
    );
    assert_eq!(require, deny);
}

#[test]
fn one_authorization_policy_is_bound_only_where_the_issuer_is_the_same() {
    let mut document = doc(
        json!([
            jwt("jwt-a", "https://a.example.test", Some(json!({}))),
            jwt("jwt-b", "https://b.example.test", Some(json!({}))),
            authz("authz", json!({"deny": {"scopes_any": ["x"]}}))
        ]),
        &["jwt-a", "authz"],
    );
    let mut second = document["spec"]["routes"][0].clone();
    second["id"] = json!("second");
    second["hostnames"] = json!(["other.localhost"]);
    second["policy_ids"] = json!(["jwt-b", "authz"]);
    document["spec"]["routes"]
        .as_array_mut()
        .unwrap()
        .push(second);
    assert_eq!(
        problems(&document),
        [(
            codes::CONFLICTING_POLICIES,
            "/spec/routes/1/policy_ids/1".to_string()
        )]
    );
    // The same issuer under two policies is fine.
    document["spec"]["policies"][1]["issuer"] = json!("https://a.example.test");
    assert_eq!(problems(&document), []);
}

#[test]
fn an_unknown_kind_still_lists_authorization_among_the_kinds() {
    let mut document = common::minimal();
    document["spec"]["policies"] = json!([{"id": "x", "kind": "nope"}]);
    let err = parse_config(&common::bytes(&document)).unwrap_err();
    assert!(err.problems[0].message.contains("authorization"), "{err:?}");
}

fn limit(id: &str, key: &str) -> Value {
    json!({ "id": id, "kind": "local_rate_limit", "rate_per_second": 5, "burst": 5, "key": key })
}

#[test]
fn a_consumer_rate_limit_needs_a_jwt_policy_on_the_route() {
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", None),
        limit("per-consumer", "consumer")
    ]);
    assert_eq!(
        problems(&doc(policies.clone(), &["jwt", "per-consumer"])),
        []
    );
    assert_eq!(
        problems(&doc(policies, &["per-consumer"])),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/0".to_string()
        )]
    );
    // The other keys keep their meaning.
    let by_ip = json!([limit("by-ip", "client_ip")]);
    assert_eq!(problems(&doc(by_ip, &["by-ip"])), []);
}

#[test]
fn identity_forward_parses_and_is_written_back_as_it_was_read() {
    let on = doc(
        json!([jwt(
            "jwt",
            "https://issuer.example.test",
            Some(json!({"forward": true}))
        )]),
        &["jwt"],
    );
    let config = parse_config(&common::bytes(&on)).unwrap();
    let round = serde_json::to_value(&config.spec.policies[0]).unwrap();
    assert_eq!(round["identity"], json!({"forward": true}));
    let off = doc(
        json!([jwt(
            "jwt",
            "https://issuer.example.test",
            Some(json!({"forward": false}))
        )]),
        &["jwt"],
    );
    let config = parse_config(&common::bytes(&off)).unwrap();
    let round = serde_json::to_value(&config.spec.policies[0]).unwrap();
    // An explicit false is kept, like every other optional field (spec 11.1): a load and a save
    // do not change the document.
    assert_eq!(round["identity"], json!({"forward": false}));
    let wrong = doc(
        json!([jwt(
            "jwt",
            "https://issuer.example.test",
            Some(json!({"forward": "yes"}))
        )]),
        &["jwt"],
    );
    assert!(parse_config(&common::bytes(&wrong)).is_err());
}

#[test]
fn a_request_header_modifier_cannot_touch_any_spelling_of_the_identity_prefix() {
    for name in [
        "x-zaaf-auth",
        "x-zaaf-auth-consumer",
        "x_zaaf_auth_consumer",
        "x-zaaf_auth-roles",
        "x_zaaf-auth",
    ] {
        for change in [
            json!({"type": "request_header_modifier", "set": [{"name": name, "value": "v"}]}),
            json!({"type": "request_header_modifier", "add": [{"name": name, "value": "v"}]}),
            json!({"type": "request_header_modifier", "remove": [name]}),
        ] {
            let mut document = common::minimal();
            document["spec"]["routes"][0]["filters"] = json!([change.clone()]);
            let found = problems(&document);
            assert!(
                found
                    .iter()
                    .any(|(code, _)| *code == codes::SCHEMA_VIOLATION),
                "{change}: {found:?}"
            );
        }
    }
    // A neighbour that is not in the prefix is still allowed.
    let mut document = common::minimal();
    document["spec"]["routes"][0]["filters"] = json!([{"type": "request_header_modifier", "set": [{"name": "x-zaaf-authx", "value": "v"}]}]);
    assert_eq!(problems(&document), []);
}

#[test]
fn a_python_plugin_cannot_own_an_identity_header_in_any_spelling() {
    for name in [
        "x-zaaf-auth-consumer",
        "x_zaaf_auth_consumer",
        "x-zaaf-auth",
    ] {
        let mut document = common::minimal();
        document["spec"]["plugins"] = json!([{
            "id": "tier", "kind": "python", "server": "enrich", "plugin": "tier",
            "config": {}, "owned_headers": ["x-tier", name]
        }]);
        document["spec"]["plugin_servers"] =
            json!([{ "id": "enrich", "socket_path": "/run/gateway-plugin/enrich.sock" }]);
        document["spec"]["routes"][0]["plugin_ids"] = json!(["tier"]);
        assert_eq!(
            problems(&document),
            [(
                codes::INVALID_VALUE,
                "/spec/plugins/0/owned_headers/1".to_string()
            )],
            "{name}"
        );
    }
}
