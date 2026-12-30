#!/usr/bin/env bash
# Mutation check for crates/gateway-schema: proves that every limit is enforced by a test.
#
# For each limit constant in src/limits.rs that the code compares against, the script makes two
# changes to the code that uses it, one at a time, and runs the crate's tests, which must fail
# each time:
#
#   * the limit is replaced by a huge value, so it is never reached;
#   * the limit is replaced by one less, so a value exactly at the limit is refused.
#
# It then applies a list of small edits to the comparison and budget code (an off by one, a
# removed check, a swallowed stop) with the same expectation. Anything that survives is a limit
# or a rule that no test pins down: the script prints it and exits 1.
#
# Only the code above `#[cfg(test)]` of each file is changed, so a unit test is never mutated
# into failing by its own expectation. The sources are changed in place and restored from a copy
# on exit, also on failure and on Ctrl-C; no git command is used. A test run that fails to
# compile is reported as BROKEN, not as killed. A limit that the code no longer uses is a failure
# too: the script lists the limits by name, so a skipped one means a limit stopped being enforced
# through `limits::`, or the list is out of date.
#
# It builds the crate once per mutation, so it takes minutes; it is run by hand after a change to
# the crate and is not part of CI. It builds into a folder of its own, `target/schema-limits`, so
# that the mutated crate never lands in the build folder of the other work and never waits for
# its lock; set CARGO_TARGET_DIR to use another folder.
set -euo pipefail
cd "$(dirname "$0")/.."
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target/schema-limits}"

crate=crates/gateway-schema
backup="$(mktemp -d)"
cp -R "$crate/src" "$backup/src"

reset_sources() {
  rm -rf "$crate/src"
  cp -R "$backup/src" "$crate/src"
}
restore() {
  reset_sources
  rm -rf "$backup"
}
trap restore EXIT
trap 'exit 130' INT TERM

survived=()
killed=0
broken=0
skipped=0

# Fails when the unmutated crate does not pass: every mutation would look killed.
if ! cargo test -q -p gateway-schema --locked >/dev/null 2>&1; then
  echo "the unmutated crate does not pass its own tests" >&2
  exit 1
fi

expect_killed() {
  local label="$1"
  if ! cargo test -q -p gateway-schema --locked --no-run >/dev/null 2>&1; then
    echo "BROKEN   $label (the mutated crate does not compile)"
    broken=$((broken + 1))
    return
  fi
  if cargo test -q -p gateway-schema --locked >/dev/null 2>&1; then
    echo "SURVIVED $label"
    survived+=("$label")
  else
    echo "killed   $label"
    killed=$((killed + 1))
  fi
}

# True when the sources differ from the copy.
changed() {
  ! diff -rq "$backup/src" "$crate/src" >/dev/null
}

# Replaces every use of limits::$1 outside limits.rs and outside unit tests, and not in a
# comment or a constant item, by the text $2. Prints nothing; `changed` tells if anything moved.
rewrite_limit() {
  local name="$1" with="$2" file
  for file in "$crate"/src/*.rs; do
    if [ "$(basename "$file")" = limits.rs ]; then
      continue
    fi
    NAME="$name" WITH="$with" perl -pi -e '
      $test = 1 if /^#\[cfg\(test\)\]/;
      next if $test || m{^\s*//} || /^(pub )?const /;
      s/\blimits::\Q$ENV{NAME}\E\b/$ENV{WITH}/g;' "$file"
  done
}

# 1. Limits.
limits=(
  MAX_SCHEMA_BYTES MAX_ALL_SCHEMAS_BYTES MAX_SCHEMAS MAX_REFS MAX_REF_CHAIN MAX_EXPANDED_NODES
  MAX_SCHEMA_DEPTH MAX_ENUM_VALUES MAX_BRANCHES MAX_PROPERTIES MAX_REQUIRED MAX_SOURCE_JSON_DEPTH
  MAX_PROBLEMS MAX_POINTER_BYTES MAX_TEXT_BYTES MAX_PATTERN_BYTES MAX_PATTERNS_PER_SCHEMA
  MAX_PATTERNS_PER_CONFIG REGEX_SIZE_LIMIT MAX_PATTERN_INPUT_BYTES
)
# Not mutated here: REGEX_DFA_SIZE_LIMIT only caps the memory of the lazy search cache, so no
# test can observe it; tests/constants.rs pins its value. The defaults of ValidateLimits are
# pinned by validate_budget.rs. A limit that no code uses is counted as a failure.
for name in "${limits[@]}"; do
  reset_sources
  rewrite_limit "$name" '(usize::MAX / 2)'
  if ! changed; then
    echo "SKIPPED  limit $name (not used by the code)"
    skipped=$((skipped + 1))
    continue
  fi
  expect_killed "limit $name never reached"
  reset_sources
  rewrite_limit "$name" "(limits::$name - 1)"
  expect_killed "limit $name one too small"
done

# 2. Rules: file~~text to find~~text to put in its place. The text must occur exactly once, and
# \n in it stands for a newline of the source.
mutations=(
  "validate.rs~~if cost > self.max_steps - self.steps {~~if false {"
  "validate.rs~~if level > self.max_depth {~~if false {"
  "validate.rs~~let level = enclosing + usize::from(matches!(instance, Value::Array(_) | Value::Object(_)));~~let level = enclosing;"
  "validate.rs~~if self.since_clock >= CLOCK_INTERVAL {~~if self.since_clock >= u64::MAX {"
  "validate.rs~~if (self.elapsed)() >= self.timeout {~~if (self.elapsed)() > self.timeout {"
  "validate.rs~~if self.level >= MAX_EVAL_DEPTH {~~if self.level > MAX_EVAL_DEPTH {"
  "validate.rs~~node.minimum.is_some_and(|min| value < min)~~node.minimum.is_some_and(|min| value <= min)"
  "validate.rs~~node.maximum.is_some_and(|max| value > max)~~node.maximum.is_some_and(|max| value >= max)"
  "validate.rs~~node.exclusive_minimum.is_some_and(|min| value <= min)~~node.exclusive_minimum.is_some_and(|min| value < min)"
  "validate.rs~~node.exclusive_maximum.is_some_and(|max| value >= max)~~node.exclusive_maximum.is_some_and(|max| value > max)"
  "validate.rs~~node.min_length.is_some_and(|min| length < min)~~node.min_length.is_some_and(|min| length <= min)"
  "validate.rs~~node.max_length.is_some_and(|max| length > max)~~node.max_length.is_some_and(|max| length >= max)"
  "validate.rs~~node.min_items.is_some_and(|min| (length as u64) < min)~~node.min_items.is_some_and(|min| (length as u64) <= min)"
  "validate.rs~~node.max_items.is_some_and(|max| (length as u64) > max)~~node.max_items.is_some_and(|max| (length as u64) >= max)"
  "validate.rs~~node.min_properties.is_some_and(|min| (length as u64) < min)~~node.min_properties.is_some_and(|min| (length as u64) <= min)"
  "validate.rs~~node.max_properties.is_some_and(|max| (length as u64) > max)~~node.max_properties.is_some_and(|max| (length as u64) >= max)"
  "validate.rs~~if matches != 1 {~~if matches == 0 {"
  "validate.rs~~.any(|name| !map.contains_key(name.as_ref()))~~.all(|name| !map.contains_key(name.as_ref()))"
  "validate.rs~~for &branch in &node.all_of {\n            self.charge(1)?;~~for &branch in &node.all_of {"
  "validate.rs~~for &branch in &node.any_of {\n                self.charge(1)?;~~for &branch in &node.any_of {"
  "validate.rs~~for &branch in &node.one_of {\n                self.charge(1)?;~~for &branch in &node.one_of {"
  "validate.rs~~return Err(self.fail(Keyword::AllOf));\n                }\n                Err(halt) => return Err(halt),~~return Err(self.fail(Keyword::AllOf));\n                }\n                Err(_) => {}"
  "validate.rs~~Err(Stop::Violation(_)) => self.path.truncate(mark),\n                    Err(halt) => return Err(halt),~~Err(Stop::Violation(_)) => self.path.truncate(mark),\n                    Err(_) => {}"
  "validate.rs~~Err(Stop::Violation(_)) => {}\n                    Err(halt) => return Err(halt),~~Err(Stop::Violation(_)) => {}\n                    Err(_) => {}"
  "validate.rs~~return Err(self.fail(Keyword::AdditionalProperties));\n                }\n                Err(halt) => return Err(halt),~~return Err(self.fail(Keyword::AdditionalProperties));\n                }\n                Err(_) => {}"
  "compile.rs~~if !text.starts_with('#') {~~if false {"
  "compile.rs~~if self.refs == limits::MAX_REFS + 1 {~~if false {"
  "compile.rs~~.filter(|name| !name.is_empty() && !name.contains('/'));~~.filter(|name| !name.is_empty());"
  "compile.rs~~1 => closing.push(*id),~~1 => {}"
  "compile.rs~~if map.contains_key(\"\$ref\") {~~if false {"
  "compile.rs~~if self.seen == before {~~if false {"
  "compile.rs~~if self.len > self.max {~~if self.len >= self.max {"
  "compile.rs~~(Some(a), Some(b)) if a > b)~~(Some(a), Some(b)) if a >= b)"
  "compile.rs~~if l > u || (l == u~~if l >= u || (l == u"
  "compile.rs~~if l > u || (l == u && (*lower_exclusive || *upper_exclusive))~~if l > u || (l == u && false)"
  "compile.rs~~total.nodes = total.nodes.saturating_add(inner.nodes);~~total.nodes = total.nodes.max(inner.nodes);"
  "compile.rs~~chain: inner.chain.saturating_add(1),~~chain: inner.chain,"
  "compile.rs~~if too_deep || too_long {~~if false {"
  "validate.rs~~self.charge(1 + text.len() as u64 / 64)?;~~self.charge(1)?;"
  "validate.rs~~if !pattern.is_match(text) {~~if pattern.is_match(text) {"
  "compile.rs~~Err(regex::Error::CompiledTooBig(_)) => {~~Err(regex::Error::CompiledTooBig(_)) if false => {"
  "pattern.rs~~'d' => set(\"[0-9]\"),~~'d' => set(\"[0-8]\"),"
  "pattern.rs~~'w' => set(\"[0-9A-Za-z_]\"),~~'w' => set(\"[0-9A-Za-z]\"),"
  "pattern.rs~~'b' => Ok(Escape::Assertion(\"(?-u:~~'b' => Ok(Escape::Assertion(\"(?u:"
  "pattern.rs~~'B' if !inside => Ok(Escape::Assertion(\"(?-u:~~'B' if !inside => Ok(Escape::Assertion(\"(?u:"
  "pattern.rs~~'b' if inside =>~~'b' if false =>"
  "pattern.rs~~self.text.push_str(DOT);~~self.text.push('.');"
  "pattern.rs~~x{FEFF}\";~~x{FEFE}\";"
  "pattern.rs~~'S' => Ok(Escape::Set(format!(\"[^{SPACE_MEMBERS}]\"))),~~'S' => Ok(Escape::Set(format!(\"[{SPACE_MEMBERS}]\"))),"
  "pattern.rs~~letter as u8 % 32~~letter as u8 % 64"
  "pattern.rs~~.filter(char::is_ascii_alphabetic)~~.filter(char::is_ascii)"
  "pattern.rs~~'0' if !self.peek().is_some_and(|d| d.is_ascii_digit())~~'0' if true"
  "pattern.rs~~(0xD800..0xDC00).contains(&high)~~(0xD800..0xD800).contains(&high)"
  "pattern.rs~~(0xDC00..0xE000).contains(&low)~~(0xDC00..0xE001).contains(&low)"
  "pattern.rs~~if !GENERAL_CATEGORIES.contains(&name.as_str()) {~~if false {"
  "pattern.rs~~self.unicode_property = true;~~self.unicode_property = false;"
  "pattern.rs~~'-' if inside => Ok(Escape::Char('-')),~~'-' => Ok(Escape::Char('-')),"
  "pattern.rs~~Escape::Char(c) => self.push_char(c),~~Escape::Char(c) => self.text.push(c),"
  "pattern.rs~~if self.eat(':') {~~if self.eat(':') || true {"
  "pattern.rs~~if !quantifiable {~~if false {"
  "pattern.rs~~'?' if after_quantifier => {~~'?' if false => {"
  "pattern.rs~~']' | '}' => return Err(Refused),~~']' | '}' if false => return Err(Refused),"
  "pattern.rs~~let negated = self.eat('^');~~let negated = false;"
  "pattern.rs~~if self.eat(']') {~~if false {"
  "pattern.rs~~if negated { ANYTHING } else { NOTHING }~~if negated { NOTHING } else { ANYTHING }"
  "pattern.rs~~']' => Ok(None),~~']' if false => Ok(None),"
  "pattern.rs~~'[' => Err(Refused),~~'[' => Ok(Some(Escape::Char('['))),"
  "pattern.rs~~'&' | '-' | '~' if self.peek() == Some(c) => Err(Refused),~~'&' | '-' | '~' if false => Err(Refused),"
  "pattern.rs~~if self.peek() == Some('-') && self.peek_at(1) == Some('-') {~~if false {"
  "pattern.rs~~if self.peek() == Some('-') && !matches!(self.peek_at(1), Some(']') | None) {~~if false {"
)
for entry in "${mutations[@]}"; do
  file="${entry%%~~*}"
  rest="${entry#*~~}"
  from="${rest%%~~*}"
  to="${rest#*~~}"
  reset_sources
  path="$crate/src/$file"
  FROM="$(printf '%b' "$from")" TO="$(printf '%b' "$to")" perl -0pi -e '
    my $n = () = /\Q$ENV{FROM}\E/g;
    die "mutation text not found exactly once ($n): $ENV{FROM}\n" unless $n == 1;
    s/\Q$ENV{FROM}\E/$ENV{TO}/;' "$path"
  expect_killed "$file: ${from//\\n/ }"
done

echo "killed $killed, survived ${#survived[@]}, broken $broken, skipped $skipped"
if [ "${#survived[@]}" -ne 0 ] || [ "$broken" -ne 0 ] || [ "$skipped" -ne 0 ]; then
  exit 1
fi
