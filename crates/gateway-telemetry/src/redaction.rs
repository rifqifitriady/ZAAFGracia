//! The single place that turns request data into loggable strings.

/// Longest path written to the access log, in bytes.
pub const MAX_LOGGED_PATH_BYTES: usize = 512;

/// The path as logged: never the query, cut at `MAX_LOGGED_PATH_BYTES` on a
/// character boundary. Returns the logged text and whether it was cut.
///
/// Callers pass `Uri::path`, which never holds a `?` (an encoded one is
/// `%3F`), so the cut at the first `?` changes nothing for them; it is the
/// guard that keeps a path-and-query passed by mistake out of the log.
pub fn log_path(path: &str) -> (&str, bool) {
    let path = path.split('?').next().unwrap_or(path);
    if path.len() <= MAX_LOGGED_PATH_BYTES {
        return (path, false);
    }
    let mut end = MAX_LOGGED_PATH_BYTES;
    while !path.is_char_boundary(end) {
        end -= 1;
    }
    (&path[..end], true)
}

/// Escapes a Prometheus label value (`\`, `"` and newline).
pub(crate) fn label_value(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for c in value.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '"' => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            c => out.push(c),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_paths_are_kept() {
        assert_eq!(log_path("/api/x"), ("/api/x", false));
    }

    #[test]
    fn long_paths_are_cut_on_a_char_boundary() {
        let path = format!("/{}", "é".repeat(400));
        let (logged, cut) = log_path(&path);
        assert!(cut);
        assert!(logged.len() <= MAX_LOGGED_PATH_BYTES);
        assert!(path.starts_with(logged));
    }

    #[test]
    fn label_values_are_escaped() {
        assert_eq!(label_value("a\"b\\c\nd"), "a\\\"b\\\\c\\nd");
    }
}
