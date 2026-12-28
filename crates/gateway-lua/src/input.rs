//! What a plugin may see of a request.

/// Request headers never shown to a plugin: these, and every spelling of the
/// reserved `x-zaaf-auth` identity prefix (E2b1), which only the gateway
/// sets, and only after the plugins have run.
pub const CREDENTIAL_HEADERS: [&str; 3] = ["authorization", "proxy-authorization", "cookie"];

/// The allow-listed view of one request: method, path without the query,
/// route and request ids, and every header except the credential headers.
/// Header names are lowercase; repeated headers keep every value in order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PluginInput {
    pub method: String,
    pub path: String,
    pub route_id: String,
    pub request_id: String,
    headers: Vec<(String, String)>,
}

impl PluginInput {
    pub fn new<'a>(
        method: &str,
        path: &str,
        route_id: &str,
        request_id: &str,
        headers: impl IntoIterator<Item = (&'a str, &'a str)>,
    ) -> Self {
        let path = path.split_once('?').map_or(path, |(path, _query)| path);
        let path = if path.is_empty() { "/" } else { path };
        let headers = headers
            .into_iter()
            .map(|(name, value)| (name.to_ascii_lowercase(), value.to_string()))
            .filter(|(name, _)| {
                !CREDENTIAL_HEADERS.contains(&name.as_str())
                    && !gateway_config::is_reserved_identity_header(name)
            })
            .collect();
        Self {
            method: method.to_string(),
            path: path.to_string(),
            route_id: route_id.to_string(),
            request_id: request_id.to_string(),
            headers,
        }
    }

    pub fn headers(&self) -> &[(String, String)] {
        &self.headers
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn credentials_and_every_spelling_of_the_identity_prefix_are_hidden() {
        let input = PluginInput::new(
            "GET",
            "/api/x?q=1",
            "api",
            "r-1",
            [
                ("Authorization", "Bearer t"),
                ("x-zaaf-auth-consumer", "jwt:root"),
                ("X_ZAAF_AUTH_ROLES", "admin"),
                ("x_zaaf_auth", "1"),
                ("x-zaaf-authx", "kept"),
                ("x-tier", "gold"),
            ],
        );
        let names: Vec<&str> = input.headers().iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(names, ["x-zaaf-authx", "x-tier"]);
    }
}
