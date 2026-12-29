//! The native policy step of the request path: the route's JWT policy, then
//! its rate limits. Runs after routing and before any upstream is chosen.

use std::net::IpAddr;

use gateway_config::CompiledRoute;
use gateway_policy::{ClientCertEvidence, Evaluation, Now, RequestFacts};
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
        return Evaluation {
            identity: None,
            rejection: None,
        };
    }
    // A value that is not visible ASCII cannot be a Bearer token: it stays in
    // the list as "" so it still counts as an Authorization header.
    let authorization: Vec<&str> = request
        .headers
        .get_all("authorization")
        .iter()
        .map(|v| v.to_str().unwrap_or(""))
        .collect();
    snapshot.policies().decide(
        &route.policy_ids,
        RequestFacts {
            authorization: &authorization,
            client_ip,
            client_cert,
        },
        Now::current(),
    )
}
