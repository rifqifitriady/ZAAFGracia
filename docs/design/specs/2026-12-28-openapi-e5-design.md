# ZAAF Gracia — E5: OpenAPI draft import and request schema validation (M2-extension)

Date: 2026-12-28. Status: **proposed, a draft for the owner to decide on.** Every recommendation below is a proposal until the owner approves it (§17 lists the questions). Nothing here is implemented. Statements about code refer to `main` at 3532837. Statements about libraries come from their public documentation and are listed in §16 as still to be verified before coding.
Builds on: V1 (strict config, `gatewayd check`/`explain`), V2/V7 (runtime limits, access log, metrics), U2 (local console draft/validate/diff flow), E1 (request order, capability names, error shape), C2/C3 (managed capability gate). Sources: `docs/IMPLEMENTATION_PLAN.md` §8 E5, `docs/PRD.md` FR-39, FR-53, NFR-12, `docs/CAPABILITY_GAP_ANALYSIS.md` row S1/S2, `docs/TECHNICAL_DESIGN.md` (E5 paragraph), `docs/ACCEPTANCE_MATRIX.md` rows FR-39, FR-53, NFR-12, `docs/adr/DECISIONS.md`, `crates/gateway-config/src/{model,structure,compile,error,route}.rs`, `crates/gateway-runtime/src/{proxy,limits,capability,snapshot}.rs`, `apps/gatewayd/src/{cli,check,explain,config_file,exit,serve}.rs`, `python/local-console/src/zaaf_console/{gatewayd,drafts,diff,api_console}.py`, `python/control-plane/src/gateway_control/validate.py`, the specs E1 and E2.
Scope: one design, four slices plus one optional slice (§14). **E5a** the pinned subset and a pure schema library. **E5b** opt-in request validation in the data plane. **E5c** the local importer (`gatewayd import openapi`). **E5d** the local console flow. **E5e** (optional, needs an owner decision) YAML input and the managed console. OpenAPI export and client SDKs (FR-53, plan box E11) are out (§15).

## 1. Goals and non-goals

Goals:

1. Read a **local** OpenAPI file and turn it into a **draft**: routes plus request body schemas, with provenance, a review diff and a check by the real Rust compiler. The draft never deploys by itself (FR-39).
2. Let an operator turn on **request body validation per route**. The schema is compiled when a configuration is prepared. The body, depth and time are capped. A rejection carries a safe error pointer (FR-39).
3. Pin the supported OpenAPI and JSON Schema subset in an ADR **before** any code. Input outside the subset is rejected or flagged. It is never interpreted silently (plan E5 box 1).
4. Bounded resources and explicit behaviour for streaming, outage and limits (NFR-12).

Non-goals (statements about this spec, not promises for later):

- No automatic fetch of any remote reference, ever. No `$ref` to another file or URL. No network access at all in the importer.
- No validation of query parameters, headers, cookies or path parameters. Only the request **body**. Parameters are listed in the import report as "not imported".
- No response validation. No body transformation (E12/FR-55).
- No domain validation, no database, no pagination logic, no business rules. The backend stays the authority (FR-39).
- No new route match types. Path templates such as `/orders/{id}` are not added to the routing model (§4, D8).
- No import of security schemes, servers (as backends) or webhooks. The operator chooses the backend.
- No OpenAPI **export**, SDK generation or generator pipeline. That is E11 (FR-53). This spec only keeps its own subset documented so that E11 can reuse the wording.
- No automatic deployment, no auto-apply, no write to the live configuration.

## 2. What exists today

| Fact | Where |
|---|---|
| Native config is strict JSON. Every struct denies unknown fields. Value ranges are checked in a separate pass. Errors are `Problem { code, pointer, message }` with RFC 6901 pointers, and messages never contain document values. | `crates/gateway-config/src/{model,structure,error}.rs` |
| Config file cap: 4 MiB. Duplicate JSON keys are found before parsing (`find_duplicate_key`). | `apps/gatewayd/src/config_file.rs`, `crates/gateway-config/src/duplicate.rs` |
| Routes have `matches[]` with path type `Exact` or `PathPrefix`, methods, optional headers and query. There is no template matching. Precedence is computed by `compile_config`. | `model.rs` (`RouteMatch`, `PathMatchType`), `route.rs` |
| A route has `policy_ids`, `plugin_ids`, `total_timeout_ms`, `max_body_bytes` (0 to 1 GiB) and `filters`. Global `limits.max_body_bytes` also exists. | `model.rs` (`Route`, `Limits`) |
| Body limit at runtime: a declared `Content-Length` over the limit gives 413 `body_too_large` before any upstream I/O. Each chunk is counted in `request_body_filter`. The body is streamed to the upstream chunk by chunk. No body is read, parsed or held by the gateway. | `crates/gateway-runtime/src/proxy.rs` (`request_filter` step 7, `request_body_filter`) |
| Stream detection from the request only: `Upgrade: websocket`, `Content-Type: application/grpc*`, or `Accept: text/event-stream`. A stream gets `stream_idle_ms` instead of the total deadline. | `proxy.rs` (`is_stream_request`) |
| Request order: client IP, route, `ip_access`, preflight, filters, JWT, rate limit, plugins. Plugins see request metadata, not the body. | `proxy.rs` (`request_filter`), E1 §7 |
| Gateway errors are `{code, request_id}` JSON with `cache-control: no-store`, CORS headers when the route has CORS, and keep-alive off. | `proxy.rs` (`respond_with`) |
| `gatewayd check` and `gatewayd explain` (JSON output, exit 0/1/2/3) validate and route-match a file without opening sockets. | `apps/gatewayd/src/{cli,check,explain,exit}.rs` |
| `CAPABILITIES` is a fixed list in `serve.rs` (19 names). A managed node advertises it in `Hello`. The control plane derives `required_capabilities` from the document. `unavailable_capabilities` is the seam that refuses a document asking for something the build cannot enforce. | `serve.rs`, `crates/gateway-runtime/src/capability.rs`, `python/control-plane/.../distributor/capabilities.py` |
| Snapshots are prepared before they become active (`Snapshot::prepare`). A prepare failure rejects a reload or a managed apply without changing the running generation. | `crates/gateway-runtime/src/snapshot.rs`, `reload.rs` |
| Local console: one draft with a version (ETag, `If-Match`), `validate` and `explain` by running `gatewayd` as a bounded child process (temp file 0600, argv list, 5 s timeout, 1 MiB output cap), a JSON-pointer `diff`, audit log. Draft cap 4 MiB. | `python/local-console/src/zaaf_console/{gatewayd,drafts,diff,api_console,audit}.py` |
| Managed console (U3m-b) edits a draft held by the control plane. The control plane validates with its own copy of the `gatewayd check` runner. It has no import step. | `python/control-plane/src/gateway_control/validate.py`, `python/managed-console` |
| Dependencies: `serde_json`, `serde_path_to_error`; `regex` 1 only in `gateway-distribution`. No YAML parser, no JSON Schema library, no OpenAPI crate in `Cargo.lock`. No YAML in the local console. | `Cargo.toml`, `crates/*/Cargo.toml`, `python/local-console/pyproject.toml` |
| TypeScript contract types and a console validator mirror the config. Shared logic is pinned by vectors in `contracts/config/test-vectors/`. | `apps/web-console/src/contract/native-config.ts`, `contracts/config/test-vectors/` |

## 3. Decisions fixed by the plan, and decisions proposed here

Fixed by `docs/IMPLEMENTATION_PLAN.md` E5 and the PRD. They are not up for choice in this spec.

| Fixed | Source |
|---|---|
| The supported OpenAPI and JSON Schema subset is pinned by an ADR before implementation. Unsupported input is rejected or flagged, never silently interpreted. | plan E5 box 1 |
| Import is local. No automatic remote reference fetch. Caps on bytes, depth, reference count and time. | plan E5 box 2, FR-39 |
| Import output is only a draft, with provenance, a review diff and a check by the Rust compiler. It does not deploy. | plan E5 box 2, FR-39 |
| Request validation is opt-in per route. Schemas are compiled at prepare. Body, depth and time are capped. Content type is checked. The error pointer is safe. Streaming is bypassed or rejected explicitly. | plan E5 box 3 |
| Tests cover recursive and external references, hostile regex, malformed payload, memory cap and route/schema mismatch. Domain validation stays in the backend. | plan E5 box 4, FR-39 |
| Export is E11 and out of scope here. | FR-53 |
| Each extension has resource limits, outage and freshness behaviour and its own performance profile before it is active. No benchmark number is inherited. | NFR-12 |
| Project rule: a new field arrives with schema, IR, capability, validator, serializer and tests in one slice. A document must never look protected by something the build does not run. | project rule, `capability.rs` |

Proposed here (each has options in §4 and a question in §17):

| Topic | Recommendation |
|---|---|
| OpenAPI versions | 3.0.x and 3.1.x accepted; 2.0 rejected with a clear code. Both are normalised into one internal subset, "ZAAF request schema subset v1". |
| Input format | JSON only in E5a to E5d. YAML is a separate optional slice (E5e). |
| Validator | A small own validator in a new pure crate, with a step budget. The reference library is used only as a test-time oracle. |
| `pattern` | Supported with the linear-time `regex` engine and hard limits. Separable: it can be dropped before release without changing the rest. |
| `format` | Annotation only in v1. Reported as "not enforced". |
| Where import runs | `gatewayd import openapi` (Rust) plus the local console. Not in the control plane. Managed console later, optional. |
| Config shape | A top-level `spec.schemas` list and a route field `request_validation` that references a schema by id. |
| Path templates | Imported as a broad `PathPrefix` **without** validation, with a warning. No routing change. |
| Streaming | `on_stream: reject` is the default. `bypass` is explicit. SSE `Accept` alone is not a stream for the request body. |
| Errors | 422 for a schema violation, 400 for malformed input. First violation only. The pointer never contains client-chosen text. |

## 4. Open choices, options and recommendations

Each choice states 2 or 3 options, the trade-off and a recommendation. The owner can accept all of them with one answer (§17).

### D1. OpenAPI versions

| Option | Trade-off |
|---|---|
| A. 3.0.x only | Smallest. 3.0 schemas are an old JSON Schema variant (`nullable`, boolean `exclusiveMinimum`). Many real files are 3.0. New files are moving to 3.1, so we would reject them soon. |
| B. **3.0.x and 3.1.x** | The importer converts both into one internal subset. The extra work is a small, well-known rewrite (`nullable`, boolean exclusive bounds, type arrays). The runtime sees one dialect only. |
| C. 3.1.x only | Clean, but rejects most files in use today. |

**Recommendation: B.** Swagger 2.0 is rejected with `OPENAPI_VERSION_UNSUPPORTED` and a hint to convert it. The pinned patch levels are listed in the ADR (3.0.0 to 3.0.4, 3.1.0 to 3.1.2) and checked in §16.

### D2. Input format: JSON, YAML

| Option | Trade-off |
|---|---|
| A. **JSON only** (E5a to E5d), YAML later in E5e | No new parser. Duplicate keys are found with the code the project already has. The native config is JSON-only and the technical design says no silent YAML parser. Real specs are often YAML, so users must convert first. |
| B. YAML through a maintained library, with checks | Convenient. YAML has anchors and aliases (expansion attacks), merge keys, tags, implicit types (`no` becomes false) and duplicate keys. Each needs a rule and a test. The common Rust YAML crate for serde is archived, so the choice of library is itself a decision. |
| C. YAML through a restricted subset parser we write | Safe by construction, but more code to own. |

**Recommendation: A first, then B in the optional E5e** with these rules: anchors, aliases, merge keys, custom tags and multi-document files are rejected; duplicate keys are rejected; scalars keep the JSON meaning; the same byte and depth caps apply before parsing.

### D3. Keyword subset

| Option | Trade-off |
|---|---|
| A. Small core (type, required, properties, additionalProperties, items, enum, const, length/range/size bounds, `$ref`) | Easy to reason about. `allOf`/`oneOf`/`anyOf` are common in real specs, so many schemas would be flagged. |
| B. **Core plus `allOf`, `anyOf`, `oneOf`, `pattern`** (the table in §5.2) | Covers most request bodies. Combinators multiply work, but the step budget bounds it. |
| C. B plus `uniqueItems`, `multipleOf`, `format`, `not`, `if`/`then`/`else`, `patternProperties`, `dependentRequired` | Wider coverage. `uniqueItems` and `multipleOf` have cost and number-precision traps. The others add rarely used semantics that need their own tests and caps. |

**Recommendation: B.** Anything in C is "unsupported, flagged". It can be added in a later ADR revision with its own tests.

### D4. `format`

| Option | Trade-off |
|---|---|
| A. **Annotation only, reported as not enforced** | Honest. Formats differ between libraries and drafts, so enforcing them creates false rejects. |
| B. Enforce a closed small set (`date-time`, `date`, `uuid`, `email`) | More protection. Each needs a precise definition and cross-language test vectors. |
| C. Reject any schema that uses `format` | Safe, but nearly every real schema uses `format`. |

**Recommendation: A.** The report lists each distinct format as `FORMAT_NOT_ENFORCED` once per schema. `int32` and `int64` do not add a range check.

### D5. `pattern` and the regex engine

| Option | Trade-off |
|---|---|
| A. Not supported in v1 (schema flagged) | No regex risk. Many string schemas use `pattern`, so they lose validation. |
| B. **Supported with a linear-time engine** (the `regex` crate, already used in the workspace), pattern length cap, compiled-size cap, count cap, and a cap on the length of the string it runs on | No catastrophic backtracking. The `regex` syntax is not ECMA 262: no look-around, no back-references (these are rejected at compile time with `SCHEMA_PATTERN_INVALID`), and `\d`, `\w`, `\s`, `\b` are Unicode-aware. The import report warns when a pattern uses them. The gateway then accepts slightly more than ECMA would for `\d` and `\w`. The backend stays the authority. |
| C. ECMA-compatible backtracking engine with a backtrack limit | Closest to the spec text. Hostile patterns can still burn CPU up to the limit. A limit hit becomes a reject of a valid request. |

**Recommendation: B**, as the last task of E5a so it can be cut without touching the rest. The same engine and caps run in the importer and in prepare, so a pattern that imports also prepares.

### D6. Library or own validator

| Option | Trade-off |
|---|---|
| A. A JSON Schema library (the maintained `jsonschema` crate, with HTTP and file resolving turned off, `offline`, the `regex` engine) | Full draft coverage and a large test base. The documentation shows no depth or time budget, so the time cap would be a watchdog we cannot interrupt. It brings a larger dependency tree. We would run only a small subset of its keywords, but the rest of the code is still there to audit. Error text and pointers must be filtered to stay safe. |
| B. **Own bounded validator for the subset** in a new pure crate (`gateway-schema`) | About a thousand lines. Deterministic cost: a step counter and a depth counter are in the loop, so the time cap is real. Errors are a closed set of keywords, so nothing from the body can leak. No new runtime dependency except `regex` for D5. The risk is our own bugs. We reduce it with a conformance corpus taken from the public JSON Schema test suite (supported keywords only) and a differential test against the library, **as a dev-dependency only**. |
| C. Library for the importer only, own validator at runtime | Two implementations of the subset can drift. Rejected as a risk. |

**Recommendation: B.** The library is not in the shipped binary. Its licence and advisory status are checked before it is added as a test dependency (§16).

### D7. Where import runs

| Option | Trade-off |
|---|---|
| A. **`gatewayd import openapi` (Rust) used by the local console as a child process** | One implementation of the subset for importer, check and runtime. Reuses the config model, `find_duplicate_key`, caps and the Rust check. The console runs it the same way it runs `check` and `explain`. No YAML or OpenAPI code in Python. |
| B. Importer in Python in the console | Quick to write. A second copy of the subset. The Rust check would still have to run after. |
| C. Importer in the control plane (endpoint) | Gives the managed console a one-click import. It puts hostile-file parsing into the long-running service that holds the secrets and the fleet. Not needed for the goal. |

**Recommendation: A.** The managed console can get the same result without a new service: run the CLI locally, then paste or upload the produced document into the managed editor (U3m-b), which validates it with `gatewayd check` as it does for any draft. A one-click managed import is the optional part of E5e, and it should call the same binary as a bounded child process from a separate worker, not from the request path.

### D8. Path templates (`/orders/{id}`)

The route model matches only `Exact` and `PathPrefix`.

| Option | Trade-off |
|---|---|
| A. **Broad `PathPrefix` on the literal part, no request validation, warning `OPENAPI_PATH_TEMPLATE`** | Keeps routing unchanged. A prefix route is wider than the operation (it also matches `/orders/7/items`), so attaching a body schema would validate the wrong requests. Skipping validation avoids a false reject. The cost: templated operations get routing only. |
| B. Add a template match type to routing | Complete. It changes selection, precedence, explain, rewrite and the console. It is its own milestone and needs its own spec. |
| C. Skip templated operations | Nothing wrong gets imported. Most real APIs have templated paths, so the import would be nearly empty. |

**Recommendation: A**, and write B down as a future item. The report says plainly which operations got no validation and why.

### D9. Config shape

| Option | Trade-off |
|---|---|
| A. **`spec.schemas[]` (id, origin, schema) and `routes[].request_validation` (schema id and options)** | Schemas are stored once and reused. Same pattern as secrets and backends (ids and references). Unknown ids are `UNKNOWN_REFERENCE`. Unused schemas get a warning. The importer can emit schemas and routes separately and diffs read well. |
| B. A new policy kind `request_schema` bound through `policy_ids` | Fits the policy list. Policies run before the body exists in the request order (§8.1), so this kind would be the only policy that runs in a later phase. It also breaks the "one policy of each kind per route" idea used for `jwt` and `cors`. |
| C. Inline schema in the route | Simple. It repeats big schemas, makes diffs noisy and pushes routes over per-route size habits. |

**Recommendation: A.** The route fields and ranges are in §6.

### D10. Streaming behaviour

| Option | Trade-off |
|---|---|
| A. **Per route `on_stream: reject` (default) or `bypass` (explicit)**; upgrade and gRPC requests follow it; an SSE `Accept` alone does not (the request body is still a normal body) | Fail closed by default. The operator who needs a WebSocket route with validation on other methods chooses `bypass` knowingly. |
| B. Always bypass streams | Never breaks a stream. A route with validation on silently does not validate some requests. Violates "explicit". |
| C. Always reject streams on routes with validation | Strictest. A route that serves both a JSON POST and an upgrade cannot be validated. |

**Recommendation: A.** Table in §8.4.

### D11. Rejection status and detail

| Option | Trade-off |
|---|---|
| A. **422 for a schema violation, 400 for malformed input, first violation only** | Matches the technical design (400 malformed, 422 semantic). One violation keeps CPU and output bounded. |
| B. 400 for everything | One code for clients. Less diagnosis. |
| C. 422 with a list of up to N violations | Friendlier. More work and more output per hostile body. |

**Recommendation: A.** C can be added later without breaking clients, because the first violation stays at the top.

### D12. Import merge mode

| Option | Trade-off |
|---|---|
| A. **Add-only: new routes and schemas are added; an id that already exists is reported as a conflict and skipped** | Never changes a route that is live. Re-import after a spec change needs the old routes removed first. |
| B. Replace routes that carry the same provenance | Convenient for updates. Needs a trustworthy "this route came from that import" mark on routes, which the route model does not have. |
| C. Always replace | Dangerous. Rejected. |

**Recommendation: A** in v1. B is a follow-up once a route-level origin exists.

## 5. The pinned subset (content of the ADR)

### 5.1 Accepted OpenAPI input

- A JSON object, UTF-8, at most 2 MiB (§5.3). No BOM. No duplicate keys anywhere (`DUPLICATE_KEY`).
- `openapi` is a string `3.0.x` or `3.1.x` with a pinned patch range. Anything else is `OPENAPI_VERSION_UNSUPPORTED`. 3.1 `jsonSchemaDialect` must be absent or the JSON Schema 2020-12 URI. A schema `$schema` must be absent or that URI.
- Read: `paths` (operations `get`, `put`, `post`, `delete`, `options`, `head`, `patch`; `trace` is skipped), `requestBody` (inline or `$ref` to `#/components/requestBodies/*`), `content` entries with a JSON media type, `components/schemas`, `servers[0].url` (only the **path** part, as a default prefix; the host is ignored and never used).
- Listed in the report as "not imported", with a count: `parameters`, `security`, `securitySchemes`, `responses`, `callbacks`, `links`, `webhooks`, `servers` (host part), `tags`, `externalDocs`.
- Dropped and never copied into the draft: `description`, `summary`, `example`, `examples`, `default`, `externalDocs`, `xml`, `x-*`. Examples and defaults can hold personal data or secrets.
- Not accepted: any `$ref` that does not start with `#/`; `$id`, `$anchor`, `$dynamicRef`, `$dynamicAnchor`; a cyclic `$ref`; a media type other than JSON (`application/json`, `application/*+json`) for validation (other media types import as routing only).

### 5.2 JSON Schema subset ("ZAAF request schema subset v1")

Dialect: JSON Schema 2020-12 semantics for the listed keywords. OpenAPI 3.0 inputs are rewritten to it (`nullable: true` becomes a `type` that includes `"null"`; boolean `exclusiveMinimum`/`exclusiveMaximum` become the numeric form; `example` is dropped).

| Group | Keywords | Rule |
|---|---|---|
| Supported assertions | `type` (one name, or an array of names), `enum`, `const`, `required`, `properties`, `additionalProperties` (boolean or schema), `items` (one schema), `minItems`, `maxItems`, `minProperties`, `maxProperties`, `minLength`, `maxLength`, `minimum`, `maximum`, `exclusiveMinimum`, `exclusiveMaximum`, `pattern`, `allOf`, `anyOf`, `oneOf`, boolean schemas `true`/`false` | `enum` and `const` hold scalars and `null` only. Lengths count Unicode code points. Numbers compare as 64-bit floats. `additionalProperties` sees only that schema's own `properties` (no merging across `allOf`), as in the standard. |
| Supported structure | `$defs` and `$ref` of the form `#/$defs/<name>` inside the same schema entry | Cycles are rejected in v1 (`SCHEMA_REF_CYCLE`). |
| Ignored annotations | `title`, `description`, `$comment`, `deprecated`, `readOnly`, `writeOnly`, `contentMediaType`, `contentEncoding`, `x-*`; also `default`, `example`, `examples` which the importer drops | Not asserted. Counted in the report. |
| Reported, not enforced | `format` | One `FORMAT_NOT_ENFORCED` entry per distinct value. |
| Unsupported (flagged) | `not`, `if`/`then`/`else`, `dependentRequired`, `dependentSchemas`, `dependencies`, `patternProperties`, `propertyNames`, `contains`, `minContains`, `maxContains`, `prefixItems` and array-form `items`, `uniqueItems: true`, `multipleOf`, `unevaluatedProperties`, `unevaluatedItems`, `discriminator`, any non-local `$ref`, and **any keyword not named in this table** | An unsupported assertion is never dropped silently. The schema is not turned into a validator. The route is imported without validation and the report names the keyword and its pointer. In a hand-written config the same input is a `check` error (`SCHEMA_UNSUPPORTED_KEYWORD`). |

The rule behind the last row: **assertions are never dropped; annotations may be dropped and counted.** Unknown keywords count as assertions.

### 5.3 Caps

| What | Importer default | Compiler (prepare and `check`) | Hard maximum |
|---|---|---|---|
| OpenAPI file bytes | 2 MiB | n/a | 8 MiB (`--max-bytes`) |
| JSON nesting depth of the file | 64 | n/a | 128 |
| Operations read | 500 | n/a | 2,000 |
| `$ref` occurrences | 2,000 | 100 per schema | 10,000 |
| Reference chain length | 16 | 16 | 32 |
| Expanded schema nodes after resolving refs (diamond blow-up guard) | 50,000 | 1,000 per schema | 200,000 |
| Schemas emitted | 200 | 200 | 500 |
| Wall-clock time | 2 s | n/a | 10 s (`--timeout`) |
| Schema nesting depth | 16 | 16 | 32 |
| `pattern` | n/a | 16 per schema, 128 bytes each, compiled size 64 KiB | fixed |
| `enum` values | n/a | 64 | 256 |
| Branches of `allOf`/`anyOf`/`oneOf` | n/a | 16 | 32 |
| `properties` per object, `required` entries | n/a | 256, 128 | 512 |
| Serialized size of one schema | n/a | 64 KiB | 256 KiB |

The time cap is checked cooperatively while walking the document, not by a signal. The byte and depth caps run **before** parsing: a pre-scan of the bytes rejects depth beyond the cap, so no deep tree is built. All caps produce a named code; none truncates silently.

## 6. Configuration shape and compile checks

Added to `contracts/config/native-v1alpha1.schema.json`, the serde model, `structure.rs`, `compile.rs`, the TypeScript contract types and the console validator. Every field is optional. Without them a document behaves as before. The version stays `gateway.example.org/v1alpha1`. An older `gatewayd` refuses the new keys (`UNKNOWN_FIELD`), so it never serves a route without the validation it was given.

```text
spec.schemas[]            id, schema, origin?
spec.limits.validation    max_body_bytes?, max_depth?, max_steps?, timeout_ms?,
                          read_timeout_ms?, buffer_bytes?
spec.routes[].request_validation
                          schema_id, content_types?, body?, max_body_bytes?, on_stream?
```

| Field | Rule |
|---|---|
| `schemas[].id` | Same id pattern as other ids. Unique (`DUPLICATE_ID`). At most 200. |
| `schemas[].schema` | A JSON object in the §5.2 subset. Checked against the §5.3 compiler caps. |
| `schemas[].origin` | Optional provenance: `source` (`openapi`), `document_sha256` (64 hex), `openapi_version`, `pointer` (RFC 6901 into the source document, at most 256 bytes). Never read by the runtime. Never carries titles, URLs or file names. |
| `request_validation.schema_id` | Must name an existing schema (`UNKNOWN_REFERENCE`). |
| `request_validation.content_types` | Default `["application/json"]`. At most 4. Each is `application/json` or `application/<token>+json`, lowercase. Anything else (including `application/grpc`) is `INVALID_VALUE`. |
| `request_validation.body` | `required` (default) or `optional`. With `optional`, a request with no body passes without validation. |
| `request_validation.max_body_bytes` | 1 to 1,048,576. The effective cap is the smallest of this value, `limits.validation.max_body_bytes`, the route `max_body_bytes` and the global `limits.max_body_bytes` (a value of 0 on the route means "no route limit", as today). |
| `request_validation.on_stream` | `reject` (default) or `bypass`. The importer always writes it. |
| `limits.validation.max_body_bytes` | Default 65,536; range 1 to 1,048,576. |
| `limits.validation.max_depth` | Instance depth. Default 32; range 1 to 64. |
| `limits.validation.max_steps` | Evaluation steps per request. Default 100,000; range 1,000 to 1,000,000. |
| `limits.validation.timeout_ms` | Validation compute time after the body is complete. Default 50; range 1 to 1,000. |
| `limits.validation.read_timeout_ms` | Longest time to collect the body. Default 5,000; range 100 to 30,000. Also bounded by the route's total deadline. |
| `limits.validation.buffer_bytes` | Bytes of bodies held at once across all requests. Default 16 MiB; range 64 KiB to 256 MiB. |

All defaults are safety caps, not performance claims. Per NFR-12 and the owner's current focus, no load figure is attached to them (§12).

New validation codes (stable strings, in `codes`): `SCHEMA_UNSUPPORTED_KEYWORD`, `SCHEMA_REF_UNRESOLVED`, `SCHEMA_REF_EXTERNAL`, `SCHEMA_REF_CYCLE`, `SCHEMA_LIMIT_EXCEEDED`, `SCHEMA_PATTERN_INVALID`, `SCHEMA_INVALID` (not a valid subset document), and the warning `SCHEMA_UNREFERENCED`. Each carries a pointer below `/spec/schemas/N/...`. Messages never contain values from the document.

**Prepare.** `Snapshot::prepare` compiles every referenced schema into an immutable structure (including compiled regexes). A failure is a prepare failure: a reload or managed apply is refused with the problem pointer, and the running generation is untouched. The compiled schemas are stateless and shared by reference with the snapshot. There is nothing to carry over on reload and no `state_reset` event.

**Capability.** One new name, `request_validation`, in `CAPABILITIES` (20 names). The control plane derives it as required when any route has a `request_validation` object or `spec.schemas` is non-empty. The importer tool is not a gateway capability. The console learns support by trying the command (§9).

## 7. The importer: `gatewayd import openapi`

```text
gatewayd import openapi --spec FILE [--base FILE] --listener ID --backend ID
        [--host NAME]... [--path-prefix /p] [--max-bytes N] [--timeout-ms N]
        [--output json|text]
```

- `--spec` is a regular file, read with a byte cap. No stdin, no URL, no directory.
- `--base` is the document to merge into (the console passes the current draft). Without it the result is a minimal new document, which the check will usually reject because it has no listener. `--listener` and `--backend` must exist in the base.
- Output (JSON):

```text
{ "valid": bool,                  // the merged document passed the Rust compile check
  "document": { ... },            // base plus the additions; absent when the spec was rejected
  "added": { "routes": [...], "schemas": [...] },
  "report": {
    "source": { "sha256", "bytes", "openapi_version", "title" },
    "operations": [ { "operation": "POST /orders", "pointer": "#/paths/...",
                      "route_id": "...", "status": "imported" | "imported_without_validation" | "skipped",
                      "codes": [ { "code", "pointer", "message" } ] } ],
    "not_imported": { "parameters": N, "security": N, ... },
    "ignored_annotations": N,
    "limits": { "bytes": ..., "refs": ..., "nodes": ..., "elapsed_ms": ... } },
  "problems": [ ... ] }           // compile errors of the merged document, same shape as `check`
```

- Exit codes follow the existing contract (`exit.rs`): 0 a draft was produced and passed the check (warnings are allowed); 1 the spec was rejected or the merged document fails the check; 2 usage; 3 I/O.

**Whole-file rejection** (nothing imported): not JSON, duplicate keys, version unsupported, any cap exceeded, time out. **Per-operation outcome** (the rest imported): an unsupported keyword, an external or cyclic ref, a non-JSON body, or a path template turns that one operation into `imported_without_validation` or `skipped`. The report always says which and why.

**Mapping.**

| OpenAPI | Draft |
|---|---|
| Operation with a literal path | One route: `matches` = one `Exact` match on `<prefix><path>`, `methods` = the one method, `action` forward to `--backend`, `hostnames` from `--host` (default: the base listener's first route host, or the console's choice), empty `policy_ids` and `plugin_ids`. One route per operation, so a schema maps to exactly one route. |
| Operation with a path template | One route with a `PathPrefix` on the literal part before the first `{`, the one method, **no** `request_validation`, warning `OPENAPI_PATH_TEMPLATE` (D8). |
| `requestBody` with a supported JSON schema | One entry in `spec.schemas` (`origin` filled) and `request_validation` on the route: `schema_id`, `content_types` from the operation's JSON media types, `body` from `requestBody.required`, `on_stream: reject`. Identical schemas (same canonical bytes) share one entry. |
| `servers[0].url` | Only its path becomes the default `--path-prefix`. A host or scheme is ignored and reported. |

Route ids: from `operationId` when it fits the id pattern after lowercasing and replacing other characters with `-`, otherwise `<method>-<path>` slug. Length is cut to 62 characters with a 6-hex suffix of the operation pointer's SHA-256. The same input always gives the same ids.

**Merge.** Add-only (D12). An id that already exists in the base becomes `OPENAPI_ID_CONFLICT` on that operation, which is then skipped. The base document is never modified except by appending to `routes` and `schemas` (and creating `schemas` and the validation limits only if needed).

**Provenance.** Three places: `schemas[].origin` in the draft (travels with the config), the report (shown in the console), and an audit entry in the console log with the source hash, counts and the user. The spec file itself is not stored.

**Never done:** following any reference outside the file, network access, running or evaluating any content, copying descriptions, examples or defaults, using a spec string as a backend address, logging the spec's contents.

## 8. Request validation in the data plane

### 8.1 Where it runs

After JWT, rate limit and plugins, so an unauthenticated or throttled client never makes the gateway buffer a body. The step is new in `request_filter` and the body phase:

1. Routing, `ip_access`, preflight, filters, JWT, rate limit, plugins (unchanged).
2. If the route has `request_validation`: classify the request (§8.4), check the declared `Content-Length` against the effective cap (413 before reading), check `Content-Type` and `Content-Encoding` (§8.2).
3. Collect the body up to the cap, under `read_timeout_ms` and the route deadline, charging `buffer_bytes`.
4. Parse, check depth and duplicate keys, run the validator under `max_steps` and `timeout_ms`.
5. On success release the **same bytes** to the upstream. On failure answer and close. The upstream sees nothing.

Requirement: **no byte of the request, head included, reaches the upstream before validation passes.** The mechanism (reading the body in `request_filter`, or holding chunks in `request_body_filter`) depends on what Pingora 0.9.1 allows. This is verification item P1 (§16). If only the weaker form is possible (head sent, body withheld), the ADR is amended before coding and the limit is documented.

The existing retry rule (ADR-019: retry only bodyless requests) is not changed. A buffered body is not retried.

### 8.2 Content type, encoding, body presence

- The media type is parsed (parameters ignored, case-insensitive). It must be in `content_types`, else 415 `unsupported_media_type`. A `charset` parameter other than `utf-8` is 415.
- `Content-Encoding` must be absent or `identity`, else 415 (the gateway never decompresses).
- A body is "present" when `Content-Length` is greater than 0 or the request is chunked. With `body: required` a missing body is 400 `request_body_required`. With `optional` it passes. A body on a method that normally has none (for example GET) is still validated: the upstream may read it.
- `Expect: 100-continue` is answered only after the headers pass (item P2).

### 8.3 Strict parsing

The gateway validates what it parsed and forwards the original bytes. Any difference between its parser and the backend's is a bypass, so parsing is strict (RFC 8259, UTF-8, no BOM):

- Duplicate object keys are rejected (400 `request_body_malformed`). The existing duplicate-key scanner is reused.
- Trailing data after the value, `NaN`/`Infinity`, comments, lone surrogate escapes and invalid UTF-8 are rejected.
- Depth beyond `max_depth` is rejected by a byte pre-scan before the tree is built.
- Numbers keep their text until compared; `integer` accepts `1.0`; comparisons use 64-bit floats. Integers beyond 2^53 are compared approximately. This is a documented limit.

### 8.4 Stream and upgrade requests

Detection uses the existing rule (`is_stream_request`) plus a finer split for this feature:

| Request | `on_stream: reject` (default) | `on_stream: bypass` |
|---|---|---|
| `Upgrade: websocket` | 400 `request_validation_stream_rejected` | Forwarded unvalidated. Counted as `bypassed_stream`. |
| `Content-Type: application/grpc*` | 400 `request_validation_stream_rejected` (checked before the content-type rule) | Forwarded unvalidated. Counted. |
| `Accept: text/event-stream` with a JSON body | Validated like any request. Only the response is a stream. | Same. |
| `Accept: text/event-stream` with no body | Follows `body` (required gives 400, optional passes) | Same. |

`bypass` is logged and counted on every request. The compile check refuses `request_validation` whose `content_types` could name a gRPC type, so a gRPC route cannot be validated by mistake.

### 8.5 Responses

All use the existing gateway error shape plus two additive fields on the schema violation. They carry the route's CORS headers, `cache-control: no-store`, `x-request-id`, and the connection is not reused.

| Case | Status | `code` |
|---|---|---|
| Body over the cap (declared or counted) | 413 | `body_too_large` (existing) |
| Content type or encoding not allowed | 415 | `unsupported_media_type` |
| Body required and absent | 400 | `request_body_required` |
| Not valid JSON, duplicate key, too deep | 400 | `request_body_malformed` |
| Schema violation | 422 | `request_schema_violation` plus `keyword` and `pointer` |
| Step or time budget exceeded | 422 | `request_validation_budget` |
| Stream rejected | 400 | `request_validation_stream_rejected` |
| Body not complete within `read_timeout_ms` | 408 | `request_body_timeout` |
| `buffer_bytes` exhausted | 503 | `validation_busy`, with `Retry-After: 1` |

**Safe pointer.** `keyword` is one name from the closed subset list. `pointer` is an RFC 6901 pointer into the **request body** and is built only from array indexes and from property names that the schema itself declares. A violation inside an undeclared property is reported at the parent object. For `required`, the pointer is the object and the missing name comes from the schema. The pointer is cut at 256 bytes. Values, messages from the body and schema locations are never sent. The same pointer and keyword go to the access log.

### 8.6 Observability

| Item | Detail |
|---|---|
| Metric `gatewayd_request_validation_total{route,outcome}` | `outcome` is one of `passed`, `schema_violation`, `malformed`, `required_missing`, `unsupported_media_type`, `too_large`, `read_timeout`, `budget`, `busy`, `stream_rejected`, `bypassed_stream`, `not_required`. Uses the shared slot budget and `_other` overflow and is pruned with the route label, like E1. |
| Gauge `gatewayd_request_validation_buffered_bytes` | Bytes held now. |
| Access log (schema 1, additive) | `validation` (the outcome), and on a schema violation `validation_keyword` and `validation_pointer`. Present only on routes with `request_validation`. Bodies and values are never logged. |
| `gatewayd explain` | Shows `request_validation` of the selected route (schema id, content types, effective cap). With `--body-file FILE` (at most 1 MiB) it runs the same validator on a sample body and prints the §8.5 outcome. No network, no upstream. |

## 9. Consoles

**Local console (E5d).** New API under `/api/console`, behind the existing session and CSRF rules:

| Call | Result |
|---|---|
| `POST /api/console/import/openapi` | Body: the spec file (up to the importer cap) and options (`listener`, `backend`, `hosts`, `path_prefix`). The server writes the spec to a private temp file, runs `gatewayd import openapi --base <current draft>` with a longer timeout than `check` (10 s) and the same output cap and cleanup rules, and returns `{report, valid, problems, changes}`. `changes` is the existing pointer diff from the current draft to the merged document. **Nothing is stored.** |
| `PUT /api/console/draft` (existing) | The console sends the merged document with the `If-Match` version it started from. A concurrent edit gives the usual 412. This is the only way the draft changes. |

If the installed `gatewayd` has no `import` command (usage exit), the API answers 501 `import_unsupported` and the console hides the panel. No version sniffing.

UI (part of E5d): an "Import OpenAPI" panel on the Routes page. Steps: choose file, choose listener, backend and hosts from the current draft, run, then review. The review shows a table of operations (status, reason code, spec pointer), the warnings grouped by code ("not enforced", "unsupported", "path template"), the Rust check result and the diff list. Then **Add to draft** or **Discard**. All spec-derived text (titles, pointers, codes) is rendered as plain text, never as markup. Strings follow the i18n rules of the console. A route with validation gets a small badge in the route table, and the route editor gains the `request_validation` form (schema picker, content types, body, `on_stream`) and a read-only schema viewer. Apply, rollback and the restart check work unchanged, because the new fields are hot.

**Managed console (U3m-b editor).** The new fields are ordinary document fields, so the editor, validate (`gatewayd check` in the control plane), diff and publish work once the control plane's `gatewayd` and TypeScript contract know them. The control plane derives `request_validation` as a required capability, so a node without it NACKs permanently before enabling anything (the C2/C3 rule) and a canary stops. There is no import in the managed console in E5a to E5d. Operators run the CLI and paste the result. A one-click import is optional (E5e, D7).

## 10. Failure behaviour

| Failure | Behaviour |
|---|---|
| Hostile or oversized spec | Whole-file rejection with a code. Exit 1. No draft. |
| Unsupported part of one operation | Operation imported without validation or skipped, named in the report. Never silently weaker. |
| Importer exceeds time | `OPENAPI_TIMEOUT`, exit 1. The console also kills the child at its own timeout. |
| Schema invalid at `check` or reload | Refused with the pointer. The running generation is unchanged. |
| Schema compile fails on a managed node | NACK with the problem; the rollout stops at the canary like any invalid config. |
| Validator budget hit | 422 `request_validation_budget`. Never "pass". |
| Buffer budget empty | 503 `validation_busy`. Never "skip validation". |
| Internal error in the validator (a bug) | Request is refused with 500 `internal_error` and counted; never forwarded unvalidated. The validator has no panics by design (no indexing without checks, no recursion without the depth counter) and is tested with generated hostile input. |
| Outage | There is no external dependency at all. A schema changes only with a configuration revision. Freshness is the freshness of that revision (C3 staleness rules apply unchanged). |
| Reload during a request | The request keeps its pinned snapshot, including its compiled schema. |

## 11. Threats

| Threat | Control |
|---|---|
| Hostile spec: deep nesting, huge file, ref explosion (diamond or chain), cycles | Byte and depth pre-scan, ref count, chain length, expanded node cap, time cap, cycles rejected. All named codes (§5.3). |
| Spec tries to make the tool fetch `file://`, `http://169.254.x.x`, other files | Non-local `$ref` is never followed or opened. No network code in the importer. Tested by running the importer with the network and file system watched. |
| Hostile regex (catastrophic backtracking) | Linear-time engine, length, count, compiled-size caps, cap on the string length matched, look-around and back-references rejected. |
| Spec text injected into the console (script, markup) | Spec strings are never rendered as HTML. Titles are capped and stripped of control characters. Descriptions and examples are not copied. |
| Secrets or personal data in examples and defaults | Dropped at import. Never written to the draft, report or log. |
| Spec chooses a backend or host | Never. Backend is chosen by the operator. Server hosts are ignored. |
| Spec overwrites a live route | Add-only merge. Conflicts skip the operation. The draft still needs validate, diff and apply. |
| Route/schema mismatch (a prefix route validates the wrong requests) | One route per operation; templated paths get no validation; the check rejects an unknown schema id; the report lists every operation's outcome. |
| Parser differential (duplicate keys, big numbers, odd Unicode) | Strict parse, duplicates rejected, same bytes forwarded only after a pass; numeric limit documented. |
| Method override or content-type games (`X-HTTP-Method-Override`, `text/plain` JSON) | Validation binds to the method and content type the gateway sees. Other media types get 415. The override header limit is documented: a backend that honours it can see a different method. |
| Memory exhaustion by many concurrent validated bodies | Per-route cap, global `buffer_bytes`, `max_in_flight` unchanged, 503 when empty. Authentication and rate limiting run first. |
| Slow body (slowloris) | `read_timeout_ms` and the route deadline. 408. |
| CPU exhaustion by a crafted body | Depth pre-scan, `max_steps`, `timeout_ms`, first violation only. |
| Error response leaks schema or client text | Closed keyword list, pointer from declared names and indexes only, 256 byte cap, no values. |
| Log injection through pointers | Pointers contain only declared names and digits, JSON-escaped in logs. |
| Validation mistaken for a security boundary | Documented in OPERATIONS: it reduces malformed traffic and does not replace backend validation. |
| Bypass through streams | Explicit table (§8.4), `reject` by default, `bypass` logged and counted. |

## 12. Resource limits and performance (NFR-12)

| Resource | Bound |
|---|---|
| Importer memory | Input cap times a small constant for the parsed tree (expected well under 20 times; to be measured once, not claimed) plus the expanded node cap. |
| Importer time | `--timeout`, default 2 s. |
| Gateway memory for validation | At most `limits.validation.buffer_bytes` of bodies plus the compiled schemas (bounded by 200 schemas of at most 64 KiB source each). |
| Gateway CPU per request | `max_steps` and `timeout_ms`. |
| Body size | Effective cap of §6. |
| Connections and tasks | No new tasks or threads. Validation runs inline on the request task; compute is bounded and short. If P3 (§16) shows a stall risk, validation moves to a bounded blocking pool in the same slice. |

No throughput, latency or memory **measurement** is part of this spec. The owner's standing rule is features first, and the performance budget for E5 is marked "not measured". The caps above are what make the behaviour safe without a measurement. A profile (NFR-12) is recorded later as "not measured" in the acceptance matrix, not as a number.

## 13. Testing

| Plan box 4 item | Tests |
|---|---|
| Recursive refs | Unit and importer: self-cycle, mutual cycle, cycle through `allOf`, cycle in `$defs`; each gives `SCHEMA_REF_CYCLE`/`OPENAPI_REF_CYCLE`, no hang, no stack overflow. Diamond ref blow-up hits the node cap. |
| External refs | Importer: `http://`, `https://`, `file:`, relative file, URN, `$id` and `$anchor` forms: rejected, never opened (the test runs with a closed network namespace or a listener that fails the test on connect). Config check: external `$ref` in `spec.schemas` is `SCHEMA_REF_EXTERNAL`. |
| Hostile regex | `(a+)+$`, nested quantifiers, huge repeats, look-around, back-references, over-long pattern, compiled-size blow-up, many patterns: rejected at compile or run in linear time under the step budget. A timing guard asserts a bounded duration on a long input. |
| Malformed payload | Truncated JSON, duplicate keys, BOM, trailing data, `NaN`, lone surrogate, invalid UTF-8, depth bomb, big numbers, wrong content type, `Content-Encoding: gzip`, chunked and `Content-Length` bodies, empty body with `required` and `optional`. |
| Memory cap | Body at cap minus 1, cap, cap plus 1 (declared and chunked); many concurrent bodies against a small `buffer_bytes` give 503 and the gauge returns to 0; no body is held after a client disconnect or a reload. |
| Route/schema mismatch | Templated path imports without validation; a prefix route never gets a body schema; two operations with different schemas on one path stay on separate routes; unknown `schema_id`; a schema used by no route gives the warning; `explain --body-file` agrees with the live gateway for the same route. |

Other tests:

- **Subset conformance:** a corpus file `contracts/config/test-vectors/request-schema-v1.json` (schema, instance, expected result, keyword, pointer), built from the public JSON Schema test suite for the supported keywords plus our own cases for `additionalProperties`/`allOf` semantics. The Rust validator runs it. A dev-only differential test runs the same corpus through the reference library and fails on any disagreement outside the documented differences.
- **Importer golden files:** real-world style specs (3.0 and 3.1) with the expected draft, report and exit code. Nullable and exclusive-bound rewrites, `$ref` into `components/requestBodies`, mixed media types, many operations at the cap, a spec that is exactly at each cap and one over.
- **Config contract:** schema, serde and TypeScript types agree (existing parity tests); old `gatewayd` fixture refuses the new keys.
- **Streaming:** WebSocket upgrade, gRPC content type, SSE with and without a body, under `reject` and `bypass`, HTTP/1.1 and HTTP/2 downstream.
- **Order:** an unauthenticated request with a large body on a validated route is refused 401 before any body is read; a rate-limited request likewise.
- **Upstream sees nothing on failure:** an upstream test server records connections and bytes; a rejected request must produce none (P1).
- **Retry ADR-019 tests** pass unchanged.
- **Console:** API tests for the import endpoint (size cap, temp-file cleanup, child kill on timeout, 501 when unsupported, concurrent draft edit gives 412); browser tests for the review panel (warnings, diff, add and discard, keyboard and focus); text-only rendering of hostile spec strings.
- **Managed:** capability derivation, NACK on a node without `request_validation`, publish through the editor.
- **Hostile generators:** generated deep, wide and repetitive instances and schemas against the validator, asserting it stays inside the step budget and never panics.

## 14. Delivery: slices and dependency order

```
E5a  ADR + gateway-schema (subset checker, validator, corpus)        first
E5b  config fields + prepare + runtime enforcement + explain          after E5a
E5c  gatewayd import openapi                                          after E5b
E5d  local console import flow                                        after E5c
E5e  (optional) YAML input; managed one-click import                  after E5c / E5d
```

| Slice | Content | Gate |
|---|---|---|
| **E5a** | Owner accepts ADR-022 (§18). New crate `gateway-schema`: subset checker with caps, bounded validator, safe pointer, optional `pattern` (last task). Conformance corpus and differential test. No config field and no runtime wiring, so no document can claim protection yet. | Corpus, hostile-input tests, caps tests. |
| **E5b** | `spec.schemas`, `request_validation`, `limits.validation` in schema, model, structure, compile, TypeScript contract, console validator. Prepare-time compile. `request_filter` and body phase (§8). Capability `request_validation`, control-plane derivation, `fake_node` list. Metrics, access log, `explain --body-file`. README and OPERATIONS. Plan box 3. | Streaming, memory, malformed, order and upstream-sees-nothing E2E tests; P1 to P3 resolved. |
| **E5c** | `gatewayd import openapi`: reader, caps, rewrite 3.0 to the subset, mapping, merge, report, exit codes. Golden files. Plan box 2 (CLI part). | Recursive and external ref tests, caps tests, golden files, no-network test. |
| **E5d** | Local console endpoint and review UI. Audit entry. Diff reuse. Plan box 2 (console part). | Console API and browser tests; accessibility pass for the new panel (manual NFR-11 check is separate). |
| **E5e** | Only if the owner asks: YAML input with the rules of D2, and the managed one-click import. | Its own short design note. |

E5b and E5c both need the config types, so E5c starts after E5b's config tasks are merged. E5a needs nothing from other slices. U2 and V1 (done) are the plan's prerequisites. V2/V7 (done) cover enforcement.

Every slice ends with the README of the component it touches, `docs/OPERATIONS.md` (new "Request validation" section and Known limitations), the plan boxes with evidence, the acceptance rows for FR-39 and NFR-12, and a whole-branch review.

## 15. Out of scope

OpenAPI export, generated TypeScript/Python clients and the pinned generator pipeline (E11, FR-53; "export" in the plan and the PRD is not part of this milestone). Parameter, header, response and cookie validation. Body transformation, WAF rules (E12). Template path matching. Domain rules, databases, pagination. Remote or file `$ref`. Basic or form media types (`application/x-www-form-urlencoded`, `multipart`). XML. Per-consumer schemas (E8). Automatic apply. Schema registry or versioning beyond the configuration revision. Migration assistants for Traefik and NGINX (FR-82, R3/R8 share only the "draft plus coverage report" idea).

## 16. Risks and pre-coding verification

Risks:

- A broad prefix route from a path template carries no validation. Operators may expect it. The report and the console say so on every such operation.
- Own validator bugs can accept bad input or reject good input. Mitigation: corpus, differential test, fuzz-style generators, `bypass` and `optional` as operator escape hatches.
- `regex` semantics differ from ECMA 262 (D5). Documented; the backend stays the authority.
- Buffering whole bodies changes the gateway from a pure streaming proxy on validated routes only. Large uploads on those routes are refused by the cap.

To verify before coding:

| ID | Item | Why |
|---|---|---|
| P1 | In Pingora 0.9.1: can the gateway read and hold the whole request body before any upstream connect or head write (read in `request_filter`, or withhold chunks)? Can it then replay the same bytes? | §8.1 requirement. |
| P2 | `Expect: 100-continue` handling: is the interim response sent before `request_filter` ends? Can a rejection avoid it? | Avoid inviting a body that will be refused. |
| P3 | Cost of running the validator inline on the request task at the default caps; whether a blocking pool is needed. | Event-loop stalls. |
| P4 | HTTP/2 downstream: body arrives as data frames; same buffering path works; cap and reject behave the same. | Parity. |
| L1 | `regex` crate: size limits and the exact error for look-around, and that matching is linear in the input. | D5. |
| L2 | Public JSON Schema test suite: licence and the cases for supported keywords. | Corpus. |
| L3 | The reference JSON Schema library as a dev-dependency: licence, advisories, and that it builds with HTTP and file resolving disabled. Its documentation lists `offline()`, a custom retriever, and a choice of regex engine; it states no depth or time budget. | D6. Not added to any `Cargo.toml` by this spec. |
| L4 | OpenAPI 3.0 and 3.1 specification text for the exact patch ranges and the `nullable`, exclusive bound and `jsonSchemaDialect` rules. | §5.1. |
| L5 | Confirm that the existing duplicate-key scanner is fast enough on a 2 MiB file and works on request bodies (it is written for config). | Reuse. |

## 17. Decisions for the owner

The open choices D1 to D12 in §4 are the questions, each with its options. The table gives the recommendation for each, plus three smaller questions (Q13 to Q15):

| # | Question | Recommendation |
|---|---|---|
| Q1 | OpenAPI versions | 3.0.x and 3.1.x (D1) |
| Q2 | Input format | JSON first, YAML optional later (D2) |
| Q3 | Keyword subset | Core plus combinators and `pattern` (D3) |
| Q4 | `format` | Report, do not enforce (D4) |
| Q5 | `pattern` and regex engine | Linear-time engine, separable (D5) |
| Q6 | Library or own validator | Own validator, library only as test oracle (D6) |
| Q7 | Where import runs | Rust CLI plus local console (D7) |
| Q8 | Path templates | Broad prefix, no validation, warning (D8) |
| Q9 | Config shape | `spec.schemas` plus `request_validation` (D9) |
| Q10 | Streaming default | Reject by default, bypass explicit (D10) |
| Q11 | Status codes and detail | 422 and 400, first violation (D11) |
| Q12 | Import merge mode | Add-only (D12) |
| Q13 | Default caps | Values in §5.3 and §6 |
| Q14 | `explain --body-file` | Include in E5b |
| Q15 | Slices and the optional E5e | Order of §14; E5e only on request |

## 18. Proposed ADR-022 (also added to `docs/adr/DECISIONS.md` as a draft)

**ADR-022 — OpenAPI and JSON Schema subset for draft import and request validation (proposed)**

**Status:** proposed. Not accepted. Nothing is implemented. The owner accepts, changes or rejects each item.

**Context:** E5 (FR-39) needs an importer that turns an OpenAPI file into a configuration draft, and an opt-in check of request bodies in the data plane. Both read input the project does not control. The plan requires the supported subset to be pinned by an ADR before any code, with unsupported input rejected or flagged.

**Decision:**

1. Accepted input: OpenAPI 3.0.x and 3.1.x as one UTF-8 JSON document of at most 2 MiB. No YAML in E5a to E5d. Swagger 2.0 is rejected.
2. The importer runs locally as `gatewayd import openapi`. It never follows a reference outside the file, never uses the network, and applies caps on bytes, depth, references, expanded nodes and time. Its result is only a draft merged add-only into the current draft, with provenance, a report, and a check by the Rust compiler.
3. JSON Schema subset v1 (§5.2 of the spec): `type`, `enum`, `const`, `required`, `properties`, `additionalProperties`, `items`, size and range bounds, `pattern`, `allOf`, `anyOf`, `oneOf`, local `$defs` and `$ref` without cycles. `format` is reported and not enforced. Any other assertion keyword makes the schema unsupported. Assertions are never dropped silently.
4. Validation is a pure, bounded validator owned by the project (crate `gateway-schema`), with a depth limit, a step budget and a time cap. A third-party JSON Schema library may be used only in tests.
5. `pattern` uses a linear-time regex engine with size limits. Look-around and back-references are rejected.
6. Validation is opt-in per route through `spec.schemas` and `routes[].request_validation`, compiled at prepare, after authentication and rate limiting. No byte reaches the upstream before it passes. Streams are rejected by default and bypassed only by explicit setting.
7. Rejections use closed keyword names and pointers built from declared names only.

**Alternatives:** YAML first; 3.0 only; a full-draft library at runtime; an ECMA backtracking regex engine; a new policy kind; inline schemas; a managed import in the control plane; replacing live routes on re-import; a new template path match type. Reasons are in §4 of the spec.

**Consequences:** the first release supports a deliberately small subset and flags the rest. Templated paths import without validation. Validated routes buffer bodies up to a cap. A configuration with the new fields needs a node with the `request_validation` capability. The subset wording is reused by E11 (export). **Revisit:** a request for YAML, `uniqueItems`/`multipleOf`/`format`, template matching, response validation, or evidence that the subset rejects too many real files.

## 19. Definition of done

Each slice: its tests in §13 pass locally and on the Linux CI targets; the existing suites (`test_proxy.py`, `test_policy.py`, `test_upstream_retry.py`, console and control-plane suites) pass unchanged; every code, metric, log field and capability name matches §6 to §8; README and OPERATIONS state exactly what is enforced and add no new `NOT_ENFORCED` claim; plan boxes and acceptance rows name their evidence; no performance number appears without a recorded measurement; a final whole-branch review is clean.
