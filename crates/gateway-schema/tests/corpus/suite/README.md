# Copies of the public JSON Schema Test Suite

These files are unmodified copies of files from the JSON Schema Test Suite
(https://github.com/json-schema-org/JSON-Schema-Test-Suite), licensed under the MIT licence
(`LICENSE` in this folder).

- Source: `validation/tests/<name>.json` at commit `5010d028b8ad1ae1cce4ee85e495730cd38f374a`.
- Files: additionalProperties, allOf, anyOf, boolean_schema, const, enum, items, maxItems,
  maxLength, maxProperties, maximum, minItems, minLength, minProperties, minimum, oneOf,
  pattern, properties, ref, required, type: the keywords of the pinned subset.
- Optional files: `optional/ecmascript-regex.json` and `optional/non-bmp-regex.json`, from
  `validation/tests/optional/<name>.json` at the same commit. The suite keeps them optional
  because they assume ECMA 262 regular expressions, which is what `pattern` follows here.
- Use: `tests/suite.rs` runs every test case that applies to draft 2020-12 (the suite's
  `compatibility` field) and whose schema compiles in the subset; the others are skipped, and
  the test prints how many were skipped and why. `tests/differential.rs` runs the same cases
  against the reference library.
- To update: fetch the same file names at a new commit, replace the files, change the commit
  above, and run the suite test; every disagreement is either a bug or goes into
  `KNOWN_DIFFERENCES` in `tests/suite.rs` with its reason.
