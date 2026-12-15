use std::fmt;

/// The parts of a request that route selection looks at. Values are kept in
/// their raw on-the-wire form: the path and query are never percent-decoded,
/// so routing sees exactly what the upstream will receive.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RequestMeta {
    listener_id: Option<String>,
    host: String,
    method: String,
    path: String,
    query: Option<String>,
    headers: Vec<(String, String)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RequestMetaError {
    /// The method is empty or not an HTTP token.
    InvalidMethod,
    /// The request target is not in origin form (`/path?query`).
    InvalidTarget,
}

impl fmt::Display for RequestMetaError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            RequestMetaError::InvalidMethod => f.write_str("method must be an HTTP token"),
            RequestMetaError::InvalidTarget => f.write_str("target must start with `/`"),
        }
    }
}

impl std::error::Error for RequestMetaError {}

impl RequestMeta {
    /// `host` may carry a port, which is ignored. `target` is the origin-form
    /// request target, for example `/api/orders?id=7`.
    pub fn new(host: &str, method: &str, target: &str) -> Result<Self, RequestMetaError> {
        if method.is_empty()
            || !method
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b))
        {
            return Err(RequestMetaError::InvalidMethod);
        }
        if !target.starts_with('/') {
            return Err(RequestMetaError::InvalidTarget);
        }
        let (path, query) = match target.split_once('?') {
            Some((path, query)) => (path.to_string(), Some(query.to_string())),
            None => (target.to_string(), None),
        };
        Ok(Self {
            listener_id: None,
            host: normalise_request_host(host),
            method: method.to_string(),
            path,
            query,
            headers: Vec::new(),
        })
    }

    /// Restricts selection to routes attached to this listener.
    pub fn with_listener(mut self, listener_id: impl Into<String>) -> Self {
        self.listener_id = Some(listener_id.into());
        self
    }

    /// The same request with another method (a CORS preflight is routed
    /// with its `Access-Control-Request-Method`).
    pub fn with_method(mut self, method: &str) -> Self {
        self.method = method.to_string();
        self
    }

    /// Adds one header value. Repeated names are kept as separate values.
    pub fn with_header(mut self, name: &str, value: &str) -> Self {
        self.headers
            .push((name.to_ascii_lowercase(), value.to_string()));
        self
    }

    pub fn listener_id(&self) -> Option<&str> {
        self.listener_id.as_deref()
    }
    pub fn host(&self) -> &str {
        &self.host
    }
    pub fn method(&self) -> &str {
        &self.method
    }
    pub fn path(&self) -> &str {
        &self.path
    }
    pub fn query(&self) -> Option<&str> {
        self.query.as_deref()
    }
    pub fn headers(&self) -> &[(String, String)] {
        &self.headers
    }
}

/// Lowercases, strips a trailing dot and removes any port.
fn normalise_request_host(raw: &str) -> String {
    let host = raw.trim().to_ascii_lowercase();
    let host = if host.starts_with('[') {
        match host.find(']') {
            Some(end) => host[..=end].to_string(),
            None => host,
        }
    } else {
        match host.rsplit_once(':') {
            Some((name, port)) if !port.is_empty() && port.bytes().all(|b| b.is_ascii_digit()) => {
                name.to_string()
            }
            _ => host,
        }
    };
    host.strip_suffix('.').map(str::to_string).unwrap_or(host)
}
