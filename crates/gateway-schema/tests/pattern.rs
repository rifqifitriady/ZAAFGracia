//! `pattern`: ECMA 262 with the `u` flag, compiled with the linear-time `regex` engine under
//! hard limits. Constructs outside the accepted subset are refused (look-around and
//! back-references among them), Unicode property classes are reported, and a hostile pattern or
//! a hostile string cannot cost more than the budget.

mod common;

use std::time::{Duration, Instant};

use common::{check_with, compiled, invalid, only_problem, steps, valid};
use gateway_schema::Keyword::Pattern;
use gateway_schema::{NoteCode, SchemaCode, ValidateLimits, Verdict, limits};
use serde_json::{Value, json};

#[test]
fn a_pattern_is_an_unanchored_search() {
    let schema = json!({ "pattern": "b+c" });
    valid(&schema, &json!("abbbcd"));
    valid(&schema, &json!("bc"));
    invalid(&schema, &json!("ac"), Pattern, "");
    invalid(&schema, &json!(""), Pattern, "");
    // anchors work as in the standard
    let anchored = json!({ "pattern": "^[a-c]+$" });
    valid(&anchored, &json!("abcabc"));
    invalid(&anchored, &json!("abcd"), Pattern, "");
    // only strings are checked
    valid(&schema, &json!(12));
    valid(&schema, &json!(null));
    valid(&schema, &json!(["zzz"]));
}

#[test]
fn a_pattern_below_a_property_reports_that_property() {
    let schema =
        json!({ "properties": { "sku": { "type": "string", "pattern": "^[A-Z]{3}-[0-9]{4}$" } } });
    valid(&schema, &json!({ "sku": "ABC-1234" }));
    invalid(&schema, &json!({ "sku": "abc-1234" }), Pattern, "/sku");
}

#[test]
fn length_bounds_run_before_the_pattern() {
    let schema = json!({ "minLength": 5, "pattern": "^z+$" });
    invalid(&schema, &json!("a"), gateway_schema::Keyword::MinLength, "");
    invalid(&schema, &json!("abcde"), Pattern, "");
}

#[test]
fn a_string_longer_than_8192_bytes_violates_the_pattern_without_running_it() {
    let schema = json!({ "pattern": "a" });
    let at_cap = "a".repeat(limits::MAX_PATTERN_INPUT_BYTES);
    valid(&schema, &json!(at_cap));
    let over = "a".repeat(limits::MAX_PATTERN_INPUT_BYTES + 1);
    invalid(&schema, &json!(over), Pattern, "");
    // the bound is in bytes: 4,097 two-byte characters are 8,194 bytes
    let wide = "é".repeat(4_097);
    invalid(&schema, &json!(wide), Pattern, "");
    // a string over the cap costs one step (the node), not the length of the string
    assert_eq!(steps(&schema, &json!("a".repeat(100_000))), 1);
}

#[test]
fn a_pattern_costs_one_plus_the_length_over_64_steps() {
    let schema = json!({ "pattern": "a" });
    // the node pair, then 1 + len/64 for the pattern
    assert_eq!(steps(&schema, &json!("a")), 2);
    assert_eq!(steps(&schema, &json!("a".repeat(63))), 2);
    assert_eq!(steps(&schema, &json!("a".repeat(64))), 3);
    assert_eq!(steps(&schema, &json!("a".repeat(8_192))), 1 + 1 + 128);
    // a non-string costs no pattern steps
    assert_eq!(steps(&schema, &json!(5)), 1);
}

#[test]
fn the_pattern_cost_counts_against_the_budget() {
    let schema = json!({ "pattern": "a" });
    let value = json!("a".repeat(640));
    // 1 + 1 + 10 steps
    let limits = |max_steps| ValidateLimits {
        max_steps,
        ..ValidateLimits::default()
    };
    assert_eq!(
        check_with(&schema, &value, &limits(12)).verdict,
        Verdict::Valid
    );
    assert!(matches!(
        check_with(&schema, &value, &limits(11)).verdict,
        Verdict::Budget(_)
    ));
}

#[test]
fn look_around_and_back_references_are_refused() {
    for pattern in [
        "(?=a)",
        "(?!a)",
        "(?<=a)b",
        "(?<!a)b",
        "(a)\\1",
        "(?<n>a)\\k<n>",
    ] {
        let (code, pointer, keyword) =
            only_problem(&json!({ "properties": { "a": { "pattern": pattern } } }));
        assert_eq!(code, SchemaCode::PatternInvalid, "{pattern}");
        assert_eq!(pointer, "/properties/a/pattern");
        assert_eq!(keyword.as_deref(), Some("pattern"));
    }
}

#[test]
fn a_pattern_that_is_not_valid_is_refused_without_its_text() {
    for pattern in ["(", "[a-", "a{2,1}", "*a", "\\"] {
        let (code, _, keyword) = only_problem(&json!({ "pattern": pattern }));
        assert_eq!(code, SchemaCode::PatternInvalid, "{pattern}");
        assert_eq!(keyword.as_deref(), Some("pattern"));
    }
    let (code, pointer, _) = only_problem(&json!({ "pattern": 5 }));
    assert_eq!((code, pointer.as_str()), (SchemaCode::Invalid, "/pattern"));
}

#[test]
fn a_pattern_is_capped_at_128_bytes() {
    let ok = format!("^{}$", "a".repeat(limits::MAX_PATTERN_BYTES - 2));
    assert_eq!(ok.len(), limits::MAX_PATTERN_BYTES);
    compiled(&json!({ "pattern": ok }));
    let too_long = format!("^{}$", "a".repeat(limits::MAX_PATTERN_BYTES - 1));
    let (code, pointer, keyword) = only_problem(&json!({ "pattern": too_long }));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(pointer, "/pattern");
    assert_eq!(keyword.as_deref(), Some("pattern"));
}

#[test]
fn a_schema_holds_at_most_16_patterns() {
    let schema = |n: usize| {
        let props: serde_json::Map<String, Value> = (0..n)
            .map(|i| (format!("p{i:02}"), json!({ "pattern": format!("^a{i}$") })))
            .collect();
        json!({ "properties": props })
    };
    assert_eq!(
        compiled(&schema(limits::MAX_PATTERNS_PER_SCHEMA))
            .schema
            .stats()
            .patterns,
        limits::MAX_PATTERNS_PER_SCHEMA
    );
    let (code, _, keyword) = only_problem(&schema(limits::MAX_PATTERNS_PER_SCHEMA + 1));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(keyword.as_deref(), Some("patterns"));
}

#[test]
fn a_pattern_whose_program_is_too_big_is_a_limit_not_a_syntax_error() {
    // within 128 bytes, valid, and larger than 256 KiB once compiled: a repeat of a repeat, and
    // a Unicode property class repeated (about 3 MiB)
    for pattern in ["^(?:(?:a{100}){100}){100}$", "^[\\p{L}\\p{N}_-]{1,64}$"] {
        let (code, _, keyword) = only_problem(&json!({ "pattern": pattern }));
        assert_eq!(code, SchemaCode::LimitExceeded, "{pattern}");
        assert_eq!(keyword.as_deref(), Some("pattern_size"));
    }
    // the same shapes in ASCII are small
    compiled(&json!({ "pattern": "^[a-z]{1,100}$" }));
    compiled(&json!({ "pattern": "^[0-9A-Za-z_-]{1,64}$" }));
}

// The program size depends on the size of the engine's NFA states, which is a 64-bit layout.
#[cfg(target_pointer_width = "64")]
#[test]
fn the_program_size_limit_is_exactly_256_kib() {
    // With the locked engine (`regex` 1.13.2 on `regex-automata` 0.4.19), `^a{N}$` needs
    // 192 + 32 * N bytes of program: 8,186 repeats need exactly 256 KiB and compile, 8,187 need
    // 32 bytes more and are over the limit. If an engine upgrade moves the formula, measure it
    // again and move these two numbers.
    assert_eq!(
        limits::REGEX_SIZE_LIMIT,
        192 + 32 * 8_186,
        "the program size formula of regex-automata 0.4.19 no longer lands on the limit"
    );
    compiled(&json!({ "pattern": "^a{8186}$" }));
    let (code, _, keyword) = only_problem(&json!({ "pattern": "^a{8187}$" }));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(keyword.as_deref(), Some("pattern_size"));
    // a dot repeated 255 times is over the program size limit, as it was before the rewrite
    let (code, _, keyword) = only_problem(&json!({ "pattern": "^.{1,255}$" }));
    assert_eq!(
        (code, keyword.as_deref()),
        (SchemaCode::LimitExceeded, Some("pattern_size"))
    );
}

#[test]
fn the_usual_patterns_compile_within_the_limit_and_match_as_ecma_would() {
    // the e-mail shape that needed about 150 KiB with Unicode classes: it is a few hundred bytes now
    let email = json!({ "pattern": "^[\\w.+-]+@[\\w-]+\\.[\\w.-]+$" });
    valid(&email, &json!("ada.lovelace+news@example.co.id"));
    invalid(&email, &json!("ada@example"), Pattern, "");
    invalid(&email, &json!("@example.com"), Pattern, "");
    invalid(&email, &json!("adé@example.com"), Pattern, "");
    // the slug shape that needed about 1.6 MiB
    let slug = json!({ "pattern": "^[\\w-]{3,32}$" });
    valid(&slug, &json!("order-42_x"));
    invalid(&slug, &json!("ab"), Pattern, "");
    invalid(&slug, &json!("a".repeat(33)), Pattern, "");
    invalid(&slug, &json!("order 42"), Pattern, "");
    // a few more everyday ones
    let words = json!({ "pattern": "^\\w+(-\\w+)*$" });
    valid(&words, &json!("a-b-c"));
    invalid(&words, &json!("a--b"), Pattern, "");
    let phone = json!({ "pattern": "^(\\+\\d{1,3})?\\d{9,12}$" });
    valid(&phone, &json!("+6281234567890"));
    invalid(&phone, &json!("+62-812"), Pattern, "");
    let ip = json!({ "pattern": "^\\d{1,3}(\\.\\d{1,3}){3}$" });
    valid(&ip, &json!("10.0.0.255"));
    invalid(&ip, &json!("10.0.0"), Pattern, "");
    let bounded = json!({ "pattern": "^.{0,120}$" });
    valid(&bounded, &json!("anything at all"));
    invalid(&bounded, &json!("x".repeat(121)), Pattern, "");
    // `.` excludes the four line terminators, so a bounded single line cannot carry a CR
    let line = json!({ "pattern": "^.{1,100}$" });
    valid(&line, &json!("abc Set-Cookie: x"));
    invalid(&line, &json!("abc\rSet-Cookie: x"), Pattern, "");
    let unicode_class = json!({ "pattern": "^[^\\W\\d]\\w{2,40}$" });
    valid(&unicode_class, &json!("abc_1"));
    invalid(&unicode_class, &json!("1abc"), Pattern, "");
}

#[test]
fn d_w_and_b_are_ascii() {
    // `\d` and `\w` follow ECMA 262: an Arabic-Indic digit and an accented letter are not matched
    let digit = json!({ "pattern": "^\\d$" });
    valid(&digit, &json!("7"));
    invalid(&digit, &json!("\u{663}"), Pattern, "");
    invalid(&digit, &json!("x"), Pattern, "");
    let word = json!({ "pattern": "^\\w+$" });
    valid(&word, &json!("abc_09"));
    invalid(&word, &json!("caf\u{e9}"), Pattern, "");
    // the negations match what the positive forms do not
    valid(&json!({ "pattern": "^\\D$" }), &json!("\u{663}"));
    valid(&json!({ "pattern": "^\\W$" }), &json!("\u{e9}"));
    invalid(&json!({ "pattern": "^\\W$" }), &json!("a"), Pattern, "");
    // `\b` is an ASCII word boundary: the letter e-acute is not a word character
    let boundary = json!({ "pattern": "\\bfoo\\b" });
    valid(&boundary, &json!("a foo b"));
    invalid(&boundary, &json!("afoo"), Pattern, "");
    valid(&boundary, &json!("\u{e9}foo\u{e9}"));
    // inside a class
    valid(&json!({ "pattern": "^[\\d.]+$" }), &json!("3.14"));
    invalid(
        &json!({ "pattern": "^[\\d.]+$" }),
        &json!("3,14"),
        Pattern,
        "",
    );
    valid(&json!({ "pattern": "^[^\\d]+$" }), &json!("abc"));
    invalid(
        &json!({ "pattern": "^[^\\d]+$" }),
        &json!("a1"),
        Pattern,
        "",
    );
}

/// The ECMA 262 white space and line terminators, which is what `\s` matches.
const ECMA_WHITE_SPACE: [char; 25] = [
    '\t', '\n', '\u{b}', '\u{c}', '\r', ' ', '\u{a0}', '\u{1680}', '\u{2000}', '\u{2001}',
    '\u{2002}', '\u{2003}', '\u{2004}', '\u{2005}', '\u{2006}', '\u{2007}', '\u{2008}', '\u{2009}',
    '\u{200a}', '\u{2028}', '\u{2029}', '\u{202f}', '\u{205f}', '\u{3000}', '\u{feff}',
];

/// Characters some engine calls white space or a line terminator that ECMA 262 does not: next
/// line, the Mongolian vowel separator, zero width space, and the separators of other engines.
const NOT_ECMA_WHITE_SPACE: [char; 6] = ['\u{85}', '\u{180e}', '\u{200b}', '\u{1c}', 'a', 'é'];

#[test]
fn s_is_the_ecma_262_white_space_and_line_terminator_set() {
    for (pattern, inside) in [
        ("^\\s$", true),
        ("^\\S$", false),
        ("^[\\s]$", true),
        ("^[\\S]$", false),
        ("^[^\\s]$", false),
        ("^[^\\S]$", true),
        ("^[#\\s]$", true),
        ("^[#\\S]$", false),
        ("^[^#\\S]$", true),
        ("^[^#\\s]$", false),
    ] {
        let schema = json!({ "pattern": pattern });
        for c in ECMA_WHITE_SPACE {
            let text = json!(c.to_string());
            if inside {
                valid(&schema, &text);
            } else {
                invalid(&schema, &text, Pattern, "");
            }
        }
        for c in NOT_ECMA_WHITE_SPACE {
            let text = json!(c.to_string());
            if inside {
                invalid(&schema, &text, Pattern, "");
            } else {
                valid(&schema, &text);
            }
        }
    }
    // the hash is in the classes that name it and only there
    valid(&json!({ "pattern": "^[#\\s]$" }), &json!("#"));
    valid(&json!({ "pattern": "^[#\\S]$" }), &json!("#"));
    invalid(&json!({ "pattern": "^[^#\\S]$" }), &json!("#"), Pattern, "");
    // a `-` at the end of the class is a literal next to `\s` as next to anything
    let dash = json!({ "pattern": "^[z\\s-]+$" });
    valid(&dash, &json!(" -z"));
    invalid(&dash, &json!("m"), Pattern, "");
    // the common "no white space" pattern refuses a byte order mark
    invalid(
        &json!({ "pattern": "^\\S+$" }),
        &json!("ab\u{feff}"),
        Pattern,
        "",
    );
}

#[test]
fn dot_does_not_match_the_four_line_terminators() {
    let dot = json!({ "pattern": "^.$" });
    for terminator in ["\n", "\r", "\u{2028}", "\u{2029}"] {
        invalid(&dot, &json!(terminator), Pattern, "");
    }
    // anything else is one character, including a character outside the BMP
    for one in [
        "a",
        "\u{e9}",
        "\u{85}",
        "\u{feff}",
        "\u{1f432}",
        "\t",
        "\u{0}",
    ] {
        valid(&dot, &json!(one));
    }
    invalid(&dot, &json!("\u{e9}\u{e9}"), Pattern, "");
    // inside a class a dot is a literal dot
    valid(&json!({ "pattern": "^[.]$" }), &json!("."));
    invalid(&json!({ "pattern": "^[.]$" }), &json!("a"), Pattern, "");
    // the classes `[]` and `[^]` of ECMA 262: nothing, and any character at all
    let nothing = json!({ "pattern": "a[]" });
    invalid(&nothing, &json!("a"), Pattern, "");
    invalid(&nothing, &json!("a]"), Pattern, "");
    valid(&json!({ "pattern": "^a[]*$" }), &json!("a"));
    let any = json!({ "pattern": "^[^]$" });
    for one in ["\n", "\r", "\u{2028}", "a", "\u{1f432}"] {
        valid(&any, &json!(one));
    }
    invalid(&any, &json!("ab"), Pattern, "");
}

#[test]
fn the_escapes_only_ecma_262_has_are_supported() {
    // `[\b]` is a backspace
    let backspace = json!({ "pattern": "^[\\b]$" });
    valid(&backspace, &json!("\u{8}"));
    invalid(&backspace, &json!("b"), Pattern, "");
    valid(&json!({ "pattern": "^[\\b-\\n]+$" }), &json!("\u{8}\t\n"));
    // `\cX` is the control character X modulo 32, upper or lower case
    for pattern in ["^\\cC$", "^\\cc$", "^[\\cC]$", "^[\\ca-\\cc]$"] {
        let schema = json!({ "pattern": pattern });
        valid(&schema, &json!("\u{3}"));
        invalid(&schema, &json!("C"), Pattern, "");
    }
    valid(&json!({ "pattern": "^\\cJ\\cZ$" }), &json!("\n\u{1a}"));
    // `\0` not followed by a digit is NUL
    valid(&json!({ "pattern": "^\\0$" }), &json!("\u{0}"));
    valid(&json!({ "pattern": "^[\\0]a$" }), &json!("\u{0}a"));
    invalid(&json!({ "pattern": "^\\0$" }), &json!("0"), Pattern, "");
    // the character escapes
    for (pattern, text) in [
        ("^\\t\\n\\v\\f\\r$", "\t\n\u{b}\u{c}\r"),
        ("^\\x41\\x7a$", "Az"),
        ("^\\x414$", "A4"),
        ("^\\u0041\\u00e9$", "A\u{e9}"),
        ("^\\u00411$", "A1"),
        ("^\\u{1F432}$", "\u{1f432}"),
        ("^\\u{0000041}$", "A"),
        ("^\\uD83D\\uDC32$", "\u{1f432}"),
        ("^[\\uD83D\\uDC32-\\uD83D\\uDC33]$", "\u{1f433}"),
        (
            "^\\^\\$\\\\\\.\\*\\+\\?\\(\\)\\[\\]\\{\\}\\|\\/$",
            "^$\\.*+?()[]{}|/",
        ),
        ("^[\\^\\]\\-\\\\]+$", "^]-\\"),
    ] {
        valid(&json!({ "pattern": pattern }), &json!(text));
    }
    // named groups and the non-capturing group
    let date = json!({ "pattern": "^(?<year>\\d{4})-(?:0[1-9]|1[0-2])$" });
    valid(&date, &json!("2026-12"));
    invalid(&date, &json!("2026-13"), Pattern, "");
    // lazy quantifiers match the same strings as greedy ones in a search
    valid(&json!({ "pattern": "^a+?b{2,}?c??$" }), &json!("aabbb"));
}

#[test]
fn general_category_properties_are_supported_by_their_ecma_262_names() {
    let letters = json!({ "pattern": "^\\p{Letter}+$" });
    valid(&letters, &json!("caf\u{e9}\u{3b1}"));
    invalid(&letters, &json!("ab1"), Pattern, "");
    for name in [
        "L",
        "Letter",
        "Lu",
        "Uppercase_Letter",
        "LC",
        "Cased_Letter",
    ] {
        valid(
            &json!({ "pattern": format!("^\\p{{{name}}}$") }),
            &json!("\u{c9}"),
        );
    }
    // the aliases ECMA 262 lists
    valid(&json!({ "pattern": "^\\p{digit}$" }), &json!("\u{663}"));
    valid(&json!({ "pattern": "^\\p{punct}$" }), &json!("!"));
    valid(&json!({ "pattern": "^\\p{cntrl}$" }), &json!("\u{1}"));
    valid(
        &json!({ "pattern": "^\\p{Combining_Mark}$" }),
        &json!("\u{301}"),
    );
    // negated, and inside a class
    let not_letter = json!({ "pattern": "^\\P{L}$" });
    valid(&not_letter, &json!("1"));
    invalid(&not_letter, &json!("\u{e9}"), Pattern, "");
    // a repeat of a Unicode class costs program size, so a name pattern uses `+`, not `{1,40}`
    let name = json!({ "pattern": "^[\\p{L} '-]+$" });
    valid(&name, &json!("Zo\u{eb} O'Neil-Smith"));
    invalid(&name, &json!("R2-D2"), Pattern, "");
    valid(&json!({ "pattern": "^[^\\P{Nd}]$" }), &json!("\u{663}"));
}

/// Refused as an invalid pattern, alone at the root of the schema.
fn refused(pattern: &str) {
    let (code, pointer, keyword) = only_problem(&json!({ "pattern": pattern }));
    assert_eq!(code, SchemaCode::PatternInvalid, "{pattern}");
    assert_eq!(pointer, "/pattern", "{pattern}");
    assert_eq!(keyword.as_deref(), Some("pattern"), "{pattern}");
}

#[test]
fn constructs_ecma_262_does_not_have_or_reads_differently_are_refused() {
    for pattern in [
        // flags and groups other than `(?:` and `(?<name>`
        "(?i)^[a-z]+$",
        "(?i)^\\w+$",
        "(?s)^.*$",
        "(?m)^abc$",
        "(?x)a#[\n\\bfoo",
        "(?U)a+",
        "(?R)a",
        "(?u)a",
        "(?-u:^\\d+$)",
        "(?i:a)",
        "(?ims-ims:a)",
        "(?P<n>a)",
        "(?<1a>x)",
        "(?<a-b>x)",
        "(?<$a>x)",
        "(?<a>x)(?<a>y)",
        "(?",
        "(?<a",
        // class set operators, nested and POSIX classes
        "^[^<&&>]*$",
        "^[a--b]$",
        "^[+--]$",
        "^[^a~~b]$",
        "^[a[b]c]$",
        "^[[:alpha:]]$",
        "^[a[]$",
        // a `]` first in a class closes `[]` or `[^]`, so what follows is a stray `]`
        "^[]a]+$",
        "^[^]a]+$",
        "a]",
        "a}",
        // escapes ECMA 262 does not have, or reads as something else
        "^\\<abc\\>$",
        "^\\A$",
        "^a\\z",
        "^\\a$",
        "^\\e$",
        "^\\K$",
        "\\Qa\\E",
        "^\\#$",
        "^a\\-$",
        "^\\@$",
        "^\\ $",
        "^\\:$",
        "^\\\u{e9}$",
        "^[\\B]$",
        "^[\\:]$",
        "\\x{41}",
        "\\x4",
        "\\x4g",
        "\\u004",
        "\\u{}",
        "\\u{110000}",
        "\\u{FFFFFFFFFF}",
        "\\uD800",
        "\\uDC32",
        "\\uD83Da",
        "\\uD83D\\uE000",
        "\\c",
        "\\c1",
        "[\\c_]",
        "\\01",
        "\\1",
        "(a)\\1",
        "\\k<a>",
        // Unicode properties beyond the General_Category values, or written another way
        "\\pL",
        "\\p{ L }",
        "\\p{letter}",
        "\\p{l}",
        "\\p{Greek}",
        "\\p{Script=Greek}",
        "\\p{gc=L}",
        "\\p{Alphabetic}",
        "\\p{Any}",
        "\\p{Cs}",
        "\\p{L",
        "\\p",
        "[a-\\p{L}]",
        "[\\p{L}-z]",
        // a class escape at either end of a range: an error with the `u` flag, and without it
        // the rest of the pattern reads differently (UTF-16 code units, `\p` is a `p`)
        "^[\\w-.]+$",
        "^[\\s-z]$",
        "^[a-\\d]$",
        "^[.-\\d]+$",
        "^[\\d-a-c]+$",
        "^[\\W-\\D]$",
        "^[\\b-\\w]$",
        // quantifiers on nothing, on an assertion or on a quantifier
        "{1}",
        "a{",
        "a{1",
        "a{,5}",
        "a{ 2 }",
        "a{2}{3}",
        "a**",
        "a+*",
        "a*??",
        "^*a",
        "a$+",
        "\\b*a",
        "a|*b",
        "(*a)",
    ] {
        refused(pattern);
    }
}

fn notes_of(schema: &Value) -> Vec<(NoteCode, String)> {
    compiled(schema)
        .notes
        .iter()
        .map(|n| (n.code, n.pointer.clone()))
        .collect()
}

#[test]
fn an_escaped_backslash_is_not_a_class_and_an_escaped_bracket_is_kept() {
    // `\\d` is a backslash followed by the letter d
    let schema = json!({ "pattern": "^\\\\d$" });
    valid(&schema, &json!("\\d"));
    invalid(&schema, &json!("5"), Pattern, "");
    // an escaped bracket does not end the class
    let escaped = json!({ "pattern": "^[\\]\\d]+$" });
    valid(&escaped, &json!("]5"));
    invalid(&escaped, &json!("x"), Pattern, "");
    // a `-` first or last in a class is a literal, also next to a class escape
    let dash = json!({ "pattern": "^[\\w.-]+$" });
    valid(&dash, &json!("a-b.c"));
    invalid(&dash, &json!("a/b"), Pattern, "");
    let first = json!({ "pattern": "^[-\\d]+$" });
    valid(&first, &json!("-5"));
    invalid(&first, &json!("a"), Pattern, "");
    // a `-` after a range is a literal
    let ranges = json!({ "pattern": "^[a-c-e-g]+$" });
    valid(&ranges, &json!("b-f"));
    invalid(&ranges, &json!("d"), Pattern, "");
    // a colon in a class is a colon, never a POSIX class
    let colon = json!({ "pattern": "^[:alpha:]$" });
    valid(&colon, &json!(":"));
    valid(&colon, &json!("a"));
    invalid(&colon, &json!("b"), Pattern, "");
    // `&` and `~` alone in a class are literals
    let single = json!({ "pattern": "^[a&~]+$" });
    valid(&single, &json!("a&~"));
    invalid(&single, &json!("b"), Pattern, "");
}

/// One kind of bracket class, a character it matches, and whether that character is an ASCII
/// word character.
const CLASSES: [(&str, &str, bool); 12] = [
    ("[^^]", "-", false),
    ("[\\]]", "]", false),
    ("[a-]", "-", false),
    ("[-a]", "-", false),
    ("[\\b]", "\u{8}", false),
    ("[!-/]", "-", false),
    ("[a-c]", "b", true),
    ("[^a]", "-", false),
    ("[\\d]", "5", true),
    ("[^]", "-", false),
    ("[\\^]", "^", false),
    ("[\\[]", "[", false),
];

#[test]
fn the_escapes_after_any_kind_of_class_keep_their_meaning() {
    for (class, member, word) in CLASSES {
        let after = |escape: &str| json!({ "pattern": format!("^{class}{escape}$") });
        let with = |tail: &str| json!(format!("{member}{tail}"));
        // `\b` and `\B` are ASCII: the e-acute is not a word character, so between a word
        // character and an e-acute there is a boundary, and between two non-word characters
        // there is none
        let (b_valid, b_invalid) = if word { ("\\b", "\\B") } else { ("\\B", "\\b") };
        let boundary = |escape: &str| json!({ "pattern": format!("^{class}{escape}\u{e9}$") });
        valid(&boundary(b_valid), &with("\u{e9}"));
        invalid(&boundary(b_invalid), &with("\u{e9}"), Pattern, "");
        // `.` is any character but a line terminator
        valid(&after("."), &with("\u{e9}"));
        invalid(&after("."), &with("\r"), Pattern, "");
        // `\d` and `\w` are ASCII
        valid(&after("\\d"), &with("7"));
        invalid(&after("\\d"), &with("\u{663}"), Pattern, "");
        valid(&after("\\w"), &with("a"));
        invalid(&after("\\w"), &with("\u{e9}"), Pattern, "");
        // `\s` is the ECMA 262 set
        valid(&after("\\s"), &with("\u{feff}"));
        invalid(&after("\\s"), &with("\u{85}"), Pattern, "");
        // the class itself matches its member, once
        valid(&json!({ "pattern": format!("^{class}$") }), &with(""));
        assert!(
            notes_of(&after(".")).is_empty(),
            "{class}: a dot adds no note"
        );
    }
}

#[test]
fn unicode_property_classes_are_reported_once_per_pattern() {
    // only a pattern that uses `\p{..}` or `\P{..}` is reported: its meaning comes from the
    // engine's Unicode tables, whose version may differ from the one the backend uses
    let schema = json!({ "properties": {
        "a": { "pattern": "^.{1,5}$" },
        "b": { "pattern": "^\\p{L}+\\p{N}*$" },
        "c": { "pattern": "^[a-z]+$" },
        "d": { "pattern": "^\\\\p$" },
        "e": { "pattern": "^\\d+\\w\\b\\s\\S$" },
        "f": { "pattern": "^[.]+\\.$" },
        "h": { "pattern": "^\\P{L}$" },
        "i": { "pattern": "^[^\\p{Lu}]$" },
        "j": { "pattern": "^[\\\\p]$" }
    } });
    let pointers: Vec<String> = ["b", "h", "i"]
        .iter()
        .map(|p| format!("/properties/{p}/pattern"))
        .collect();
    assert_eq!(
        notes_of(&schema),
        pointers
            .into_iter()
            .map(|p| (NoteCode::PatternUnicodeClass, p))
            .collect::<Vec<_>>()
    );
}

#[test]
fn the_memory_the_configured_limits_bound_is_estimated() {
    // 128 patterns, 4 threads: 128 * (2 * 256 KiB + 4 * 2 * 256 KiB) = 320 MiB (an estimate of
    // the programs plus the lazy DFA caches, the parts the two limits bound; not a measurement)
    assert_eq!(limits::regex_memory_estimate(128, 4), 320 * 1024 * 1024);
    assert_eq!(limits::regex_memory_estimate(0, 4), 0);
    assert!(limits::regex_memory_estimate(128, 1) > limits::regex_memory_estimate(64, 1));
}

#[test]
fn a_small_dfa_cache_costs_time_not_correctness() {
    // a pattern that needs many DFA states over a long string: the cache is bounded, so the
    // engine may rebuild states, and the answer and the time stay sane
    let schema = json!({ "pattern": "^(?:[a-c]|[b-d]|[c-e])*[a-e]{20}[x-z]$" });
    let text = format!("{}z", "abcde".repeat(1_600));
    let started = Instant::now();
    let validation = check_with(&schema, &json!(text), &ValidateLimits::default());
    assert_eq!(validation.verdict, Verdict::Valid);
    // the same text with a last character the pattern does not allow is a violation
    let wrong = format!("{}w", "abcde".repeat(1_600));
    let validation = check_with(&schema, &json!(wrong), &ValidateLimits::default());
    assert!(
        matches!(validation.verdict, Verdict::Violation(_)),
        "{:?}",
        validation.verdict
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn hostile_patterns_run_in_linear_time() {
    // the classic exponential patterns against the longest string a pattern may see
    let long_a = format!("{}b", "a".repeat(limits::MAX_PATTERN_INPUT_BYTES - 1));
    for pattern in [
        "(a+)+$",
        "(a*)*$",
        "((a|aa)+)+$",
        "(a|a)*$",
        "^(a+)+c$",
        "(x+x+)+y",
    ] {
        let schema = json!({ "pattern": pattern });
        let started = Instant::now();
        let validation = check_with(&schema, &json!(long_a), &ValidateLimits::default());
        let elapsed = started.elapsed();
        assert!(
            !matches!(validation.verdict, Verdict::Budget(_)),
            "{pattern}"
        );
        assert!(elapsed < Duration::from_secs(2), "{pattern}: {elapsed:?}");
    }
}

#[test]
fn many_patterns_and_long_strings_stop_on_the_step_budget() {
    // 16 patterns, each run on 8,192 bytes: 16 * 129 steps per element
    let props: serde_json::Map<String, Value> = (0..16)
        .map(|i| (format!("p{i:02}"), json!({ "pattern": "a" })))
        .collect();
    let schema = json!({ "items": { "properties": props } });
    let element: serde_json::Map<String, Value> = (0..16)
        .map(|i| (format!("p{i:02}"), json!("a".repeat(8_192))))
        .collect();
    let value = Value::Array(vec![Value::Object(element); 200]);
    let started = Instant::now();
    let validation = check_with(&schema, &value, &ValidateLimits::default());
    assert!(matches!(validation.verdict, Verdict::Budget(_)));
    assert!(validation.steps <= limits::DEFAULT_MAX_STEPS);
    assert!(
        started.elapsed() < Duration::from_secs(5),
        "{:?}",
        started.elapsed()
    );
}

#[test]
fn the_compiled_pattern_count_is_reported_for_the_configuration_total() {
    let schema = json!({ "$defs": { "x": { "pattern": "^a" } },
                         "properties": { "a": { "$ref": "#/$defs/x" }, "b": { "$ref": "#/$defs/x" },
                                         "c": { "pattern": "z$" } } });
    // two patterns in the source, however often the def is used
    assert_eq!(compiled(&schema).schema.stats().patterns, 2);
}
