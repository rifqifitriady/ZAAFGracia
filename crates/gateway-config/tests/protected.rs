use gateway_config::{
    PROTECTED_REQUEST_HEADERS, PROTECTED_RESPONSE_HEADERS, is_protected_request_header,
    is_protected_response_header,
};
use serde_json::Value;

fn schema() -> Value {
    let path = format!(
        "{}/../../contracts/config/native-v1alpha1.schema.json",
        env!("CARGO_MANIFEST_DIR")
    );
    serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap()
}

#[test]
fn the_response_list_and_every_access_control_header_are_protected_in_any_case() {
    assert_eq!(PROTECTED_RESPONSE_HEADERS.len(), 9);
    for name in PROTECTED_RESPONSE_HEADERS {
        assert!(is_protected_response_header(name), "{name}");
        assert!(
            is_protected_response_header(&name.to_ascii_uppercase()),
            "{name}"
        );
    }
    assert!(is_protected_response_header("Access-Control-Allow-Origin"));
    assert!(is_protected_response_header("access-control-anything"));
    for name in [
        "vary",
        "set-cookie",
        "cache-control",
        "server",
        "authorization",
        "cookie",
        "x-api-version",
    ] {
        assert!(!is_protected_response_header(name), "{name}");
    }
}

#[test]
fn the_two_lists_differ_by_direction() {
    for name in [
        "authorization",
        "proxy-authorization",
        "cookie",
        "host",
        "expect",
        "forwarded",
        "x-real-ip",
    ] {
        assert!(is_protected_request_header(name), "{name}");
        assert!(!is_protected_response_header(name), "{name}");
    }
    assert!(is_protected_request_header("x-forwarded-proto"));
    assert!(!is_protected_request_header("access-control-allow-origin"));
}

#[test]
fn the_schema_names_exactly_the_protected_lists() {
    let schema = schema();
    let enum_of = |def: &str| -> Vec<String> {
        schema["$defs"][def]["not"]["enum"]
            .as_array()
            .unwrap_or_else(|| panic!("{def} has no not.enum"))
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect()
    };
    assert_eq!(enum_of("requestHeaderName"), PROTECTED_REQUEST_HEADERS);
    assert_eq!(enum_of("responseHeaderName"), PROTECTED_RESPONSE_HEADERS);
    let pattern = |def: &str| {
        schema["$defs"][def]["pattern"]
            .as_str()
            .unwrap()
            .to_string()
    };
    assert!(pattern("requestHeaderName").starts_with("^(?!x-forwarded-)"));
    assert!(pattern("responseHeaderName").starts_with("^(?!access-control-)"));
}
