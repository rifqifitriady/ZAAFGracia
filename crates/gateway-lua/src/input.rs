//! What a plugin may see of a request.

/// Request headers never shown to a plugin.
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
            .filter(|(name, _)| !CREDENTIAL_HEADERS.contains(&name.as_str()))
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
