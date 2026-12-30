# ZAAF Gracia — E5: OpenAPI draft import and request schema validation (M2-extension)

Date: 2026-12-28 (revised). Status: **accepted by the owner on 2026-12-28; E5a (the pure schema crate) was implemented on 2026-12-29 and 2026-12-30 and nothing from E5b1 onwards is.** The decisions are listed in §3 and §17. Statements about code refer to `main` at 6084442; statements about Pingora refer to the 0.9.1 sources (`pingora-core`, `pingora-proxy`). Statements about other libraries come from their public documentation and are listed in §16 as still to be verified before coding.
Builds on: V1 (strict config, `gatewayd check`/`explain`), V2/V7 (runtime limits, access log, metrics), U2 (local console draft/validate/diff flow), E1 (request order, capability names, error shape), C2/C3 (managed capability gate). Sources: `docs/IMPLEMENTATION_PLAN.md` §8 E5, `docs/PRD.md` FR-39, FR-53, NFR-12, `docs/CAPABILITY_GAP_ANALYSIS.md` row S1/S2, `docs/TECHNICAL_DESIGN.md` (E5 paragraph), `docs/ACCEPTANCE_MATRIX.md` rows FR-39, FR-53, NFR-12, `docs/adr/DECISIONS.md`, `docs/OPERATIONS.md` (body limits, stream timeouts), `crates/gateway-config/src/{model,structure,compile,error,route,duplicate}.rs`, `crates/gateway-runtime/src/{proxy,limits,capability,snapshot}.rs`, `apps/gatewayd/src/{cli,check,explain,config_file,exit,serve}.rs`, `python/local-console/src/zaaf_console/{gatewayd,drafts,diff,api_console}.py`, `python/control-plane/src/gateway_control/validate.py`, `apps/web-console/src/schema/generated/`, the E1, E2 and E4 specs.
Scope: five slices (§14). **E5a** the pinned subset and a pure schema library. **E5b1** configuration fields, checks and a refusal seam. **E5b2** request validation in the data plane. **E5c** the local importer (`gatewayd import openapi`). **E5d** the local console flow. **E5e** (optional) YAML input and a managed one-click import. OpenAPI export and client SDKs (FR-53, plan box E11) are out (§15).

## 1. Goals and non-goals

Goals:

1. Read a **local** OpenAPI file and turn it into a **draft**: routes plus request body schemas, with provenance, a review diff and a check by the real Rust compiler. The draft never deploys by itself (FR-39).
2. Let an operator turn on **request body validation per route**. The schema is compiled when a configuration is prepared. Body, depth and time are capped. A rejection carries a safe error pointer (FR-39).
3. Pin the supported OpenAPI and JSON Schema subset in an ADR **before** any code. Input outside the subset is rejected or flagged. It is never interpreted silently (plan E5 box 1).
4. Bounded resources, isolation between routes and explicit behaviour for streaming, outage and limits (NFR-12).

Non-goals (statements about this spec, not promises for later):

- No automatic fetch of any remote reference, ever. No `$ref` to another file or URL. No network access in the importer.
- No validation of query parameters, headers, cookies or path parameters. Only the request **body**. Parameters are listed in the import report as "not imported".
- No response validation. No body transformation (E12/FR-55).
- No domain validation, database, pagination logic or business rules. The backend stays the authority (FR-39).
- No new route match types. Path templates such as `/orders/{id}` are not added to the routing model (D7).
- No import of security schemes, servers (as backends) or webhooks. The operator chooses the backend.
- No OpenAPI **export**, SDK generation or generator pipeline. That is E11 (FR-53). This spec only keeps its own subset documented so that E11 can reuse the wording.
- No automatic deployment, auto-apply or write to the live configuration.
- No bodies above 64 KiB in v1 (§8.1). Larger bodies need a change to the proxy engine and are a separate decision outside this milestone (D12).

## 2. What exists today

| Fact | Where |
|---|---|
| Native config is strict JSON. Every struct denies unknown fields. Value ranges are checked in a separate pass. Errors are `Problem { code, pointer, message }` with RFC 6901 pointers, and messages never contain document values. | `crates/gateway-config/src/{model,structure,error}.rs` |
| Config file cap: 4 MiB. Duplicate JSON keys are found before parsing (`find_duplicate_key`); its result is a pointer built from the document's own keys. | `apps/gatewayd/src/config_file.rs`, `crates/gateway-config/src/duplicate.rs` |
| Routes have `matches[]` with path type `Exact` or `PathPrefix`, methods, optional headers and query. A prefix is stored without its trailing slash (the root stays `/`) and matches the prefix itself and anything below it at a segment boundary. There is no template matching. | `model.rs`, `compile.rs` (`PathRule`), `route.rs` |
| A route requires `listener_id`, `hostnames`, `matches`, `action` (with `backend_refs` and weights), `policy_ids`, `plugin_ids`; it may have `total_timeout_ms`, `max_body_bytes` and `filters`. | `model.rs` (`Route`) |
| Body limit: global `limits.max_body_bytes`; a route's `max_body_bytes` (0 to 1 GiB) can only lower it. There is no "0 means unlimited": a route value of 0 gives 413 for any request with a body. A declared `Content-Length` over the limit gives 413 `body_too_large` before upstream I/O. Chunks are counted in `request_body_filter` and streamed to the upstream. No body is read, parsed or held by the gateway. | `crates/gateway-runtime/src/proxy.rs` (`request_filter` step 7, `request_body_filter`), `structure.rs`, `docs/OPERATIONS.md` |
| Stream detection from the request only: `Upgrade: websocket`, `Content-Type` starting with `application/grpc`, or `Accept: text/event-stream`. Such a request gets `stream_idle_ms` (default 300 s) as its read timeout and **no total deadline**. | `proxy.rs` (`is_stream_request`, request step 7), `model.rs` (`DEFAULT_STREAM_IDLE_MS`) |
| Request order: client IP, route, `ip_access`, preflight, filters, JWT, rate limit, plugins. Plugins see request metadata, not the body. | `proxy.rs` (`request_filter`), E1 §7 |
| Gateway errors are `{code, request_id}` JSON with `cache-control: no-store`, route CORS headers when the route has CORS, and keep-alive off. A response with extra fields needs a new response path. | `proxy.rs` (`respond_with`) |
| `gatewayd check` and `gatewayd explain` (JSON output, exit 0/1/2/3) validate and route-match a file without opening sockets. `check` compiles the config but does not call `Snapshot::prepare`. Its only warning channel is `unresolved_references`. | `apps/gatewayd/src/{cli,check,explain,exit}.rs` |
| `CAPABILITIES` is a fixed list in `serve.rs`; other branches already add names. A managed node advertises it in `Hello`. The control plane derives `required_capabilities` from the document. `unavailable_capabilities` is the seam that refuses a document asking for something the build cannot enforce yet. | `serve.rs`, `crates/gateway-runtime/src/capability.rs`, `python/control-plane/.../distributor/capabilities.py` |
| Snapshots are prepared before they become active. A prepare failure rejects a reload or managed apply and leaves the running generation untouched. `in_flight` is a process-wide counter owned outside the snapshot. | `snapshot.rs`, `reload.rs`, `limits.rs`, `proxy.rs` |
| Local console: one draft with a version (ETag, `If-Match`), `validate` and `explain` through `gatewayd` as a bounded child process (temp file 0600, argv list, 5 s timeout, **1 MiB output cap**), a JSON-pointer `diff`, audit log. Draft cap 4 MiB. `explain` request cap 64 KiB. | `python/local-console/src/zaaf_console/{gatewayd,drafts,diff,api_console,audit}.py` |
| Managed console (U3m-b) edits a draft held by the control plane. The control plane validates with its own copy of the `gatewayd check` runner. It has no import step. | `python/control-plane/src/gateway_control/validate.py`, `python/managed-console` |
| The web console validator is generated from `contracts/config/native-v1alpha1.schema.json`. Shared logic duplicated in TypeScript is pinned by vectors in `contracts/config/test-vectors/`. | `apps/web-console/src/schema/generated/`, `apps/web-console/src/contract/native-config.ts` |
| Dependencies: `serde_json`, `serde_path_to_error`; `regex` 1 only in `gateway-distribution`. No YAML parser, no JSON Schema library, no OpenAPI crate in `Cargo.lock`. | `Cargo.toml`, `crates/*/Cargo.toml` |
| The response cache (E4) runs after `request_filter` and bypasses any request that has a body (`request_body`). It refuses plugins on cached routes. | E4 spec §4.2, §5, §7.1 |

## 3. Decisions fixed by the plan, and decisions taken here

Fixed by `docs/IMPLEMENTATION_PLAN.md` E5 and the PRD. They are not up for choice in this spec.

| Fixed | Source |
|---|---|
| The supported OpenAPI and JSON Schema subset is pinned by an ADR before implementation. Unsupported input is rejected or flagged, never silently interpreted. | plan E5 box 1 |
| Import is local. No automatic remote reference fetch. Caps on bytes, depth, references and time. | plan E5 box 2, FR-39 |
| Import output is only a draft, with provenance, a review diff and a check by the Rust compiler. It does not deploy. | plan E5 box 2, FR-39 |
| Request validation is opt-in per route. Schemas are compiled at prepare. Body, depth and time are capped. Content type is checked. The error pointer is safe. Streaming bypass or reject is explicit and follows an explicit capability (§8.4). | plan E5 box 3 |
| Tests cover recursive and external references, hostile regex, malformed payload, memory cap and route/schema mismatch. Domain validation stays in the backend. | plan E5 box 4, FR-39 |
| Export is E11 and out of scope here. | FR-53 |
| Each extension has resource limits, outage and freshness behaviour, isolation and its own performance profile before it is active. No benchmark number is inherited. | NFR-12 |
| A new field arrives with schema, IR, capability, validator, serializer and tests. A document must never look protected by something the build does not run. | project rule, `capability.rs` |

Decided here. The ones with real alternatives have the options considered in §4.

| Topic | Decision |
|---|---|
| OpenAPI versions | 3.0.x and 3.1.x accepted; 2.0 and 3.2 rejected by name. Both accepted versions are normalised into one internal subset, "ZAAF request schema subset v1". |
| Input format | JSON only in E5a to E5d. YAML is a separate optional slice (E5e). |
| Validator | A small own validator in a new pure crate, with a step budget. The reference library is used only as a test-time oracle, in a tool crate of its own outside the gateway workspace (`tools/schema-oracle`). |
| `pattern` | Supported with the linear-time `regex` engine and hard limits; follows ECMA 262 with the `u` flag for the accepted subset (2026-12-29); separable. |
| `format`, `discriminator`, `readOnly`/`writeOnly` | Reported as not enforced; never silently dropped. |
| Where import runs | `gatewayd import openapi` (Rust) plus the local console. Not in the control plane. |
| Config shape | A top-level `spec.schemas` list and a route field `request_validation` that references a schema by id (author decision; alternatives in D8). |
| Path templates | Not imported by default; opt-in broad prefix routes with no validation (D7). |
| Body cap | 64 KiB in v1, set by the proxy engine's replay buffer (D12). |
| Streaming | `on_stream: reject` by default. `bypass` is explicit. |
| Errors | 422 for a schema violation, 400 for malformed input. First violation only. Pointers never contain client-chosen text. |
| Validated route with no authentication and no rate limit | Warning at `check` (D13). |

## 4. Options considered and decisions

### D1. OpenAPI versions

| Option | Trade-off |
|---|---|
| A. 3.0.x only | Smallest. 3.0 schemas are an older JSON Schema variant. Many files in use are 3.0, but new files are moving to 3.1. |
| B. **3.0.x and 3.1.x** | Both are rewritten into one internal subset (§5.2). The runtime sees one dialect. |
| C. 3.1.x only | Clean, but rejects most files in use today. |

**Decision: B.** Swagger 2.0 and OpenAPI 3.2 are rejected by name with `OPENAPI_VERSION_UNSUPPORTED`. The 3.2 text and its schema changes are read before it is considered (item L4). The ADR lists the accepted patch ranges.

### D2. Input format: JSON, YAML

Most published specs are YAML, so JSON-only means users convert first.

| Option | Trade-off |
|---|---|
| A. **JSON only** (E5a to E5d), YAML later in E5e | No new parser. Duplicate keys are found with the code the project already has. The native config is JSON-only and the technical design says no silent YAML parser. |
| B. YAML through a maintained library, with checks | Convenient. YAML has anchors and aliases (expansion attacks), merge keys, tags, implicit types and duplicate keys; each needs a rule and a test. The common Rust YAML crate for serde is archived, so the library is itself a decision. |

**Decision: A, then B in E5e** with these rules: anchors, aliases, merge keys, custom tags and multi-document files are rejected; duplicate keys are rejected; scalars keep their JSON meaning; the same byte and depth caps apply before parsing.

### D3. Keyword subset, `format` and annotations

| Option | Trade-off |
|---|---|
| A. Small core (type, required, properties, additionalProperties, items, enum, const, bounds, `$ref`) | Easy to reason about. `allOf`/`oneOf`/`anyOf` are common, so many schemas would be flagged. |
| B. **Core plus `allOf`, `anyOf`, `oneOf`, `pattern`** (table in §5.2) | Covers most request bodies. Combinators multiply work, bounded by the step budget. |
| C. B plus `uniqueItems`, `multipleOf`, enforced `format`, `not`, `if`/`then`/`else`, `patternProperties`, `dependentRequired` | Wider coverage. `uniqueItems` and `multipleOf` have cost and number-precision traps; the others need their own semantics and caps. |

**Decision: B.** `format` is an annotation: it is not enforced and each distinct value is listed as `FORMAT_NOT_ENFORCED`. Enforcing a closed set, or rejecting every schema that uses `format`, were considered and were not chosen (the first needs exact definitions and vectors, the second rejects nearly everything). `discriminator`, `readOnly` and `writeOnly` are treated as annotations and reported (`ANNOTATION_NOT_ENFORCED`), because flagging them as unsupported would disable validation for most polymorphic requests. The alternative, "unsupported", is safer on paper and costs coverage.

### D4. `pattern`

| Option | Trade-off |
|---|---|
| A. Not in v1 | No regex risk. String schemas lose validation. |
| B. **Linear-time engine (`regex` crate) with limits** | No catastrophic backtracking. The engine is not an ECMA 262 engine, so the compiler reads the whole pattern and rewrites it into text the engine reads the way ECMA 262 does with the `u` flag (decided 2026-12-29; the engine's own Unicode `\s` and `.` differ from ECMA 262 on U+FEFF, U+0085, `\r`, U+2028 and U+2029). `.` excludes `\n`, `\r`, U+2028 and U+2029. `\d`, `\w` and `\b` have the ASCII meaning (`[0-9]`, `[0-9A-Za-z_]`, an ASCII word boundary), because the Unicode forms compile to programs of 100 KiB to several MiB. `\s` and `\S` match exactly the ECMA 262 white space and line terminator set. Only an ECMA-compatible subset is accepted; everything else is `SCHEMA_PATTERN_INVALID`, and the problem never repeats the pattern text. Refused: inline flags and every `(?` other than `(?:` and a named group with an ASCII name, look-around, back-references, `&&`, `--` and `~~` and nested or POSIX classes inside a class, a class escape at an end of a range (`[\w-.]`, which only legacy mode reads), `\p` names outside General_Category, identity escapes that `u` mode does not allow, and every escape only the `regex` crate has. Supported by rewriting, because ECMA 262 has them: `[\b]` (backspace), `\cX`, `\0`, `[]` and `[^]`. `PATTERN_UNICODE_CLASS` is raised only for `\p{..}` and `\P{..}`, whose meaning comes from the engine's Unicode tables. The backend stays the authority. |
| C. Backtracking ECMA engine with a limit | Hostile patterns can still burn CPU, which the plan's "hostile regex" test box is meant to exclude. Not chosen. |

**Decision: B.** It is the last task of E5a and can be cut without touching the rest. Decided 2026-12-29: `pattern` follows ECMA 262 with the `u` flag as described in the row above, and the compiler refuses what the two engines read differently. A pattern that is refused, or too large for the program limit, means the operation is imported without validation (§7) or is a check error in a hand-written configuration; it is never dropped silently.

### D5. Library or own validator

| Option | Trade-off |
|---|---|
| A. A JSON Schema library at runtime (the maintained `jsonschema` crate: HTTP and file resolving off, `offline`, `regex` engine) | Full coverage and a large test base. Its documentation shows no depth or time budget, so the time cap would be a watchdog we cannot interrupt. Larger dependency tree. Error text must be filtered. |
| B. **Own bounded validator for the subset** (crate `gateway-schema`) | Deterministic cost: step and depth counters sit in the loop. Errors are a closed keyword set. Risk is our own bugs, reduced by a conformance corpus and a differential test against the library, **run from a tool crate outside the gateway workspace, with its own `Cargo.lock`** (decided 2026-12-29; a dev-dependency would have entered the gateway lock file). |
| C. Library in the importer, own validator at runtime | Two copies of the subset can drift. Not chosen. |

**Decision: B.**

### D6. Where import runs

| Option | Trade-off |
|---|---|
| A. **A `gatewayd` subcommand `import openapi`, called by the local console as a child process** | One implementation of the subset for importer, check and runtime. Reuses the config model, caps and the Rust check. The console already finds `gatewayd`; one packaged artefact. No code path from `serve` reaches the importer. |
| B. A separate importer binary | Isolates the hostile-file parser from the data-plane binary, but needs another package and path discovery. |
| C. Importer in Python in the console | Quick, but a second copy of the subset. |
| D. Importer endpoint in the control plane | One-click managed import, but hostile-file parsing in the long-running service that holds the fleet. |

**Decision: A.** Managed users run the CLI and paste the result into the managed editor, which validates it like any draft. A one-click managed import is the optional part of E5e; it calls the same binary as a bounded child process from a separate worker.

### D7. Path templates (`/orders/{id}`)

A prefix route is wider than the operation. A `PathPrefix` value loses its trailing slash, and matching accepts the prefix and anything below it. So `GET /orders/{id}` as prefix `/orders/` becomes `/orders` and also forwards `GET /orders` and `GET /orders/anything/deeper`. A template that starts with a variable (`/{tenant}/orders`) has no literal part and would become the root prefix `/`, a catch-all. Importing it **adds reachable paths** to a backend instead of only restricting.

| Option | Trade-off |
|---|---|
| A. **Skip by default; `--include-templated` adds broad prefix routes without validation** | Nothing wider than the spec is imported unless asked. With the flag, each such route is reported as "wider than the operation" with example widened paths. |
| B. Import broad prefix routes by default with a warning | More complete first result. Surprising exposure. |
| C. Add a template match type to routing | Complete. Own milestone: selection, precedence, explain, rewrite, console. |

**Decision: A.** In both A and B a prefix with no literal segment, or shorter than 2 literal characters, is refused with `OPENAPI_PATH_TEMPLATE_TOO_BROAD`. Templated operations never get `request_validation`. C is recorded as a future item.

### D8. Configuration shape (author decision)

The plan fixes "per route, compiled at prepare". The shape is a design choice.

| Option | Trade-off |
|---|---|
| A. **`spec.schemas[]` plus `routes[].request_validation` referencing a schema id** | Schemas stored once, referenced by id, like backends and secrets. Unknown ids are `UNKNOWN_REFERENCE`. The importer emits schemas and routes separately and diffs read well. |
| B. A policy kind `request_schema` in `policy_ids` | Fits the policy list, but policies run before the body exists and "one policy per kind" does not fit. |
| C. Inline schema in the route | Repeats big schemas, noisy diffs. |

**Decision: A.**

### D9. Streaming behaviour

| Option | Trade-off |
|---|---|
| A. **Per route `on_stream: reject` (default) or `bypass` (explicit)** | Fail closed by default. The operator who needs a validated route that also serves an upgrade chooses knowingly. |
| B. Default `bypass` | Never breaks a stream; a validated route silently skips some requests. |

(Always bypassing without a setting is out: the plan requires an explicit choice.) **Decision: A.** Table in §8.4.

### D10. Rejection status and detail (author decision)

| Option | Trade-off |
|---|---|
| A. **422 for a schema violation, 400 for malformed input, first violation only** | The technical design uses the same split for the admin API (400 malformed, 422 semantically invalid); here it is used by analogy. One violation keeps CPU and output bounded. |
| B. 400 for everything | One code. Less diagnosis. |
| C. 422 with a list of violations | Friendlier, more output per hostile body. Can be added later without breaking clients. |

**Decision: A.** A valid body that hits the gateway's own step or time budget is not a client schema fault and is not worth a retry, so it is neither a 5xx nor a 413. It gets 422 with the distinct code `request_validation_budget`, and its own counter.

### D11. Import merge mode

| Option | Trade-off |
|---|---|
| A. **Add-only; an existing id is a conflict and that operation is skipped** | Never changes a live route. Re-importing an updated spec needs the old routes removed by hand in v1. |
| B. Replace routes that carry the same provenance | Needs a route-level provenance mark the route model does not have. A follow-up. |
| C. Always replace | Dangerous. Rejected. |

**Decision: A.**

### D12. Body cap (the proxy engine's replay buffer)

§8.1 shows that the only mechanism that keeps the upstream untouched until validation passes uses Pingora's retry buffer, which holds at most 64 KiB.

| Option | Trade-off |
|---|---|
| A. **Cap validated bodies at 65,536 bytes in v1** | Works with the stock engine. Most JSON API bodies are far smaller. A test pins the engine's limit so an upgrade fails loudly. Larger bodies get 413 on validated routes. |
| B. Patch or fork Pingora to raise the buffer limit | Larger bodies. Ongoing maintenance of a patched dependency; the buffer is a constant in two places (HTTP/1 and HTTP/2). Could be offered upstream as a configurable limit. |
| C. Validate while streaming (head and early chunks already sent) | Breaks "nothing reaches the upstream before validation passes". Rejected. |

**Decision: A.** B is a separate decision outside E5.

### D13. Validated routes with no authentication and no rate limit

A route without JWT or rate limit has nothing in front of body buffering.

| Option | Trade-off |
|---|---|
| A. **Allow, with a `check` warning `VALIDATION_UNPROTECTED`** | Does not block public APIs. The per-route concurrency share (§6) limits the damage. |
| B. Refuse (`check` error) | Safest. Blocks legitimate public endpoints. |
| C. Allow silently | Not chosen. |

**Decision: A.**

## 5. The pinned subset (content of the ADR)

### 5.1 Accepted OpenAPI input

- A JSON object, UTF-8, at most 2 MiB (§5.3). No BOM. No duplicate keys anywhere (`DUPLICATE_KEY`).
- `openapi` is a string `3.0.x` or `3.1.x` within the pinned patch range. Anything else, including `2.0`/`swagger` and `3.2.x`, is `OPENAPI_VERSION_UNSUPPORTED`. A 3.1 `jsonSchemaDialect` must be absent or the JSON Schema 2020-12 URI. A schema `$schema` must be absent or that URI.
- Read: `paths` (operations `get`, `put`, `post`, `delete`, `options`, `head`, `patch`; `trace` is skipped), `requestBody` (inline or `$ref` to `#/components/requestBodies/*`), `content` entries with a JSON media type, `components/schemas`, `servers[0].url`.
- References: only `#/components/schemas/<name>` and `#/components/requestBodies/<name>`, plus `#/$defs/...` inside a schema. The fragment is percent-decoded once and `~1`/`~0` are decoded as in RFC 6901; a result that does not name an existing object is `OPENAPI_REF_UNRESOLVED`.
- Listed in the report as "not imported", with a count: `parameters`, `security`, `securitySchemes`, `responses`, `callbacks`, `links`, `webhooks`, `servers` host part, `tags`, `externalDocs`.
- Dropped and never copied into the draft: `description`, `summary`, `example`, `examples`, `default`, `externalDocs`, `xml`, `x-*`. Examples and defaults can hold personal data or secrets.
- Not accepted: any `$ref` that does not start with `#/`; `$id`, `$anchor`, `$dynamicRef`, `$dynamicAnchor`; a cyclic `$ref`.
- A JSON media type with no `schema`, or a schema `{}` or `true`, means "any JSON": the route is imported with `request_validation` only if the operation says the body is required (a presence check); otherwise without validation, reported as `OPENAPI_SCHEMA_EMPTY`.
- Other media types (form, multipart, XML, binary) import as routing only, reported as `OPENAPI_CONTENT_TYPE_UNSUPPORTED`.

### 5.2 JSON Schema subset ("ZAAF request schema subset v1")

Dialect: JSON Schema 2020-12 semantics for the listed keywords. Rewrites for OpenAPI 3.0 input:

- `nullable: true` with a `type` adds `"null"` to the type (a single name becomes an array). With an `enum`, `null` is added to the enum. `nullable` **without** `type` has no effect and is reported (`OPENAPI_NULLABLE_NO_TYPE`).
- Boolean `exclusiveMinimum`/`exclusiveMaximum` become the numeric form of the same bound.
- A `$ref` with sibling keywords: in 3.0 the siblings are ignored by the standard, so they are dropped and reported (`OPENAPI_REF_SIBLINGS_IGNORED`); in 3.1 the siblings apply, and the combination is rewritten as `allOf: [ {$ref}, {siblings} ]`.
- `example` is dropped.

| Group | Keywords | Rule |
|---|---|---|
| Supported assertions | `type` (one name or an array), `enum`, `const`, `required`, `properties`, `additionalProperties` (boolean or schema), `items` (one schema), `minItems`, `maxItems`, `minProperties`, `maxProperties`, `minLength`, `maxLength`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `pattern`, `allOf`, `anyOf`, `oneOf`, boolean schemas `true`/`false` | `enum` and `const` hold scalars and `null` only. Lengths count Unicode code points. Numbers compare as 64-bit floats. `pattern` is an **unanchored search**, as in the standard. `additionalProperties` sees only that schema's own `properties` (no merging across `allOf`), as in the standard. |
| Supported structure | `$defs` and `$ref` of the form `#/$defs/<name>` inside the same schema entry | Cycles are rejected in v1 (`SCHEMA_REF_CYCLE`). The importer maps `#/components/schemas/X` to a `$defs` entry of each schema that uses it (§7). |
| Ignored annotations | `title`, `description`, `$comment`, `deprecated`, `contentMediaType`, `contentEncoding`, `x-*`; also `default`, `example`, `examples`, which the importer drops | Not asserted. Counted in the report. |
| Reported, not enforced | `format`; `discriminator`, `readOnly`, `writeOnly` | `FORMAT_NOT_ENFORCED` once per distinct value per schema; `ANNOTATION_NOT_ENFORCED` once per keyword per schema. |
| Unsupported (flagged) | `not`, `if`/`then`/`else`, `dependentRequired`, `dependentSchemas`, `dependencies`, `patternProperties`, `propertyNames`, `contains`, `minContains`, `maxContains`, `prefixItems` and array-form `items`, `uniqueItems: true`, `multipleOf`, `unevaluatedProperties`, `unevaluatedItems`, any non-local `$ref`, and **any keyword not named in this table** | An unsupported assertion is never dropped silently. The schema is not turned into a validator. The route is imported without validation and the report names the keyword and its pointer. In a hand-written config the same input is a `check` error (`SCHEMA_UNSUPPORTED_KEYWORD`). |

The rule behind the last row: **assertions are never dropped; annotations may be dropped and counted.** Unknown keywords count as assertions.

**Evaluation order and reporting** (so the corpus, the runtime and the reference agree). Keywords run in this fixed order inside one schema: `type`, `enum`, `const`, string bounds and `pattern`, number bounds, array bounds, object bounds, `required`, `properties`, `additionalProperties`, `items`, `allOf`, `anyOf`, `oneOf`. Properties are visited in the schema's stored order (sorted by name), never in the order the client sent them. The first violation found ends the check. A failed `allOf`, `anyOf` or `oneOf` is reported **at the combinator**: its keyword name and the instance pointer of the node, never an inner branch (which would show which branch was closest). `oneOf` evaluates every branch and fails when zero or more than one match. A failed `required` reports the keyword `required` and the pointer of the object; the missing name is not returned. Step cost: one step per (instance node, schema node) pair, one per branch evaluated, and for `pattern` one plus the string length divided by 64.

**Amendments made while building E5a (2026-12-29).** The reading the code and its tests use where the text above was silent: (1) a pair costs 1 when it is entered, a `$ref` itself costs 0, each branch of `allOf`, `anyOf` and `oneOf` that is evaluated costs 1 more, and `pattern` costs `1 + length / 64` in addition, charged before the search runs; `minLength`, `maxLength` and the collecting and sorting of an object's undeclared keys are not charged (bounded by the 64 KiB body and the deadline). (2) A `$ref` may sit next to annotations only; a sibling that is a known assertion is `SCHEMA_INVALID`, and a sibling the subset does not know is `SCHEMA_UNSUPPORTED_KEYWORD`. The compiler does not percent-decode a `$ref`: it reads `#/$defs/<name>` with the RFC 6901 `~1` and `~0` escapes only, so the importer (§5.1) writes references already decoded. (3) `$defs` is accepted at the schema root only (below it is `SCHEMA_UNSUPPORTED_KEYWORD`), and `$schema` only at the root and only as the 2020-12 URI. The schema root must be an object: `true` and `false` are accepted below it only (a root boolean is `SCHEMA_INVALID`; §5.1 handles an empty or `true` schema in the importer). (4) `uniqueItems: false` is an ignored annotation, `true` is unsupported; an integral float such as `2.0` is accepted where a count is expected; `enum` may repeat a value. (5) A budget hit anywhere, also inside a branch, ends the run as a budget and never as "branch did not match"; the stop is sticky. (6) The compiler guards its own work with `MAX_SOURCE_JSON_DEPTH` 64 (a schema document nested deeper is `SCHEMA_LIMIT_EXCEEDED`), at most 32 reported problems (then `truncated`) and text cut at 128 bytes. (7) The depth limit of the validator can only fire when it is lower than the schema's own depth, because the validator never walks deeper than the schema; the byte pre-scan of §5.3 is the depth defence for a body. (8) `pattern` is an unanchored search that follows ECMA 262 with the `u` flag, as decided in D4 on 2026-12-29: `.` excludes `\n`, `\r`, U+2028 and U+2029; `\d`, `\w` and `\b` are ASCII; `\s` and `\S` match ECMA 262 exactly; only the ECMA-compatible subset is accepted and the rest is `SCHEMA_PATTERN_INVALID`; `PATTERN_UNICODE_CLASS` is raised only for `\p{..}` and `\P{..}`.

### 5.3 Caps

One column per side. The compiler limit is the only limit for a schema; the importer never emits more than the compiler accepts.

| What | Importer default (hard max) | Compiler limit (`check` and prepare) |
|---|---|---|
| OpenAPI file bytes | 2 MiB (8 MiB, `--max-bytes`) | n/a |
| JSON nesting depth of the file | 64 (128) | n/a |
| Operations read | 500 (2,000) | n/a |
| `$ref` occurrences in the file | 2,000 (10,000) | 100 per schema |
| Reference chain length | 16 (32) | 16 |
| Expanded schema nodes after resolving refs | 50,000 (200,000) | 1,000 per schema |
| Wall-clock time | 2 s (10 s, `--timeout-ms`) | n/a |
| Report entries | 20 per operation, 500 in total, then `truncated` | n/a |
| Schemas | up to the compiler limit | 200 |
| Serialized size of one schema | up to the compiler limit | 32 KiB |
| Serialized size of all `spec.schemas` | up to the compiler limit | 1 MiB |
| Schema nesting depth | up to the compiler limit | 16 |
| `pattern` | n/a | 128 bytes each, 16 per schema, 128 per configuration; regex `size_limit` 256 KiB (raised from 64 KiB on 2026-12-29) and `dfa_size_limit` 256 KiB; applied only to strings up to 8,192 bytes (a longer string under a `pattern` is a violation of `pattern`) |
| `enum` values | n/a | 64 |
| Branches of `allOf`/`anyOf`/`oneOf` | n/a | 16 |
| `properties` per object, `required` entries | n/a | 256, 128 |

All new caps fit inside the existing file caps: 1 MiB of schemas leaves room in the 4 MiB configuration file and the 4 MiB console draft. The time cap is checked while walking the document, not by a signal. The byte and depth caps run **before** parsing: a pre-scan rejects depth beyond the cap, so no deep tree is built. Every cap produces a named code; none truncates silently except the report, which says it did.

Regex memory: each pattern holds a forward and a reverse program of at most `size_limit` (256 KiB) each, and the lazy DFA cache of each pattern is bounded by `dfa_size_limit`, with a forward and a reverse cache per thread that matches. The estimate for the worst case is the number of patterns in use times (2 x 256 KiB plus 2 x 256 KiB times the number of worker threads), which the 128-pattern cap per configuration bounds: 320 MiB for 4 threads (`limits::regex_memory_estimate` in `gateway-schema` returns it). It is an estimate of the compiled programs and the caches that the two configured limits bound, taken from the engine's documented limits and not measured; it is not a bound on total memory, and it leaves out the engine parts these limits do not cover (the one-pass DFA, the bounded backtracker's visited set, the PikeVM cache and the literal prefilters). Real patterns are far smaller. Sizes of the compiled program measured with the locked engine on 2026-12-29: the usual e-mail pattern 696 bytes, `^[\w-]{3,32}$` 4,712, `\w+\s\w+\s\w+` 2,040, `^\S+$` 2,292; `^.{1,100}$` fits (138,184 bytes) while `^.{1,255}$` (352,212 bytes) is refused as `SCHEMA_LIMIT_EXCEEDED` for being too large, and `N = 186` is the largest `^.{1,N}$` that fits, because `.` is rewritten to a class that excludes the four line terminators; `^[\p{L}\p{N}_-]{1,64}$` needs about 3 MiB and is refused. A refused pattern is safe: an imported operation then goes without validation, and `maxLength` bounds a length at no cost. Item L1 is answered by these measurements.

## 6. Configuration shape, checks and codes

Added to `contracts/config/native-v1alpha1.schema.json`, the serde model, `structure.rs`, `compile.rs`, the TypeScript contract types and the generated console validator. Every field is optional. Without them a document behaves as before. The version stays `gateway.example.org/v1alpha1`. An older `gatewayd` refuses the new keys (`UNKNOWN_FIELD`).

**What each layer checks.** The JSON Schema file constrains **shape only**: field names, types, ranges, and that `schemas[].schema` is an object. The subset and its caps are checked in Rust only (`gateway-config` calling `gateway-schema`). So the console's generated validator can accept a document that `gatewayd check` later rejects; the console always shows the Rust problems (§9). No TypeScript validator or importer exists.

**Crate direction.** `gateway-schema` (pure; depends on `serde_json` and `regex`) is used by `gateway-config` (so `check` compiles the schemas and their regexes, not only prepare), by `gateway-runtime` (validation) and by `apps/gatewayd` (importer). It has no I/O.

```text
spec.schemas[]            id, schema, origin?
spec.limits.validation    max_body_bytes?, max_depth?, max_steps?, timeout_ms?,
                          read_timeout_ms?, buffer_bytes?
spec.routes[].request_validation
                          schema_id, content_types?, body?, max_body_bytes?,
                          max_concurrent?, on_stream?
```

| Field | Rule |
|---|---|
| `schemas[].id` | Same id pattern as other ids. Unique (`DUPLICATE_ID`). |
| `schemas[].schema` | A JSON object in the §5.2 subset, within the §5.3 compiler limits. |
| `schemas[].origin` | Optional provenance: `source` (`openapi`), `document_sha256` (64 hex), `openapi_version`, `pointer` (RFC 6901 into the source document, at most 256 bytes). Never read by the runtime. Never carries titles, URLs or file names. |
| `request_validation.schema_id` | Must name an existing schema (`UNKNOWN_REFERENCE`). |
| `request_validation.content_types` | Default `["application/json"]`. At most 4. Each is `application/json` or `application/<token>+json`, lowercase, and the token must not equal or start with `grpc` (the runtime treats `application/grpc*` as gRPC). Anything else is `INVALID_VALUE`. |
| `request_validation.body` | `required` (default) or `optional`. |
| `request_validation.max_body_bytes` | 1 to 65,536. The effective cap is the smallest of this value, `limits.validation.max_body_bytes`, the route's `max_body_bytes` and the global `limits.max_body_bytes`. There is no special case for 0: a route value of 0 gives 413 for any body, as today. A route limit above the validation cap does not raise it. |
| `request_validation.max_concurrent` | Requests of this route that may hold a body buffer at once. Default 16, range 1 to 256. |
| `request_validation.on_stream` | `reject` (default) or `bypass`. The importer always writes it. |
| `limits.validation.max_body_bytes` | Default 65,536; range 1 to 65,536 (D12). |
| `limits.validation.max_depth` | Instance depth. Default 32; range 1 to 64. |
| `limits.validation.max_steps` | Per request. Default 100,000; range 1,000 to 1,000,000. |
| `limits.validation.timeout_ms` | Validation compute after the body is complete. Default 50; range 1 to 1,000. |
| `limits.validation.read_timeout_ms` | Wall-clock time to collect the whole body. Default 5,000; range 100 to 30,000. |
| `limits.validation.buffer_bytes` | Memory reserved for validated bodies at once, all routes together. Default 16 MiB; range 128 KiB to 256 MiB (§8.1). |

All defaults are safety caps, not performance claims (§12).

**Warnings** (through the `check` warning channel, which E5b1 extends beyond unresolved references): `SCHEMA_UNREFERENCED` (a schema no route uses) and `VALIDATION_UNPROTECTED` (a validated route that binds no authentication policy and no rate limit).

**Prepare.** `Snapshot::prepare` compiles every referenced schema into an immutable structure (the regexes are already known to compile, because `check` and reload run the same compile). A failure refuses the reload or managed apply with the problem pointer; the running generation is untouched. The compiled schemas are stateless and shared with the snapshot. Nothing carries over on reload and there is no `state_reset` event.

**Capability.** One new capability name, `request_validation`, is added to `CAPABILITIES` (the list is also being extended by other work, so no count is fixed here). The control plane derives it as required when any route has a `request_validation` object or `spec.schemas` is non-empty. Until E5b2 lands, `unavailable_capabilities` refuses these fields with `CAPABILITY_UNAVAILABLE`, so E5b1 can merge without a document ever looking protected. The importer is not a gateway capability; the console learns support by `import --help` (§9).

### 6.1 Stable codes

| Code | Raised by | Meaning |
|---|---|---|
| `SCHEMA_INVALID`, `SCHEMA_UNSUPPORTED_KEYWORD`, `SCHEMA_REF_UNRESOLVED`, `SCHEMA_REF_EXTERNAL`, `SCHEMA_REF_CYCLE`, `SCHEMA_LIMIT_EXCEEDED`, `SCHEMA_PATTERN_INVALID` | `check`, reload, managed apply | A schema in `spec.schemas` is not valid for the subset. Pointer below `/spec/schemas/N/`. |
| `SCHEMA_UNREFERENCED`, `VALIDATION_UNPROTECTED` | `check` (warning) | See above. |
| `CAPABILITY_UNAVAILABLE` | `serve`, reload (E5b1 only) | The build does not enforce validation yet. |
| `OPENAPI_VERSION_UNSUPPORTED`, `OPENAPI_TOO_LARGE`, `OPENAPI_TOO_DEEP`, `OPENAPI_TIMEOUT`, `DUPLICATE_KEY` | importer (whole file) | The file is rejected, exit 1. |
| `OPENAPI_REF_EXTERNAL`, `OPENAPI_REF_UNRESOLVED`, `OPENAPI_REF_CYCLE`, `OPENAPI_REF_LIMIT`, `OPENAPI_KEYWORD_UNSUPPORTED`, `OPENAPI_CONTENT_TYPE_UNSUPPORTED`, `OPENAPI_SCHEMA_EMPTY`, `OPENAPI_OUTPUT_TOO_LARGE` | importer (per operation) | The operation imports without validation or is skipped. |
| `OPENAPI_PATH_TEMPLATE`, `OPENAPI_PATH_TEMPLATE_TOO_BROAD`, `OPENAPI_METHOD_UNSUPPORTED`, `OPENAPI_ID_CONFLICT`, `OPENAPI_DUPLICATE_ROUTE` | importer (per operation) | The operation is skipped, or imported as a broad route without validation. |
| `OPENAPI_NULLABLE_NO_TYPE`, `OPENAPI_REF_SIBLINGS_IGNORED`, `FORMAT_NOT_ENFORCED`, `ANNOTATION_NOT_ENFORCED`, `PATTERN_UNICODE_CLASS` | importer (warning) | Reported, nothing is dropped silently. |
| `OPENAPI_HOST_REQUIRED` | importer (usage, exit 2) | No host can be determined (§7). |
| `request_schema_violation`, `request_body_malformed`, `request_body_required`, `unsupported_media_type`, `request_validation_budget`, `request_validation_stream_rejected`, `request_body_timeout`, `validation_busy`, `body_too_large` | runtime response `code` | See §8.5. |

Messages never contain values from the document or the body.

## 7. The importer: `gatewayd import openapi`

```text
gatewayd import openapi --spec FILE --base FILE --listener ID --backend ID
        --host NAME [--host NAME]... [--path-prefix /p] [--include-templated]
        [--max-bytes N] [--timeout-ms N] --document-out FILE [--output json|text]
```

- `--spec` is a regular file, read with a byte cap. No stdin, no URL, no directory.
- `--base` is **required**: the document to merge into (the console passes the current draft). `--listener` and `--backend` must exist in it.
- `--host` is required at least once. Without one the command exits 2 with `OPENAPI_HOST_REQUIRED`. The importer does not guess a host from the spec or from the base.
- `--document-out` is the file the merged document is written to (0600, created exclusively). The console puts it in its private temp directory. The merged document never goes through stdout, so the console's 1 MiB output cap on the child's stdout is enough for the report.
- Stdout (JSON):

```text
{ "valid": bool,                  // the merged document passed the Rust compile check
  "added": { "routes": [ids], "schemas": [ids] },
  "report": {
    "source": { "sha256", "bytes", "openapi_version" },
    "operations": [ { "operation": "POST /orders", "pointer": "#/paths/...",
                      "route_id": "...", "status": "imported" | "imported_without_validation" | "skipped",
                      "codes": [ { "code", "pointer", "keyword"? } ] } ],
    "not_imported": { "parameters": N, "security": N, ... },
    "ignored_annotations": N, "truncated": N,
    "limits": { "bytes", "refs", "nodes", "elapsed_ms" } },
  "problems": [ ... ] }           // compile errors of the merged document, same shape as `check`
```

- The report has **no free text from the spec**. Each entry has a stable `code`, a pointer into the spec, and for unsupported keywords the keyword name. Every document-derived string (pointer segments, keyword names) is cut at 128 bytes, has control characters replaced, and counts against the entry caps of §5.3 (20 per operation, 500 total, then a `truncated` count). The title of the spec is not reported.
- Exit codes follow `exit.rs`: 0 a draft was produced and passed the check (warnings allowed); 1 the spec was rejected or the merged document fails the check; 2 usage; 3 I/O.

**Whole-file rejection** (nothing imported, no document written): not JSON, duplicate keys, version unsupported, any file cap exceeded, time out. **Per-operation outcome** (the rest imported): an unsupported keyword, an external or cyclic ref, a non-JSON body, a template, or a document that would exceed the schema caps turns that operation into `imported_without_validation` or `skipped`. The report always says which and why.

**Mapping.**

| OpenAPI | Draft |
|---|---|
| Operation with a literal path | One route: one `Exact` match on `<prefix><path>`, the one method, `action` forward with one `backend_refs` entry (`--backend`, weight 1), `hostnames` from `--host`, empty `policy_ids` and `plugin_ids`. One route per operation, so a schema maps to exactly one route. |
| Operation with a path template | Skipped by default (`OPENAPI_PATH_TEMPLATE`). With `--include-templated`: one `PathPrefix` route on the literal part before the first `{`, the one method, **no** `request_validation`, listed as "wider than the operation" with the paths it also reaches. A prefix with no literal segment, or under 2 literal characters, is refused (`OPENAPI_PATH_TEMPLATE_TOO_BROAD`). |
| Two operations that give the same host, `Exact` path and method (for example `/a` and `/a/`) | The second is skipped (`OPENAPI_DUPLICATE_ROUTE`). |
| `requestBody` with a supported JSON schema | One entry in `spec.schemas` (`origin` filled) and `request_validation` on the route: `schema_id`, `content_types` from the operation's JSON media types, `body` from `requestBody.required`, `on_stream: reject`. Identical schemas (same canonical bytes) share one entry. |
| `servers[0].url` | Only its **path** becomes the default `--path-prefix` when the flag is absent. Host, scheme and variables are ignored and reported; a URL with a variable in its path (for example `{basePath}`) or a relative URL that is not a path is ignored and reported. |

**Shared components.** Each emitted schema is self-contained: the components it uses are copied into its own `$defs`. Identical schemas are shared, but different schemas that share a large component each carry a copy. The copies are bounded by the per-schema and total size caps (§5.3). When a schema would not fit, that operation becomes `imported_without_validation` with `OPENAPI_OUTPUT_TOO_LARGE`, in spec order, never a partial schema. Cross-entry references (`$ref` to another schema entry) would remove the duplication and are a possible later revision of the subset.

Route ids: from `operationId` when it fits the id pattern after lowercasing and replacing other characters with `-`, otherwise a `<method>-<path>` slug. Length is cut to 62 characters with a 6-hex suffix of the operation pointer's SHA-256. The same input always gives the same ids.

**Merge.** Add-only (D11). An id that already exists in the base becomes `OPENAPI_ID_CONFLICT` on that operation, which is then skipped. The base is changed only by appending to `routes` and `schemas` (creating `schemas` if needed).

**Provenance.** Three places: `schemas[].origin` in the draft (travels with the config), the report (shown in the console), and an audit entry in the console log with the source hash, counts and the user. The spec file itself is not stored.

**Never done:** following any reference outside the file, network access, running or evaluating any content, copying descriptions, examples or defaults, using a spec string as a backend address or host, logging the spec's contents.

## 8. Request validation in the data plane

### 8.1 Holding the body: what Pingora 0.9.1 allows

The requirement: **no byte of the request, head included, reaches the upstream before validation passes.** The sources show what each way of meeting it needs.

Facts, from the Pingora sources:

1. `request_filter` runs before any upstream work. `pingora-proxy` calls `request_filter` (`lib.rs:1189`) and only afterwards `proxy_to_upstream` (`lib.rs:410`), which calls `upstream_peer`. The gateway's own `upstream_peer` picks an endpoint and takes the health ticket (`proxy.rs:404-481`). So a body read inside `request_filter` touches no upstream, takes no ticket and pins no connection.
2. `request_body_filter` runs after the upstream head is sent. In `proxy_h1.rs` the head is written at line 122, the duplex loop follows, and the filter is called from `send_body_to_pipe` (lines 1039 to 1045). Holding chunks in `request_body_filter` therefore breaks the requirement and keeps an upstream connection open while a slow client trickles. It is rejected.
3. After the gateway reads the whole body in `request_filter`, Pingora treats the downstream body as done: `DownstreamStateMachine::new(session.is_body_done())` starts finished (`proxy_h1.rs:481`; `proxy_h2.rs:527`), so the loop never reads again and **nothing is sent unless a replay happens**. The only replay is the retry buffer: `proxy_h1.rs:483-498` sends `get_retry_buffer()` through `request_body_filter` once (or an empty body when `is_body_empty()`, which is true only for a framing-empty body: `v1/body.rs:369`), and `proxy_h2.rs:530` does the same. Pingora's own test reads a body this way (`pingora-proxy lib.rs:2008-2016`).
4. The retry buffer is a fixed 64 KiB buffer (`BODY_BUF_LIMIT`, `pingora-core v1/common.rs:32` and `v2/server.rs:49`). It must be enabled **before** the body is read (`enable_retry_buffering`, `v1/server.rs:1161`; Pingora itself enables it later, `proxy_h1.rs:145`, which is too late). Past 64 KiB the buffer is released and `get_retry_buffer()` returns `None` (`body_buffer.rs`, `v1/server.rs:1167-1173`). The body was consumed, so the upstream would get a head with a length and no body.

Options for the mechanism:

| Route | Verdict |
|---|---|
| 1. Read in `request_filter` with retry buffering on; let Pingora replay the buffer | Works up to 64 KiB. No change to Pingora. |
| 2. Read in `request_filter` into the gateway's own buffer, retry buffering off, and hand the bytes over in `request_body_filter` when the downstream body is reported done | **Does not hold.** With retry buffering off, `get_retry_buffer()` is `None` and `is_body_empty()` is false for a body that was read, so `request_body_filter` is never called after the read (facts 3 and 4). The own buffer has no way into the upstream. It can replace the replayed chunk only when a replay happens, which needs the 64 KiB buffer anyway, so it adds a copy and no capacity. |
| 3. Hold chunks in `request_body_filter` | Rejected (fact 2). |
| 4. Patch or fork Pingora to make the buffer limit larger | Larger bodies; ongoing maintenance of a patched engine (D12, option B). |

**Decision:** route 1. The cap of every validated body is therefore 65,536 bytes (D12). A guard after the read checks `retry_buffer_truncated()` and answers 500 `internal_error` rather than ever forwarding without the body (a Pingora upgrade that changed the constant or behaviour fails loudly). A unit test reads a 65,537-byte body through the same mechanism and asserts the buffer is truncated.

Cost per held body: the gateway's own contiguous copy (needed to parse), Pingora's fixed buffer, and the clone that `get_retry_buffer()` makes when replaying. The gateway's copy is freed before the upstream is contacted, so at most **two** copies exist at once. `buffer_bytes` is charged **twice** the reserved length.

**Steps, in order:**

1. Routing, `ip_access`, preflight, filters, JWT, rate limit, plugins (unchanged). Validation runs after these, so an unauthenticated or throttled client never makes the gateway buffer a body.
2. If the route has `request_validation`: classify the request (§8.4); check the declared `Content-Length` against the effective cap (413 before reading); check `Content-Type`, `Content-Encoding` and `Expect` (§8.2).
3. Reserve memory: take a per-route slot (`max_concurrent`) and reserve **twice the declared length** (chunked: twice the cap) from `buffer_bytes`. If either is not available, answer 503 `validation_busy` with `Retry-After: 1`. Both are released by a drop guard on every exit.
4. Enable retry buffering, then read the whole body inside **one wall-clock timeout of `read_timeout_ms`** around the entire loop (not a per-read timeout, and not derived from the route deadline), for every request on a validated route **whatever `ctx.stream` says**. A stream-class request (§8.4) has no total deadline and a 300 s per-read timeout today, so a slow-body client could otherwise add one header to defeat the limit. On timeout answer 408 `request_body_timeout`. The session read timeout set for streams is not relied on during this phase.
5. Parse, check depth and duplicate keys, run the validator under `max_steps` and `timeout_ms`.
6. On success return to Pingora, which replays the same bytes. On failure answer and close. The upstream sees nothing.

For a validated request that is also stream-class, the `streams` gauge, `stream_idle_ms` and the response-side timeouts apply from the moment the body is complete; the buffering phase uses only `read_timeout_ms`.

**Budget ownership.** The reservation pool and the per-route counters are owned by the runtime next to `in_flight`, not by a snapshot, so overlapping generations after a reload share one pool. A reload that changes `buffer_bytes` or `max_concurrent` changes the limit that new reservations are checked against; reservations already held are not revoked.

**Order against the response cache.** The cache decision runs after `request_filter` (E4 §4.2) and bypasses any request with a body (`request_body`). A validated request that carries a body is read in `request_filter`, so it always bypasses the cache with that reason. A route may have both `response_cache` and `request_validation`; a GET with a body is validated, then bypasses. Plugins and the cache are separate features and unaffected.

The existing retry rule (ADR-019: retry only bodyless requests) is not changed. A buffered body is never retried.

### 8.2 Content type, encoding, `Expect`, body presence

- The media type is parsed (parameters ignored, case-insensitive). It must be in `content_types`, else 415 `unsupported_media_type`. A `charset` parameter other than `utf-8` is 415.
- `Content-Encoding` must be absent or `identity`, else 415 (the gateway never decompresses).
- **Body presence** is Pingora's own answer (`is_body_empty()`), not a header test, so HTTP/2 requests with DATA frames and no length header count. A body on a method that normally has none (for example GET) is still validated: the upstream may read it. With `body: required` a missing body is 400 `request_body_required`; with `optional` it passes.
- **`Expect: 100-continue`.** Pingora's proxy path never sends `100 Continue` itself; `write_continue_response` exists on the downstream session (`pingora-core protocols/http/server.rs:767`) but the proxy does not call it, and an upstream's own 100 would be forwarded. With the body read before the upstream is contacted, a client waiting for the 100 would stall. On a validated route: after every header check passes, including the declared length against the cap, the gateway writes `100 Continue` itself; it removes `Expect` from the upstream request (in `upstream_request_filter`) so the upstream does not send a second 100; any `Expect` value other than `100-continue` is 417; a rejection sends the final status and never a 100. For HTTP/2 there is no `Expect` handshake and the body arrives as DATA frames under the same cap and read timeout.

### 8.3 Strict parsing

The gateway validates what it parsed and forwards the original bytes. Any difference between its parser and the backend's is a bypass, so parsing is strict (RFC 8259, UTF-8, no BOM):

- Duplicate object keys are rejected (400 `request_body_malformed`). The existing scanner is reused, but its pointer is built from the client's keys and is **discarded**: neither the response nor the log carries it.
- Trailing data after the value, `NaN`/`Infinity`, comments, lone surrogate escapes and invalid UTF-8 are rejected.
- Depth beyond `max_depth` is rejected by a byte pre-scan before the tree is built.
- Numbers keep their text until compared; `integer` accepts `1.0`; comparisons use 64-bit floats. Integers beyond 2^53 are compared approximately. This is a documented limit.

### 8.4 Stream and upgrade requests

`on_stream` is the explicit per-route setting the plan asks for. It refines the existing `streams` capability (the gateway already forwards streams): a validated route never lets a stream through unchecked unless the operator wrote `bypass`.

| Request | `on_stream: reject` (default) | `on_stream: bypass` |
|---|---|---|
| `Upgrade: websocket` | 400 `request_validation_stream_rejected` | Forwarded unvalidated. Counted as `bypassed_stream`. |
| `Content-Type` starting with `application/grpc` (including `application/grpc+json`, `application/grpc-web`) | 400 `request_validation_stream_rejected`, checked before the content-type rule | Forwarded unvalidated. Counted. |
| `Accept: text/event-stream` with a JSON body | Validated like any request. Only the response is a stream. | Same. |
| `Accept: text/event-stream` with no body | Follows `body` | Same. |
| Any other `Upgrade` value, HTTP/2 extended CONNECT | Not detected as a stream by the existing rule; treated as an ordinary request on a validated route (and refused by the content-type rule if it has no JSON content type) | Same |

`bypass` is logged and counted on every request.

### 8.5 Responses

All use the existing gateway error shape. The schema-violation response adds two fields, which needs a new response path next to `respond_with` (E5b2). All carry the route's CORS headers, `cache-control: no-store`, `x-request-id`, and the connection is not reused.

| Case | Status | `code` |
|---|---|---|
| Body over the cap (declared or counted) | 413 | `body_too_large` (existing) |
| Content type or encoding not allowed | 415 | `unsupported_media_type` |
| `Expect` other than `100-continue` | 417 | `expectation_failed` |
| Body required and absent | 400 | `request_body_required` |
| Not valid JSON, duplicate key, too deep | 400 | `request_body_malformed` (no pointer) |
| Schema violation | 422 | `request_schema_violation` plus `keyword` and `pointer` |
| Step or time budget exceeded | 422 | `request_validation_budget` |
| Stream rejected | 400 | `request_validation_stream_rejected` |
| Body not complete within `read_timeout_ms` | 408 | `request_body_timeout` |
| Route share or `buffer_bytes` exhausted | 503 | `validation_busy`, with `Retry-After: 1` |

**Safe pointer.** `keyword` is one name from the closed subset list, or `false`. `pointer` is an RFC 6901 pointer into the **request body**, built only from array indexes and from property names that the schema itself declares. A violation inside an undeclared property is reported at the parent object, with the keyword `additionalProperties`. For a failed combinator it is the node of the combinator (§5.2). For `required` it is the object; the missing name is not returned. The pointer is cut at 256 bytes, between two segments, so that it stays a valid pointer. A boolean `false` schema reports the keyword `false` (the one name of the closed list that is not a schema keyword) and the pointer of the instance node. (Decided while building E5a, 2026-12-29.) Values, messages from the body and schema locations are never sent. The same keyword and pointer go to the access log.

### 8.6 Observability

| Item | Detail |
|---|---|
| Metric `gatewayd_request_validation_total{route,outcome}` | `outcome` is one of `passed`, `schema_violation`, `malformed`, `required_missing`, `unsupported_media_type`, `expectation_failed`, `too_large`, `read_timeout`, `budget`, `busy`, `stream_rejected`, `bypassed_stream`, `not_required`. Uses the shared slot budget and `_other` overflow and is pruned with the route label, like E1. The `budget` outcome lets operators see a cap that is too tight. |
| Gauge `gatewayd_request_validation_buffered_bytes` | Bytes reserved now. |
| Access log (schema 1, additive) | `validation` (the outcome), `validation_body_bytes` (bytes read, so caps can be sized), and on a schema violation `validation_keyword` and `validation_pointer`. Present only on routes with `request_validation`. Bodies and values are never logged. |
| `gatewayd explain` | Shows `request_validation` of the selected route (schema id, content types, effective cap). With `--body-file FILE` (at most 64 KiB) and the content type taken from `--header`, it runs the same validator on a sample body and prints the §8.5 outcome. No network, no upstream. Plan box 4 needs this so route/schema mismatch can be tested without a live gateway. |

## 9. Consoles

**Local console (E5d).** New API under `/api/console`, behind the existing session and CSRF rules:

| Call | Result |
|---|---|
| `POST /api/console/import/openapi` | Body: the spec file (at most 8 MiB, the importer hard maximum, and within the console's request limits) and options (`listener`, `backend`, `hosts`, `path_prefix`, `include_templated`). The server writes the spec to a private temp file, runs `gatewayd import openapi --base <current draft> --document-out <temp>` with a longer timeout than `check` (10 s) and the same stdout cap and cleanup rules, reads the merged document (at most the 4 MiB draft cap), and returns `{report, valid, problems, changes, document}`. `changes` is the existing pointer diff from the current draft to the merged document, cut at 500 entries with a `truncated` count. **Nothing is stored.** |
| `PUT /api/console/draft` (existing) | The console sends the merged document with the `If-Match` version it started from. A concurrent edit gives the usual 412. This is the only way the draft changes. |

Support is detected by running `gatewayd import --help` once at start: success means the command exists. A usage exit (2) on a real import is a bad flag and is reported as such; it does not mean "unsupported". If the command is absent the API answers 501 `import_unsupported` and the console hides the panel.

UI (part of E5d): an "Import OpenAPI" panel on the Routes page. Steps: choose file, choose listener and backend and enter hosts, run, then review. The review shows a table of operations (status, code, spec pointer), warnings grouped by code ("not enforced", "unsupported", "wider than the operation"), the Rust check result and the diff list. Then **Add to draft** or **Discard**. All spec-derived text is rendered as plain text, never as markup, and follows the console's i18n rules. A route with validation gets a badge in the route table, and the route editor gains the `request_validation` form (schema picker, content types, body, `on_stream`, `max_concurrent`) and a read-only schema viewer. Apply, rollback and the restart check work unchanged, because the new fields are hot. There is no "test a body" panel in this milestone; `explain --body-file` is available through the console's explain call only if a later change raises its 64 KiB request cap and adds a content-type field.

**Managed console (U3m-b editor).** The new fields are ordinary document fields, so editor, validate (`gatewayd check` in the control plane), diff and publish work once the control plane's `gatewayd` and the TypeScript contract know them. The control plane derives `request_validation` as a required capability, so a node without it NACKs permanently before enabling anything (the C2/C3 rule) and a canary stops. There is no import in the managed console in E5a to E5d. Operators run the CLI and paste the result. A one-click import is the optional part of E5e.

## 10. Failure behaviour

| Failure | Behaviour |
|---|---|
| Hostile or oversized spec | Whole-file rejection with a code. Exit 1. No document written. |
| Unsupported part of one operation | Operation imported without validation or skipped, named in the report. Never silently weaker. |
| Importer exceeds time | `OPENAPI_TIMEOUT`, exit 1. The console also kills the child at its own timeout. |
| Merged document too large for the caps | Per-operation `OPENAPI_OUTPUT_TOO_LARGE`; never a partial schema, never a document over the file caps. |
| Schema invalid at `check` or reload | Refused with the pointer. The running generation is unchanged. |
| Schema compile fails on a managed node | NACK with the problem; the rollout stops at the canary like any invalid config. |
| Validator budget hit | 422 `request_validation_budget`. Never "pass". |
| Buffer pool or route share empty | 503 `validation_busy`. Never "skip validation". |
| Replay buffer truncated or any other internal error | 500 `internal_error`, counted. Never forwarded without the body or unvalidated. The validator has no panics by design and is tested with generated hostile input. |
| Outage | There is no external dependency. A schema changes only with a configuration revision. Freshness is the freshness of that revision (C3 staleness rules apply unchanged). |
| Reload during a request | The request keeps its pinned snapshot, including its compiled schema. |

## 11. Threats

| Threat | Control |
|---|---|
| Hostile spec: deep nesting, huge file, ref explosion, cycles | Byte and depth pre-scan, ref count, chain length, expanded node cap, time cap, cycles rejected, all with named codes (§5.3). |
| Spec tries to make the tool fetch `file://`, `http://169.254.x.x`, other files | Non-local `$ref` is never followed or opened. No network code in the importer. Tested with a listener that fails the test on any connection. |
| Hostile regex | Linear-time engine; length, count, compiled-size and DFA-cache caps; cap on the matched string; look-around and back-references rejected. |
| Hostile file floods the report | Entry caps, 128-byte cut and control-character replacement of every document-derived string. |
| Spec text injected into the console | Spec strings are never rendered as HTML. No title is reported. Descriptions and examples are not copied. |
| Secrets or personal data in examples and defaults | Dropped at import. Never written to the draft, report or log. |
| Spec chooses a backend or host | Never. Backend and hosts come from the operator. Server hosts are ignored. |
| Spec widens exposure through templates | Templated operations are skipped by default; with the flag they are listed as wider than the operation; root or near-root prefixes are refused. |
| Spec overwrites a live route | Add-only merge. Conflicts skip the operation. The draft still needs validate, diff and apply. |
| Route/schema mismatch | One route per operation; templated routes never get validation; unknown `schema_id` is a check error; every operation's outcome is reported. |
| Parser differential (duplicate keys, big numbers, odd Unicode) | Strict parse, duplicates rejected, the validated bytes are the forwarded bytes, numeric limit documented. |
| Method override or content-type games | Validation binds to the method and content type the gateway sees. Other media types get 415. A backend that honours `X-HTTP-Method-Override` can see a different method; documented. |
| Memory exhaustion by many concurrent validated bodies | Per-route `max_concurrent`, global `buffer_bytes` (charged twice per body), 64 KiB cap, 503 when full. `check` warns when a validated route has no authentication and no rate limit (`VALIDATION_UNPROTECTED`), because nothing then sits in front of buffering. |
| One route starving others | The per-route share. 256 slow clients on one route fill only that route's share. |
| Slow body (slowloris), including with an SSE `Accept` header | One wall-clock `read_timeout_ms` over the whole read, independent of stream detection. 408. |
| CPU exhaustion by a crafted body | Depth pre-scan, `max_steps`, `timeout_ms`, first violation only. |
| Error response leaks schema or client text | Closed keyword list, pointer from declared names and indexes only, combinator reported at the combinator, missing names not returned, 256-byte cap, no values. |
| Log injection through pointers | Pointers contain only declared names and digits, JSON-escaped in logs. |
| Validation mistaken for a security boundary | Documented in OPERATIONS: it reduces malformed traffic and does not replace backend validation. |
| Bypass through streams | Explicit table (§8.4), `reject` by default, `bypass` logged and counted. |

## 12. Resource limits and performance (NFR-12)

| Resource | Bound |
|---|---|
| Importer memory | Input cap times a small constant for the parsed tree, plus the expanded node cap. The constant is measured once during E5c and recorded, not assumed. |
| Importer time | `--timeout-ms`, default 2 s. |
| Gateway memory for validation | At most `buffer_bytes` reserved (twice the body per request), plus the compiled schemas (at most 1 MiB of source). Isolation between routes: `max_concurrent` per route. |
| Gateway CPU per request | `max_steps` and `timeout_ms`. |
| Body size | 64 KiB (§8.1). |
| Connections and tasks | No new tasks or threads. Validation runs inline on the request task; compute is bounded and short. If a spike (P3) shows an event-loop stall risk, validation moves to a bounded blocking pool in the same slice. |

Performance is not measured in this milestone. No throughput, latency or memory figure is part of this spec. The NFR-12 profile for E5 is recorded as "not measured" in the acceptance matrix. The caps above are what make the behaviour safe without a measurement. `validation_body_bytes` in the access log and the `budget` outcome let operators size the caps from real traffic.

## 13. Testing

| Plan box 4 item | Tests |
|---|---|
| Recursive refs | Unit and importer: self-cycle, mutual cycle, cycle through `allOf`, cycle in `$defs`; each gives `SCHEMA_REF_CYCLE`/`OPENAPI_REF_CYCLE`, no hang, no stack overflow. Diamond ref blow-up hits the node cap. |
| External refs | Importer: `http://`, `https://`, `file:`, relative file, URN, `$id` and `$anchor` forms: rejected, never opened. The test uses a local listener that fails the test on any connection, on every platform; a closed network namespace is an extra on Linux. Config check: external `$ref` in `spec.schemas` is `SCHEMA_REF_EXTERNAL`. |
| Hostile regex | `(a+)+$`, nested quantifiers, huge repeats, look-around, back-references, over-long pattern, compiled-size blow-up, too many patterns, a string longer than the pattern input cap: rejected at compile, or run in linear time under the step budget. A timing guard asserts a bounded duration on a long input. |
| Malformed payload | Truncated JSON, duplicate keys (and no pointer in the response), BOM, trailing data, `NaN`, lone surrogate, invalid UTF-8, depth bomb, big numbers, wrong content type, `Content-Encoding: gzip`, chunked and `Content-Length` bodies, HTTP/2 with and without DATA frames, empty body with `required` and `optional`. |
| Memory cap | Body at 65,535, 65,536 and 65,537 bytes (declared and chunked); route `max_body_bytes: 0` (413 with a body, pass without); many concurrent bodies against a small `buffer_bytes` and a small `max_concurrent` give 503 and the gauge returns to 0; no reservation is held after a client disconnect, a timeout or a reload; slow body with and without `Accept: text/event-stream`. |
| Route/schema mismatch | Templated path is skipped by default and imports without validation with the flag; a prefix route never gets a body schema; two operations with different schemas on one path stay on separate routes; unknown `schema_id`; a schema used by no route gives the warning; `explain --body-file` agrees with the live gateway for the same route. |

Other tests:

- **Pingora mechanism (first step of E5b2):** each claim of §8.1 is proven by a test before the rest is built: a body read in `request_filter` with retry buffering on is replayed exactly once, byte for byte, for `Content-Length`, chunked, HTTP/2 downstream to HTTP/1 and HTTP/2 upstream; the upstream records **zero connections and zero bytes** for a rejected request; a 65,537-byte body truncates the buffer and the guard answers 500. The test pins the engine limit so an upgrade fails loudly, like the existing engine-context tests.
- **`Expect`:** `Expect: 100-continue` with a rejecting header check (no body arrives, no 100), with a rejecting schema, and with a pass (one 100, the upstream sees no `Expect`); `Expect: something-else` gives 417.
- **Subset conformance:** a corpus under `crates/gateway-schema/tests/` (schema, instance, expected result, keyword, pointer), built from the public JSON Schema test suite for the supported keywords plus our own cases for `additionalProperties`/`allOf` semantics, evaluation order, and the combinator reporting rules (`allOf`, `anyOf`, `oneOf`, `required`). A dev-only differential test runs the corpus through the reference library and fails on any disagreement outside the documented differences. The corpus is not a shared TypeScript vector because no TypeScript code consumes it.
- **Importer golden files:** 3.0 and 3.1 specs with the expected draft, report and exit code: `nullable` with and without `type` and with `enum`, boolean exclusive bounds, `$ref` with siblings in 3.0 and 3.1, `$ref` into `components/requestBodies`, percent-encoded and `~`-escaped refs, a media type with no schema, `discriminator`, mixed media types, many operations at the cap, a spec exactly at each cap and one over, a report that hits the entry caps, shared large components that overflow the total schema cap, `servers` with variables, `/a` and `/a/`, templates that start with a variable.
- **Config contract:** schema, serde and generated TypeScript validator agree on shape (existing parity tests); an older `gatewayd` fixture refuses the new keys; the console accepts a schema that `check` rejects and shows the Rust problem.
- **Streaming:** WebSocket upgrade, gRPC content type (including `application/grpc+json`), SSE with and without a body, other `Upgrade` values, under `reject` and `bypass`, HTTP/1.1 and HTTP/2 downstream.
- **Order:** an unauthenticated request with a large body on a validated route is refused 401 before any body is read; a rate-limited request likewise. A route with `response_cache` and `request_validation`: a GET with a body is validated, then bypasses the cache.
- **Retry ADR-019 tests** pass unchanged. A validated POST is never retried.
- **Console:** API tests for the import endpoint (size cap, temp-file cleanup, child kill on timeout, `import --help` detection, bad flag is not "unsupported", concurrent draft edit gives 412, `changes` truncation); browser tests for the review panel (warnings, diff, add and discard, keyboard and focus); text-only rendering of hostile spec strings.
- **Managed:** capability derivation, NACK on a node without `request_validation`, publish through the editor.
- **Hostile generators:** generated deep, wide and repetitive instances and schemas against the validator, asserting it stays inside the step budget and never panics.

## 14. Delivery: slices and dependency order

```
E5a   ADR + gateway-schema (subset checker, validator, corpus)          first
E5b1  config fields, check rules, prepare compile, capability, refusal  after E5a
E5b2  runtime enforcement, metrics, log, explain --body-file            after E5b1
E5c   gatewayd import openapi                                           after E5b1 (parallel with E5b2)
E5d   local console import flow                                         after E5c
E5e   (optional) YAML input; managed one-click import                   after E5c / E5d
```

| Slice | Content | Gate |
|---|---|---|
| **E5a** | The ADR (§18) is accepted. New crate `gateway-schema`: subset checker with caps, bounded validator, safe pointer, optional `pattern` (last task). Corpus and differential test. No config field and no runtime wiring. | Corpus, hostile-input tests, caps tests. |
| **E5b1** | `spec.schemas`, `request_validation`, `limits.validation` in the JSON Schema file, model, structure, compile (calling `gateway-schema`, so `check` compiles regexes), TypeScript contract and generated validator. `check` warnings (`SCHEMA_UNREFERENCED`, `VALIDATION_UNPROTECTED`) through an extended warning channel. Prepare-time compile. Capability name `request_validation`, control-plane derivation, `fake_node` list. `unavailable_capabilities` refuses the fields (`CAPABILITY_UNAVAILABLE`) until E5b2. Testable without a socket. | Unit and config tests, contract parity, old-node refusal test. |
| **E5b2** | **First step: the mechanism tests of §13 (P1 to P3).** Then the data-plane path (§8), the new response path, per-route share and global reservation, `Expect` handling, metrics, access log, `explain --body-file`, removal of the refusal, README and OPERATIONS. Plan box 3. | Streaming, memory, malformed, order, cache-composition and upstream-sees-nothing tests. |
| **E5c** | `gatewayd import openapi`: reader, caps, rewrites, mapping, merge, report, `--document-out`, exit codes. Golden files. Plan box 2 (CLI part). Needs only the E5b1 config types. | Recursive and external ref tests, caps tests, golden files, no-network test. |
| **E5d** | Local console endpoint and review UI. Audit entry. Diff reuse. Plan box 2 (console part). | Console API and browser tests; accessibility pass for the new panel (the manual NFR-11 check is separate). |
| **E5e** | Only on request: YAML input (D2 rules) and the managed one-click import. | Its own short design note. |

U2 and V1 (done) are the plan's prerequisites. V2/V7 (done) cover enforcement. The importer is in the data-plane binary for packaging reasons only (D6); no code path from `serve` reaches it.

Every slice ends with the README of the component it touches, `docs/OPERATIONS.md` (a "Request validation" section and Known limitations; a slice that changes no operator-visible behaviour, such as E5a, leaves it untouched, because a sentence there would claim something that is not enforced), the plan boxes with evidence, the acceptance rows for FR-39 and NFR-12 (one line each, saying what the slice proves and what it does not), and a whole-branch review.

## 15. Out of scope

OpenAPI export, generated TypeScript/Python clients and the pinned generator pipeline (E11, FR-53; "export" in the plan and the PRD is not part of this milestone). Parameter, header, response and cookie validation. Body transformation, WAF rules (E12). Template path matching. Bodies above 64 KiB. Domain rules, databases, pagination. Remote or file `$ref`. Form, multipart, XML and binary media types. Per-consumer schemas (E8). Automatic apply. Schema registry or versioning beyond the configuration revision. Migration assistants for Traefik and NGINX (FR-82; they share only the "draft plus coverage report" idea).

## 16. Risks and pre-coding verification

Risks:

- Skipped templated operations lower the first-import coverage. The report says so on every such operation, and the flag exists.
- Own validator bugs can accept bad input or reject good input. Mitigation: corpus, differential test, hostile generators, `bypass` and `optional` as operator escape hatches.
- `regex` and ECMA 262 differ (D4). The compiler accepts only the subset both read the same way and rewrites `.`, `\s`, `\d`, `\w` and `\b`; `\p{..}` uses the engine's Unicode tables and carries `PATTERN_UNICODE_CLASS`. The backend stays the authority.
- Buffering whole bodies makes validated routes non-streaming. The 64 KiB cap bounds it; larger uploads are refused on those routes.
- The 64 KiB limit lives in Pingora as a constant. An engine upgrade can change it; the pinned test and the post-read guard make that visible.
- Self-contained schema entries duplicate shared components (§7). Bounded by the caps; may flag large specs.

To verify before coding:

| ID | Item | Why |
|---|---|---|
| P1 | The mechanism claims of §8.1 as tests: retry buffering on, whole body read in `request_filter`, exactly-once replay for `Content-Length`, chunked, HTTP/2 downstream with HTTP/1 and HTTP/2 upstream; zero upstream bytes on rejection; truncation guard. **This is the first step of E5b2**, and no other E5b2 work starts before it passes. | The requirement of §8.1. |
| P2 | `Expect: 100-continue` handling of §8.2: the explicit 100, stripping `Expect` upstream, 417, and no 100 on rejection, for HTTP/1.1. | Avoid a stalled client or a duplicate 100. |
| P3 | Cost of running the validator inline on the request task at the default caps; whether a blocking pool is needed. | Event-loop stalls. |
| P4 | HTTP/2 downstream: body presence by `is_body_empty()` with and without DATA frames; same cap and timeout behaviour. | Parity. |
| L1 | `regex` crate: `size_limit` and `dfa_size_limit` semantics, the error for look-around, linear matching, and per-thread cache memory. | D4, §5.3. |
| L2 | Public JSON Schema test suite: licence and the cases for supported keywords. | Corpus. Answered in E5a (2026-12-29): MIT, files vendored unmodified at commit 5010d028b8ad1ae1cce4ee85e495730cd38f374a with the licence (`crates/gateway-schema/tests/corpus/suite/`). |
| L3 | The reference JSON Schema library as a test oracle: licence, advisories, and that it builds with HTTP and file resolving disabled. Its documentation lists `offline()`, a custom retriever and a regex engine choice; it states no depth or time budget. | D5. Answered in E5a (2026-12-29): `jsonschema =0.68.0 (MIT) with `default-features = false`, in `tools/schema-oracle` (own workspace and `Cargo.lock`, so not in the gateway lock file or any binary); `cargo deny check advisories` reports no advisory for its lock file; CI runs it as the job `Schema oracle`. |
| L4 | OpenAPI 3.0, 3.1 and 3.2 specification text: the exact patch ranges, `nullable`, exclusive bounds, `$ref` siblings and `jsonSchemaDialect` rules, and what 3.2 changes. | §5.1, D1. |
| L5 | The existing duplicate-key scanner on a 2 MiB file and on request bodies (it is written for config). | Reuse. |

## 17. Decisions taken

The owner accepted the decision of each option set in §4 and the points below on 2026-12-28.

| Topic | Decision | Section |
|---|---|---|
| Body cap on a validated route | 64 KiB in v1 | D12, §8.1 |
| Templated operations | Skipped by default; `--include-templated` adds broad prefix routes without validation | D7 |
| Validated route with no authentication or rate limit | Allowed, with the `VALIDATION_UNPROTECTED` warning | D13 |
| Input format | JSON first; YAML only in the optional E5e | D2 |
| OpenAPI versions | 3.0.x and 3.1.x; 2.0 and 3.2 rejected by name | D1 |
| Keyword subset and `format` | Core plus `allOf`, `anyOf`, `oneOf` and `pattern`; `format` reported, not enforced | D3 |
| `discriminator`, `readOnly`, `writeOnly` | Annotations, reported | D3 |
| `pattern` | Included, linear-time engine with the stated limits | D4 |
| `pattern` dialect (2026-12-29) | ECMA 262 with the `u` flag: `.` and `\s`/`\S` as ECMA 262, `\d \w \b` ASCII, only the ECMA-compatible subset accepted, `size_limit` 256 KiB | D4, §5.2 (8), §5.3 |
| Validation library | Own bounded validator; a third-party library only in tests | D5 |
| Where import runs | `gatewayd import openapi`, run by the local console; not in the control plane | D6 |
| Re-import | Add-only | D11 |
| Streams on a validated route | `reject` by default; `bypass` explicit per route | D9 |
| Slices | E5a, E5b1, E5b2, E5c, E5d as in §14; E5e only on request | §14 |

Config shape (D8), rejection status codes (D10), `explain --body-file` and the default numbers are stated in this spec with their alternatives in §4.

## 18. ADR (also added to `docs/adr/DECISIONS.md`)

**ADR-023 — OpenAPI and JSON Schema subset for draft import and request validation (accepted)**

**Status:** accepted on 2026-12-28; item 5 completed by the owner on 2026-12-29. E5a (the `gateway-schema` crate) is implemented; nothing from E5b1 onwards is.

**Context:** E5 (FR-39) needs an importer that turns an OpenAPI file into a configuration draft, and an opt-in check of request bodies in the data plane. Both read input the project does not control. The plan requires the supported subset to be pinned by an ADR before any code, with unsupported input rejected or flagged.

**Decision:**

1. Accepted input: OpenAPI 3.0.x and 3.1.x as one UTF-8 JSON document of at most 2 MiB. Swagger 2.0 and OpenAPI 3.2 are rejected by name. No YAML in E5a to E5d.
2. The importer runs locally as `gatewayd import openapi`. It never follows a reference outside the file, never uses the network, and applies caps on bytes, depth, references, expanded nodes, time and report size. Its result is only a draft merged add-only into the current draft, with provenance, a report and a check by the Rust compiler. Examples, defaults and descriptions are not copied. Templated paths are not imported unless asked.
3. JSON Schema subset v1 (§5.2): `type`, `enum`, `const`, `required`, `properties`, `additionalProperties`, `items`, size and range bounds, `pattern`, `allOf`, `anyOf`, `oneOf`, local `$defs`/`$ref` without cycles. `format`, `discriminator`, `readOnly`, `writeOnly` are reported and not enforced. Any other assertion keyword makes the schema unsupported. Assertions are never dropped silently.
4. Validation is a pure, bounded validator owned by the project (crate `gateway-schema`) with a depth limit, a step budget and a time cap. A third-party JSON Schema library may be used only in tests.
5. `pattern` uses a linear-time regex engine with size limits and follows ECMA 262 with the `u` flag (owner, 2026-12-29): the compiler accepts only the subset both engines read the same way and rewrites it (`.` excludes `\n`, `\r`, U+2028 and U+2029; `\d`, `\w` and `\b` are ASCII; `\s` and `\S` are the ECMA 262 set; `[\b]`, `\cX` and `\0` are supported). Look-around, back-references, inline flags and every other construct outside the subset are `SCHEMA_PATTERN_INVALID`.
6. Validation is opt-in per route through `spec.schemas` and `routes[].request_validation`, compiled at `check` and prepare, run after authentication and rate limit. The body is read before the upstream is contacted and replayed by the proxy engine, so no byte reaches the upstream before it passes. Because the engine's replay buffer holds 64 KiB, validated bodies are capped at 64 KiB. Streams are rejected by default and bypassed only by explicit setting.
7. Rejections use closed keyword names and pointers built only from declared names and array indexes: 422 for a schema violation, 400 for malformed input.

**Alternatives:** YAML first; 3.0 only; a full-draft library at runtime; a backtracking regex engine; a policy kind or inline schemas; an importer in the control plane; replacing live routes on re-import; a template match type; holding chunks after the upstream head; a patched proxy engine for larger bodies. Reasons are in §4 and §8.1.

**Consequences:** the first release supports a small subset and flags the rest. Templated operations are skipped unless asked. Validated routes buffer bodies up to 64 KiB. A document with the new fields needs a node with the `request_validation` capability; older nodes refuse it (`UNKNOWN_FIELD`). Export (E11, FR-53) is outside E5 and reuses this subset's wording. No performance figure is claimed; the E5 budget is recorded as "not measured". **Revisit:** a request for YAML, bodies above 64 KiB, `uniqueItems`/`multipleOf`/`format`, template matching, response validation, or evidence that the subset rejects too many real files.

## 19. Definition of done

Each slice: its tests in §13 pass locally and on the Linux CI targets; the existing suites (`test_proxy.py`, `test_policy.py`, `test_upstream_retry.py`, console and control-plane suites) pass unchanged; every code, metric, log field and capability name matches §6 to §8; README and OPERATIONS state exactly what is enforced and add no new `NOT_ENFORCED` claim; plan boxes and acceptance rows name their evidence; no performance number appears without a recorded measurement; a final whole-branch review is clean.
