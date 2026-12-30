# gateway-schema

A pure, bounded checker and validator for the "ZAAF request schema subset v1" (ADR-023, `docs/design/specs/2026-12-28-openapi-e5-design.md` section 5).

Status: E5a. The crate exists and is tested, and nothing calls it yet. There is no configuration field, no runtime path and no CLI command that uses it, so no configuration can be protected by it today (E5b1 adds the configuration fields and check rules, E5b2 the enforcement, E5c the importer).

It has no I/O, no global state and no unsafe code, and depends on `serde_json` and `regex` only. The reference JSON Schema library that the tests are compared with (`jsonschema`) is not a dependency of this crate or of the gateway workspace: it lives in `tools/schema-oracle`, a crate with its own workspace and `Cargo.lock` that nothing else depends on.

## What it does

- `compile(&Value) -> Result<Compiled, Rejected>` checks one schema against the subset and its caps. It returns an immutable, stateless `CompiledSchema` (`Send + Sync`, safe to share between requests) with `Stats` (sizes, and the count of ignored annotations) and notes about what is reported but not enforced (`format`, `discriminator`, `readOnly`, `writeOnly`, `\p{..}` classes), or the problems that make it unusable: `SCHEMA_INVALID`, `SCHEMA_UNSUPPORTED_KEYWORD`, `SCHEMA_REF_UNRESOLVED`, `SCHEMA_REF_EXTERNAL`, `SCHEMA_REF_CYCLE`, `SCHEMA_LIMIT_EXCEEDED`, `SCHEMA_PATTERN_INVALID`, each with a pointer into the schema. A problem never contains a value from the document. Its pointer is built from the schema's own keys, so it can hold any character of a key; it is cut to 256 bytes on a segment boundary, so a deep problem points at an ancestor. A consumer that prints one escapes or sanitizes it segment by segment first (`sanitize_text`).
- `check_totals(stats)` sums the `Stats` of every schema of a configuration against the per-configuration caps (200 schemas, 1 MiB, 128 patterns) and names the first cap that is exceeded; the configuration compiler (E5b1) calls it.
- `CompiledSchema::validate(&Value, &ValidateLimits) -> Validation` checks one parsed JSON value. It stops at the first violation and reports a keyword from the closed `Keyword` list plus an RFC 6901 pointer built only from property names the schema declares and array indexes (cut between segments at 256 bytes). A failed `allOf`, `anyOf` or `oneOf` is reported at the combinator, `required` at the object, a violation below an undeclared property at its parent as `additionalProperties`, a boolean `false` schema as `false`. A step budget and a deadline end a run as `Verdict::Budget(..)`, which is never a pass. `Verdict::Internal` means the validator's own data was inconsistent; the caller answers with an internal error and never lets the value through. `Budget::Depth` fires only when `max_depth` is lower than the schema's own depth (the validator never walks deeper than the schema, at most 16 levels), so with the default of 32 it cannot happen: the depth defence for a request body is the byte pre-scan that E5b2 and E5c run before any `Value` exists.

## The subset

`type`, `enum`, `const`, `required`, `properties`, `additionalProperties`, `items` (one schema), `minItems`, `maxItems`, `minProperties`, `maxProperties`, `minLength`, `maxLength`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `pattern`, `allOf`, `anyOf`, `oneOf`, boolean schemas, and local `$defs`/`$ref` (`#/$defs/<name>`, no cycles; the fragment is read with the RFC 6901 `~1` and `~0` escapes only and is not percent-decoded, so the importer writes it already decoded). The schema root must be an object: `true` and `false` are accepted below it only. Any other assertion keyword is `SCHEMA_UNSUPPORTED_KEYWORD`; assertions are never dropped silently. `enum` may repeat a value.

## `pattern`

`pattern` is an unanchored search that follows ECMA 262 with the `u` flag, run by the Rust `regex` engine (linear time). The compiler reads the whole pattern, accepts only the ECMA-compatible subset below, and rewrites it into text the engine reads the same way. Anything else is `SCHEMA_PATTERN_INVALID`, and the problem never repeats the pattern text.

- `.` excludes `\n`, `\r`, U+2028 and U+2029. `\d`, `\w` and `\b` have the ASCII meaning (`[0-9]`, `[0-9A-Za-z_]`, an ASCII word boundary). `\s` and `\S` are exactly the ECMA 262 white space and line terminator set (including U+FEFF, excluding U+0085).
- Accepted: literals, `^`, `$`, `|`, groups `(..)`, `(?:..)` and `(?<name>..)` with an ASCII name, the quantifiers `* + ? {n} {n,} {n,m}` (each with an optional lazy `?`), classes with ranges and `^`, `[]` and `[^]`, the escapes `\d \D \w \W \s \S \b \B \f \n \r \t \v \cX \0 \xHH \uHHHH \u{..}` (also a surrogate pair of two `\uHHHH`), `[\b]` as backspace, identity escapes of the syntax characters and `/`, and `\p{..}`/`\P{..}` with an ECMA 262 General_Category name only.
- Refused: inline flags and every `(?` other than `(?:` and a named group, look-around, back-references, `&&`, `--` and `~~` and nested or POSIX classes inside a class, a class escape as an end of a range (`[\w-.]`), `\p` with a script or binary property name, non-ASCII group names, identity escapes that `u` mode does not allow, a quantifier with nothing to repeat, and every escape that only the Rust `regex` crate has (`\A`, `\z`, `\<`, `\Q..\E` and so on).
- `\p{..}` and `\P{..}` take their meaning from the engine's Unicode tables, which may differ from the backend's: they add a `PATTERN_UNICODE_CLASS` note. No other construct adds it.
- A pattern longer than 128 bytes, a 17th pattern in a schema, or one whose compiled program is over 256 KiB is `SCHEMA_LIMIT_EXCEEDED`. Sizes measured with the locked engine: the usual e-mail pattern needs under 1 KiB and `^[\w-]{3,32}$` under 5 KiB; `^.{1,100}$` fits (138,184 bytes estimated) while `^.{1,255}$` (352,212 bytes) is refused as too large; `^.{1,N}$` fits up to N = 186. `maxLength` is the cheap way to bound a length.
- A refused pattern is never silent: in a configuration it is a check error, and the importer will report the operation as imported without validation. The backend stays the authority.

## Limits

All numbers are in `src/limits.rs` and repeated in `tests/constants.rs`: schema 32 KiB, 100 `$ref`, reference chain 16, 1,000 nodes after expansion, depth 16, `enum` 64, branches 16, `properties` 256, `required` 128, `pattern` 128 bytes each and 16 per schema, regex program `size_limit` 256 KiB, lazy DFA cache `dfa_size_limit` 256 KiB, strings up to 8,192 bytes searched. The per-configuration totals (1 MiB of schemas, 200 schemas, 128 patterns) are checked by `check_totals`. `limits::regex_memory_estimate(patterns, threads)` is an estimate of the regex memory that the two configured limits bound (compiled programs plus one lazy DFA cache pair per matching thread): 320 MiB for 128 patterns and 4 threads. It comes from the engine's documented limits, not from a measurement, and it is not a bound on total memory: it leaves out parts the two limits do not cover (the one-pass DFA, the backtracker's visited set, the PikeVM cache and literal prefilters). Real patterns are far smaller. Defaults of `ValidateLimits`: depth 32, 100,000 steps, 50 ms. These are safety caps, not performance claims: nothing here has been measured. The cost of collecting and sorting the undeclared keys of an object is not charged to the step budget; it is bounded by the 64 KiB body cap and the deadline.

## What it does not do

It does not parse bytes, scan for duplicate keys, look at a content type or a socket, rewrite OpenAPI, or hold any state between calls. It is not a security boundary: it reduces malformed traffic, and the backend stays the authority.

## Tests

```bash
cargo test -p gateway-schema --locked
bash scripts/check-schema-limits.sh   # mutation check of the limits and the main rules (110 mutations; not the lazy DFA cache limit, which no test can observe); run by hand, a long run, not part of CI
cargo test --manifest-path tools/schema-oracle/Cargo.toml --locked   # the reference library, run in CI as "Schema oracle"
```

`tests/corpus/cases/*.json` is our conformance corpus (48 groups, 155 cases); `tests/corpus/suite/` holds unmodified files of the public JSON Schema Test Suite, including its optional ECMA 262 regex files (MIT, pinned commit in its README; 135 groups and 455 cases run); `tools/schema-oracle/tests/differential.rs` runs both and 3,000 generated schemas through the reference library and fails on any disagreement.
