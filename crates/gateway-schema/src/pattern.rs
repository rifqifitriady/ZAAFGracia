//! The meaning of a `pattern`: the Rust `regex` engine, with `\d`, `\w` and `\b` given the
//! ECMA 262 meaning, which is ASCII.
//!
//! In the `regex` crate these three are Unicode-aware, which is both different from what a
//! JSON Schema author means (`\d` is `[0-9]`) and expensive: `\w` alone compiles to a program
//! of tens of kilobytes. `prepare` rewrites them before compiling, token by token:
//!
//! | written | compiled as |
//! |---|---|
//! | `\d`, `\D` | `[0-9]`, `[^0-9]` |
//! | `\w`, `\W` | `[0-9A-Za-z_]`, `[^0-9A-Za-z_]` |
//! | `\b`, `\B` | `(?-u:\b)`, `(?-u:\B)` (outside a class) |
//!
//! Inside a bracket class the replacement is a nested class, which the engine unites with the
//! rest; that keeps `[\w-.]` (a `-` after a class escape is a literal in ECMA 262) valid.
//! `\s`, `.` and `\p{..}` stay as the engine has them (`\s` is Unicode white space in ECMA 262
//! too). A pattern that still uses a construct that is wider than ECMA 262 on non-ASCII input
//! (`.`, `\p{..}`, `\P{..}`) gets a `PATTERN_UNICODE_CLASS` note. The scan is a small state
//! machine over the pattern text, not a parser: it follows escapes and bracket classes, which
//! is all the rewrite needs; whatever else the text holds is the engine's to accept or refuse.

/// The pattern as the engine will compile it, and what it found on the way.
pub(crate) struct Prepared {
    pub text: String,
    /// True when the pattern still holds a construct that is Unicode-wide: `.`, `\p`, `\P`.
    pub unicode_wide: bool,
}

pub(crate) fn prepare(pattern: &str) -> Prepared {
    let mut text = String::with_capacity(pattern.len() + 16);
    let mut unicode_wide = false;
    // Depth of nested bracket classes, and whether the next character is the first of a class
    // (where a `]` is a literal), possibly after a `^`.
    let mut class_depth = 0usize;
    let mut class_start = false;
    let mut chars = pattern.chars();
    while let Some(c) = chars.next() {
        let inside = class_depth > 0;
        match c {
            '\\' => {
                class_start = false;
                let Some(next) = chars.next() else {
                    // A trailing backslash: the engine refuses it.
                    text.push('\\');
                    break;
                };
                match (next, inside) {
                    ('d', _) => text.push_str("[0-9]"),
                    ('D', _) => text.push_str("[^0-9]"),
                    ('w', _) => text.push_str("[0-9A-Za-z_]"),
                    ('W', _) => text.push_str("[^0-9A-Za-z_]"),
                    ('b', false) => text.push_str("(?-u:\\b)"),
                    ('B', false) => text.push_str("(?-u:\\B)"),
                    ('p' | 'P', _) => {
                        unicode_wide = true;
                        text.push('\\');
                        text.push(next);
                    }
                    _ => {
                        text.push('\\');
                        text.push(next);
                    }
                }
            }
            '[' => {
                class_depth += 1;
                class_start = true;
                text.push('[');
            }
            '^' if inside && class_start => text.push('^'),
            ']' if inside && !class_start => {
                class_depth -= 1;
                text.push(']');
            }
            '.' if !inside => {
                unicode_wide = true;
                class_start = false;
                text.push('.');
            }
            other => {
                class_start = false;
                text.push(other);
            }
        }
    }
    Prepared { text, unicode_wide }
}
