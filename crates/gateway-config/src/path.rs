//! Raw request-path helpers shared by the proxy and the route filters.

/// True when any segment of the raw path is `.` or `..`, including
/// percent-encoded dots (`%2e`, any case). A `;` parameter (`..;x`, also as
/// `%3b`) ends the segment, as servlet containers treat it. Nothing else is
/// decoded.
pub fn has_dot_segment(path: &str) -> bool {
    path.split('/').any(|segment| {
        let mut decoded = String::with_capacity(segment.len());
        let mut rest = segment;
        while !rest.is_empty() {
            if rest.starts_with(';') {
                break;
            }
            match rest.get(..3) {
                Some(p) if p.eq_ignore_ascii_case("%3b") => break,
                Some(p) if p.eq_ignore_ascii_case("%2e") => {
                    decoded.push('.');
                    rest = &rest[3..];
                }
                _ => {
                    let c = rest.chars().next().expect("non-empty");
                    decoded.push(c);
                    rest = &rest[c.len_utf8()..];
                }
            }
            if decoded.len() > 2 {
                return false;
            }
        }
        decoded == "." || decoded == ".."
    })
}
