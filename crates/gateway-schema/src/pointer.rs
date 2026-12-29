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

/// Cuts `pointer` to at most `max` bytes on a segment boundary. Every `/` of a pointer starts a
/// segment (a `/` inside a name is written `~1`), so the result is the longest prefix that ends
/// before a segment and is itself a valid pointer, to an ancestor of the original. A pointer that
/// already fits is returned whole; when not even the first segment fits the result is `""`.
pub(crate) fn cut_to_segments(pointer: &str, max: usize) -> &str {
    if pointer.len() <= max {
        return pointer;
    }
    // `/` is ASCII, so a byte index found here is always a character boundary.
    match pointer.as_bytes()[..=max].iter().rposition(|b| *b == b'/') {
        Some(index) => &pointer[..index],
        None => "",
    }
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

    #[test]
    fn a_pointer_that_fits_is_not_cut() {
        assert_eq!(cut_to_segments("/a/b", 4), "/a/b");
        assert_eq!(cut_to_segments("", 0), "");
    }

    #[test]
    fn a_long_pointer_is_cut_before_the_segment_that_does_not_fit() {
        assert_eq!(cut_to_segments("/aa/bb/cc", 8), "/aa/bb");
        // the cut may fall exactly on a `/`
        assert_eq!(cut_to_segments("/aa/bb/cc", 6), "/aa/bb");
        assert_eq!(cut_to_segments("/aa/bb/cc", 5), "/aa");
        assert_eq!(cut_to_segments("/aa/bb/cc", 2), "");
    }

    #[test]
    fn a_cut_never_splits_an_escape_or_a_character() {
        // `~1` is one segment byte pair: "/a~1b" must not become "/a~"
        assert_eq!(cut_to_segments("/x/a~1b", 5), "/x");
        assert_eq!(cut_to_segments("/x/\u{e9}\u{e9}", 5), "/x");
    }
}
