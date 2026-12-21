//! Validation of a plugin's answer (spec §9.4, §10): all or nothing, with a
//! fixed `plugin_error` and never a header name or value in an error.

use gateway_config::CompiledPythonPlugin;
use gateway_lua::{HeaderMutation, MAX_MUTATIONS, RawMutation, is_protected, validate};

use crate::python_plugin::error::CallError;
use crate::python_plugin::plugin_proto::execute_response::Action;
use crate::python_plugin::plugin_proto::{
    ExecuteResponse, HeaderMutation as Wire, MutationOperation, RejectAction,
};

pub const MAX_REJECT_BODY_BYTES: usize = 4096;
/// The spec's cap. Only three names are allowed and none may repeat, so the
/// name rules already bound the list at three; this keeps the stated limit
/// as a cheap first check.
pub const MAX_REJECT_HEADERS: usize = 8;
pub const MAX_REJECT_HEADER_VALUE_BYTES: usize = 1024;
/// The values a reject may give `content-type`.
pub const REJECT_CONTENT_TYPES: [&str; 3] = [
    "text/plain; charset=utf-8",
    "application/json",
    "application/problem+json",
];

/// A valid reject: the status, body and the (at most three kinds of) headers
/// the gateway sends to the client.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Rejection {
    pub status: u16,
    pub body: Vec<u8>,
    pub headers: Vec<(&'static str, String)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Decision {
    Continue(Vec<HeaderMutation>),
    Reject(Rejection),
}

/// Validates the whole answer before anything is applied.
pub fn decide(
    response: ExecuteResponse,
    binding: &CompiledPythonPlugin,
) -> Result<Decision, CallError> {
    match response.action {
        None => Err(CallError::EMPTY_RESPONSE),
        Some(Action::ContinueAction(c)) => {
            mutations(c.request_header_mutations, binding).map(Decision::Continue)
        }
        Some(Action::RejectAction(r)) => reject(r, binding),
    }
}

fn mutations(
    list: Vec<Wire>,
    binding: &CompiledPythonPlugin,
) -> Result<Vec<HeaderMutation>, CallError> {
    if list.len() > MAX_MUTATIONS {
        return Err(CallError::INVALID_MUTATION);
    }
    let mut raw = Vec::with_capacity(list.len());
    for m in list {
        let op = match MutationOperation::try_from(m.operation) {
            Ok(MutationOperation::Set) => "set",
            Ok(MutationOperation::Append) => "append",
            Ok(MutationOperation::Remove) => "remove",
            _ => return Err(CallError::INVALID_MUTATION),
        };
        let lower = m.name.to_ascii_lowercase();
        if is_protected(&lower) {
            return Err(CallError::PROTECTED_HEADER);
        }
        if !binding.owned_headers.contains(&lower) {
            return Err(CallError::NOT_OWNED);
        }
        let values = if op == "remove" && m.values.is_empty() {
            None
        } else {
            let strings: Result<Vec<String>, _> =
                m.values.into_iter().map(String::from_utf8).collect();
            Some(strings.map_err(|_| CallError::INVALID_MUTATION)?)
        };
        raw.push(RawMutation {
            op: op.to_string(),
            name: m.name,
            values,
        });
    }
    validate(raw).map_err(|_| CallError::INVALID_MUTATION)
}

fn reject(r: RejectAction, binding: &CompiledPythonPlugin) -> Result<Decision, CallError> {
    let bad = CallError::INVALID_REJECT;
    if !binding.allow_reject
        || !(400..=499).contains(&r.http_status)
        || r.body.len() > MAX_REJECT_BODY_BYTES
        || r.headers.len() > MAX_REJECT_HEADERS
    {
        return Err(bad);
    }
    let mut headers: Vec<(&'static str, String)> = Vec::new();
    for h in r.headers {
        let name = match h.name.to_ascii_lowercase().as_str() {
            "content-type" => "content-type",
            "retry-after" => "retry-after",
            "www-authenticate" => "www-authenticate",
            _ => return Err(bad),
        };
        if headers.iter().any(|(seen, _)| *seen == name) {
            return Err(bad);
        }
        let [value] = <[Vec<u8>; 1]>::try_from(h.values).map_err(|_| bad)?;
        let value = String::from_utf8(value).map_err(|_| bad)?;
        if value.len() > MAX_REJECT_HEADER_VALUE_BYTES
            || !value.bytes().all(|b| (0x20..=0x7e).contains(&b))
            || (name == "content-type" && !REJECT_CONTENT_TYPES.contains(&value.as_str()))
        {
            return Err(bad);
        }
        headers.push((name, value));
    }
    Ok(Decision::Reject(Rejection {
        status: r.http_status as u16,
        body: r.body,
        headers,
    }))
}

#[cfg(test)]
mod tests {
    use gateway_config::FailureMode;
    use gateway_lua::MutationOp;

    use super::*;
    use crate::python_plugin::plugin_proto::{ContinueAction, Header};

    fn binding(owned: &[&str], allow_reject: bool) -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: "enrich".into(),
            config_json: b"{}".to_vec(),
            input_headers: Vec::new(),
            owned_headers: owned.iter().map(|s| s.to_string()).collect(),
            deadline_ms: 20,
            failure_mode: FailureMode::Closed,
            allow_reject,
        }
    }

    fn wire(op: MutationOperation, name: &str, values: &[&str]) -> Wire {
        Wire {
            operation: op as i32,
            name: name.into(),
            values: values.iter().map(|v| v.as_bytes().to_vec()).collect(),
        }
    }

    fn cont(mutations: Vec<Wire>) -> ExecuteResponse {
        ExecuteResponse {
            action: Some(Action::ContinueAction(ContinueAction {
                request_header_mutations: mutations,
            })),
        }
    }

    fn reject(status: u32, body: &[u8], headers: &[(&str, &str)]) -> ExecuteResponse {
        ExecuteResponse {
            action: Some(Action::RejectAction(RejectAction {
                http_status: status,
                body: body.to_vec(),
                headers: headers
                    .iter()
                    .map(|(n, v)| Header {
                        name: (*n).into(),
                        values: vec![v.as_bytes().to_vec()],
                    })
                    .collect(),
            })),
        }
    }

    fn error(response: ExecuteResponse, b: &CompiledPythonPlugin) -> &'static str {
        decide(response, b).unwrap_err().error.as_str()
    }

    #[test]
    fn a_valid_continue_maps_each_operation() {
        let b = binding(&["x-tier", "x-extra"], false);
        let decision = decide(
            cont(vec![
                wire(MutationOperation::Set, "X-Tier", &["gold"]),
                wire(MutationOperation::Append, "x-extra", &["a", "b"]),
                wire(MutationOperation::Remove, "x-tier", &[]),
            ]),
            &b,
        )
        .unwrap();
        let Decision::Continue(m) = decision else {
            panic!("expected continue")
        };
        assert_eq!(
            m.iter()
                .map(|m| (m.op, m.name.as_str(), m.values.len()))
                .collect::<Vec<_>>(),
            [
                (MutationOp::Set, "x-tier", 1),
                (MutationOp::Append, "x-extra", 2),
                (MutationOp::Remove, "x-tier", 0)
            ]
        );
    }

    #[test]
    fn an_empty_continue_is_valid_and_a_missing_action_is_not() {
        let b = binding(&["x-tier"], false);
        assert_eq!(
            decide(cont(vec![]), &b).unwrap(),
            Decision::Continue(vec![])
        );
        assert_eq!(
            error(ExecuteResponse { action: None }, &b),
            "empty_response"
        );
    }

    #[test]
    fn protected_and_not_owned_headers_have_their_own_error() {
        let b = binding(&["x-tier"], false);
        let set = |name: &str| cont(vec![wire(MutationOperation::Set, name, &["v"])]);
        assert_eq!(error(set("host"), &b), "protected_header");
        assert_eq!(error(set("X-Forwarded-For"), &b), "protected_header");
        assert_eq!(error(set("x-other"), &b), "not_owned");
        // One bad mutation refuses the whole answer.
        let mixed = cont(vec![
            wire(MutationOperation::Set, "x-tier", &["gold"]),
            wire(MutationOperation::Set, "x-other", &["v"]),
        ]);
        assert_eq!(error(mixed, &b), "not_owned");
    }

    #[test]
    fn malformed_mutations_are_invalid_mutation() {
        let b = binding(&["x-tier"], false);
        let one = |m: Wire| cont(vec![m]);
        assert_eq!(
            error(
                one(wire(MutationOperation::Unspecified, "x-tier", &["v"])),
                &b
            ),
            "invalid_mutation"
        );
        assert_eq!(
            error(
                one(wire(MutationOperation::Set, "x-tier", &["a\r\nb: c"])),
                &b
            ),
            "invalid_mutation"
        );
        assert_eq!(
            error(one(wire(MutationOperation::Set, "x-tier", &[])), &b),
            "invalid_mutation"
        );
        assert_eq!(
            error(one(wire(MutationOperation::Remove, "x-tier", &["v"])), &b),
            "invalid_mutation"
        );
        let not_utf8 = Wire {
            operation: MutationOperation::Set as i32,
            name: "x-tier".into(),
            values: vec![vec![0xff, 0xfe]],
        };
        assert_eq!(error(one(not_utf8), &b), "invalid_mutation");
        let too_many = (0..=MAX_MUTATIONS)
            .map(|_| wire(MutationOperation::Set, "x-tier", &["v"]))
            .collect();
        assert_eq!(error(cont(too_many), &b), "invalid_mutation");
    }

    #[test]
    fn exactly_the_mutation_limit_is_accepted_and_one_more_is_refused() {
        let b = binding(&["x-tier"], false);
        let many = |n: usize| {
            cont(
                (0..n)
                    .map(|_| wire(MutationOperation::Set, "x-tier", &["v"]))
                    .collect(),
            )
        };
        assert_eq!(MAX_MUTATIONS, 32);
        let Decision::Continue(m) = decide(many(MAX_MUTATIONS), &b).unwrap() else {
            panic!("expected continue")
        };
        assert_eq!(m.len(), MAX_MUTATIONS);
        assert_eq!(error(many(MAX_MUTATIONS + 1), &b), "invalid_mutation");
    }

    #[test]
    fn an_unknown_operation_number_is_invalid_mutation() {
        let b = binding(&["x-tier"], false);
        let unknown = Wire {
            operation: 99,
            name: "x-tier".into(),
            values: vec![b"v".to_vec()],
        };
        assert_eq!(error(cont(vec![unknown]), &b), "invalid_mutation");
    }

    #[test]
    fn errors_never_carry_a_header_name_or_value() {
        let b = binding(&["x-tier"], false);
        let e = decide(
            cont(vec![wire(
                MutationOperation::Set,
                "x-canary-name",
                &["canary-value"],
            )]),
            &b,
        )
        .unwrap_err();
        let text = format!("{e:?}");
        assert!(!text.contains("canary"));
    }

    #[test]
    fn a_reject_needs_allow_reject() {
        let r = || reject(403, b"no", &[("content-type", "text/plain; charset=utf-8")]);
        assert_eq!(error(r(), &binding(&[], false)), "invalid_reject");
        let Decision::Reject(rejection) = decide(r(), &binding(&[], true)).unwrap() else {
            panic!("expected reject")
        };
        assert_eq!(rejection.status, 403);
        assert_eq!(rejection.body, b"no");
        assert_eq!(
            rejection.headers,
            [("content-type", "text/plain; charset=utf-8".to_string())]
        );
    }

    #[test]
    fn a_reject_is_bounded() {
        let b = binding(&[], true);
        for status in [200, 302, 399, 500, 0] {
            assert_eq!(
                error(reject(status, b"", &[]), &b),
                "invalid_reject",
                "{status}"
            );
        }
        assert!(decide(reject(400, b"", &[]), &b).is_ok());
        assert!(decide(reject(499, b"", &[]), &b).is_ok());
        assert_eq!(
            error(reject(403, &vec![b'a'; 4097], &[]), &b),
            "invalid_reject"
        );
        assert!(decide(reject(403, &vec![b'a'; 4096], &[]), &b).is_ok());
        // The count bound (`MAX_REJECT_HEADERS`) is a second guard: with three
        // allowed names and duplicates refused, no list longer than three
        // passes, so exactly eight headers cannot be built to test it.
        let nine: Vec<(&str, &str)> = vec![
            ("content-type", "application/json"),
            ("retry-after", "1"),
            ("www-authenticate", "Basic"),
            ("x-a", "1"),
            ("x-b", "2"),
            ("x-c", "3"),
            ("x-d", "4"),
            ("x-e", "5"),
            ("x-f", "6"),
        ];
        assert_eq!(error(reject(429, b"", &nine), &b), "invalid_reject");
        // The value limit is exactly 1024 bytes.
        assert!(decide(reject(429, b"", &[("retry-after", &"1".repeat(1024))]), &b).is_ok());
        assert_eq!(
            error(reject(429, b"", &[("retry-after", &"1".repeat(1025))]), &b),
            "invalid_reject"
        );
        // A header with two values is refused.
        let two_values = ExecuteResponse {
            action: Some(Action::RejectAction(RejectAction {
                http_status: 429,
                body: Vec::new(),
                headers: vec![Header {
                    name: "retry-after".into(),
                    values: vec![b"1".to_vec(), b"2".to_vec()],
                }],
            })),
        };
        assert_eq!(error(two_values, &b), "invalid_reject");
        assert_eq!(
            error(reject(403, b"", &[("set-cookie", "a=b")]), &b),
            "invalid_reject"
        );
        assert_eq!(
            error(reject(403, b"", &[("content-type", "text/html")]), &b),
            "invalid_reject"
        );
        assert_eq!(
            error(
                reject(429, b"", &[("retry-after", "1"), ("Retry-After", "2")]),
                &b
            ),
            "invalid_reject"
        );
        assert_eq!(
            error(reject(429, b"", &[("retry-after", "1\r\nx: y")]), &b),
            "invalid_reject"
        );
        assert_eq!(
            error(
                reject(401, b"", &[("www-authenticate", &"a".repeat(1025))]),
                &b
            ),
            "invalid_reject"
        );
        assert!(
            decide(
                reject(401, b"", &[("WWW-Authenticate", "Bearer realm=\"x\"")]),
                &b
            )
            .is_ok()
        );
        assert!(
            decide(
                reject(403, b"{}", &[("content-type", "application/problem+json")]),
                &b
            )
            .is_ok()
        );
    }
}
