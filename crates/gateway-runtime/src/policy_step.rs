//! The native policy step of the request path: the route's authenticators
//! (JWT, API key, introspection, client certificate), then its rate limits.
//! Runs after routing and before any upstream is chosen.

use std::net::IpAddr;

use gateway_config::CompiledRoute;
use gateway_policy::{
    Bearer, ClientCertEvidence, Evaluation, KeyHeader, Now, RequestFacts, authorization_text,
};
use pingora::http::RequestHeader;

use crate::snapshot::Snapshot;

/// The `Authorization` header values of a request, in order. A value that is
/// not visible ASCII stays in the list: as a malformed Bearer credential when it
/// names that scheme, as "" otherwise, so it still counts as an Authorization
/// header. The introspection step and the decision read the same list.
pub(crate) fn authorization_values(request: &RequestHeader) -> Vec<&str> {
    request
        .headers
        .get_all("authorization")
        .iter()
        .map(|v| authorization_text(v.as_bytes()))
        .collect()
}

/// Evaluates `route`'s policies: the identity when the caller was
/// authenticated (also when a later policy refused it) and the refusal.
/// `bearer` is what the introspection step made of the request's credential,
/// for a route that binds an `introspection` policy; the policy set decides
/// with it (a credential that was presented and refused keeps its refusal).
pub(crate) fn enforce(
    snapshot: &Snapshot,
    route: &CompiledRoute,
    request: &RequestHeader,
    client_ip: Option<IpAddr>,
    client_cert: Option<&ClientCertEvidence>,
    bearer: Option<&Bearer>,
) -> Evaluation {
    if route.policy_ids.is_empty() {
        return Evaluation::default();
    }
    let authorization = authorization_values(request);
    // The values of each bound API key header, every line of it: two lines
    // are two values, and two values are a refusal. A value that is not
    // visible ASCII stays in the list as an empty string, so the header
    // still counts as presented (and is refused as malformed).
    let policies = snapshot.policies();
    let names = policies.api_key_headers(&route.policy_ids);
    let collected: Vec<Vec<&str>> = names
        .iter()
        .map(|name| {
            request
                .headers
                .get_all(*name)
                .iter()
                .map(|v| v.to_str().unwrap_or(""))
                .collect()
        })
        .collect();
    let keys: Vec<KeyHeader<'_>> = names
        .iter()
        .zip(&collected)
        .map(|(name, values)| KeyHeader { name, values })
        .collect();
    policies.decide_with_keys_and_bearer(
        &route.policy_ids,
        RequestFacts {
            authorization: &authorization,
            client_ip,
            client_cert,
        },
        &keys,
        bearer,
        Now::current(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use gateway_policy::{AuthMethod, Bearer, Identity, Rejection};
    use serde_json::json;
    use std::sync::Arc;

    fn snapshot() -> Snapshot {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["credential_sets"] = json!([{"id": "policy-step-set", "kind": "api_key"}]);
        doc["spec"]["policies"] = json!([{
            "id": "key", "kind": "api_key", "credential_set": "policy-step-set",
            "allow_any_authenticated": true
        }]);
        doc["spec"]["routes"][0]["policy_ids"] = json!(["key"]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        Snapshot::prepare(config, 1).unwrap()
    }

    fn request(headers: &[(&str, &[u8])]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        for (name, value) in headers {
            request
                .append_header(name.to_string(), value.to_vec())
                .unwrap();
        }
        request
    }

    fn refusal(request: &RequestHeader) -> Option<Rejection> {
        let snapshot = snapshot();
        let route = &snapshot.config().routes[0];
        enforce(&snapshot, route, request, None, None, None).rejection
    }

    #[test]
    fn a_route_with_only_a_key_policy_answers_503_while_no_set_was_received() {
        // No key is sent and no set was received: the set is what is
        // missing, so the answer is the 503 and not a challenge.
        assert_eq!(
            refusal(&request(&[])),
            Some(Rejection::CredentialsUnavailable)
        );
    }

    #[test]
    fn a_key_header_that_cannot_be_read_still_counts_as_presented() {
        // A synthetic value in the right grammar, and one with a byte that is
        // not visible ASCII: neither is "no key", and no set was received.
        let well_formed = [b'A'; 52];
        let key = [b"zgk1_AAAAAAAAAAAAAAAA".as_slice(), &well_formed].concat();
        assert_ne!(
            refusal(&request(&[("x-api-key", &key)])),
            Some(Rejection::MissingToken)
        );
        assert_ne!(
            refusal(&request(&[("x-api-key", b"\xff\xfe")])),
            Some(Rejection::MissingToken)
        );
        // Two lines are two values.
        assert_ne!(
            refusal(&request(&[("x-api-key", &key), ("x-api-key", &key)])),
            Some(Rejection::MissingToken)
        );
    }

    /// A snapshot whose route is behind an introspection policy only.
    fn introspection_snapshot() -> Snapshot {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../examples/standalone/gateway-minimal.json"
        );
        let mut doc: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
        doc["spec"]["policies"] = json!([{
            "id": "idp", "kind": "introspection", "endpoint": "https://idp.example.test/introspect",
            "issuer": "https://idp.example.test", "audience": "orders",
            "client_auth": {"type": "bearer", "token_ref": "idp-token"},
            "allow_any_authenticated": true
        }]);
        doc["spec"]["routes"][0]["policy_ids"] = json!(["idp"]);
        let native = parse_config(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let config = compile_config(native, &CompileContext::standalone()).unwrap();
        Snapshot::prepare(config, 1).unwrap()
    }

    fn verified() -> Bearer {
        Bearer::Verified(Box::new(Identity {
            policy_id: "idp".into(),
            method: AuthMethod::Introspection,
            subject: "alice".into(),
            consumer: None,
            tenant: "default".into(),
            scopes: Arc::from(Vec::new()),
            roles: Arc::from(Vec::new()),
            claims: Arc::from(Vec::new()),
            credential_id: None,
            forward: false,
            forward_credential: true,
        }))
    }

    fn decided(request: &RequestHeader, bearer: Option<&Bearer>) -> Evaluation {
        let snapshot = introspection_snapshot();
        let route = &snapshot.config().routes[0];
        enforce(&snapshot, route, request, None, None, bearer)
    }

    #[test]
    fn the_answer_of_the_introspection_step_decides_the_route() {
        let bearer = request(&[("authorization", b"Bearer abc.def")]);
        let none = request(&[]);
        // A token the endpoint vouched for is the identity of the request.
        let ok = decided(&bearer, Some(&verified()));
        assert_eq!(ok.rejection, None);
        assert_eq!(
            ok.identity.map(|i| i.method),
            Some(AuthMethod::Introspection)
        );
        // A token that was refused keeps its own refusal.
        for refusal in [
            Rejection::InactiveToken,
            Rejection::MalformedToken,
            Rejection::IntrospectionUnavailable,
        ] {
            assert_eq!(
                decided(&bearer, Some(&Bearer::Failed(refusal))).rejection,
                Some(refusal)
            );
        }
        // No credential presented: a challenge, not an outage.
        assert_eq!(
            decided(&none, Some(&Bearer::Absent)).rejection,
            Some(Rejection::MissingToken)
        );
    }

    #[test]
    fn a_request_the_step_did_not_judge_is_never_let_through_on_an_introspection_route() {
        // `None`: the step did not run (or was skipped by a mistake). A presented
        // credential is refused as unavailable; one that is not presented is missing.
        assert_eq!(
            decided(&request(&[("authorization", b"Bearer abc.def")]), None).rejection,
            Some(Rejection::IntrospectionUnavailable)
        );
        assert_eq!(
            decided(&request(&[("authorization", b"Bearer \xff\xfe")]), None).rejection,
            Some(Rejection::IntrospectionUnavailable)
        );
        // Another scheme is no Bearer credential at all.
        assert_eq!(
            decided(&request(&[("authorization", b"Basic dXNlcjpwdw==")]), None).rejection,
            Some(Rejection::MissingToken)
        );
        assert_eq!(
            decided(&request(&[]), None).rejection,
            Some(Rejection::MissingToken)
        );
    }

    #[test]
    fn the_refusal_names_the_header_and_never_a_value() {
        let snapshot = snapshot();
        let route = &snapshot.config().routes[0];
        let headers = snapshot
            .policies()
            .response_headers(&route.policy_ids, Rejection::MissingToken);
        assert_eq!(
            headers,
            [(
                "www-authenticate",
                "ApiKey header=\"x-api-key\"".to_string()
            )]
        );
    }
}
