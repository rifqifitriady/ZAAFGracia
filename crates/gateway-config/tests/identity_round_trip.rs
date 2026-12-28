//! Spec 11.1 and 15: the new optional fields are never written unless the document set them, and a
//! document that set them is written back as it was read, so an existing document keeps its bytes and a
//! new one is not rewritten by a load and a save.

mod common;

use gateway_config::parse_config;
use serde_json::{Value, json};

fn jwt(extra: Value) -> Value {
    let mut policy = json!({
        "id": "jwt-orders", "kind": "jwt", "algorithm": "RS256",
        "issuer": "https://issuer.example.test", "audience": "orders",
        "jwks_url": "https://issuer.example.test/jwks",
        "refresh_seconds": 300, "max_stale_seconds": 900, "clock_skew_seconds": 30
    });
    for (key, value) in extra.as_object().unwrap() {
        policy[key] = value.clone();
    }
    policy
}

/// Parses `policy` inside the minimal document and returns what serialising the parsed model gives back.
fn written_back(policy: Value) -> (Value, Value) {
    let mut document = common::minimal();
    document["spec"]["policies"] = json!([policy]);
    let config = parse_config(&common::bytes(&document)).unwrap();
    (document, serde_json::to_value(&config).unwrap())
}

#[test]
fn a_jwt_policy_without_the_new_fields_is_written_back_unchanged() {
    let (document, written) = written_back(jwt(json!({})));
    assert_eq!(written, document);
    let policy = &written["spec"]["policies"][0];
    for key in ["identity", "allow_any_authenticated", "forward_credential"] {
        assert!(
            policy.get(key).is_none(),
            "{key} must not be written when absent"
        );
    }
}

#[test]
fn an_empty_claims_list_is_not_written_back() {
    // `claims: []` is the default, and an empty list is left out like the other optional lists of the
    // model; the document keeps its meaning, only the bytes of this one spelling change.
    let (_, written) = written_back(jwt(json!({ "identity": { "claims": [] } })));
    assert_eq!(written["spec"]["policies"][0]["identity"], json!({}));
}

#[test]
fn the_new_jwt_fields_are_written_back_as_they_were_read() {
    for extra in [
        json!({ "identity": {} }),
        json!({ "identity": { "scope_claims": [], "role_claim": ["realm_access", "roles"],
                              "tenant_claim": "tid", "claims": ["dept", "tier"] } }),
        json!({ "identity": { "forward": true } }),
        json!({ "identity": { "forward": false, "claims": ["dept"] } }),
        json!({ "allow_any_authenticated": false }),
        json!({ "forward_credential": true }),
        json!({ "forward_credential": false }),
        json!({ "identity": {}, "allow_any_authenticated": true, "forward_credential": false }),
    ] {
        let (document, written) = written_back(jwt(extra.clone()));
        assert_eq!(written, document, "{extra}");
    }
}
