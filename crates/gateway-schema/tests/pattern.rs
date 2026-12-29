//! `pattern`: compiled with the linear-time `regex` engine under hard limits. Look-around and
//! back-references are refused, the Unicode classes are reported, and a hostile pattern or a
//! hostile string cannot cost more than the budget.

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

#[test]
fn the_program_size_limit_is_exactly_256_kib() {
    // With the pinned engine version, `^a{N}$` needs 192 + 32 * N bytes of program: 8,186 repeats
    // need exactly 256 KiB and compile, 8,187 need 32 bytes more and are over the limit. The
    // numbers belong to the locked `regex` version; if an upgrade moves them, move these two.
    assert_eq!(limits::REGEX_SIZE_LIMIT, 192 + 32 * 8_186);
    compiled(&json!({ "pattern": "^a{8186}$" }));
    let (code, _, keyword) = only_problem(&json!({ "pattern": "^a{8187}$" }));
    assert_eq!(code, SchemaCode::LimitExceeded);
    assert_eq!(keyword.as_deref(), Some("pattern_size"));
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
    let unicode_class = json!({ "pattern": "^[^\\W\\d]\\w{2,40}$" });
    valid(&unicode_class, &json!("abc_1"));
    invalid(&unicode_class, &json!("1abc"), Pattern, "");
}

#[test]
fn d_w_and_b_are_ascii_and_s_is_unicode() {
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
    // `\s` stays Unicode-aware: a no-break space is white space
    valid(&json!({ "pattern": "^a\\sb$" }), &json!("a\u{a0}b"));
}

#[test]
fn an_escaped_backslash_is_not_a_class_and_a_literal_bracket_is_kept() {
    // `\\d` is a backslash followed by the letter d
    let schema = json!({ "pattern": "^\\\\d$" });
    valid(&schema, &json!("\\d"));
    invalid(&schema, &json!("5"), Pattern, "");
    // a closing bracket first in a class is a literal
    let bracket = json!({ "pattern": "^[]a]+$" });
    valid(&bracket, &json!("]a]"));
    // an escaped bracket does not end the class
    let escaped = json!({ "pattern": "^[\\]\\d]+$" });
    valid(&escaped, &json!("]5"));
    invalid(&escaped, &json!("x"), Pattern, "");
    // a `-` after a class escape is a literal, as in ECMA 262
    let dash = json!({ "pattern": "^[\\w-.]+$" });
    valid(&dash, &json!("a-b.c"));
    invalid(&dash, &json!("a/b"), Pattern, "");
    // an explicit ASCII flag group is left alone
    let explicit = json!({ "pattern": "(?-u:^\\d+$)" });
    valid(&explicit, &json!("123"));
    invalid(&explicit, &json!("\u{663}"), Pattern, "");
}

fn notes_of(schema: &Value) -> Vec<(NoteCode, String)> {
    compiled(schema)
        .notes
        .iter()
        .map(|n| (n.code, n.pointer.clone()))
        .collect()
}

#[test]
fn unicode_wide_classes_are_reported_once_per_pattern() {
    // only a class that is still Unicode-wide is reported: `.` and `\p{..}`
    let schema = json!({ "properties": {
        "a": { "pattern": "^.{1,5}$" },
        "b": { "pattern": "^\\p{L}+.*$" },
        "c": { "pattern": "^[a-z]+$" },
        "d": { "pattern": "^\\\\p$" },
        "e": { "pattern": "^\\d+\\w\\b$" },
        "f": { "pattern": "^[.]+\\.$" },
        "h": { "pattern": "^\\P{L}$" },
        "i": { "pattern": "(?-u:^\\d+\\w$)" }
    } });
    assert_eq!(
        notes_of(&schema),
        vec![
            (
                NoteCode::PatternUnicodeClass,
                "/properties/a/pattern".to_string()
            ),
            (
                NoteCode::PatternUnicodeClass,
                "/properties/b/pattern".to_string()
            ),
            (
                NoteCode::PatternUnicodeClass,
                "/properties/h/pattern".to_string()
            ),
        ]
    );
}

#[test]
fn the_memory_one_pattern_can_hold_is_bounded_and_estimated() {
    // 128 patterns, 4 threads: 128 * (2 * 256 KiB + 4 * 2 * 256 KiB) = 320 MiB (an upper
    // estimate of the programs plus the lazy DFA caches, not a measurement)
    assert_eq!(limits::regex_memory_bound(128, 4), 320 * 1024 * 1024);
    assert_eq!(limits::regex_memory_bound(0, 4), 0);
    assert!(limits::regex_memory_bound(128, 1) > limits::regex_memory_bound(64, 1));
}

#[test]
fn a_small_dfa_cache_costs_time_not_correctness() {
    // a pattern that needs many DFA states over a long string: the cache is bounded, so the
    // engine may rebuild states, and the answer and the time stay sane
    let schema = json!({ "pattern": "^(?:[a-c]|[b-d]|[c-e])*[a-e]{20}[x-z]$" });
    let text = format!("{}z", "abcde".repeat(1_600));
    let started = Instant::now();
    let validation = check_with(&schema, &json!(text), &ValidateLimits::default());
    assert!(matches!(
        validation.verdict,
        Verdict::Valid | Verdict::Violation(_)
    ));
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
