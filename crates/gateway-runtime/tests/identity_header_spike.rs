//! Spike of slice E2b1: what Pingora's `RequestHeader` does with the spellings of an identity header.
//!
//! Three facts the identity header strip stands on, shown against the pinned Pingora:
//!
//! 1. Names are folded to lower case when they are stored, so `X-Zaaf-Auth-Consumer` and
//!    `x-zaaf-auth-consumer` are one key, while `x_zaaf_auth_consumer` is another (the underscore is a
//!    valid header-name character and stays as sent).
//! 2. `remove_header` drops every value of a name (duplicate header lines included).
//! 3. After removal, the HTTP/1.1 wire form that the gateway writes upstream holds none of the names, in
//!    any case: the case map of the request does not bring a removed name back.

use pingora::http::RequestHeader;

fn request(lines: &[(&str, &str)]) -> RequestHeader {
    let mut request = RequestHeader::build("GET", b"/api/orders", None).unwrap();
    for (name, value) in lines {
        request
            .append_header(name.to_string(), value.to_string())
            .unwrap();
    }
    request
}

fn wire(request: &RequestHeader) -> String {
    let mut buf: Vec<u8> = Vec::new();
    request.header_to_h1_wire(&mut buf);
    String::from_utf8(buf).unwrap().to_ascii_lowercase()
}

#[test]
fn case_variants_are_one_key_and_the_underscore_variant_is_another() {
    let request = request(&[
        ("X-Zaaf-Auth-Consumer", "a"),
        ("x-zaaf-auth-consumer", "b"),
        ("x_zaaf_auth_consumer", "c"),
        ("X_ZAAF_AUTH_CONSUMER", "d"),
    ]);
    let mut keys: Vec<&str> = request.headers.keys().map(|k| k.as_str()).collect();
    keys.sort_unstable();
    assert_eq!(keys, ["x-zaaf-auth-consumer", "x_zaaf_auth_consumer"]);
    assert_eq!(
        request
            .headers
            .get_all("x-zaaf-auth-consumer")
            .iter()
            .count(),
        2
    );
    assert_eq!(
        request
            .headers
            .get_all("x_zaaf_auth_consumer")
            .iter()
            .count(),
        2
    );
}

#[test]
fn remove_header_drops_every_value_and_the_wire_form_loses_the_name() {
    let mut request = request(&[
        ("Host", "api.localhost"),
        ("X-Zaaf-Auth-Consumer", "a"),
        ("x-zaaf-auth-consumer", "b"),
        ("x_zaaf_auth_consumer", "c"),
        ("X_ZAAF_AUTH_CONSUMER", "d"),
        ("X-Other", "kept"),
    ]);
    assert!(wire(&request).contains("x-zaaf-auth-consumer: a"));
    request.remove_header("x-zaaf-auth-consumer");
    request.remove_header("x_zaaf_auth_consumer");
    let wire = wire(&request);
    assert!(!wire.contains("zaaf"), "{wire}");
    assert!(wire.contains("x-other: kept"), "{wire}");
    assert_eq!(request.headers.keys().count(), 2);
}
