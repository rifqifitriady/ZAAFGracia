//! The native policy step of the request path: the route's authenticators
//! (JWT, API key), then its rate limits. Runs after routing and before any
//! upstream is chosen.

use std::net::IpAddr;

use gateway_config::CompiledRoute;
use gateway_policy::{
    ClientCertEvidence, Evaluation, KeyHeader, Now, RequestFacts, authorization_text,
};
use pingora::http::RequestHeader;

use crate::snapshot::Snapshot;

/// Evaluates `route`'s policies: the identity when the caller was
/// authenticated (also when a later policy refused it) and the refusal.
pub(crate) fn enforce(
    snapshot: &Snapshot,
    route: &CompiledRoute,
    request: &RequestHeader,
    client_ip: Option<IpAddr>,
    client_cert: Option<&ClientCertEvidence>,
) -> Evaluation {
    if route.policy_ids.is_empty() {
        return Evaluation::default();
    }
    // A value that is not visible ASCII stays in the list: as a malformed
    // Bearer credential when it names that scheme, as "" otherwise, so it
    // still counts as an Authorization header.
    let authorization: Vec<&str> = request
        .headers
        .get_all("authorization")
        .iter()
        .map(|v| authorization_text(v.as_bytes()))
        .collect();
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
    policies.decide_with(
        &route.policy_ids,
        RequestFacts {
            authorization: &authorization,
            client_ip,
            client_cert,
        },
        &keys,
        Now::current(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use gateway_policy::Rejection;
    use serde_json::json;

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
        enforce(&snapshot, route, request, None, None).rejection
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
