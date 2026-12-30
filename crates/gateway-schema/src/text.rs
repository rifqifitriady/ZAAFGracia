/// Cuts a document-derived string at `max_bytes` (on a character boundary) and replaces control
/// characters with `?`, so it is safe to print in a report or a log line.
pub fn sanitize_text(text: &str, max_bytes: usize) -> String {
    let mut out = String::with_capacity(text.len().min(max_bytes));
    for ch in text.chars() {
        if out.len() + ch.len_utf8() > max_bytes {
            break;
        }
        out.push(if ch.is_control() { '?' } else { ch });
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn short_text_is_unchanged() {
        assert_eq!(sanitize_text("date-time", 128), "date-time");
    }

    #[test]
    fn cuts_at_a_character_boundary() {
        assert_eq!(sanitize_text("aé", 2), "a");
        assert_eq!(sanitize_text("aé", 3), "aé");
        assert_eq!(sanitize_text("abcdef", 0), "");
    }

    #[test]
    fn control_characters_become_question_marks() {
        assert_eq!(sanitize_text("a\nb\u{0}c\u{7f}", 128), "a?b?c?");
    }
}
