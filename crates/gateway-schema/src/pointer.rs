//! RFC 6901 pointers into the schema (compile problems, built from the document's own keys).

/// Appends `/` and the escaped `segment` (`~` becomes `~0`, `/` becomes `~1`).
pub(crate) fn push_segment(out: &mut String, segment: &str) {
    out.push('/');
    for ch in segment.chars() {
        match ch {
            '~' => out.push_str("~0"),
            '/' => out.push_str("~1"),
            other => out.push(other),
        }
    }
}

/// Appends `/` and a decimal array index.
pub(crate) fn push_index(out: &mut String, index: usize) {
    out.push('/');
    out.push_str(&index.to_string());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escapes_tilde_and_slash() {
        let mut out = String::new();
        push_segment(&mut out, "a/b~c");
        assert_eq!(out, "/a~1b~0c");
    }

    #[test]
    fn appends_indexes() {
        let mut out = String::from("/allOf");
        push_index(&mut out, 12);
        assert_eq!(out, "/allOf/12");
    }
}
