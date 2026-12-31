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

fn cert_policy(id: &str, row: Value) -> Value {
    let mut mapping = json!({"san_uri": "spiffe://acme/orders", "consumer": "orders"});
    for (key, value) in row.as_object().unwrap() {
        mapping[key] = value.clone();
    }
    json!({ "id": id, "kind": "client_cert", "mappings": [mapping] })
}

/// A document whose only listener is HTTPS and asks for client certificates.
fn cert_doc(policies: Value, bound: &[&str]) -> Value {
    let mut document = doc(policies, bound);
    document["spec"]["listeners"][0] = json!({
        "id": "http", "address": "127.0.0.1:8443", "protocol": "HTTPS", "http2": false,
        "tls": {"certificate_file": "/etc/gateway/tls/server.pem", "private_key_file": "/etc/gateway/tls/server.key"},
        "client_auth": {"ca_file": "/etc/gateway/tls/clients.pem"}
    });
    document
}

fn authz_at(j: usize) -> (&'static str, String) {
    (
        codes::MISSING_DEPENDENCY,
        format!("/spec/routes/0/policy_ids/{j}"),
    )
}

#[test]
fn a_rule_a_client_cert_policy_cannot_feed_is_refused_and_one_it_can_feed_is_accepted() {
    // (what the rule reads, the mapping row that would provide it)
    let reads: [(Value, &str, Value); 5] = [
        (
            json!({"require": {"scopes_any": ["orders:read"]}}),
            "scopes",
            json!({"scopes": ["orders:read"]}),
        ),
        (
            json!({"deny": {"scopes_all": ["admin"]}}),
            "scopes",
            json!({"scopes": ["admin"]}),
        ),
        (
            json!({"require": {"roles_any": ["ops"]}}),
            "roles",
            json!({"roles": ["ops"]}),
        ),
        (
            json!({"deny": {"roles_any": ["ops"]}}),
            "roles",
            json!({"roles": ["ops"]}),
        ),
        (
            json!({"require": {"tenants_any": ["acme"]}}),
            "a tenant",
            json!({"tenant": "acme"}),
        ),
    ];
    for (body, what, provides) in reads {
        let bare = json!([cert_policy("mtls", json!({})), authz("authz", body.clone())]);
        assert_eq!(
            problems(&cert_doc(bare, &["mtls", "authz"])),
            [authz_at(1)],
            "{body}: nothing provides {what}"
        );
        let fed = json!([cert_policy("mtls", provides), authz("authz", body.clone())]);
        assert_eq!(
            problems(&cert_doc(fed, &["mtls", "authz"])),
            [],
            "{body}: a row provides {what}"
        );
    }
    // One row among several is enough.
    let mut policy = cert_policy("mtls", json!({}));
    policy["mappings"].as_array_mut().unwrap().push(
        json!({"san_uri": "spiffe://acme/billing", "consumer": "billing", "scopes": ["orders:read"]}),
    );
    let policies = json!([
        policy,
        authz("authz", json!({"require": {"scopes_any": ["orders:read"]}}))
    ]);
    assert_eq!(problems(&cert_doc(policies, &["mtls", "authz"])), []);
}

#[test]
fn a_rule_that_reads_a_claim_is_refused_on_a_client_cert_only_route() {
    let row = json!({"scopes": ["s"], "roles": ["r"], "tenant": "acme"});
    let policies = json!([
        cert_policy("mtls", row),
        authz(
            "authz",
            json!({"require": {"claims": [{"name": "dept", "one_of": ["hr"]}]}})
        )
    ]);
    assert_eq!(
        problems(&cert_doc(policies, &["mtls", "authz"])),
        [authz_at(1)]
    );
}

#[test]
fn on_a_route_with_both_one_authenticator_that_feeds_the_rule_is_enough() {
    let rule = authz("authz", json!({"require": {"roles_any": ["ops"]}}));
    let bound = ["jwt", "mtls", "authz"];
    // Only the certificate can feed it.
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", Some(json!({}))),
        cert_policy("mtls", json!({"roles": ["ops"]})),
        rule.clone()
    ]);
    assert_eq!(problems(&cert_doc(policies, &bound)), []);
    // Only the JWT policy can feed it.
    let policies = json!([
        jwt(
            "jwt",
            "https://issuer.example.test",
            Some(json!({"role_claim": ["roles"]}))
        ),
        cert_policy("mtls", json!({})),
        rule.clone()
    ]);
    assert_eq!(problems(&cert_doc(policies, &bound)), []);
    // Neither can.
    let policies = json!([
        jwt("jwt", "https://issuer.example.test", Some(json!({}))),
        cert_policy("mtls", json!({})),
        rule
    ]);
    assert_eq!(problems(&cert_doc(policies, &bound)), [authz_at(2)]);
    // A claim only the JWT policy can read.
    let policies = json!([
        jwt(
            "jwt",
            "https://issuer.example.test",
            Some(json!({"claims": ["dept"]}))
        ),
        cert_policy("mtls", json!({})),
        authz(
            "authz",
            json!({"require": {"claims": [{"name": "dept", "one_of": ["hr"]}]}})
        )
    ]);
    assert_eq!(problems(&cert_doc(policies, &bound)), []);
}

#[test]
fn a_consumer_must_name_a_method_the_route_authenticates() {
    for method in ["jwt", "api_key", "introspection"] {
        for side in ["require", "deny"] {
            let entry = format!("{method}:alice");
            let policies = json!([
                cert_policy("mtls", json!({})),
                authz("authz", json!({ side: {"consumers_any": [entry]} }))
            ]);
            assert_eq!(
                problems(&cert_doc(policies, &["mtls", "authz"])),
                [authz_at(1)],
                "{side} {method} on a client_cert-only route"
            );
        }
    }
    for side in ["require", "deny"] {
        let policies = json!([
            cert_policy("mtls", json!({})),
            authz(
                "authz",
                json!({ side: {"consumers_any": ["client_cert:orders"]} })
            )
        ]);
        assert_eq!(problems(&cert_doc(policies, &["mtls", "authz"])), []);
    }
    // With both authenticators bound, jwt and client_cert consumers are live and api_key is not.
    for (entries, expected) in [
        (json!(["jwt:mallory", "client_cert:orders"]), vec![]),
        (json!(["api_key:alice"]), vec![authz_at(2)]),
    ] {
        let policies = json!([
            jwt("jwt", "https://issuer.example.test", None),
            cert_policy("mtls", json!({})),
            authz("authz", json!({"deny": {"consumers_any": entries}}))
        ]);
        assert_eq!(
            problems(&cert_doc(policies, &["jwt", "mtls", "authz"])),
            expected
        );
    }
}

#[test]
fn an_authorization_policy_on_a_client_cert_only_route_needs_no_issuer() {
    let policies = json!([
        cert_policy("mtls", json!({"scopes": ["orders:read"]})),
        authz("authz", json!({"require": {"scopes_any": ["orders:read"]}}))
    ]);
    assert_eq!(problems(&cert_doc(policies, &["mtls", "authz"])), []);
}

#[test]
fn a_policy_shared_by_a_client_cert_route_and_a_jwt_route_checks_issuers_among_the_jwt_routes_only()
{
    let mut document = cert_doc(
        json!([
            cert_policy("mtls", json!({"scopes": ["x"]})),
            jwt("jwt-a", "https://a.example.test", Some(json!({}))),
            jwt("jwt-b", "https://b.example.test", Some(json!({}))),
            authz("authz", json!({"deny": {"scopes_any": ["x"]}}))
        ]),
        &["mtls", "authz"],
    );
    let routes = document["spec"]["routes"].as_array_mut().unwrap();
    for (n, ids) in [["jwt-a", "authz"], ["jwt-b", "authz"]].iter().enumerate() {
        let mut next = routes[0].clone();
        next["id"] = json!(format!("route-{n}"));
        next["hostnames"] = json!([format!("r{n}.localhost")]);
        next["policy_ids"] = json!(ids);
        routes.push(next);
    }
    // The certificate-only route adds no issuer; the two JWT routes still conflict.
    assert_eq!(
        problems(&document),
        [(
            codes::CONFLICTING_POLICIES,
            "/spec/routes/2/policy_ids/1".to_string()
        )]
    );
}

#[test]
fn a_client_cert_route_without_authorization_needs_the_explicit_flag() {
    let at = (
        codes::MISSING_DEPENDENCY,
        "/spec/routes/0/policy_ids".to_string(),
    );
    for flag in [None, Some(false)] {
        let mut policy = cert_policy("mtls", json!({}));
        if let Some(flag) = flag {
            policy["allow_any_authenticated"] = json!(flag);
        }
        assert_eq!(
            problems(&cert_doc(json!([policy]), &["mtls"])),
            std::slice::from_ref(&at),
            "{flag:?}"
        );
    }
    let mut policy = cert_policy("mtls", json!({}));
    policy["allow_any_authenticated"] = json!(true);
    assert_eq!(problems(&cert_doc(json!([policy]), &["mtls"])), []);
}

#[test]
fn a_consumer_rate_limit_needs_an_authenticator_and_a_client_cert_policy_is_one() {
    let at = (
        codes::MISSING_DEPENDENCY,
        "/spec/routes/0/policy_ids/0".to_string(),
    );
    let alone = json!([limit("per-consumer", "consumer")]);
    assert_eq!(
        problems(&cert_doc(alone, &["per-consumer"])),
        std::slice::from_ref(&at)
    );
    let mut policy = cert_policy("mtls", json!({}));
    policy["allow_any_authenticated"] = json!(true);
    let with_cert = json!([policy, limit("per-consumer", "consumer")]);
    assert_eq!(
        problems(&cert_doc(with_cert, &["mtls", "per-consumer"])),
        []
    );
    // A subject key still needs a JWT policy.
    let mut policy = cert_policy("mtls", json!({}));
    policy["allow_any_authenticated"] = json!(true);
    let by_subject = json!([policy, limit("by-subject", "jwt_subject")]);
    assert_eq!(
        problems(&cert_doc(by_subject, &["mtls", "by-subject"])),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
}

fn introspection(id: &str, issuer: &str, identity: Option<Value>) -> Value {
    let mut policy = json!({
        "id": id, "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
        "issuer": issuer, "audience": "orders",
        "client_auth": {"type": "bearer", "token_ref": "introspection-token"}
    });
    if let Some(identity) = identity {
        policy["identity"] = identity;
    }
    policy
}

#[test]
fn a_route_binds_at_most_one_bearer_type_policy() {
    let issuer = "https://issuer.example.test";
    let mut opaque = introspection("opaque", issuer, None);
    opaque["allow_any_authenticated"] = json!(true);
    let mut signed = jwt("signed", issuer, None);
    signed["allow_any_authenticated"] = json!(true);
    let conflict = (
        codes::CONFLICTING_POLICIES,
        "/spec/routes/0/policy_ids".to_string(),
    );
    for bound in [["opaque", "signed"], ["signed", "opaque"]] {
        assert_eq!(
            problems(&doc(json!([opaque.clone(), signed.clone()]), &bound)),
            std::slice::from_ref(&conflict),
            "{bound:?}"
        );
    }
    let mut second = opaque.clone();
    second["id"] = json!("second");
    assert_eq!(
        problems(&doc(json!([opaque, second]), &["opaque", "second"])),
        [conflict]
    );
}

#[test]
fn an_introspection_route_needs_an_authorization_policy_or_the_explicit_flag() {
    let issuer = "https://issuer.example.test";
    let at = (
        codes::MISSING_DEPENDENCY,
        "/spec/routes/0/policy_ids".to_string(),
    );
    let bare = introspection("opaque", issuer, None);
    assert_eq!(
        problems(&doc(json!([bare.clone()]), &["opaque"])),
        std::slice::from_ref(&at)
    );
    let mut open = bare.clone();
    open["allow_any_authenticated"] = json!(true);
    assert_eq!(problems(&doc(json!([open]), &["opaque"])), []);
    let mut explicitly_off = bare.clone();
    explicitly_off["allow_any_authenticated"] = json!(false);
    assert_eq!(
        problems(&doc(json!([explicitly_off]), &["opaque"])),
        std::slice::from_ref(&at)
    );
    let guarded = json!([
        bare,
        authz(
            "authz",
            json!({"require": {"consumers_any": ["introspection:alice"]}})
        )
    ]);
    assert_eq!(problems(&doc(guarded, &["opaque", "authz"])), []);
}

#[test]
fn an_authorization_rule_reads_the_identity_block_of_the_introspection_policy() {
    let issuer = "https://issuer.example.test";
    let rule = authz(
        "authz",
        json!({"require": {"scopes_any": ["orders:read"], "roles_any": ["ops"]}}),
    );
    let missing_block = problems(&doc(
        json!([introspection("opaque", issuer, None), rule.clone()]),
        &["opaque", "authz"],
    ));
    assert_eq!(
        missing_block,
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
    let fed = introspection("opaque", issuer, Some(json!({"role_claim": ["roles"]})));
    assert_eq!(problems(&doc(json!([fed, rule]), &["opaque", "authz"])), []);
}

#[test]
fn a_consumer_rule_names_the_method_of_the_bearer_policy_the_route_binds() {
    let issuer = "https://issuer.example.test";
    let by_introspection = authz(
        "authz",
        json!({"deny": {"consumers_any": ["introspection:mallory"]}}),
    );
    let by_jwt = authz("authz", json!({"deny": {"consumers_any": ["jwt:mallory"]}}));
    assert_eq!(
        problems(&doc(
            json!([
                introspection("opaque", issuer, None),
                by_introspection.clone()
            ]),
            &["opaque", "authz"]
        )),
        []
    );
    assert_eq!(
        problems(&doc(
            json!([introspection("opaque", issuer, None), by_jwt.clone()]),
            &["opaque", "authz"]
        )),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
    assert_eq!(
        problems(&doc(
            json!([jwt("signed", issuer, None), by_introspection]),
            &["signed", "authz"]
        )),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
    assert_eq!(
        problems(&doc(
            json!([jwt("signed", issuer, None), by_jwt]),
            &["signed", "authz"]
        )),
        []
    );
}

#[test]
fn an_authorization_policy_is_bound_only_where_the_bearer_issuers_agree_across_both_kinds() {
    let mut document = doc(
        json!([
            jwt("signed", "https://a.example.test", Some(json!({}))),
            introspection("opaque", "https://b.example.test", Some(json!({}))),
            authz("authz", json!({"deny": {"scopes_any": ["x"]}}))
        ]),
        &["signed", "authz"],
    );
    let mut second = document["spec"]["routes"][0].clone();
    second["id"] = json!("second");
    second["hostnames"] = json!(["other.localhost"]);
    second["policy_ids"] = json!(["opaque", "authz"]);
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
    // The same issuer under the two kinds is fine.
    document["spec"]["policies"][1]["issuer"] = json!("https://a.example.test");
    assert_eq!(problems(&document), []);
}

#[test]
fn a_consumer_rate_limit_is_served_by_an_introspection_policy() {
    let mut opaque = introspection("opaque", "https://issuer.example.test", None);
    opaque["allow_any_authenticated"] = json!(true);
    assert_eq!(
        problems(&doc(
            json!([opaque.clone(), limit("per-consumer", "consumer")]),
            &["opaque", "per-consumer"]
        )),
        []
    );
    // A subject key still needs a JWT policy.
    assert_eq!(
        problems(&doc(
            json!([opaque, limit("by-subject", "jwt_subject")]),
            &["opaque", "by-subject"]
        )),
        [(
            codes::MISSING_DEPENDENCY,
            "/spec/routes/0/policy_ids/1".to_string()
        )]
    );
}
