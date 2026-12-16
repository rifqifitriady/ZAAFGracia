use gateway_config::has_dot_segment;

#[test]
fn detects_literal_and_encoded_dot_segments() {
    for path in [
        "/api/../admin",
        "/api/./x",
        "/api/..",
        "/..",
        "/api/%2e%2e/x",
        "/api/%2E%2E/x",
        "/api/.%2e/x",
        "/api/%2E./x",
        "/api/%2e/x",
        "/api/x/%2e%2E",
        "/api/..;/admin",
        "/api/..;jsessionid=x/admin",
        "/api/.;x/y",
        "/api/%2e%2e;x/admin",
        "/api/..%3b/admin",
        "/api/..%3B/admin",
        "/api/x/..;",
    ] {
        assert!(has_dot_segment(path), "{path}");
    }
}

#[test]
fn accepts_paths_without_dot_segments() {
    for path in [
        "/",
        "/api",
        "/api/x.y",
        "/api/.hidden",
        "/api/..x",
        "/api/x..",
        "/api/...",
        "/api/%2e%2e%2e",
        "/api/a%2Fb/%7euser",
        "/api//double//slash",
        "/api/%2",
        "/api/é/%2ex",
        "/api/a;b/c",
        "/api/;/x",
        "/api/...;x",
        "/api/x..;y",
        "/api/%3b../x",
    ] {
        assert!(!has_dot_segment(path), "{path}");
    }
}
