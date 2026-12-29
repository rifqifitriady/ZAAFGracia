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
# compile is reported as BROKEN, not as killed. It builds the crate once per mutation, so it takes
# minutes; it is run by hand after a change to the crate and is not part of CI.
set -euo pipefail
cd "$(dirname "$0")/.."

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
# pinned by validate_budget.rs. A limit that no code uses is skipped.
for name in "${limits[@]}"; do
  reset_sources
  rewrite_limit "$name" '(usize::MAX / 2)'
  if ! changed; then
    echo "skipped  limit $name (not used by the code)"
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
  "validate.rs~~self.charge(1 + text.len() as u64 / 64)?;~~self.charge(1)?;"
  "validate.rs~~if !pattern.is_match(text) {~~if pattern.is_match(text) {"
  "compile.rs~~Err(regex::Error::CompiledTooBig(_)) => {~~Err(regex::Error::CompiledTooBig(_)) if false => {"
  "pattern.rs~~('d', _) => text.push_str(\"[0-9]\"),~~('d', _) => text.push_str(\"[0-8]\"),"
  "pattern.rs~~('w', _) => text.push_str(\"[0-9A-Za-z_]\"),~~('w', _) => text.push_str(\"[0-9A-Za-z]\"),"
  "pattern.rs~~('b', false) => text.push_str(~~('c', false) => text.push_str("
  "pattern.rs~~'.' if !inside => {\n                unicode_wide = true;~~'.' if !inside => {\n                unicode_wide = false;"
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

echo "killed $killed, survived ${#survived[@]}, broken $broken"
if [ "${#survived[@]}" -ne 0 ] || [ "$broken" -ne 0 ]; then
  exit 1
fi
