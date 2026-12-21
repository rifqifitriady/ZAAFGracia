//! Building the `ExecuteRequest` (spec §8, §9.4): only the binding's
//! `input_headers`, visible ASCII values only, bounded in size.

use gateway_config::CompiledPythonPlugin;
use prost::Message;

use crate::python_plugin::error::CallError;
use crate::python_plugin::plugin_proto::{ExecuteRequest, Header, Phase};

/// `ExecuteRequest.sdk_version`.
pub const SDK_VERSION: &str = "gateway.python/v1";
/// The longest path sent to a plugin.
pub const MAX_PATH_BYTES: usize = 4096;

/// Builds the request for one call. `headers` are the request headers after
/// the E1b modifier (lowercase names); `path` is the effective path without
/// the query. A request that would exceed `max_request_bytes`, or whose path
/// is over 4096 bytes, is refused here: it is never sent.
pub fn build_request<'a>(
    binding: &CompiledPythonPlugin,
    max_request_bytes: u32,
    route_id: &str,
    request_id: &str,
    method: &str,
    path: &str,
    headers: impl Iterator<Item = (&'a str, &'a str)>,
) -> Result<ExecuteRequest, CallError> {
    if path.len() > MAX_PATH_BYTES {
        return Err(CallError::INPUT_TOO_LARGE);
    }
    let mut allowed: Vec<Header> = binding
        .input_headers
        .iter()
        .map(|name| Header {
            name: name.clone(),
            values: Vec::new(),
        })
        .collect();
    for (name, value) in headers {
        // The values are scanned only for a header the binding asked for.
        if let Some(h) = allowed
            .iter_mut()
            .find(|h| h.name.eq_ignore_ascii_case(name))
            && value.bytes().all(|b| (0x20..=0x7e).contains(&b))
        {
            h.values.push(value.as_bytes().to_vec());
        }
    }
    allowed.retain(|h| !h.values.is_empty());
    let request = ExecuteRequest {
        sdk_version: SDK_VERSION.into(),
        request_id: request_id.into(),
        route_id: route_id.into(),
        plugin_id: binding.plugin.clone(),
        phase: Phase::BeforeUpstream as i32,
        method: method.into(),
        path: path.into(),
        allowed_headers: allowed,
        plugin_config_json: binding.config_json.clone(),
        // The call sets the real value later, at most `deadline_ms - 1`; the
        // size check counts that largest value, so a request that passes here
        // still fits once it is set.
        remaining_timeout_ms: binding.deadline_ms.saturating_sub(1),
    };
    if request.encoded_len() > max_request_bytes as usize {
        return Err(CallError::INPUT_TOO_LARGE);
    }
    Ok(ExecuteRequest {
        remaining_timeout_ms: 0,
        ..request
    })
}

#[cfg(test)]
mod tests {
    use gateway_config::FailureMode;

    use super::*;

    fn binding(inputs: &[&str]) -> CompiledPythonPlugin {
        CompiledPythonPlugin {
            id: "p".into(),
            server: "s".into(),
            server_index: 0,
            plugin: "enrich".into(),
            config_json: br#"{"k":1}"#.to_vec(),
            input_headers: inputs.iter().map(|s| s.to_string()).collect(),
            owned_headers: vec!["x-tier".into()],
            deadline_ms: 20,
            failure_mode: FailureMode::Closed,
            allow_reject: false,
        }
    }

    fn build(
        b: &CompiledPythonPlugin,
        max: u32,
        path: &str,
        h: &[(&str, &str)],
    ) -> Result<ExecuteRequest, CallError> {
        build_request(b, max, "route", "rid", "GET", path, h.iter().copied())
    }

    #[test]
    fn only_the_input_headers_are_sent_and_repeated_values_keep_their_order() {
        let b = binding(&["x-user", "accept"]);
        let r = build(
            &b,
            32768,
            "/a",
            &[
                ("accept", "a"),
                ("authorization", "Bearer s"),
                ("x-user", "1"),
                ("accept", "b"),
            ],
        )
        .unwrap();
        assert_eq!(r.sdk_version, "gateway.python/v1");
        assert_eq!(r.phase, Phase::BeforeUpstream as i32);
        assert_eq!(
            (
                r.route_id.as_str(),
                r.request_id.as_str(),
                r.method.as_str()
            ),
            ("route", "rid", "GET")
        );
        assert_eq!(r.plugin_id, "enrich");
        assert_eq!(r.plugin_config_json, br#"{"k":1}"#);
        let sent: Vec<(&str, Vec<&[u8]>)> = r
            .allowed_headers
            .iter()
            .map(|h| {
                (
                    h.name.as_str(),
                    h.values.iter().map(Vec::as_slice).collect(),
                )
            })
            .collect();
        assert_eq!(
            sent,
            [
                ("x-user", vec![&b"1"[..]]),
                ("accept", vec![&b"a"[..], &b"b"[..]])
            ]
        );
    }

    #[test]
    fn values_that_are_not_visible_ascii_are_omitted() {
        let b = binding(&["x-user"]);
        let r = build(
            &b,
            32768,
            "/",
            &[
                ("x-user", "caf\u{e9}"),
                ("x-user", "ok"),
                ("x-user", "a\u{7f}"),
            ],
        )
        .unwrap();
        assert_eq!(r.allowed_headers[0].values, [b"ok".to_vec()]);
        let none = build(&b, 32768, "/", &[("x-user", "caf\u{e9}")]).unwrap();
        assert!(none.allowed_headers.is_empty());
    }

    #[test]
    fn a_path_over_4096_bytes_or_a_request_over_the_cap_is_input_too_large() {
        let b = binding(&["x-user"]);
        assert_eq!(
            build(&b, 1048576, &"a".repeat(4097), &[]).unwrap_err(),
            CallError::INPUT_TOO_LARGE
        );
        assert!(build(&b, 1048576, &"a".repeat(4096), &[]).is_ok());
        let long = "v".repeat(3000);
        assert_eq!(
            build(&b, 1024, "/", &[("x-user", &long)]).unwrap_err(),
            CallError::INPUT_TOO_LARGE
        );
    }

    #[test]
    fn a_request_header_name_matches_whatever_its_case() {
        let b = binding(&["x-user"]);
        let r = build(&b, 32768, "/", &[("X-User", "1"), ("x-USER", "2")]).unwrap();
        assert_eq!(r.allowed_headers.len(), 1);
        assert_eq!(r.allowed_headers[0].name, "x-user");
        assert_eq!(r.allowed_headers[0].values, [b"1".to_vec(), b"2".to_vec()]);
    }

    #[test]
    fn a_request_of_exactly_max_request_bytes_is_sent_and_one_byte_less_room_is_not() {
        let b = binding(&["x-user"]);
        let headers = [("x-user", "value")];
        let built = build(&b, u32::MAX, "/", &headers).unwrap();
        // What goes on the wire once the call has set its largest timeout.
        let on_the_wire = ExecuteRequest {
            remaining_timeout_ms: b.deadline_ms - 1,
            ..built
        };
        let size = on_the_wire.encoded_len();
        assert!(build(&b, size as u32, "/", &headers).is_ok());
        assert_eq!(
            build(&b, size as u32 - 1, "/", &headers).unwrap_err(),
            CallError::INPUT_TOO_LARGE
        );
    }

    #[test]
    fn the_size_check_leaves_room_for_the_timeout_the_call_sets_later() {
        // A deadline of 1000 ms needs a two-byte timeout field value; the
        // request returned has none yet.
        let mut b = binding(&["x-user"]);
        b.deadline_ms = 1000;
        let headers = [("x-user", "value")];
        let bare = build(&b, u32::MAX, "/", &headers).unwrap();
        assert_eq!(bare.remaining_timeout_ms, 0);
        let mut sent = bare.clone();
        sent.remaining_timeout_ms = 999;
        assert!(sent.encoded_len() > bare.encoded_len());
        // Room for the bare request only is not enough.
        assert_eq!(
            build(&b, bare.encoded_len() as u32, "/", &headers).unwrap_err(),
            CallError::INPUT_TOO_LARGE
        );
        assert!(build(&b, sent.encoded_len() as u32, "/", &headers).is_ok());
    }
}
