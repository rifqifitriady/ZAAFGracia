use gateway_lua::{CREDENTIAL_HEADERS, PluginInput};

#[test]
fn credentials_are_dropped_names_lowercased_and_the_query_removed() {
    let input = PluginInput::new(
        "POST",
        "/api/x?token=secret",
        "orders",
        "req-1",
        [
            ("Authorization", "Bearer secret"),
            ("COOKIE", "a=b"),
            ("Proxy-Authorization", "Basic secret"),
            ("X-Tag", "a"),
            ("x-tag", "b"),
        ],
    );
    assert_eq!(input.method, "POST");
    assert_eq!(input.path, "/api/x");
    assert_eq!(input.route_id, "orders");
    assert_eq!(input.request_id, "req-1");
    assert_eq!(
        input.headers(),
        [
            ("x-tag".to_string(), "a".to_string()),
            ("x-tag".to_string(), "b".to_string())
        ]
    );
    assert_eq!(
        CREDENTIAL_HEADERS,
        ["authorization", "proxy-authorization", "cookie"]
    );
}

#[test]
fn a_path_that_is_only_a_query_becomes_the_root_path() {
    for path in ["?a=b", "", "?", "/?a=b", "/x?y?z"] {
        let input = PluginInput::new("GET", path, "r", "id", []);
        let expected = match path {
            "/x?y?z" => "/x",
            "" | "?" | "?a=b" | "/?a=b" => "/",
            _ => unreachable!(),
        };
        assert_eq!(input.path, expected, "{path:?}");
    }
}
