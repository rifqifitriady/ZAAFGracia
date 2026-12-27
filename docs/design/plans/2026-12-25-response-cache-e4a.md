# E4a: the opt-in local response cache for public GET and HEAD responses

> **How to use this plan:** work the tasks in order, one commit per task; every command is written to be run from the repository root, and a task is done when its commands print what the task says they print.

**Goal:** a gateway route that binds a `response_cache` policy serves repeated public `GET` and `HEAD` requests from a bounded in-memory store, never shares an answer between callers that could differ, never holds more bytes than configured, and can be flushed, measured and explained. Partitions by principal or tenant (E4b) are out of this plan and refused with `CAPABILITY_UNAVAILABLE`.

**Architecture:** Pingora 0.9.1's cache phases (`request_cache_filter`, `cache_key_callback`, `cache_miss`, `cache_hit_filter`, `response_cache_filter`, `upstream_response_body_filter`) drive one process-wide store that the gateway owns. Eligibility, admission and key construction are pure functions shared by the request path, `gatewayd explain` and the tests. The store accounts for bytes by capacity, evicts inside one commit section so its limits are strict, and hands out zero-copy hits. A route's cache state is carried from one generation to the next while its fingerprint is unchanged. A sweep on the janitor thread frees what became unreachable.

**Tech stack:** Rust 1.99.1 (workspace, Pingora `=0.9.1` with feature `cache`, `httpdate` 1), JSON Schema for `contracts/config`, TypeScript for the console contract and its minimal kind support, Python (pytest, `httpx`, `h2`) for the end-to-end tests.

## Source of truth

- `docs/design/specs/2026-12-24-response-cache-e4-design.md`: section 12 (delivery), 11 (testing), 9 (security), 16 (definition of done), the owner decisions D1 to D21 (section 14) and the open items V1 to V14 (section 15). Where this plan differs from the spec it says so in "Plan decisions where the spec is silent" and "Spec conflicts and open points" at the end.
- The code of the repository at the commit this plan starts from, and the crate sources of Pingora 0.9.1 (`pingora-cache`, `pingora-proxy`) for every hook named here.

## Verified in the repository before this plan was written

- Pingora is pinned `=0.9.1` in the workspace `Cargo.toml` with features `openssl` and `proxy`; the `cache` feature adds `pingora-cache` and, through it, no TLS crate (checked with `scripts/check-tls-backend.sh`).
- `crates/gateway-runtime/src/proxy.rs` implements `ProxyHttp` for `GatewayProxy`; `upstream_request_filter` calls `sanitize_forwarding_headers` and then `shape_upstream_request`; `upstream_response_filter` applies the route's response header modifier; `logging` builds one `Observation` literal (every field named, no `..Default::default()`).
- `crates/gateway-runtime/src/snapshot.rs` has `Snapshot::build`, `prepare_after` (which carries state of unchanged routes from the previous snapshot, as E3 does for endpoint health) and `SnapshotStore::{new_shared, publish_shared}`.
- `crates/gateway-runtime/src/generation.rs::spawn_janitor` ticks every `JANITOR_TICK` and drops drained generations on its own thread.
- `crates/gateway-config`: `Spec`, `Policy` (a tagged enum with `from_value` per kind), `structure.rs` for ranges, `compile.rs` for cross-field rules, `protected.rs` for protected header names, `CompiledRoute` with `ip_access`, `cors` and `filters` (E1).
- `apps/gatewayd/src/admin.rs` parses only a request head and refuses any body with `body_not_allowed`; `apps/gatewayd/src/serve.rs` lists 19 `CAPABILITIES`; `crates/gateway-telemetry/src/metrics.rs` lists 24 built-in families (`BUILT_IN`) with an exact-length test; the console has exact-list tests for policy kinds and for the demo document (27 policies).
- The existing exact-list tests that this work must update: `apps/gatewayd/src/serve.rs` (capability list), `apps/gatewayd/tests/managed_cli.rs` (19 capabilities), `crates/gateway-telemetry/src/metrics.rs` (`BUILT_IN.len()`), `python/control-plane/tests/test_outbox_consumer.py` (`NAMES[-3:]`), `python/control-plane/tests/fake_node.py`, `python/local-console/tests/test_apply_real_gateway.py` (the set of `/v1/status` keys), and in `apps/web-console/src` `schemaCheck.test.ts`, `draft/demo.test.ts`, `draft/exampleSeed.test.tsx` and `pages/demoData.test.tsx`.
- Every cargo command in the repository's workflows uses `--locked`; adding a dependency therefore needs the `Cargo.lock` change in the same commit (Task 1).

## Verification status

The code and tests in Tasks 1 to 20 were built as one final tree and run: `cargo fmt --all -- --check`, `cargo clippy --workspace --all-targets --locked -- -D warnings`, `cargo test --workspace --locked`, `scripts/check-tls-backend.sh`, the end-to-end file `tests/integration/test_response_cache.py` (47 tests), the older end-to-end files, the console type check, unit suite and `eslint`, and the two console generators with `--check`. Each mutation check quoted in a task was run and made the named tests fail. The commands that need a Python control-plane environment with PostgreSQL (Task 19) and the parse of the workflow file in Task 21 were not run as part of that.

Not run, and not claimed: any CI run on Linux, the managed-mode test of Task 19, the performance benchmark of Task 20 (the load generator was not installed), the resident-memory and open-file checks of the soak (they read `/proc`, which a macOS host does not have), and any 24-hour run. "What this plan could not verify", at the end, lists what that leaves open.

## Build environment

CI runs Linux. On macOS with Homebrew, build with `export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1`; if the build of `libz-ng-sys` fails because the installed `cmake` is too new, set `CMAKE` to an older 3.x `cmake`. The packaging, systemd and PostgreSQL checks need Linux, a container runtime or a PostgreSQL server, and run in CI: `package.yml`, `control-plane.yml` and the Linux job of `rust.yml`. Python tests need a virtual environment with `tests/integration/requirements.txt`, and a debug or release `gatewayd` named by `GATEWAYD_BIN` (default `target/release/gatewayd`).

## Global constraints (copied from the spec)

Store (`spec.response_cache_store`, all optional and hot):

| Field | Min | Max | Default |
|---|---|---|---|
| `max_total_bytes` | 1048576 | 17179869184 | 67108864 |
| `max_entries` | 16 | 10000000 | 10000 |
| `max_fill_bytes` | 65536 | `max_total_bytes` | `min(16 MiB, max_total_bytes)` |
| `fill_timeout_ms` | 200 | 60000 | 2000 |

Policy (`kind: response_cache`):

| Field | Min | Max | Default |
|---|---|---|---|
| `ttl.default_seconds` | 1 | 86400 | absent (no explicit freshness means not stored) |
| `ttl.max_seconds` | 1 | 86400 | 300 |
| `ttl.negative_max_seconds` | 0 | 3600 | 0 |
| `max_body_bytes` | 1 | 67108864 | 1048576 |
| `max_head_bytes` | 1024 | 65536 | 16384 |
| `max_bytes` | 1048576 | `max_total_bytes` | absent |
| `vary` (entries) | 0 | 8 | `[]` |
| `ignore_request_headers`, `bypass_request_headers`, `bypass_query_params` (entries) | 0 | 16 | `[]` |
| `revision` | 0 | 2147483647 | 0 |
| `partition` | `none` only in E4a | | `none` |

- The object size of an entry is `body + head + overhead`; the per-entry overhead (`ENTRY_OVERHEAD_BYTES`) starts at 512 bytes in Task 3 and is replaced in Task 10 by a value measured with a counting allocator (about 250 bytes measured, 320 set; the rule is in Task 10). The largest object (`max_body_bytes + max_head_bytes + overhead`) must not exceed a quarter of `max_total_bytes` (or of `max_bytes` when set), and `2 x max_body_bytes + max_head_bytes` must not exceed `max_fill_bytes`.
- Built-in credential query names: `access_token`, `api_key`, `apikey`, `token`, `signature` (case-insensitive, undecoded). Built-in request header allow-list (all else bypasses): `accept`, `accept-charset`, `accept-language`, `user-agent`, `cache-control`, `pragma`, `connection`, `keep-alive`, `te`, `via`, `referer`, `dnt`, `priority`, `upgrade-insecure-requests`, `traceparent`, `tracestate`, `baggage`, `x-request-id`, `if-none-match`, `if-modified-since`, every `sec-*`, and the headers named in `vary` or `ignore_request_headers`.
- `fill_timeout_ms` times three is the longest a waiter waits (`wait_timeout`); admin flush body is at most 256 bytes; `/v1/status` and metrics carry no key, URL or per-key count; at most 128 response headers are stored.
- Metrics and log names: `gatewayd_cache_requests_total{route,result}`, `gatewayd_cache_bypass_total{reason}`, `gatewayd_cache_not_stored_total{reason}`, `gatewayd_cache_lock_waits_total{outcome}`, `gatewayd_cache_lock_wait_seconds`, `gatewayd_cache_evictions_total{reason}`, `gatewayd_cache_entries`, `gatewayd_cache_bytes`, `gatewayd_cache_limit_bytes`, `gatewayd_cache_limit_entries`, `gatewayd_cache_route_bytes{route}`, `gatewayd_cache_fill_bytes`, `gatewayd_cache_fills_in_flight`, `gatewayd_cache_verifier_mismatch_total`; access-log fields `cache`, `cache_reason`, `cache_age_seconds`, `cache_wait_ms`; lifecycle event `cache_flushed`; capability name `response_cache`.

## Decisions this plan takes by default

The owner said the spec's recommendations are working choices to be asked again only when they concern security, scope or compatibility. Rows marked **(ask)** do; the others are internal.

| # | Decision | Why |
|---|---|---|
| P1 | Fill bytes are charged in `upstream_response_body_filter`, one chunk at a time, before the storage sees them; a stored body is trimmed to its length with `shrink_to_fit` at commit, with that length reserved from the fill budget first. The spec's compaction copy is dropped. | A hook that sees every chunk can end an oversize or over-budget fill with `response_became_uncacheable` plus `disable`, which releases every waiter together (Task 2, V3). Trimming in place avoids holding two copies. |
| P2 | Per-request facts the storage needs (route state, epochs, the fill account) travel in `CacheKey.extensions`. | The storage trait has no request context; the key is the one object both phases share. |
| P3 | The store owns eviction. `enable` is given no eviction manager. | Pingora's manager evicts after the fact; the design needs strict bounds (A9). |
| P4 | One process-wide `OnceLock<CacheRuntime>` holds the leaked store, the predictor and an `ArcSwap` cell with the leaked fill lock; a new lock object is created only when `fill_timeout_ms` changes. | Pingora takes `&'static` storage and lock; this bounds the leak by the number of changes. |
| P5 | Eviction reasons are `capacity`, `route_share`, `sweep`; lock-wait outcomes are derived from the result and reason (`done`, `retry`, `give_up`, `retry_limit`). | Pingora does not report which limit forced an eviction or why a wait ended; deriving it keeps the families closed. Differs from the spec's longer lists. |
| P6 | `method_override` and `query_credential` are decided before the catch-all `unknown_header`. | The access log then names the real cause. |
| P7 | Modules that carry their own unit tests are created whole; the red phase is shown with a mutation check that makes the named tests fail. Intermediate commits can leave unused-code warnings; `clippy -D warnings` is the gate of Task 13 and Task 23. | A module and its inline tests are one file. |
| P8 | The console shows the `response_cache` kind in lists, filters and the editor note, keeps every field through a round trip, and has no create form for it (D16). | Minimal kind support; a form is out of scope. |
| P9 | The cache soak is its own script, `tests/performance/cache_soak.py`, not a scenario inside `short_soak.py`. | Leaves the existing soak's checks untouched; the package workflow runs both. |
| P10 | `/v1/status` `cache` is `null` when no route uses the cache, otherwise `{entries, bytes, max_total_bytes, max_entries, fill_bytes, fills_in_flight, routes: [{route_id, policy_id, entries, bytes}]}`. | The spec's `enabled`/`dormant` flags are implied by `null`; per-route rows are what an operator asks for first. No key material. |
| P11 | **(ask)** A cache-enabled request is sent upstream without `x-forwarded-for`, and without `Origin` on routes that bind `cors` (D20). | Compatibility: an upstream that logs the caller's address sees none for cached routes. Needed so the stored answer cannot depend on the first caller. |
| P12 | **(ask)** The request header allow-list is closed (D7): an unknown header bypasses the cache. | Security: a new header can never make an answer caller-specific unnoticed. Compatibility: custom headers need `vary` or `ignore_request_headers`. |
| P13 | **(ask)** E4a ships with plan box 3 half open (D21): public cache only; partitions and their leak tests are E4b. | Scope. |
| P14 | `httpdate` 1 is added to `gateway-runtime` for HTTP dates. | `Cargo.lock` gains one line; no new package enters the tree. |
| P15 | The wait bound `3 x fill_timeout_ms` is applied through `CacheOptionOverrides::wait_timeout`; HEAD requests enable the cache with no lock and no predictor. | Verified in Task 2 (V4, V8). |
| P16 | **(ask)** The admin socket parser accepts a request body on one path, `POST /v1/cache/flush`, up to 256 bytes (413 above); every other path still refuses a body with `body_not_allowed`, and `Transfer-Encoding` is refused everywhere. | Security surface: until now the admin parser read a head only. The flush needs an optional `route_id`. The socket is local and owner-only, but this is the first body it parses. |
| P17 | **(ask)** `x-request-id`, `traceparent`, `tracestate` and `baggage` are on the allow-list: they are forwarded upstream and are not part of the key (D7, spec section 9). | Compatibility and residual risk: a request without them would never reuse an entry. An upstream that renders one of them into a cacheable body stores the first caller's identifier and serves it to others; the cache cannot detect that. The operator can list the header in `bypass_request_headers`. |

### Owner decisions

The owner accepted the four decisions below on 2026-12-27; the text and tests of the tasks follow them. P16 and P17 are working choices that stay open until the owner confirms them; a different answer changes the named task.

Decided by the owner on 2026-12-27: P11/D20. Cache-enabled requests go upstream without `x-forwarded-for` (and without `Origin` on routes that bind `cors`). Default in this plan: as stated in P11 (Task 8, Task 13, Task 18).

Decided by the owner on 2026-12-27: P12/D7. The request header allow-list is closed: an unknown header bypasses the cache. Default in this plan: as stated in P12 (Task 8).

Decided by the owner on 2026-12-27: P13/D21. E4a ships the public cache only; `partition` other than `none` is refused with `CAPABILITY_UNAVAILABLE`, and identity partitions are E4b. Default in this plan: as stated in P13 (Task 14).

Decided by the owner on 2026-12-27: A10/A11/D17. The spec's "at most 3 upstream requests per herd" does not hold on Pingora 0.9.1. This plan replaces it with a time bound: waiters can wait about 3 x `fill_timeout_ms`, and the upstream load a herd can cause is bounded by `limits.max_in_flight`, not by a count of three. Reproduced in Task 2 (V8): with a 600 ms lock age and an upstream that took 1.5 s, 12 clients caused 12 upstream requests. Default in this plan: the time bound, as worded in "Spec conflicts and open points", item 1.

Open working choice: P16 (the admin body on one path).

Open working choice: P17 (the correlation identifiers left out of the key).

The metric reason sets stay smaller than spec section 10.1 (P5).

## File structure

| Path | Role | Task |
|---|---|---|
| `Cargo.toml`, `crates/gateway-runtime/Cargo.toml`, `Cargo.lock` | Pingora `cache` feature, `httpdate` | 1 |
| `crates/gateway-runtime/tests/cache_contract.rs` | Pingora assumptions as tests | 2 |
| `crates/gateway-config/src/{model,response_cache,structure,compile,lib}.rs`, `crates/gateway-policy/src/policy_set.rs`, `crates/gateway-config/tests/response_cache.rs` | Schema, defaults, validation | 3 |
| `contracts/config/native-v1alpha1.schema.json`, `apps/web-console/src/contract/native-config.ts`, `apps/web-console/src/schema/generated/nativeValidator.js` | Contract | 4 |
| `examples/standalone/gateway-cache.json` and the example lists of three test files | Example | 5 |
| `crates/gateway-runtime/src/cache/mod.rs` | Closed reason sets | 6 |
| `crates/gateway-runtime/src/cache/key.rs` | Key framing and verifier | 7 |
| `crates/gateway-runtime/src/cache/eligibility.rs` | Bypass decision | 8 |
| `crates/gateway-runtime/src/cache/admission.rs` | What a response may store, freshness, revalidation | 9 |
| `crates/gateway-runtime/src/cache/store.rs` | Store, fills, sweeps | 10 |
| `crates/gateway-telemetry/src/*` | Fields and families | 11 |
| `crates/gateway-runtime/src/cache/route.rs`, `snapshot.rs` | Runtime, fingerprint, carry-over | 12 |
| `crates/gateway-runtime/src/cache/hooks.rs`, `proxy.rs` | Pingora hooks | 13 |
| `crates/gateway-runtime/src/cache/admin.rs`, `generation.rs`, `capability.rs`, `lib.rs` | Status, flush, explain, maintenance, gating | 14 |
| `apps/gatewayd/src/{admin,explain,serve}.rs`, `apps/gatewayd/tests/managed_cli.rs`, `python/local-console/tests/test_apply_real_gateway.py` | Admin socket, explain, capability | 15 |
| `python/control-plane/...` | Required capability | 16 |
| `apps/web-console/src/...`, `examples/standalone/gateway-demo.json` | Console kind support | 17 |
| `tests/integration/{cache_upstream,test_response_cache,test_distribution}.py` | End to end | 18, 19 |
| `tests/performance/{cache_hit_miss,cache_soak}.py` | Cost and soak | 20 |
| `.github/workflows/package.yml` | CI | 21 |
| `docs/...`, `README.md`, `examples/standalone/README.md` | Documentation | 22 |

## Task index

| Task | Title |
|---|---|
| 1 | Enable the Pingora cache feature (open item V1) |
| 2 | Contract tests for the Pingora assumptions (open items V2 to V5, V7 to V9, V11, V12) |
| 3 | Configuration: the store, the policy, defaults and validation |
| 4 | The JSON schema and the console contract |
| 5 | An example configuration with the cache |
| 6 | The closed reason sets |
| 7 | The cache key |
| 8 | Eligibility: which requests may use the cache |
| 9 | Admission and freshness: which responses may be stored |
| 10 | The store: strict bounds, fills, hits and sweeps |
| 11 | Telemetry: the cache's fields and metric families |
| 12 | The cache runtime, the route fingerprint and the carry-over between generations |
| 13 | The Pingora hooks and the request path |
| 14 | Status, flush, explain and metrics from the runtime; the janitor; refusing partitions |
| 15 | gatewayd: the admin flush, status, explain, capability and metrics |
| 16 | The control plane asks for the capability |
| 17 | The console keeps the cache fields and shows the policy kind |
| 18 | End-to-end tests against the real binary |
| 19 | Managed mode: hot enablement, resize, rollback and flush (open item V13) |
| 20 | The cache benchmark and the soak (open item V14) |
| 21 | CI wiring |
| 22 | Documentation |
| 23 | Final check |

### Task 1: Enable the Pingora cache feature (open item V1)

**Why first:** every later task uses `pingora::cache`. The spec (V1) leaves open whether the feature pulls in anything the TLS guard forbids and what it does to `Cargo.lock`. This task answers both before any design depends on it.

**Files:** `Cargo.toml`, `crates/gateway-runtime/Cargo.toml`, `Cargo.lock`.

**Interfaces.** Consumes: the workspace dependency `pingora = { version = "=0.9.1", features = ["openssl", "proxy"] }`. Produces: `pingora::cache::*` and `httpdate::{parse_http_date, fmt_http_date}` for `gateway-runtime`.

**Decision rule.** If `cargo check --locked` fails after the lock file change, or `scripts/check-tls-backend.sh` fails, stop: the design needs another way to cache and the owner decides. If `Cargo.lock` changes by more than the one `httpdate` line, read every added package before going on.

Change `Cargo.toml` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/Cargo.toml
+++ b/Cargo.toml
@@ -33,7 +33,7 @@
 log = { version = "0.4", features = ["std"] }
 mlua = { version = "=0.12.3", features = ["lua54", "vendored", "send"] }
 openssl = "0.10"
-pingora = { version = "=0.9.1", default-features = false, features = ["openssl", "proxy"] }
+pingora = { version = "=0.9.1", default-features = false, features = ["cache", "openssl", "proxy"] }
 serde = { version = "1", features = ["derive"] }
 serde_json = "1"
 serde_path_to_error = "0.1"
PATCH
````

Change `crates/gateway-runtime/Cargo.toml` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/Cargo.toml
+++ b/crates/gateway-runtime/Cargo.toml
@@ -15,6 +15,7 @@
 gateway-lua.workspace = true
 gateway-policy.workspace = true
 gateway-telemetry.workspace = true
+httpdate = "1"
 hyper-util = { version = "0.1", default-features = false, features = ["tokio"] }
 log.workspace = true
 openssl.workspace = true
PATCH
````

With `--locked`, the build must now refuse, because the lock file does not list the new dependency edge:

Run:

````bash
cargo check --locked -p gateway-runtime
````

Expected: the command fails with `cannot update the lock file`.

Change `Cargo.lock` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/Cargo.lock
+++ b/Cargo.lock
@@ -707,6 +707,7 @@
  "gateway-lua",
  "gateway-policy",
  "gateway-telemetry",
+ "httpdate",
  "hyper-util",
  "log",
  "openssl",
PATCH
````

Run:

````bash
cargo check --locked -p gateway-runtime
````

Expected: `Finished`

Run:

````bash
scripts/check-tls-backend.sh
````

Expected: `have one TLS backend (OpenSSL)`

Run:

````bash
cargo tree --locked -p gatewayd -e normal -i pingora-cache
````

Expected: `pingora-cache v0.9.1`

Staging `Cargo.lock` with the manifests is part of the task: the workflows run every cargo command with `--locked`.

Commit:

````bash
git add Cargo.toml \
  crates/gateway-runtime/Cargo.toml \
  Cargo.lock
git commit -m "build: enable the Pingora cache feature and add httpdate for the response cache"
````

### Task 2: Contract tests for the Pingora assumptions (open items V2 to V5, V7 to V9, V11, V12)

**Why:** the design rests on how Pingora 0.9.1 behaves when a client leaves, a body is too long, a head request misses, a lock times out, a key is marked uncacheable, or a head is stored. These are tested here on a small proxy built from Pingora's cache hooks and a deliberately simple store, so a later Pingora upgrade that changes one of them fails a named test instead of changing the gateway's behaviour silently. Nothing in the file is gateway code.

**Files:** `crates/gateway-runtime/tests/cache_contract.rs` (new).

**Interfaces.** Consumes: `pingora::cache::{CacheKey, CacheMeta, CacheOptionOverrides, CachePhase, ForcedFreshness, NoCacheReason, RespCacheable}`, `pingora::cache::storage::{Storage, HandleHit, HandleMiss, PurgeType}`, `pingora::cache::lock::CacheLock`, `pingora::cache::predictor::Predictor`, `pingora::proxy::ProxyHttp`. Produces: nothing used by gateway code; ten tests.

**Decision rules (what each outcome means for the rest of the plan):**

| Item | Test | Observed on 0.9.1 | If it fails after an upgrade |
|---|---|---|---|
| V3 oversize while streaming | `v3_the_hook_releases_oversize_waiters_together`, `v3_oversize_by_content_length_is_not_stored` | Without a hook, a chunked body that grows past the limit ends in the storage-error path and waiters are released one writer after another. With `response_became_uncacheable(NoCacheReason::ResponseTooLarge)` plus `disable` from `upstream_response_body_filter`, they are released together and nothing is stored. | The accounting hook of Task 10 and 13 (P1) must be re-designed; do not weaken the tests. |
| V4 HEAD | `v4_head_miss_goes_upstream_as_head_and_a_head_hit_needs_no_lock` | A cache enabled for a HEAD request with no lock and no predictor works; a HEAD miss goes upstream as HEAD; a HEAD hit needs no lock. | HEAD handling in `hooks.rs` (Task 13) changes. |
| V5 age | `v5_a_hit_carries_age_from_the_epoch_override` | `CacheMeta::set_epoch_override` makes a hit carry the right `Age`. | The way an entry is stored with its initial age (Task 9, 10) changes. |
| V8 lock timeout | `v8_one_fill_serves_all_waiters`, `v8_a_slow_writer_lets_waiters_recompete_at_most_twice` | One fill serves all waiters when it is fast. When the lock age timeout passes, waiters recompete at most twice and then go upstream uncached. Every client may therefore cause one upstream request: never more than without the cache, bounded by `limits.max_in_flight`. The test asserts more than three upstream requests (12 for 12 clients with a 600 ms lock age and a 1.5 s upstream), so that a Pingora that caps the herd fails it; "at most one per client" holds by construction and cannot fail. What it pins beyond a count is time: the slowest client took 3.3 s, asserted between 1.8 s (somebody waited behind the lock and then went upstream itself) and 5 s (no waiter waits more than 3 x the lock age plus one upstream answer, with margin). A waiter can wait about 3 x `fill_timeout_ms`. | The spec's A10/A11/D17 claims ("at most three upstream requests", "herd capped at three fills") are false as written; see "Spec conflicts and open points". |
| V2 client leaves | `v2_a_client_that_hangs_up_during_a_miss_leaves_no_entry_and_one_waiter_takes_over` | HTTP/1: no entry is stored and one waiter becomes the writer. HTTP/2 is not covered here (see Task 18). | The cancellation tests of Task 18 must be re-run first. |
| V7 revalidation | `v7_revalidation_sends_the_stored_validator_and_a_304_refreshes_the_entry` | The stored validator replaces the client's conditional header upstream; a 304 refreshes the entry: the next request is a hit and the upstream is not asked again. Pingora merges only `cache-control`, `expires`, `cache-tag`, `cdn-cache-control` and `etag` from a 304 into the stored head: the revalidated answer carries the 304's `cache-control` and the stored value of every other header (`x-marker`). | Revalidation in `admission.rs` and `hooks.rs` changes. |
| V9 marked keys | `v9_a_marked_key_skips_the_lookup_and_a_cacheable_answer_clears_the_mark` | A predictor-marked key skips the lookup and a cacheable answer clears the mark. `mark_cacheable` returns the inverse of what its documentation says. | The predictor filter in `route.rs` (Task 12) changes. |
| V11 stored head | `v11_the_stored_head_keeps_duplicates_and_obs_text_and_fails_late_when_too_large` | Duplicate header lines and non-UTF-8 bytes survive serialisation; 128 headers round-trip; 300 headers serialise (asserted) but cannot be read back (asserted). | The 128-header limit of `admission.rs` and the unreadable-entry drop of `store.rs` change. |

V12 is answered by reading (next step), not by a test.

Create `crates/gateway-runtime/tests/cache_contract.rs`:

````rust
//! What the gateway's cache design assumes about Pingora 0.9.1's cache phases.
//!
//! Each test is one of the open items V1 to V14 of the E4 design, run against a
//! small proxy built only from Pingora's own cache hooks and a deliberately
//! simple, non-streaming, unbounded store. Nothing here is gateway code: the
//! file tells whoever changes the Pingora version, or the design, whether a
//! stated assumption still holds. A test that fails after an upgrade means the
//! design has to be reconsidered, not that the test is stale.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime};

use async_trait::async_trait;
use bytes::Bytes;
use pingora::cache::key::{CacheHashKey, HashBinary};
use pingora::cache::lock::{CacheKeyLockImpl, CacheLock};
use pingora::cache::predictor::{CacheablePredictor, Predictor};
use pingora::cache::storage::{
    HandleHit, HandleMiss, HitHandler, MissFinishType, MissHandler, PurgeOutcome, PurgeTarget,
    PurgeType, Storage,
};
use pingora::cache::trace::SpanHandle;
use pingora::cache::{
    CacheKey, CacheMeta, CacheOptionOverrides, CachePhase, ForcedFreshness, NoCacheReason,
    RespCacheable,
};
use pingora::http::{RequestHeader, ResponseHeader};
use pingora::proxy::{ProxyHttp, Session, http_proxy_service};
use pingora::server::Server;
use pingora::upstreams::peer::HttpPeer;
use pingora::{Error, ErrorType, Result};

// ---------------------------------------------------------------------------
// A store that does not stream partial writes (the design's D17).

type Stored = (Vec<u8>, Vec<u8>, Bytes);

struct SpikeStore {
    entries: Mutex<HashMap<HashBinary, Stored>>,
    /// The primary key text (`port|target`) of every committed fill.
    committed: Mutex<Vec<String>>,
    updates: AtomicUsize,
    purges: AtomicUsize,
}

impl SpikeStore {
    /// Commits made for the upstream on `port`; tests run side by side, so a
    /// global count would mix them.
    fn commits_for(&self, port: u16) -> usize {
        let prefix = format!("{port}|");
        self.committed
            .lock()
            .unwrap()
            .iter()
            .filter(|k| k.starts_with(&prefix))
            .count()
    }
}

struct SpikeHit {
    body: Option<Bytes>,
}

struct SpikeMiss {
    key: HashBinary,
    primary: String,
    meta: (Vec<u8>, Vec<u8>),
    body: Vec<u8>,
    store: &'static SpikeStore,
}

#[async_trait]
impl HandleHit for SpikeHit {
    async fn read_body(&mut self) -> Result<Option<Bytes>> {
        Ok(self.body.take())
    }
    async fn finish(
        self: Box<Self>,
        _storage: &'static (dyn Storage + Sync),
        _key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<()> {
        Ok(())
    }
    fn as_any(&self) -> &(dyn std::any::Any + Send + Sync) {
        self
    }
    fn as_any_mut(&mut self) -> &mut (dyn std::any::Any + Send + Sync) {
        self
    }
}

#[async_trait]
impl HandleMiss for SpikeMiss {
    async fn write_body(&mut self, data: Bytes, _eof: bool) -> Result<()> {
        self.body.extend_from_slice(&data);
        Ok(())
    }
    async fn finish(self: Box<Self>) -> Result<MissFinishType> {
        let size = self.body.len();
        self.store
            .committed
            .lock()
            .unwrap()
            .push(self.primary.clone());
        self.store
            .entries
            .lock()
            .unwrap()
            .insert(self.key, (self.meta.0, self.meta.1, Bytes::from(self.body)));
        Ok(MissFinishType::Created(size))
    }
}

#[async_trait]
impl Storage for SpikeStore {
    async fn lookup(
        &'static self,
        key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<Option<(CacheMeta, HitHandler)>> {
        let map = self.entries.lock().unwrap();
        let Some((internal, header, body)) = map.get(&key.combined_bin()) else {
            return Ok(None);
        };
        let meta = CacheMeta::deserialize(internal, header)?;
        let hit: HitHandler = Box::new(SpikeHit {
            body: Some(body.clone()),
        });
        Ok(Some((meta, hit)))
    }

    async fn get_miss_handler(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<MissHandler> {
        Ok(Box::new(SpikeMiss {
            key: key.combined_bin(),
            primary: String::from_utf8_lossy(key.primary_key()).to_string(),
            meta: meta.serialize()?,
            body: Vec::new(),
            store: self,
        }))
    }

    async fn purge(
        &'static self,
        target: PurgeTarget<'_>,
        _purge_type: PurgeType,
        _trace: &SpanHandle,
    ) -> Result<PurgeOutcome> {
        self.purges.fetch_add(1, Ordering::SeqCst);
        let hash = target.key().combined_bin();
        let removed = self.entries.lock().unwrap().remove(&hash).is_some();
        Ok(if removed {
            PurgeOutcome::Purged(None)
        } else {
            PurgeOutcome::NotFound
        })
    }

    async fn update_meta(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<bool> {
        self.updates.fetch_add(1, Ordering::SeqCst);
        let mut map = self.entries.lock().unwrap();
        match map.get_mut(&key.combined_bin()) {
            Some(entry) => {
                let (internal, header) = meta.serialize()?;
                entry.0 = internal;
                entry.1 = header;
                Ok(true)
            }
            None => Ok(false),
        }
    }

    fn as_any(&self) -> &(dyn std::any::Any + Send + Sync + 'static) {
        self
    }
}

// ---------------------------------------------------------------------------
// A proxy that is only Pingora's cache hooks.

const MAX_BODY: usize = 1024;
const LOCK_AGE: Duration = Duration::from_millis(600);

/// Facts the proxy records for the test to read.
#[derive(Default)]
struct Facts {
    /// `(upstream port, path, cache phase at logging time)`
    phases: Mutex<Vec<(u16, String, &'static str)>>,
    /// `(upstream port, reason)` for every `response_cache_filter` verdict that was a refusal.
    refusals: Mutex<Vec<(u16, &'static str)>>,
}

struct SpikeProxy {
    store: &'static SpikeStore,
    lock: &'static CacheKeyLockImpl,
    predictor: &'static (dyn CacheablePredictor + Sync),
    facts: &'static Facts,
}

#[derive(Default)]
struct Ctx {
    upstream: u16,
    /// Bytes of the upstream body seen so far (the mitigation of V3).
    body_seen: usize,
}

fn header<'a>(request: &'a RequestHeader, name: &str) -> Option<&'a str> {
    request.headers.get(name).and_then(|v| v.to_str().ok())
}

#[async_trait]
impl ProxyHttp for SpikeProxy {
    type CTX = Ctx;

    fn new_ctx(&self) -> Ctx {
        Ctx::default()
    }

    async fn upstream_peer(&self, session: &mut Session, ctx: &mut Ctx) -> Result<Box<HttpPeer>> {
        let port = header(session.req_header(), "x-spike-upstream")
            .and_then(|v| v.parse::<u16>().ok())
            .ok_or_else(|| Error::explain(ErrorType::InternalError, "no upstream"))?;
        ctx.upstream = port;
        Ok(Box::new(HttpPeer::new(
            ("127.0.0.1", port),
            false,
            String::new(),
        )))
    }

    fn request_cache_filter(&self, session: &mut Session, ctx: &mut Ctx) -> Result<()> {
        ctx.upstream = header(session.req_header(), "x-spike-upstream")
            .and_then(|v| v.parse().ok())
            .unwrap_or(0);
        let method = session.req_header().method.as_str().to_string();
        let mut overrides = CacheOptionOverrides::default();
        overrides.wait_timeout = Some(LOCK_AGE * 3);
        match method.as_str() {
            "GET" => {
                session.cache.enable(
                    self.store,
                    None,
                    Some(self.predictor),
                    Some(self.lock),
                    Some(overrides),
                );
                session.cache.set_max_file_size_bytes(MAX_BODY);
            }
            // V4: no lock at all, no predictor.
            "HEAD" => session.cache.enable(self.store, None, None, None, None),
            _ => {}
        }
        Ok(())
    }

    fn cache_key_callback(&self, session: &Session, ctx: &mut Ctx) -> Result<CacheKey> {
        let uri = session.req_header().uri.to_string();
        Ok(CacheKey::new(format!("{}|{uri}", ctx.upstream), ""))
    }

    fn cache_miss(&self, session: &mut Session, _ctx: &mut Ctx) {
        if session.req_header().method == pingora::http::Method::HEAD {
            session.cache.disable(NoCacheReason::Custom("head_miss"));
        } else {
            session.cache.cache_miss();
        }
    }

    async fn cache_hit_filter(
        &self,
        session: &mut Session,
        _meta: &CacheMeta,
        _hit: &mut HitHandler,
        is_fresh: bool,
        _ctx: &mut Ctx,
    ) -> Result<Option<ForcedFreshness>> {
        if !is_fresh && session.req_header().method == pingora::http::Method::HEAD {
            return Ok(Some(ForcedFreshness::ForceMiss));
        }
        Ok(None)
    }

    fn response_cache_filter(
        &self,
        _session: &Session,
        resp: &ResponseHeader,
        ctx: &mut Ctx,
    ) -> Result<RespCacheable> {
        if resp.status.as_u16() != 200 {
            self.facts
                .refusals
                .lock()
                .unwrap()
                .push((ctx.upstream, "status"));
            return Ok(RespCacheable::Uncacheable(NoCacheReason::Custom("status")));
        }
        let ttl = resp
            .headers
            .get("x-ttl")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.parse::<u64>().ok())
            .unwrap_or(60);
        let now = SystemTime::now();
        let mut meta = CacheMeta::new(now + Duration::from_secs(ttl), now, 0, 0, resp.clone());
        // V5: the reference epoch moves back by the age the response already had.
        if let Some(age) = resp
            .headers
            .get("age")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.parse::<u64>().ok())
        {
            meta.set_epoch_override(now - Duration::from_secs(age));
        }
        Ok(RespCacheable::Cacheable(meta))
    }

    /// The mitigation of V3: Pingora's own size check runs after this hook and
    /// ends in a storage error, which releases the waiters one writer after
    /// another. Counting here and disabling with `ResponseTooLarge` first
    /// releases them together.
    fn upstream_response_body_filter(
        &self,
        session: &mut Session,
        body: &mut Option<Bytes>,
        _end_of_stream: bool,
        ctx: &mut Ctx,
    ) -> Result<Option<Duration>> {
        if header(session.req_header(), "x-spike-mitigate").is_none() {
            return Ok(None);
        }
        ctx.body_seen += body.as_ref().map_or(0, |b| b.len());
        if ctx.body_seen > MAX_BODY && session.cache.enabled() {
            session
                .cache
                .response_became_uncacheable(NoCacheReason::ResponseTooLarge);
            session.cache.disable(NoCacheReason::ResponseTooLarge);
        }
        Ok(None)
    }

    fn should_serve_stale(
        &self,
        _session: &mut Session,
        _ctx: &mut Ctx,
        _error: Option<&Error>,
    ) -> bool {
        false
    }

    async fn logging(&self, session: &mut Session, _e: Option<&Error>, ctx: &mut Ctx) {
        let path = session.req_header().uri.path().to_string();
        self.facts.phases.lock().unwrap().push((
            ctx.upstream,
            path,
            phase_name(session.cache.phase()),
        ));
    }
}

fn phase_name(phase: CachePhase) -> &'static str {
    phase.as_str()
}

struct Rig {
    port: u16,
    store: &'static SpikeStore,
    facts: &'static Facts,
}

/// One proxy for the whole test binary; each test uses its own upstream port,
/// which is part of the cache key.
fn rig() -> &'static Rig {
    static RIG: OnceLock<Rig> = OnceLock::new();
    RIG.get_or_init(|| {
        let store: &'static SpikeStore = Box::leak(Box::new(SpikeStore {
            entries: Mutex::new(HashMap::new()),
            committed: Mutex::new(Vec::new()),
            updates: AtomicUsize::new(0),
            purges: AtomicUsize::new(0),
        }));
        let lock: &'static CacheKeyLockImpl = Box::leak(CacheLock::new_boxed(LOCK_AGE));
        let predictor: &'static (dyn CacheablePredictor + Sync) =
            Box::leak(Box::new(Predictor::<16>::new(128, None)));
        let facts: &'static Facts = Box::leak(Box::new(Facts::default()));
        let port = {
            let l = TcpListener::bind("127.0.0.1:0").unwrap();
            l.local_addr().unwrap().port()
        };
        std::thread::spawn(move || {
            let mut server = Server::new(None).unwrap();
            server.bootstrap();
            let mut service = http_proxy_service(
                &server.configuration,
                SpikeProxy {
                    store,
                    lock,
                    predictor,
                    facts,
                },
            );
            service.add_tcp(&format!("127.0.0.1:{port}"));
            server.add_service(service);
            server.run_forever();
        });
        for _ in 0..100 {
            if TcpStream::connect(("127.0.0.1", port)).is_ok() {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        Rig { port, store, facts }
    })
}

// ---------------------------------------------------------------------------
// An upstream and a client, both blocking and one connection per request.

#[derive(Clone, Debug)]
struct Seen {
    method: String,
    target: String,
    headers: Vec<(String, String)>,
}

enum Reply {
    Full {
        status: u16,
        headers: Vec<(&'static str, String)>,
        body: Vec<u8>,
    },
    /// Chunked body, `gap` between chunks.
    Chunked {
        headers: Vec<(&'static str, String)>,
        chunks: Vec<Vec<u8>>,
        gap: Duration,
    },
}

fn full(headers: &[(&'static str, &str)], body: &[u8]) -> Reply {
    Reply::Full {
        status: 200,
        headers: headers.iter().map(|(n, v)| (*n, v.to_string())).collect(),
        body: body.to_vec(),
    }
}

struct Upstream {
    port: u16,
    seen: Arc<Mutex<Vec<Seen>>>,
}

impl Upstream {
    fn count(&self, method: &str) -> usize {
        self.seen
            .lock()
            .unwrap()
            .iter()
            .filter(|s| s.method == method)
            .count()
    }
}

fn spawn_upstream(handler: impl Fn(&Seen, usize) -> Reply + Send + Sync + 'static) -> Upstream {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let seen: Arc<Mutex<Vec<Seen>>> = Arc::default();
    let handler = Arc::new(handler);
    let log = Arc::clone(&seen);
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { return };
            let handler = Arc::clone(&handler);
            let log = Arc::clone(&log);
            std::thread::spawn(move || {
                let mut head = Vec::new();
                let mut byte = [0u8; 1];
                while !head.ends_with(b"\r\n\r\n") {
                    if stream.read(&mut byte).unwrap_or(0) == 0 {
                        return;
                    }
                    head.push(byte[0]);
                }
                let text = String::from_utf8_lossy(&head).to_string();
                let mut lines = text.split("\r\n");
                let request_line = lines.next().unwrap_or_default();
                let mut parts = request_line.split(' ');
                let method = parts.next().unwrap_or_default().to_string();
                let target = parts.next().unwrap_or_default().to_string();
                let headers = lines
                    .filter_map(|l| l.split_once(':'))
                    .map(|(n, v)| (n.trim().to_ascii_lowercase(), v.trim().to_string()))
                    .collect();
                let seen_one = Seen {
                    method: method.clone(),
                    target,
                    headers,
                };
                let index = {
                    let mut log = log.lock().unwrap();
                    log.push(seen_one.clone());
                    log.len() - 1
                };
                let reply = handler(&seen_one, index);
                let _ = write_reply(&mut stream, reply, method == "HEAD");
                let _ = stream.shutdown(Shutdown::Both);
            });
        }
    });
    Upstream { port, seen }
}

fn write_reply(stream: &mut TcpStream, reply: Reply, head_only: bool) -> std::io::Result<()> {
    match reply {
        Reply::Full {
            status,
            headers,
            body,
        } => {
            let mut out = format!("HTTP/1.1 {status} X\r\nconnection: close\r\n");
            for (n, v) in &headers {
                out.push_str(&format!("{n}: {v}\r\n"));
            }
            if !headers
                .iter()
                .any(|(n, _)| n.eq_ignore_ascii_case("content-length"))
            {
                out.push_str(&format!("content-length: {}\r\n", body.len()));
            }
            out.push_str("\r\n");
            stream.write_all(out.as_bytes())?;
            if !head_only {
                stream.write_all(&body)?;
            }
        }
        Reply::Chunked {
            headers,
            chunks,
            gap,
        } => {
            let mut out = String::from(
                "HTTP/1.1 200 X\r\nconnection: close\r\ntransfer-encoding: chunked\r\n",
            );
            for (n, v) in &headers {
                out.push_str(&format!("{n}: {v}\r\n"));
            }
            out.push_str("\r\n");
            stream.write_all(out.as_bytes())?;
            for chunk in chunks {
                stream.write_all(format!("{:x}\r\n", chunk.len()).as_bytes())?;
                stream.write_all(&chunk)?;
                stream.write_all(b"\r\n")?;
                stream.flush()?;
                std::thread::sleep(gap);
            }
            stream.write_all(b"0\r\n\r\n")?;
        }
    }
    stream.flush()
}

#[derive(Debug)]
struct Answer {
    status: u16,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl Answer {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(n, _)| n == name)
            .map(|(_, v)| v.as_str())
    }
}

fn get(upstream: &Upstream, method: &str, path: &str, extra: &[(&str, &str)]) -> Answer {
    request(upstream.port, method, path, extra, None)
}

/// Sends the request and reads the answer; with `hang_up_after`, closes the
/// connection that long after sending, without reading.
fn request(
    upstream_port: u16,
    method: &str,
    path: &str,
    extra: &[(&str, &str)],
    hang_up_after: Option<Duration>,
) -> Answer {
    let mut stream = TcpStream::connect(("127.0.0.1", rig().port)).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(20)))
        .unwrap();
    let mut head = format!(
        "{method} {path} HTTP/1.1\r\nhost: spike\r\nconnection: close\r\nx-spike-upstream: {upstream_port}\r\n"
    );
    for (n, v) in extra {
        head.push_str(&format!("{n}: {v}\r\n"));
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes()).unwrap();
    if let Some(after) = hang_up_after {
        std::thread::sleep(after);
        let _ = stream.shutdown(Shutdown::Both);
        return Answer {
            status: 0,
            headers: vec![],
            body: vec![],
        };
    }
    let mut raw = Vec::new();
    let _ = stream.read_to_end(&mut raw);
    parse_answer(&raw, method == "HEAD")
}

fn parse_answer(raw: &[u8], head_only: bool) -> Answer {
    let split = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .unwrap_or_else(|| panic!("no head in {:?}", String::from_utf8_lossy(raw)));
    let text = String::from_utf8_lossy(&raw[..split]).to_string();
    let mut lines = text.split("\r\n");
    let status = lines
        .next()
        .and_then(|l| l.split(' ').nth(1))
        .and_then(|s| s.parse().ok())
        .unwrap_or(0);
    let headers: Vec<(String, String)> = lines
        .filter_map(|l| l.split_once(':'))
        .map(|(n, v)| (n.trim().to_ascii_lowercase(), v.trim().to_string()))
        .collect();
    let mut body = raw[split + 4..].to_vec();
    let chunked = headers
        .iter()
        .any(|(n, v)| n == "transfer-encoding" && v.contains("chunked"));
    if chunked && !head_only {
        body = unchunk(&body);
    }
    Answer {
        status,
        headers,
        body,
    }
}

fn unchunk(mut data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    loop {
        let Some(end) = data.windows(2).position(|w| w == b"\r\n") else {
            return out;
        };
        let size =
            usize::from_str_radix(std::str::from_utf8(&data[..end]).unwrap_or("0").trim(), 16)
                .unwrap_or(0);
        data = &data[end + 2..];
        if size == 0 || data.len() < size {
            return out;
        }
        out.extend_from_slice(&data[..size]);
        data = &data[(size + 2).min(data.len())..];
    }
}

fn phases_of(upstream: &Upstream) -> Vec<&'static str> {
    rig()
        .facts
        .phases
        .lock()
        .unwrap()
        .iter()
        .filter(|(port, _, _)| *port == upstream.port)
        .map(|(_, _, phase)| *phase)
        .collect()
}

fn wait_until(what: &str, mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if ready() {
            return;
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    panic!("timed out waiting for {what}");
}

fn concurrently(n: usize, work: impl Fn(usize) -> Answer + Send + Sync + 'static) -> Vec<Answer> {
    let work = Arc::new(work);
    let handles: Vec<_> = (0..n)
        .map(|i| {
            let work = Arc::clone(&work);
            std::thread::spawn(move || work(i))
        })
        .collect();
    handles.into_iter().map(|h| h.join().unwrap()).collect()
}

// ---------------------------------------------------------------------------
// V3: oversize.

/// 20 clients ask for one cold key whose answer is chunked, 3200 bytes against
/// a cap of 1024. Returns the answers, how long the whole herd took, and the
/// upstream's port.
fn oversize_herd(
    path: &'static str,
    extra: &'static [(&'static str, &'static str)],
) -> (Vec<Answer>, Duration, u16) {
    let chunk = vec![b'x'; 400];
    let upstream = spawn_upstream(move |_, _| Reply::Chunked {
        headers: vec![("x-ttl", "60".into())],
        chunks: vec![chunk.clone(); 8],
        gap: Duration::from_millis(100),
    });
    let port = upstream.port;
    let started = Instant::now();
    let answers = concurrently(20, move |_| request(port, "GET", path, extra, None));
    (answers, started.elapsed(), port)
}

/// A chunked response above the cap reaches every client whole and stores
/// nothing, with or without the hook. Without it the waiters are released one
/// writer after another (the writer and two retries); with it they are released
/// together, so the herd finishes sooner. Every waiter goes upstream in both
/// cases, because the object cannot be cached: the difference is the wait.
#[test]
fn v3_the_hook_releases_oversize_waiters_together() {
    let (plain, plain_time, plain_port) = oversize_herd("/big", &[]);
    let (hooked, hooked_time, hooked_port) =
        oversize_herd("/big-hook", &[("x-spike-mitigate", "1")]);
    for answer in plain.iter().chain(&hooked) {
        assert_eq!(answer.status, 200);
        assert_eq!(answer.body.len(), 3200, "every client gets the whole body");
    }
    assert_eq!(rig().store.commits_for(plain_port), 0, "nothing stored");
    assert_eq!(rig().store.commits_for(hooked_port), 0, "nothing stored");
    eprintln!("V3 herd of 20: without the hook {plain_time:?}, with the hook {hooked_time:?}");
    assert!(
        plain_time >= hooked_time + Duration::from_millis(150),
        "the hook should save about two failed fills: {plain_time:?} against {hooked_time:?}"
    );
}

/// A known `Content-Length` above the cap is not buffered at all.
#[test]
fn v3_oversize_by_content_length_is_not_stored() {
    let upstream = spawn_upstream(|_, _| full(&[("x-ttl", "60")], &vec![b'y'; 2000]));
    let first = get(&upstream, "GET", "/len", &[]);
    let second = get(&upstream, "GET", "/len", &[]);
    assert_eq!((first.body.len(), second.body.len()), (2000, 2000));
    assert_eq!(upstream.count("GET"), 2);
}

// ---------------------------------------------------------------------------
// V4: HEAD reads, never fills, never takes the lock.

#[test]
fn v4_head_miss_goes_upstream_as_head_and_a_head_hit_needs_no_lock() {
    let upstream = spawn_upstream(|_, _| full(&[("x-ttl", "60"), ("etag", "\"a\"")], b"hello"));
    let head = get(&upstream, "HEAD", "/h", &[]);
    assert_eq!(head.status, 200);
    assert_eq!(
        upstream.seen.lock().unwrap()[0].method,
        "HEAD",
        "stays HEAD upstream"
    );
    // The HEAD did not fill: a GET is a miss and goes upstream as GET.
    let first = get(&upstream, "GET", "/h", &[]);
    assert_eq!(first.body, b"hello");
    assert_eq!(upstream.count("GET"), 1);
    // Now the entry exists: HEAD is a hit without a lock and without a body.
    let head = get(&upstream, "HEAD", "/h", &[]);
    assert_eq!(head.status, 200);
    assert!(head.body.is_empty());
    assert_eq!(
        upstream.seen.lock().unwrap().len(),
        2,
        "HEAD hit made no upstream request"
    );
    let phases = phases_of(&upstream);
    assert_eq!(phases.last().copied(), Some("hit"));
}

// ---------------------------------------------------------------------------
// V5: Age on a hit.

#[test]
fn v5_a_hit_carries_age_from_the_epoch_override() {
    let upstream = spawn_upstream(|_, _| full(&[("x-ttl", "60"), ("age", "30")], b"aged"));
    let _miss = get(&upstream, "GET", "/age", &[]);
    let hit = get(&upstream, "GET", "/age", &[]);
    let age: u64 = hit.header("age").expect("a hit has Age").parse().unwrap();
    assert!((30..=32).contains(&age), "Age was {age}");
    assert_eq!(upstream.count("GET"), 1);
}

// ---------------------------------------------------------------------------
// V8: the lock. One writer, waiters released together, the age timeout wakes them.

#[test]
fn v8_one_fill_serves_all_waiters() {
    let upstream = spawn_upstream(|_, _| {
        std::thread::sleep(Duration::from_millis(150));
        full(&[("x-ttl", "60")], b"coalesced")
    });
    let port = upstream.port;
    let answers = concurrently(30, move |_| request(port, "GET", "/c", &[], None));
    assert!(answers.iter().all(|a| a.body == b"coalesced"));
    assert_eq!(upstream.count("GET"), 1);
}

/// A writer slower than the lock age: waiters compete again after the age
/// timeout (twice at most), then go upstream uncached. Nobody fails, and the
/// upstream sees at most one request per client, which is what it would see
/// without a cache: the cache never adds upstream requests, it only fails to
/// remove them. It is NOT limited to three upstream requests.
#[test]
fn v8_a_slow_writer_lets_waiters_recompete_at_most_twice() {
    let upstream = spawn_upstream(|_, _| {
        std::thread::sleep(Duration::from_millis(1500));
        full(&[("x-ttl", "60")], b"slow")
    });
    let port = upstream.port;
    let times = Arc::new(Mutex::new(Vec::new()));
    let seen = Arc::clone(&times);
    let answers = concurrently(12, move |_| {
        let started = Instant::now();
        let answer = request(port, "GET", "/slow", &[], None);
        seen.lock().unwrap().push(started.elapsed());
        answer
    });
    assert!(answers.iter().all(|a| a.status == 200 && a.body == b"slow"));
    let n = upstream.count("GET");
    let slowest = times.lock().unwrap().iter().max().copied().unwrap();
    eprintln!("V8 slow writer: {n} upstream requests for 12 clients, slowest {slowest:?}");
    // The time bound is what the design relies on instead of a count: some
    // client waited for the lock (past the 1.5 s the upstream takes) and then
    // went upstream itself, and none waited longer than `wait_timeout`
    // (3 x the lock age) plus one upstream answer, with margin.
    // The design's first claim was "at most three upstream requests". It is
    // false on 0.9.1: past the lock age the waiters do not stay behind one
    // writer, so more than three reach the upstream. The test pins that, so a
    // Pingora version that does cap the herd shows up as a failure here and
    // lets the design (A10, A11, D17) be reconsidered. It is never more than
    // one request per client.
    assert!(n > 3, "{n} upstream requests: the herd is capped after all");
    assert!(n <= 12, "{n}");
    assert!(
        slowest >= Duration::from_millis(1800),
        "{slowest:?}: nobody waited behind the lock"
    );
    assert!(
        slowest <= LOCK_AGE * 3 + Duration::from_millis(1500) + Duration::from_millis(1700),
        "{slowest:?}: a waiter waited longer than 3 x the lock age plus an upstream answer"
    );
}

// ---------------------------------------------------------------------------
// V2: the client of a miss goes away.

#[test]
fn v2_a_client_that_hangs_up_during_a_miss_leaves_no_entry_and_one_waiter_takes_over() {
    let upstream = spawn_upstream(|_, index| {
        if index == 0 {
            Reply::Chunked {
                headers: vec![("x-ttl", "60".into())],
                chunks: vec![vec![b'a'; 100]; 6],
                gap: Duration::from_millis(100),
            }
        } else {
            full(&[("x-ttl", "60")], b"second")
        }
    });
    let port = upstream.port;
    let writer = std::thread::spawn(move || {
        request(
            port,
            "GET",
            "/cancel",
            &[],
            Some(Duration::from_millis(150)),
        )
    });
    // The writer is the request the upstream saw first; only then does the waiter start.
    wait_until("the writer's upstream request", || {
        upstream.count("GET") == 1
    });
    let waiter = std::thread::spawn(move || request(port, "GET", "/cancel", &[], None));
    writer.join().unwrap();
    let answer = waiter.join().unwrap();
    assert_eq!(answer.status, 200);
    assert!(upstream.count("GET") <= 2, "{}", upstream.count("GET"));
    // The hung-up writer's fill was dropped; only the waiter's own fill is stored.
    wait_until("the waiter's fill", || rig().store.commits_for(port) == 1);
    assert_eq!(rig().store.commits_for(port), 1);
    assert_eq!(get(&upstream, "GET", "/cancel", &[]).body, b"second");
    assert!(upstream.count("GET") <= 2);
}

// ---------------------------------------------------------------------------
// V7: a 304 during revalidation.

#[test]
fn v7_revalidation_sends_the_stored_validator_and_a_304_refreshes_the_entry() {
    let upstream = spawn_upstream(|seen, index| {
        let conditional = seen.headers.iter().any(|(n, _)| n == "if-none-match");
        if index == 0 {
            full(
                &[
                    ("x-ttl", "1"),
                    ("etag", "\"v1\""),
                    ("x-marker", "first"),
                    ("cache-control", "max-age=1"),
                ],
                b"body",
            )
        } else if conditional {
            // A 304 that carries a new `cache-control` and a header of its own.
            Reply::Full {
                status: 304,
                headers: vec![
                    ("etag", "\"v1\"".into()),
                    ("x-ttl", "60".into()),
                    ("x-marker", "from-the-304".into()),
                    ("cache-control", "max-age=77".into()),
                ],
                body: vec![],
            }
        } else {
            full(&[("x-ttl", "60"), ("etag", "\"v2\"")], b"other")
        }
    });
    let first = get(&upstream, "GET", "/reval", &[]);
    assert_eq!(first.body, b"body");
    assert_eq!(first.header("x-marker"), Some("first"));
    std::thread::sleep(Duration::from_millis(1100));
    let second = get(&upstream, "GET", "/reval", &[("if-none-match", "\"zzz\"")]);
    assert_eq!(
        second.body, b"body",
        "the stored body answered after the 304"
    );
    assert_eq!(upstream.seen.lock().unwrap()[1].target, "/reval");
    let seen = upstream.seen.lock().unwrap().clone();
    assert_eq!(seen.len(), 2);
    let validators: Vec<&str> = seen[1]
        .headers
        .iter()
        .filter(|(n, _)| n == "if-none-match")
        .map(|(_, v)| v.as_str())
        .collect();
    assert_eq!(
        validators,
        vec!["\"v1\""],
        "the client's validator is replaced by the stored one"
    );
    // Pingora merges `cache-control`, `expires`, `cache-tag`, `cdn-cache-control`
    // and `etag` from the 304 into the stored head and nothing else: the
    // answer has the 304's `cache-control` and the stored `x-marker`. This is
    // why the gateway keeps the raw 304 itself and decides from that.
    assert_eq!(second.header("cache-control"), Some("max-age=77"));
    assert_eq!(second.header("x-marker"), Some("first"));
    // The entry was refreshed: the next request is a hit and the upstream is
    // not asked again (a stale entry would have been revalidated a third time).
    let third = get(&upstream, "GET", "/reval", &[]);
    assert_eq!(third.body, b"body");
    assert_eq!(third.header("x-marker"), Some("first"));
    assert_eq!(
        upstream.seen.lock().unwrap().len(),
        2,
        "the refreshed entry answered without the upstream"
    );
    assert_eq!(phases_of(&upstream).last().copied(), Some("hit"));
    assert!(
        rig().store.updates.load(Ordering::SeqCst) >= 1,
        "the 304 updated the stored head"
    );
}

// ---------------------------------------------------------------------------
// V9: the predictor remembers only what it is told to.

#[test]
fn v9_a_marked_key_skips_the_lookup_and_a_cacheable_answer_clears_the_mark() {
    let predictor = Predictor::<4>::new(16, Some(|reason| reason == "status"));
    let key = CacheKey::new("k", "");
    assert!(predictor.cacheable_prediction(&key));
    // The skip function returns true for "status": not remembered.
    assert_eq!(
        predictor.mark_uncacheable(&key, NoCacheReason::Custom("status")),
        None
    );
    assert!(predictor.cacheable_prediction(&key));
    // Any other custom reason is remembered.
    assert_eq!(
        predictor.mark_uncacheable(&key, NoCacheReason::Custom("set_cookie")),
        Some(true)
    );
    assert!(!predictor.cacheable_prediction(&key));
    // `mark_cacheable` returns false when it removed a mark and true when there
    // was none (the reverse of its documentation); the design ignores the value.
    assert!(!predictor.mark_cacheable(&key));
    assert!(predictor.cacheable_prediction(&key));
    assert!(predictor.mark_cacheable(&key));
}

// ---------------------------------------------------------------------------
// V11: the serialised head.

#[test]
fn v11_the_stored_head_keeps_duplicates_and_obs_text_and_fails_late_when_too_large() {
    let mut head = ResponseHeader::build(200, None).unwrap();
    head.append_header("x-dup", "one").unwrap();
    head.append_header("x-dup", "two").unwrap();
    head.insert_header("x-obs", &b"caf\xe9"[..]).unwrap();
    let now = SystemTime::now();
    let meta = CacheMeta::new(now + Duration::from_secs(5), now, 0, 0, head);
    let (internal, header) = meta.serialize().unwrap();
    let back = CacheMeta::deserialize(&internal, &header).unwrap();
    let dups: Vec<&[u8]> = back
        .headers()
        .get_all("x-dup")
        .iter()
        .map(|v| v.as_bytes())
        .collect();
    assert_eq!(dups, vec![&b"one"[..], &b"two"[..]]);
    assert_eq!(back.headers().get("x-obs").unwrap().as_bytes(), b"caf\xe9");

    // 300 headers serialise, and the failure appears when the meta is read.
    let mut big = ResponseHeader::build(200, None).unwrap();
    for i in 0..300 {
        big.append_header(format!("x-h-{i}"), "v").unwrap();
    }
    let meta = CacheMeta::new(now + Duration::from_secs(5), now, 0, 0, big);
    let wrote = meta.serialize();
    // The admission cap of the design: 128 headers still read back.
    let mut cap = ResponseHeader::build(200, None).unwrap();
    for i in 0..128 {
        cap.append_header(format!("x-h-{i}"), "v".repeat(100))
            .unwrap();
    }
    let cap_meta = CacheMeta::new(now + Duration::from_secs(5), now, 0, 0, cap);
    let (cap_internal, cap_header) = cap_meta.serialize().unwrap();
    assert!(CacheMeta::deserialize(&cap_internal, &cap_header).is_ok());
    let read = wrote
        .as_ref()
        .ok()
        .map(|(i, h)| CacheMeta::deserialize(i, h).is_ok());
    // It fails late: writing succeeds and reading does not, so an entry that
    // was stored cannot be read back. The gateway therefore refuses a head with
    // more than 128 lines when it is stored and drops an unreadable entry.
    assert!(wrote.is_ok(), "300 headers serialise");
    assert_eq!(read, Some(false), "and cannot be read back");
}
````

Run:

````bash
cargo test --locked -p gateway-runtime --test cache_contract -- --test-threads=4
````

Expected: `test result: ok. 10 passed` and `v3_the_hook_releases_oversize_waiters_together ... ok`

Run it three more times; the suite must pass every time. V3 is the only test that compares durations: the plain run must be at least 150 ms slower than the hooked one, a margin chosen well below the 0.4 s observed on a loaded machine.

Three mutation checks show that the repaired tests can fail. Each edit is reverted before the next.

Mutation check (the store ignores `update_meta`, so a 304 would refresh nothing). In `crates/gateway-runtime/tests/cache_contract.rs` replace

````rust
                entry.0 = internal;
                entry.1 = header;
````

with

````rust
                let _ = (internal, header);
````

then run `cargo test --locked -p gateway-runtime --test cache_contract -- --test-threads=4`. Expected: the run fails, and the failing tests include `v7_revalidation_sends_the_stored_validator_and_a_304_refreshes_the_entry`. Revert the edit before going on.

Mutation check (the lock age is longer than the slow upstream, so the herd is held to one request and the claim that it is not capped would not be noticed). In `crates/gateway-runtime/tests/cache_contract.rs` replace

````rust
const LOCK_AGE: Duration = Duration::from_millis(600);
````

with

````rust
const LOCK_AGE: Duration = Duration::from_millis(6000);
````

then run `cargo test --locked -p gateway-runtime --test cache_contract -- --test-threads=4`. Expected: the run fails, and the failing tests include `v8_a_slow_writer_lets_waiters_recompete_at_most_twice`. Revert the edit before going on.

Mutation check (300 headers become 100, which read back fine, so the late failure is no longer shown). In `crates/gateway-runtime/tests/cache_contract.rs` replace

````rust
    for i in 0..300 {
````

with

````rust
    for i in 0..100 {
````

then run `cargo test --locked -p gateway-runtime --test cache_contract -- --test-threads=4`. Expected: the run fails, and the failing tests include `v11_the_stored_head_keeps_duplicates_and_obs_text_and_fails_late_when_too_large`. Revert the edit before going on.

**V12 by reading.** The request header modifier of a route can only set, add or remove fixed strings; it cannot copy a value from another request header, so a header it sets is constant per route and cannot make two callers differ:

Run:

````bash
grep -n 'pub struct Operations' -A4 crates/gateway-config/src/filters.rs
````

Expected: `pub set: Vec<(String, String)>` and `pub add: Vec<(String, String)>`

Consequence: the spec's last `NOT_ENFORCED` row (a modifier that copies from the request) does not exist and is not implemented. V6 (HTTP/2 hit), V13 (managed hot enablement) and V14 (performance) are answered in Tasks 18, 19 and 20.

Commit:

````bash
git add crates/gateway-runtime/tests/cache_contract.rs
git commit -m "test: pin the Pingora cache behaviour the response cache design relies on"
````

### Task 3: Configuration: the store, the policy, defaults and validation

**Files:** `crates/gateway-config/src/model.rs`, `crates/gateway-config/src/response_cache.rs` (new), `crates/gateway-config/src/lib.rs`, `crates/gateway-config/src/compile.rs`, `crates/gateway-config/src/structure.rs`, `crates/gateway-policy/src/policy_set.rs`, `crates/gateway-config/tests/response_cache.rs` (new).

**Interfaces.** Consumes: `Spec`, `Policy::from_value`, `Problem`, `codes::{INVALID_VALUE, SCHEMA_VIOLATION, ...}`, `is_protected_request_header`. Produces:

- `Spec.response_cache_store: Option<ResponseCacheStore>`; `Policy::ResponseCache(ResponseCachePolicy)`; `CacheTtl`, `CachePartition { None, Principal, Tenant }`.
- `CompiledConfig.cache_store: Option<CompiledCacheStore>` and `CompiledRoute.cache: Option<Arc<CompiledCache>>`.
- `CompiledCacheStore { max_total_bytes: u64, max_entries: u64, max_fill_bytes: u64, fill_timeout_ms: u64 }`.
- `CompiledCache { policy_id, default_ttl_seconds: Option<u64>, max_ttl_seconds, negative_max_seconds, max_body_bytes, max_head_bytes, max_bytes: Option<u64>, vary, ignore_request_headers, bypass_request_headers, bypass_query_params, revision, partition, route_binds_cors }`.
- Constants `DEFAULT_*` and `ENTRY_OVERHEAD_BYTES`, provisionally 512 here; Task 10 measures the real overhead and changes it.

Validation follows spec section 5.3: ranges in `structure.rs`, cross-field rules in `compile.rs` through `response_cache::check`. Messages never contain values.

Start with the test; it does not compile yet.

Create `crates/gateway-config/tests/response_cache.rs`:

````rust
//! The `response_cache` policy and `response_cache_store` (E4a): parsing,
//! ranges, defaults and the cross-field rules of the design (section 5.3).

mod common;

use gateway_config::{
    CachePartition, CompileContext, ConfigError, Policy, codes, compile_config, parse_config,
};
use serde_json::{Value, json};

/// The minimal document with a store, one `response_cache` policy and the
/// echo route bound to it.
fn cached() -> Value {
    let mut doc = common::minimal();
    doc["spec"]["response_cache_store"] = json!({});
    doc["spec"]["policies"] = json!([{ "id": "catalog-cache", "kind": "response_cache" }]);
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache"]);
    doc
}

fn parse(doc: &Value) -> Result<gateway_config::NativeConfig, ConfigError> {
    parse_config(&common::bytes(doc))
}

fn compile(doc: &Value) -> Result<gateway_config::CompiledConfig, ConfigError> {
    compile_config(
        parse(doc).expect("document must parse"),
        &CompileContext::standalone(),
    )
}

fn refused(err: ConfigError) -> Vec<(&'static str, String)> {
    err.problems
        .into_iter()
        .map(|p| (p.code, p.pointer))
        .collect()
}

#[test]
fn defaults_are_resolved_by_compilation() {
    let config = compile(&cached()).unwrap();
    let store = config.cache_store.unwrap();
    assert_eq!(
        (
            store.max_total_bytes,
            store.max_entries,
            store.max_fill_bytes,
            store.fill_timeout_ms
        ),
        (67_108_864, 10_000, 16_777_216, 2_000)
    );
    let cache = config.routes[0].cache.as_ref().unwrap();
    assert_eq!(cache.policy_id, "catalog-cache");
    assert_eq!(
        (
            cache.default_ttl_seconds,
            cache.max_ttl_seconds,
            cache.negative_max_seconds
        ),
        (None, 300, 0)
    );
    assert_eq!(
        (cache.max_body_bytes, cache.max_head_bytes, cache.revision),
        (1_048_576, 16_384, 0)
    );
    assert_eq!(cache.partition, CachePartition::None);
    assert!(!cache.route_binds_cors);
}

#[test]
fn a_small_store_lowers_the_default_fill_budget() {
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_total_bytes": 8_388_608 });
    doc["spec"]["policies"][0]["max_body_bytes"] = json!(262_144);
    let store = compile(&doc).unwrap().cache_store.unwrap();
    assert_eq!(store.max_fill_bytes, 8_388_608);
}

#[test]
fn a_route_that_binds_cors_says_so() {
    let mut doc = cached();
    doc["spec"]["policies"].as_array_mut().unwrap().push(json!({
        "id": "open", "kind": "cors", "allow_origins": ["*"], "allow_methods": ["GET"]
    }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "open"]);
    assert!(
        compile(&doc).unwrap().routes[0]
            .cache
            .as_ref()
            .unwrap()
            .route_binds_cors
    );
}

#[test]
fn the_policy_round_trips_through_the_model() {
    let mut doc = cached();
    doc["spec"]["policies"][0] = json!({
        "id": "catalog-cache", "kind": "response_cache",
        "ttl": { "default_seconds": 60, "max_seconds": 300, "negative_max_seconds": 30 },
        "max_body_bytes": 1048576, "max_head_bytes": 16384, "max_bytes": 33554432,
        "vary": ["accept-language"], "ignore_request_headers": ["x-trace-flags"],
        "bypass_request_headers": [], "bypass_query_params": ["session"],
        "revision": 3, "partition": "none"
    });
    let config = parse(&doc).unwrap();
    let Policy::ResponseCache(policy) = &config.spec.policies[0] else {
        panic!("not a response_cache policy");
    };
    assert_eq!(policy.revision, Some(3));
    let back: Value = serde_json::from_slice(&serde_json::to_vec(&config).unwrap()).unwrap();
    assert_eq!(
        back["spec"]["policies"][0]["vary"],
        json!(["accept-language"])
    );
    assert!(
        back["spec"]["policies"][0]
            .get("bypass_request_headers")
            .is_none()
    );
}

#[test]
fn unknown_keys_and_values_are_refused_at_parse_time() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["extra"] = json!(1);
    assert_eq!(
        refused(parse(&doc).unwrap_err()),
        [(codes::UNKNOWN_FIELD, "/spec/policies/0/extra".into())]
    );
    let mut doc = cached();
    doc["spec"]["response_cache_store"]["nope"] = json!(1);
    assert_eq!(
        refused(parse(&doc).unwrap_err()),
        [(
            codes::UNKNOWN_FIELD,
            "/spec/response_cache_store/nope".into()
        )]
    );
    let mut doc = cached();
    doc["spec"]["policies"][0]["partition"] = json!("everyone");
    assert_eq!(
        refused(parse(&doc).unwrap_err())[0],
        (codes::INVALID_VALUE, "/spec/policies/0/partition".into())
    );
}

#[test]
fn every_range_is_enforced_with_its_own_pointer() {
    let cases = [
        (
            "/spec/response_cache_store/max_total_bytes",
            json!(1_048_575),
        ),
        ("/spec/response_cache_store/max_entries", json!(15)),
        ("/spec/response_cache_store/max_fill_bytes", json!(65_535)),
        ("/spec/response_cache_store/fill_timeout_ms", json!(199)),
        ("/spec/policies/0/ttl/default_seconds", json!(0)),
        ("/spec/policies/0/ttl/max_seconds", json!(86_401)),
        ("/spec/policies/0/ttl/negative_max_seconds", json!(3_601)),
        ("/spec/policies/0/max_body_bytes", json!(0)),
        ("/spec/policies/0/max_head_bytes", json!(1_023)),
        ("/spec/policies/0/max_bytes", json!(1_048_575)),
        ("/spec/policies/0/revision", json!(2_147_483_648u64)),
    ];
    for (pointer, bad) in cases {
        let mut doc = cached();
        if pointer.contains("/ttl/") {
            doc["spec"]["policies"][0]["ttl"] = json!({});
        }
        doc.pointer_mut(pointer.rsplit_once('/').unwrap().0)
            .unwrap()[pointer.rsplit_once('/').unwrap().1] = bad;
        let problems = refused(parse(&doc).unwrap_err());
        assert!(
            problems.contains(&(codes::SCHEMA_VIOLATION, pointer.to_string())),
            "{pointer}: {problems:?}"
        );
    }
}

#[test]
fn header_and_query_lists_are_bounded_lowercase_and_unique() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["Accept-Language", "x-a", "x-a"]);
    let problems = refused(parse(&doc).unwrap_err());
    assert!(problems.contains(&(codes::SCHEMA_VIOLATION, "/spec/policies/0/vary/0".into())));
    assert!(problems.contains(&(codes::SCHEMA_VIOLATION, "/spec/policies/0/vary/2".into())));
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] =
        json!((0..9).map(|i| format!("x-v-{i}")).collect::<Vec<_>>());
    assert!(
        refused(parse(&doc).unwrap_err())
            .contains(&(codes::SCHEMA_VIOLATION, "/spec/policies/0/vary".into()))
    );
    let mut doc = cached();
    doc["spec"]["policies"][0]["bypass_query_params"] = json!(["a", "a"]);
    assert!(refused(parse(&doc).unwrap_err()).contains(&(
        codes::SCHEMA_VIOLATION,
        "/spec/policies/0/bypass_query_params/1".into()
    )));
    // The schema's `queryName` refuses these characters; so must the binary,
    // or a name the console rejects would pass `gatewayd check` and never match.
    for bad in ["a=b", "a&b", "a#b", "a\"b", "a<b", "a b", ""] {
        let mut doc = cached();
        doc["spec"]["policies"][0]["bypass_query_params"] = json!([bad]);
        assert!(
            refused(parse(&doc).unwrap_err()).contains(&(
                codes::SCHEMA_VIOLATION,
                "/spec/policies/0/bypass_query_params/0".into()
            )),
            "{bad:?}"
        );
    }
}

#[test]
fn cross_field_rules_have_their_codes_and_pointers() {
    let mut cases: Vec<(&str, Value, (&'static str, &str))> = Vec::new();
    let mut doc = cached();
    doc["spec"]["policies"][0]["ttl"] = json!({ "default_seconds": 400, "max_seconds": 300 });
    cases.push((
        "default above max",
        doc,
        (codes::INVALID_VALUE, "/spec/policies/0/ttl/default_seconds"),
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["ttl"] = json!({ "negative_max_seconds": 400, "max_seconds": 300 });
    cases.push((
        "negative above max",
        doc,
        (
            codes::INVALID_VALUE,
            "/spec/policies/0/ttl/negative_max_seconds",
        ),
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_total_bytes": 4_194_304 });
    cases.push((
        "object above a quarter",
        doc,
        (codes::INVALID_VALUE, "/spec/policies/0/max_body_bytes"),
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "max_fill_bytes": 1_048_576 });
    cases.push((
        "fill cannot fit",
        doc,
        (codes::INVALID_VALUE, "/spec/policies/0/max_body_bytes"),
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] =
        json!({ "max_total_bytes": 1_048_576, "max_fill_bytes": 2_097_152 });
    cases.push((
        "fill above total",
        doc,
        (
            codes::INVALID_VALUE,
            "/spec/response_cache_store/max_fill_bytes",
        ),
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["max_bytes"] = json!(134_217_728);
    cases.push((
        "share above total",
        doc,
        (codes::INVALID_VALUE, "/spec/policies/0/max_bytes"),
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["authorization"]);
    cases.push((
        "vary of a credential",
        doc,
        (codes::INVALID_VALUE, "/spec/policies/0/vary/0"),
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["ignore_request_headers"] = json!(["if-none-match"]);
    cases.push((
        "ignored precondition",
        doc,
        (
            codes::INVALID_VALUE,
            "/spec/policies/0/ignore_request_headers/0",
        ),
    ));
    let mut doc = cached();
    doc["spec"]["policies"][0]["vary"] = json!(["x-a"]);
    doc["spec"]["policies"][0]["ignore_request_headers"] = json!(["x-a"]);
    cases.push((
        "one header in two lists",
        doc,
        (
            codes::CONFLICTING_POLICIES,
            "/spec/policies/0/ignore_request_headers/0",
        ),
    ));
    let mut doc = cached();
    doc["spec"]["response_cache_store"] = json!({ "fill_timeout_ms": 6_000 });
    cases.push((
        "three fills in half the deadline",
        doc,
        (
            codes::INVALID_VALUE,
            "/spec/response_cache_store/fill_timeout_ms",
        ),
    ));
    let mut doc = cached();
    doc["spec"]
        .as_object_mut()
        .unwrap()
        .remove("response_cache_store");
    cases.push((
        "no store",
        doc,
        (codes::MISSING_DEPENDENCY, "/spec/routes/0/policy_ids/0"),
    ));
    let mut doc = cached();
    doc["spec"]["policies"]
        .as_array_mut()
        .unwrap()
        .push(json!({ "id": "second", "kind": "response_cache" }));
    doc["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "second"]);
    cases.push((
        "two cache policies",
        doc,
        (codes::CONFLICTING_POLICIES, "/spec/routes/0/policy_ids"),
    ));
    let mut doc = cached();
    doc["spec"]["plugin_root"] = json!("/etc/gateway/plugins");
    doc["spec"]["lua_executor"] =
        json!({ "threads": 1, "queue_capacity": 8, "queue_timeout_ms": 5 });
    doc["spec"]["plugins"] = json!([{ "id": "p", "bundle": "p", "config": {} }]);
    doc["spec"]["routes"][0]["plugin_ids"] = json!(["p"]);
    cases.push((
        "plugins on a cached route",
        doc,
        (codes::CONFLICTING_PLUGINS, "/spec/routes/0/plugin_ids"),
    ));
    for (name, doc, expected) in cases {
        let problems = refused(
            compile_config(parse(&doc).unwrap(), &CompileContext::standalone()).unwrap_err(),
        );
        assert!(
            problems.contains(&(expected.0, expected.1.to_string())),
            "{name}: expected {expected:?} in {problems:?}"
        );
    }
}

#[test]
fn bypass_request_headers_may_name_a_header_the_cache_decides() {
    let mut doc = cached();
    doc["spec"]["policies"][0]["bypass_request_headers"] = json!(["authorization", "x-debug"]);
    compile(&doc).unwrap();
}

#[test]
fn a_store_without_a_policy_compiles() {
    let mut doc = common::minimal();
    doc["spec"]["response_cache_store"] = json!({});
    assert!(compile(&doc).unwrap().routes[0].cache.is_none());
}
````

Run:

````bash
cargo test --locked -p gateway-config --test response_cache
````

Expected: the command fails with `error`.

Change `crates/gateway-config/src/model.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/src/model.rs
+++ b/crates/gateway-config/src/model.rs
@@ -53,6 +53,9 @@
     /// External plugin servers (C4). Never written when empty.
     #[serde(default, skip_serializing_if = "Vec::is_empty")]
     pub plugin_servers: Vec<PluginServer>,
+    /// Sizing of the process-wide response cache (E4). Absent: no cache.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub response_cache_store: Option<ResponseCacheStore>,
 }
 
 #[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
@@ -524,6 +527,8 @@
     IpAccess(IpAccessPolicy),
     #[serde(rename = "cors")]
     Cors(CorsPolicy),
+    #[serde(rename = "response_cache")]
+    ResponseCache(ResponseCachePolicy),
 }
 
 /// Reads `kind` first, then deserializes the matching struct on its own so the
@@ -534,7 +539,13 @@
         use serde::de::Error;
         use serde_json::Value;
 
-        const KINDS: &[&str] = &["local_rate_limit", "jwt", "ip_access", "cors"];
+        const KINDS: &[&str] = &[
+            "local_rate_limit",
+            "jwt",
+            "ip_access",
+            "cors",
+            "response_cache",
+        ];
 
         let Value::Object(mut object) = Value::deserialize(deserializer)? else {
             return Err(D::Error::custom("invalid value, expected a policy object"));
@@ -555,6 +566,7 @@
             "jwt" => from_value(value).map(Policy::Jwt),
             "ip_access" => from_value(value).map(Policy::IpAccess),
             "cors" => from_value(value).map(Policy::Cors),
+            "response_cache" => from_value(value).map(Policy::ResponseCache),
             other => Err(nested(
                 "/kind",
                 &D::Error::unknown_variant(other, KINDS).to_string(),
@@ -579,6 +591,7 @@
             Policy::Jwt(p) => &p.id,
             Policy::IpAccess(p) => &p.id,
             Policy::Cors(p) => &p.id,
+            Policy::ResponseCache(p) => &p.id,
         }
     }
 }
@@ -650,6 +663,80 @@
     /// Absent: no `Access-Control-Max-Age` header.
     #[serde(default, skip_serializing_if = "Option::is_none")]
     pub max_age_seconds: Option<u64>,
+}
+
+/// `spec.response_cache_store` (E4): the sizing of the one process-wide
+/// store. Absent fields take the defaults of `compile_config`.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct ResponseCacheStore {
+    /// Default 67108864.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_total_bytes: Option<u64>,
+    /// Default 10000.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_entries: Option<u64>,
+    /// Default `min(16 MiB, max_total_bytes)`.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_fill_bytes: Option<u64>,
+    /// Default 2000.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub fill_timeout_ms: Option<u64>,
+}
+
+/// `kind: response_cache` (E4a): the opt-in cache of one route.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct ResponseCachePolicy {
+    pub id: String,
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub ttl: Option<CacheTtl>,
+    /// Default 1048576.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_body_bytes: Option<u64>,
+    /// Default 16384.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_head_bytes: Option<u64>,
+    /// Optional byte share of this route in the store.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_bytes: Option<u64>,
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub vary: Vec<String>,
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub ignore_request_headers: Vec<String>,
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub bypass_request_headers: Vec<String>,
+    #[serde(default, skip_serializing_if = "Vec::is_empty")]
+    pub bypass_query_params: Vec<String>,
+    /// Default 0. Part of the route fingerprint.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub revision: Option<u64>,
+    /// Default `none`.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub partition: Option<CachePartition>,
+}
+
+/// `response_cache.ttl`.
+#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(deny_unknown_fields)]
+pub struct CacheTtl {
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub default_seconds: Option<u64>,
+    /// Default 300.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub max_seconds: Option<u64>,
+    /// Default 0: 404 and 410 are not stored.
+    #[serde(default, skip_serializing_if = "Option::is_none")]
+    pub negative_max_seconds: Option<u64>,
+}
+
+/// Who may share an entry. E4a runs `none` only; the others are E4b.
+#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
+#[serde(rename_all = "snake_case")]
+pub enum CachePartition {
+    None,
+    Principal,
+    Tenant,
 }
 
 /// One `spec.plugins[]` entry: a Lua bundle (the original form, `kind` absent
PATCH
````

Change `crates/gateway-config/src/lib.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/src/lib.rs
+++ b/crates/gateway-config/src/lib.rs
@@ -14,6 +14,7 @@
 mod protected;
 mod python_plugin;
 mod request;
+mod response_cache;
 mod route;
 mod structure;
 
@@ -49,4 +50,9 @@
     MAX_PLUGIN_HEADER_VALUE_BYTES, MAX_PLUGIN_PATH_BYTES,
 };
 pub use request::{RequestMeta, RequestMetaError};
+pub use response_cache::{
+    CompiledCache, CompiledCacheStore, DEFAULT_FILL_TIMEOUT_MS, DEFAULT_MAX_BODY_BYTES,
+    DEFAULT_MAX_ENTRIES, DEFAULT_MAX_FILL_BYTES, DEFAULT_MAX_HEAD_BYTES, DEFAULT_MAX_TOTAL_BYTES,
+    DEFAULT_MAX_TTL_SECONDS, ENTRY_OVERHEAD_BYTES, is_decided_by_cache,
+};
 pub use route::{select_route, select_route_match};
PATCH
````

Change `crates/gateway-config/src/compile.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/src/compile.rs
+++ b/crates/gateway-config/src/compile.rs
@@ -13,6 +13,9 @@
 use crate::python_plugin::{
     CompiledPluginServer, CompiledPythonPlugin, check_owned_conflicts, compile_python_plugin,
     compile_server,
+};
+use crate::response_cache::{
+    self, CompiledCache, CompiledCacheStore, compile_policy, compile_store,
 };
 
 /// Inputs that change how a configuration compiles. Standalone file mode is
@@ -46,6 +49,8 @@
     /// order (C4). A route's `plugin_ids` mixes Lua and Python ids: look an
     /// id up with `python_plugin`.
     pub python_plugins: Vec<CompiledPythonPlugin>,
+    /// `spec.response_cache_store`, defaults resolved (E4).
+    pub cache_store: Option<CompiledCacheStore>,
 }
 
 impl CompiledConfig {
@@ -202,6 +207,8 @@
     pub cors: Option<Arc<CompiledCors>>,
     /// `None` when the route has no `filters` (E1b).
     pub filters: Option<CompiledFilters>,
+    /// The route's `response_cache` policy (at most one; E4).
+    pub cache: Option<Arc<CompiledCache>>,
 }
 
 #[derive(Debug, Clone, PartialEq, Eq)]
@@ -388,9 +395,11 @@
             Policy::Cors(c) => {
                 cors_policies.insert(&c.id, Arc::new(compile_cors(c, &p, &mut problems)));
             }
-            Policy::LocalRateLimit(_) | Policy::Jwt(_) => {}
-        }
-    }
+            Policy::LocalRateLimit(_) | Policy::Jwt(_) | Policy::ResponseCache(_) => {}
+        }
+    }
+    let cache_store = spec.response_cache_store.as_ref().map(compile_store);
+    response_cache::check(spec, cache_store.as_ref(), &policy_ids, &mut problems);
 
     // Plugin servers and the Python entries that use them (C4).
     let mut plugin_servers = Vec::new();
@@ -506,6 +515,18 @@
                 .collect(),
             cors: dedup_ids(&r.policy_ids).find_map(|id| cors_policies.get(id).cloned()),
             filters: compile_filters(r, &p, &mut problems),
+            cache: dedup_ids(&r.policy_ids).find_map(|id| {
+                let &index = policy_ids.get(id)?;
+                let Policy::ResponseCache(policy) = &spec.policies[index] else {
+                    return None;
+                };
+                let binds_cors = dedup_ids(&r.policy_ids).any(|other| {
+                    policy_ids
+                        .get(other)
+                        .is_some_and(|&k| matches!(spec.policies[k], Policy::Cors(_)))
+                });
+                Some(Arc::new(compile_policy(policy, binds_cors)))
+            }),
         });
     }
 
@@ -579,6 +600,7 @@
         order,
         plugin_servers,
         python_plugins,
+        cache_store,
     })
 }
 
PATCH
````

Change `crates/gateway-config/src/structure.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/src/structure.rs
+++ b/crates/gateway-config/src/structure.rs
@@ -228,6 +228,7 @@
                 c.cidr_list(&format!("{p}/deny"), &a.deny, 0);
             }
             Policy::Cors(cors) => check_cors(&mut c, &p, cors),
+            Policy::ResponseCache(cache) => check_response_cache(&mut c, &p, cache),
         }
     }
 
@@ -241,6 +242,33 @@
     }
     for (i, server) in spec.plugin_servers.iter().enumerate() {
         check_plugin_server(&mut c, &format!("/spec/plugin_servers/{i}"), server);
+    }
+    if let Some(store) = &spec.response_cache_store {
+        let p = "/spec/response_cache_store";
+        c.opt_range(
+            &format!("{p}/max_total_bytes"),
+            store.max_total_bytes,
+            1_048_576,
+            17_179_869_184,
+        );
+        c.opt_range(
+            &format!("{p}/max_entries"),
+            store.max_entries,
+            16,
+            10_000_000,
+        );
+        c.opt_range(
+            &format!("{p}/max_fill_bytes"),
+            store.max_fill_bytes,
+            65_536,
+            17_179_869_184,
+        );
+        c.opt_range(
+            &format!("{p}/fill_timeout_ms"),
+            store.fill_timeout_ms,
+            200,
+            60_000,
+        );
     }
     if let Some(root) = &spec.plugin_root {
         c.length("/spec/plugin_root", root, 1, 512);
@@ -462,6 +490,67 @@
         0,
         86_400,
     );
+}
+
+/// `kind: response_cache` (E4): ranges, counts and header-name shapes. The
+/// cross-field rules live in `response_cache.rs`.
+fn check_response_cache(c: &mut Checker, p: &str, cache: &ResponseCachePolicy) {
+    if let Some(ttl) = &cache.ttl {
+        c.opt_range(
+            &format!("{p}/ttl/default_seconds"),
+            ttl.default_seconds,
+            1,
+            86_400,
+        );
+        c.opt_range(&format!("{p}/ttl/max_seconds"), ttl.max_seconds, 1, 86_400);
+        c.opt_range(
+            &format!("{p}/ttl/negative_max_seconds"),
+            ttl.negative_max_seconds,
+            0,
+            3_600,
+        );
+    }
+    c.opt_range(
+        &format!("{p}/max_body_bytes"),
+        cache.max_body_bytes,
+        1,
+        67_108_864,
+    );
+    c.opt_range(
+        &format!("{p}/max_head_bytes"),
+        cache.max_head_bytes,
+        1024,
+        65_536,
+    );
+    c.opt_range(
+        &format!("{p}/max_bytes"),
+        cache.max_bytes,
+        1_048_576,
+        17_179_869_184,
+    );
+    c.opt_range(&format!("{p}/revision"), cache.revision, 0, 2_147_483_647);
+    c.header_names(&format!("{p}/vary"), &cache.vary, 0, 8);
+    c.header_names(
+        &format!("{p}/ignore_request_headers"),
+        &cache.ignore_request_headers,
+        0,
+        16,
+    );
+    c.header_names(
+        &format!("{p}/bypass_request_headers"),
+        &cache.bypass_request_headers,
+        0,
+        16,
+    );
+    // Query parameter names are matched byte for byte against the undecoded
+    // query, so they follow the same character rule as the route filters (the
+    // schema's `queryName`): a name with `=` could never match.
+    let params = format!("{p}/bypass_query_params");
+    c.max_items(&params, cache.bypass_query_params.len(), 16);
+    for (j, name) in cache.bypass_query_params.iter().enumerate() {
+        check_query_name(c, &format!("{params}/{j}"), name);
+    }
+    c.unique(&params, &cache.bypass_query_params);
 }
 
 /// Route `filters` (E1b): counts, lengths, patterns, protected names and
PATCH
````

Change `crates/gateway-policy/src/policy_set.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-policy/src/policy_set.rs
+++ b/crates/gateway-policy/src/policy_set.rs
@@ -127,7 +127,7 @@
             key: limit.key,
             limiter: RateLimiter::new(limit.rate_per_second, limit.burst),
         },
-        Policy::IpAccess(_) | Policy::Cors(_) => PolicyState::Native,
+        Policy::IpAccess(_) | Policy::Cors(_) | Policy::ResponseCache(_) => PolicyState::Native,
     })
 }
 
@@ -167,7 +167,7 @@
                 let kind = match policy {
                     Policy::Jwt(_) => Some("jwks"),
                     Policy::LocalRateLimit(_) => Some("rate_limit"),
-                    Policy::IpAccess(_) | Policy::Cors(_) => None,
+                    Policy::IpAccess(_) | Policy::Cors(_) | Policy::ResponseCache(_) => None,
                 };
                 if let Some(kind) = kind {
                     resets.push(StateReset {
PATCH
````

Create `crates/gateway-config/src/response_cache.rs`:

````rust
//! The response cache (E4): the compiled form of `spec.response_cache_store`
//! and of the `response_cache` policy, and the cross-field rules that
//! `structure.rs` (shapes and ranges) leaves to compilation.

use crate::error::{Problem, codes};
use crate::model::{CachePartition, Policy, ResponseCachePolicy, ResponseCacheStore, Route, Spec};
use crate::protected::is_protected_request_header;
use std::collections::{HashMap, HashSet};

pub const DEFAULT_MAX_TOTAL_BYTES: u64 = 67_108_864;
pub const DEFAULT_MAX_ENTRIES: u64 = 10_000;
pub const DEFAULT_MAX_FILL_BYTES: u64 = 16_777_216;
pub const DEFAULT_FILL_TIMEOUT_MS: u64 = 2_000;
pub const DEFAULT_MAX_TTL_SECONDS: u64 = 300;
pub const DEFAULT_MAX_BODY_BYTES: u64 = 1_048_576;
pub const DEFAULT_MAX_HEAD_BYTES: u64 = 16_384;
/// What an entry costs besides its body and head until the store measures it
/// (the key, the map slot, the metadata and the buffer's bookkeeping).
pub const ENTRY_OVERHEAD_BYTES: u64 = 512;

/// `spec.response_cache_store` with every default resolved.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct CompiledCacheStore {
    pub max_total_bytes: u64,
    pub max_entries: u64,
    pub max_fill_bytes: u64,
    pub fill_timeout_ms: u64,
}

/// The `response_cache` policy of one route with every default resolved.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CompiledCache {
    pub policy_id: String,
    pub default_ttl_seconds: Option<u64>,
    pub max_ttl_seconds: u64,
    pub negative_max_seconds: u64,
    pub max_body_bytes: u64,
    pub max_head_bytes: u64,
    pub max_bytes: Option<u64>,
    pub vary: Vec<String>,
    pub ignore_request_headers: Vec<String>,
    pub bypass_request_headers: Vec<String>,
    pub bypass_query_params: Vec<String>,
    pub revision: u64,
    pub partition: CachePartition,
    /// Whether the route binds a `cors` policy: it changes what is stored and
    /// what is sent upstream, so it is part of the route fingerprint.
    pub route_binds_cors: bool,
}

pub(crate) fn compile_store(store: &ResponseCacheStore) -> CompiledCacheStore {
    let max_total_bytes = store.max_total_bytes.unwrap_or(DEFAULT_MAX_TOTAL_BYTES);
    CompiledCacheStore {
        max_total_bytes,
        max_entries: store.max_entries.unwrap_or(DEFAULT_MAX_ENTRIES),
        max_fill_bytes: store
            .max_fill_bytes
            .unwrap_or_else(|| DEFAULT_MAX_FILL_BYTES.min(max_total_bytes)),
        fill_timeout_ms: store.fill_timeout_ms.unwrap_or(DEFAULT_FILL_TIMEOUT_MS),
    }
}

pub(crate) fn compile_policy(
    policy: &ResponseCachePolicy,
    route_binds_cors: bool,
) -> CompiledCache {
    let ttl = policy.ttl.as_ref();
    CompiledCache {
        policy_id: policy.id.clone(),
        default_ttl_seconds: ttl.and_then(|t| t.default_seconds),
        max_ttl_seconds: ttl
            .and_then(|t| t.max_seconds)
            .unwrap_or(DEFAULT_MAX_TTL_SECONDS),
        negative_max_seconds: ttl.and_then(|t| t.negative_max_seconds).unwrap_or(0),
        max_body_bytes: policy.max_body_bytes.unwrap_or(DEFAULT_MAX_BODY_BYTES),
        max_head_bytes: policy.max_head_bytes.unwrap_or(DEFAULT_MAX_HEAD_BYTES),
        max_bytes: policy.max_bytes,
        vary: policy.vary.clone(),
        ignore_request_headers: policy.ignore_request_headers.clone(),
        bypass_request_headers: policy.bypass_request_headers.clone(),
        bypass_query_params: policy.bypass_query_params.clone(),
        revision: policy.revision.unwrap_or(0),
        partition: policy.partition.unwrap_or(CachePartition::None),
        route_binds_cors,
    }
}

/// True for a request header the cache decides on itself, so an operator can
/// neither key nor ignore it (the protected request headers of E1b plus the
/// ones that select a representation, a method or an origin).
pub fn is_decided_by_cache(name: &str) -> bool {
    let name = name.to_ascii_lowercase();
    is_protected_request_header(&name)
        || matches!(
            name.as_str(),
            "range" | "origin" | "cookie2" | "x-method-override" | "x-http-method-override"
        )
        || name.starts_with("if-")
        || name.starts_with("x-http-method")
        || name.starts_with("x-zaaf-auth")
}

/// The cross-field and cross-object rules of the design (section 5.3).
/// `policy_index` maps a policy id to its position in `spec.policies`.
pub(crate) fn check(
    spec: &Spec,
    store: Option<&CompiledCacheStore>,
    policy_index: &HashMap<&str, usize>,
    problems: &mut Vec<Problem>,
) {
    if let Some(store) = store
        && spec
            .response_cache_store
            .as_ref()
            .is_some_and(|raw| raw.max_fill_bytes.is_some())
        && store.max_fill_bytes > store.max_total_bytes
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            "/spec/response_cache_store/max_fill_bytes",
            "max_fill_bytes must not exceed max_total_bytes",
        ));
    }
    let mut bound_total_ms: Vec<u64> = Vec::new();
    for (i, route) in spec.routes.iter().enumerate() {
        let cache_policies = bound_policies(route, spec, policy_index);
        let pointer = format!("/spec/routes/{i}/policy_ids");
        if cache_policies.len() > 1 {
            problems.push(Problem::new(
                codes::CONFLICTING_POLICIES,
                pointer.clone(),
                "a route can bind at most one response_cache policy",
            ));
        }
        let Some(&(position, _)) = cache_policies.first() else {
            continue;
        };
        if store.is_none() {
            problems.push(Problem::new(
                codes::MISSING_DEPENDENCY,
                format!("{pointer}/{position}"),
                "response_cache needs spec.response_cache_store",
            ));
        }
        if !route.plugin_ids.is_empty() {
            problems.push(Problem::new(
                codes::CONFLICTING_PLUGINS,
                format!("/spec/routes/{i}/plugin_ids"),
                "a route with response_cache cannot bind plugins",
            ));
        }
        let total = route.total_timeout_ms.unwrap_or(spec.timeouts.total_ms);
        if total > 0 {
            bound_total_ms.push(total);
        }
    }
    if let Some(store) = store
        && bound_total_ms
            .iter()
            .any(|total| store.fill_timeout_ms.saturating_mul(3) > total / 2)
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            "/spec/response_cache_store/fill_timeout_ms",
            "three fill timeouts must fit in half of the total timeout of a route that binds response_cache",
        ));
    }
    for (i, policy) in spec.policies.iter().enumerate() {
        let Policy::ResponseCache(policy) = policy else {
            continue;
        };
        check_policy(policy, i, store, problems);
    }
}

/// The `response_cache` policies a route binds, once each, as
/// `(position in policy_ids, policy)`.
fn bound_policies<'a>(
    route: &Route,
    spec: &'a Spec,
    policy_index: &HashMap<&str, usize>,
) -> Vec<(usize, &'a ResponseCachePolicy)> {
    let mut seen = HashSet::new();
    route
        .policy_ids
        .iter()
        .enumerate()
        .filter_map(|(j, id)| {
            let &p = policy_index.get(id.as_str())?;
            let Policy::ResponseCache(policy) = &spec.policies[p] else {
                return None;
            };
            seen.insert(p).then_some((j, policy))
        })
        .collect()
}

fn check_policy(
    policy: &ResponseCachePolicy,
    index: usize,
    store: Option<&CompiledCacheStore>,
    problems: &mut Vec<Problem>,
) {
    let p = format!("/spec/policies/{index}");
    let compiled = compile_policy(policy, false);
    if let Some(default) = compiled.default_ttl_seconds
        && default > compiled.max_ttl_seconds
    {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{p}/ttl/default_seconds"),
            "default_seconds must not exceed max_seconds",
        ));
    }
    if compiled.negative_max_seconds > compiled.max_ttl_seconds {
        problems.push(Problem::new(
            codes::INVALID_VALUE,
            format!("{p}/ttl/negative_max_seconds"),
            "negative_max_seconds must not exceed max_seconds",
        ));
    }
    let object = compiled.max_body_bytes + compiled.max_head_bytes + ENTRY_OVERHEAD_BYTES;
    if let Some(store) = store {
        let room = compiled
            .max_bytes
            .unwrap_or(store.max_total_bytes)
            .min(store.max_total_bytes);
        if object > room / 4 {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/max_body_bytes"),
                "an object must not exceed a quarter of response_cache_store.max_total_bytes (or of max_bytes)",
            ));
        }
        // A chunked body grows by doubling, so a fill can hold twice the body.
        if 2 * compiled.max_body_bytes + compiled.max_head_bytes > store.max_fill_bytes {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/max_body_bytes"),
                "a fill of this size cannot fit in response_cache_store.max_fill_bytes",
            ));
        }
        if compiled
            .max_bytes
            .is_some_and(|m| m > store.max_total_bytes)
        {
            problems.push(Problem::new(
                codes::INVALID_VALUE,
                format!("{p}/max_bytes"),
                "max_bytes must not exceed response_cache_store.max_total_bytes",
            ));
        }
    }
    let lists: [(&str, &Vec<String>); 3] = [
        ("vary", &policy.vary),
        ("ignore_request_headers", &policy.ignore_request_headers),
        ("bypass_request_headers", &policy.bypass_request_headers),
    ];
    let mut owner: HashMap<&str, &str> = HashMap::new();
    for (field, names) in lists {
        for (j, name) in names.iter().enumerate() {
            if field != "bypass_request_headers" && is_decided_by_cache(name) {
                problems.push(Problem::new(
                    codes::INVALID_VALUE,
                    format!("{p}/{field}/{j}"),
                    "is decided by the cache and cannot be keyed or ignored",
                ));
            }
            match owner.get(name.as_str()) {
                Some(first) if *first != field => {
                    problems.push(Problem::new(
                        codes::CONFLICTING_POLICIES,
                        format!("{p}/{field}/{j}"),
                        "a header can be listed in only one of vary, ignore_request_headers, bypass_request_headers",
                    ));
                }
                Some(_) => {}
                None => {
                    owner.insert(name.as_str(), field);
                }
            }
        }
    }
}
````

`ENTRY_OVERHEAD_BYTES` is a placeholder until Task 10 measures it.

Run:

````bash
cargo test --locked -p gateway-config -p gateway-policy
````

Expected: `test result: ok. 10 passed` and `response_cache`

Run:

````bash
cargo clippy --locked -p gateway-config -p gateway-policy --all-targets -- -D warnings
````

Expected: `Finished`

Run:

````bash
cargo fmt --all -- --check
````

Expected: the command succeeds.

Commit:

````bash
git add crates/gateway-config/src/model.rs \
  crates/gateway-config/src/response_cache.rs \
  crates/gateway-config/src/lib.rs \
  crates/gateway-config/src/compile.rs \
  crates/gateway-config/src/structure.rs \
  crates/gateway-policy/src/policy_set.rs \
  crates/gateway-config/tests/response_cache.rs
git commit -m "feat(config): add response_cache_store and the response_cache policy with their validation"
````

### Task 4: The JSON schema and the console contract

**Files:** `contracts/config/native-v1alpha1.schema.json`, and the generated `apps/web-console/src/contract/native-config.ts` and `apps/web-console/src/schema/generated/nativeValidator.js`.

**Interfaces.** Produces: `spec.response_cache_store` (with `default` annotations) and the `response_cache` branch of `$defs/policy`, both with `additionalProperties: false`. The two generated files are never edited by hand; the web workflow checks them with `--check`.

Change `contracts/config/native-v1alpha1.schema.json` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/contracts/config/native-v1alpha1.schema.json
+++ b/contracts/config/native-v1alpha1.schema.json
@@ -199,6 +199,36 @@
           },
           "minItems": 0,
           "default": []
+        },
+        "response_cache_store": {
+          "type": "object",
+          "properties": {
+            "max_total_bytes": {
+              "type": "integer",
+              "minimum": 1048576,
+              "maximum": 17179869184,
+              "default": 67108864
+            },
+            "max_entries": {
+              "type": "integer",
+              "minimum": 16,
+              "maximum": 10000000,
+              "default": 10000
+            },
+            "max_fill_bytes": {
+              "type": "integer",
+              "minimum": 65536,
+              "maximum": 17179869184,
+              "default": 16777216
+            },
+            "fill_timeout_ms": {
+              "type": "integer",
+              "minimum": 200,
+              "maximum": 60000,
+              "default": 2000
+            }
+          },
+          "additionalProperties": false
         }
       },
       "required": [
@@ -968,6 +998,113 @@
             "allow_methods"
           ],
           "additionalProperties": false
+        },
+        {
+          "type": "object",
+          "properties": {
+            "id": {
+              "type": "string",
+              "pattern": "^[a-z][a-z0-9-]{0,62}$"
+            },
+            "kind": {
+              "const": "response_cache"
+            },
+            "ttl": {
+              "type": "object",
+              "properties": {
+                "default_seconds": {
+                  "type": "integer",
+                  "minimum": 1,
+                  "maximum": 86400
+                },
+                "max_seconds": {
+                  "type": "integer",
+                  "minimum": 1,
+                  "maximum": 86400,
+                  "default": 300
+                },
+                "negative_max_seconds": {
+                  "type": "integer",
+                  "minimum": 0,
+                  "maximum": 3600,
+                  "default": 0
+                }
+              },
+              "additionalProperties": false
+            },
+            "max_body_bytes": {
+              "type": "integer",
+              "minimum": 1,
+              "maximum": 67108864,
+              "default": 1048576
+            },
+            "max_head_bytes": {
+              "type": "integer",
+              "minimum": 1024,
+              "maximum": 65536,
+              "default": 16384
+            },
+            "max_bytes": {
+              "type": "integer",
+              "minimum": 1048576,
+              "maximum": 17179869184
+            },
+            "vary": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/headerName"
+              },
+              "maxItems": 8,
+              "uniqueItems": true,
+              "default": []
+            },
+            "ignore_request_headers": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/headerName"
+              },
+              "maxItems": 16,
+              "uniqueItems": true,
+              "default": []
+            },
+            "bypass_request_headers": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/headerName"
+              },
+              "maxItems": 16,
+              "uniqueItems": true,
+              "default": []
+            },
+            "bypass_query_params": {
+              "type": "array",
+              "items": {
+                "$ref": "#/$defs/queryName"
+              },
+              "maxItems": 16,
+              "uniqueItems": true,
+              "default": []
+            },
+            "revision": {
+              "type": "integer",
+              "minimum": 0,
+              "maximum": 2147483647,
+              "default": 0
+            },
+            "partition": {
+              "enum": [
+                "none",
+                "principal",
+                "tenant"
+              ],
+              "default": "none"
+            }
+          },
+          "required": [
+            "id",
+            "kind"
+          ],
+          "additionalProperties": false
         }
       ]
     },
PATCH
````

Run:

````bash
cd apps/web-console && node scripts/gen-types.mjs --check
````

Expected: the command fails with `is stale`.

Run:

````bash
cd apps/web-console && node scripts/gen-types.mjs && node scripts/gen-validator.mjs
````

Expected: the command succeeds.

Run:

````bash
cd apps/web-console && node scripts/gen-types.mjs --check && node scripts/gen-validator.mjs --check
````

Expected: `Contract types are up to date.` and `The schema validator is up to date.`

Run:

````bash
cargo test --locked -p gateway-config
````

Expected: `test result: ok.`

Commit:

````bash
git add contracts/config/native-v1alpha1.schema.json \
  apps/web-console/src/contract/native-config.ts \
  apps/web-console/src/schema/generated/nativeValidator.js
git commit -m "feat(contract): describe response_cache_store and the response_cache policy in the config schema"
````

### Task 5: An example configuration with the cache

**Files:** `examples/standalone/gateway-cache.json` (new), `crates/gateway-config/tests/parse.rs`, `crates/gateway-config/tests/compile.rs`, `crates/gateway-runtime/tests/runtime.rs`.

**Interfaces.** Produces: one document, `standalone-cache`: a `GET`/`HEAD` route bound to policy `catalog-cache` (`ttl.default_seconds` 60, `ttl.max_seconds` 300, `vary: ["accept-language"]`) and `response_cache_store: {}`. The three test files list every example; each gets the new name.

Change `crates/gateway-config/tests/parse.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/tests/parse.rs
+++ b/crates/gateway-config/tests/parse.rs
@@ -20,6 +20,7 @@
         "gateway-versioning.json",
         "gateway-python.json",
         "gateway-demo.json",
+        "gateway-cache.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
PATCH
````

Change `crates/gateway-config/tests/compile.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/tests/compile.rs
+++ b/crates/gateway-config/tests/compile.rs
@@ -42,6 +42,7 @@
         "gateway-edge.json",
         "gateway-versioning.json",
         "gateway-python.json",
+        "gateway-cache.json",
     ] {
         let path = format!(
             "{}/../../examples/standalone/{name}",
PATCH
````

Change `crates/gateway-runtime/tests/runtime.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/tests/runtime.rs
+++ b/crates/gateway-runtime/tests/runtime.rs
@@ -39,6 +39,7 @@
         "gateway-edge.json",
         "gateway-versioning.json",
         "gateway-python.json",
+        "gateway-cache.json",
     ] {
         let unavailable = unavailable_capabilities(&compile(&example(name)));
         assert!(
PATCH
````

Run:

````bash
cargo test --locked -p gateway-config --test parse
````

Expected: the command fails with `all_shipped_examples_parse ... FAILED`.

Create `examples/standalone/gateway-cache.json`:

````json
{
  "apiVersion": "gateway.example.org/v1alpha1",
  "kind": "GatewayConfig",
  "metadata": {
    "name": "standalone-cache"
  },
  "spec": {
    "listeners": [
      {
        "id": "http",
        "address": "127.0.0.1:8080",
        "protocol": "HTTP",
        "http2": false
      }
    ],
    "admin": {
      "socket_path": "/run/gateway/admin.sock"
    },
    "telemetry": {
      "metrics_address": "127.0.0.1:9090",
      "log_level": "info"
    },
    "limits": {
      "max_in_flight": 1024,
      "max_header_bytes": 32768,
      "max_body_bytes": 16777216
    },
    "timeouts": {
      "connect_ms": 1000,
      "upstream_header_ms": 5000,
      "idle_ms": 60000,
      "total_ms": 0
    },
    "backends": [
      {
        "id": "echo",
        "protocol": "HTTP1",
        "load_balancing": "round_robin",
        "endpoints": [
          {
            "address": "127.0.0.1:9000",
            "weight": 1
          }
        ],
        "tls": {
          "enabled": false
        }
      }
    ],
    "routes": [
      {
        "id": "echo-route",
        "listener_id": "http",
        "hostnames": [
          "api.localhost"
        ],
        "matches": [
          {
            "path": {
              "type": "PathPrefix",
              "value": "/api"
            },
            "methods": [
              "GET",
              "HEAD"
            ]
          }
        ],
        "action": {
          "type": "forward",
          "backend_refs": [
            {
              "backend_id": "echo",
              "weight": 1
            }
          ]
        },
        "policy_ids": [
          "catalog-cache"
        ],
        "plugin_ids": []
      }
    ],
    "policies": [
      {
        "id": "catalog-cache",
        "kind": "response_cache",
        "ttl": {
          "default_seconds": 60,
          "max_seconds": 300
        },
        "vary": [
          "accept-language"
        ]
      }
    ],
    "plugins": [],
    "response_cache_store": {}
  }
}
````

Run:

````bash
cargo test --locked -p gateway-config --test parse --test compile
````

Expected: `test result: ok.`

Run:

````bash
cargo test --locked -p gateway-runtime --test runtime
````

Expected: `test result: ok.`

Run:

````bash
cargo run --locked -q -p gatewayd -- check --config examples/standalone/gateway-cache.json
````

Expected: `configuration `standalone-cache` is valid`

Commit:

````bash
git add examples/standalone/gateway-cache.json \
  crates/gateway-config/tests/parse.rs \
  crates/gateway-config/tests/compile.rs \
  crates/gateway-runtime/tests/runtime.rs
git commit -m "docs(examples): add gateway-cache.json, a route with the response cache"
````

### Task 6: The closed reason sets

**Files:** `crates/gateway-runtime/src/cache/mod.rs` (new), `crates/gateway-runtime/src/lib.rs`.

**Interfaces.** Produces:

- `pub enum Bypass` (17 variants: `Method`, `Stream`, `RequestBody`, `Range`, `Precondition`, `RequestNoStore`, `Authorization`, `Cookie`, `Origin`, `ListedHeader`, `UnknownHeader`, `QueryCredential`, `MethodOverride`, `HostMismatch`, `VaryValueTooLong`, `AcceptEncoding`, `PredictedUncacheable`) with `as_str(self) -> &'static str`.
- `pub enum NotStored` (23 variants from `Status` to `Uncacheable304`) with `as_str`, `is_stable`, `stable_name(&str) -> bool`.

Both are closed sets: a name is the `cache_reason` of the access log and a metric label, so a value is never derived from request data. `NotStored::is_stable` is the set the predictor may remember (spec section 7.2): `too_large`, `too_large_streamed`, `set_cookie`, `private`, `no_store`, `zero_ttl`, `no_ttl`, `vary_star`, `vary_unsupported`, `cors_reflected`, `streaming_response`, `content_range`, `unframed`, `ambiguous_framing`, `head_too_large`. Transient reasons (`status`, `incomplete`, `fill_budget`, `flushed`, `fingerprint`, `storage_error`, `uncacheable_304`, the lock reasons) are never remembered, so a 5xx during an outage cannot switch coalescing off.

Create `crates/gateway-runtime/src/cache/mod.rs`:

````rust
//! The opt-in local response cache (E4a): public `GET` and `HEAD` answers kept
//! in memory under strict byte and entry caps. The decisions are pure
//! functions (`eligibility`, `admission`, `key`) so `gatewayd explain` and the
//! tests use the code the request path runs; `store` is the one stateful part.


/// Why a request did not use the cache. A closed set: it is the `cache_reason`
/// of the access log and a metric label, so a value is never derived from
/// request data.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Bypass {
    Method,
    Stream,
    RequestBody,
    Range,
    Precondition,
    RequestNoStore,
    Authorization,
    Cookie,
    Origin,
    ListedHeader,
    UnknownHeader,
    QueryCredential,
    MethodOverride,
    HostMismatch,
    VaryValueTooLong,
    AcceptEncoding,
    PredictedUncacheable,
}

impl Bypass {
    #[cfg(test)]
    pub const ALL: [Bypass; 17] = [
        Bypass::Method,
        Bypass::Stream,
        Bypass::RequestBody,
        Bypass::Range,
        Bypass::Precondition,
        Bypass::RequestNoStore,
        Bypass::Authorization,
        Bypass::Cookie,
        Bypass::Origin,
        Bypass::ListedHeader,
        Bypass::UnknownHeader,
        Bypass::QueryCredential,
        Bypass::MethodOverride,
        Bypass::HostMismatch,
        Bypass::VaryValueTooLong,
        Bypass::AcceptEncoding,
        Bypass::PredictedUncacheable,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            Bypass::Method => "method",
            Bypass::Stream => "stream",
            Bypass::RequestBody => "request_body",
            Bypass::Range => "range",
            Bypass::Precondition => "precondition",
            Bypass::RequestNoStore => "request_no_store",
            Bypass::Authorization => "authorization",
            Bypass::Cookie => "cookie",
            Bypass::Origin => "origin",
            Bypass::ListedHeader => "listed_header",
            Bypass::UnknownHeader => "unknown_header",
            Bypass::QueryCredential => "query_credential",
            Bypass::MethodOverride => "method_override",
            Bypass::HostMismatch => "host_mismatch",
            Bypass::VaryValueTooLong => "vary_value_too_long",
            Bypass::AcceptEncoding => "accept_encoding",
            Bypass::PredictedUncacheable => "predicted_uncacheable",
        }
    }
}

/// Why a response was not stored. Closed, like `Bypass`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum NotStored {
    Status,
    SetCookie,
    NoStore,
    Private,
    ZeroTtl,
    NoTtl,
    VaryStar,
    VaryUnsupported,
    CorsReflected,
    StreamingResponse,
    ContentRange,
    Unframed,
    AmbiguousFraming,
    UpstreamAge,
    HeadTooLarge,
    TooLarge,
    TooLargeStreamed,
    Incomplete,
    FillBudget,
    Flushed,
    Fingerprint,
    StorageError,
    Uncacheable304,
}

impl NotStored {
    pub const ALL: [NotStored; 23] = [
        NotStored::Status,
        NotStored::SetCookie,
        NotStored::NoStore,
        NotStored::Private,
        NotStored::ZeroTtl,
        NotStored::NoTtl,
        NotStored::VaryStar,
        NotStored::VaryUnsupported,
        NotStored::CorsReflected,
        NotStored::StreamingResponse,
        NotStored::ContentRange,
        NotStored::Unframed,
        NotStored::AmbiguousFraming,
        NotStored::UpstreamAge,
        NotStored::HeadTooLarge,
        NotStored::TooLarge,
        NotStored::TooLargeStreamed,
        NotStored::Incomplete,
        NotStored::FillBudget,
        NotStored::Flushed,
        NotStored::Fingerprint,
        NotStored::StorageError,
        NotStored::Uncacheable304,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            NotStored::Status => "status",
            NotStored::SetCookie => "set_cookie",
            NotStored::NoStore => "no_store",
            NotStored::Private => "private",
            NotStored::ZeroTtl => "zero_ttl",
            NotStored::NoTtl => "no_ttl",
            NotStored::VaryStar => "vary_star",
            NotStored::VaryUnsupported => "vary_unsupported",
            NotStored::CorsReflected => "cors_reflected",
            NotStored::StreamingResponse => "streaming_response",
            NotStored::ContentRange => "content_range",
            NotStored::Unframed => "unframed",
            NotStored::AmbiguousFraming => "ambiguous_framing",
            NotStored::UpstreamAge => "upstream_age",
            NotStored::HeadTooLarge => "head_too_large",
            NotStored::TooLarge => "too_large",
            NotStored::TooLargeStreamed => "too_large_streamed",
            NotStored::Incomplete => "incomplete",
            NotStored::FillBudget => "fill_budget",
            NotStored::Flushed => "flushed",
            NotStored::Fingerprint => "fingerprint",
            NotStored::StorageError => "storage_error",
            NotStored::Uncacheable304 => "uncacheable_304",
        }
    }

    /// The reasons the predictor may remember (design section 7.6): a
    /// repeat of the same request would get the same answer. `status` is not
    /// among them, so a transient 5xx never switches coalescing off.
    pub fn is_stable(self) -> bool {
        matches!(
            self,
            NotStored::TooLarge
                | NotStored::TooLargeStreamed
                | NotStored::SetCookie
                | NotStored::Private
                | NotStored::NoStore
                | NotStored::ZeroTtl
                | NotStored::NoTtl
                | NotStored::VaryStar
                | NotStored::VaryUnsupported
                | NotStored::CorsReflected
                | NotStored::StreamingResponse
                | NotStored::ContentRange
                | NotStored::Unframed
                | NotStored::AmbiguousFraming
                | NotStored::HeadTooLarge
        )
    }

    /// The reason for a stable name, for the predictor's skip function.
    pub fn stable_name(name: &str) -> bool {
        Self::ALL
            .iter()
            .any(|reason| reason.as_str() == name && reason.is_stable())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn reason_names_are_unique_lowercase_tokens() {
        let bypass: HashSet<_> = Bypass::ALL.iter().map(|r| r.as_str()).collect();
        assert_eq!(bypass.len(), Bypass::ALL.len());
        let stored: HashSet<_> = NotStored::ALL.iter().map(|r| r.as_str()).collect();
        assert_eq!(stored.len(), NotStored::ALL.len());
        for name in bypass.iter().chain(stored.iter()) {
            assert!(
                name.bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_')
            );
        }
    }

    #[test]
    fn only_stable_reasons_are_remembered_by_the_predictor() {
        for name in [
            "status",
            "incomplete",
            "fill_budget",
            "flushed",
            "fingerprint",
            "storage_error",
            "uncacheable_304",
        ] {
            assert!(!NotStored::stable_name(name), "{name}");
        }
        for name in [
            "too_large",
            "too_large_streamed",
            "set_cookie",
            "private",
            "no_store",
            "zero_ttl",
            "no_ttl",
            "vary_star",
            "vary_unsupported",
            "cors_reflected",
            "streaming_response",
            "content_range",
            "unframed",
            "ambiguous_framing",
            "head_too_large",
        ] {
            assert!(NotStored::stable_name(name), "{name}");
        }
        assert!(!NotStored::stable_name("unknown"));
    }
}
````

Change `crates/gateway-runtime/src/lib.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -2,6 +2,7 @@
 //! capability gate for `serve`, and the Pingora request path.
 
 mod access_log;
+mod cache;
 mod capability;
 mod client_ip;
 mod cors;
PATCH
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::
````

Expected: `test result: ok.` and `cache::tests::reason_names_are_unique_lowercase_tokens ... ok` and `cache::tests::only_stable_reasons_are_remembered_by_the_predictor ... ok`

Commit:

````bash
git add crates/gateway-runtime/src/cache/mod.rs \
  crates/gateway-runtime/src/lib.rs
git commit -m "feat(runtime): add the closed bypass and not-stored reason sets of the response cache"
````

### Task 7: The cache key

**Files:** `crates/gateway-runtime/src/cache/key.rs` (new), `crates/gateway-runtime/src/cache/mod.rs`.

**Interfaces.** Consumes: `pingora::cache::key::{hash_key, HashBinary}`. Produces:

- `pub(crate) const FORMAT_TAG: &[u8] = b"zgc1"`; class bits `BR`, `DEFLATE`, `GZIP`, `ZSTD`, `STAR`, `NO_IDENTITY`.
- `pub(crate) struct KeyParts<'a> { fingerprint: [u8; 16], route_epoch: u64, store_epoch: u64, host: &str, target: &str, accept_encoding: u32, vary: &[(String, Option<String>)], partition: &[u8] }`.
- `pub(crate) fn frame(parts: &KeyParts<'_>) -> Vec<u8>`: length-prefixed (u32 big-endian) fields, so no two field splits give the same bytes; an absent `vary` header is `name NUL 0x00`, a present one `name NUL 0x01 value`, so absent and empty differ.
- `pub(crate) fn verifier(frame: &[u8]) -> HashBinary`: a second 128-bit hash of the frame under another salt, stored with the entry; a lookup whose verifier differs is a miss.
- `pub(crate) fn accept_encoding_class(lines: &[&str]) -> Option<u32>`: `None` when the header cannot be classified (more than 16 tokens).

The bytes of the frame are never stored, logged or exposed.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -3,6 +3,7 @@
 //! functions (`eligibility`, `admission`, `key`) so `gatewayd explain` and the
 //! tests use the code the request path runs; `store` is the one stateful part.
 
+pub(crate) mod key;
 
 /// Why a request did not use the cache. A closed set: it is the `cache_reason`
 /// of the access log and a metric label, so a value is never derived from
PATCH
````

Create `crates/gateway-runtime/src/cache/key.rs`:

````rust
//! The cache key (design section 6.2): length-prefixed fields, so no two
//! splits of the fields give the same bytes, and the `Accept-Encoding` class.

use pingora::cache::key::{HashBinary, hash_key};

/// Format tag, first field of every key. Changing the key layout means
/// changing this tag, which makes every older entry unreachable.
pub(crate) const FORMAT_TAG: &[u8] = b"zgc1";

/// Bits of an `Accept-Encoding` class.
pub(crate) const BR: u32 = 1;
pub(crate) const DEFLATE: u32 = 1 << 1;
pub(crate) const GZIP: u32 = 1 << 2;
pub(crate) const ZSTD: u32 = 1 << 3;
/// `*` with a non-zero weight.
pub(crate) const STAR: u32 = 1 << 4;
/// The client forbids the identity coding (`identity;q=0`, or `*;q=0` with no
/// explicit identity).
pub(crate) const NO_IDENTITY: u32 = 1 << 5;

/// The most tokens one `Accept-Encoding` may carry before the request
/// bypasses.
const MAX_TOKENS: usize = 16;

/// Everything that makes two requests share an entry.
pub(crate) struct KeyParts<'a> {
    pub fingerprint: [u8; 16],
    pub route_epoch: u64,
    pub store_epoch: u64,
    pub host: &'a str,
    pub target: &'a str,
    pub accept_encoding: u32,
    /// `(name, value)` of each `vary` header; `None` when the request has none.
    pub vary: &'a [(String, Option<String>)],
    /// `0x00` for no partition (E4a).
    pub partition: &'a [u8],
}

fn field(out: &mut Vec<u8>, bytes: &[u8]) {
    out.extend_from_slice(&(bytes.len() as u32).to_be_bytes());
    out.extend_from_slice(bytes);
}

/// The bytes Pingora hashes into the primary key. They are never stored,
/// logged or exposed.
pub(crate) fn frame(parts: &KeyParts<'_>) -> Vec<u8> {
    let mut out = Vec::with_capacity(96 + parts.host.len() + parts.target.len());
    field(&mut out, FORMAT_TAG);
    field(&mut out, &parts.fingerprint);
    field(&mut out, &parts.route_epoch.to_be_bytes());
    field(&mut out, &parts.store_epoch.to_be_bytes());
    field(&mut out, parts.host.as_bytes());
    field(&mut out, parts.target.as_bytes());
    field(&mut out, &parts.accept_encoding.to_be_bytes());
    for (name, value) in parts.vary {
        // `name NUL 0x00` for an absent header, `name NUL 0x01 value` for a
        // present one, so an absent header and an empty value differ.
        let mut entry = Vec::with_capacity(name.len() + 2 + value.as_ref().map_or(0, String::len));
        entry.extend_from_slice(name.as_bytes());
        entry.push(0);
        match value {
            Some(value) => {
                entry.push(1);
                entry.extend_from_slice(value.as_bytes());
            }
            None => entry.push(0),
        }
        field(&mut out, &entry);
    }
    field(&mut out, parts.partition);
    out
}

/// A second 128-bit hash of the same bytes under another salt, stored with
/// the entry: a lookup whose verifier differs is a miss.
pub(crate) fn verifier(frame: &[u8]) -> HashBinary {
    let mut salted = Vec::with_capacity(frame.len() + 8);
    salted.extend_from_slice(b"verifier");
    salted.extend_from_slice(frame);
    hash_key(&salted)
}

/// The class of the request's `Accept-Encoding` lines, or `None` when it has
/// more than 16 tokens (the request bypasses). An absent header is class 0.
pub(crate) fn accept_encoding_class(lines: &[&str]) -> Option<u32> {
    let mut class = 0u32;
    let mut identity: Option<bool> = None; // Some(allowed)
    let mut star_forbidden = false;
    let mut tokens = 0usize;
    for line in lines {
        for token in line.split(',') {
            let token = token.trim();
            if token.is_empty() {
                continue;
            }
            tokens += 1;
            if tokens > MAX_TOKENS {
                return None;
            }
            let (name, weight) = match token.split_once(';') {
                Some((name, params)) => (name.trim(), weight_is_zero(params)),
                None => (token, false),
            };
            let name = name.to_ascii_lowercase();
            let accepted = !weight;
            match name.as_str() {
                "br" if accepted => class |= BR,
                "deflate" if accepted => class |= DEFLATE,
                "gzip" if accepted => class |= GZIP,
                "zstd" if accepted => class |= ZSTD,
                "*" if accepted => class |= STAR,
                "*" => star_forbidden = true,
                "identity" => identity = Some(accepted),
                _ => {}
            }
        }
    }
    if identity == Some(false) || (star_forbidden && identity.is_none()) {
        class |= NO_IDENTITY;
    }
    Some(class)
}

/// True when the parameters give `q=0`, `q=0.0`, `q=0.00` or `q=0.000`.
fn weight_is_zero(params: &str) -> bool {
    params.split(';').any(|param| {
        let param = param.trim();
        let Some((name, value)) = param.split_once('=') else {
            return false;
        };
        if !name.trim().eq_ignore_ascii_case("q") {
            return false;
        }
        let value = value.trim();
        let digits = value.strip_prefix("0").unwrap_or("x");
        match digits.strip_prefix('.') {
            Some(fraction) => fraction.len() <= 3 && fraction.bytes().all(|b| b == b'0'),
            None => digits.is_empty(),
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parts<'a>(host: &'a str, target: &'a str) -> KeyParts<'a> {
        KeyParts {
            fingerprint: [7; 16],
            route_epoch: 1,
            store_epoch: 2,
            host,
            target,
            accept_encoding: 0,
            vary: &[],
            partition: &[0],
        }
    }

    #[test]
    fn two_splits_of_the_same_bytes_are_two_keys() {
        assert_ne!(frame(&parts("ab", "c")), frame(&parts("a", "bc")));
        assert_ne!(frame(&parts("a", "")), frame(&parts("", "a")));
    }

    #[test]
    fn every_input_changes_the_key() {
        let base = frame(&parts("h", "/a"));
        let mut other = parts("h", "/a");
        other.fingerprint = [8; 16];
        assert_ne!(base, frame(&other));
        let mut other = parts("h", "/a");
        other.route_epoch = 9;
        assert_ne!(base, frame(&other));
        let mut other = parts("h", "/a");
        other.store_epoch = 9;
        assert_ne!(base, frame(&other));
        let mut other = parts("h", "/a");
        other.accept_encoding = GZIP;
        assert_ne!(base, frame(&other));
        let mut other = parts("h", "/a");
        other.partition = &[1];
        assert_ne!(base, frame(&other));
        assert_ne!(base, frame(&parts("h", "/a?")));
        assert_ne!(base, frame(&parts("h", "/A")));
        assert_ne!(frame(&parts("h", "/a%2f")), frame(&parts("h", "/a%2F")));
        assert_ne!(
            frame(&parts("h", "/a?x=1&y=2")),
            frame(&parts("h", "/a?y=2&x=1"))
        );
    }

    #[test]
    fn an_absent_vary_header_differs_from_an_empty_one_and_from_another_value() {
        let absent = [("accept-language".to_string(), None)];
        let empty = [("accept-language".to_string(), Some(String::new()))];
        let fr = [("accept-language".to_string(), Some("fr".to_string()))];
        let mut a = parts("h", "/");
        a.vary = &absent;
        let mut b = parts("h", "/");
        b.vary = &empty;
        let mut c = parts("h", "/");
        c.vary = &fr;
        let (a, b, c) = (frame(&a), frame(&b), frame(&c));
        assert_ne!(a, b);
        assert_ne!(b, c);
        assert_ne!(a, c);
    }

    #[test]
    fn the_verifier_is_not_the_hash_pingora_makes_of_the_frame() {
        let bytes = frame(&parts("h", "/a"));
        assert_ne!(verifier(&bytes), hash_key(&bytes));
        assert_eq!(verifier(&bytes), verifier(&bytes));
    }

    #[test]
    fn accept_encoding_is_a_class_not_the_text() {
        let class = |s: &str| accept_encoding_class(&[s]).unwrap();
        assert_eq!(class("gzip, br"), class("br,gzip"));
        assert_eq!(class("gzip;q=0.5, br"), class("br, gzip"));
        assert_eq!(class("GZIP"), GZIP);
        assert_eq!(class("gzip;q=0, br"), BR);
        assert_eq!(class("gzip;q=0.000"), 0);
        assert_eq!(class("gzip;q=0.001"), GZIP);
        assert_eq!(class("x-unknown, gzip"), GZIP);
        assert_eq!(class("*"), STAR);
        assert_eq!(class("identity;q=0"), NO_IDENTITY);
        assert_eq!(class("gzip, *;q=0"), GZIP | NO_IDENTITY);
        assert_eq!(class("gzip, identity, *;q=0"), GZIP);
        assert_eq!(accept_encoding_class(&[]), Some(0));
        assert_eq!(accept_encoding_class(&["gzip", "br"]), Some(GZIP | BR));
    }

    #[test]
    fn more_than_sixteen_tokens_have_no_class() {
        let many = (0..17)
            .map(|i| format!("x{i}"))
            .collect::<Vec<_>>()
            .join(",");
        assert_eq!(accept_encoding_class(&[many.as_str()]), None);
        let sixteen = (0..16)
            .map(|i| format!("x{i}"))
            .collect::<Vec<_>>()
            .join(",");
        assert_eq!(accept_encoding_class(&[sixteen.as_str()]), Some(0));
    }
}
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::key
````

Expected: `test result: ok.` and `cache::key::tests::every_input_changes_the_key ... ok`

Mutation check (leave the `Accept-Encoding` class out of the key). In `crates/gateway-runtime/src/cache/key.rs` replace

````rust
    field(&mut out, &parts.accept_encoding.to_be_bytes());
````

with

````rust
    let _ = parts.accept_encoding;
````

then run `cargo test --locked -p gateway-runtime --lib cache::key`. Expected: the run fails, and the failing tests include `cache::key::tests::every_input_changes_the_key`. Revert the edit before going on.

Mutation check (make an absent `vary` header look like a present empty one). In `crates/gateway-runtime/src/cache/key.rs` replace

````rust
            None => entry.push(0),
````

with

````rust
            None => entry.push(1),
````

then run `cargo test --locked -p gateway-runtime --lib cache::key`. Expected: the run fails, and the failing tests include `cache::key::tests::an_absent_vary_header_differs_from_an_empty_one_and_from_another_value`. Revert the edit before going on.

Commit:

````bash
git add crates/gateway-runtime/src/cache/key.rs \
  crates/gateway-runtime/src/cache/mod.rs
git commit -m "feat(runtime): add the response cache key framing and its verifier"
````

### Task 8: Eligibility: which requests may use the cache

**Files:** `crates/gateway-runtime/src/cache/eligibility.rs` (new), `crates/gateway-runtime/src/cache/mod.rs`.

**Interfaces.** Consumes: `CompiledCache`, `Operations` (the route's request header modifier), `Bypass`, `key::accept_encoding_class`. Produces:

- `pub(crate) struct Request<'a> { method, stream, headers: &[(String, String)] (names lowercase), modifier: Option<&Operations>, rewritten_host: Option<&str>, authority: Option<&str>, target: &str }`.
- `pub(crate) struct Keyed { host, target, accept_encoding: u32, vary: Vec<(String, Option<String>)> }`.
- `pub(crate) fn decide(policy: &CompiledCache, request: &Request<'_>) -> Result<Keyed, Bypass>`: the one function the request path and `gatewayd explain` both call. The first matching reason wins, in this order: method, stream, request body, `Range`, preconditions, `Cache-Control: no-store`, `Authorization`, `Cookie`, `Origin` on a route that does not bind `cors` (on a route that does, the gateway removes it before the request goes upstream and the cache ignores it), headers listed in `bypass_request_headers`, method override, credential in the query, any header not on the allow-list (P6: the specific reasons come before the catch-all), host mismatch (a second `Host` line is one: routing reads the first line, a key would read the last, so such a request is never keyed), over-long `vary` value, `Accept-Encoding`. A header listed in `bypass_request_headers` bypasses even when the cache handles it itself (`accept-encoding`, `host`, `content-length`, `origin` on a `cors` route, the headers the gateway removes).
- `pub(crate) const MAX_VARY_VALUE_BYTES: usize = 256`.
- `pub(crate) fn header_text(bytes: &[u8]) -> String`: the text `decide` works on for one header value. A value that is valid UTF-8 is itself; any other value keeps its lossy reading (so a directive such as `no-store` is still found) followed by a NUL and the hex of its bytes. Two different byte values therefore never become the same text and never share a key.

The headers the gateway removes before the upstream sees the request (`forwarded`, `x-forwarded-for`, `x-forwarded-host`, `x-forwarded-proto`, `x-real-ip`) are not inputs, so they are not a reason to bypass, unless the operator lists them.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -3,6 +3,7 @@
 //! functions (`eligibility`, `admission`, `key`) so `gatewayd explain` and the
 //! tests use the code the request path runs; `store` is the one stateful part.
 
+pub(crate) mod eligibility;
 pub(crate) mod key;
 
 /// Why a request did not use the cache. A closed set: it is the `cache_reason`
PATCH
````

Create `crates/gateway-runtime/src/cache/eligibility.rs`:

````rust
//! Which requests may use the cache (design sections 6.1 and 7.1), as one
//! pure function of the request, the route's modifier and the policy. The
//! request path, `gatewayd explain` and the tests all call `decide`.

use std::fmt::Write;

use gateway_config::{CompiledCache, Operations};

use super::Bypass;
use super::key::accept_encoding_class;

/// Longest value of a keyed (`vary`) header, in bytes.
pub(crate) const MAX_VARY_VALUE_BYTES: usize = 256;

/// A header value as the text `decide` works on. A value that is valid UTF-8
/// is itself. Any other value keeps its lossy reading, so a directive such as
/// `no-store` is still found, followed by a NUL and the hex of its bytes: a
/// value read off the wire never holds a NUL, so two different byte values
/// never become the same text and never share a key.
pub(crate) fn header_text(bytes: &[u8]) -> String {
    match std::str::from_utf8(bytes) {
        Ok(text) => text.to_string(),
        Err(_) => {
            let mut out = String::from_utf8_lossy(bytes).into_owned();
            out.push('\0');
            for byte in bytes {
                let _ = write!(out, "{byte:02x}");
            }
            out
        }
    }
}

/// Headers forwarded and not keyed because no sensible upstream varies on
/// them (class B of the design), plus the two conditional headers the cache
/// answers itself. `sec-*` is matched by prefix.
const ALLOW_LIST: [&str; 20] = [
    "accept",
    "accept-charset",
    "accept-language",
    "user-agent",
    "cache-control",
    "pragma",
    "connection",
    "keep-alive",
    "te",
    "via",
    "referer",
    "dnt",
    "priority",
    "upgrade-insecure-requests",
    "traceparent",
    "tracestate",
    "baggage",
    "x-request-id",
    "if-none-match",
    "if-modified-since",
];

/// Removed by `sanitize_forwarding_headers` before the upstream sees the
/// request (class R), so they cannot make two callers differ.
const REMOVED_BY_GATEWAY: [&str; 5] = [
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
];

const METHOD_OVERRIDE: [&str; 3] = [
    "x-http-method-override",
    "x-http-method",
    "x-method-override",
];

/// Query parameters that carry a credential, matched case-insensitively on
/// the undecoded name.
const QUERY_CREDENTIALS: [&str; 5] = ["access_token", "api_key", "apikey", "token", "signature"];

/// The request as the cache sees it.
pub(crate) struct Request<'a> {
    pub method: &'a str,
    pub stream: bool,
    /// Header lines as the client sent them; names are lowercase.
    pub headers: &'a [(String, String)],
    /// The route's request header modifier, when it has one.
    pub modifier: Option<&'a Operations>,
    /// The `Host` the route's rewrite sends, when it has one.
    pub rewritten_host: Option<&'a str>,
    /// The authority of an absolute-form target or of an HTTP/2 request.
    pub authority: Option<&'a str>,
    /// The effective path and query, as the upstream is sent them.
    pub target: &'a str,
}

/// What a cache-eligible request is keyed on.
#[derive(Debug, PartialEq, Eq)]
pub(crate) struct Keyed {
    pub host: String,
    pub target: String,
    pub accept_encoding: u32,
    pub vary: Vec<(String, Option<String>)>,
}

#[derive(Default)]
struct Scan {
    request_body: bool,
    range: bool,
    precondition: bool,
    no_store: bool,
    authorization: bool,
    cookie: bool,
    origin: bool,
    listed: bool,
    unknown: bool,
    method_override: bool,
    host: Option<String>,
    /// A second `Host` line: routing reads the first, a key would read the last.
    duplicate_host: bool,
    accept_encoding: Vec<String>,
}

pub(crate) fn decide(policy: &CompiledCache, request: &Request<'_>) -> Result<Keyed, Bypass> {
    if request.method != "GET" && request.method != "HEAD" {
        return Err(Bypass::Method);
    }
    if request.stream {
        return Err(Bypass::Stream);
    }
    let scan = scan(policy, request);
    if scan.request_body {
        return Err(Bypass::RequestBody);
    }
    if scan.range {
        return Err(Bypass::Range);
    }
    if scan.precondition {
        return Err(Bypass::Precondition);
    }
    if scan.no_store {
        return Err(Bypass::RequestNoStore);
    }
    if scan.authorization {
        return Err(Bypass::Authorization);
    }
    if scan.cookie {
        return Err(Bypass::Cookie);
    }
    if scan.origin {
        return Err(Bypass::Origin);
    }
    if scan.listed {
        return Err(Bypass::ListedHeader);
    }
    // The two specific reasons come before the catch-all, so the log names
    // the real cause of a bypass.
    if scan.method_override {
        return Err(Bypass::MethodOverride);
    }
    if query_has_credential(policy, request.target) {
        return Err(Bypass::QueryCredential);
    }
    if scan.unknown {
        return Err(Bypass::UnknownHeader);
    }
    // Routing and the upstream may read one `Host` line and a key another, so
    // a request with two is never keyed.
    if scan.duplicate_host {
        return Err(Bypass::HostMismatch);
    }
    let host = effective_host(request, scan.host.as_deref())?;
    let lines: Vec<&str> = scan.accept_encoding.iter().map(String::as_str).collect();
    let accept_encoding = accept_encoding_class(&lines).ok_or(Bypass::AcceptEncoding)?;
    let vary = keyed_values(policy, request)?;
    Ok(Keyed {
        host,
        target: request.target.to_string(),
        accept_encoding,
        vary,
    })
}

fn scan(policy: &CompiledCache, request: &Request<'_>) -> Scan {
    let mut scan = Scan::default();
    for (name, value) in request.headers {
        let name = name.as_str();
        // A header the modifier removes or sets is not the client's: the
        // upstream gets nothing, or a value that is the same for everyone.
        if let Some(ops) = request.modifier
            && (ops.remove.iter().any(|r| r == name) || ops.set.iter().any(|(s, _)| s == name))
        {
            continue;
        }
        // The operator's stop list comes before every `continue` below: a
        // header the cache handles itself (`accept-encoding`, `host`,
        // `content-length`, `origin` on a `cors` route, the headers the
        // gateway removes) still bypasses when it is listed.
        if policy.bypass_request_headers.iter().any(|b| b == name) {
            scan.listed = true;
        }
        if REMOVED_BY_GATEWAY.contains(&name) {
            continue;
        }
        match name {
            "host" => {
                if scan.host.is_some() {
                    scan.duplicate_host = true;
                }
                scan.host = Some(value.clone());
                continue;
            }
            "accept-encoding" => {
                scan.accept_encoding.push(value.clone());
                continue;
            }
            "content-length" => {
                if value.trim().parse::<u64>().map_or(true, |n| n > 0) {
                    scan.request_body = true;
                }
                continue;
            }
            "transfer-encoding" => {
                scan.request_body = true;
                continue;
            }
            "range" | "if-range" => scan.range = true,
            "if-match" | "if-unmodified-since" => scan.precondition = true,
            "authorization" | "proxy-authorization" => scan.authorization = true,
            "cookie" | "cookie2" => scan.cookie = true,
            "origin" => {
                if !policy.route_binds_cors {
                    scan.origin = true;
                }
                continue;
            }
            "cache-control" if has_directive(value, "no-store") => scan.no_store = true,
            _ => {}
        }
        if METHOD_OVERRIDE.contains(&name) {
            scan.method_override = true;
        }
        if name == "cache-control" || is_known(policy, name) {
            continue;
        }
        scan.unknown = true;
    }
    scan
}

/// True for a name that is allow-listed, keyed or declared irrelevant, and
/// for the headers already handled by a specific reason.
fn is_known(policy: &CompiledCache, name: &str) -> bool {
    ALLOW_LIST.contains(&name)
        || name.starts_with("sec-")
        || policy.vary.iter().any(|v| v == name)
        || policy.ignore_request_headers.iter().any(|v| v == name)
        // These set their own reason above; they must not also read as unknown.
        || matches!(
            name,
            "range" | "if-range" | "if-match" | "if-unmodified-since" | "authorization"
                | "proxy-authorization" | "cookie" | "cookie2"
        )
}

fn has_directive(value: &str, wanted: &str) -> bool {
    value.split(',').any(|directive| {
        let name = directive.split('=').next().unwrap_or("").trim();
        name.eq_ignore_ascii_case(wanted)
    })
}

fn query_has_credential(policy: &CompiledCache, target: &str) -> bool {
    let Some((_, query)) = target.split_once('?') else {
        return false;
    };
    query.split('&').any(|pair| {
        let name = pair.split('=').next().unwrap_or("");
        QUERY_CREDENTIALS
            .iter()
            .any(|c| c.eq_ignore_ascii_case(name))
            || policy
                .bypass_query_params
                .iter()
                .any(|c| c.eq_ignore_ascii_case(name))
    })
}

fn effective_host(request: &Request<'_>, header: Option<&str>) -> Result<String, Bypass> {
    if let (Some(host), Some(authority)) = (header, request.authority)
        && !host.eq_ignore_ascii_case(authority)
    {
        return Err(Bypass::HostMismatch);
    }
    let sent = request.rewritten_host.or(header).or(request.authority);
    // A route has hostnames, so a request with no host cannot have matched;
    // an empty host is never keyed.
    sent.map(str::to_string).ok_or(Bypass::HostMismatch)
}

/// The values of the `vary` headers as the upstream will receive them: every
/// line, in order, joined with `, `, after the route's modifier.
fn keyed_values(
    policy: &CompiledCache,
    request: &Request<'_>,
) -> Result<Vec<(String, Option<String>)>, Bypass> {
    if policy.vary.is_empty() {
        return Ok(Vec::new());
    }
    let mut effective: Vec<(String, String)> = request.headers.to_vec();
    if let Some(ops) = request.modifier {
        ops.apply_to_headers(&mut effective);
    }
    let mut out = Vec::with_capacity(policy.vary.len());
    for name in &policy.vary {
        let lines: Vec<&str> = effective
            .iter()
            .filter(|(n, _)| n == name)
            .map(|(_, v)| v.trim())
            .collect();
        if lines.is_empty() {
            out.push((name.clone(), None));
            continue;
        }
        let joined = lines.join(", ");
        if joined.len() > MAX_VARY_VALUE_BYTES {
            return Err(Bypass::VaryValueTooLong);
        }
        out.push((name.clone(), Some(joined)));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::CachePartition;

    fn policy() -> CompiledCache {
        CompiledCache {
            policy_id: "c".into(),
            default_ttl_seconds: Some(60),
            max_ttl_seconds: 300,
            negative_max_seconds: 0,
            max_body_bytes: 1_048_576,
            max_head_bytes: 16_384,
            max_bytes: None,
            vary: Vec::new(),
            ignore_request_headers: Vec::new(),
            bypass_request_headers: Vec::new(),
            bypass_query_params: Vec::new(),
            revision: 0,
            partition: CachePartition::None,
            route_binds_cors: false,
        }
    }

    fn headers(list: &[(&str, &str)]) -> Vec<(String, String)> {
        list.iter()
            .map(|(n, v)| (n.to_string(), v.to_string()))
            .collect()
    }

    fn run(policy: &CompiledCache, list: &[(&str, &str)]) -> Result<Keyed, Bypass> {
        let list = headers(list);
        decide(
            policy,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: None,
                rewritten_host: None,
                authority: None,
                target: "/a?x=1",
            },
        )
    }

    #[test]
    fn a_plain_request_is_keyed_on_host_target_and_encoding() {
        let keyed = run(
            &policy(),
            &[("host", "api.example"), ("accept-encoding", "gzip")],
        )
        .unwrap();
        assert_eq!(keyed.host, "api.example");
        assert_eq!(keyed.target, "/a?x=1");
        assert_ne!(keyed.accept_encoding, 0);
        assert!(keyed.vary.is_empty());
    }

    #[test]
    fn every_bypass_has_a_request_that_reaches_it() {
        let p = policy();
        let host = ("host", "h");
        #[allow(clippy::type_complexity)]
        let cases: Vec<(&str, Vec<(&str, &str)>, Bypass)> = vec![
            (
                "body",
                vec![host, ("content-length", "5")],
                Bypass::RequestBody,
            ),
            (
                "bad length",
                vec![host, ("content-length", "x")],
                Bypass::RequestBody,
            ),
            (
                "te",
                vec![host, ("transfer-encoding", "chunked")],
                Bypass::RequestBody,
            ),
            ("range", vec![host, ("range", "bytes=0-1")], Bypass::Range),
            ("if-range", vec![host, ("if-range", "x")], Bypass::Range),
            (
                "if-match",
                vec![host, ("if-match", "*")],
                Bypass::Precondition,
            ),
            (
                "ius",
                vec![host, ("if-unmodified-since", "x")],
                Bypass::Precondition,
            ),
            (
                "no-store",
                vec![host, ("cache-control", "max-age=0, No-Store")],
                Bypass::RequestNoStore,
            ),
            (
                "auth",
                vec![host, ("authorization", "x")],
                Bypass::Authorization,
            ),
            (
                "proxy auth",
                vec![host, ("proxy-authorization", "x")],
                Bypass::Authorization,
            ),
            ("cookie", vec![host, ("cookie", "a=b")], Bypass::Cookie),
            ("cookie2", vec![host, ("cookie2", "a=b")], Bypass::Cookie),
            (
                "origin",
                vec![host, ("origin", "https://a")],
                Bypass::Origin,
            ),
            (
                "override",
                vec![host, ("x-http-method-override", "DELETE")],
                Bypass::MethodOverride,
            ),
            (
                "override2",
                vec![host, ("x-method-override", "PUT")],
                Bypass::MethodOverride,
            ),
            (
                "unknown",
                vec![host, ("x-tenant-id", "7")],
                Bypass::UnknownHeader,
            ),
            (
                "api key header",
                vec![host, ("x-api-key", "k")],
                Bypass::UnknownHeader,
            ),
            (
                "expect",
                vec![host, ("expect", "100-continue")],
                Bypass::UnknownHeader,
            ),
            (
                "upgrade",
                vec![host, ("upgrade", "h2c")],
                Bypass::UnknownHeader,
            ),
            (
                "two host lines",
                vec![host, ("host", "other")],
                Bypass::HostMismatch,
            ),
        ];
        for (name, list, expected) in cases {
            assert_eq!(run(&p, &list).unwrap_err(), expected, "{name}");
        }
    }

    #[test]
    fn the_allow_list_and_the_gateways_own_removals_do_not_bypass() {
        let list = [
            ("host", "h"),
            ("accept", "*/*"),
            ("accept-language", "fr"),
            ("user-agent", "curl"),
            ("referer", "https://x"),
            ("sec-fetch-mode", "cors"),
            ("traceparent", "00-aa-bb-01"),
            ("x-request-id", "r1"),
            ("if-none-match", "\"a\""),
            ("if-modified-since", "x"),
            ("cache-control", "max-age=0"),
            ("pragma", "no-cache"),
            ("x-forwarded-for", "1.2.3.4"),
            ("x-real-ip", "1.2.3.4"),
            ("forwarded", "for=1.2.3.4"),
            ("content-length", "0"),
        ];
        assert!(run(&policy(), &list).is_ok());
    }

    #[test]
    fn the_operators_lists_decide_the_rest() {
        let mut p = policy();
        p.ignore_request_headers = vec!["x-trace-flags".into()];
        p.vary = vec!["x-tenant-id".into()];
        p.bypass_request_headers = vec!["user-agent".into()];
        let host = ("host", "h");
        assert!(run(&p, &[host, ("x-trace-flags", "1")]).is_ok());
        assert_eq!(
            run(&p, &[host, ("user-agent", "a")]).unwrap_err(),
            Bypass::ListedHeader
        );
        let a = run(&p, &[host, ("x-tenant-id", "a")]).unwrap();
        let b = run(&p, &[host, ("x-tenant-id", "b")]).unwrap();
        let none = run(&p, &[host]).unwrap();
        assert_ne!(a.vary, b.vary);
        assert_ne!(a.vary, none.vary);
        assert_eq!(none.vary, vec![("x-tenant-id".to_string(), None)]);
    }

    #[test]
    fn vary_lines_are_joined_trimmed_and_bounded() {
        let mut p = policy();
        p.vary = vec!["accept-language".into()];
        let host = ("host", "h");
        let keyed = run(
            &p,
            &[host, ("accept-language", " fr "), ("accept-language", "en")],
        )
        .unwrap();
        assert_eq!(keyed.vary[0].1.as_deref(), Some("fr, en"));
        let long = "x".repeat(257);
        assert_eq!(
            run(&p, &[host, ("accept-language", long.as_str())]).unwrap_err(),
            Bypass::VaryValueTooLong
        );
        let exact = "x".repeat(256);
        assert!(run(&p, &[host, ("accept-language", exact.as_str())]).is_ok());
    }

    #[test]
    fn the_modifier_decides_what_the_upstream_receives() {
        let mut p = policy();
        p.vary = vec!["x-region".into()];
        let ops = Operations {
            remove: vec!["x-tenant-id".into()],
            set: vec![("x-region".into(), "eu".into())],
            add: vec![],
        };
        let list = headers(&[("host", "h"), ("x-tenant-id", "7"), ("x-region", "us")]);
        let keyed = decide(
            &p,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: Some(&ops),
                rewritten_host: None,
                authority: None,
                target: "/",
            },
        )
        .unwrap();
        // The removed header no longer bypasses, and the set header keys as the constant.
        assert_eq!(
            keyed.vary,
            vec![("x-region".to_string(), Some("eu".to_string()))]
        );
    }

    #[test]
    fn origin_is_removed_on_a_cors_route_and_bypasses_elsewhere() {
        let mut p = policy();
        let host = ("host", "h");
        assert_eq!(
            run(&p, &[host, ("origin", "https://a")]).unwrap_err(),
            Bypass::Origin
        );
        p.route_binds_cors = true;
        assert!(run(&p, &[host, ("origin", "https://a")]).is_ok());
    }

    #[test]
    fn a_credential_in_the_query_bypasses_by_name_in_any_case() {
        let mut p = policy();
        p.bypass_query_params = vec!["session".into()];
        for target in [
            "/a?token=1",
            "/a?x=1&API_KEY=2",
            "/a?access_token",
            "/a?Signature=3",
            "/a?session=9",
        ] {
            let list = headers(&[("host", "h")]);
            let result = decide(
                &p,
                &Request {
                    method: "GET",
                    stream: false,
                    headers: &list,
                    modifier: None,
                    rewritten_host: None,
                    authority: None,
                    target,
                },
            );
            assert_eq!(result.unwrap_err(), Bypass::QueryCredential, "{target}");
        }
        let list = headers(&[("host", "h")]);
        let fine = decide(
            &p,
            &Request {
                method: "GET",
                stream: false,
                headers: &list,
                modifier: None,
                rewritten_host: None,
                authority: None,
                target: "/a?tokens=1&x=token",
            },
        );
        assert!(fine.is_ok());
    }

    #[test]
    fn method_stream_and_host_rules() {
        let p = policy();
        let list = headers(&[("host", "h")]);
        let mut req = Request {
            method: "POST",
            stream: false,
            headers: &list,
            modifier: None,
            rewritten_host: None,
            authority: None,
            target: "/",
        };
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::Method);
        req.method = "HEAD";
        assert!(decide(&p, &req).is_ok());
        req.stream = true;
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::Stream);
        req.stream = false;
        req.authority = Some("other");
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::HostMismatch);
        req.authority = Some("H");
        assert!(decide(&p, &req).is_ok());
        req.rewritten_host = Some("backend.internal");
        assert_eq!(decide(&p, &req).unwrap().host, "backend.internal");
        let none = headers(&[]);
        req.headers = &none;
        req.rewritten_host = None;
        assert_eq!(decide(&p, &req).unwrap().host, "H");
        req.authority = None;
        assert_eq!(decide(&p, &req).unwrap_err(), Bypass::HostMismatch);
    }
    #[test]
    fn a_listed_header_bypasses_even_when_the_cache_handles_it_itself() {
        // Each of these is read by `scan` before any allow-list test, so only a
        // check at the top of the loop honours the operator's stop list.
        for (name, value, cors) in [
            ("accept-encoding", "gzip", false),
            ("origin", "https://a", true),
            ("host", "h", false),
            ("content-length", "0", false),
            ("x-forwarded-for", "1.2.3.4", false),
            ("accept", "*/*", false),
            ("user-agent", "curl", false),
        ] {
            let mut p = policy();
            p.route_binds_cors = cors;
            let list: Vec<(&str, &str)> = if name == "host" {
                vec![("host", "h")]
            } else {
                vec![("host", "h"), (name, value)]
            };
            assert!(run(&p, &list).is_ok(), "{name} is fine when not listed");
            p.bypass_request_headers = vec![name.to_string()];
            assert_eq!(
                run(&p, &list).unwrap_err(),
                Bypass::ListedHeader,
                "{name} is listed"
            );
        }
    }

    #[test]
    fn a_request_with_two_host_lines_is_never_keyed() {
        let p = policy();
        // Routing reads the first line; a key built from the last would store
        // the first host's answer under the second host.
        let two = [("host", "a.example"), ("host", "b.example")];
        assert_eq!(run(&p, &two).unwrap_err(), Bypass::HostMismatch);
        assert_eq!(
            run(&p, &[("host", "a.example"), ("host", "a.example")]).unwrap_err(),
            Bypass::HostMismatch,
            "even an identical repeat"
        );
        assert_eq!(run(&p, &[("host", "a.example")]).unwrap().host, "a.example");
    }

    #[test]
    fn different_byte_values_of_a_vary_header_do_not_share_a_key() {
        let mut p = policy();
        p.vary = vec!["x-v".into()];
        let host = ("host", "h");
        let (e9, e8) = (header_text(b"caf\xe9"), header_text(b"caf\xe8"));
        let a = run(&p, &[host, ("x-v", e9.as_str())]).unwrap();
        let b = run(&p, &[host, ("x-v", e8.as_str())]).unwrap();
        assert_ne!(a.vary, b.vary, "a lossy reading would make these equal");
        // A value that is valid UTF-8 is itself, and never equals an escaped one.
        assert_eq!(header_text("caf\u{e9}".as_bytes()), "caf\u{e9}");
        assert_ne!(header_text(b"\xe9"), header_text("\u{fffd}".as_bytes()));
        // A directive in a value that is not UTF-8 is still found.
        let cc = header_text(b"no-store, x=\xe9");
        assert_eq!(
            run(&policy(), &[host, ("cache-control", cc.as_str())]).unwrap_err(),
            Bypass::RequestNoStore
        );
    }
}
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::eligibility
````

Expected: `test result: ok.` and `cache::eligibility::tests::every_bypass_has_a_request_that_reaches_it ... ok`

Mutation check (stop bypassing requests that carry `Authorization`). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
    if scan.authorization {
        return Err(Bypass::Authorization);
    }
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::eligibility`. Expected: the run fails, and the failing tests include `cache::eligibility::tests::every_bypass_has_a_request_that_reaches_it`. Revert the edit before going on.

Mutation check (stop bypassing requests that carry `Cookie`). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
    if scan.cookie {
        return Err(Bypass::Cookie);
    }
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::eligibility`. Expected: the run fails, and the failing tests include `cache::eligibility::tests::every_bypass_has_a_request_that_reaches_it`. Revert the edit before going on.

Mutation check (check the operator's list only after the headers the cache handles itself, so listing `accept-encoding` or `host` has no effect). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
        if policy.bypass_request_headers.iter().any(|b| b == name) {
            scan.listed = true;
        }
        if REMOVED_BY_GATEWAY
````

with

````rust
        if REMOVED_BY_GATEWAY
````

then run `cargo test --locked -p gateway-runtime --lib cache::eligibility`. Expected: the run fails, and the failing tests include `cache::eligibility::tests::a_listed_header_bypasses_even_when_the_cache_handles_it_itself`. Revert the edit before going on.

Mutation check (key a request that has two `Host` lines). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
    if scan.duplicate_host {
        return Err(Bypass::HostMismatch);
    }
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::eligibility`. Expected: the run fails, and the failing tests include `cache::eligibility::tests::a_request_with_two_host_lines_is_never_keyed`. Revert the edit before going on.

Mutation check (read a value that is not UTF-8 lossily only, so two different byte values share a key). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
        Err(_) => {
            let mut out = String::from_utf8_lossy(bytes).into_owned();
            out.push('\0');
            for byte in bytes {
                let _ = write!(out, "{byte:02x}");
            }
            out
        }
````

with

````rust
        Err(_) => String::from_utf8_lossy(bytes).into_owned(),
````

then run `cargo test --locked -p gateway-runtime --lib cache::eligibility`. Expected: the run fails, and the failing tests include `cache::eligibility::tests::different_byte_values_of_a_vary_header_do_not_share_a_key`. Revert the edit before going on.

Commit:

````bash
git add crates/gateway-runtime/src/cache/eligibility.rs \
  crates/gateway-runtime/src/cache/mod.rs
git commit -m "feat(runtime): decide which requests may use the response cache"
````

### Task 9: Admission and freshness: which responses may be stored

**Files:** `crates/gateway-runtime/src/cache/admission.rs` (new), `crates/gateway-runtime/src/cache/mod.rs`.

**Interfaces.** Consumes: `CompiledCache`, `NotStored`, `pingora::http::ResponseHeader`, `httpdate`. Produces:

- `pub(crate) struct Admitted { fresh_for: Duration, initial_age: Duration }`.
- `pub(crate) fn admit(policy, head: &ResponseHeader, now: SystemTime) -> Result<Admitted, NotStored>` and `admit_with(policy, head, now, mode: Mode)` with `Mode::{Fresh, Revalidation}` (a stored head has lost the headers framing rules read, so a revalidation checks only freshness and sharing).
- `pub(crate) fn stored_head(head, route_binds_cors: bool) -> ResponseHeader`: the head as stored (no hop-by-hop or per-request header, no `Age`, and no `access-control-*` on a route that binds `cors`).
- `pub(crate) fn head_wire_len(head) -> usize`, `pub(crate) fn refuses_refresh(raw_304: &ResponseHeader, stored: &ResponseHeader) -> bool` (a 304 that sets a cookie, forbids sharing or storing, asks for revalidation or zero freshness, or names another `Vary` must drop the entry instead of refreshing it), and `pub(crate) fn refresh(policy, stored: &ResponseHeader, raw_304: &ResponseHeader, now) -> Option<Admitted>`: the decision for a 304 in revalidation mode. `None` means the entry is dropped. Otherwise the new lifetime is judged from the stored head with the 304's own `Date` (or `now`) and `Age`, never from the stored `Date`, without the framing rules a stored head cannot meet.

The rules follow spec section 7.2 in their listed order: status 200, 204, 301, 308 (404 and 410 only with `negative_max_seconds` above 0); `Set-Cookie`, `no-store`, `private`; lifetime from `s-maxage`, `max-age` (an invalid value is zero), `Expires` minus `Date`, or the policy's default, capped at `ttl.max_seconds`; initial age from `Age` and `Date`; `Vary` only on keyed headers (and never `*`); `Access-Control-Allow-Origin` only `*` or on a route that binds `cors`; framing (`Content-Length` or chunked, never both, never ambiguous); `Content-Range`, event streams; size limits; at most 128 headers.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -3,6 +3,7 @@
 //! functions (`eligibility`, `admission`, `key`) so `gatewayd explain` and the
 //! tests use the code the request path runs; `store` is the one stateful part.
 
+pub(crate) mod admission;
 pub(crate) mod eligibility;
 pub(crate) mod key;
 
PATCH
````

Create `crates/gateway-runtime/src/cache/admission.rs`:

````rust
//! Which responses may be stored and for how long (design sections 7.2 and
//! 7.3), as pure functions of the response head, so the rules are tested
//! without a proxy.

use std::time::{Duration, SystemTime};

use gateway_config::CompiledCache;
use pingora::http::ResponseHeader;

use super::NotStored;

/// Most header lines a stored head may have (Pingora's serialiser stops at 256).
const MAX_HEAD_HEADERS: usize = 128;

/// The verdict for a storable response.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Admitted {
    /// How much longer the entry is fresh.
    pub fresh_for: Duration,
    /// The age the response already had when it arrived; the entry's
    /// reference epoch is `now - initial_age`.
    pub initial_age: Duration,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Seconds {
    Valid(u64),
    Invalid,
}

#[derive(Default)]
struct Directives {
    no_store: bool,
    private: bool,
    no_cache: bool,
    max_age: Option<Seconds>,
    s_maxage: Option<Seconds>,
}

fn lines<'a>(head: &'a ResponseHeader, name: &str) -> Vec<&'a str> {
    head.headers
        .get_all(name)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .collect()
}

/// Splits a `Cache-Control` value at commas outside quotes.
fn directives_of(value: &str) -> Vec<(String, Option<String>)> {
    let mut out = Vec::new();
    let mut current = String::new();
    let mut quoted = false;
    let mut escaped = false;
    let mut push = |current: &mut String| {
        let text = current.trim();
        if !text.is_empty() {
            match text.split_once('=') {
                Some((name, value)) => out.push((
                    name.trim().to_ascii_lowercase(),
                    Some(value.trim().to_string()),
                )),
                None => out.push((text.to_ascii_lowercase(), None)),
            }
        }
        current.clear();
    };
    for c in value.chars() {
        if escaped {
            escaped = false;
            current.push(c);
        } else if quoted && c == '\\' {
            escaped = true;
            current.push(c);
        } else if c == '"' {
            quoted = !quoted;
            current.push(c);
        } else if c == ',' && !quoted {
            push(&mut current);
        } else {
            current.push(c);
        }
    }
    push(&mut current);
    out
}

fn delta_seconds(value: Option<&str>) -> Seconds {
    match value {
        Some(v) if !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()) => {
            Seconds::Valid(v.parse::<u64>().unwrap_or(u64::MAX))
        }
        _ => Seconds::Invalid,
    }
}

fn merge(slot: &mut Option<Seconds>, next: Seconds) {
    *slot = Some(match (*slot, next) {
        (None, n) => n,
        (Some(Seconds::Valid(a)), Seconds::Valid(b)) if a == b => Seconds::Valid(a),
        _ => Seconds::Invalid,
    });
}

fn parse_cache_control(head: &ResponseHeader) -> Directives {
    let mut out = Directives::default();
    for line in lines(head, "cache-control") {
        for (name, value) in directives_of(line) {
            match name.as_str() {
                "no-store" => out.no_store = true,
                // `private="field"` counts as private: the field-qualified
                // form is rare and a public copy of the rest is not worth the risk.
                "private" => out.private = true,
                "no-cache" => out.no_cache = true,
                "max-age" => merge(&mut out.max_age, delta_seconds(value.as_deref())),
                "s-maxage" => merge(&mut out.s_maxage, delta_seconds(value.as_deref())),
                _ => {}
            }
        }
    }
    out
}

fn single_date(head: &ResponseHeader, name: &str) -> Result<Option<SystemTime>, ()> {
    let values = lines(head, name);
    match values.as_slice() {
        [] => Ok(None),
        [one] => httpdate::parse_http_date(one.trim())
            .map(Some)
            .map_err(|_| ()),
        _ => Err(()),
    }
}

fn status_allowed(policy: &CompiledCache, status: u16) -> bool {
    matches!(status, 200 | 204 | 301 | 308)
        || (policy.negative_max_seconds > 0 && matches!(status, 404 | 410))
}

fn is_negative(status: u16) -> bool {
    matches!(status, 404 | 410)
}

/// The lifetime the response asks for, before the clamp and before its age.
fn lifetime(
    policy: &CompiledCache,
    head: &ResponseHeader,
    cc: &Directives,
    date: Option<SystemTime>,
) -> Result<u64, NotStored> {
    if cc.no_cache {
        return Err(NotStored::ZeroTtl);
    }
    // Any directive that is not a plain number of seconds, or that is repeated
    // with another value, means stale (RFC 9111 section 4.2.1), even when the
    // other one would have won.
    if cc.s_maxage == Some(Seconds::Invalid) || cc.max_age == Some(Seconds::Invalid) {
        return Err(NotStored::ZeroTtl);
    }
    let explicit = match (cc.s_maxage, cc.max_age) {
        (Some(Seconds::Valid(s)), _) => Some(s),
        (_, Some(Seconds::Valid(m))) => Some(m),
        _ => None,
    };
    let seconds = match explicit {
        Some(seconds) => Some(seconds),
        None => match single_date(head, "expires") {
            Err(()) => return Err(NotStored::ZeroTtl),
            Ok(None) => None,
            // A missing or unusable Date makes Expires unusable.
            Ok(Some(expires)) => date.map(|date| {
                expires
                    .duration_since(date)
                    .map(|d| d.as_secs())
                    .unwrap_or(0)
            }),
        },
    };
    let seconds = match seconds.or(policy.default_ttl_seconds) {
        Some(seconds) => seconds,
        None => return Err(NotStored::NoTtl),
    };
    if seconds == 0 {
        return Err(NotStored::ZeroTtl);
    }
    Ok(seconds)
}

fn vary_allowed(policy: &CompiledCache, head: &ResponseHeader) -> Result<(), NotStored> {
    for line in lines(head, "vary") {
        for name in line.split(',') {
            let name = name.trim().to_ascii_lowercase();
            if name == "*" {
                return Err(NotStored::VaryStar);
            }
            if name.is_empty() {
                continue;
            }
            let keyed = name == "accept-encoding"
                || policy.vary.contains(&name)
                || (name == "origin" && policy.route_binds_cors);
            if !keyed {
                return Err(NotStored::VaryUnsupported);
            }
        }
    }
    Ok(())
}

fn cors_reflected(policy: &CompiledCache, head: &ResponseHeader) -> bool {
    if policy.route_binds_cors {
        return false;
    }
    if head
        .headers
        .contains_key("access-control-allow-credentials")
    {
        return true;
    }
    lines(head, "access-control-allow-origin")
        .iter()
        .any(|v| v.trim() != "*")
}

fn is_chunked(head: &ResponseHeader) -> bool {
    lines(head, "transfer-encoding").iter().any(|line| {
        line.split(',')
            .next_back()
            .is_some_and(|c| c.trim().eq_ignore_ascii_case("chunked"))
    })
}

/// `Ok(None)` when there is no `Content-Length`.
fn content_length(head: &ResponseHeader) -> Result<Option<u64>, NotStored> {
    let mut found: Option<u64> = None;
    for line in lines(head, "content-length") {
        for part in line.split(',') {
            let n = part
                .trim()
                .parse::<u64>()
                .map_err(|_| NotStored::AmbiguousFraming)?;
            if found.is_some_and(|f| f != n) {
                return Err(NotStored::AmbiguousFraming);
            }
            found = Some(n);
        }
    }
    Ok(found)
}

fn upstream_age(head: &ResponseHeader) -> Result<Duration, NotStored> {
    let mut age: Option<u64> = None;
    for line in lines(head, "age") {
        let n = line
            .trim()
            .parse::<u64>()
            .map_err(|_| NotStored::UpstreamAge)?;
        if age.is_some_and(|a| a != n) {
            return Err(NotStored::UpstreamAge);
        }
        age = Some(n);
    }
    if head
        .headers
        .get_all("age")
        .iter()
        .any(|v| v.to_str().is_err())
    {
        return Err(NotStored::UpstreamAge);
    }
    Ok(Duration::from_secs(age.unwrap_or(0)))
}

/// The size of the head as the HTTP/1 text Pingora serialises: status line,
/// header lines and the blank line.
pub(crate) fn head_wire_len(head: &ResponseHeader) -> usize {
    let status = head.status.as_str().len() + head.status.canonical_reason().map_or(0, str::len);
    let mut total = "HTTP/1.1 ".len() + status + 1 + 2;
    for (name, value) in head.headers.iter() {
        total += name.as_str().len() + 2 + value.as_bytes().len() + 2;
    }
    total + 2
}

/// The head that is stored: no hop-by-hop or per-request header, no `Age`
/// (the entry's reference epoch carries it) and, on a route that binds
/// `cors`, no `access-control-*` (the gateway adds them to every answer).
pub(crate) fn stored_head(head: &ResponseHeader, route_binds_cors: bool) -> ResponseHeader {
    let mut copy = head.clone();
    for name in [
        "x-request-id",
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "age",
    ] {
        copy.remove_header(name);
    }
    if route_binds_cors {
        let doomed: Vec<String> = copy
            .headers
            .keys()
            .filter(|n| n.as_str().starts_with("access-control-"))
            .map(|n| n.as_str().to_string())
            .collect();
        for name in doomed {
            copy.remove_header(name.as_str());
        }
    }
    copy
}

/// True when a 304 must not refresh the entry it validates (design section
/// 7.4): it sets a cookie, forbids sharing or storing, asks for revalidation
/// or zero freshness, or names another `Vary` than the stored head.
pub(crate) fn refuses_refresh(raw: &ResponseHeader, stored: &ResponseHeader) -> bool {
    if raw.headers.contains_key("set-cookie") {
        return true;
    }
    let cc = parse_cache_control(raw);
    if cc.no_store
        || cc.private
        || cc.no_cache
        || cc.max_age == Some(Seconds::Valid(0))
        || cc.s_maxage == Some(Seconds::Valid(0))
    {
        return true;
    }
    let names = |head: &ResponseHeader| {
        let mut names: Vec<String> = lines(head, "vary")
            .iter()
            .flat_map(|line| line.split(','))
            .map(|name| name.trim().to_ascii_lowercase())
            .filter(|name| !name.is_empty())
            .collect();
        names.sort();
        names
    };
    raw.headers.contains_key("vary") && names(raw) != names(stored)
}

/// What an upstream 304 does to the entry it validated: `Some` with the new
/// lifetime when the entry is refreshed, `None` when it must be dropped.
/// `stored` is the stored head with the few headers Pingora merges from the
/// 304; `raw_304` is the 304 as the upstream sent it. Freshness comes from
/// the 304's own `Date`, `Age`, `Cache-Control` and `Expires` when it has
/// them, else from the stored `Cache-Control` with the clock set to `now`, so
/// the stored `Date` never shortens or extends it.
pub(crate) fn refresh(
    policy: &CompiledCache,
    stored: &ResponseHeader,
    raw_304: &ResponseHeader,
    now: SystemTime,
) -> Option<Admitted> {
    if refuses_refresh(raw_304, stored) {
        return None;
    }
    let mut judged = stored.clone();
    judged.remove_header("age");
    judged.remove_header("date");
    let date = raw_304
        .headers
        .get("date")
        .and_then(|v| v.to_str().ok())
        .map_or_else(|| httpdate::fmt_http_date(now), str::to_string);
    judged.insert_header("date", date).ok()?;
    if let Some(age) = raw_304.headers.get("age").cloned() {
        let _ = judged.insert_header("age", age);
    }
    admit_with(policy, &judged, now, Mode::Revalidation).ok()
}

/// Applies the rules of section 7.2 in their listed order to the head the
/// upstream sent, after the route's response header modifier.
pub(crate) fn admit(
    policy: &CompiledCache,
    head: &ResponseHeader,
    now: SystemTime,
) -> Result<Admitted, NotStored> {
    admit_with(policy, head, now, Mode::Fresh)
}

/// Which rules apply: a stored response was checked for framing, size and
/// head size when it was stored, and a stored head has lost the headers those
/// rules read, so a revalidation checks only freshness and sharing.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Mode {
    Fresh,
    Revalidation,
}

pub(crate) fn admit_with(
    policy: &CompiledCache,
    head: &ResponseHeader,
    now: SystemTime,
    mode: Mode,
) -> Result<Admitted, NotStored> {
    let status = head.status.as_u16();
    if !status_allowed(policy, status) {
        return Err(NotStored::Status);
    }
    if head.headers.contains_key("set-cookie") {
        return Err(NotStored::SetCookie);
    }
    let cc = parse_cache_control(head);
    if cc.no_store {
        return Err(NotStored::NoStore);
    }
    if cc.private {
        return Err(NotStored::Private);
    }
    let date = single_date(head, "date").ok().flatten();
    let mut lifetime = lifetime(policy, head, &cc, date)?;
    lifetime = lifetime.min(policy.max_ttl_seconds);
    if is_negative(status) {
        lifetime = lifetime.min(policy.negative_max_seconds);
    }
    if lifetime == 0 {
        return Err(NotStored::ZeroTtl);
    }
    vary_allowed(policy, head)?;
    if cors_reflected(policy, head) {
        return Err(NotStored::CorsReflected);
    }
    let content_type = lines(head, "content-type")
        .first()
        .map(|v| v.trim().to_ascii_lowercase())
        .unwrap_or_default();
    if status == 101
        || content_type.starts_with("text/event-stream")
        || content_type.starts_with("application/grpc")
        || head.headers.contains_key("trailer")
    {
        return Err(NotStored::StreamingResponse);
    }
    if head.headers.contains_key("content-range") {
        return Err(NotStored::ContentRange);
    }
    let age = if mode == Mode::Fresh {
        let http1 = head.version <= pingora::http::Version::HTTP_11;
        let has_length = head.headers.contains_key("content-length");
        if http1 && status != 204 && !has_length && !is_chunked(head) {
            return Err(NotStored::Unframed);
        }
        if has_length && head.headers.contains_key("transfer-encoding") {
            return Err(NotStored::AmbiguousFraming);
        }
        let length = content_length(head)?;
        let age = upstream_age(head)?;
        let kept = stored_head(head, policy.route_binds_cors);
        if kept.headers.len() > MAX_HEAD_HEADERS
            || head_wire_len(&kept) as u64 > policy.max_head_bytes
        {
            return Err(NotStored::HeadTooLarge);
        }
        if length.is_some_and(|n| n > policy.max_body_bytes) {
            return Err(NotStored::TooLarge);
        }
        age
    } else {
        upstream_age(head)?
    };
    let apparent = date
        .and_then(|d| now.duration_since(d).ok())
        .unwrap_or(Duration::ZERO);
    let initial_age = apparent.max(age);
    let fresh_for = Duration::from_secs(lifetime).saturating_sub(initial_age);
    if fresh_for.is_zero() {
        return Err(NotStored::ZeroTtl);
    }
    Ok(Admitted {
        fresh_for: Duration::from_secs(fresh_for.as_secs().max(1)),
        initial_age,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::CachePartition;

    fn policy() -> CompiledCache {
        CompiledCache {
            policy_id: "c".into(),
            default_ttl_seconds: None,
            max_ttl_seconds: 300,
            negative_max_seconds: 0,
            max_body_bytes: 1_000,
            max_head_bytes: 1_024,
            max_bytes: None,
            vary: Vec::new(),
            ignore_request_headers: Vec::new(),
            bypass_request_headers: Vec::new(),
            bypass_query_params: Vec::new(),
            revision: 0,
            partition: CachePartition::None,
            route_binds_cors: false,
        }
    }

    fn head(status: u16, headers: &[(&str, &str)]) -> ResponseHeader {
        let mut head = ResponseHeader::build(status, None).unwrap();
        for (name, value) in headers {
            head.append_header(name.to_string(), *value).unwrap();
        }
        head
    }

    fn ok(policy: &CompiledCache, headers: &[(&str, &str)]) -> Result<Admitted, NotStored> {
        let mut all = vec![("content-length", "10")];
        all.extend_from_slice(headers);
        admit(
            policy,
            &head(200, &all),
            SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000),
        )
    }

    #[test]
    fn explicit_freshness_is_taken_in_the_order_s_maxage_max_age_expires_default() {
        let p = policy();
        let fresh = |h: &[(&str, &str)]| ok(&p, h).map(|a| a.fresh_for.as_secs());
        assert_eq!(fresh(&[("cache-control", "max-age=60")]), Ok(60));
        assert_eq!(
            fresh(&[("cache-control", "max-age=60, s-maxage=30")]),
            Ok(30)
        );
        assert_eq!(fresh(&[("cache-control", "public,max-age=600")]), Ok(300)); // clamped
        assert_eq!(fresh(&[]), Err(NotStored::NoTtl));
        let mut with_default = policy();
        with_default.default_ttl_seconds = Some(45);
        assert_eq!(
            ok(&with_default, &[]).map(|a| a.fresh_for.as_secs()),
            Ok(45)
        );
        assert_eq!(
            ok(&with_default, &[("cache-control", "max-age=10")]).map(|a| a.fresh_for.as_secs()),
            Ok(10)
        );
    }

    #[test]
    fn expires_counts_from_the_responses_own_date() {
        let p = policy();
        let date = httpdate::fmt_http_date(SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000));
        let expires =
            httpdate::fmt_http_date(SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_090));
        let h = [("date", date.as_str()), ("expires", expires.as_str())];
        assert_eq!(ok(&p, &h).map(|a| a.fresh_for.as_secs()), Ok(90));
        // No Date: Expires is unusable, and there is no default.
        assert_eq!(
            ok(&p, &[("expires", expires.as_str())]),
            Err(NotStored::NoTtl)
        );
        // An Expires that does not parse, or is repeated, means stale.
        assert_eq!(
            ok(&p, &[("date", date.as_str()), ("expires", "0")]),
            Err(NotStored::ZeroTtl)
        );
        assert_eq!(
            ok(
                &p,
                &[("expires", expires.as_str()), ("expires", expires.as_str())]
            ),
            Err(NotStored::ZeroTtl)
        );
    }

    #[test]
    fn invalid_or_zero_lifetimes_are_not_stored() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        for value in [
            "max-age=0",
            "s-maxage=0, max-age=60",
            "no-cache",
            "max-age=-1",
            "max-age=\"60\"",
            "max-age=",
            "max-age=1.5",
            "max-age=60, max-age=61",
            "s-maxage=x",
            "max-age=abc, s-maxage=30",
        ] {
            assert_eq!(
                ok(&p, &[("cache-control", value)]),
                Err(NotStored::ZeroTtl),
                "{value}"
            );
        }
        assert_eq!(
            ok(&p, &[("cache-control", "max-age=60, max-age=60")]).map(|a| a.fresh_for.as_secs()),
            Ok(60)
        );
        // A response Pragma is ignored.
        assert_eq!(
            ok(&p, &[("pragma", "no-cache")]).map(|a| a.fresh_for.as_secs()),
            Ok(60)
        );
    }

    #[test]
    fn directives_that_forbid_sharing_win_over_any_ttl() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        assert_eq!(
            ok(&p, &[("cache-control", "no-store, max-age=60")]),
            Err(NotStored::NoStore)
        );
        assert_eq!(
            ok(&p, &[("cache-control", "private, max-age=60")]),
            Err(NotStored::Private)
        );
        assert_eq!(
            ok(&p, &[("cache-control", "PRIVATE=\"a, b\", max-age=60")]),
            Err(NotStored::Private)
        );
        assert_eq!(
            ok(
                &p,
                &[("set-cookie", "a=b"), ("cache-control", "max-age=60")]
            ),
            Err(NotStored::SetCookie)
        );
        // A quoted comma does not split a directive.
        assert_eq!(
            ok(
                &p,
                &[("cache-control", "x-ext=\"a, no-store\", max-age=20")]
            )
            .map(|a| a.fresh_for.as_secs()),
            Ok(20)
        );
    }

    #[test]
    fn status_rules_and_the_negative_cap() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let at = |status: u16, p: &CompiledCache| {
            admit(
                p,
                &head(status, &[("content-length", "0")]),
                SystemTime::UNIX_EPOCH,
            )
        };
        for status in [200, 204, 301, 308] {
            assert!(at(status, &p).is_ok(), "{status}");
        }
        for status in [201, 206, 302, 304, 400, 404, 410, 500, 503] {
            assert_eq!(at(status, &p), Err(NotStored::Status), "{status}");
        }
        p.negative_max_seconds = 20;
        assert_eq!(at(404, &p).map(|a| a.fresh_for.as_secs()), Ok(20));
        assert_eq!(at(410, &p).map(|a| a.fresh_for.as_secs()), Ok(20));
        assert_eq!(at(500, &p), Err(NotStored::Status));
        let mut no_ttl = policy();
        no_ttl.negative_max_seconds = 20;
        assert_eq!(at(404, &no_ttl), Err(NotStored::NoTtl));
    }

    #[test]
    fn vary_is_stored_only_when_the_key_covers_it() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        p.vary = vec!["accept-language".into()];
        assert!(ok(&p, &[("vary", "Accept-Encoding")]).is_ok());
        assert!(ok(&p, &[("vary", "accept-encoding, Accept-Language")]).is_ok());
        assert_eq!(ok(&p, &[("vary", "*")]), Err(NotStored::VaryStar));
        assert_eq!(
            ok(&p, &[("vary", "cookie")]),
            Err(NotStored::VaryUnsupported)
        );
        assert_eq!(
            ok(&p, &[("vary", "authorization")]),
            Err(NotStored::VaryUnsupported)
        );
        assert_eq!(
            ok(&p, &[("vary", "user-agent")]),
            Err(NotStored::VaryUnsupported)
        );
        assert_eq!(
            ok(&p, &[("vary", "origin")]),
            Err(NotStored::VaryUnsupported)
        );
        p.route_binds_cors = true;
        assert!(ok(&p, &[("vary", "origin")]).is_ok());
    }

    #[test]
    fn a_reflected_origin_is_never_stored_on_a_route_without_cors() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        assert!(ok(&p, &[("access-control-allow-origin", "*")]).is_ok());
        assert_eq!(
            ok(&p, &[("access-control-allow-origin", "https://a.example")]),
            Err(NotStored::CorsReflected)
        );
        assert_eq!(
            ok(&p, &[("access-control-allow-credentials", "true")]),
            Err(NotStored::CorsReflected)
        );
        p.route_binds_cors = true;
        assert!(ok(&p, &[("access-control-allow-origin", "https://a.example")]).is_ok());
    }

    #[test]
    fn streaming_framing_and_size_rules() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let run = |h: &ResponseHeader| admit(&p, h, SystemTime::UNIX_EPOCH);
        assert_eq!(
            run(&head(
                200,
                &[
                    ("content-type", "text/event-stream"),
                    ("content-length", "1")
                ]
            )),
            Err(NotStored::StreamingResponse)
        );
        assert_eq!(
            run(&head(
                200,
                &[
                    ("content-type", "application/grpc+proto"),
                    ("content-length", "1")
                ]
            )),
            Err(NotStored::StreamingResponse)
        );
        assert_eq!(
            run(&head(200, &[("trailer", "x"), ("content-length", "1")])),
            Err(NotStored::StreamingResponse)
        );
        assert_eq!(
            run(&head(
                200,
                &[("content-range", "bytes 0-1/2"), ("content-length", "1")]
            )),
            Err(NotStored::ContentRange)
        );
        assert_eq!(run(&head(200, &[])), Err(NotStored::Unframed));
        assert!(run(&head(200, &[("transfer-encoding", "chunked")])).is_ok());
        assert!(run(&head(204, &[])).is_ok());
        assert_eq!(
            run(&head(
                200,
                &[("content-length", "1"), ("transfer-encoding", "chunked")]
            )),
            Err(NotStored::AmbiguousFraming)
        );
        assert_eq!(
            run(&head(
                200,
                &[("content-length", "1"), ("content-length", "2")]
            )),
            Err(NotStored::AmbiguousFraming)
        );
        assert_eq!(
            run(&head(200, &[("content-length", "1, 2")])),
            Err(NotStored::AmbiguousFraming)
        );
        assert_eq!(
            run(&head(200, &[("content-length", "x")])),
            Err(NotStored::AmbiguousFraming)
        );
        assert!(
            run(&head(
                200,
                &[("content-length", "1"), ("content-length", "1")]
            ))
            .is_ok()
        );
        assert_eq!(
            run(&head(200, &[("content-length", "1001")])),
            Err(NotStored::TooLarge)
        );
        assert!(run(&head(200, &[("content-length", "1000")])).is_ok());
        let mut h2 = head(200, &[]);
        h2.set_version(pingora::http::Version::HTTP_2);
        assert!(run(&h2).is_ok(), "an HTTP/2 upstream body needs no length");
    }

    #[test]
    fn the_head_is_measured_after_the_hop_headers_are_dropped() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let big = "x".repeat(2000);
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("x-big", big.as_str())]),
                SystemTime::UNIX_EPOCH
            ),
            Err(NotStored::HeadTooLarge)
        );
        // An unstored header does not count.
        assert!(
            admit(
                &p,
                &head(
                    200,
                    &[("content-length", "1"), ("connection", big.as_str())]
                ),
                SystemTime::UNIX_EPOCH
            )
            .is_ok()
        );
        let many: Vec<(String, &str)> = (0..130).map(|i| (format!("x-h{i}"), "1")).collect();
        let mut refs: Vec<(&str, &str)> = many.iter().map(|(n, v)| (n.as_str(), *v)).collect();
        refs.push(("content-length", "1"));
        p.max_head_bytes = 65_536;
        assert_eq!(
            admit(&p, &head(200, &refs), SystemTime::UNIX_EPOCH),
            Err(NotStored::HeadTooLarge)
        );
    }

    #[test]
    fn the_age_the_response_already_has_is_taken_from_date_or_age() {
        let mut p = policy();
        p.default_ttl_seconds = Some(100);
        let now = SystemTime::UNIX_EPOCH + Duration::from_secs(1_000_000);
        let date = httpdate::fmt_http_date(now - Duration::from_secs(30));
        let a = admit(
            &p,
            &head(200, &[("content-length", "1"), ("date", date.as_str())]),
            now,
        )
        .unwrap();
        assert_eq!((a.fresh_for.as_secs(), a.initial_age.as_secs()), (70, 30));
        let b = admit(
            &p,
            &head(
                200,
                &[
                    ("content-length", "1"),
                    ("age", "50"),
                    ("date", date.as_str()),
                ],
            ),
            now,
        )
        .unwrap();
        assert_eq!((b.fresh_for.as_secs(), b.initial_age.as_secs()), (50, 50));
        // A Date in the future adds nothing; an Age that does not parse refuses.
        let future = httpdate::fmt_http_date(now + Duration::from_secs(500));
        let c = admit(
            &p,
            &head(200, &[("content-length", "1"), ("date", future.as_str())]),
            now,
        )
        .unwrap();
        assert_eq!(c.initial_age, Duration::ZERO);
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("age", "x")]),
                now
            ),
            Err(NotStored::UpstreamAge)
        );
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("age", "1"), ("age", "2")]),
                now
            ),
            Err(NotStored::UpstreamAge)
        );
        // Older than its lifetime when it arrives: not stored.
        assert_eq!(
            admit(
                &p,
                &head(200, &[("content-length", "1"), ("age", "100")]),
                now
            ),
            Err(NotStored::ZeroTtl)
        );
    }

    #[test]
    fn the_stored_head_keeps_the_representation_and_drops_the_rest() {
        let h = head(
            200,
            &[
                ("content-type", "text/plain"),
                ("etag", "\"a\""),
                ("age", "9"),
                ("connection", "close"),
                ("keep-alive", "timeout=5"),
                ("x-request-id", "r"),
                ("transfer-encoding", "chunked"),
                ("access-control-allow-origin", "https://a"),
                ("set-cookie-not", "kept"),
            ],
        );
        let plain = stored_head(&h, false);
        for gone in [
            "age",
            "connection",
            "keep-alive",
            "x-request-id",
            "transfer-encoding",
        ] {
            assert!(!plain.headers.contains_key(gone), "{gone}");
        }
        for kept in [
            "content-type",
            "etag",
            "access-control-allow-origin",
            "set-cookie-not",
        ] {
            assert!(plain.headers.contains_key(kept), "{kept}");
        }
        assert!(
            !stored_head(&h, true)
                .headers
                .contains_key("access-control-allow-origin")
        );
    }

    fn at(seconds: u64) -> SystemTime {
        SystemTime::UNIX_EPOCH + Duration::from_secs(seconds)
    }

    /// The stored head of an entry, as Pingora hands it to the revalidation.
    fn stored(headers: &[(&str, &str)]) -> ResponseHeader {
        let mut all = vec![("content-type", "text/plain"), ("etag", "\"v1\"")];
        all.extend_from_slice(headers);
        head(200, &all)
    }

    #[test]
    fn a_304_that_sets_a_cookie_or_forbids_sharing_does_not_refresh() {
        let mut p = policy();
        p.default_ttl_seconds = Some(60);
        let now = at(1_000_000);
        let entry = stored(&[("cache-control", "max-age=60")]);
        // A plain 304 refreshes.
        assert!(refresh(&p, &entry, &head(304, &[("etag", "\"v1\"")]), now).is_some());
        for (name, value) in [
            ("set-cookie", "sid=canary-not-a-secret"),
            ("cache-control", "private"),
            ("cache-control", "no-store"),
            ("cache-control", "no-cache"),
            ("cache-control", "max-age=0"),
            ("cache-control", "s-maxage=0"),
            ("cache-control", "public, no-store"),
        ] {
            let raw = head(304, &[(name, value)]);
            assert!(refuses_refresh(&raw, &entry), "{name}: {value}");
            assert!(refresh(&p, &entry, &raw, now).is_none(), "{name}: {value}");
        }
    }

    #[test]
    fn a_304_that_names_another_vary_does_not_refresh() {
        let mut p = policy();
        p.vary = vec!["accept-language".into()];
        let now = at(1_000_000);
        let entry = stored(&[("cache-control", "max-age=60"), ("vary", "Accept-Language")]);
        // The same set of names in another spelling or order still matches.
        for same in ["accept-language", "Accept-Language"] {
            let raw = head(304, &[("vary", same)]);
            assert!(refresh(&p, &entry, &raw, now).is_some(), "{same}");
        }
        // A 304 that says nothing about Vary leaves it as stored.
        assert!(refresh(&p, &entry, &head(304, &[]), now).is_some());
        for other in ["Accept-Language, Cookie", "Accept-Encoding", "*"] {
            let raw = head(304, &[("vary", other)]);
            assert!(refresh(&p, &entry, &raw, now).is_none(), "{other}");
        }
    }

    #[test]
    fn a_304s_own_date_and_expires_decide_the_new_lifetime_not_the_stored_date() {
        let p = policy();
        let now = at(1_000_000);
        // The entry was stored 500 s ago; Pingora merged the 304's Expires
        // (now + 100 s) into it. Read against the stored Date the entry would
        // look 500 s old, and be dropped.
        let old = httpdate::fmt_http_date(now - Duration::from_secs(500));
        let expires = httpdate::fmt_http_date(now + Duration::from_secs(100));
        let entry = stored(&[("date", old.as_str()), ("expires", expires.as_str())]);
        let fresh = httpdate::fmt_http_date(now);
        let raw = head(
            304,
            &[("date", fresh.as_str()), ("expires", expires.as_str())],
        );
        let admitted = refresh(&p, &entry, &raw, now).expect("refreshed");
        assert_eq!(admitted.fresh_for.as_secs(), 100);
        assert_eq!(admitted.initial_age, Duration::ZERO);
        // A 304 with no Date is dated now; the stored Date is still ignored.
        let raw = head(304, &[("expires", expires.as_str())]);
        assert_eq!(
            refresh(&p, &entry, &raw, now).unwrap().fresh_for.as_secs(),
            100
        );
        // The 304's Age counts against the lifetime.
        let raw = head(304, &[("date", fresh.as_str()), ("age", "30")]);
        let aged = refresh(&p, &entry, &raw, now).unwrap();
        assert_eq!(aged.initial_age.as_secs(), 30);
        assert_eq!(aged.fresh_for.as_secs(), 70);
        // The stored lifetime is capped like any other.
        let long = httpdate::fmt_http_date(now + Duration::from_secs(5_000));
        let entry = stored(&[("expires", long.as_str())]);
        let raw = head(304, &[("date", fresh.as_str())]);
        assert_eq!(
            refresh(&p, &entry, &raw, now).unwrap().fresh_for.as_secs(),
            300
        );
    }

    #[test]
    fn a_304_that_leaves_nothing_fresh_drops_the_entry() {
        let p = policy();
        let now = at(1_000_000);
        // No freshness information at all and no default: nothing to keep.
        assert!(refresh(&p, &stored(&[]), &head(304, &[]), now).is_none());
        // Already older than its lifetime when the 304 arrives.
        let entry = stored(&[("cache-control", "max-age=60")]);
        let raw = head(304, &[("age", "100")]);
        assert!(refresh(&p, &entry, &raw, now).is_none());
    }

    #[test]
    fn a_revalidation_skips_the_framing_rules_a_stored_head_cannot_meet() {
        let p = policy();
        let now = at(1_000_000);
        // A stored head has lost `content-length`; a fresh response without
        // one is refused as unframed, a revalidation is not.
        let h = head(200, &[("cache-control", "max-age=60")]);
        assert_eq!(admit(&p, &h, now), Err(NotStored::Unframed));
        assert!(admit_with(&p, &h, now, Mode::Revalidation).is_ok());
        // The sharing and freshness rules still apply in both modes.
        for (name, value, reason) in [
            ("set-cookie", "a=b", NotStored::SetCookie),
            ("cache-control", "private, max-age=60", NotStored::Private),
            ("cache-control", "no-store", NotStored::NoStore),
        ] {
            let h = head(200, &[("cache-control", "max-age=60"), (name, value)]);
            assert_eq!(
                admit_with(&p, &h, now, Mode::Revalidation),
                Err(reason),
                "{name}"
            );
        }
    }
}
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::admission
````

Expected: `test result: ok.` and `cache::admission::tests::directives_that_forbid_sharing_win_over_any_ttl ... ok`

Mutation check (store `private` responses). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
    if cc.private {
        return Err(NotStored::Private);
    }
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::admission`. Expected: the run fails, and the failing tests include `cache::admission::tests::directives_that_forbid_sharing_win_over_any_ttl`. Revert the edit before going on.

Mutation check (store responses that set a cookie). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
        return Err(NotStored::SetCookie);
````

with

````rust
        // mutated
````

then run `cargo test --locked -p gateway-runtime --lib cache::admission`. Expected: the run fails, and the failing tests include `cache::admission::tests::directives_that_forbid_sharing_win_over_any_ttl`. Revert the edit before going on.

Mutation check (refresh an entry with a 304 that sets a cookie, forbids sharing or names another `Vary`). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
    if refuses_refresh(raw_304, stored) {
        return None;
    }
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::admission`. Expected: the run fails, and the failing tests include `cache::admission::tests::a_304_that_sets_a_cookie_or_forbids_sharing_does_not_refresh`, `cache::admission::tests::a_304_that_names_another_vary_does_not_refresh`. Revert the edit before going on.

Mutation check (judge the new lifetime against the stored `Date` instead of the 304's). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
    judged.insert_header("date", date).ok()?;
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::admission`. Expected: the run fails, and the failing tests include `cache::admission::tests::a_304s_own_date_and_expires_decide_the_new_lifetime_not_the_stored_date`. Revert the edit before going on.

Mutation check (apply the framing rules to a stored head on revalidation, so a 304 could never refresh anything). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
    admit_with(policy, &judged, now, Mode::Revalidation).ok()
````

with

````rust
    admit_with(policy, &judged, now, Mode::Fresh).ok()
````

then run `cargo test --locked -p gateway-runtime --lib cache::admission`. Expected: the run fails, and the failing tests include `cache::admission::tests::a_304s_own_date_and_expires_decide_the_new_lifetime_not_the_stored_date`, `cache::admission::tests::a_304_that_sets_a_cookie_or_forbids_sharing_does_not_refresh`, `cache::admission::tests::a_304_that_names_another_vary_does_not_refresh`. Revert the edit before going on.

Commit:

````bash
git add crates/gateway-runtime/src/cache/admission.rs \
  crates/gateway-runtime/src/cache/mod.rs
git commit -m "feat(runtime): decide which responses the response cache may store"
````

### Task 10: The store: strict bounds, fills, hits and sweeps

**Files:** `crates/gateway-runtime/src/cache/store.rs` (new), `crates/gateway-runtime/src/cache/mod.rs`, `crates/gateway-config/src/response_cache.rs` (the overhead constant).

**Interfaces.** Consumes: `key::verifier`, `NotStored`, Pingora's `Storage`, `HandleHit`, `HandleMiss`, `CacheKey`, `CacheMeta`. Produces:

- `pub(crate) struct Limits { max_total_bytes, max_entries, max_fill_bytes, entry_overhead }`.
- `pub(crate) struct ResponseCacheStore` (64 shards, one commit `Mutex`, per-shard CLOCK rings): `new(Limits)`, `set_limits`, `limits`, `bytes`, `entries`, `fills_in_flight`, `fill_bytes`, `store_epoch`, `new_route(fingerprint: [u8; 16], max_bytes: Option<u64>) -> Arc<RouteState>`, `remove(&HashBinary) -> bool`, `flush_route(&RouteState) -> Flushed`, `flush_all() -> Flushed`, `request_sweep`, `sweep_pending`, `sweep_begin`, `sweep_step() -> usize`, `shrink_step() -> usize`, `over_limits`, and the public counters in `counters: Counters`.
- `impl Storage for ResponseCacheStore`: `lookup` (checks the verifier; a mismatch is a miss and counts), `get_miss_handler` (needs the `FillFacts` extension of the key), `purge`, `update_meta` (re-commits so the accounted size stays exact), `support_cache_variance`.
- `pub(crate) struct FillFacts { route: Arc<RouteState>, route_epoch: u64, store_epoch: u64, account: Arc<FillAccount> }`, `pub(crate) struct FillAccount` with `new(store, max_body)`, `expect_length(Option<u64>)`, `capacity`, `grown`, `charge(chunk: usize) -> Result<(), NotStored>`; dropping it gives its capacity back to the fill budget.
- `pub(crate) struct RouteState { fingerprint, epoch, ... }` with `epoch`, `set_max_bytes`, `bytes`, `entries`, `retire`, `is_retired`.

Behaviour the tests pin: totals never pass the limits at any sampling (eviction happens inside the commit section, before insertion); an entry larger than the store is refused; a commit made after a flush is refused (`flushed`); an incomplete body is never stored; the fill budget is charged by capacity and returned; entries that were hit survive entries nobody asked for; a route's `max_bytes` evicts that route's own oldest entries first; a lowered limit converges in chunks of 256; zero-copy hits.

**The per-entry overhead is measured here (A9).** The store charges an entry `serialised head + body buffer capacity + overhead`. The tests install a counting allocator for the test binary (per thread, switched on only inside a measurement), fill 200 to 500 entries, and compare the bytes the store accounts for them with the heap bytes the thread holds because of them. Three tests state the rule: `test_entry_cost_matches_counting_allocator` (one chunk, and a body that arrives without a length), `test_many_small_chunks_are_accounted` (1-byte and 3-byte chunks, with the buffer charged by capacity and reserved once) and `test_slice_of_large_buffer_is_copied` (a piece that is a slice of a larger buffer is copied, so the stored body does not keep the larger buffer alive). Each requires: accounted size at least the measured heap, at most 10 % above it, and `ENTRY_OVERHEAD_BYTES` at least the measured overhead of an entry beyond its body and head. The constant of Task 3 is the first estimate, 512; the tests fail with it because it over-accounts by 14 to 58 %. The rule for the value: the largest measured overhead plus about 64 bytes of headroom (the map and the ring grow in steps), rounded up to a multiple of 32. The measurement printed 239 to 252 bytes; the constant becomes 320. Run it again after a change of Rust, Pingora or the allocator, and again on the Linux CI host; the tests, not this number, are the rule.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -6,6 +6,7 @@
 pub(crate) mod admission;
 pub(crate) mod eligibility;
 pub(crate) mod key;
+pub(crate) mod store;
 
 /// Why a request did not use the cache. A closed set: it is the `cache_reason`
 /// of the access log and a metric label, so a value is never derived from
PATCH
````

Create `crates/gateway-runtime/src/cache/store.rs`:

````rust
//! The in-memory store (design sections 4.1 and 7.7).
//!
//! 64 shards of `RwLock<HashMap>`, a second-chance (CLOCK) ring per shard and
//! one commit section (a `Mutex`) that guards every change of the totals, so
//! `bytes` and `entries` never exceed their limits at any sampling. Lookups
//! and hits take only a shard read lock. No lock is held across an `.await`,
//! a body copy or a metric call, and freed allocations are dropped after the
//! section is released.

use std::any::Any;
use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError, RwLock};

use async_trait::async_trait;
use bytes::Bytes;
use pingora::Result;
use pingora::cache::key::{CacheHashKey, HashBinary};
use pingora::cache::storage::{
    HandleHit, HandleMiss, HitHandler, MissFinishType, MissHandler, PurgeOutcome, PurgeTarget,
    PurgeType, Storage,
};
use pingora::cache::trace::SpanHandle;
use pingora::cache::{CacheKey, CacheMeta};
use pingora::{Error, ErrorType};

use super::NotStored;
use super::key::verifier;

/// Number of shards.
pub(crate) const SHARDS: usize = 64;
/// The most entries one sweep or shrink step removes inside one commit section.
pub(crate) const SWEEP_CHUNK: usize = 256;
/// Smallest capacity a growing fill asks for.
const MIN_FILL_CAPACITY: u64 = 4096;

type Key = HashBinary;

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The byte and entry caps; every change applies at the next commit or sweep.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Limits {
    pub max_total_bytes: u64,
    pub max_entries: u64,
    pub max_fill_bytes: u64,
    /// What an entry costs besides its head and body (the entry, the map and
    /// ring slots, the allocator's bookkeeping): `ENTRY_OVERHEAD_BYTES`, which
    /// the accounting tests keep within 10 % of the measured heap use.
    pub entry_overhead: u64,
}

/// One route's slice of the store, shared by the snapshots that hold the route
/// and by the entries filled for it.
pub(crate) struct RouteState {
    pub(crate) fingerprint: [u8; 16],
    epoch: AtomicU64,
    max_bytes: AtomicU64,
    bytes: AtomicU64,
    entries: AtomicU64,
    /// Insertion order of this route's entries; touched only inside the commit
    /// section, and only when `max_bytes` is set.
    queue: Mutex<VecDeque<(Key, u64)>>,
    retired: AtomicBool,
}

impl RouteState {
    pub(crate) fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    pub(crate) fn set_max_bytes(&self, max_bytes: Option<u64>) {
        self.max_bytes
            .store(max_bytes.unwrap_or(0), Ordering::Release);
    }

    pub(crate) fn bytes(&self) -> u64 {
        self.bytes.load(Ordering::Relaxed)
    }

    pub(crate) fn entries(&self) -> u64 {
        self.entries.load(Ordering::Relaxed)
    }

    /// Marks the route as held by no generation any more; its entries are
    /// swept by the janitor.
    pub(crate) fn retire(&self) {
        self.retired.store(true, Ordering::Release);
    }

    pub(crate) fn is_retired(&self) -> bool {
        self.retired.load(Ordering::Acquire)
    }
}

struct Entry {
    key: Key,
    internal: Box<[u8]>,
    header: Box<[u8]>,
    body: Bytes,
    verifier: HashBinary,
    route: Arc<RouteState>,
    route_epoch: u64,
    store_epoch: u64,
    seq: u64,
    recent: AtomicBool,
    /// The serialised metadata's share of `cost`.
    head_cost: u64,
    cost: u64,
}

#[derive(Default)]
struct Commit {
    rings: Vec<VecDeque<(Key, u64)>>,
    cursor: usize,
    seq: u64,
    /// Keys found stale by `sweep_begin`, removed `SWEEP_CHUNK` at a time.
    pending: Vec<Key>,
}

/// Counters for telemetry; all monotonic.
#[derive(Default)]
pub(crate) struct Counters {
    pub evicted_capacity: AtomicU64,
    pub evicted_share: AtomicU64,
    pub evicted_swept: AtomicU64,
    pub commits: AtomicU64,
    pub commit_refused: AtomicU64,
    pub verifier_mismatch: AtomicU64,
    pub purged: AtomicU64,
}

pub(crate) struct ResponseCacheStore {
    shards: Vec<RwLock<HashMap<Key, Arc<Entry>>>>,
    commit: Mutex<Commit>,
    limits: Mutex<Limits>,
    max_total: AtomicU64,
    max_entries: AtomicU64,
    max_fill: AtomicU64,
    overhead: AtomicU64,
    bytes: AtomicU64,
    entries: AtomicU64,
    fill_bytes: AtomicU64,
    fills: AtomicU64,
    epoch: AtomicU64,
    epochs: AtomicU64,
    sweep_requested: AtomicBool,
    pub(crate) counters: Counters,
}

/// What a flush removed from reach, counted at the time of the epoch change.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Flushed {
    pub entries: u64,
    pub bytes: u64,
}

impl ResponseCacheStore {
    pub(crate) fn new(limits: Limits) -> Self {
        let store = Self {
            shards: (0..SHARDS).map(|_| RwLock::new(HashMap::new())).collect(),
            commit: Mutex::new(Commit {
                rings: (0..SHARDS).map(|_| VecDeque::new()).collect(),
                ..Commit::default()
            }),
            limits: Mutex::new(limits),
            max_total: AtomicU64::new(0),
            max_entries: AtomicU64::new(0),
            max_fill: AtomicU64::new(0),
            overhead: AtomicU64::new(0),
            fills: AtomicU64::new(0),
            bytes: AtomicU64::new(0),
            entries: AtomicU64::new(0),
            fill_bytes: AtomicU64::new(0),
            epoch: AtomicU64::new(1),
            epochs: AtomicU64::new(1),
            sweep_requested: AtomicBool::new(false),
            counters: Counters::default(),
        };
        store.set_limits(limits);
        store
    }

    /// Applies new limits. A raised limit applies at once; a lowered one at
    /// the next commit, and `shrink_step` converges the surplus.
    pub(crate) fn set_limits(&self, limits: Limits) {
        *lock(&self.limits) = limits;
        self.max_total
            .store(limits.max_total_bytes, Ordering::Release);
        self.max_entries
            .store(limits.max_entries, Ordering::Release);
        self.max_fill
            .store(limits.max_fill_bytes, Ordering::Release);
        self.overhead
            .store(limits.entry_overhead, Ordering::Release);
    }

    pub(crate) fn limits(&self) -> Limits {
        *lock(&self.limits)
    }

    pub(crate) fn bytes(&self) -> u64 {
        self.bytes.load(Ordering::Acquire)
    }

    pub(crate) fn entries(&self) -> u64 {
        self.entries.load(Ordering::Acquire)
    }

    /// Fills that hold budget right now.
    pub(crate) fn fills_in_flight(&self) -> u64 {
        self.fills.load(Ordering::Acquire)
    }

    pub(crate) fn fill_bytes(&self) -> u64 {
        self.fill_bytes.load(Ordering::Acquire)
    }

    pub(crate) fn store_epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    /// A route epoch no other route state has used.
    fn next_epoch(&self) -> u64 {
        self.epochs.fetch_add(1, Ordering::AcqRel) + 1
    }

    pub(crate) fn new_route(
        &self,
        fingerprint: [u8; 16],
        max_bytes: Option<u64>,
    ) -> Arc<RouteState> {
        Arc::new(RouteState {
            fingerprint,
            epoch: AtomicU64::new(self.next_epoch()),
            max_bytes: AtomicU64::new(max_bytes.unwrap_or(0)),
            bytes: AtomicU64::new(0),
            entries: AtomicU64::new(0),
            queue: Mutex::new(VecDeque::new()),
            retired: AtomicBool::new(false),
        })
    }

    fn shard(&self, key: &Key) -> &RwLock<HashMap<Key, Arc<Entry>>> {
        &self.shards[usize::from(key[0]) % SHARDS]
    }

    fn shard_index(key: &Key) -> usize {
        usize::from(key[0]) % SHARDS
    }

    // ----- fills -----------------------------------------------------------

    /// Reserves `extra` bytes of the fill budget; `false` when it would pass
    /// `max_fill_bytes`.
    fn reserve_fill(&self, extra: u64) -> bool {
        let cap = self.max_fill.load(Ordering::Acquire);
        self.fill_bytes
            .try_update(Ordering::AcqRel, Ordering::Acquire, |used| {
                used.checked_add(extra).filter(|total| *total <= cap)
            })
            .is_ok()
    }

    fn release_fill(&self, bytes: u64) {
        self.fill_bytes.fetch_sub(bytes, Ordering::AcqRel);
    }

    // ----- lookups ---------------------------------------------------------

    fn find(&self, key: &CacheKey) -> Option<Arc<Entry>> {
        let hash = key.combined_bin();
        let entry = self
            .shard(&hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .get(&hash)
            .cloned()?;
        if entry.verifier != verifier(key.primary_key()) {
            self.counters
                .verifier_mismatch
                .fetch_add(1, Ordering::Relaxed);
            return None;
        }
        entry.recent.store(true, Ordering::Relaxed);
        Some(entry)
    }

    // ----- the commit section ---------------------------------------------

    /// Removes `key` if it still holds the entry with `seq`; returns it.
    fn remove_exact(&self, key: &Key, seq: u64) -> Option<Arc<Entry>> {
        let mut shard = self
            .shard(key)
            .write()
            .unwrap_or_else(PoisonError::into_inner);
        if shard.get(key).is_some_and(|e| e.seq == seq) {
            shard.remove(key)
        } else {
            None
        }
    }

    /// Takes an entry out of the totals. Called only inside the commit section.
    fn account_removed(&self, entry: &Entry) {
        self.bytes.fetch_sub(entry.cost, Ordering::AcqRel);
        self.entries.fetch_sub(1, Ordering::AcqRel);
        entry.route.bytes.fetch_sub(entry.cost, Ordering::AcqRel);
        entry.route.entries.fetch_sub(1, Ordering::AcqRel);
    }

    /// Evicts one entry by second chance; `false` when the store is empty.
    /// Inside the commit section.
    fn evict_one(&self, commit: &mut Commit, dropped: &mut Vec<Arc<Entry>>) -> bool {
        let mut budget: usize = commit.rings.iter().map(VecDeque::len).sum::<usize>() * 2 + 8;
        let mut skipped_shards = 0;
        while budget > 0 && skipped_shards < SHARDS {
            let shard = commit.cursor % SHARDS;
            let Some((key, seq)) = commit.rings[shard].pop_front() else {
                commit.cursor = commit.cursor.wrapping_add(1);
                skipped_shards += 1;
                continue;
            };
            budget -= 1;
            let found = self
                .shard(&key)
                .read()
                .unwrap_or_else(PoisonError::into_inner)
                .get(&key)
                .filter(|e| e.seq == seq)
                .cloned();
            let Some(entry) = found else {
                continue; // a stale ring item
            };
            if entry.recent.swap(false, Ordering::Relaxed) {
                commit.rings[shard].push_back((key, seq));
                commit.cursor = commit.cursor.wrapping_add(1);
                skipped_shards = 0;
                continue;
            }
            if let Some(removed) = self.remove_exact(&key, seq) {
                self.account_removed(&removed);
                self.counters
                    .evicted_capacity
                    .fetch_add(1, Ordering::Relaxed);
                dropped.push(removed);
                commit.cursor = commit.cursor.wrapping_add(1);
                return true;
            }
        }
        false
    }

    /// Evicts the route's oldest entries until `incoming` fits its share.
    fn make_room_in_route(&self, route: &RouteState, incoming: u64, dropped: &mut Vec<Arc<Entry>>) {
        let share = route.max_bytes.load(Ordering::Acquire);
        if share == 0 {
            return;
        }
        let mut queue = lock(&route.queue);
        while route.bytes.load(Ordering::Acquire) + incoming > share {
            let Some((key, seq)) = queue.pop_front() else {
                break;
            };
            if let Some(removed) = self.remove_exact(&key, seq) {
                self.account_removed(&removed);
                self.counters.evicted_share.fetch_add(1, Ordering::Relaxed);
                dropped.push(removed);
            }
        }
    }

    /// Inserts `entry`, evicting to fit. Everything that changes the totals
    /// goes through here. `Err` leaves the store unchanged except for what was
    /// already evicted.
    fn insert(&self, mut entry: Entry, dropped: &mut Vec<Arc<Entry>>) -> Result<(), NotStored> {
        let mut commit = lock(&self.commit);
        if entry.route.epoch() != entry.route_epoch || self.store_epoch() != entry.store_epoch {
            return Err(NotStored::Flushed);
        }
        let max_total = self.max_total.load(Ordering::Acquire);
        let max_entries = self.max_entries.load(Ordering::Acquire);
        if entry.cost > max_total || max_entries == 0 {
            return Err(NotStored::StorageError);
        }
        let hash = entry.key;
        // A fill for a key that was filled meanwhile replaces it.
        let existing = self
            .shard(&hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .get(&hash)
            .map(|e| e.seq);
        if let Some(seq) = existing
            && let Some(removed) = self.remove_exact(&hash, seq)
        {
            self.account_removed(&removed);
            dropped.push(removed);
        }
        self.make_room_in_route(&entry.route, entry.cost, dropped);
        while self.bytes.load(Ordering::Acquire) + entry.cost > max_total
            || self.entries.load(Ordering::Acquire) + 1 > max_entries
        {
            if !self.evict_one(&mut commit, dropped) {
                return Err(NotStored::StorageError);
            }
        }
        commit.seq += 1;
        entry.seq = commit.seq;
        let (seq, cost) = (entry.seq, entry.cost);
        let route = Arc::clone(&entry.route);
        self.bytes.fetch_add(cost, Ordering::AcqRel);
        self.entries.fetch_add(1, Ordering::AcqRel);
        route.bytes.fetch_add(cost, Ordering::AcqRel);
        route.entries.fetch_add(1, Ordering::AcqRel);
        self.shard(&hash)
            .write()
            .unwrap_or_else(PoisonError::into_inner)
            .insert(hash, Arc::new(entry));
        let shard = Self::shard_index(&hash);
        commit.rings[shard].push_back((hash, seq));
        if route.max_bytes.load(Ordering::Acquire) > 0 {
            lock(&route.queue).push_back((hash, seq));
        }
        // Replaced keys leave stale ring items; compact when they pile up.
        let live = self
            .shard(&hash)
            .read()
            .unwrap_or_else(PoisonError::into_inner)
            .len();
        if commit.rings[shard].len() > 2 * live + 64 {
            let map = self
                .shard(&hash)
                .read()
                .unwrap_or_else(PoisonError::into_inner);
            commit.rings[shard].retain(|(k, s)| map.get(k).is_some_and(|e| e.seq == *s));
        }
        self.counters.commits.fetch_add(1, Ordering::Relaxed);
        Ok(())
    }

    // ----- invalidation ----------------------------------------------------

    /// Removes the entry stored under `hash`, if any (a 304 that may no longer
    /// refresh it). Returns whether one was removed.
    pub(crate) fn remove(&self, hash: &HashBinary) -> bool {
        let removed = {
            let _commit = lock(&self.commit);
            let seq = self
                .shard(hash)
                .read()
                .unwrap_or_else(PoisonError::into_inner)
                .get(hash)
                .map(|e| e.seq);
            seq.and_then(|seq| self.remove_exact(hash, seq))
                .inspect(|entry| {
                    self.account_removed(entry);
                    self.counters.purged.fetch_add(1, Ordering::Relaxed);
                })
        };
        removed.is_some()
    }

    /// Makes every entry of `route` unreachable at once (its epoch moves, so
    /// the key changes) and asks the janitor to sweep. Counts are taken at the
    /// time of the epoch change.
    pub(crate) fn flush_route(&self, route: &RouteState) -> Flushed {
        let _commit = lock(&self.commit);
        let flushed = Flushed {
            entries: route.entries(),
            bytes: route.bytes(),
        };
        route.epoch.store(self.next_epoch(), Ordering::Release);
        self.sweep_requested.store(true, Ordering::Release);
        flushed
    }

    /// The same for the whole store.
    pub(crate) fn flush_all(&self) -> Flushed {
        let _commit = lock(&self.commit);
        let flushed = Flushed {
            entries: self.entries(),
            bytes: self.bytes(),
        };
        self.epoch.store(self.next_epoch(), Ordering::Release);
        self.sweep_requested.store(true, Ordering::Release);
        flushed
    }

    /// Asks for a sweep, for example after a route was retired.
    pub(crate) fn request_sweep(&self) {
        self.sweep_requested.store(true, Ordering::Release);
    }

    pub(crate) fn sweep_pending(&self) -> bool {
        self.sweep_requested.load(Ordering::Acquire) || !lock(&self.commit).pending.is_empty()
    }

    fn is_stale(&self, entry: &Entry) -> bool {
        entry.route.retired.load(Ordering::Acquire)
            || entry.route.epoch() != entry.route_epoch
            || self.store_epoch() != entry.store_epoch
    }

    /// Collects the keys of every unreachable entry. Takes shard read locks
    /// one at a time and never the commit section for longer than the swap.
    pub(crate) fn sweep_begin(&self) {
        self.sweep_requested.store(false, Ordering::Release);
        let mut found = Vec::new();
        for shard in &self.shards {
            let map = shard.read().unwrap_or_else(PoisonError::into_inner);
            found.extend(
                map.iter()
                    .filter(|(_, e)| self.is_stale(e))
                    .map(|(k, _)| *k),
            );
        }
        lock(&self.commit).pending.extend(found);
    }

    /// Removes at most `SWEEP_CHUNK` unreachable entries; returns how many.
    pub(crate) fn sweep_step(&self) -> usize {
        let mut dropped = Vec::new();
        {
            let mut commit = lock(&self.commit);
            let take = commit.pending.len().min(SWEEP_CHUNK);
            let start = commit.pending.len() - take;
            let keys: Vec<Key> = commit.pending.drain(start..).collect();
            for key in keys {
                let stale = self
                    .shard(&key)
                    .read()
                    .unwrap_or_else(PoisonError::into_inner)
                    .get(&key)
                    .filter(|e| self.is_stale(e))
                    .map(|e| e.seq);
                if let Some(seq) = stale
                    && let Some(removed) = self.remove_exact(&key, seq)
                {
                    self.account_removed(&removed);
                    self.counters.evicted_swept.fetch_add(1, Ordering::Relaxed);
                    dropped.push(removed);
                }
            }
        }
        dropped.len()
    }

    /// After a limit was lowered: evicts up to `SWEEP_CHUNK` entries while the
    /// totals are over. Returns how many were removed.
    pub(crate) fn shrink_step(&self) -> usize {
        let mut dropped = Vec::new();
        {
            let mut commit = lock(&self.commit);
            let max_total = self.max_total.load(Ordering::Acquire);
            let max_entries = self.max_entries.load(Ordering::Acquire);
            while dropped.len() < SWEEP_CHUNK
                && (self.bytes() > max_total || self.entries() > max_entries)
            {
                if !self.evict_one(&mut commit, &mut dropped) {
                    break;
                }
            }
        }
        dropped.len()
    }

    pub(crate) fn over_limits(&self) -> bool {
        self.bytes() > self.max_total.load(Ordering::Acquire)
            || self.entries() > self.max_entries.load(Ordering::Acquire)
    }
}

// ---------------------------------------------------------------------------
// Fills

/// What a fill needs to know, carried from the request to the storage in the
/// key's extensions.
#[derive(Clone)]
pub(crate) struct FillFacts {
    pub route: Arc<RouteState>,
    pub route_epoch: u64,
    pub store_epoch: u64,
    pub account: Arc<FillAccount>,
}

/// The bytes one fill holds of the store's fill budget, charged by capacity
/// (design section 7.7). The request hook charges each upstream chunk before
/// the storage sees it, so an oversized or over-budget fill is abandoned in a
/// way that releases the waiters together; the miss handler only appends into
/// the capacity that was charged.
pub(crate) struct FillAccount {
    store: &'static ResponseCacheStore,
    max_body: u64,
    len: AtomicU64,
    cap: AtomicU64,
    /// `u64::MAX` while the response has no `Content-Length`.
    expected: AtomicU64,
    refusal: Mutex<Option<NotStored>>,
}

impl FillAccount {
    pub(crate) fn new(store: &'static ResponseCacheStore, max_body: u64) -> Arc<Self> {
        store.fills.fetch_add(1, Ordering::AcqRel);
        Arc::new(Self {
            store,
            max_body,
            len: AtomicU64::new(0),
            cap: AtomicU64::new(0),
            expected: AtomicU64::new(u64::MAX),
            refusal: Mutex::new(None),
        })
    }

    pub(crate) fn expect_length(&self, length: Option<u64>) {
        self.expected
            .store(length.unwrap_or(u64::MAX), Ordering::Release);
    }

    pub(crate) fn capacity(&self) -> u64 {
        self.cap.load(Ordering::Acquire)
    }

    /// The capacity a fill of `len` bytes needs when it has `cap`.
    pub(crate) fn grown(cap: u64, len: u64, expected: Option<u64>, max_body: u64) -> u64 {
        if cap == 0
            && let Some(expected) = expected
        {
            return expected.max(len);
        }
        len.max(cap.saturating_mul(2))
            .max(MIN_FILL_CAPACITY)
            .min(max_body.max(len))
    }

    /// Charges one more chunk. `TooLargeStreamed` when the body passes
    /// `max_body_bytes`, `FillBudget` when the budget cannot take the growth.
    pub(crate) fn charge(&self, chunk: usize) -> Result<(), NotStored> {
        let len = self.len.load(Ordering::Acquire) + chunk as u64;
        if len > self.max_body {
            return Err(self.refuse(NotStored::TooLargeStreamed));
        }
        let cap = self.cap.load(Ordering::Acquire);
        if len > cap {
            let expected = self.expected.load(Ordering::Acquire);
            let expected = (expected != u64::MAX).then_some(expected);
            let new_cap = Self::grown(cap, len, expected, self.max_body);
            if !self.store.reserve_fill(new_cap - cap) {
                return Err(self.refuse(NotStored::FillBudget));
            }
            self.cap.store(new_cap, Ordering::Release);
        }
        self.len.store(len, Ordering::Release);
        Ok(())
    }

    fn refuse(&self, reason: NotStored) -> NotStored {
        *lock(&self.refusal) = Some(reason);
        reason
    }

    /// Why this fill was abandoned or refused, when it was.
    #[cfg(test)]
    pub(crate) fn refusal(&self) -> Option<NotStored> {
        *lock(&self.refusal)
    }
}

impl Drop for FillAccount {
    fn drop(&mut self) {
        self.store.release_fill(self.cap.load(Ordering::Acquire));
        self.store.fills.fetch_sub(1, Ordering::AcqRel);
    }
}

struct Miss {
    store: &'static ResponseCacheStore,
    key: Key,
    verifier: HashBinary,
    internal: Box<[u8]>,
    header: Box<[u8]>,
    facts: FillFacts,
    buf: Vec<u8>,
}

#[async_trait]
impl HandleMiss for Miss {
    async fn write_body(&mut self, data: Bytes, _eof: bool) -> Result<()> {
        let cap = self.facts.account.capacity();
        if (self.buf.len() + data.len()) as u64 > cap {
            // The hook charges every chunk first; reaching here is a bug or a
            // storage used without it.
            self.facts.account.refuse(NotStored::StorageError);
            return Error::e_explain(
                ErrorType::InternalError,
                "fill exceeds its charged capacity",
            );
        }
        if (self.buf.capacity() as u64) < cap {
            self.buf.reserve_exact(cap as usize - self.buf.len());
        }
        self.buf.extend_from_slice(&data);
        Ok(())
    }

    async fn finish(mut self: Box<Self>) -> Result<MissFinishType> {
        let account = Arc::clone(&self.facts.account);
        let expected = account.expected.load(Ordering::Acquire);
        if expected != u64::MAX && self.buf.len() as u64 != expected {
            account.refuse(NotStored::Incomplete);
            return Error::e_explain(ErrorType::InternalError, "body is not complete");
        }
        // Give back the slack: the entry is accounted by capacity. The copy
        // that shrinking may make is charged to the fill budget first; when
        // the budget cannot take it the entry keeps its capacity.
        let len = self.buf.len() as u64;
        if self.buf.capacity() as u64 > len && self.store.reserve_fill(len) {
            self.buf.shrink_to_fit();
            self.store.release_fill(len);
        }
        let head_cost = (self.internal.len() + self.header.len()) as u64;
        let overhead = self.store.overhead.load(Ordering::Acquire);
        let cost = head_cost + self.buf.capacity() as u64 + overhead;
        let body = Bytes::from(std::mem::take(&mut self.buf));
        let size = body.len();
        let entry = Entry {
            key: self.key,
            internal: std::mem::take(&mut self.internal),
            header: std::mem::take(&mut self.header),
            body,
            verifier: self.verifier,
            route: Arc::clone(&self.facts.route),
            route_epoch: self.facts.route_epoch,
            store_epoch: self.facts.store_epoch,
            seq: 0,
            recent: AtomicBool::new(false),
            head_cost,
            cost,
        };
        let mut dropped = Vec::new();
        let result = self.store.insert(entry, &mut dropped);
        drop(dropped);
        match result {
            Ok(()) => Ok(MissFinishType::Created(size)),
            Err(reason) => {
                self.store
                    .counters
                    .commit_refused
                    .fetch_add(1, Ordering::Relaxed);
                account.refuse(reason);
                Error::e_explain(ErrorType::InternalError, "entry was not committed")
            }
        }
    }
}

struct Hit {
    body: Option<Bytes>,
}

#[async_trait]
impl HandleHit for Hit {
    async fn read_body(&mut self) -> Result<Option<Bytes>> {
        Ok(self.body.take())
    }

    async fn finish(
        self: Box<Self>,
        _storage: &'static (dyn Storage + Sync),
        _key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<()> {
        Ok(())
    }

    fn as_any(&self) -> &(dyn Any + Send + Sync) {
        self
    }

    fn as_any_mut(&mut self) -> &mut (dyn Any + Send + Sync) {
        self
    }
}

#[async_trait]
impl Storage for ResponseCacheStore {
    async fn lookup(
        &'static self,
        key: &CacheKey,
        _trace: &SpanHandle,
    ) -> Result<Option<(CacheMeta, HitHandler)>> {
        let Some(entry) = self.find(key) else {
            return Ok(None);
        };
        match CacheMeta::deserialize(&entry.internal, &entry.header) {
            Ok(meta) => {
                let hit: HitHandler = Box::new(Hit {
                    body: Some(entry.body.clone()),
                });
                Ok(Some((meta, hit)))
            }
            Err(_) => {
                // A head that cannot be read back is never served again.
                let _commit = lock(&self.commit);
                if let Some(removed) = self.remove_exact(&entry.key, entry.seq) {
                    self.account_removed(&removed);
                }
                Ok(None)
            }
        }
    }

    async fn get_miss_handler(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<MissHandler> {
        let Some(facts) = key.extensions.get::<FillFacts>().cloned() else {
            return Error::e_explain(ErrorType::InternalError, "fill without facts");
        };
        let (internal, header) = meta.serialize()?;
        Ok(Box::new(Miss {
            store: self,
            key: key.combined_bin(),
            verifier: verifier(key.primary_key()),
            internal: internal.into_boxed_slice(),
            header: header.into_boxed_slice(),
            facts,
            buf: Vec::new(),
        }))
    }

    async fn purge(
        &'static self,
        target: PurgeTarget<'_>,
        _purge_type: PurgeType,
        _trace: &SpanHandle,
    ) -> Result<PurgeOutcome> {
        let hash = target.key().combined_bin();
        let mut dropped = Vec::new();
        let outcome = {
            let _commit = lock(&self.commit);
            let seq = self
                .shard(&hash)
                .read()
                .unwrap_or_else(PoisonError::into_inner)
                .get(&hash)
                .map(|e| e.seq);
            match seq.and_then(|seq| self.remove_exact(&hash, seq)) {
                Some(removed) => {
                    self.account_removed(&removed);
                    self.counters.purged.fetch_add(1, Ordering::Relaxed);
                    dropped.push(removed);
                    PurgeOutcome::Purged(None)
                }
                None => PurgeOutcome::NotFound,
            }
        };
        drop(dropped);
        Ok(outcome)
    }

    async fn update_meta(
        &'static self,
        key: &CacheKey,
        meta: &CacheMeta,
        _trace: &SpanHandle,
    ) -> Result<bool> {
        let Some(old) = self.find(key) else {
            return Ok(false);
        };
        let (internal, header) = meta.serialize()?;
        let head_cost = (internal.len() + header.len()) as u64;
        let entry = Entry {
            key: old.key,
            internal: internal.into_boxed_slice(),
            header: header.into_boxed_slice(),
            body: old.body.clone(),
            verifier: old.verifier,
            route: Arc::clone(&old.route),
            route_epoch: old.route_epoch,
            store_epoch: old.store_epoch,
            seq: 0,
            recent: AtomicBool::new(true),
            head_cost,
            cost: old.cost - old.head_cost + head_cost,
        };
        let mut dropped = Vec::new();
        let result = self.insert(entry, &mut dropped);
        drop(dropped);
        Ok(result.is_ok())
    }

    fn as_any(&self) -> &(dyn Any + Send + Sync + 'static) {
        self
    }
}

#[cfg(test)]
impl ResponseCacheStore {
    /// Sums the cost of every stored entry and checks it against the totals
    /// and the per-route counters; returns `(bytes, entries)`.
    fn audit(&self) -> (u64, u64) {
        let _commit = lock(&self.commit);
        let mut bytes = 0;
        let mut entries = 0;
        let mut per_route: HashMap<usize, (u64, u64)> = HashMap::new();
        let mut routes: HashMap<usize, Arc<RouteState>> = HashMap::new();
        for shard in &self.shards {
            for entry in shard.read().unwrap().values() {
                bytes += entry.cost;
                entries += 1;
                let id = Arc::as_ptr(&entry.route) as usize;
                let slot = per_route.entry(id).or_default();
                slot.0 += entry.cost;
                slot.1 += 1;
                routes.insert(id, Arc::clone(&entry.route));
            }
        }
        assert_eq!(bytes, self.bytes(), "bytes counter");
        assert_eq!(entries, self.entries(), "entries counter");
        for (id, (route_bytes, route_entries)) in per_route {
            assert_eq!(route_bytes, routes[&id].bytes(), "route bytes");
            assert_eq!(route_entries, routes[&id].entries(), "route entries");
        }
        (bytes, entries)
    }
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, SystemTime};

    use pingora::cache::trace::Span;
    use pingora::http::ResponseHeader;

    use gateway_config::ENTRY_OVERHEAD_BYTES;

    use super::super::key::{KeyParts, frame};
    use super::*;

    const OVERHEAD: u64 = 512;

    fn limits(total: u64, entries: u64) -> Limits {
        Limits {
            max_total_bytes: total,
            max_entries: entries,
            max_fill_bytes: 50_000,
            entry_overhead: OVERHEAD,
        }
    }

    fn leak(limits: Limits) -> &'static ResponseCacheStore {
        Box::leak(Box::new(ResponseCacheStore::new(limits)))
    }

    fn span() -> SpanHandle {
        Span::inactive().handle()
    }

    fn meta(fresh: u64) -> CacheMeta {
        let now = SystemTime::now();
        let mut head = ResponseHeader::build(200, None).unwrap();
        head.append_header("content-type", "text/plain").unwrap();
        CacheMeta::new(now + Duration::from_secs(fresh), now, 0, 0, head)
    }

    fn lookup_key(store: &ResponseCacheStore, route: &RouteState, target: &str) -> CacheKey {
        CacheKey::new(
            frame(&KeyParts {
                fingerprint: route.fingerprint,
                route_epoch: route.epoch(),
                store_epoch: store.store_epoch(),
                host: "h",
                target,
                accept_encoding: 0,
                vary: &[],
                partition: &[0],
            }),
            "",
        )
    }

    fn fill_key(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
        account: &Arc<FillAccount>,
    ) -> CacheKey {
        let mut key = lookup_key(store, route, target);
        key.extensions.insert(FillFacts {
            route: Arc::clone(route),
            route_epoch: route.epoch(),
            store_epoch: store.store_epoch(),
            account: Arc::clone(account),
        });
        key
    }

    /// One whole fill, as the request path does it.
    async fn fill(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
        body: &[u8],
    ) -> std::result::Result<(), Option<NotStored>> {
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(body.len() as u64));
        account.charge(body.len()).map_err(Some)?;
        let key = fill_key(store, route, target, &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::copy_from_slice(body), true)
            .await
            .unwrap();
        match miss.finish().await {
            Ok(_) => Ok(()),
            Err(_) => Err(account.refusal()),
        }
    }

    async fn hit(
        store: &'static ResponseCacheStore,
        route: &Arc<RouteState>,
        target: &str,
    ) -> Option<Bytes> {
        let key = lookup_key(store, route, target);
        let (_meta, mut handler) = store.lookup(&key, &span()).await.unwrap()?;
        handler.read_body().await.unwrap()
    }

    #[tokio::test]
    async fn a_filled_entry_is_a_hit_with_the_same_bytes_and_is_accounted() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"hello").await.unwrap();
        assert_eq!(
            hit(store, &route, "/a").await.unwrap(),
            Bytes::from_static(b"hello")
        );
        assert!(hit(store, &route, "/b").await.is_none());
        let (bytes, entries) = store.audit();
        assert_eq!(entries, 1);
        assert!(bytes >= OVERHEAD + 5);
        assert_eq!(route.entries(), 1);
        assert_eq!(store.fill_bytes(), 0, "the fill budget is back to zero");
    }

    #[tokio::test]
    async fn a_verifier_mismatch_is_a_miss_and_is_counted() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"x").await.unwrap();
        // Two different keys with the same 128-bit hash.
        let mut forged = lookup_key(store, &route, "/other");
        forged.set_primary_bin_override(lookup_key(store, &route, "/a").combined_bin());
        assert!(store.lookup(&forged, &span()).await.unwrap().is_none());
        assert_eq!(store.counters.verifier_mismatch.load(Ordering::Relaxed), 1);
        assert!(hit(store, &route, "/a").await.is_some());
    }

    #[tokio::test]
    async fn a_fill_that_is_not_complete_is_not_stored() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(10));
        account.charge(4).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"1234"), true)
            .await
            .unwrap();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Incomplete));
        assert_eq!(store.audit(), (0, 0));
        // The key carries a clone of the account, as the session's key does.
        assert_eq!(store.fill_bytes(), 10, "held while the request is alive");
        drop(key);
        drop(account);
        assert_eq!(store.fill_bytes(), 0);
    }

    #[tokio::test]
    async fn a_miss_handler_refuses_bytes_the_hook_did_not_charge() {
        let store = leak(limits(100_000, 100));
        let route = store.new_route([1; 16], None);
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(4));
        account.charge(4).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        assert!(
            miss.write_body(Bytes::from_static(b"12345"), true)
                .await
                .is_err()
        );
        assert_eq!(account.refusal(), Some(NotStored::StorageError));
    }

    #[test]
    fn the_fill_budget_is_charged_by_capacity_and_given_back() {
        let store = leak(Limits {
            max_fill_bytes: 10_000,
            ..limits(1 << 20, 100)
        });
        let a = FillAccount::new(store, 1 << 20);
        a.charge(10).unwrap();
        assert_eq!(
            a.capacity(),
            4096,
            "a small chunk still holds a minimum buffer"
        );
        a.charge(5000).unwrap();
        assert_eq!(a.capacity(), 8192);
        assert_eq!(store.fill_bytes(), 8192);
        let b = FillAccount::new(store, 1 << 20);
        assert_eq!(
            b.charge(4000),
            Err(NotStored::FillBudget),
            "4096 more would pass 10000"
        );
        assert_eq!(b.refusal(), Some(NotStored::FillBudget));
        assert_eq!(store.fill_bytes(), 8192, "a refused charge holds nothing");
        drop(a);
        assert_eq!(store.fill_bytes(), 0);
        b.charge(4000).unwrap();
        drop(b);
        assert_eq!(store.fill_bytes(), 0);
    }

    #[test]
    fn a_known_length_is_reserved_exactly_and_a_streamed_body_is_capped() {
        let store = leak(limits(1 << 20, 100));
        let known = FillAccount::new(store, 10_000);
        known.expect_length(Some(1_000));
        known.charge(100).unwrap();
        assert_eq!(known.capacity(), 1_000);
        let streamed = FillAccount::new(store, 10_000);
        streamed.charge(6_000).unwrap();
        assert_eq!(streamed.capacity(), 6_000);
        streamed.charge(1_000).unwrap();
        assert_eq!(
            streamed.capacity(),
            10_000,
            "doubling never passes max_body_bytes"
        );
        assert_eq!(streamed.charge(3_001), Err(NotStored::TooLargeStreamed));
        assert_eq!(streamed.refusal(), Some(NotStored::TooLargeStreamed));
        assert_eq!(FillAccount::grown(0, 10, None, 1 << 20), 4096);
        assert_eq!(FillAccount::grown(4096, 5000, None, 1 << 20), 8192);
        assert_eq!(FillAccount::grown(0, 10, Some(7), 1 << 20), 10);
    }

    #[tokio::test]
    async fn totals_never_pass_the_limits_whatever_is_committed() {
        let store = leak(limits(20_000, 12));
        let routes: Vec<_> = (0..3u8).map(|i| store.new_route([i; 16], None)).collect();
        let mut seed = 0x2545_F491_4F6C_DD1Du64;
        let mut next = move || {
            seed ^= seed << 13;
            seed ^= seed >> 7;
            seed ^= seed << 17;
            seed
        };
        for round in 0..400 {
            let route = &routes[(next() % 3) as usize];
            let size = (next() % 3000) as usize;
            let target = format!("/{}", next() % 40);
            let body = vec![7u8; size];
            let _ = fill(store, route, &target, &body).await;
            if round % 7 == 0 {
                let _ = hit(store, route, &target).await;
            }
            let (bytes, entries) = store.audit();
            assert!(bytes <= 20_000, "bytes {bytes} after round {round}");
            assert!(entries <= 12, "entries {entries} after round {round}");
        }
        assert!(store.counters.evicted_capacity.load(Ordering::Relaxed) > 0);
    }

    #[tokio::test]
    async fn entries_that_were_hit_outlive_entries_nobody_asked_for() {
        // The rings are per shard, so the order of eviction depends on where
        // the keys fall; what second chance promises is a strong preference.
        let store = leak(limits(1 << 22, 200));
        let route = store.new_route([1; 16], None);
        for i in 0..200 {
            fill(store, &route, &format!("/old/{i}"), b"x")
                .await
                .unwrap();
        }
        for i in 0..100 {
            assert!(hit(store, &route, &format!("/old/{i}")).await.is_some());
        }
        for i in 0..100 {
            fill(store, &route, &format!("/new/{i}"), b"x")
                .await
                .unwrap();
        }
        let mut touched = 0;
        let mut untouched = 0;
        for i in 0..200 {
            if hit(store, &route, &format!("/old/{i}")).await.is_some() {
                if i < 100 {
                    touched += 1;
                } else {
                    untouched += 1;
                }
            }
        }
        println!("touched survivors {touched}, untouched survivors {untouched}");
        assert!(touched >= 70, "touched survivors: {touched}");
        assert!(untouched <= 40, "untouched survivors: {untouched}");
        store.audit();
    }

    #[tokio::test]
    async fn a_route_share_evicts_the_routes_own_oldest_first() {
        let store = leak(limits(1 << 20, 1000));
        let small = store.new_route([1; 16], Some(3 * (OVERHEAD + 600)));
        let other = store.new_route([2; 16], None);
        fill(store, &other, "/o1", &[1; 100]).await.unwrap();
        fill(store, &other, "/o2", &[1; 100]).await.unwrap();
        for i in 0..6 {
            fill(store, &small, &format!("/s{i}"), &[2; 100])
                .await
                .unwrap();
        }
        assert!(small.bytes() <= 3 * (OVERHEAD + 600));
        assert!(
            hit(store, &small, "/s0").await.is_none(),
            "oldest of the route is gone"
        );
        assert!(hit(store, &small, "/s5").await.is_some(), "newest is kept");
        assert!(
            hit(store, &other, "/o1").await.is_some(),
            "another route is not touched"
        );
        assert!(hit(store, &other, "/o2").await.is_some());
        assert!(store.counters.evicted_share.load(Ordering::Relaxed) > 0);
        store.audit();
    }

    #[tokio::test]
    async fn a_flush_makes_entries_unreachable_at_once_and_the_sweep_removes_them() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        let other = store.new_route([2; 16], None);
        fill(store, &route, "/a", b"12345").await.unwrap();
        fill(store, &route, "/b", b"12345").await.unwrap();
        fill(store, &other, "/a", b"12345").await.unwrap();
        let flushed = store.flush_route(&route);
        assert_eq!(flushed.entries, 2);
        assert!(flushed.bytes > 0);
        assert!(
            hit(store, &route, "/a").await.is_none(),
            "the new epoch is a new key"
        );
        assert!(hit(store, &other, "/a").await.is_some());
        assert_eq!(store.entries(), 3, "still counted until swept");
        assert!(store.sweep_pending());
        store.sweep_begin();
        assert_eq!(store.sweep_step(), 2);
        assert_eq!(store.entries(), 1);
        assert!(!store.sweep_pending());
        store.audit();
        let all = store.flush_all();
        assert_eq!(all.entries, 1);
        assert!(hit(store, &other, "/a").await.is_none());
        store.sweep_begin();
        store.sweep_step();
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn a_fill_that_started_before_a_flush_is_refused_at_commit() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        store.flush_route(&route);
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Flushed));
        assert_eq!(store.audit(), (0, 0));
        // The store flush is refused the same way.
        let account = FillAccount::new(store, 1 << 20);
        account.expect_length(Some(3));
        account.charge(3).unwrap();
        let key = fill_key(store, &route, "/a", &account);
        let mut miss = store
            .get_miss_handler(&key, &meta(60), &span())
            .await
            .unwrap();
        miss.write_body(Bytes::from_static(b"abc"), true)
            .await
            .unwrap();
        store.flush_all();
        assert!(miss.finish().await.is_err());
        assert_eq!(account.refusal(), Some(NotStored::Flushed));
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn a_lowered_limit_converges_in_chunks_without_a_commit() {
        let store = leak(limits(1 << 20, 1000));
        let route = store.new_route([1; 16], None);
        for i in 0..600 {
            fill(store, &route, &format!("/{i}"), &[1; 200])
                .await
                .unwrap();
        }
        assert_eq!(store.entries(), 600);
        store.set_limits(limits(1 << 20, 100));
        assert!(store.over_limits());
        let mut steps = 0;
        while store.over_limits() {
            let removed = store.shrink_step();
            assert!(removed > 0 && removed <= SWEEP_CHUNK);
            steps += 1;
        }
        assert_eq!(steps, 2, "600 entries down to 100 in chunks of 256");
        assert_eq!(store.entries(), 100);
        store.audit();
        store.set_limits(limits(10_000, 1000));
        while store.over_limits() {
            store.shrink_step();
        }
        assert!(store.bytes() <= 10_000);
        store.audit();
    }

    #[tokio::test]
    async fn an_entry_larger_than_the_store_is_refused_not_stored() {
        let store = leak(limits(2_000, 100));
        let route = store.new_route([1; 16], None);
        assert_eq!(
            fill(store, &route, "/big", &[1; 3000]).await,
            Err(Some(NotStored::StorageError))
        );
        assert_eq!(store.audit(), (0, 0));
    }

    #[tokio::test]
    async fn update_meta_and_purge_keep_the_totals_exact() {
        let store = leak(limits(1 << 20, 100));
        let route = store.new_route([1; 16], None);
        fill(store, &route, "/a", b"12345").await.unwrap();
        let (before, _) = store.audit();
        let key = lookup_key(store, &route, "/a");
        let mut longer = meta(60);
        longer
            .response_header_mut()
            .append_header("x-extra", "y".repeat(500))
            .unwrap();
        assert!(store.update_meta(&key, &longer, &span()).await.unwrap());
        let (after, entries) = store.audit();
        assert_eq!(entries, 1);
        assert!(after != before);
        let (_meta, mut handler) = store.lookup(&key, &span()).await.unwrap().unwrap();
        assert_eq!(
            handler.read_body().await.unwrap().unwrap(),
            Bytes::from_static(b"12345")
        );
        let missing = lookup_key(store, &route, "/zzz");
        assert!(!store.update_meta(&missing, &longer, &span()).await.unwrap());
        let compact = key.to_compact();
        assert_eq!(
            store
                .purge(
                    PurgeTarget::Active(&compact),
                    PurgeType::Invalidation,
                    &span()
                )
                .await
                .unwrap(),
            PurgeOutcome::Purged(None)
        );
        assert_eq!(store.audit(), (0, 0));
        assert_eq!(
            store
                .purge(
                    PurgeTarget::Active(&compact),
                    PurgeType::Invalidation,
                    &span()
                )
                .await
                .unwrap(),
            PurgeOutcome::NotFound
        );
    }

    // ---- accounting against the real heap (design criterion A9) ------------

    /// Counts the live heap bytes of the calling thread, so tests running side
    /// by side do not see each other's allocations. The accounting tests fill
    /// and measure on one thread.
    struct CountingAllocator;

    thread_local! {
        static LIVE: std::cell::Cell<i64> = const { std::cell::Cell::new(0) };
    }

    fn live() -> i64 {
        LIVE.try_with(std::cell::Cell::get).unwrap_or(0)
    }

    fn adjust(delta: i64) {
        let _ = LIVE.try_with(|live| live.set(live.get() + delta));
    }

    // SAFETY: every call is forwarded unchanged to the system allocator; only
    // a thread-local counter is updated around it.
    unsafe impl std::alloc::GlobalAlloc for CountingAllocator {
        unsafe fn alloc(&self, layout: std::alloc::Layout) -> *mut u8 {
            let ptr = unsafe { std::alloc::System.alloc(layout) };
            if !ptr.is_null() {
                adjust(layout.size() as i64);
            }
            ptr
        }

        unsafe fn dealloc(&self, ptr: *mut u8, layout: std::alloc::Layout) {
            unsafe { std::alloc::System.dealloc(ptr, layout) };
            adjust(-(layout.size() as i64));
        }

        unsafe fn realloc(&self, ptr: *mut u8, layout: std::alloc::Layout, new: usize) -> *mut u8 {
            let moved = unsafe { std::alloc::System.realloc(ptr, layout, new) };
            if !moved.is_null() {
                adjust(new as i64 - layout.size() as i64);
            }
            moved
        }
    }

    #[global_allocator]
    static COUNTING: CountingAllocator = CountingAllocator;

    /// What `count` fills of `body` bytes cost: the bytes the store accounts
    /// for them, the heap bytes the thread holds because of them, and the
    /// serialised head each entry carries.
    struct Measured {
        count: i64,
        body: i64,
        accounted: i64,
        heap: i64,
        head: i64,
    }

    impl Measured {
        /// The heap an entry holds besides its body and head.
        fn overhead(&self) -> i64 {
            self.heap / self.count - self.body - self.head
        }

        fn check(&self, what: &str) {
            eprintln!(
                "{what}: accounted {} bytes, heap {} bytes per entry (overhead {}, constant {ENTRY_OVERHEAD_BYTES})",
                self.accounted / self.count,
                self.heap / self.count,
                self.overhead()
            );
            assert!(
                self.accounted >= self.heap,
                "{what}: the store accounts {} bytes for {} bytes of heap",
                self.accounted,
                self.heap
            );
            assert!(
                self.accounted * 100 <= self.heap * 110,
                "{what}: the store accounts {} bytes for {} bytes of heap, more than 10 % above",
                self.accounted,
                self.heap
            );
            assert!(
                self.overhead() <= ENTRY_OVERHEAD_BYTES as i64,
                "{what}: an entry holds {} bytes beyond its body and head, more than ENTRY_OVERHEAD_BYTES",
                self.overhead()
            );
        }
    }

    /// How a body arrives.
    #[derive(Clone, Copy)]
    struct Arrival {
        /// Bytes per piece.
        chunk: usize,
        /// Each piece is a slice of a larger buffer.
        slice: bool,
        /// The response had a `Content-Length`.
        known_length: bool,
    }

    fn whole(chunk: usize) -> Arrival {
        Arrival {
            chunk,
            slice: false,
            known_length: true,
        }
    }

    /// Fills `count` entries of `body` bytes, the body arriving as `arrival` says.
    fn measure(count: usize, body: usize, arrival: Arrival) -> Measured {
        let Arrival {
            chunk,
            slice,
            known_length,
        } = arrival;
        let store = leak(Limits {
            entry_overhead: ENTRY_OVERHEAD_BYTES,
            ..limits(1 << 30, 1_000_000)
        });
        let route = store.new_route([1; 16], None);
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let big = vec![7u8; chunk + 4096];
        let fill_one = |target: String| {
            let (store, route, big) = (store, &route, &big);
            async move {
                let account = FillAccount::new(store, 1 << 20);
                account.expect_length(known_length.then_some(body as u64));
                let key = fill_key(store, route, &target, &account);
                let mut miss = store
                    .get_miss_handler(&key, &meta(60), &span())
                    .await
                    .unwrap();
                let mut sent = 0;
                while sent < body {
                    let n = chunk.min(body - sent);
                    account.charge(n).unwrap();
                    let piece = if slice {
                        Bytes::from(big.clone()).slice(100..100 + n)
                    } else {
                        Bytes::copy_from_slice(&big[..n])
                    };
                    sent += n;
                    miss.write_body(piece, sent == body).await.unwrap();
                }
                miss.finish().await.unwrap();
            }
        };
        // One fill first, so what the process sets up once is not charged to the entries.
        runtime.block_on(fill_one("/warm-up".to_string()));
        let (bytes_before, heap_before) = (store.bytes() as i64, live());
        runtime.block_on(async {
            for i in 0..count {
                fill_one(format!("/entry/{i:08}")).await;
            }
        });
        let (internal, header) = meta(60).serialize().unwrap();
        Measured {
            count: count as i64,
            body: body as i64,
            accounted: store.bytes() as i64 - bytes_before,
            heap: live() - heap_before,
            head: (internal.len() + header.len()) as i64,
        }
    }

    /// The accounted size of an entry is within 10 % of what it holds on the
    /// heap, and never below it. Bodies of 1 KiB and more: a smaller entry is
    /// over-counted, which only makes the bound safer.
    #[test]
    fn test_entry_cost_matches_counting_allocator() {
        for body in [1_000, 20_000] {
            measure(500, body, whole(body)).check(&format!("one chunk of {body}"));
        }
        // No Content-Length: the buffer grows by doubling and is trimmed at commit.
        let streamed = Arrival {
            chunk: 700,
            slice: false,
            known_length: false,
        };
        measure(500, 5_000, streamed).check("streamed, 5,000 bytes");
    }

    #[test]
    fn test_many_small_chunks_are_accounted() {
        // One byte at a time: the buffer is charged by capacity and reserved
        // once, so a body that arrives in many pieces holds no more.
        measure(500, 1_000, whole(1)).check("1,000 chunks of 1 byte");
        measure(500, 4_000, whole(3)).check("1,334 chunks of 3 bytes");
        let streamed = Arrival {
            chunk: 1,
            slice: false,
            known_length: false,
        };
        measure(300, 1_000, streamed).check("streamed, 1,000 chunks of 1 byte");
    }

    #[test]
    fn test_slice_of_large_buffer_is_copied() {
        // The stored body is a copy; it does not keep the larger buffer the
        // upstream's piece was sliced from.
        let sliced = |chunk| Arrival {
            chunk,
            slice: true,
            known_length: true,
        };
        measure(500, 1_000, sliced(100)).check("slices of a larger buffer, 100 bytes");
        measure(200, 20_000, sliced(20_000)).check("slices of a larger buffer, 20,000 bytes");
    }

    #[test]
    fn concurrent_fills_lookups_and_flushes_keep_the_totals_within_the_limits() {
        let store = leak(limits(30_000, 20));
        let routes: Vec<_> = (0..2u8)
            .map(|i| store.new_route([i; 16], Some(15_000)))
            .collect();
        let stop = Arc::new(AtomicBool::new(false));
        let sampler = {
            let stop = Arc::clone(&stop);
            std::thread::spawn(move || {
                let mut worst = (0, 0);
                while !stop.load(Ordering::Acquire) {
                    // Both are read lock-free, as the metrics do.
                    worst.0 = worst.0.max(store.bytes());
                    worst.1 = worst.1.max(store.entries());
                }
                worst
            })
        };
        let workers: Vec<_> = (0..6u64)
            .map(|t| {
                let routes = routes.clone();
                std::thread::spawn(move || {
                    let runtime = tokio::runtime::Builder::new_current_thread()
                        .build()
                        .unwrap();
                    let mut seed = 0x9E37_79B9_7F4A_7C15u64 ^ (t + 1);
                    for i in 0..300 {
                        seed ^= seed << 13;
                        seed ^= seed >> 7;
                        seed ^= seed << 17;
                        let route = &routes[(seed % 2) as usize];
                        let target = format!("/{}", (seed >> 8) % 30);
                        let size = ((seed >> 20) % 2500) as usize;
                        runtime.block_on(async {
                            let _ = fill(store, route, &target, &vec![1u8; size]).await;
                            let _ = hit(store, route, &target).await;
                        });
                        if t == 0 && i % 50 == 0 {
                            store.flush_route(route);
                            store.sweep_begin();
                            store.sweep_step();
                        }
                    }
                })
            })
            .collect();
        for worker in workers {
            worker.join().unwrap();
        }
        stop.store(true, Ordering::Release);
        let (max_bytes, max_entries) = sampler.join().unwrap();
        assert!(max_bytes <= 30_000, "bytes seen: {max_bytes}");
        assert!(max_entries <= 20, "entries seen: {max_entries}");
        store.audit();
        assert_eq!(store.fill_bytes(), 0);
    }
}
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::store
````

Expected: the command fails with `test_entry_cost_matches_counting_allocator`.

The three accounting tests fail because the constant of Task 3 is still 512. Read the measurement:

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::store::tests::test_entry_cost -- --nocapture 2>&1 | grep -E 'overhead [0-9]+'
````

Expected: `constant 512`

The overhead the lines print is about 250 bytes for every size. Set the constant to 320:

Change `crates/gateway-config/src/response_cache.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-config/src/response_cache.rs
+++ b/crates/gateway-config/src/response_cache.rs
@@ -14,9 +14,12 @@
 pub const DEFAULT_MAX_TTL_SECONDS: u64 = 300;
 pub const DEFAULT_MAX_BODY_BYTES: u64 = 1_048_576;
 pub const DEFAULT_MAX_HEAD_BYTES: u64 = 16_384;
-/// What an entry costs besides its body and head until the store measures it
-/// (the key, the map slot, the metadata and the buffer's bookkeeping).
-pub const ENTRY_OVERHEAD_BYTES: u64 = 512;
+/// What an entry costs besides its body and head: the entry itself, its slot
+/// in the map and in the eviction ring, and the allocator's bookkeeping. The
+/// store tests measure it with a counting allocator (about 250 bytes) and fail
+/// when this is below the measured value or more than 10 % above an entry's
+/// real size; the rest is headroom for the map and the ring growing.
+pub const ENTRY_OVERHEAD_BYTES: u64 = 320;
 
 /// `spec.response_cache_store` with every default resolved.
 #[derive(Debug, Clone, Copy, PartialEq, Eq)]
PATCH
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::store
````

Expected: `test result: ok.` and `cache::store::tests::totals_never_pass_the_limits_whatever_is_committed ... ok` and `cache::store::tests::test_slice_of_large_buffer_is_copied ... ok`

Run:

````bash
cargo test --locked -p gateway-config
````

Expected: `test result: ok.`

Mutation check (commit a fill that started before a flush). In `crates/gateway-runtime/src/cache/store.rs` replace

````rust
        if entry.route.epoch() != entry.route_epoch || self.store_epoch() != entry.store_epoch {
            return Err(NotStored::Flushed);
        }
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::store`. Expected: the run fails, and the failing tests include `cache::store::tests::a_fill_that_started_before_a_flush_is_refused_at_commit`. Revert the edit before going on.

Mutation check (stop evicting for the entry count). In `crates/gateway-runtime/src/cache/store.rs` replace

````rust

            || self.entries.load(Ordering::Acquire) + 1 > max_entries
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::store`. Expected: the run fails, and the failing tests include `cache::store::tests::totals_never_pass_the_limits_whatever_is_committed`, `cache::store::tests::entries_that_were_hit_outlive_entries_nobody_asked_for`. Revert the edit before going on.

Mutation check (never give fill bytes back). In `crates/gateway-runtime/src/cache/store.rs` replace

````rust
        self.fill_bytes.fetch_sub(bytes, Ordering::AcqRel);
````

with

````rust
        let _ = bytes;
````

then run `cargo test --locked -p gateway-runtime --lib cache::store`. Expected: the run fails, and the failing tests include `cache::store::tests::the_fill_budget_is_charged_by_capacity_and_given_back`. Revert the edit before going on.

Mutation check (ignore a route's share). In `crates/gateway-runtime/src/cache/store.rs` replace

````rust
        self.make_room_in_route(&entry.route, entry.cost, dropped);
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::store`. Expected: the run fails, and the failing tests include `cache::store::tests::a_route_share_evicts_the_routes_own_oldest_first`. Revert the edit before going on.

Mutation check (ignore the recency flag when evicting). In `crates/gateway-runtime/src/cache/store.rs` replace

````rust
            if entry.recent.swap(false, Ordering::Relaxed) {
````

with

````rust
            if entry.recent.swap(false, Ordering::Relaxed) && false {
````

then run `cargo test --locked -p gateway-runtime --lib cache::store`. Expected: the run fails, and the failing tests include `cache::store::tests::entries_that_were_hit_outlive_entries_nobody_asked_for`. Revert the edit before going on.

Mutation check (charge no per-entry overhead, so the accounted size is below the heap). In `crates/gateway-runtime/src/cache/store.rs` replace

````rust
        let overhead = self.store.overhead.load(Ordering::Acquire);
````

with

````rust
        let overhead = 0u64;
````

then run `cargo test --locked -p gateway-runtime --lib cache::store`. Expected: the run fails, and the failing tests include `cache::store::tests::test_entry_cost_matches_counting_allocator`, `cache::store::tests::test_many_small_chunks_are_accounted`, `cache::store::tests::test_slice_of_large_buffer_is_copied`. Revert the edit before going on.

Run the store tests five times; the concurrent test samples the totals from another thread and must pass every time.

Commit:

````bash
git add crates/gateway-runtime/src/cache/store.rs \
  crates/gateway-runtime/src/cache/mod.rs \
  crates/gateway-config/src/response_cache.rs
git commit -m "feat(runtime): add the response cache store with strict byte and entry bounds"
````

### Task 11: Telemetry: the cache's fields and metric families

**Files:** `crates/gateway-telemetry/src/{observation,lib,logs,metrics}.rs`, `crates/gateway-runtime/src/proxy.rs` (one line).

**Interfaces.** Produces:

- `pub struct CacheObservation { result: &'static str, reason: Option<&'static str>, age_seconds: Option<u64>, wait: Option<Duration> }` (derives `Debug, Clone, Copy, PartialEq, Eq`) and `Observation.cache: Option<CacheObservation>`, exported from the crate root.
- Access-log fields `cache`, `cache_reason`, `cache_age_seconds`, `cache_wait_ms`, written only when `cache` is `Some` and the part is present.
- Metric families `gatewayd_cache_requests_total{route,result}` (route label under the series cap, `_other` on overflow, included in `retain_routes` before and after counts), `gatewayd_cache_bypass_total{reason}`, `gatewayd_cache_not_stored_total{reason}`, `gatewayd_cache_lock_waits_total{outcome}` and the unlabelled histogram `gatewayd_cache_lock_wait_seconds`. `BUILT_IN` grows from 24 to 29 names and its exact-length test with it.
- Lock-wait outcomes come from the result and the reason (P5): a hit that waited is `done`, `lock_give_up` and `lock_timeout` are `give_up`, `lock_retry_limit` is `retry_limit`, anything else that waited is `retry`.

`Observation` is built as a full literal in `proxy.rs`, so that file gets `cache: None,` now; Task 13 fills it.

Change `crates/gateway-telemetry/src/observation.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-telemetry/src/observation.rs
+++ b/crates/gateway-telemetry/src/observation.rs
@@ -64,6 +64,22 @@
     pub retried: bool,
     /// Set when the matched route has a `url_rewrite` filter (E1b).
     pub rewrite: Option<RewriteObservation<'a>>,
+    /// What the response cache did; `None` on a route that binds no
+    /// `response_cache` policy (E4).
+    pub cache: Option<CacheObservation>,
+}
+
+/// The cache's part of a request. `result` is `hit`, `miss`, `expired`,
+/// `revalidated` or `bypass`; `reason` is a closed name of the design
+/// (sections 7.1, 7.2 and 10.1), never derived from request data.
+#[derive(Debug, Clone, Copy, PartialEq, Eq)]
+pub struct CacheObservation {
+    pub result: &'static str,
+    pub reason: Option<&'static str>,
+    /// The `Age` of a hit.
+    pub age_seconds: Option<u64>,
+    /// How long the request waited behind another fill.
+    pub wait: Option<Duration>,
 }
 
 /// What a `url_rewrite` did to this request: raw paths without the query,
PATCH
````

Change `crates/gateway-telemetry/src/lib.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-telemetry/src/lib.rs
+++ b/crates/gateway-telemetry/src/lib.rs
@@ -14,8 +14,8 @@
 pub use logs::{LogLevel, access_line, should_log};
 pub use metrics::{MAX_SERIES, Metrics, OTHER, StreamGuard, UNMATCHED};
 pub use observation::{
-    CorsOutcome, Observation, PluginError, PluginOutcome, PolicyOutcome, PythonCall,
-    RewriteObservation,
+    CacheObservation, CorsOutcome, Observation, PluginError, PluginOutcome, PolicyOutcome,
+    PythonCall, RewriteObservation,
 };
 pub use redaction::{MAX_LOGGED_PATH_BYTES, log_path};
 pub use server::{Handler, HttpServer, METRICS_THREAD, MetricsServer, Reply};
PATCH
````

Change `crates/gateway-telemetry/src/logs.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-telemetry/src/logs.rs
+++ b/crates/gateway-telemetry/src/logs.rs
@@ -78,6 +78,18 @@
     if let Some(cors) = obs.cors {
         map.insert("cors".into(), Value::from(cors.as_str()));
     }
+    if let Some(cache) = obs.cache {
+        map.insert("cache".into(), Value::from(cache.result));
+        if let Some(reason) = cache.reason {
+            map.insert("cache_reason".into(), Value::from(reason));
+        }
+        if let Some(age) = cache.age_seconds {
+            map.insert("cache_age_seconds".into(), Value::from(age));
+        }
+        if let Some(wait) = cache.wait {
+            map.insert("cache_wait_ms".into(), Value::from(ms(wait)));
+        }
+    }
     if let Some(id) = obs.plugin_id {
         map.insert("plugin_id".into(), Value::from(id));
     }
@@ -113,7 +125,9 @@
 #[cfg(test)]
 mod tests {
     use super::*;
-    use crate::observation::{PluginError, PluginOutcome, PythonCall, RewriteObservation};
+    use crate::observation::{
+        CacheObservation, PluginError, PluginOutcome, PythonCall, RewriteObservation,
+    };
 
     fn obs(status: Option<u16>, error: Option<&'static str>) -> Observation<'static> {
         Observation {
@@ -181,6 +195,45 @@
         let line = access_line(LogLevel::Info, &retried).unwrap();
         assert_eq!(line["retried"], true);
         assert_eq!(line["schema"], 1);
+    }
+
+    #[test]
+    fn cache_fields_are_written_only_when_the_route_has_a_cache() {
+        let plain = access_line(LogLevel::Info, &obs(Some(200), None)).unwrap();
+        for field in [
+            "cache",
+            "cache_reason",
+            "cache_age_seconds",
+            "cache_wait_ms",
+        ] {
+            assert!(plain.get(field).is_none(), "{field}");
+        }
+        let hit = Observation {
+            cache: Some(CacheObservation {
+                result: "hit",
+                reason: None,
+                age_seconds: Some(7),
+                wait: Some(std::time::Duration::from_millis(12)),
+            }),
+            ..obs(Some(200), None)
+        };
+        let line = access_line(LogLevel::Info, &hit).unwrap();
+        assert_eq!(line["cache"], "hit");
+        assert_eq!(line["cache_age_seconds"], 7);
+        assert_eq!(line["cache_wait_ms"], 12.0);
+        assert!(line.get("cache_reason").is_none());
+        let bypass = Observation {
+            cache: Some(CacheObservation {
+                result: "bypass",
+                reason: Some("authorization"),
+                age_seconds: None,
+                wait: None,
+            }),
+            ..obs(Some(200), None)
+        };
+        let line = access_line(LogLevel::Info, &bypass).unwrap();
+        assert_eq!(line["cache"], "bypass");
+        assert_eq!(line["cache_reason"], "authorization");
     }
 
     #[test]
PATCH
````

Change `crates/gateway-telemetry/src/metrics.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-telemetry/src/metrics.rs
+++ b/crates/gateway-telemetry/src/metrics.rs
@@ -126,6 +126,11 @@
     rate_limited: BTreeMap<String, u64>,
     ip_denied: BTreeMap<String, u64>,
     cors_preflights: BTreeMap<(String, &'static str), u64>,
+    cache_requests: BTreeMap<(String, &'static str), u64>,
+    cache_bypass: BTreeMap<&'static str, u64>,
+    cache_not_stored: BTreeMap<&'static str, u64>,
+    cache_lock_waits: BTreeMap<&'static str, u64>,
+    cache_lock_wait: Option<Histogram>,
     client_ip_fallbacks: BTreeMap<(String, &'static str), u64>,
     plugin_failures: BTreeMap<(String, &'static str), u64>,
     plugin_bypassed: BTreeMap<(String, &'static str), u64>,
@@ -164,7 +169,7 @@
 }
 
 /// Family names `render` writes itself (without `PREFIX`).
-const BUILT_IN: [&str; 24] = [
+const BUILT_IN: [&str; 29] = [
     "build_info",
     "requests_total",
     "request_duration_seconds",
@@ -189,6 +194,11 @@
     "plugin_bypassed_total",
     "plugin_rejections_total",
     "plugin_call_seconds",
+    "cache_requests_total",
+    "cache_bypass_total",
+    "cache_not_stored_total",
+    "cache_lock_waits_total",
+    "cache_lock_wait_seconds",
 ];
 
 /// Values read at scrape time. A separate lock: they are copied (cheap
@@ -313,6 +323,11 @@
             rate_limited,
             ip_denied,
             cors_preflights,
+            cache_requests,
+            cache_bypass,
+            cache_not_stored,
+            cache_lock_waits,
+            cache_lock_wait,
             client_ip_fallbacks,
             plugin_failures,
             plugin_bypassed,
@@ -394,6 +409,42 @@
         {
             *count += 1;
         }
+        if let Some(cache) = obs.cache {
+            if let Some(count) = slot(
+                cache_requests,
+                (route.clone(), cache.result),
+                || (other(), cache.result),
+                series,
+                || 0,
+            ) {
+                *count += 1;
+            }
+            // The reasons are closed sets, so they carry no route label.
+            if let Some(reason) = cache.reason {
+                let reasons = if cache.result == "bypass" {
+                    &mut *cache_bypass
+                } else {
+                    &mut *cache_not_stored
+                };
+                if let Some(count) = slot(reasons, reason, || reason, series, || 0) {
+                    *count += 1;
+                }
+            }
+            if let Some(wait) = cache.wait {
+                let outcome = match (cache.result, cache.reason) {
+                    (_, Some("lock_retry_limit")) => "retry_limit",
+                    (_, Some("lock_give_up" | "lock_timeout")) => "give_up",
+                    ("hit", _) => "done",
+                    _ => "retry",
+                };
+                if let Some(count) = slot(cache_lock_waits, outcome, || outcome, series, || 0) {
+                    *count += 1;
+                }
+                cache_lock_wait
+                    .get_or_insert_with(|| Histogram::new(&DURATION_BUCKETS))
+                    .observe(wait);
+            }
+        }
         if let Some((listener, reason)) = fallback
             && let Some(count) = slot(
                 client_ip_fallbacks,
@@ -477,6 +528,7 @@
             + inner.rate_limited.len()
             + inner.ip_denied.len()
             + inner.cors_preflights.len()
+            + inner.cache_requests.len()
             + inner.plugin_failures.len()
             + inner.plugin_bypassed.len()
             + inner.plugin_rejections.len();
@@ -486,6 +538,7 @@
         inner.rate_limited.retain(|r, _| kept(r));
         inner.ip_denied.retain(|r, _| kept(r));
         inner.cors_preflights.retain(|(r, _), _| kept(r));
+        inner.cache_requests.retain(|(r, _), _| kept(r));
         inner.plugin_failures.retain(|(r, _), _| kept(r));
         inner.plugin_bypassed.retain(|(r, _), _| kept(r));
         inner.plugin_rejections.retain(|r, _| kept(r));
@@ -495,6 +548,7 @@
             + inner.rate_limited.len()
             + inner.ip_denied.len()
             + inner.cors_preflights.len()
+            + inner.cache_requests.len()
             + inner.plugin_failures.len()
             + inner.plugin_bypassed.len()
             + inner.plugin_rejections.len();
@@ -944,6 +998,59 @@
         );
         labelled_counters(
             &mut out,
+            "cache_requests_total",
+            "Requests on routes that bind response_cache, by route and result.",
+            &inner
+                .cache_requests
+                .iter()
+                .map(|((r, result), v)| {
+                    (
+                        format!("route=\"{}\",result=\"{result}\"", label_value(r)),
+                        *v,
+                    )
+                })
+                .collect::<Vec<_>>(),
+        );
+        labelled_counters(
+            &mut out,
+            "cache_bypass_total",
+            "Requests that did not use the cache, by closed reason.",
+            &inner
+                .cache_bypass
+                .iter()
+                .map(|(reason, v)| (format!("reason=\"{reason}\""), *v))
+                .collect::<Vec<_>>(),
+        );
+        labelled_counters(
+            &mut out,
+            "cache_not_stored_total",
+            "Responses the cache did not store, by closed reason.",
+            &inner
+                .cache_not_stored
+                .iter()
+                .map(|(reason, v)| (format!("reason=\"{reason}\""), *v))
+                .collect::<Vec<_>>(),
+        );
+        labelled_counters(
+            &mut out,
+            "cache_lock_waits_total",
+            "Requests that waited behind another fill, by outcome.",
+            &inner
+                .cache_lock_waits
+                .iter()
+                .map(|(outcome, v)| (format!("outcome=\"{outcome}\""), *v))
+                .collect::<Vec<_>>(),
+        );
+        if let Some(wait) = &inner.cache_lock_wait {
+            plain_histogram(
+                &mut out,
+                "cache_lock_wait_seconds",
+                "Time requests spent waiting behind a fill.",
+                wait,
+            );
+        }
+        labelled_counters(
+            &mut out,
             "client_ip_fallbacks_total",
             "Requests whose forwarded client chain was not used, by listener and reason.",
             &inner
@@ -1170,6 +1277,21 @@
     }
 }
 
+/// A histogram with no label.
+fn plain_histogram(out: &mut String, name: &str, help: &str, h: &Histogram) {
+    header(out, name, help, "histogram");
+    for (bound, count) in h.bounds.iter().zip(&h.counts) {
+        let _ = writeln!(out, "{PREFIX}{name}_bucket{{le=\"{bound}\"}} {count}");
+    }
+    let _ = writeln!(
+        out,
+        "{PREFIX}{name}_bucket{{le=\"+Inf\"}} {}\n{PREFIX}{name}_sum {}\n{PREFIX}{name}_count {}",
+        h.count,
+        Number(h.sum),
+        h.count
+    );
+}
+
 /// Resident memory and open file descriptors, read from `/proc` at scrape
 /// time. Empty where `/proc` does not exist (macOS).
 fn process_metrics() -> Vec<(&'static str, &'static str, f64)> {
@@ -1199,7 +1321,7 @@
 #[cfg(test)]
 mod tests {
     use super::*;
-    use crate::observation::PythonCall;
+    use crate::observation::{CacheObservation, PythonCall};
 
     fn obs(route: Option<&'static str>, status: u16) -> Observation<'static> {
         Observation {
@@ -1323,6 +1445,52 @@
         assert!(text.contains(
             "gatewayd_requests_total{route=\"_other\",status_class=\"5xx\",error=\"g\"}"
         ));
+    }
+
+    #[test]
+    fn cache_results_reasons_and_waits_have_their_own_families_under_the_cap() {
+        let m = Metrics::new("t");
+        let cached = |route, result, reason, wait: Option<u64>| Observation {
+            cache: Some(CacheObservation {
+                result,
+                reason,
+                age_seconds: None,
+                wait: wait.map(Duration::from_millis),
+            }),
+            ..obs(Some(route), 200)
+        };
+        m.observe(&cached("a", "miss", None, None));
+        m.observe(&cached("a", "hit", None, Some(40)));
+        m.observe(&cached("a", "bypass", Some("authorization"), None));
+        m.observe(&cached("a", "miss", Some("set_cookie"), None));
+        m.observe(&cached("a", "miss", Some("lock_give_up"), Some(900)));
+        m.observe(&obs(Some("b"), 200));
+        let text = m.render();
+        for series in [
+            "gatewayd_cache_requests_total{route=\"a\",result=\"miss\"} 3",
+            "gatewayd_cache_requests_total{route=\"a\",result=\"hit\"} 1",
+            "gatewayd_cache_requests_total{route=\"a\",result=\"bypass\"} 1",
+            "gatewayd_cache_bypass_total{reason=\"authorization\"} 1",
+            "gatewayd_cache_not_stored_total{reason=\"set_cookie\"} 1",
+            "gatewayd_cache_lock_waits_total{outcome=\"done\"} 1",
+            "gatewayd_cache_lock_waits_total{outcome=\"give_up\"} 1",
+            "gatewayd_cache_lock_wait_seconds_count 2",
+        ] {
+            assert!(text.contains(series), "{series}\n{text}");
+        }
+        // A route without a cache has no cache series.
+        assert!(!text.contains("route=\"b\",result="));
+
+        // The route label obeys the series cap like every other family.
+        let m = Metrics::new("t");
+        for i in 0..2 * MAX_SERIES {
+            m.observe(&cached(leak(format!("r{i}")), "hit", None, None));
+        }
+        assert!(m.series() <= MAX_SERIES, "{}", m.series());
+        assert!(
+            m.render()
+                .contains("gatewayd_cache_requests_total{route=\"_other\",result=\"hit\"}")
+        );
     }
 
     #[test]
@@ -2070,7 +2238,7 @@
         ] {
             assert!(sources.taken(name), "{name}");
         }
-        assert_eq!(BUILT_IN.len(), 24);
+        assert_eq!(BUILT_IN.len(), 29);
     }
 
     #[test]
PATCH
````

Change `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -701,6 +701,7 @@
                         .and_then(|r| r.effective.host.as_deref()),
                 }
             }),
+            cache: None,
         };
         self.telemetry.observe(&obs);
         if let Some(line) = access_line(events::level().into(), &obs) {
PATCH
````

Run:

````bash
cargo test --locked -p gateway-telemetry
````

Expected: `test result: ok.` and `logs::tests::cache_fields_are_written_only_when_the_route_has_a_cache ... ok` and metrics::tests::cache_results_reasons_and_waits_have_their_own_families_under_the_cap ... ok

Run:

````bash
cargo check --locked -p gateway-runtime
````

Expected: `Finished`

Commit:

````bash
git add crates/gateway-telemetry/src/observation.rs \
  crates/gateway-telemetry/src/lib.rs \
  crates/gateway-telemetry/src/logs.rs \
  crates/gateway-telemetry/src/metrics.rs \
  crates/gateway-runtime/src/proxy.rs
git commit -m "feat(telemetry): add the response cache fields and metric families"
````

### Task 12: The cache runtime, the route fingerprint and the carry-over between generations

**Files:** `crates/gateway-runtime/src/cache/route.rs` (new, with tests), `crates/gateway-runtime/src/cache/mod.rs`, `crates/gateway-runtime/src/snapshot.rs`.

**Interfaces.** Consumes: `ResponseCacheStore`, `CompiledConfig`, `CompiledCache`, Pingora's `CacheLock::new_boxed`, `Predictor::<16>`. Produces:

- `pub(crate) struct CacheRuntime { store: &'static ResponseCacheStore, predictor: &'static (dyn CacheablePredictor + Sync) }` with `lock(&self) -> (&'static CacheKeyLockImpl, Duration)` and `apply(&self, &CompiledCacheStore)`; `runtime() -> Option<&'static CacheRuntime>`; `runtime_for(&CompiledCacheStore) -> &'static CacheRuntime` (creates the runtime on first use and never frees it, P4).
- `pub(crate) struct RouteCache { policy: Arc<CompiledCache>, handle: Arc<RouteHandle> }`; `RouteHandle { state: Arc<RouteState> }` whose `Drop` retires the state and requests a sweep.
- `pub(crate) fn prepare_routes(config: &CompiledConfig, previous: Option<&[Option<RouteCache>]>) -> Vec<Option<RouteCache>>`: a route whose fingerprint equals the one of a route in `previous` (found by fingerprint, which starts with the route id, not by position) keeps its state, its entries and its flush epoch. Preparing changes no entry, so a rejected reload leaves every entry alone; it does create the process-wide runtime (store, lock and predictor, P4) the first time a document with a cache is prepared, so a rejected first document leaves an idle runtime sized from its limits, and the predictor is not resized later.
- `pub(crate) fn publish(config, routes)`: applies the limits and route shares of a generation that is being published, and flushes the store when no route uses it (removing the store or the last policy empties it; it stays allocated and dormant).
- `pub(crate) fn fingerprint(config, route, policy) -> [u8; 16]`: route id; each backend's id, protocol, `tls` block and `ca_file` path and endpoint addresses as written; the route's `filters`; whether the route binds `cors`; every policy field except `max_bytes`; the partition. It leaves out weights, health, listeners, hostnames, other policies, `ip_access`, the content of the `cors` policy and rate limits.
- `Snapshot.cache: Vec<Option<RouteCache>>` and `Snapshot::cache(&self, index) -> Option<&RouteCache>`; `SnapshotStore::new_shared` and `publish_shared` call `publish`.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -6,6 +6,7 @@
 pub(crate) mod admission;
 pub(crate) mod eligibility;
 pub(crate) mod key;
+pub(crate) mod route;
 pub(crate) mod store;
 
 /// Why a request did not use the cache. A closed set: it is the `cache_reason`
PATCH
````

Create `crates/gateway-runtime/src/cache/route.rs`:

````rust
//! The process-wide cache runtime and the per-route state a snapshot holds
//! (design sections 4.1, 6.4 and 7.9).

use std::fmt;
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use arc_swap::ArcSwap;
use gateway_config::{
    CompiledCache, CompiledCacheStore, CompiledConfig, CompiledRoute, ENTRY_OVERHEAD_BYTES,
};
use pingora::cache::key::hash_key;
use pingora::cache::lock::{CacheKeyLockImpl, CacheLock};
use pingora::cache::predictor::{CacheablePredictor, Predictor};

use super::NotStored;
use super::store::{Limits, ResponseCacheStore, RouteState};

/// Shards of the predictor; its total size is `min(max_entries, 65536)` slots.
const PREDICTOR_SHARDS: usize = 16;

/// Tag of the fingerprint layout; change it to make every older entry
/// unreachable.
const FINGERPRINT_TAG: &[u8] = b"zgf1";

struct LockCell {
    lock: &'static CacheKeyLockImpl,
    fill_timeout: Duration,
}

/// The store, the fill lock and the predictor. Created by the first published
/// generation that needs them and never freed: Pingora takes them as
/// `&'static`.
pub(crate) struct CacheRuntime {
    pub(crate) store: &'static ResponseCacheStore,
    lock: ArcSwap<LockCell>,
    pub(crate) predictor: &'static (dyn CacheablePredictor + Sync),
}

static RUNTIME: OnceLock<CacheRuntime> = OnceLock::new();

pub(crate) fn limits_of(config: &CompiledCacheStore) -> Limits {
    Limits {
        max_total_bytes: config.max_total_bytes,
        max_entries: config.max_entries,
        max_fill_bytes: config.max_fill_bytes,
        entry_overhead: ENTRY_OVERHEAD_BYTES,
    }
}

fn lock_cell(fill_timeout_ms: u64) -> Arc<LockCell> {
    let fill_timeout = Duration::from_millis(fill_timeout_ms);
    let lock: &'static CacheKeyLockImpl = Box::leak(CacheLock::new_boxed(fill_timeout));
    Arc::new(LockCell { lock, fill_timeout })
}

/// The runtime if a generation has created it.
pub(crate) fn runtime() -> Option<&'static CacheRuntime> {
    RUNTIME.get()
}

/// The runtime, created with `config` if this is the first call. An existing
/// runtime keeps its limits: they change when a generation is published
/// (`CacheRuntime::apply`), never while one is only being prepared.
pub(crate) fn runtime_for(config: &CompiledCacheStore) -> &'static CacheRuntime {
    RUNTIME.get_or_init(|| {
        let store: &'static ResponseCacheStore =
            Box::leak(Box::new(ResponseCacheStore::new(limits_of(config))));
        let slots = config.max_entries.min(65_536) as usize;
        let predictor: &'static (dyn CacheablePredictor + Sync) =
            Box::leak(Box::new(Predictor::<PREDICTOR_SHARDS>::new(
                (slots / PREDICTOR_SHARDS).max(1),
                Some(|reason: &'static str| !NotStored::stable_name(reason)),
            )));
        CacheRuntime {
            store,
            lock: ArcSwap::new(lock_cell(config.fill_timeout_ms)),
            predictor,
        }
    })
}

impl CacheRuntime {
    /// Makes `config` the live setting: limits at once, and a new lock object
    /// when the fill timeout changed (the old one stays reachable only by the
    /// requests that already hold it).
    pub(crate) fn apply(&self, config: &CompiledCacheStore) {
        self.store.set_limits(limits_of(config));
        if self.lock.load().fill_timeout != Duration::from_millis(config.fill_timeout_ms) {
            self.lock.store(lock_cell(config.fill_timeout_ms));
        }
    }

    /// The fill lock and its age timeout.
    pub(crate) fn lock(&self) -> (&'static CacheKeyLockImpl, Duration) {
        let cell = self.lock.load();
        (cell.lock, cell.fill_timeout)
    }
}

/// What a snapshot holds of one cached route. The handle is shared with the
/// next snapshot while the fingerprint is unchanged; when the last holder
/// goes (on the janitor, with its generation) the route's entries are swept.
pub(crate) struct RouteCache {
    pub(crate) policy: Arc<CompiledCache>,
    pub(crate) handle: Arc<RouteHandle>,
}

impl fmt::Debug for RouteCache {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RouteCache")
            .field("policy", &self.policy.policy_id)
            .finish_non_exhaustive()
    }
}

pub(crate) struct RouteHandle {
    pub(crate) state: Arc<RouteState>,
    runtime: &'static CacheRuntime,
}

impl Drop for RouteHandle {
    fn drop(&mut self) {
        self.state.retire();
        self.runtime.store.request_sweep();
    }
}

/// The cache state of every route of `config`, in route order. A route whose
/// fingerprint equals the one of the same route in `previous` keeps that
/// state, and with it its entries and its flush epoch.
pub(crate) fn prepare_routes(
    config: &CompiledConfig,
    previous: Option<&[Option<RouteCache>]>,
) -> Vec<Option<RouteCache>> {
    let Some(store_config) = config.cache_store.as_ref() else {
        return config.routes.iter().map(|_| None).collect();
    };
    let runtime = runtime_for(store_config);
    config
        .routes
        .iter()
        .map(|route| {
            let policy = route.cache.as_ref()?;
            let fingerprint = fingerprint(config, route, policy);
            // The fingerprint starts with the route id, so a route is found by
            // what it is, not by its position: a route inserted before it
            // leaves its entries alone.
            let kept = previous
                .into_iter()
                .flatten()
                .flatten()
                .find(|old| {
                    old.handle.state.fingerprint == fingerprint && !old.handle.state.is_retired()
                })
                .map(|old| Arc::clone(&old.handle));
            let handle = kept.unwrap_or_else(|| {
                Arc::new(RouteHandle {
                    state: runtime.store.new_route(fingerprint, policy.max_bytes),
                    runtime,
                })
            });
            Some(RouteCache {
                policy: Arc::clone(policy),
                handle,
            })
        })
        .collect()
}

/// Applies the settings of a generation that is being published: the store's
/// limits, each route's share, and the flush of a store no route uses.
pub(crate) fn publish(config: &CompiledConfig, routes: &[Option<RouteCache>]) {
    let used = routes.iter().any(Option::is_some);
    match (config.cache_store.as_ref(), runtime()) {
        (Some(store_config), Some(runtime)) if used => {
            runtime.apply(store_config);
            for cache in routes.iter().flatten() {
                cache.handle.state.set_max_bytes(cache.policy.max_bytes);
            }
        }
        (_, Some(runtime)) => {
            // Removing the store or the last policy empties it; it stays
            // allocated and dormant.
            runtime.store.flush_all();
        }
        _ => {}
    }
}

fn put(out: &mut Vec<u8>, bytes: &[u8]) {
    out.extend_from_slice(&(bytes.len() as u32).to_be_bytes());
    out.extend_from_slice(bytes);
}

fn put_list(out: &mut Vec<u8>, items: &[String]) {
    out.extend_from_slice(&(items.len() as u32).to_be_bytes());
    for item in items {
        put(out, item.as_bytes());
    }
}

/// The route fingerprint (design section 6.4): what the route sends upstream,
/// how it stores, and whether it binds `cors`. It leaves out weights, health,
/// listeners, hostnames, other policies and the policy's `max_bytes`.
pub(crate) fn fingerprint(
    config: &CompiledConfig,
    route: &CompiledRoute,
    policy: &CompiledCache,
) -> [u8; 16] {
    let mut out = Vec::with_capacity(256);
    put(&mut out, FINGERPRINT_TAG);
    put(&mut out, route.id.as_bytes());
    for backend_ref in &route.backend_refs {
        let backend = &config.backends[backend_ref.backend_index];
        put(&mut out, backend.id.as_bytes());
        put(&mut out, format!("{:?}", backend.protocol).as_bytes());
        match &backend.tls {
            Some(tls) => {
                put(&mut out, b"tls");
                put(&mut out, tls.server_name.as_bytes());
                put(&mut out, tls.ca_file.as_deref().unwrap_or("").as_bytes());
            }
            None => put(&mut out, b"plain"),
        }
        let endpoints: Vec<String> = backend
            .endpoints
            .iter()
            .map(|e| e.address.clone())
            .collect();
        put_list(&mut out, &endpoints);
    }
    put(&mut out, format!("{:?}", route.filters).as_bytes());
    put(&mut out, &[u8::from(policy.route_binds_cors)]);
    put(
        &mut out,
        &policy.default_ttl_seconds.unwrap_or(u64::MAX).to_be_bytes(),
    );
    for number in [
        policy.max_ttl_seconds,
        policy.negative_max_seconds,
        policy.max_body_bytes,
        policy.max_head_bytes,
        policy.revision,
    ] {
        put(&mut out, &number.to_be_bytes());
    }
    put_list(&mut out, &policy.vary);
    put_list(&mut out, &policy.ignore_request_headers);
    put_list(&mut out, &policy.bypass_request_headers);
    put_list(&mut out, &policy.bypass_query_params);
    put(&mut out, format!("{:?}", policy.partition).as_bytes());
    hash_key(&out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_config::{CompileContext, compile_config, parse_config};
    use serde_json::{Value, json};

    fn base() -> Value {
        serde_json::from_str(include_str!(
            "../../../../examples/standalone/gateway-cache.json"
        ))
        .unwrap()
    }

    fn compile(doc: &Value) -> CompiledConfig {
        let native = parse_config(&serde_json::to_vec(doc).unwrap()).unwrap();
        compile_config(native, &CompileContext::standalone()).unwrap()
    }

    fn print(doc: &Value) -> [u8; 16] {
        let config = compile(doc);
        let route = &config.routes[0];
        fingerprint(&config, route, route.cache.as_ref().unwrap())
    }

    fn edited(f: impl FnOnce(&mut Value)) -> [u8; 16] {
        let mut doc = base();
        f(&mut doc);
        print(&doc)
    }

    #[test]
    fn what_the_route_sends_or_stores_changes_the_fingerprint() {
        let original = print(&base());
        let changes: Vec<(&str, [u8; 16])> = vec![
            (
                "revision",
                edited(|d| d["spec"]["policies"][0]["revision"] = json!(1)),
            ),
            (
                "default ttl",
                edited(|d| d["spec"]["policies"][0]["ttl"]["default_seconds"] = json!(61)),
            ),
            (
                "max ttl",
                edited(|d| d["spec"]["policies"][0]["ttl"]["max_seconds"] = json!(301)),
            ),
            (
                "vary",
                edited(|d| d["spec"]["policies"][0]["vary"] = json!(["accept-language", "accept"])),
            ),
            (
                "max body",
                edited(|d| d["spec"]["policies"][0]["max_body_bytes"] = json!(2048)),
            ),
            (
                "ignored header",
                edited(|d| d["spec"]["policies"][0]["ignore_request_headers"] = json!(["x-trace"])),
            ),
            (
                "bypass query",
                edited(|d| d["spec"]["policies"][0]["bypass_query_params"] = json!(["session"])),
            ),
            (
                "endpoint",
                edited(|d| {
                    d["spec"]["backends"][0]["endpoints"][0]["address"] = json!("127.0.0.1:9001")
                }),
            ),
            (
                "backend protocol",
                edited(|d| d["spec"]["backends"][0]["protocol"] = json!("HTTP2")),
            ),
            (
                "filters",
                edited(|d| {
                    d["spec"]["routes"][0]["filters"] = json!([
                        {"type": "response_header_modifier", "set": [{"name": "x-a", "value": "1"}]}
                    ])
                }),
            ),
            (
                "route id",
                edited(|d| d["spec"]["routes"][0]["id"] = json!("renamed-route")),
            ),
        ];
        for (what, changed) in changes {
            assert_ne!(changed, original, "{what} must change the fingerprint");
        }
    }

    #[test]
    fn binding_cors_changes_the_fingerprint() {
        let with_cors = edited(|d| {
            d["spec"]["policies"].as_array_mut().unwrap().push(json!({
                "id": "web", "kind": "cors",
                "allow_origins": ["https://app.example.com"],
                "allow_methods": ["GET"],
            }));
            d["spec"]["routes"][0]["policy_ids"] = json!(["catalog-cache", "web"]);
        });
        assert_ne!(with_cors, print(&base()));
    }

    #[test]
    fn what_the_route_does_not_send_or_store_leaves_the_fingerprint() {
        let original = print(&base());
        let same: Vec<(&str, [u8; 16])> = vec![
            (
                "max_bytes",
                edited(|d| d["spec"]["policies"][0]["max_bytes"] = json!(8_000_000)),
            ),
            (
                "an unrelated policy",
                edited(|d| {
                    d["spec"]["policies"]
                        .as_array_mut()
                        .unwrap()
                        .push(json!({"id": "spare", "kind": "ip_access", "allow": ["127.0.0.0/8"]}))
                }),
            ),
            (
                "hostnames",
                edited(|d| {
                    d["spec"]["routes"][0]["hostnames"] = json!(["api.localhost", "b.localhost"])
                }),
            ),
            (
                "listener address",
                edited(|d| d["spec"]["listeners"][0]["address"] = json!("127.0.0.1:8081")),
            ),
            (
                "backend weight",
                edited(|d| {
                    d["spec"]["routes"][0]["action"]["backend_refs"][0]["weight"] = json!(5)
                }),
            ),
            (
                "store sizes",
                edited(|d| d["spec"]["response_cache_store"] = json!({"max_entries": 100})),
            ),
        ];
        for (what, unchanged) in same {
            assert_eq!(
                unchanged, original,
                "{what} must not change the fingerprint"
            );
        }
    }

    #[test]
    fn a_route_keeps_its_state_while_the_fingerprint_is_unchanged_and_gets_a_new_one_when_it_changes()
     {
        let first_config = compile(&base());
        let first = prepare_routes(&first_config, None);
        let kept = prepare_routes(&first_config, Some(&first));
        assert!(Arc::ptr_eq(
            &first[0].as_ref().unwrap().handle,
            &kept[0].as_ref().unwrap().handle
        ));

        let mut doc = base();
        doc["spec"]["policies"][0]["revision"] = json!(7);
        let changed_config = compile(&doc);
        let changed = prepare_routes(&changed_config, Some(&first));
        let old = &first[0].as_ref().unwrap().handle;
        let new = &changed[0].as_ref().unwrap().handle;
        assert!(!Arc::ptr_eq(old, new));
        assert!(!new.state.is_retired());
    }

    #[test]
    fn a_route_inserted_before_a_cached_route_leaves_its_state_alone() {
        let first_config = compile(&base());
        let first = prepare_routes(&first_config, None);
        let mut doc = base();
        let mut other = doc["spec"]["routes"][0].clone();
        other["id"] = json!("first-route");
        other["hostnames"] = json!(["other.localhost"]);
        other["policy_ids"] = json!([]);
        doc["spec"]["routes"]
            .as_array_mut()
            .unwrap()
            .insert(0, other);
        let config = compile(&doc);
        let next = prepare_routes(&config, Some(&first));
        assert!(next[0].is_none());
        assert!(Arc::ptr_eq(
            &first[0].as_ref().unwrap().handle,
            &next[1].as_ref().unwrap().handle
        ));
    }

    #[test]
    fn the_last_holder_of_a_route_retires_it_and_asks_for_a_sweep() {
        let config = compile(&base());
        let routes = prepare_routes(&config, None);
        let state = Arc::clone(&routes[0].as_ref().unwrap().handle.state);
        assert!(!state.is_retired());
        let carried = prepare_routes(&config, Some(&routes));
        drop(routes);
        assert!(!state.is_retired(), "the next generation still holds it");
        drop(carried);
        assert!(state.is_retired());
        assert!(runtime().unwrap().store.sweep_pending());
    }

    #[test]
    fn a_document_without_a_store_or_policy_has_no_route_state() {
        let mut doc = base();
        doc["spec"]["policies"] = json!([]);
        doc["spec"]["routes"][0]["policy_ids"] = json!([]);
        let config = compile(&doc);
        let routes = prepare_routes(&config, None);
        assert!(routes.iter().all(Option::is_none));
    }
}
````

Change `crates/gateway-runtime/src/snapshot.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/snapshot.rs
+++ b/crates/gateway-runtime/src/snapshot.rs
@@ -12,6 +12,7 @@
 };
 use gateway_policy::{PolicySet, StateReset};
 
+use crate::cache::route::{self as cache_route, RouteCache};
 use crate::health::{EndpointState, HealthReset, HealthTicket, ProbeTarget, UpstreamHealth};
 use crate::lifecycle::Drain;
 use crate::plugin_step::PluginSet;
@@ -47,6 +48,9 @@
     /// Upstream health of every backend with `health` (E3); endpoint states
     /// are shared with other generations by key.
     health: UpstreamHealth,
+    /// The response cache state of every route, in route order (E4); `None`
+    /// for a route that binds no `response_cache` policy.
+    cache: Vec<Option<RouteCache>>,
     /// Set by the generation tracker when this generation must drain.
     drain: Arc<Drain>,
 }
@@ -82,7 +86,7 @@
     /// `TLS_UNAVAILABLE`, `TLS_INVALID` or `ENDPOINT_UNRESOLVED`.
     pub fn prepare(config: CompiledConfig, generation: u64) -> Result<Self, Problem> {
         let policies = PolicySet::new(&bound_policies(&config));
-        Self::build(config, generation, policies, None).map(|(snapshot, _)| snapshot)
+        Self::build(config, generation, policies, None, None).map(|(snapshot, _)| snapshot)
     }
 
     /// Like `prepare`, carrying over the state of unchanged policies from
@@ -97,8 +101,13 @@
     ) -> Result<(Self, Vec<StateReset>, Vec<HealthReset>), Problem> {
         let (policies, resets) =
             PolicySet::carry_over(&bound_policies(&config), Some(previous.policies()));
-        let (snapshot, health_resets) =
-            Self::build(config, generation, policies, Some(previous.health()))?;
+        let (snapshot, health_resets) = Self::build(
+            config,
+            generation,
+            policies,
+            Some(previous.health()),
+            Some(&previous.cache),
+        )?;
         Ok((snapshot, resets, health_resets))
     }
 
@@ -107,6 +116,7 @@
         generation: u64,
         policies: PolicySet,
         previous_health: Option<&UpstreamHealth>,
+        previous_cache: Option<&[Option<RouteCache>]>,
     ) -> Result<(Self, Vec<HealthReset>), Problem> {
         let cas = backend_cas(&config.backends)?;
         let pool_keys = pool_keys(&config.backends, &cas);
@@ -147,6 +157,7 @@
             .collect();
         let (health, health_resets) =
             UpstreamHealth::carry_over(&config, &addresses, &pool_keys, previous_health);
+        let cache = cache_route::prepare_routes(&config, previous_cache);
         Ok((
             Self {
                 generation,
@@ -160,6 +171,7 @@
                 python: None,
                 policies,
                 health,
+                cache,
                 drain: Arc::new(Drain::default()),
             },
             health_resets,
@@ -202,6 +214,11 @@
 
     pub fn health(&self) -> &UpstreamHealth {
         &self.health
+    }
+
+    /// The cache state of route `index`, when it binds a `response_cache` policy.
+    pub(crate) fn cache(&self, index: usize) -> Option<&RouteCache> {
+        self.cache.get(index).and_then(Option::as_ref)
     }
 
     /// The probe target of every endpoint with `active` health, its state
@@ -384,6 +401,7 @@
     }
 
     pub fn new_shared(initial: Arc<Snapshot>) -> Self {
+        cache_route::publish(initial.config(), &initial.cache);
         Self {
             current: ArcSwap::new(initial),
             publish: Mutex::new(()),
@@ -409,6 +427,7 @@
                 offered: next.generation,
             });
         }
+        cache_route::publish(next.config(), &next.cache);
         self.current.store(next);
         Ok(())
     }
PATCH
````

Run:

````bash
cargo test --locked -p gateway-runtime --lib cache::route
````

Expected: `test result: ok. 7 passed` and `binding_cors_changes_the_fingerprint ... ok` and `a_route_inserted_before_a_cached_route_leaves_its_state_alone ... ok`

Mutation check (leave the `cors` binding out of the fingerprint). In `crates/gateway-runtime/src/cache/route.rs` replace

````rust
    put(&mut out, &[u8::from(policy.route_binds_cors)]);
````

with

````rust

````

then run `cargo test --locked -p gateway-runtime --lib cache::route`. Expected: the run fails, and the failing tests include `cache::route::tests::binding_cors_changes_the_fingerprint`. Revert the edit before going on.

Run:

````bash
cargo test --locked -p gateway-runtime
````

Expected: `test result: ok.`

Commit:

````bash
git add crates/gateway-runtime/src/cache/route.rs \
  crates/gateway-runtime/src/cache/mod.rs \
  crates/gateway-runtime/src/snapshot.rs
git commit -m "feat(runtime): keep a route's cache state across generations while its fingerprint is unchanged"
````

### Task 13: The Pingora hooks and the request path

**Files:** `crates/gateway-runtime/src/cache/hooks.rs` (new), `crates/gateway-runtime/src/cache/mod.rs`, `crates/gateway-runtime/src/proxy.rs`.

**Interfaces.** Consumes: everything of Tasks 6 to 12 and Pingora's `Session::cache` (`HttpCache`: `enable`, `set_max_file_size_bytes`, `disable`, `cache_miss`, `phase`, `response_became_uncacheable`, `cache_key`, `lock_duration`, `cache_meta`). Produces, in `hooks.rs` (`pub(crate)`):

- `struct CacheCtx` (kept in `RequestCtx.cache`: `bypass`, `enabled`, and private fields for the keyed values, the fill account and the reason a response was not stored), `enum CacheResult { Hit, Miss, Expired, Revalidated, Bypass }` with `as_str`.
- `decide(route, policy, request, stream, effective_target, rewritten_host) -> Result<Keyed, Bypass>`.
- `enable(session, route, cache, stream, effective_target, ..., cctx)`: GET enables the cache with the store, the lock, the predictor and `wait_timeout = 3 x fill_timeout`; HEAD enables it with no lock and no predictor (P15).
- `cache_key(cache, cctx) -> Result<CacheKey>`: builds the key and puts `FillFacts` into `key.extensions`.
- `on_miss(session, cctx)`: a HEAD miss disables the cache. `hit_filter(cctx, is_fresh) -> Option<ForcedFreshness>`: a stale HEAD is a forced miss. `note_upstream_head`, `response_filter` (admission, `response_became_uncacheable` with a `NoCacheReason::Custom` name, revalidation of a 304 through `admission::refresh`: when it returns nothing the entry is dropped, not refreshed), `body_chunk` (charges each upstream chunk to the fill account; an oversize or over-budget fill is disabled so waiters are released together, P1), `observation(session, cctx) -> Option<CacheObservation>`.

In `proxy.rs`: `RequestCtx.cache: CacheCtx`; new `ProxyHttp` hooks `request_cache_filter`, `cache_key_callback`, `cache_miss`, `cache_hit_filter`, `response_cache_filter`, `upstream_response_body_filter` and `should_serve_stale` (false: no stale serving in E4a); `upstream_request_filter` omits `x-forwarded-for` when the cache is enabled for the request and removes `origin` on routes that bind `cors` (P11); `upstream_response_filter` calls `note_upstream_head` first; `logging` fills `Observation.cache`.

Two small functions of the hooks have unit tests (`header_lines` keeps two different non-UTF-8 values apart, and `revalidated` asks `admission::refresh` whether a 304 may refresh the entry). The rest needs a live `Session` and is covered by the end-to-end tests of Task 18, which run the real binary: a 304 that cannot refresh, `Origin` removal, the operator's lists, and the redaction of every bypass and not-stored reason are among them.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -5,6 +5,7 @@
 
 pub(crate) mod admission;
 pub(crate) mod eligibility;
+pub(crate) mod hooks;
 pub(crate) mod key;
 pub(crate) mod route;
 pub(crate) mod store;
PATCH
````

Create `crates/gateway-runtime/src/cache/hooks.rs`:

````rust
//! The Pingora cache hooks of the gateway (design sections 4.1, 4.2 and 7),
//! as functions of explicit inputs so the request context stays private to
//! `proxy.rs`.

use gateway_telemetry::CacheObservation;
use std::sync::Arc;
use std::time::SystemTime;

use bytes::Bytes;
use gateway_config::{CompiledCache, CompiledRoute};
use pingora::Result;
use pingora::cache::{
    CacheKey, CacheMeta, CacheOptionOverrides, CachePhase, ForcedFreshness, NoCacheReason,
    RespCacheable,
};
use pingora::http::{Method, RequestHeader, ResponseHeader};
use pingora::proxy::Session;

use super::admission;
use super::eligibility::{self, Keyed, Request};
use super::key::{self, KeyParts};
use super::route::{self, RouteCache};
use super::store::{FillAccount, FillFacts};
use super::{Bypass, NotStored};

/// How many fill timeouts a waiter may wait in total: one per attempt, and
/// Pingora's retry limit allows three attempts.
const WAIT_FILL_TIMEOUTS: u32 = 3;

/// The facts of a 304 the upstream sent to a revalidation, copied before
/// Pingora merges it into the stored head (P12).
#[derive(Debug, Clone)]
pub(crate) struct Raw304 {
    head: ResponseHeader,
}

/// What the cache knows about one request, kept in the request context.
#[derive(Default)]
pub(crate) struct CacheCtx {
    /// Why the request does not use the cache, when it does not.
    pub(crate) bypass: Option<Bypass>,
    /// `enable` was called: the upstream request is shaped for sharing.
    pub(crate) enabled: bool,
    keyed: Option<Keyed>,
    head_request: bool,
    account: Option<Arc<FillAccount>>,
    storing: bool,
    not_stored: Option<NotStored>,
    raw_304: Option<Raw304>,
}

/// The closed `cache` and `cache_reason` fields of the access log.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum CacheResult {
    Hit,
    Miss,
    Expired,
    Revalidated,
    Bypass,
}

impl CacheResult {
    pub(crate) fn as_str(self) -> &'static str {
        match self {
            CacheResult::Hit => "hit",
            CacheResult::Miss => "miss",
            CacheResult::Expired => "expired",
            CacheResult::Revalidated => "revalidated",
            CacheResult::Bypass => "bypass",
        }
    }
}

/// The request's header lines as text, with the bytes of a value that is not
/// UTF-8 kept apart (`eligibility::header_text`).
fn header_lines(request: &RequestHeader) -> Vec<(String, String)> {
    request
        .headers
        .iter()
        .map(|(name, value)| {
            (
                name.as_str().to_string(),
                eligibility::header_text(value.as_bytes()),
            )
        })
        .collect()
}

fn target_of(request: &RequestHeader, effective: Option<&str>) -> String {
    match effective {
        Some(target) => target.to_string(),
        None => request
            .uri
            .path_and_query()
            .map_or_else(|| "/".to_string(), |p| p.as_str().to_string()),
    }
}

/// The eligibility decision for a request, shared by the request path and
/// `gatewayd explain`. `effective_target` and `rewritten_host` come from the
/// route's rewrite when it has one.
pub(crate) fn decide(
    route: &CompiledRoute,
    policy: &CompiledCache,
    request: &RequestHeader,
    stream: bool,
    effective_target: Option<&str>,
    rewritten_host: Option<&str>,
) -> Result<Keyed, Bypass> {
    let headers = header_lines(request);
    let target = target_of(request, effective_target);
    eligibility::decide(
        policy,
        &Request {
            method: request.method.as_str(),
            stream,
            headers: &headers,
            modifier: route
                .filters
                .as_ref()
                .and_then(|f| f.request_headers.as_ref()),
            rewritten_host,
            authority: request.uri.authority().map(|a| a.as_str()),
            target: &target,
        },
    )
}

/// `request_cache_filter`: decides, and enables the cache for an eligible
/// request. Not eligible: nothing changes, and the request costs the cache
/// nothing.
pub(crate) fn enable(
    session: &mut Session,
    route: &CompiledRoute,
    cache: &RouteCache,
    stream: bool,
    effective_target: Option<&str>,
    rewritten_host: Option<&str>,
    cctx: &mut CacheCtx,
) {
    let Some(runtime) = route::runtime() else {
        return;
    };
    let policy = &cache.policy;
    let keyed = match decide(
        route,
        policy,
        session.req_header(),
        stream,
        effective_target,
        rewritten_host,
    ) {
        Ok(keyed) => keyed,
        Err(reason) => {
            cctx.bypass = Some(reason);
            return;
        }
    };
    cctx.keyed = Some(keyed);
    cctx.enabled = true;
    cctx.head_request = session.req_header().method == Method::HEAD;
    if cctx.head_request {
        // No lock and no predictor: a HEAD must not take a lock that GET
        // waiters wait on, and a HEAD miss goes upstream as a HEAD (V4).
        session.cache.enable(runtime.store, None, None, None, None);
    } else {
        let (lock, fill_timeout) = runtime.lock();
        let mut overrides = CacheOptionOverrides::default();
        overrides.wait_timeout = Some(fill_timeout * WAIT_FILL_TIMEOUTS);
        session.cache.enable(
            runtime.store,
            None,
            Some(runtime.predictor),
            Some(lock),
            Some(overrides),
        );
        // Without this Pingora's size logic and the predictor's marking do not run (P10).
        session
            .cache
            .set_max_file_size_bytes(usize::try_from(policy.max_body_bytes).unwrap_or(usize::MAX));
    }
}

/// `cache_key_callback`.
pub(crate) fn cache_key(cache: &RouteCache, cctx: &mut CacheCtx) -> Result<CacheKey> {
    let Some(runtime) = route::runtime() else {
        return pingora::Error::e_explain(pingora::ErrorType::InternalError, "no cache runtime");
    };
    let Some(keyed) = cctx.keyed.as_ref() else {
        return pingora::Error::e_explain(pingora::ErrorType::InternalError, "no key facts");
    };
    let state = &cache.handle.state;
    let route_epoch = state.epoch();
    let store_epoch = runtime.store.store_epoch();
    let bytes = key::frame(&KeyParts {
        fingerprint: state.fingerprint,
        route_epoch,
        store_epoch,
        host: &keyed.host,
        target: &keyed.target,
        accept_encoding: keyed.accept_encoding,
        vary: &keyed.vary,
        partition: &[0],
    });
    let account = FillAccount::new(runtime.store, cache.policy.max_body_bytes);
    cctx.account = Some(Arc::clone(&account));
    let mut cache_key = CacheKey::new(bytes, "");
    cache_key.extensions.insert(FillFacts {
        route: Arc::clone(state),
        route_epoch,
        store_epoch,
        account,
    });
    Ok(cache_key)
}

/// `cache_miss`: a HEAD never fills the cache.
pub(crate) fn on_miss(session: &mut Session, cctx: &CacheCtx) {
    if cctx.head_request {
        session.cache.disable(NoCacheReason::Custom("head_miss"));
    } else {
        session.cache.cache_miss();
    }
}

/// `cache_hit_filter`: a HEAD on an expired entry is a miss, so it is
/// forwarded as a HEAD instead of revalidating with a GET.
pub(crate) fn hit_filter(cctx: &CacheCtx, is_fresh: bool) -> Option<ForcedFreshness> {
    (!is_fresh && cctx.head_request).then_some(ForcedFreshness::ForceMiss)
}

/// Called from `upstream_response_filter` for every upstream head: a 304 is
/// copied before Pingora merges it into the stored head.
pub(crate) fn note_upstream_head(head: &ResponseHeader, cctx: &mut CacheCtx) {
    if cctx.enabled && head.status.as_u16() == 304 {
        cctx.raw_304 = Some(Raw304 { head: head.clone() });
    }
}

/// `response_cache_filter`.
pub(crate) fn response_filter(
    session: &Session,
    resp: &ResponseHeader,
    cache: &RouteCache,
    cctx: &mut CacheCtx,
    now: SystemTime,
) -> Result<RespCacheable> {
    let policy = &cache.policy;
    if let Some(raw) = cctx.raw_304.take() {
        return Ok(revalidated(session, resp, cache, &raw, cctx, now));
    }
    match admission::admit(policy, resp, now) {
        Ok(admitted) => {
            if let Some(account) = &cctx.account {
                let length = resp
                    .headers
                    .get("content-length")
                    .and_then(|v| v.to_str().ok())
                    .and_then(|v| v.trim().parse::<u64>().ok());
                account.expect_length(length);
            }
            cctx.storing = true;
            Ok(RespCacheable::Cacheable(meta_for(
                policy, resp, admitted, now,
            )))
        }
        Err(reason) => {
            cctx.not_stored = Some(reason);
            Ok(RespCacheable::Uncacheable(NoCacheReason::Custom(
                reason.as_str(),
            )))
        }
    }
}

fn meta_for(
    policy: &CompiledCache,
    resp: &ResponseHeader,
    admitted: admission::Admitted,
    now: SystemTime,
) -> CacheMeta {
    let head = admission::stored_head(resp, policy.route_binds_cors);
    let mut meta = CacheMeta::new(now + admitted.fresh_for, now, 0, 0, head);
    meta.set_epoch_override(now - admitted.initial_age);
    meta
}

/// A 304 to a revalidation (design section 7.4). `resp` is the stored head
/// with the few headers Pingora merges; the decision is made from the raw 304.
fn revalidated(
    session: &Session,
    resp: &ResponseHeader,
    cache: &RouteCache,
    raw: &Raw304,
    cctx: &mut CacheCtx,
    now: SystemTime,
) -> RespCacheable {
    let policy = &cache.policy;
    let refuse = |cctx: &mut CacheCtx| {
        cctx.not_stored = Some(NotStored::Uncacheable304);
        // Pingora serves the stored body once and leaves the old entry; the
        // next request must be a plain miss, not another revalidation.
        if let Some(runtime) = route::runtime() {
            use pingora::cache::key::CacheHashKey;
            runtime
                .store
                .remove(&session.cache.cache_key().combined_bin());
        }
        RespCacheable::Uncacheable(NoCacheReason::Custom(NotStored::Uncacheable304.as_str()))
    };
    match admission::refresh(policy, resp, &raw.head, now) {
        Some(admitted) => RespCacheable::Cacheable(meta_for(policy, resp, admitted, now)),
        None => refuse(cctx),
    }
}

/// `upstream_response_body_filter`: charges the body to the fill before the
/// storage sees it. An oversized or over-budget fill is abandoned with a
/// reason that releases the waiters together (V3), and the client keeps
/// receiving the response untouched.
pub(crate) fn body_chunk(session: &mut Session, body: &Option<Bytes>, cctx: &mut CacheCtx) {
    if !cctx.storing || !session.cache.enabled() {
        return;
    }
    if !matches!(
        session.cache.phase(),
        CachePhase::Miss | CachePhase::Expired
    ) {
        return;
    }
    let Some(account) = cctx.account.as_ref() else {
        return;
    };
    let Some(chunk) = body else {
        return;
    };
    if let Err(reason) = account.charge(chunk.len()) {
        cctx.not_stored = Some(reason);
        cctx.storing = false;
        let no_cache = match reason {
            NotStored::TooLargeStreamed => NoCacheReason::ResponseTooLarge,
            other => NoCacheReason::Custom(other.as_str()),
        };
        session.cache.response_became_uncacheable(no_cache);
        session.cache.disable(no_cache);
    }
}

/// The reason Pingora gave for not caching, as a closed name.
fn disabled_reason(reason: NoCacheReason) -> Option<&'static str> {
    match reason {
        NoCacheReason::NeverEnabled => None,
        NoCacheReason::CacheLockGiveUp => Some("lock_give_up"),
        NoCacheReason::CacheLockTimeout => Some("lock_timeout"),
        NoCacheReason::CacheLockRetryLimit => Some("lock_retry_limit"),
        NoCacheReason::ResponseTooLarge | NoCacheReason::PredictedResponseTooLarge => {
            Some("too_large")
        }
        NoCacheReason::StorageError => Some("storage_error"),
        NoCacheReason::Custom(name) => Some(match name {
            "head_miss" => "head",
            other => NotStored::ALL
                .iter()
                .map(|r| r.as_str())
                .find(|known| *known == other)
                .unwrap_or("storage_error"),
        }),
        _ => Some("storage_error"),
    }
}

/// The `cache` result and `cache_reason` of the access log; `None` when the
/// route does not cache at all.
pub(crate) fn observation(session: &Session, cctx: &CacheCtx) -> Option<CacheObservation> {
    let (result, reason) = outcome(session, cctx)?;
    let hit = matches!(result, CacheResult::Hit);
    let wait = session.cache.lock_duration().filter(|d| !d.is_zero());
    let age_seconds = hit.then(|| session.cache.cache_meta().age().as_secs());
    Some(CacheObservation {
        result: result.as_str(),
        reason,
        age_seconds,
        wait,
    })
}

fn outcome(session: &Session, cctx: &CacheCtx) -> Option<(CacheResult, Option<&'static str>)> {
    if let Some(reason) = cctx.bypass {
        return Some((CacheResult::Bypass, Some(reason.as_str())));
    }
    if !cctx.enabled {
        return None;
    }
    let reason = cctx.not_stored.map(NotStored::as_str);
    Some(match session.cache.phase() {
        CachePhase::Hit => (CacheResult::Hit, None),
        CachePhase::Miss => (CacheResult::Miss, reason),
        CachePhase::Expired => (CacheResult::Expired, reason),
        CachePhase::Revalidated => (CacheResult::Revalidated, None),
        CachePhase::RevalidatedNoCache(_) => (CacheResult::Revalidated, reason),
        CachePhase::Bypass => (
            CacheResult::Bypass,
            Some(Bypass::PredictedUncacheable.as_str()),
        ),
        CachePhase::Disabled(why) => (CacheResult::Miss, reason.or_else(|| disabled_reason(why))),
        CachePhase::Stale | CachePhase::StaleUpdating => (CacheResult::Expired, reason),
        CachePhase::Uninit | CachePhase::CacheKey => (CacheResult::Bypass, None),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request_with(value: &[u8]) -> RequestHeader {
        let mut request = RequestHeader::build("GET", b"/", None).unwrap();
        request.insert_header("host", "h").unwrap();
        request.insert_header("x-v", value).unwrap();
        request
    }

    fn value_of(request: &RequestHeader) -> String {
        header_lines(request)
            .into_iter()
            .find(|(name, _)| name == "x-v")
            .unwrap()
            .1
    }

    #[test]
    fn different_byte_values_of_a_header_stay_different() {
        let (a, b) = (
            value_of(&request_with(b"caf\xe9")),
            value_of(&request_with(b"caf\xe8")),
        );
        assert_ne!(a, b, "a lossy reading would make these equal");
        assert_eq!(value_of(&request_with(b"plain")), "plain");
        assert_eq!(value_of(&request_with("caf\u{e9}".as_bytes())), "caf\u{e9}");
    }
}
````

Change `crates/gateway-runtime/src/proxy.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/proxy.rs
+++ b/crates/gateway-runtime/src/proxy.rs
@@ -23,6 +23,7 @@
 use serde_json::json;
 
 use crate::access_log::AccessLog;
+use crate::cache::hooks::{self as cache_hooks, CacheCtx};
 use crate::client_ip::{self, Resolved};
 use crate::cors::{self, CorsState};
 use crate::deadline::{DEADLINE_EXCEEDED, Deadline};
@@ -135,6 +136,8 @@
     /// included): set by `connected_to_upstream`, reset by `upstream_peer`.
     /// Only after that can a client's unfinished body be what failed it.
     upstream_connected: bool,
+    /// What the response cache decided for this request (E4).
+    cache: CacheCtx,
     _stream_guard: Option<StreamGuard>,
     _permit: Option<InFlightPermit>,
 }
@@ -178,6 +181,7 @@
             retry_peer: None,
             stale_try: false,
             upstream_connected: false,
+            cache: CacheCtx::default(),
             _stream_guard: None,
             _permit: None,
         }
@@ -486,11 +490,22 @@
         upstream_request: &mut RequestHeader,
         ctx: &mut RequestCtx,
     ) -> Result<()> {
+        // A request the cache is enabled for carries no per-caller address:
+        // the upstream answer is shared (design section 6.1, D20).
         let forwarded_for = match &ctx.client {
+            _ if ctx.cache.enabled => None,
             Some(resolved) => resolved.forwarded_for(),
             None => peer_ip(session).map(|ip| ip.to_string()),
         };
         sanitize_forwarding_headers(upstream_request, forwarded_for.as_deref())?;
+        if ctx.cache.enabled
+            && ctx
+                .route_index
+                .is_some_and(|i| ctx.snapshot.config().routes[i].cors.is_some())
+        {
+            // The gateway owns CORS on this route; the upstream never sees the origin.
+            upstream_request.remove_header("origin");
+        }
         shape_upstream_request(
             &ctx.snapshot,
             ctx.route_index,
@@ -501,12 +516,104 @@
         )
     }
 
+    fn request_cache_filter(&self, session: &mut Session, ctx: &mut RequestCtx) -> Result<()> {
+        let Some(index) = ctx.route_index else {
+            return Ok(());
+        };
+        let snapshot = Arc::clone(&ctx.snapshot);
+        let Some(cache) = snapshot.cache(index) else {
+            return Ok(());
+        };
+        let target = ctx.rewrite.as_ref().map(|r| r.effective.target());
+        let host = ctx.rewrite.as_ref().and_then(|r| r.effective.host.clone());
+        cache_hooks::enable(
+            session,
+            &snapshot.config().routes[index],
+            cache,
+            ctx.stream,
+            target.as_deref(),
+            host.as_deref(),
+            &mut ctx.cache,
+        );
+        Ok(())
+    }
+
+    fn cache_key_callback(
+        &self,
+        _session: &Session,
+        ctx: &mut RequestCtx,
+    ) -> Result<pingora::cache::CacheKey> {
+        let snapshot = Arc::clone(&ctx.snapshot);
+        match ctx.route_index.and_then(|i| snapshot.cache(i)) {
+            Some(cache) => cache_hooks::cache_key(cache, &mut ctx.cache),
+            None => Error::e_explain(ErrorType::InternalError, "cache key without a cached route"),
+        }
+    }
+
+    fn cache_miss(&self, session: &mut Session, ctx: &mut RequestCtx) {
+        cache_hooks::on_miss(session, &ctx.cache);
+    }
+
+    async fn cache_hit_filter(
+        &self,
+        _session: &mut Session,
+        _meta: &pingora::cache::CacheMeta,
+        _hit: &mut pingora::cache::storage::HitHandler,
+        is_fresh: bool,
+        ctx: &mut RequestCtx,
+    ) -> Result<Option<pingora::cache::ForcedFreshness>> {
+        Ok(cache_hooks::hit_filter(&ctx.cache, is_fresh))
+    }
+
+    fn response_cache_filter(
+        &self,
+        session: &Session,
+        resp: &ResponseHeader,
+        ctx: &mut RequestCtx,
+    ) -> Result<pingora::cache::RespCacheable> {
+        let snapshot = Arc::clone(&ctx.snapshot);
+        match ctx.route_index.and_then(|i| snapshot.cache(i)) {
+            Some(cache) => cache_hooks::response_filter(
+                session,
+                resp,
+                cache,
+                &mut ctx.cache,
+                SystemTime::now(),
+            ),
+            None => Ok(pingora::cache::RespCacheable::Uncacheable(
+                pingora::cache::NoCacheReason::NeverEnabled,
+            )),
+        }
+    }
+
+    fn upstream_response_body_filter(
+        &self,
+        session: &mut Session,
+        body: &mut Option<Bytes>,
+        _end_of_stream: bool,
+        ctx: &mut RequestCtx,
+    ) -> Result<Option<Duration>> {
+        cache_hooks::body_chunk(session, body, &mut ctx.cache);
+        Ok(None)
+    }
+
+    /// Stale content is never served (design D3).
+    fn should_serve_stale(
+        &self,
+        _session: &mut Session,
+        _ctx: &mut RequestCtx,
+        _error: Option<&Error>,
+    ) -> bool {
+        false
+    }
+
     async fn upstream_response_filter(
         &self,
         _session: &mut Session,
         upstream_response: &mut ResponseHeader,
         ctx: &mut RequestCtx,
     ) -> Result<()> {
+        cache_hooks::note_upstream_head(upstream_response, &mut ctx.cache);
         ctx.upstream_status = Some(upstream_response.status.as_u16());
         ctx.upstream_time = ctx.upstream_started.map(|t| t.elapsed());
         // The outcome is fixed at the final head (spec §5): a slow client or
@@ -701,7 +808,7 @@
                         .and_then(|r| r.effective.host.as_deref()),
                 }
             }),
-            cache: None,
+            cache: cache_hooks::observation(session, &ctx.cache),
         };
         self.telemetry.observe(&obs);
         if let Some(line) = access_line(events::level().into(), &obs) {
PATCH
````

Run:

````bash
cargo test --locked -p gateway-runtime
````

Expected: `test result: ok.`

Mutation check (read a request header lossily, so two different non-UTF-8 values share a key). In `crates/gateway-runtime/src/cache/hooks.rs` replace

````rust
                eligibility::header_text(value.as_bytes()),
````

with

````rust
                String::from_utf8_lossy(value.as_bytes()).into_owned(),
````

then run `cargo test --locked -p gateway-runtime --lib cache::hooks`. Expected: the run fails, and the failing tests include `cache::hooks::tests::different_byte_values_of_a_header_stay_different`. Revert the edit before going on.

Commit:

````bash
git add crates/gateway-runtime/src/cache/hooks.rs \
  crates/gateway-runtime/src/cache/mod.rs \
  crates/gateway-runtime/src/proxy.rs
git commit -m "feat(runtime): connect the response cache to the Pingora cache phases"
````

### Task 14: Status, flush, explain and metrics from the runtime; the janitor; refusing partitions

**Files:** `crates/gateway-runtime/src/cache/admin.rs` (new), `crates/gateway-runtime/src/cache/mod.rs`, `crates/gateway-runtime/src/lib.rs`, `crates/gateway-runtime/src/generation.rs`, `crates/gateway-runtime/src/capability.rs`, `crates/gateway-runtime/tests/runtime.rs`.

**Interfaces.** Produces (exported from the crate root):

- `cache_maintenance()`: one janitor tick: `sweep_begin` when a sweep is pending, `sweep_step` until it returns 0, then `shrink_step` while a limit is exceeded. `spawn_janitor` calls it on every tick, inside `guarded`.
- `cache_status(&Snapshot) -> Option<CacheStatus>` with `CacheStatus::to_json()` (shape in P10; no key material); `None` when no route of the snapshot uses the cache.
- `flush_cache(&Snapshot, Option<&str>) -> FlushOutcome { UnknownRoute, NoCache, Flushed { entries, bytes } }`.
- `explain_cache(route, method, headers, effective_target, effective_host) -> Option<CacheExplain>`: the same `eligibility::decide` as the request path.
- `register_cache_metrics(&Metrics, &Arc<SnapshotStore>)`: the gauges `cache_entries`, `cache_bytes`, `cache_limit_bytes`, `cache_limit_entries`, `cache_fill_bytes`, `cache_fills_in_flight`, the labelled gauge `cache_route_bytes{route}`, the counter `cache_evictions_total{reason}` and `cache_verifier_mismatch_total`. They read at scrape time, so a reload is followed without registering again.
- `unavailable_capabilities` now returns `CAPABILITY_UNAVAILABLE` at `/spec/policies/{i}/partition` for a partition other than `none` ("this build cannot partition the cache by identity"); `startup_warnings` adds the three `NOT_ENFORCED` warnings of spec section 5.3 that can be decided here: a store no route uses, a cached route that cannot match `GET` or `HEAD`, and credentials with `partition: none`.

Change `crates/gateway-runtime/src/cache/mod.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/cache/mod.rs
+++ b/crates/gateway-runtime/src/cache/mod.rs
@@ -3,6 +3,7 @@
 //! functions (`eligibility`, `admission`, `key`) so `gatewayd explain` and the
 //! tests use the code the request path runs; `store` is the one stateful part.
 
+pub(crate) mod admin;
 pub(crate) mod admission;
 pub(crate) mod eligibility;
 pub(crate) mod hooks;
PATCH
````

Create `crates/gateway-runtime/src/cache/admin.rs`:

````rust
//! What the janitor, the status endpoint, the flush endpoint and the metrics
//! need from the cache (design sections 7.9, 10 and 12).

use std::sync::atomic::Ordering;

use gateway_telemetry::Metrics;
use serde_json::{Value, json};

use super::route::runtime;
use crate::snapshot::{Snapshot, SnapshotStore};
use std::sync::Arc;

/// One janitor tick: sweeps what became unreachable, then evicts while a
/// lowered limit is still exceeded. Each pass is bounded, so the tick ends
/// quickly even for a large store.
pub fn cache_maintenance() {
    let Some(runtime) = runtime() else { return };
    let store = runtime.store;
    if store.sweep_pending() {
        store.sweep_begin();
    }
    while store.sweep_step() > 0 {}
    while store.over_limits() && store.shrink_step() > 0 {}
}

/// The `cache` object of `/v1/status`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CacheStatus {
    pub entries: u64,
    pub bytes: u64,
    pub max_total_bytes: u64,
    pub max_entries: u64,
    pub fill_bytes: u64,
    pub fills_in_flight: u64,
    pub routes: Vec<RouteStatus>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RouteStatus {
    pub route_id: String,
    pub policy_id: String,
    pub entries: u64,
    pub bytes: u64,
}

impl CacheStatus {
    pub fn to_json(&self) -> Value {
        json!({
            "entries": self.entries,
            "bytes": self.bytes,
            "max_total_bytes": self.max_total_bytes,
            "max_entries": self.max_entries,
            "fill_bytes": self.fill_bytes,
            "fills_in_flight": self.fills_in_flight,
            "routes": self.routes.iter().map(|r| json!({
                "route_id": r.route_id,
                "policy_id": r.policy_id,
                "entries": r.entries,
                "bytes": r.bytes,
            })).collect::<Vec<_>>(),
        })
    }
}

/// `None` when no route of `snapshot` caches.
pub fn cache_status(snapshot: &Snapshot) -> Option<CacheStatus> {
    let runtime = runtime()?;
    let routes: Vec<RouteStatus> = snapshot
        .config()
        .routes
        .iter()
        .enumerate()
        .filter_map(|(index, route)| {
            let cache = snapshot.cache(index)?;
            Some(RouteStatus {
                route_id: route.id.clone(),
                policy_id: cache.policy.policy_id.clone(),
                entries: cache.handle.state.entries(),
                bytes: cache.handle.state.bytes(),
            })
        })
        .collect();
    if routes.is_empty() {
        return None;
    }
    let limits = runtime.store.limits();
    Some(CacheStatus {
        entries: runtime.store.entries(),
        bytes: runtime.store.bytes(),
        max_total_bytes: limits.max_total_bytes,
        max_entries: limits.max_entries,
        fill_bytes: runtime.store.fill_bytes(),
        fills_in_flight: runtime.store.fills_in_flight(),
        routes,
    })
}

/// What a flush did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FlushOutcome {
    /// `route_id` names no route that caches in the active generation.
    UnknownRoute,
    /// Nothing caches, so there was nothing to flush.
    NoCache,
    Flushed {
        entries: u64,
        bytes: u64,
    },
}

/// Makes every entry of `route_id`, or of the whole store, unreachable at once.
pub fn flush_cache(snapshot: &Snapshot, route_id: Option<&str>) -> FlushOutcome {
    let Some(runtime) = runtime() else {
        return match route_id {
            Some(_) => FlushOutcome::UnknownRoute,
            None => FlushOutcome::NoCache,
        };
    };
    let flushed = match route_id {
        None => runtime.store.flush_all(),
        Some(id) => {
            let found = snapshot
                .config()
                .routes
                .iter()
                .position(|r| r.id == id)
                .and_then(|index| snapshot.cache(index));
            match found {
                Some(cache) => runtime.store.flush_route(&cache.handle.state),
                None => return FlushOutcome::UnknownRoute,
            }
        }
    };
    FlushOutcome::Flushed {
        entries: flushed.entries,
        bytes: flushed.bytes,
    }
}

/// Registers the cache gauges and counters. Values are read at scrape time,
/// so a reload that publishes a new snapshot is followed without registering
/// again, and a gateway that never caches exposes zeros.
pub fn register_cache_metrics(metrics: &Metrics, store: &Arc<SnapshotStore>) {
    fn read(f: impl Fn(&super::store::ResponseCacheStore) -> u64) -> f64 {
        runtime().map_or(0.0, |r| f(r.store) as f64)
    }
    metrics.register_gauge("cache_entries", "Entries in the response cache.", || {
        read(|s| s.entries())
    });
    metrics.register_gauge(
        "cache_bytes",
        "Bytes the response cache holds, counted with the per-entry overhead.",
        || read(|s| s.bytes()),
    );
    metrics.register_gauge(
        "cache_limit_bytes",
        "The configured limit of cache_bytes.",
        || read(|s| s.limits().max_total_bytes),
    );
    metrics.register_gauge(
        "cache_limit_entries",
        "The configured limit of cache_entries.",
        || read(|s| s.limits().max_entries),
    );
    metrics.register_gauge(
        "cache_fill_bytes",
        "Bytes held by fills in progress.",
        || read(|s| s.fill_bytes()),
    );
    metrics.register_gauge("cache_fills_in_flight", "Fills in progress.", || {
        read(|s| s.fills_in_flight())
    });
    let routes = Arc::clone(store);
    metrics.register_labelled_gauge(
        "cache_route_bytes",
        "Bytes the cache holds for each route that caches, in the active generation.",
        "route",
        move || {
            cache_status(&routes.load())
                .map(|s| {
                    s.routes
                        .into_iter()
                        .map(|r| (r.route_id, r.bytes as f64))
                        .collect()
                })
                .unwrap_or_default()
        },
    );
    metrics.register_labelled_counter(
        "cache_evictions_total",
        "Entries removed from the cache, by reason.",
        "reason",
        || {
            let Some(runtime) = runtime() else {
                return Vec::new();
            };
            let c = &runtime.store.counters;
            vec![
                (
                    "capacity".to_string(),
                    c.evicted_capacity.load(Ordering::Relaxed) as f64,
                ),
                (
                    "route_share".to_string(),
                    c.evicted_share.load(Ordering::Relaxed) as f64,
                ),
                (
                    "sweep".to_string(),
                    c.evicted_swept.load(Ordering::Relaxed) as f64,
                ),
            ]
        },
    );
    metrics.register_counter(
        "cache_verifier_mismatch_total",
        "Lookups that found an entry whose key frame differed (a hash collision).",
        || read(|s| s.counters.verifier_mismatch.load(Ordering::Relaxed)),
    );
}

/// What `gatewayd explain` says about the cache for one request.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CacheExplain {
    pub policy_id: String,
    /// `None` when the cache would look the request up.
    pub bypass: Option<&'static str>,
    pub default_ttl_seconds: Option<u64>,
    pub max_ttl_seconds: u64,
    pub max_body_bytes: u64,
    pub vary: Vec<String>,
    pub revision: u64,
}

impl CacheExplain {
    pub fn to_json(&self) -> Value {
        json!({
            "policy_id": self.policy_id,
            "lookup": self.bypass.is_none(),
            "bypass_reason": self.bypass,
            "default_ttl_seconds": self.default_ttl_seconds,
            "max_ttl_seconds": self.max_ttl_seconds,
            "max_body_bytes": self.max_body_bytes,
            "vary": self.vary,
            "revision": self.revision,
        })
    }
}

/// The eligibility decision of the request path, for headers as the client
/// sent them. `effective_target` and `effective_host` come from the route's
/// rewrite when it has one. `None` when the route binds no cache policy.
pub fn explain_cache(
    route: &gateway_config::CompiledRoute,
    method: &str,
    headers: &[(String, String)],
    effective_target: &str,
    effective_host: Option<&str>,
) -> Option<CacheExplain> {
    let policy = route.cache.as_ref()?;
    let lowered: Vec<(String, String)> = headers
        .iter()
        .map(|(n, v)| (n.to_ascii_lowercase(), v.clone()))
        .collect();
    let decision = super::eligibility::decide(
        policy,
        &super::eligibility::Request {
            method,
            stream: false,
            headers: &lowered,
            modifier: route
                .filters
                .as_ref()
                .and_then(|f| f.request_headers.as_ref()),
            rewritten_host: effective_host,
            authority: None,
            target: effective_target,
        },
    );
    Some(CacheExplain {
        policy_id: policy.policy_id.clone(),
        bypass: decision.err().map(|b| b.as_str()),
        default_ttl_seconds: policy.default_ttl_seconds,
        max_ttl_seconds: policy.max_ttl_seconds,
        max_body_bytes: policy.max_body_bytes,
        vary: policy.vary.clone(),
        revision: policy.revision,
    })
}
````

Change `crates/gateway-runtime/src/lib.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/lib.rs
+++ b/crates/gateway-runtime/src/lib.rs
@@ -30,6 +30,10 @@
 mod weighted;
 
 pub use access_log::{ACCESS_LOG_THREAD, AccessLog};
+pub use cache::admin::{
+    CacheExplain, CacheStatus, FlushOutcome, RouteStatus, cache_maintenance, cache_status,
+    explain_cache, flush_cache, register_cache_metrics,
+};
 pub use capability::{
     CAPABILITY_UNAVAILABLE, METRICS_EXPOSED, NOT_ENFORCED, PLUGIN_PAYLOAD_RISK,
     PLUGIN_SERVER_CAPACITY, admin_warnings, startup_warnings, telemetry_warnings,
PATCH
````

Change `crates/gateway-runtime/src/generation.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/generation.rs
+++ b/crates/gateway-runtime/src/generation.rs
@@ -264,6 +264,7 @@
                         telemetry.generations_dropped(&routes, &backends)
                     });
                 }
+                guarded("cache_maintenance", crate::cache::admin::cache_maintenance);
                 guarded("retained_generations", || {
                     telemetry.retained_generations(tracker.retained().len() as u64)
                 });
PATCH
````

Change `crates/gateway-runtime/src/capability.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/src/capability.rs
+++ b/crates/gateway-runtime/src/capability.rs
@@ -4,10 +4,11 @@
 //! not run, so `serve` refuses configurations that bind unavailable
 //! capabilities, and warns about configured values it does not apply yet.
 //! JWT and rate-limit policies, Lua plugins and Python plugins are enforced
-//! by this build; nothing is unavailable at present, and the refusal seam is
-//! kept for the next capability that a document can ask for before it runs.
-
-use gateway_config::{CompiledConfig, ListenerProtocol, Problem};
+//! by this build. The response cache is enforced for public responses only:
+//! a `partition` other than `none` needs the identity work of E2 and is
+//! refused until then.
+
+use gateway_config::{CachePartition, CompiledConfig, ListenerProtocol, Method, Problem};
 
 pub const CAPABILITY_UNAVAILABLE: &str = "CAPABILITY_UNAVAILABLE";
 pub const NOT_ENFORCED: &str = "NOT_ENFORCED";
@@ -17,13 +18,27 @@
 pub const PLUGIN_PAYLOAD_RISK: &str = "PLUGIN_PAYLOAD_RISK";
 
 /// Settings the document asks for that this build cannot enforce, so that
-/// serving would silently skip them. Empty since C4b: Python plugins are
-/// called by the runtime (`python_set.rs`), and a plugin server that cannot
-/// be reached or does not match fails the prepare with `PLUGIN_UNAVAILABLE`
-/// or `PLUGIN_INVALID` instead. Kept because the seam is shared by `serve`,
-/// reload and the managed first snapshot, like `admin_warnings`.
-pub fn unavailable_capabilities(_config: &CompiledConfig) -> Vec<Problem> {
-    Vec::new()
+/// serving would silently skip them. Python plugins are called by the runtime
+/// (`python_set.rs`), and a plugin server that cannot be reached or does not
+/// match fails the prepare with `PLUGIN_UNAVAILABLE` or `PLUGIN_INVALID`
+/// instead. What remains is a response cache partitioned by identity, which
+/// waits for E2. The seam is shared by `serve`, reload and the managed first
+/// snapshot, like `admin_warnings`.
+pub fn unavailable_capabilities(config: &CompiledConfig) -> Vec<Problem> {
+    let mut problems = Vec::new();
+    for (i, policy) in config.native.spec.policies.iter().enumerate() {
+        let gateway_config::Policy::ResponseCache(cache) = policy else {
+            continue;
+        };
+        if cache.partition.is_some_and(|p| p != CachePartition::None) {
+            problems.push(Problem::new(
+                CAPABILITY_UNAVAILABLE,
+                format!("/spec/policies/{i}/partition"),
+                "this build cannot partition the cache by identity",
+            ));
+        }
+    }
+    problems
 }
 
 pub(crate) fn is_bound(config: &CompiledConfig, plugin_id: &str) -> bool {
@@ -111,6 +126,52 @@
         }
     }
     warnings.extend(plugin_server_warnings(config));
+    warnings.extend(response_cache_warnings(config));
+    warnings
+}
+
+/// The response cache: a store nothing uses, a policy no request can reach, and
+/// credentials that make every request bypass it.
+fn response_cache_warnings(config: &CompiledConfig) -> Vec<Problem> {
+    let spec = &config.native.spec;
+    let mut warnings = Vec::new();
+    if spec.response_cache_store.is_some() && !config.routes.iter().any(|r| r.cache.is_some()) {
+        warnings.push(Problem::new(
+            NOT_ENFORCED,
+            "/spec/response_cache_store",
+            "the store stays empty because no route binds response_cache",
+        ));
+    }
+    for (index, route) in config.routes.iter().enumerate() {
+        let Some(cache) = &route.cache else { continue };
+        let reads = route.matches.iter().any(|m| {
+            m.methods.is_empty()
+                || m.methods
+                    .iter()
+                    .any(|method| matches!(method, Method::GET | Method::HEAD))
+        });
+        if !reads {
+            warnings.push(Problem::new(
+                NOT_ENFORCED,
+                format!("/spec/routes/{index}"),
+                "response_cache never applies: the route does not match GET or HEAD",
+            ));
+        }
+        let authenticated = spec.policies.iter().any(|p| {
+            matches!(p, gateway_config::Policy::Jwt(_))
+                && route.policy_ids.iter().any(|id| id == p.id())
+        });
+        if authenticated
+            && cache.partition == CachePartition::None
+            && let Some(position) = spec.policies.iter().position(|p| p.id() == cache.policy_id)
+        {
+            warnings.push(Problem::new(
+                NOT_ENFORCED,
+                format!("/spec/policies/{position}/partition"),
+                "requests that carry credentials bypass the cache while partition is none",
+            ));
+        }
+    }
     warnings
 }
 
PATCH
````

Change `crates/gateway-runtime/tests/runtime.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/crates/gateway-runtime/tests/runtime.rs
+++ b/crates/gateway-runtime/tests/runtime.rs
@@ -391,3 +391,54 @@
 fn pointers_of<'a>(problems: &[&'a gateway_config::Problem]) -> Vec<&'a str> {
     problems.iter().map(|p| p.pointer.as_str()).collect()
 }
+
+#[test]
+fn the_response_cache_example_is_servable_and_warns_about_nothing() {
+    let config = compile(&example("gateway-cache.json"));
+    assert!(unavailable_capabilities(&config).is_empty());
+    assert!(
+        startup_warnings(&config)
+            .iter()
+            .all(|p| !p.pointer.contains("response_cache") && !p.pointer.contains("/partition")),
+        "{:?}",
+        startup_warnings(&config)
+    );
+}
+
+#[test]
+fn a_partition_is_refused_and_unreachable_cache_settings_warn() {
+    // Partitions by identity wait for E2.
+    let mut doc = example("gateway-jwt.json");
+    doc["spec"]["response_cache_store"] = json!({});
+    doc["spec"]["policies"]
+        .as_array_mut()
+        .unwrap()
+        .push(json!({"id": "cache", "kind": "response_cache", "partition": "tenant"}));
+    doc["spec"]["routes"][0]["policy_ids"] = json!(["jwt-orders", "ip-limit", "cache"]);
+    let problems = unavailable_capabilities(&compile(&doc));
+    assert_eq!(
+        problems
+            .iter()
+            .map(|p| (p.code, p.pointer.as_str()))
+            .collect::<Vec<_>>(),
+        [("CAPABILITY_UNAVAILABLE", "/spec/policies/2/partition")]
+    );
+
+    // Credentials make every request bypass the cache while the partition is none.
+    doc["spec"]["policies"][2]["partition"] = json!("none");
+    let warned = startup_warnings(&compile(&doc));
+    assert!(pointers(&warned).contains(&"/spec/policies/2/partition"));
+
+    // A store no route uses.
+    let mut doc = example("gateway-cache.json");
+    doc["spec"]["policies"] = json!([]);
+    doc["spec"]["routes"][0]["policy_ids"] = json!([]);
+    let warned = startup_warnings(&compile(&doc));
+    assert!(pointers(&warned).contains(&"/spec/response_cache_store"));
+
+    // A cached route that cannot match a read.
+    let mut doc = example("gateway-cache.json");
+    doc["spec"]["routes"][0]["matches"][0]["methods"] = json!(["POST"]);
+    let warned = startup_warnings(&compile(&doc));
+    assert!(pointers(&warned).contains(&"/spec/routes/0"));
+}
PATCH
````

Run:

````bash
cargo test --locked -p gateway-runtime
````

Expected: `test result: ok.` and `a_partition_is_refused_and_unreachable_cache_settings_warn ... ok`

Run:

````bash
cargo clippy --locked --workspace --all-targets -- -D warnings
````

Expected: `Finished`

Run:

````bash
cargo fmt --all -- --check
````

Expected: the command succeeds.

Commit:

````bash
git add crates/gateway-runtime/src/cache/admin.rs \
  crates/gateway-runtime/src/cache/mod.rs \
  crates/gateway-runtime/src/lib.rs \
  crates/gateway-runtime/src/generation.rs \
  crates/gateway-runtime/src/capability.rs \
  crates/gateway-runtime/tests/runtime.rs
git commit -m "feat(runtime): add the cache status, flush, explain and metrics functions, the janitor sweep and the partition refusal"
````

### Task 15: gatewayd: the admin flush, status, explain, capability and metrics

**Files:** `apps/gatewayd/src/admin.rs`, `apps/gatewayd/src/explain.rs`, `apps/gatewayd/src/serve.rs`, `apps/gatewayd/tests/managed_cli.rs`, `python/local-console/tests/test_apply_real_gateway.py`.

**Interfaces.** Consumes: the runtime functions of Task 14. Produces:

- `POST /v1/cache/flush` on the admin socket: body empty, `{}` or `{"route_id": "..."}`, at most `MAX_FLUSH_BODY_BYTES = 256` (413 above), anything else 400, an unknown route 404 with no state change, reply `{"flushed_entries", "flushed_bytes", "route_id"}`, one `cache_flushed` lifecycle event (scope and counts, no key). It works on a managed node, because it changes no configuration; `POST /v1/reload` stays refused there. The admin parser now accepts a body only for this path (`parse_head` returns the head length and the declared body length); every other path still refuses a body with `body_not_allowed`, and `Transfer-Encoding` is refused everywhere.
- `GET /v1/status` gains `cache` (P10).
- `gatewayd explain` gains a `cache` block (JSON) and a line (text): whether the request would be looked up, and the reason when not, using `explain_cache`. The `--host` value stands in for the `Host` header.
- `CAPABILITIES` has 20 names; the last is `response_cache`. `register_cache_metrics` is called next to the other registrations.

Change `apps/gatewayd/src/admin.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/gatewayd/src/admin.rs
+++ b/apps/gatewayd/src/admin.rs
@@ -1,5 +1,5 @@
 //! The admin Unix socket (spec §3.1): `GET /health/live`, `GET /health/ready`,
-//! `GET /v1/status`, `POST /v1/reload`. In managed mode (C2) it serves from
+//! `GET /v1/status`, `POST /v1/reload`, `POST /v1/cache/flush`. In managed mode (C2) it serves from
 //! startup, before any snapshot, and reload is refused with `MANAGED_MODE`.
 //! A minimal HTTP/1.1 server on its own threads (not a Pingora service: Pingora's UDS bind deletes whatever file
 //! the path names). Access control is the socket file's permissions: mode
@@ -17,7 +17,9 @@
 use gateway_config::Problem;
 use gateway_distribution::ManagedStatus;
 use gateway_runtime::python_plugin::client::ServerStatus;
-use gateway_runtime::{ReloadOutcome, Reloader, Trigger};
+use gateway_runtime::{
+    FlushOutcome, ReloadOutcome, Reloader, Trigger, cache_status, emit_lifecycle, flush_cache,
+};
 use serde_json::{Value, json};
 
 pub const ADMIN_UNAVAILABLE: &str = "ADMIN_UNAVAILABLE";
@@ -26,6 +28,8 @@
 const POINTER: &str = "/spec/admin/socket_path";
 /// Largest request head the admin server reads.
 pub const MAX_HEAD_BYTES: usize = 8 * 1024;
+/// Largest body `POST /v1/cache/flush` accepts.
+pub const MAX_FLUSH_BODY_BYTES: usize = 256;
 /// Read and write timeout per connection; the whole request head must arrive
 /// within it.
 pub const IO_TIMEOUT: Duration = Duration::from_secs(5);
@@ -242,10 +246,12 @@
 struct Request {
     method: String,
     path: String,
+    body: Vec<u8>,
 }
 
 enum Head {
-    Complete(Request),
+    /// The request, the length of the head and the declared body length.
+    Complete(Request, usize, usize),
     Partial,
     Reject(u16, &'static str),
 }
@@ -254,18 +260,37 @@
     let mut headers = [httparse::EMPTY_HEADER; 32];
     let mut request = httparse::Request::new(&mut headers);
     match request.parse(bytes) {
-        Ok(httparse::Status::Complete(_)) => {
+        Ok(httparse::Status::Complete(head_len)) => {
+            let path = request.path.unwrap_or("");
+            let mut declared = 0usize;
             for header in request.headers.iter() {
-                let body = header.name.eq_ignore_ascii_case("transfer-encoding")
-                    || (header.name.eq_ignore_ascii_case("content-length") && header.value != b"0");
-                if body {
+                if header.name.eq_ignore_ascii_case("transfer-encoding") {
                     return Head::Reject(400, "body_not_allowed");
                 }
+                if header.name.eq_ignore_ascii_case("content-length") && header.value != b"0" {
+                    // Only the flush endpoint takes a body, and a small one.
+                    if path != "/v1/cache/flush" {
+                        return Head::Reject(400, "body_not_allowed");
+                    }
+                    let parsed = std::str::from_utf8(header.value)
+                        .ok()
+                        .and_then(|v| v.trim().parse::<usize>().ok());
+                    match parsed {
+                        Some(n) if n <= MAX_FLUSH_BODY_BYTES => declared = n,
+                        Some(_) => return Head::Reject(413, "body_too_large"),
+                        None => return Head::Reject(400, "bad_request"),
+                    }
+                }
             }
-            Head::Complete(Request {
-                method: request.method.unwrap_or("").to_string(),
-                path: request.path.unwrap_or("").to_string(),
-            })
+            Head::Complete(
+                Request {
+                    method: request.method.unwrap_or("").to_string(),
+                    path: path.to_string(),
+                    body: Vec::new(),
+                },
+                head_len,
+                declared,
+            )
         }
         Ok(httparse::Status::Partial) => Head::Partial,
         Err(_) => Head::Reject(400, "bad_request"),
@@ -297,7 +322,26 @@
         }
         length += read;
         match parse_head(&buffer[..length]) {
-            Head::Complete(request) => return Some(Ok(request)),
+            Head::Complete(mut request, head_len, declared) => {
+                // The body, if any, may have arrived with the head; read the
+                // rest within the same overall time.
+                let mut body = buffer[head_len..length].to_vec();
+                while body.len() < declared {
+                    let remaining = IO_TIMEOUT.checked_sub(started.elapsed())?;
+                    stream
+                        .set_read_timeout(Some(remaining.max(Duration::from_millis(1))))
+                        .ok()?;
+                    let mut chunk = [0u8; MAX_FLUSH_BODY_BYTES];
+                    let read = stream.read(&mut chunk).ok()?;
+                    if read == 0 {
+                        return None;
+                    }
+                    body.extend_from_slice(&chunk[..read]);
+                }
+                body.truncate(declared);
+                request.body = body;
+                return Some(Ok(request));
+            }
             Head::Partial => continue,
             Head::Reject(status, code) => {
                 return Some(Err(problem(
@@ -352,7 +396,7 @@
 fn allowed(path: &str) -> Option<&'static str> {
     match path {
         "/health/live" | "/health/ready" | "/v1/status" => Some("GET"),
-        "/v1/reload" => Some("POST"),
+        "/v1/reload" | "/v1/cache/flush" => Some("POST"),
         _ => None,
     }
 }
@@ -371,6 +415,7 @@
                 Response::json(status, body)
             }
             "/v1/status" => Response::json(200, status(state)),
+            "/v1/cache/flush" => cache_flush(request, state),
             _ => reload(state),
         },
     }
@@ -433,6 +478,7 @@
         "capabilities": state.capabilities,
         "upstream_health": [],
         "python_plugins": [],
+        "cache": null,
         "managed": state.managed.as_ref().map(|m| m.to_json()),
     });
     if let Some(reloader) = state.reloader.get() {
@@ -484,6 +530,8 @@
         body["last_reload"] = json!(last);
         body["upstream_health"] = json!(upstream_health);
         body["python_plugins"] = json!(python_plugins);
+        body["cache"] = cache_status(&reloader.tracker().active_snapshot())
+            .map_or(Value::Null, |s| s.to_json());
     }
     body
 }
@@ -506,6 +554,65 @@
             })
         })
         .collect()
+}
+
+/// `POST /v1/cache/flush` with `{}` or `{"route_id": "..."}`. It changes no
+/// configuration, so it is allowed on a managed node.
+fn cache_flush(request: &Request, state: &AdminState) -> Response {
+    let Some(reloader) = state.reloader.get() else {
+        return problem(503, "not_ready", "the gateway is still starting", &[]);
+    };
+    let route_id = if request.body.is_empty() {
+        None
+    } else {
+        match serde_json::from_slice::<Value>(&request.body) {
+            Ok(Value::Object(map)) if map.keys().all(|k| k == "route_id") => {
+                match map.get("route_id") {
+                    None => None,
+                    Some(Value::String(id)) => Some(id.clone()),
+                    Some(_) => {
+                        return problem(400, "bad_request", "route_id must be a string", &[]);
+                    }
+                }
+            }
+            _ => {
+                return problem(
+                    400,
+                    "bad_request",
+                    "the body must be an object with at most a route_id",
+                    &[],
+                );
+            }
+        }
+    };
+    let snapshot = reloader.tracker().active_snapshot();
+    match flush_cache(&snapshot, route_id.as_deref()) {
+        FlushOutcome::UnknownRoute => problem(
+            404,
+            "unknown_route",
+            "no route of the active configuration uses the response cache under this id",
+            &[],
+        ),
+        FlushOutcome::NoCache => Response::json(
+            200,
+            json!({ "flushed_entries": 0, "flushed_bytes": 0, "route_id": null }),
+        ),
+        FlushOutcome::Flushed { entries, bytes } => {
+            emit_lifecycle(
+                "cache_flushed",
+                json!({
+                    "scope": if route_id.is_some() { "route" } else { "store" },
+                    "route_id": route_id,
+                    "entries": entries,
+                    "bytes": bytes,
+                }),
+            );
+            Response::json(
+                200,
+                json!({ "flushed_entries": entries, "flushed_bytes": bytes, "route_id": route_id }),
+            )
+        }
+    }
 }
 
 fn reload(state: &AdminState) -> Response {
@@ -703,7 +810,7 @@
     fn parses_heads_and_rejects_bodies_oversize_heads_and_garbage() {
         let parse = |bytes: &[u8]| parse_head(bytes);
         assert!(
-            matches!(parse(b"GET /health/live HTTP/1.1\r\n\r\n"), Head::Complete(r) if r.method == "GET" && r.path == "/health/live")
+            matches!(parse(b"GET /health/live HTTP/1.1\r\n\r\n"), Head::Complete(r, _, 0) if r.method == "GET" && r.path == "/health/live")
         );
         assert!(matches!(parse(b"GET /health/li"), Head::Partial));
         assert!(matches!(
@@ -712,7 +819,19 @@
         ));
         assert!(matches!(
             parse(b"POST /v1/reload HTTP/1.1\r\nContent-Length: 0\r\n\r\n"),
-            Head::Complete(_)
+            Head::Complete(..)
+        ));
+        assert!(matches!(
+            parse(b"POST /v1/cache/flush HTTP/1.1\r\ncontent-length: 2\r\n\r\n{}"),
+            Head::Complete(_, _, 2)
+        ));
+        assert!(matches!(
+            parse(b"POST /v1/cache/flush HTTP/1.1\r\ncontent-length: 257\r\n\r\n"),
+            Head::Reject(413, "body_too_large")
+        ));
+        assert!(matches!(
+            parse(b"POST /v1/cache/flush HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n"),
+            Head::Reject(400, "body_not_allowed")
         ));
         assert!(matches!(
             parse(b"\x00\x01 nonsense\r\n\r\n"),
PATCH
````

Change `apps/gatewayd/src/explain.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/gatewayd/src/explain.rs
+++ b/apps/gatewayd/src/explain.rs
@@ -2,6 +2,7 @@
     CompiledConfig, CompiledRoute, FailureMode, Operations, PreflightDecision, Problem,
     RequestMeta, has_dot_segment, select_preflight, select_route_match,
 };
+use gateway_runtime::explain_cache;
 use serde_json::{Value, json};
 
 use crate::cli::{ExplainArgs, Output};
@@ -45,6 +46,29 @@
     // answered by the gateway and never forwarded, so it has none.
     let rewrite = match (&preflight, selected) {
         (None, Some((route, index))) => rewrite_block(route, index, &request),
+        _ => None,
+    };
+    // The response cache's decision for the request as given; a preflight is
+    // answered by the gateway and never cached.
+    let cache = match (&preflight, selected) {
+        (None, Some((route, _))) => {
+            let (target, host) = match &rewrite {
+                Some(r) => (r.effective_target.clone(), r.effective_host.clone()),
+                None => (
+                    match request.query() {
+                        Some(query) => format!("{}?{query}", request.path()),
+                        None => request.path().to_string(),
+                    },
+                    None,
+                ),
+            };
+            // The proxy sees the Host the client sent; `--host` stands for it.
+            let mut headers = request.headers().to_vec();
+            if !headers.iter().any(|(name, _)| name == "host") {
+                headers.push(("host".to_string(), request.host().to_string()));
+            }
+            explain_cache(route, request.method(), &headers, &target, host.as_deref())
+        }
         _ => None,
     };
     let cors_preflight = preflight.as_ref().map(|p| match &p.decision {
@@ -79,6 +103,9 @@
                 }
                 if let Some(rewrite) = &rewrite {
                     body["rewrite"] = rewrite.json();
+                }
+                if let Some(cache) = &cache {
+                    body["cache"] = cache.to_json();
                 }
                 body
             }
@@ -125,6 +152,19 @@
                         println!("rewrite host: {host}");
                     }
                 }
+                if let Some(cache) = &cache {
+                    match cache.bypass {
+                        None => println!(
+                            "cache: the request would be looked up (policy `{}`)",
+                            cache.policy_id
+                        ),
+                        Some(reason) => println!(
+                            "cache: the request would not use the cache, {} (policy `{}`)",
+                            reason.replace('_', " "),
+                            cache.policy_id
+                        ),
+                    }
+                }
                 for plugin in &route.plugin_ids {
                     if let Some(line) = plugin_line(&config, plugin) {
                         println!("{line}");
PATCH
````

Change `apps/gatewayd/src/serve.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/gatewayd/src/serve.rs
+++ b/apps/gatewayd/src/serve.rs
@@ -32,7 +32,7 @@
 
 /// Capabilities `/v1/status` lists as enforced (and a managed node sends in
 /// `Hello`).
-pub(crate) const CAPABILITIES: [&str; 19] = [
+pub(crate) const CAPABILITIES: [&str; 20] = [
     "routing",
     "https_listeners",
     "upstream_tls",
@@ -52,6 +52,7 @@
     "route_filters",
     "managed_staleness",
     "python_plugins",
+    "response_cache",
 ];
 
 /// Access log queue length; entries beyond it are dropped and counted.
@@ -594,6 +595,7 @@
     );
     register_lua_queue_depth(&metrics, &store);
     register_python_server_metrics(&metrics, &store);
+    gateway_runtime::register_cache_metrics(&metrics, &store);
     let hooks = ServerHooks {
         telemetry,
         metrics: Some(metrics),
@@ -1120,13 +1122,13 @@
     }
 
     #[test]
-    fn the_capability_list_is_unique_and_ends_with_python_plugins() {
+    fn the_capability_list_is_unique_and_ends_with_response_cache() {
         let mut names = CAPABILITIES.to_vec();
-        assert_eq!(names.len(), 19);
-        assert_eq!(names.last(), Some(&"python_plugins"));
+        assert_eq!(names.len(), 20);
+        assert_eq!(names.last(), Some(&"response_cache"));
         names.sort_unstable();
         names.dedup();
-        assert_eq!(names.len(), 19, "a capability is listed twice");
+        assert_eq!(names.len(), 20, "a capability is listed twice");
     }
 
     #[test]
PATCH
````

Change `apps/gatewayd/tests/managed_cli.rs` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/gatewayd/tests/managed_cli.rs
+++ b/apps/gatewayd/tests/managed_cli.rs
@@ -361,7 +361,7 @@
     assert_eq!(status["managed"]["state"], "waiting_for_snapshot");
     assert_eq!(status["managed"]["node_id"], "edge-1");
     assert_eq!(status["managed"]["identity"]["serial"], "7");
-    assert_eq!(status["capabilities"].as_array().unwrap().len(), 19);
+    assert_eq!(status["capabilities"].as_array().unwrap().len(), 20);
     assert!(
         status["capabilities"]
             .as_array()
PATCH
````

Change `python/local-console/tests/test_apply_real_gateway.py` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/python/local-console/tests/test_apply_real_gateway.py
+++ b/python/local-console/tests/test_apply_real_gateway.py
@@ -236,6 +236,7 @@
     assert set(status) == {
         "version", "generation", "config_sha256", "activated_at_ms", "ready", "shutting_down", "listeners",
         "retained_generations", "last_reload", "capabilities", "upstream_health", "managed", "python_plugins",
+        "cache",
     }  # fmt: skip
     assert status["python_plugins"] == []  # no plugin servers configured
     assert status["managed"] is None  # standalone: no control plane (C2)
PATCH
````

Run:

````bash
cargo test --locked -p gatewayd
````

Expected: `test result: ok.` and `the_capability_list_is_unique_and_ends_with_response_cache ... ok` and `parses_heads_and_rejects_bodies_oversize_heads_and_garbage ... ok`

Run:

````bash
cargo run --locked -q -p gatewayd -- explain --config examples/standalone/gateway-cache.json --host api.localhost --method GET --path /api/items --header 'Authorization: x'
````

Expected: `cache: the request would not use the cache, authorization`

Run:

````bash
cargo run --locked -q -p gatewayd -- explain --config examples/standalone/gateway-cache.json --host api.localhost --method GET --path /api/items
````

Expected: `cache: the request would be looked up`

Commit:

````bash
git add apps/gatewayd/src/admin.rs \
  apps/gatewayd/src/explain.rs \
  apps/gatewayd/src/serve.rs \
  apps/gatewayd/tests/managed_cli.rs \
  python/local-console/tests/test_apply_real_gateway.py
git commit -m "feat(gatewayd): add cache flush on the admin socket, the cache status and explain block, and the response_cache capability"
````

### Task 16: The control plane asks for the capability

**Files:** `python/control-plane/src/gateway_control/distributor/capabilities.py`, `python/control-plane/tests/fake_node.py`, `python/control-plane/tests/test_outbox_consumer.py`.

**Interfaces.** Produces: `NAMES` ends with `"response_cache"`; `required_capabilities(document, *, max_stale_seconds=None)` appends `response_cache` (after `python_plugins`) when `/spec/response_cache_store` is an object or any policy has `kind: response_cache`. Any other shape requires nothing and never raises, as for the other names. A node that does not list the name is shown incompatible instead of being sent a document it would refuse at parse time. The existing test `test_required_capabilities_follow_the_document` asserts that a document using every feature requires exactly `NAMES`; its `full` document gets `"response_cache_store": {}` in the same patch, or the whole file fails once `NAMES` has a new name.

Change `python/control-plane/src/gateway_control/distributor/capabilities.py` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/python/control-plane/src/gateway_control/distributor/capabilities.py
+++ b/python/control-plane/src/gateway_control/distributor/capabilities.py
@@ -12,10 +12,11 @@
 # Every name this module can require. Each is one gatewayd lists (checked end to end, the whole list in
 # tests/integration/test_distribution.py), `managed_staleness` (the node-side staleness limit, C3b) included.
 # A node that does not list it is shown incompatible for a revision that carries a limit. `python_plugins`
-# is listed by gatewayd since C4b.
+# is listed by gatewayd since C4b, `response_cache` since E4a.
 NAMES = (
     *ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health",
     "client_ip", "ip_access", "cors", "route_filters", "managed_staleness", "python_plugins",
+    "response_cache",
 )
 
 
@@ -62,4 +63,8 @@
     # re-appends its name at the end of NAMES, so this stays last.
     if any(plugin.get("kind") == "python" for plugin in plugins) or isinstance(spec.get("plugin_servers"), list):
         required.append("python_plugins")
+    # E4: `response_cache_store` and the `response_cache` policy kind are fields an older node rejects at
+    # parse time, so either one requires the name. Re-appended last: it follows `python_plugins` in NAMES.
+    if isinstance(spec.get("response_cache_store"), dict) or "response_cache" in kinds:
+        required.append("response_cache")
     return required
PATCH
````

Change `python/control-plane/tests/fake_node.py` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/python/control-plane/tests/fake_node.py
+++ b/python/control-plane/tests/fake_node.py
@@ -22,6 +22,7 @@
     "routing", "https_listeners", "upstream_tls", "streams", "jwt", "local_rate_limit",
     "lua_plugins", "reload", "metrics", "log_level", "total_deadline", "upstream_health", "managed",
     "client_ip", "ip_access", "cors", "route_filters", "managed_staleness", "python_plugins",
+    "response_cache",
 )
 
 
PATCH
````

Change `python/control-plane/tests/test_outbox_consumer.py` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/python/control-plane/tests/test_outbox_consumer.py
+++ b/python/control-plane/tests/test_outbox_consumer.py
@@ -56,6 +56,7 @@
             "routes": [{"id": "r", "filters": []}],
             "plugins": [{"id": "p"}, {"id": "q", "kind": "python"}],
             "plugin_servers": [{"id": "s"}],
+            "response_cache_store": {},
         }
     }
     assert capabilities.required_capabilities(full, max_stale_seconds=1800) == list(capabilities.NAMES)
@@ -127,7 +128,26 @@
         assert capabilities.required_capabilities(document) == [*base, "lua_plugins"], kind
     # A staleness limit sorts before `python_plugins`: emission order equals `NAMES` order.
     assert capabilities.required_capabilities(python, max_stale_seconds=60) == [*base, "managed_staleness", "python_plugins"]
-    assert capabilities.NAMES[-3:] == ("route_filters", "managed_staleness", "python_plugins")
+    assert capabilities.NAMES[-4:] == ("route_filters", "managed_staleness", "python_plugins", "response_cache")
+
+
+def test_the_response_cache_requires_its_own_capability() -> None:
+    """E4a: the store object or a `response_cache` policy needs `response_cache`; a node without the name
+    is shown incompatible, never sent a document it would NACK at parse time."""
+    base = ["routing", "managed"]
+    assert capabilities.required_capabilities({"spec": {"response_cache_store": {}}}) == [*base, "response_cache"]
+    assert capabilities.required_capabilities(
+        {"spec": {"policies": [{"id": "c", "kind": "response_cache"}]}}
+    ) == [*base, "response_cache"]
+    # It sorts after `python_plugins` and after the staleness limit: emission order equals `NAMES` order.
+    both = {"spec": {"plugin_servers": [], "response_cache_store": {}}}
+    assert capabilities.required_capabilities(both, max_stale_seconds=60) == [
+        *base, "managed_staleness", "python_plugins", "response_cache",
+    ]
+    # Shapes that are not a store or a policy require nothing.
+    for store in (None, [], "x", 5):
+        assert capabilities.required_capabilities({"spec": {"response_cache_store": store}}) == base, store
+    assert capabilities.required_capabilities({"spec": {"policies": [{"id": "j", "kind": "jwt"}]}}) == [*base, "jwt"]
 
 
 def test_plugin_shapes_that_are_not_plugins_require_nothing() -> None:
PATCH
````

Run the whole file, not only the new test (it needs no database; the rest of the control-plane suite needs PostgreSQL and runs in CI):

Run:

````bash
cd python/control-plane && PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_outbox_consumer.py
````

Expected: `41 passed`

Without the control-plane virtual environment, only the new test can be run, as a plain function (this does not cover the rest of the file):

Run:

````bash
python3 - <<'PY'
import importlib.util
spec = importlib.util.spec_from_file_location("caps", "python/control-plane/src/gateway_control/distributor/capabilities.py")
caps = importlib.util.module_from_spec(spec); spec.loader.exec_module(caps)
src = open("python/control-plane/tests/test_outbox_consumer.py").read()
start = src.index("def test_the_response_cache_requires_its_own_capability")
end = src.index("\ndef ", start + 10)
scope = {"capabilities": caps}
exec(src[start:end], scope)
scope["test_the_response_cache_requires_its_own_capability"]()
assert caps.NAMES[-2:] == ("python_plugins", "response_cache")
print("capability test ok")
PY
````

Expected: `capability test ok`

Commit:

````bash
git add python/control-plane/src/gateway_control/distributor/capabilities.py \
  python/control-plane/tests/fake_node.py \
  python/control-plane/tests/test_outbox_consumer.py
git commit -m "feat(control-plane): require the response_cache capability for documents that use the cache"
````

### Task 17: The console keeps the cache fields and shows the policy kind

**Files:** in `apps/web-console/src`: `schema/schemaCheck.ts`, `pages/policies/{policyKind,policyForm,PoliciesPage,PolicyEditorPage}.ts(x)`, `paths.ts`, `i18n/strings.ts`, and the tests `schema/schemaCheck.test.ts`, `draft/demo.test.ts`, `draft/exampleSeed.test.tsx`, `pages/demoData.test.tsx`, `pages/policies/responseCachePolicy.test.ts` (new); `examples/standalone/gateway-demo.json`.

**Interfaces.** Produces: `response_cache` is a policy kind of the console (label, filter, icon, facts line, an editor note); it has no create form (P8); loading, editing the id, saving and reloading keep `response_cache_store` and every field of the policy, including a key the console does not know (`toForm` returns only the id for this kind, so nested fields are not flattened, and `fromForm` starts from the original policy), while the schema check still names that key; renaming the policy rewrites the route's `policy_ids`. The demo document gains `response_cache_store` and two policies (`storefront-cache`, `media-cache`), so the console's example mode shows the kind: 29 policies.

Write the new test first; it fails because the kind is unknown.

Create `apps/web-console/src/pages/policies/responseCachePolicy.test.ts`:

````ts
import { describe, expect, it } from 'vitest';
import type { GatewayConfig, Policy } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { draftReducer, initialDraftState } from '../../draft/reducer';
import { checkSchema } from '../../schema/schemaCheck';
import { fromForm, toForm } from './policyForm';
import { policyKindLabel } from './policyKind';

const cache: Policy = {
  id: 'catalog-cache',
  kind: 'response_cache',
  ttl: { default_seconds: 60, max_seconds: 300, negative_max_seconds: 30 },
  max_body_bytes: 2097152,
  max_head_bytes: 8192,
  max_bytes: 33554432,
  vary: ['accept-language'],
  ignore_request_headers: ['x-trace-flags'],
  bypass_request_headers: ['x-debug'],
  bypass_query_params: ['session'],
  revision: 7,
  partition: 'none',
};

function withCache(): GatewayConfig {
  const config = loadExampleConfig();
  config.spec.response_cache_store = { max_total_bytes: 134217728, max_entries: 20000 };
  config.spec.policies = [...config.spec.policies, cache];
  return config;
}

describe('the response cache policy in the console', () => {
  it('is a known kind with a label', () => {
    expect(policyKindLabel('response_cache')).toBe('Response cache');
  });

  it('passes the schema check with the store and every field set', () => {
    expect(checkSchema(withCache())).toEqual([]);
  });

  it('keeps every field when only the id is edited', () => {
    const form = toForm(cache);
    expect(form).toEqual({ id: 'catalog-cache' });
    expect(fromForm({ ...form, id: 'renamed' }, cache)).toEqual({ ...cache, id: 'renamed' });
    expect(fromForm(form, cache)).toEqual(cache);
  });

  it('keeps the store, the revision, max_bytes and the header lists through load, edit and save', () => {
    const state = initialDraftState(withCache());
    const original = state.draft.spec.policies.find((p) => p.id === 'catalog-cache')!;
    const edited = fromForm({ ...toForm(original), id: 'catalog-cache' }, original);
    const next = draftReducer(state, { type: 'upsertPolicy', previousId: 'catalog-cache', policy: edited });
    const saved = JSON.parse(JSON.stringify(next.draft)) as GatewayConfig;
    expect(saved.spec.response_cache_store).toEqual({ max_total_bytes: 134217728, max_entries: 20000 });
    expect(saved.spec.policies.find((p) => p.id === 'catalog-cache')).toEqual(cache);
  });

  it('keeps a key the console does not know through load, edit and save, and the schema check names it', () => {
    const odd = { ...cache, future_field: { keep: true }, ttl: { ...cache.ttl, future_ttl: 1 } } as Policy;
    const config = withCache();
    config.spec.policies = [...config.spec.policies.filter((p) => p.id !== 'catalog-cache'), odd];
    const state = initialDraftState(config);
    const original = state.draft.spec.policies.find((p) => p.id === 'catalog-cache')!;
    const next = draftReducer(state, {
      type: 'upsertPolicy',
      previousId: 'catalog-cache',
      policy: fromForm({ ...toForm(original), id: 'renamed' }, original),
    });
    const saved = JSON.parse(JSON.stringify(next.draft)) as GatewayConfig;
    expect(saved.spec.policies.find((p) => p.id === 'renamed')).toEqual({ ...odd, id: 'renamed' });
    const pointers = checkSchema(saved).map((issue) => issue.pointer);
    const index = saved.spec.policies.findIndex((p) => p.id === 'renamed');
    expect(pointers).toContain(`/spec/policies/${index}/ttl/future_ttl`);
    expect(pointers.some((p) => p.startsWith(`/spec/policies/${index}`) && p.endsWith('future_field'))).toBe(true);
  });

  it('propagates a rename to the routes that bind the policy', () => {
    const config = withCache();
    config.spec.routes[0]!.policy_ids = ['catalog-cache'];
    const state = initialDraftState(config);
    const next = draftReducer(state, { type: 'upsertPolicy', previousId: 'catalog-cache', policy: { ...cache, id: 'renamed' } });
    expect(next.draft.spec.routes[0]!.policy_ids).toEqual(['renamed']);
  });

  it('refuses an unknown field of the store and of the policy', () => {
    const config = withCache();
    (config.spec.response_cache_store as Record<string, unknown>).nope = 1;
    (config.spec.policies[config.spec.policies.length - 1] as Record<string, unknown>).extra = 1;
    const pointers = checkSchema(config).map((issue) => issue.pointer);
    expect(pointers.some((p) => p.startsWith('/spec/response_cache_store'))).toBe(true);
    expect(pointers.some((p) => p.startsWith(`/spec/policies/${config.spec.policies.length - 1}`))).toBe(true);
  });
});
````

Run:

````bash
cd apps/web-console && npx vitest run src/pages/policies/responseCachePolicy.test.ts
````

Expected: the command fails with `FAIL`.

Change `examples/standalone/gateway-demo.json` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/examples/standalone/gateway-demo.json
+++ b/examples/standalone/gateway-demo.json
@@ -1043,7 +1043,8 @@
           ]
         },
         "policy_ids": [
-          "per-ip-public"
+          "per-ip-public",
+          "storefront-cache"
         ],
         "plugin_ids": []
       },
@@ -1791,7 +1792,8 @@
           ]
         },
         "policy_ids": [
-          "per-ip-media"
+          "per-ip-media",
+          "media-cache"
         ],
         "plugin_ids": [],
         "filters": [
@@ -2527,6 +2529,31 @@
         ],
         "allow_credentials": true,
         "max_age_seconds": 300
+      },
+      {
+        "id": "storefront-cache",
+        "kind": "response_cache",
+        "ttl": {
+          "default_seconds": 30,
+          "max_seconds": 120
+        },
+        "max_body_bytes": 524288,
+        "vary": [
+          "accept-language"
+        ]
+      },
+      {
+        "id": "media-cache",
+        "kind": "response_cache",
+        "ttl": {
+          "max_seconds": 3600
+        },
+        "max_body_bytes": 4194304,
+        "max_bytes": 67108864,
+        "bypass_query_params": [
+          "token"
+        ],
+        "revision": 1
       }
     ],
     "plugins": [
@@ -2661,6 +2688,10 @@
           "open_ms": 20000
         }
       }
-    ]
+    ],
+    "response_cache_store": {
+      "max_total_bytes": 134217728,
+      "max_entries": 20000
+    }
   }
 }
PATCH
````

Run:

````bash
cd apps/web-console && npx vitest run src/draft/exampleSeed.test.tsx src/pages/demoData.test.tsx
````

Expected: the command fails with `FAIL`.

Change `apps/web-console/src/schema/schemaCheck.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/schema/schemaCheck.ts
+++ b/apps/web-console/src/schema/schemaCheck.ts
@@ -41,7 +41,7 @@
 // from that schema's root (`#/oneOf/N/...`); `#/$defs/policy/oneOf/N/...` is the form of an inlined
 // schema. Both oneOf lists therefore look alike and `oneOfKind` tells them apart by the instance path.
 const ONE_OF_BRANCH = /^#(?:\/\$defs\/(?:policy|routeFilter|plugin))?\/oneOf\/(\d+)\//;
-export const POLICY_KINDS = ['local_rate_limit', 'jwt', 'ip_access', 'cors'] as const;
+export const POLICY_KINDS = ['local_rate_limit', 'jwt', 'ip_access', 'cors', 'response_cache'] as const;
 export const FILTER_TYPES = [
   'url_rewrite',
   'request_header_modifier',
PATCH
````

Change `apps/web-console/src/pages/policies/policyKind.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/pages/policies/policyKind.ts
+++ b/apps/web-console/src/pages/policies/policyKind.ts
@@ -4,7 +4,7 @@
 export type PolicyKind = Policy['kind'];
 
 /** Every policy kind, in the order of the schema's `$defs/policy/oneOf` branches. */
-export const POLICY_KINDS: readonly PolicyKind[] = ['local_rate_limit', 'jwt', 'ip_access', 'cors'];
+export const POLICY_KINDS: readonly PolicyKind[] = ['local_rate_limit', 'jwt', 'ip_access', 'cors', 'response_cache'];
 
 export function isPolicyKind(value: unknown): value is PolicyKind {
   return POLICY_KINDS.includes(value as PolicyKind);
@@ -21,5 +21,7 @@
       return strings.policies.kindIpAccess;
     case 'cors':
       return strings.policies.kindCors;
+    case 'response_cache':
+      return strings.policies.kindResponseCache;
   }
 }
PATCH
````

Change `apps/web-console/src/pages/policies/policyForm.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/pages/policies/policyForm.ts
+++ b/apps/web-console/src/pages/policies/policyForm.ts
@@ -23,6 +23,8 @@
       return { id: '', kind: 'ip_access', allow: [], deny: [] };
     case 'cors':
       return { id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] };
+    case 'response_cache':
+      return { id: '', kind: 'response_cache' };
   }
 }
 
@@ -32,6 +34,7 @@
   jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
   ip_access: [] as const satisfies (keyof IpAccessPolicy)[],
   cors: ['max_age_seconds'] as const satisfies (keyof CorsPolicy)[],
+  response_cache: [] as const,
 };
 
 /** Integer fields that may be left empty: empty text means the key is absent. */
@@ -54,6 +57,9 @@
 export type PolicyForm = Record<string, string>;
 
 export function toForm(policy: Policy): PolicyForm {
+  // The cache policy has nested and list fields the form cannot show; only the id is edited and
+  // `fromForm` keeps every other field of the original untouched.
+  if (policy.kind === 'response_cache') return { id: policy.id };
   return Object.fromEntries(
     Object.entries(policy).map(([k, v]) => [k, Array.isArray(v) ? v.join(METHOD_FIELDS.has(k) ? ',' : '\n') : String(v)]),
   );
PATCH
````

Change `apps/web-console/src/pages/policies/PoliciesPage.tsx` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/pages/policies/PoliciesPage.tsx
+++ b/apps/web-console/src/pages/policies/PoliciesPage.tsx
@@ -1,4 +1,4 @@
-import { Gauge, Globe, KeyRound, Pencil, Plus, ShieldBan, Trash2, type LucideIcon } from 'lucide-react';
+import { Database, Gauge, Globe, KeyRound, Pencil, Plus, ShieldBan, Trash2, type LucideIcon } from 'lucide-react';
 import { useState } from 'react';
 import { Link } from 'react-router';
 import type { Policy } from '../../contract/native-config';
@@ -23,6 +23,7 @@
   jwt: KeyRound,
   ip_access: ShieldBan,
   cors: Globe,
+  response_cache: Database,
 };
 
 /** At most three origins, then "+N more". */
@@ -98,6 +99,23 @@
           <div>
             <dt>{t.credentials}</dt>
             <dd>{policy.allow_credentials ? t.yes : t.no}</dd>
+          </div>
+        </>
+      );
+    case 'response_cache':
+      return (
+        <>
+          <div>
+            <dt>{t.cacheTtl}</dt>
+            <dd>{t.seconds(policy.ttl?.max_seconds ?? 300)}</dd>
+          </div>
+          <div>
+            <dt>{t.cacheBody}</dt>
+            <dd>{t.bytes(policy.max_body_bytes ?? 1048576)}</dd>
+          </div>
+          <div>
+            <dt>{t.cacheRevision}</dt>
+            <dd>{policy.revision ?? 0}</dd>
           </div>
         </>
       );
@@ -164,6 +182,7 @@
                 { value: 'jwt', label: t.filterJwt, count: count('jwt') },
                 { value: 'ip_access', label: t.filterIpAccess, count: count('ip_access') },
                 { value: 'cors', label: t.filterCors, count: count('cors') },
+                { value: 'response_cache', label: t.filterResponseCache, count: count('response_cache') },
               ]}
             />
           </div>
PATCH
````

Change `apps/web-console/src/pages/policies/PolicyEditorPage.tsx` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/pages/policies/PolicyEditorPage.tsx
+++ b/apps/web-console/src/pages/policies/PolicyEditorPage.tsx
@@ -66,6 +66,7 @@
     { name: 'allow_credentials', label: t.credentialsLabel, type: 'checkbox', help: t.credentialsHelp },
     { name: 'max_age_seconds', label: t.maxAge, type: 'number', help: t.maxAgeHelp },
   ],
+  response_cache: [],
 };
 
 function withPolicy(config: GatewayConfig, previousId: string | null, policy: Policy): GatewayConfig {
@@ -97,7 +98,8 @@
   const original = useMemo(
     () =>
       isNew
-        ? isPolicyKind(kind)
+        ? // A cache policy has no create form: it is added through the JSON view.
+          isPolicyKind(kind) && kind !== 'response_cache'
           ? blankPolicy(kind)
           : undefined
         : draft.spec.policies.find((p) => p.id === policyId),
@@ -307,6 +309,7 @@
           <legend className={f.legend}>{kindLabel}</legend>
           {original.kind === 'local_rate_limit' && <p className={f.help}>{t.perNodeNote}</p>}
           {original.kind === 'cors' && <p className={f.help}>{t.corsNote}</p>}
+          {original.kind === 'response_cache' && <p className={f.help}>{t.cacheNote}</p>}
           <FieldIssues id="policy-issues" issues={policyIssues} />
           <div className={f.row}>
             {renderField({ name: 'id', label: t.id, type: 'text' })}
PATCH
````

Change `apps/web-console/src/paths.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/paths.ts
+++ b/apps/web-console/src/paths.ts
@@ -15,7 +15,8 @@
 export const upstreamEditPath = (id: string) => `/upstreams/${segment(id)}/edit`;
 export const policyEditPath = (id: string) => `/policies/${segment(id)}/edit`;
 export const listenerEditPath = (id: string) => `/reverse-proxy/entrypoints/${segment(id)}/edit`;
-export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors') => `/policies/new/${kind}`;
+export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors' | 'response_cache') =>
+  `/policies/new/${kind}`;
 
 /**
  * `new` is part of the console's own create URLs (`/routes/new`, `/policies/new/:kind`), and the
PATCH
````

Change `apps/web-console/src/i18n/strings.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/i18n/strings.ts
+++ b/apps/web-console/src/i18n/strings.ts
@@ -331,6 +331,15 @@
     kindJwt: 'JWT (RS256)',
     kindIpAccess: 'IP access',
     kindCors: 'CORS',
+    kindResponseCache: 'Response cache',
+    filterResponseCache: 'Response cache',
+    cacheTtl: 'Longest lifetime',
+    cacheBody: 'Largest body',
+    cacheRevision: 'Revision',
+    seconds: (count: number) => `${count} s`,
+    bytes: (count: number) => `${count} bytes`,
+    cacheNote:
+      'A response cache policy is edited in the JSON view. This page keeps every other field of the policy as it is and changes only the id.',
     rate: 'Rate (requests/second)',
     burst: 'Burst (tokens)',
     key: 'Limit key',
PATCH
````

Change `apps/web-console/src/schema/schemaCheck.test.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/schema/schemaCheck.test.ts
+++ b/apps/web-console/src/schema/schemaCheck.test.ts
@@ -109,9 +109,9 @@
 });
 
 describe('checkSchema: E1a messages', () => {
-  it('filters on exactly the four policy kinds, in the order of the schema branches', () => {
-    expect(new Set(POLICY_KINDS)).toEqual(new Set(['local_rate_limit', 'jwt', 'ip_access', 'cors']));
-    expect(POLICY_KINDS).toHaveLength(4);
+  it('filters on exactly the five policy kinds, in the order of the schema branches', () => {
+    expect(new Set(POLICY_KINDS)).toEqual(new Set(['local_rate_limit', 'jwt', 'ip_access', 'cors', 'response_cache']));
+    expect(POLICY_KINDS).toHaveLength(5);
     const branches = schema.$defs.policy.oneOf.map((branch) => branch.properties.kind.const);
     expect([...POLICY_KINDS]).toEqual(branches);
   });
PATCH
````

Change `apps/web-console/src/draft/demo.test.ts` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/draft/demo.test.ts
+++ b/apps/web-console/src/draft/demo.test.ts
@@ -64,7 +64,7 @@
 
   it('shows every policy kind and every plugin kind the contract has', () => {
     const policyKinds = kindsOf('policy', 'kind');
-    expect(policyKinds).toEqual(['local_rate_limit', 'jwt', 'ip_access', 'cors']);
+    expect(policyKinds).toEqual(['local_rate_limit', 'jwt', 'ip_access', 'cors', 'response_cache']);
     const used = countBy(spec.policies, (p) => p.kind);
     for (const kind of policyKinds) expect(used.get(kind) ?? 0, kind).toBeGreaterThanOrEqual(2);
 
PATCH
````

Change `apps/web-console/src/draft/exampleSeed.test.tsx` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/draft/exampleSeed.test.tsx
+++ b/apps/web-console/src/draft/exampleSeed.test.tsx
@@ -56,7 +56,7 @@
     expect((await screen.findAllByText('No structural issues')).length).toBeGreaterThan(0);
     const main = screen.getByRole('main');
     const count = (label: string) => within(main).getByText(label).nextElementSibling?.textContent;
-    expect([count('Listeners'), count('Routes'), count('Upstreams'), count('Policies'), count('Plugins')]).toEqual(['21', '30', '26', '27', '8']);
+    expect([count('Listeners'), count('Routes'), count('Upstreams'), count('Policies'), count('Plugins')]).toEqual(['21', '30', '26', '29', '8']);
   });
 
   describe('when the seed does not answer', () => {
PATCH
````

Change `apps/web-console/src/pages/demoData.test.tsx` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/apps/web-console/src/pages/demoData.test.tsx
+++ b/apps/web-console/src/pages/demoData.test.tsx
@@ -79,16 +79,16 @@
     expect(screen.queryByRole('heading', { name: 'spare-svc' })).toBeNull();
   });
 
-  it('shows 27 policies grouped by kind, each kind with its own tab', async () => {
+  it('shows 29 policies grouped by kind, each kind with its own tab', async () => {
     const { user } = renderDemo('/policies');
-    expect(await screen.findByRole('radio', { name: /^All 27/ })).toBeChecked();
+    expect(await screen.findByRole('radio', { name: /^All 29/ })).toBeChecked();
     const titles = () => screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent);
-    expect(titles()).toHaveLength(27);
-    for (const [name, count] of [['Rate limit', 9], ['JWT', 7], ['IP access', 7], ['CORS', 4]] as const) {
+    expect(titles()).toHaveLength(29);
+    for (const [name, count] of [['Rate limit', 9], ['JWT', 7], ['IP access', 7], ['CORS', 4], ['Response cache', 2]] as const) {
       await user.click(screen.getByRole('radio', { name: new RegExp(`^${name} ${count}`) }));
       expect(titles()).toHaveLength(count);
     }
-    expect(titles()).toEqual(['shop-cors', 'api-cors', 'search-cors', 'auth-cors']);
+    expect(titles()).toEqual(['storefront-cache', 'media-cache']);
   });
 
   it('lists all 21 listeners, with TLS, client IP and HTTP/2 shown per listener', async () => {
PATCH
````

Run:

````bash
cd apps/web-console && npx tsc -p tsconfig.json --noEmit
````

Expected: the command succeeds.

Run:

````bash
cd apps/web-console && npx vitest run
````

Expected: `Test Files` and `passed`

Run:

````bash
cd apps/web-console && npx eslint src
````

Expected: the command succeeds.

Mutation check (let `fromForm` rebuild a cache policy from its id alone, which would drop every other field). In `apps/web-console/src/pages/policies/policyForm.ts` replace

````ts
  const result: Record<string, unknown> = { ...original };
````

with

````ts
  const result: Record<string, unknown> = original.kind === 'response_cache' ? { id: original.id, kind: original.kind } : { ...original };
````

then run `cd apps/web-console && npx vitest run src/pages/policies/responseCachePolicy.test.ts`. Expected: the run fails, and the failing tests include `keeps every field when only the id is edited`, `keeps a key the console does not know through load, edit and save, and the schema check names it`. Revert the edit before going on.

Run:

````bash
cargo run --locked -q -p gatewayd -- check --config examples/standalone/gateway-demo.json
````

Expected: `is valid`

Commit:

````bash
git add apps/web-console/src/pages/policies/responseCachePolicy.test.ts \
  examples/standalone/gateway-demo.json \
  apps/web-console/src/schema/schemaCheck.ts \
  apps/web-console/src/pages/policies/policyKind.ts \
  apps/web-console/src/pages/policies/policyForm.ts \
  apps/web-console/src/pages/policies/PoliciesPage.tsx \
  apps/web-console/src/pages/policies/PolicyEditorPage.tsx \
  apps/web-console/src/paths.ts \
  apps/web-console/src/i18n/strings.ts \
  apps/web-console/src/schema/schemaCheck.test.ts \
  apps/web-console/src/draft/demo.test.ts \
  apps/web-console/src/draft/exampleSeed.test.tsx \
  apps/web-console/src/pages/demoData.test.tsx
git commit -m "feat(console): keep the response cache fields through an edit and show the policy kind"
````

### Task 18: End-to-end tests against the real binary

**Files:** `tests/integration/cache_upstream.py` (new), `tests/integration/test_response_cache.py` (new).

**Interfaces.** `CacheUpstream` is a scripted upstream: `rule(path, **kwargs)` sets status, headers, body, delay, chunking, a generated body size, an `etag` (it answers 304 to a matching `If-None-Match`) or `not_modified_headers` (extra headers on that 304); `count(path=None, method=None)` counts what it received; `headers_of(index=-1)` returns the headers of a received request; every answer ends with the number of requests the path has had, so a stored answer differs from a fresh one. `test_response_cache.py` runs the real `gatewayd serve` through the existing `start_gateway` fixture and covers, by name:

| Spec test | Test(s) here |
|---|---|
| core hit, miss, HEAD, Vary, revalidation | `test_a_second_request_is_a_hit_and_the_upstream_sees_one`, `test_head_is_served_from_a_stored_get_and_never_fills_the_cache`, `test_vary_keeps_one_entry_per_value_and_the_default_policy_ignores_nothing_else`, `test_an_expired_entry_is_revalidated_and_a_304_refreshes_it`, `test_a_client_conditional_request_is_answered_304_from_a_hit_without_the_upstream` |
| cross-user and tenant leak (identity and unkeyed inputs) | `test_requests_that_carry_identity_or_unkeyed_inputs_bypass_the_cache` (seven inputs), `test_a_credential_in_the_query_bypasses_the_cache`, `test_two_different_hosts_do_not_share_an_entry` |
| poisoning through unkeyed inputs | `test_inputs_the_gateway_removes_cannot_poison_an_entry` |
| responses that must not be stored | `test_responses_that_are_not_public_are_not_stored`, `test_the_caller_address_is_not_sent_upstream_on_a_cached_route_but_is_on_a_bypassed_request` |
| redaction | `test_no_request_secret_reaches_the_log_the_metrics_or_the_status` (a fake canary in `Authorization`, `Cookie` and the query) |
| stampede, oversize, cancellation, limits | `test_concurrent_misses_share_one_upstream_request`, `test_a_chunked_body_over_the_limit_is_not_stored_and_releases_everything`, `test_a_client_that_leaves_during_a_fill_leaves_no_entry_and_no_held_bytes`, `test_entries_never_exceed_the_store_limits` |
| stale, invalidation, reload | `test_flush_of_one_route_and_of_the_store`, `test_flush_refuses_an_unknown_route_a_big_body_and_bad_json`, `test_a_reload_that_changes_the_route_makes_old_entries_unreachable_and_an_unrelated_one_keeps_them`, `test_a_fill_that_started_before_a_flush_is_not_stored`, `test_the_store_resizes_and_is_enabled_by_a_reload_without_a_restart`, `test_a_partition_other_than_none_is_refused_until_identity_support_exists` |
| HTTP/2 hit (V6) | `test_a_hit_is_served_over_http2_with_the_same_body_and_an_age` (cleartext HTTP/2 only) |
| A7: a hit still passes every policy, per request | `test_a_hit_is_still_refused_by_ip_access` (200 from a hit, then an `ip_access` deny by reload: 403 `ip_denied` with no new upstream request, and a hit again after the deny is removed), `test_a_hit_still_spends_the_rate_limit` (burst 2: miss 200, hit 200, third request 429), `test_a_hit_still_needs_a_valid_token` (a `jwt` policy bound by reload: 401 `unauthorized` although the entry exists; with a token 200 and a bypass for `authorization`), `test_a_hit_carries_the_cors_headers_of_this_request_and_the_upstream_never_sees_origin` (the `Access-Control-Allow-Origin` of each caller's own `Origin` on one stored entry, `Vary: Origin`, and the upstream never receives `Origin` on a `cors` route: P11) |
| the request lists and keys | `test_a_request_with_two_host_lines_is_never_keyed` (Pingora answers such a request with 400 before the cache sees it, so the test accepts that or a `host_mismatch` bypass), `test_different_non_utf8_values_of_a_vary_header_do_not_share_an_entry`, `test_the_operators_lists_decide_what_bypasses_and_what_is_ignored` (`bypass_request_headers`, `bypass_query_params`, `ignore_request_headers`), `test_a_listed_accept_encoding_bypasses_although_the_cache_reads_it_itself`, `test_accept_encoding_classes_are_separate_entries` (gzip, identity, `identity;q=0`), `test_an_event_stream_request_bypasses_the_cache` |
| what is stored | `test_a_reflected_allow_origin_is_not_stored_and_a_wildcard_is`, `test_a_404_is_stored_only_with_negative_caching` (also the negative lifetime cap), `test_a_304_that_cannot_refresh_removes_the_entry_and_does_not_loop` (a 304 with `Set-Cookie`, `private`, `no-store` or `no-cache`: one revalidation, the entry gone, the next request a plain miss, `uncacheable_304` counted) |
| explain and redaction of every reason | `test_explain_names_the_reason_a_request_would_not_use_the_cache` (the reason name and no value, in JSON and text), `test_no_secret_reaches_the_log_the_metrics_or_the_status_for_any_reason` (a canary in 15 request variants, one for every bypass reason, and five responses that are not stored) |

The workflows run all of `tests/integration` except a fixed list of managed files, so these tests need no workflow change.

Create `tests/integration/cache_upstream.py`:

````python
"""An upstream for the response cache tests (E4): it counts and records every
request it receives, and answers each path as a test scripted. The body of an
answer ends with the number of requests the path has had, so a test can tell a
stored answer from a fresh one."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from upstreams import free_port


@dataclass
class Rule:
    status: int = 200
    headers: list[tuple[str, str]] = field(default_factory=lambda: [("Cache-Control", "max-age=60")])
    body: bytes | None = None  # None: "<path>#<n>"
    delay: float = 0.0  # before the head
    chunked: bool = False  # send the body as chunks of `chunk_bytes`, no Content-Length
    chunk_bytes: int = 1024
    chunk_delay: float = 0.0
    total_bytes: int | None = None  # a generated body of this size instead of `body`
    etag: str | None = None  # answers 304 to a matching If-None-Match
    not_modified_headers: list[tuple[str, str]] | None = None  # the 304's headers (default: `headers`)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # silence
        pass

    def _serve(self) -> None:
        server: CacheUpstream = self.server.owner  # type: ignore[attr-defined]
        path = self.path
        with server.lock:
            n = server.counts.get(path, 0) + 1
            server.counts[path] = n
            server.requests.append((self.command, path, [(k.lower(), v) for k, v in self.headers.items()]))
            rule = server.rules.get(path.split("?")[0], server.default)
        if rule.delay:
            time.sleep(rule.delay)
        headers = list(rule.headers)
        if rule.etag:
            headers.append(("ETag", rule.etag))
            if self.headers.get("If-None-Match") == rule.etag:
                self.send_response(304)
                sent = headers if rule.not_modified_headers is None else [*rule.not_modified_headers, ("ETag", rule.etag)]
                for name, value in sent:
                    self.send_header(name, value)
                self.send_header("Date", formatdate(usegmt=True))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        body = rule.body if rule.body is not None else f"{path.split('?')[0]}#{n}".encode()
        if rule.total_bytes is not None:
            body = b"x" * rule.total_bytes
        self.send_response(rule.status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Date", formatdate(usegmt=True))
        try:
            if rule.chunked:
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                if self.command == "HEAD":
                    return
                for start in range(0, len(body), rule.chunk_bytes):
                    chunk = body[start : start + rule.chunk_bytes]
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                    if rule.chunk_delay:
                        time.sleep(rule.chunk_delay)
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the gateway gave up on this fill

    do_GET = do_HEAD = do_POST = do_PUT = _serve


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = True


class CacheUpstream:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str, list[tuple[str, str]]]] = []
        self.counts: dict[str, int] = {}
        self.rules: dict[str, Rule] = {}
        self.default = Rule()
        port = free_port()
        self.address = f"127.0.0.1:{port}"
        self.server = _Server(("127.0.0.1", port), _Handler)
        self.server.owner = self  # type: ignore[attr-defined]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def rule(self, path: str, **kwargs) -> Rule:
        rule = Rule(**kwargs)
        with self.lock:
            self.rules[path] = rule
        return rule

    def count(self, path: str | None = None, method: str | None = None) -> int:
        """Requests received, optionally for one path (query included) or method."""
        with self.lock:
            return sum(
                1 for m, p, _ in self.requests
                if (path is None or p == path) and (method is None or m == method)
            )

    def headers_of(self, index: int = -1) -> dict[str, list[str]]:
        with self.lock:
            _, _, pairs = self.requests[index]
        out: dict[str, list[str]] = {}
        for name, value in pairs:
            out.setdefault(name, []).append(value)
        return out

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
````

Create `tests/integration/test_response_cache.py`:

````python
"""The opt-in local response cache for public GET and HEAD responses (E4a).

Every test runs the real `gatewayd serve` against a scripted upstream that
counts what it receives (`cache_upstream.py`). A hit is recognised by the
upstream's request count, by the `Age` header and by the `cache` field of the
access log, never by the body alone."""

from __future__ import annotations

import copy
import json
import socket
import subprocess
import threading
import time

import h2.config
import h2.connection
import h2.events
import httpx
import pytest

from cache_upstream import CacheUpstream
from conftest import backend, gatewayd_bin, make_config
from test_cors import APP, WEB
from test_ip_access import reload_to
from test_policy import jwks, jwt_policy, signing_key, trust, wait_for  # noqa: F401  (fixtures)

HOST = {"host": "api.localhost"}
CANARY = "canary-9f3a7c1e-do-not-log"  # an obviously fake secret, never a credential


@pytest.fixture
def up():
    server = CacheUpstream()
    yield server
    server.close()


def cache_config(port: int, upstream: str, policy: dict | None = None, store: dict | None = None, **kwargs) -> dict:
    """`make_config`'s `api` route (PathPrefix /api on api.localhost) bound to a `response_cache` policy."""
    config = make_config(port, [backend("origin", upstream)], **kwargs)
    config["spec"]["policies"] = [{"id": "cache", "kind": "response_cache", **(policy or {})}]
    config["spec"]["routes"][0]["policy_ids"] = ["cache"]
    config["spec"]["response_cache_store"] = store if store is not None else {}
    return config


def get(gw, path: str, headers: dict | None = None, method: str = "GET") -> httpx.Response:
    with httpx.Client(timeout=10) as client:
        return client.request(method, f"{gw.url}{path}", headers={**HOST, **(headers or {})})


def logged(gw, path: str, count: int = 1) -> list[dict]:
    """The access-log lines of `path`, once `count` of them were written."""
    entries = gw.access_log(until=lambda lines: sum(1 for e in lines if e["path"] == path.split("?")[0]) >= count)
    return [e for e in entries if e["path"] == path.split("?")[0]]


def status_cache(gw) -> dict | None:
    code, body = gw.admin("GET", "/v1/status")
    assert code == 200
    return body["cache"]


def flush(gw, body: dict | bytes | None = None) -> tuple[int, dict]:
    payload = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    raw = (
        b"POST /v1/cache/flush HTTP/1.1\r\nhost: gatewayd\r\nconnection: close\r\n"
        + f"content-length: {len(payload)}\r\n\r\n".encode()
        + payload
    )
    return gw.admin("POST", "/v1/cache/flush", raw=raw)


def metric(gw, series: str) -> float:
    for line in gw.metrics().splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


# ---- the core: hit, miss, HEAD, Vary, freshness --------------------------------------------------


def test_a_second_request_is_a_hit_and_the_upstream_sees_one(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    first = get(gw, "/api/item")
    second = get(gw, "/api/item")
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.text == second.text == "/api/item#1"
    assert "age" not in first.headers and "age" in second.headers
    assert up.count("/api/item") == 1
    lines = logged(gw, "/api/item", 2)
    assert [e["cache"] for e in lines] == ["miss", "hit"]
    assert "cache_age_seconds" in lines[1]
    assert metric(gw, 'gatewayd_cache_requests_total{route="api",result="hit"}') == 1
    assert metric(gw, 'gatewayd_cache_requests_total{route="api",result="miss"}') == 1


def test_head_is_served_from_a_stored_get_and_never_fills_the_cache(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    # A HEAD first goes upstream as a HEAD and stores nothing a GET could use.
    assert get(gw, "/api/h", method="HEAD").status_code == 200
    assert up.count("/api/h", "HEAD") == 1
    assert get(gw, "/api/h").text == "/api/h#2"
    # Now a GET is stored: a HEAD is a hit and has no body.
    head = get(gw, "/api/h", method="HEAD")
    assert head.content == b"" and "age" in head.headers
    assert up.count("/api/h") == 2


def test_vary_keeps_one_entry_per_value_and_the_default_policy_ignores_nothing_else(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"vary": ["accept-language"]}))
    up.rule("/api/v", headers=[("Cache-Control", "max-age=60"), ("Vary", "Accept-Language")])
    en = get(gw, "/api/v", {"accept-language": "en"}).text
    de = get(gw, "/api/v", {"accept-language": "de"}).text
    assert en != de and up.count("/api/v") == 2
    assert get(gw, "/api/v", {"accept-language": "en"}).text == en
    assert get(gw, "/api/v", {"accept-language": "de"}).text == de
    assert up.count("/api/v") == 2
    # The same path without the header is a third entry, not a copy of either.
    assert get(gw, "/api/v").text not in (en, de)


def test_an_expired_entry_is_revalidated_and_a_304_refreshes_it(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/r", headers=[("Cache-Control", "max-age=1")], etag='"v1"')
    assert get(gw, "/api/r").text == "/api/r#1"
    time.sleep(1.3)
    again = get(gw, "/api/r")
    assert again.status_code == 200 and again.text == "/api/r#1"  # the stored body, after a 304
    assert up.count("/api/r") == 2
    assert dict(up.headers_of()).get("if-none-match") == ['"v1"']
    assert [e["cache"] for e in logged(gw, "/api/r", 2)] == ["miss", "revalidated"]
    # And it is fresh again.
    assert get(gw, "/api/r").text == "/api/r#1" and up.count("/api/r") == 2


# ---- what must never be shared -------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers, reason",
    [
        ({"authorization": f"Bearer {CANARY}"}, "authorization"),
        ({"cookie": f"sid={CANARY}"}, "cookie"),
        ({"x-api-key": CANARY}, "unknown_header"),
        ({"x-tenant-id": "tenant-a"}, "unknown_header"),
        ({"range": "bytes=0-1"}, "range"),
        ({"cache-control": "no-store"}, "request_no_store"),
        ({"x-http-method-override": "DELETE"}, "method_override"),
    ],
)
def test_requests_that_carry_identity_or_unkeyed_inputs_bypass_the_cache(start_gateway, up, port, headers, reason):
    gw = start_gateway(cache_config(port, up.address))
    path = "/api/leak"
    assert get(gw, path).text == "/api/leak#1"  # a public caller fills the entry
    r = get(gw, path, headers)
    assert r.text == "/api/leak#2" and "age" not in r.headers  # went upstream, not served from the entry
    assert logged(gw, path, 2)[-1]["cache"] == "bypass"
    assert logged(gw, path, 2)[-1]["cache_reason"] == reason
    # What the bypassed request carried is never stored: the next public caller still gets the public entry.
    assert get(gw, path).text == "/api/leak#1"


def test_inputs_the_gateway_removes_cannot_poison_an_entry(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    path = "/api/poison"
    spoofed = {"x-forwarded-host": "evil.example", "x-forwarded-proto": "https", "x-real-ip": "203.0.113.9",
               "forwarded": "for=203.0.113.9;host=evil.example"}
    get(gw, path, spoofed)
    sent = up.headers_of()
    assert not set(spoofed) & set(sent)  # the upstream never sees them, so they cannot shape the stored answer
    r = get(gw, path)
    assert "age" in r.headers and up.count(path) == 1


def test_a_credential_in_the_query_bypasses_the_cache(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    path = f"/api/q?access_token={CANARY}"
    get(gw, path)
    get(gw, path)
    assert up.count(path) == 2
    assert {e["cache_reason"] for e in logged(gw, "/api/q", 2)} == {"query_credential"}


def test_responses_that_are_not_public_are_not_stored(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    cases = {
        "/api/sc": [("Cache-Control", "max-age=60"), ("Set-Cookie", f"sid={CANARY}")],
        "/api/pr": [("Cache-Control", "private, max-age=60")],
        "/api/ns": [("Cache-Control", "no-store")],
        "/api/vs": [("Cache-Control", "max-age=60"), ("Vary", "*")],
        "/api/nt": [],
    }
    for path, headers in cases.items():
        up.rule(path, headers=headers)
        get(gw, path)
        get(gw, path)
        assert up.count(path) == 2, path
    up.rule("/api/err", status=500, headers=[("Cache-Control", "max-age=60")])
    get(gw, "/api/err")
    get(gw, "/api/err")
    assert up.count("/api/err") == 2
    assert (status_cache(gw) or {"entries": 0})["entries"] == 0


def test_the_caller_address_is_not_sent_upstream_on_a_cached_route_but_is_on_a_bypassed_request(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, "/api/xff")
    assert "x-forwarded-for" not in up.headers_of()
    get(gw, "/api/xff2", {"authorization": "Bearer x"})
    assert "x-forwarded-for" in up.headers_of()


def test_two_different_hosts_do_not_share_an_entry(start_gateway, up, port):
    config = cache_config(port, up.address)
    config["spec"]["routes"][0]["hostnames"] = ["api.localhost", "other.localhost"]
    gw = start_gateway(config)
    a = get(gw, "/api/hosts", {"host": "api.localhost"}).text
    b = get(gw, "/api/hosts", {"host": "other.localhost"}).text
    assert a != b and up.count("/api/hosts") == 2


# ---- nothing secret is logged, measured or reported -----------------------------------------------


def test_no_request_secret_reaches_the_log_the_metrics_or_the_status(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, f"/api/canary?access_token={CANARY}", {"authorization": f"Bearer {CANARY}", "cookie": f"sid={CANARY}"})
    get(gw, "/api/canary")
    get(gw, "/api/canary")
    logged(gw, "/api/canary", 3)
    code, status = gw.admin("GET", "/v1/status")
    assert code == 200
    everything = gw.log_path.read_text() + gw.metrics() + json.dumps(status)
    assert CANARY not in everything


# ---- coalescing, limits, cancellation -------------------------------------------------------------


def test_concurrent_misses_share_one_upstream_request(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/slow", headers=[("Cache-Control", "max-age=60")], delay=0.5)
    results: list[str] = []
    lock = threading.Lock()

    def one() -> None:
        text = get(gw, "/api/slow").text
        with lock:
            results.append(text)

    threads = [threading.Thread(target=one) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 20 and set(results) == {"/api/slow#1"}
    assert up.count("/api/slow") == 1
    assert metric(gw, "gatewayd_cache_fill_bytes") == 0


def test_a_chunked_body_over_the_limit_is_not_stored_and_releases_everything(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"max_body_bytes": 4096}))
    up.rule("/api/big", headers=[("Cache-Control", "max-age=60")], chunked=True, total_bytes=64 * 1024, chunk_bytes=1024)
    first = get(gw, "/api/big")
    assert len(first.content) == 64 * 1024  # the client still gets the whole answer
    get(gw, "/api/big")
    assert up.count("/api/big") == 2
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and metric(gw, "gatewayd_cache_fill_bytes") != 0:
        time.sleep(0.05)
    assert metric(gw, "gatewayd_cache_fill_bytes") == 0
    assert (status_cache(gw) or {"entries": 0})["entries"] == 0
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="too_large_streamed"}') >= 1


def test_a_client_that_leaves_during_a_fill_leaves_no_entry_and_no_held_bytes(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/cancel", headers=[("Cache-Control", "max-age=60")], delay=0.6)
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"GET /api/cancel HTTP/1.1\r\nhost: api.localhost\r\n\r\n")
        time.sleep(0.2)
    time.sleep(1.2)
    assert metric(gw, "gatewayd_cache_fill_bytes") == 0
    assert metric(gw, "gatewayd_cache_fills_in_flight") == 0
    again = get(gw, "/api/cancel")
    assert again.status_code == 200


def test_entries_never_exceed_the_store_limits(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, store={"max_entries": 16}))
    for i in range(60):
        get(gw, f"/api/many/{i}")
        cache = status_cache(gw)
        assert cache["entries"] <= 16 and cache["bytes"] <= cache["max_total_bytes"]
    assert status_cache(gw)["entries"] == 16
    assert metric(gw, 'gatewayd_cache_evictions_total{reason="capacity"}') >= 44


# ---- invalidation ---------------------------------------------------------------------------------


def test_flush_of_one_route_and_of_the_store(start_gateway, up, port):
    config = cache_config(port, up.address)
    second = json.loads(json.dumps(config["spec"]["routes"][0]))
    second.update(id="other", matches=[{"path": {"type": "PathPrefix", "value": "/other"}, "methods": ["GET", "HEAD"]}])
    config["spec"]["routes"].append(second)
    gw = start_gateway(config)
    get(gw, "/api/a")
    get(gw, "/other/a")
    code, body = flush(gw, {"route_id": "api"})
    assert code == 200 and body["flushed_entries"] == 1 and body["route_id"] == "api"
    assert get(gw, "/api/a").text == "/api/a#2"  # refilled
    assert "age" in get(gw, "/other/a").headers  # the other route kept its entry
    code, body = flush(gw)
    assert code == 200 and body["flushed_entries"] >= 2
    assert get(gw, "/other/a").text.endswith("#2")
    assert any(e.get("event") == "cache_flushed" for e in gw.lines())


def test_flush_refuses_an_unknown_route_a_big_body_and_bad_json(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, "/api/x")
    assert flush(gw, {"route_id": "nope"})[0] == 404
    assert flush(gw, b"x" * 300)[0] == 413
    assert flush(gw, b"not json")[0] == 400
    assert flush(gw, {"route_id": 5})[0] == 400
    assert status_cache(gw)["entries"] == 1  # nothing changed


def test_a_reload_that_changes_the_route_makes_old_entries_unreachable_and_an_unrelated_one_keeps_them(start_gateway, up, port):
    config = cache_config(port, up.address)
    gw = start_gateway(config)
    get(gw, "/api/k")
    # Unrelated: the response header modifier of another policy is not part of the fingerprint here, a new
    # unbound policy is.
    unrelated = json.loads(json.dumps(config))
    unrelated["spec"]["policies"].append({"id": "spare", "kind": "ip_access", "allow": ["127.0.0.0/8"]})
    reload_to(gw, unrelated, 2)
    assert "age" in get(gw, "/api/k").headers
    # A different `revision` is a different fingerprint.
    revised = json.loads(json.dumps(config))
    revised["spec"]["policies"][0]["revision"] = 1
    reload_to(gw, revised, 3)
    r = get(gw, "/api/k")
    assert r.text == "/api/k#2" and "age" not in r.headers
    # A rejected reload changes nothing.
    broken = json.loads(json.dumps(revised))
    broken["spec"]["policies"][0]["ttl"] = {"default_seconds": 10, "max_seconds": 5}
    gw.write_config(broken)
    assert gw.admin("POST", "/v1/reload")[0] == 422
    assert "age" in get(gw, "/api/k").headers


def test_a_fill_that_started_before_a_flush_is_not_stored(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/race", headers=[("Cache-Control", "max-age=60")], delay=0.8)
    holder: list[str] = []
    t = threading.Thread(target=lambda: holder.append(get(gw, "/api/race").text))
    t.start()
    time.sleep(0.3)
    assert flush(gw)[0] == 200
    t.join()
    assert holder == ["/api/race#1"]
    assert get(gw, "/api/race").text == "/api/race#2"  # the fill of #1 was discarded


# ---- configuration --------------------------------------------------------------------------------


def test_a_partition_other_than_none_is_refused_until_identity_support_exists(start_gateway, up, port, tmp_path):
    import subprocess

    from conftest import gatewayd_bin

    config = cache_config(port, up.address, {"partition": "tenant"})
    path = tmp_path / "partition.json"
    path.write_text(json.dumps(config))
    result = subprocess.run([str(gatewayd_bin()), "serve", "--config", str(path)], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "CAPABILITY_UNAVAILABLE" in result.stderr + result.stdout


def test_the_store_resizes_and_is_enabled_by_a_reload_without_a_restart(start_gateway, up, port):
    plain = make_config(port, [backend("origin", up.address)])
    gw = start_gateway(plain)
    assert status_cache(gw) is None
    reload_to(gw, cache_config(port, up.address, store={"max_entries": 100}), 2)
    get(gw, "/api/e")
    assert status_cache(gw)["max_entries"] == 100
    reload_to(gw, cache_config(port, up.address, store={"max_entries": 50}), 3)
    assert status_cache(gw)["max_entries"] == 50
    reload_to(gw, plain, 4)
    assert status_cache(gw) is None


def h2c_get(port: int, path: str, count: int) -> list[dict]:
    """`count` GETs of `path` on one HTTP/2 connection without TLS; each answer's headers and body."""
    conn = h2.connection.H2Connection(h2.config.H2Configuration(client_side=True, header_encoding="utf-8"))
    conn.initiate_connection()
    answers: list[dict] = []
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(conn.data_to_send())
        for i in range(count):
            stream_id = 1 + 2 * i
            conn.send_headers(
                stream_id,
                [(":method", "GET"), (":scheme", "http"), (":authority", "api.localhost"), (":path", path)],
                end_stream=True,
            )
            sock.sendall(conn.data_to_send())
            answer: dict = {"body": b""}
            while not answer.get("ended"):
                data = sock.recv(65536)
                assert data, "connection closed"
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.ResponseReceived):
                        answer["headers"] = dict(event.headers)
                    elif isinstance(event, h2.events.DataReceived):
                        answer["body"] += event.data
                        conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        answer["ended"] = True
                sock.sendall(conn.data_to_send())
            answers.append(answer)
    return answers


def test_a_hit_is_served_over_http2_with_the_same_body_and_an_age(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, http2=True))
    first, second = h2c_get(gw.port, "/api/h2", 2)
    assert first["headers"][":status"] == second["headers"][":status"] == "200"
    assert first["body"] == second["body"] == b"/api/h2#1"
    assert "age" not in first["headers"] and "age" in second["headers"]
    assert up.count("/api/h2") == 1


def test_a_client_conditional_request_is_answered_304_from_a_hit_without_the_upstream(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/cond", headers=[("Cache-Control", "max-age=60")], etag='"v1"')
    assert get(gw, "/api/cond").status_code == 200
    r = get(gw, "/api/cond", {"if-none-match": '"v1"'})
    assert r.status_code == 304 and r.content == b""
    assert get(gw, "/api/cond", {"if-none-match": '"other"'}).status_code == 200
    assert up.count("/api/cond") == 1


# ---- a hit is still subject to every policy (A7) -----------------------------------------------


def with_policy(config: dict, policy: dict) -> dict:
    """`config` with one more policy bound to the route, after the cache."""
    out = copy.deepcopy(config)
    out["spec"]["policies"].append(policy)
    out["spec"]["routes"][0]["policy_ids"].append(policy["id"])
    return out


def test_a_hit_is_still_refused_by_ip_access(start_gateway, up, port):
    config = cache_config(port, up.address)
    gw = start_gateway(config)
    assert get(gw, "/api/ip").text == "/api/ip#1"
    assert "age" in get(gw, "/api/ip").headers  # the entry is there and fresh
    # `ip_access` is not part of the route's fingerprint, so the entry survives the reload.
    reload_to(gw, with_policy(config, {"id": "deny-local", "kind": "ip_access", "deny": ["127.0.0.1/32"]}), 2)
    refused = get(gw, "/api/ip")
    assert refused.status_code == 403 and refused.json()["code"] == "ip_denied"
    assert "age" not in refused.headers
    assert up.count("/api/ip") == 1  # nothing went upstream either
    reload_to(gw, config, 3)
    again = get(gw, "/api/ip")
    assert again.status_code == 200 and "age" in again.headers and up.count("/api/ip") == 1


def test_a_hit_still_spends_the_rate_limit(start_gateway, up, port):
    limit = {"id": "limit", "kind": "local_rate_limit", "rate_per_second": 1, "burst": 2, "key": "client_ip"}
    gw = start_gateway(with_policy(cache_config(port, up.address), limit))
    first, second, third = (get(gw, "/api/rl") for _ in range(3))
    assert (first.status_code, second.status_code) == (200, 200)
    assert "age" not in first.headers and "age" in second.headers  # a miss, then a hit
    assert third.status_code == 429  # the entry is fresh, and the limit still decides
    assert up.count("/api/rl") == 1


def test_a_hit_still_needs_a_valid_token(start_gateway, up, port, jwks, trust, signing_key):
    config = cache_config(port, up.address)
    gw = start_gateway(config, env=trust)
    assert get(gw, "/api/jwt").text == "/api/jwt#1"
    reload_to(gw, with_policy(config, jwt_policy(jwks.url)), 2)
    refused = get(gw, "/api/jwt")
    assert refused.status_code == 401 and refused.json()["code"] == "unauthorized"
    assert up.count("/api/jwt") == 1
    token = f"Bearer {signing_key.token('alice')}"
    # With a token the request is served, but it carries `Authorization`, so it bypasses the cache.
    ok = wait_for(lambda: (r := get(gw, "/api/jwt", {"authorization": token})).status_code == 200 and r)
    assert "age" not in ok.headers and ok.text == "/api/jwt#2"
    assert get(gw, "/api/jwt").status_code == 401  # and the stored entry never answers without one
    assert logged(gw, "/api/jwt", 4)[-2]["cache_reason"] == "authorization"


def test_a_hit_carries_the_cors_headers_of_this_request_and_the_upstream_never_sees_origin(start_gateway, up, port):
    gw = start_gateway(with_policy(cache_config(port, up.address), WEB))
    other = "http://localhost:5173"
    first = get(gw, "/api/cors", {"origin": APP})
    assert first.headers["access-control-allow-origin"] == APP and "age" not in first.headers
    second = get(gw, "/api/cors", {"origin": other})
    assert "age" in second.headers  # one stored entry for both origins
    assert second.headers["access-control-allow-origin"] == other  # this request's origin, not the first one's
    assert second.headers.get_list("vary") == ["Origin"]
    assert "access-control-allow-origin" not in get(gw, "/api/cors").headers  # no Origin, no CORS headers
    refused = get(gw, "/api/cors", {"origin": "https://evil.example"})
    assert "age" in refused.headers and "access-control-allow-origin" not in refused.headers
    assert up.count("/api/cors") == 1
    assert "origin" not in up.headers_of(0)  # the gateway removed it before the upstream saw the request


# ---- keys and bypasses ----------------------------------------------------------------------------


def raw_exchange(port: int, head: bytes) -> tuple[int, dict[str, str], bytes]:
    """One request sent byte for byte; the status, the lowercase headers and the body of the answer."""
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.sendall(head)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    top, _, body = data.partition(b"\r\n\r\n")
    lines = top.decode("latin-1").split("\r\n")
    headers = {k.lower(): v.strip() for k, _, v in (line.partition(":") for line in lines[1:])}
    return int(lines[0].split()[1]), headers, body


def test_a_request_with_two_host_lines_is_never_keyed(start_gateway, up, port):
    config = cache_config(port, up.address)
    config["spec"]["routes"][0]["hostnames"] = ["api.localhost", "other.localhost"]
    gw = start_gateway(config)
    assert get(gw, "/api/dup", {"host": "other.localhost"}).text == "/api/dup#1"
    # Routing reads the first line; a key built from the last would find the entry above.
    status, _, body = raw_exchange(
        gw.port,
        b"GET /api/dup HTTP/1.1\r\nhost: api.localhost\r\nhost: other.localhost\r\nconnection: close\r\n\r\n",
    )
    # Pingora 0.9.1 refuses the request before the gateway sees it; should a later version let it through,
    # the cache must bypass it (`eligibility.rs` has the unit test) and never serve the stored answer.
    assert status in (200, 400), status
    assert b"#1" not in body
    if status == 200:
        assert body == b"/api/dup#2" and up.count("/api/dup") == 2
        assert logged(gw, "/api/dup", 2)[-1]["cache_reason"] == "host_mismatch"
    else:
        assert up.count("/api/dup") == 1


def test_different_non_utf8_values_of_a_vary_header_do_not_share_an_entry(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"vary": ["x-v"]}))
    up.rule("/api/nv", headers=[("Cache-Control", "max-age=60"), ("Vary", "x-v")])

    def ask(value: bytes) -> bytes:
        head = b"GET /api/nv HTTP/1.1\r\nhost: api.localhost\r\nx-v: " + value + b"\r\nconnection: close\r\n\r\n"
        status, _, body = raw_exchange(gw.port, head)
        assert status == 200
        return body

    e9, e8 = ask(b"caf\xe9"), ask(b"caf\xe8")
    assert e9 != e8 and up.count("/api/nv") == 2  # two byte values, two entries
    assert ask(b"caf\xe9") == e9 and up.count("/api/nv") == 2  # the same bytes hit


def test_the_operators_lists_decide_what_bypasses_and_what_is_ignored(start_gateway, up, port):
    policy = {"bypass_query_params": ["session"], "bypass_request_headers": ["x-listed"], "ignore_request_headers": ["x-trace"]}
    gw = start_gateway(cache_config(port, up.address, policy))
    for path, headers, reason in [
        ("/api/l1?session=1", {}, "query_credential"),
        ("/api/l2", {"x-listed": "1"}, "listed_header"),
    ]:
        get(gw, path, headers)
        get(gw, path, headers)
        assert up.count(path) == 2, path
        assert {e["cache_reason"] for e in logged(gw, path, 2)} == {reason}
    # An ignored header neither bypasses nor changes the key.
    get(gw, "/api/l3", {"x-trace": "a"})
    assert "age" in get(gw, "/api/l3", {"x-trace": "b"}).headers and "age" in get(gw, "/api/l3").headers
    assert up.count("/api/l3") == 1


def test_a_listed_accept_encoding_bypasses_although_the_cache_reads_it_itself(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address, {"bypass_request_headers": ["accept-encoding"]}))
    get(gw, "/api/ae", {"accept-encoding": "gzip"})
    get(gw, "/api/ae", {"accept-encoding": "gzip"})
    assert up.count("/api/ae") == 2
    assert {e["cache_reason"] for e in logged(gw, "/api/ae", 2)} == {"listed_header"}


def test_accept_encoding_classes_are_separate_entries(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    bodies = {}
    for name in ("gzip", "identity", "identity;q=0"):
        bodies[name] = get(gw, "/api/enc", {"accept-encoding": name}).text
    assert len(set(bodies.values())) == 3 and up.count("/api/enc") == 3  # three classes, three entries
    for name, body in bodies.items():
        again = get(gw, "/api/enc", {"accept-encoding": name})
        assert again.text == body and "age" in again.headers, name
    assert up.count("/api/enc") == 3


def test_an_event_stream_request_bypasses_the_cache(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    get(gw, "/api/sse", {"accept": "text/event-stream"})
    get(gw, "/api/sse", {"accept": "text/event-stream"})
    assert up.count("/api/sse") == 2
    assert {e["cache_reason"] for e in logged(gw, "/api/sse", 2)} == {"stream"}


# ---- what is stored ------------------------------------------------------------------------------


def test_a_reflected_allow_origin_is_not_stored_and_a_wildcard_is(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/acao", headers=[("Cache-Control", "max-age=60"), ("Access-Control-Allow-Origin", "https://other.example")])
    up.rule("/api/star", headers=[("Cache-Control", "max-age=60"), ("Access-Control-Allow-Origin", "*")])
    for path in ("/api/acao", "/api/star"):
        get(gw, path)
        get(gw, path)
    assert up.count("/api/acao") == 2  # one caller's origin must not become every caller's
    assert up.count("/api/star") == 1
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="cors_reflected"}') >= 1


def test_a_404_is_stored_only_with_negative_caching(start_gateway, up, port):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/missing", status=404, headers=[("Cache-Control", "max-age=60")])
    get(gw, "/api/missing")
    get(gw, "/api/missing")
    assert up.count("/api/missing") == 2
    reload_to(gw, cache_config(port, up.address, {"ttl": {"negative_max_seconds": 2}}), 2)
    first = get(gw, "/api/missing")
    second = get(gw, "/api/missing")
    assert (first.status_code, second.status_code) == (404, 404) and "age" in second.headers
    assert up.count("/api/missing") == 3
    # The upstream asked for 60 seconds; the negative cap of 2 seconds is what counts.
    time.sleep(2.4)
    get(gw, "/api/missing")
    assert up.count("/api/missing") == 4


@pytest.mark.parametrize(
    "name, value",
    [
        ("Set-Cookie", f"sid={CANARY}"),
        ("Cache-Control", "private, max-age=60"),
        ("Cache-Control", "no-store"),
        ("Cache-Control", "no-cache"),
    ],
)
def test_a_304_that_cannot_refresh_removes_the_entry_and_does_not_loop(start_gateway, up, port, name, value):
    gw = start_gateway(cache_config(port, up.address))
    up.rule("/api/r304", headers=[("Cache-Control", "max-age=1")], etag='"v1"', not_modified_headers=[(name, value)])
    assert get(gw, "/api/r304").text == "/api/r304#1"
    time.sleep(1.3)
    revalidating = get(gw, "/api/r304")  # the 304 is answered from the stored body, once
    assert revalidating.text == "/api/r304#1" and up.count("/api/r304") == 2
    assert "if-none-match" in up.headers_of(1)
    # The entry is gone: the next request is a plain miss, not another revalidation.
    third = get(gw, "/api/r304")
    assert third.text == "/api/r304#3" and up.count("/api/r304") == 3
    assert "if-none-match" not in up.headers_of(2)
    assert metric(gw, 'gatewayd_cache_not_stored_total{reason="uncacheable_304"}') >= 1


# ---- explain, and the redaction of every reason ----------------------------------------------------


def explain(config: dict, tmp_path, *extra: str, output: str = "json") -> subprocess.CompletedProcess:
    path = tmp_path / "explain.json"
    path.write_text(json.dumps(config))
    args = ["explain", "--config", str(path), "--host", "api.localhost", "--method", "GET", "--path", "/api/x", "--output", output]
    return subprocess.run([str(gatewayd_bin()), *args, *extra], capture_output=True, text=True, timeout=30)


def test_explain_names_the_reason_a_request_would_not_use_the_cache(up, port, tmp_path):
    config = cache_config(port, up.address)
    plain = json.loads(explain(config, tmp_path).stdout)["cache"]
    assert plain["lookup"] is True and plain["bypass_reason"] is None and plain["policy_id"] == "cache"
    for header, reason in [
        (f"Authorization: Bearer {CANARY}", "authorization"),
        (f"Cookie: sid={CANARY}", "cookie"),
        (f"X-Api-Key: {CANARY}", "unknown_header"),
        ("Range: bytes=0-1", "range"),
    ]:
        out = explain(config, tmp_path, "--header", header)
        assert out.returncode == 0, out.stderr
        body = json.loads(out.stdout)["cache"]
        assert (body["lookup"], body["bypass_reason"]) == (False, reason), header
        assert CANARY not in out.stdout + out.stderr  # the reason is named, the value never is
    text = explain(config, tmp_path, "--header", "Authorization: x", output="text")
    assert "cache: the request would not use the cache, authorization" in text.stdout
    assert "cache: the request would be looked up" in explain(config, tmp_path, output="text").stdout
    # A route with no cache policy has no cache block at all.
    uncached = cache_config(port, up.address)
    uncached["spec"]["routes"][0]["policy_ids"] = []
    assert "cache" not in json.loads(explain(uncached, tmp_path).stdout)


def test_no_secret_reaches_the_log_the_metrics_or_the_status_for_any_reason(start_gateway, up, port):
    policy = {"vary": ["x-v"], "bypass_request_headers": ["x-listed"], "bypass_query_params": ["session"]}
    gw = start_gateway(cache_config(port, up.address, policy))
    c = CANARY
    requests = {  # path: (method, headers, body, expected reason)
        "method": ("PUT", {"x-token": c}, None, "method"),
        "stream": ("GET", {"accept": "text/event-stream", "x-token": c}, None, "stream"),
        "request_body": ("GET", {}, c.encode(), "request_body"),
        "range": ("GET", {"range": f"bytes=0-1,{c}"}, None, "range"),
        "precondition": ("GET", {"if-match": f'"{c}"'}, None, "precondition"),
        "request_no_store": ("GET", {"cache-control": f"no-store, {c}"}, None, "request_no_store"),
        "authorization": ("GET", {"authorization": f"Bearer {c}"}, None, "authorization"),
        "cookie": ("GET", {"cookie": f"sid={c}"}, None, "cookie"),
        "origin": ("GET", {"origin": f"https://{c}.example"}, None, "origin"),
        "listed_header": ("GET", {"x-listed": c}, None, "listed_header"),
        "unknown_header": ("GET", {"x-api-key": c}, None, "unknown_header"),
        "query_credential": ("GET", {}, None, "query_credential"),
        "method_override": ("GET", {"x-http-method-override": c}, None, "method_override"),
        "vary_value_too_long": ("GET", {"x-v": c * 20}, None, "vary_value_too_long"),
        "accept_encoding": ("GET", {"accept-encoding": ", ".join(f"{c}{i}" for i in range(20))}, None, "accept_encoding"),
    }
    seen = {}
    for name, (method, headers, body, reason) in requests.items():
        path = f"/api/canary/{name}" + (f"?session={c}&access_token={c}" if name == "query_credential" else "")
        with httpx.Client(timeout=10) as client:
            client.request(method, f"{gw.url}{path}", headers={**HOST, **headers}, content=body)
        seen[name] = (path, reason)
    # Responses that are refused for storage, each with the canary in the part that decides it.
    for name, headers in {
        "set_cookie": [("Cache-Control", "max-age=60"), ("Set-Cookie", f"sid={c}")],
        "private": [("Cache-Control", f"private, max-age=60, x-{c}=1")],
        "no_store": [("Cache-Control", f"no-store, x-{c}=1")],
        "vary_star": [("Cache-Control", "max-age=60"), ("Vary", "*"), ("X-Echo", c)],
        "cors_reflected": [("Cache-Control", "max-age=60"), ("Access-Control-Allow-Origin", f"https://{c}.example")],
    }.items():
        up.rule(f"/api/canary/{name}", headers=headers)
        get(gw, f"/api/canary/{name}")
        get(gw, f"/api/canary/{name}")
    for name, (path, reason) in seen.items():
        entry = logged(gw, path, 1)[-1]
        assert (entry["cache"], entry["cache_reason"]) == ("bypass", reason), name
    flushed = flush(gw)
    assert flushed[0] == 200
    code, status = gw.admin("GET", "/v1/status")
    assert code == 200
    everything = gw.log_path.read_text() + gw.metrics() + json.dumps(status) + json.dumps(flushed[1])
    assert c not in everything
    assert {"set_cookie", "private", "no_store", "vary_star", "cors_reflected"} <= {
        reason for reason in ("set_cookie", "private", "no_store", "vary_star", "cors_reflected")
        if metric(gw, f'gatewayd_cache_not_stored_total{{reason="{reason}"}}') >= 1
    }

````

Run:

````bash
cargo build --locked -p gatewayd
````

Expected: `Finished`

Run:

````bash
GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py
````

Expected: `47 passed`

Run the file twice more; the timing-based tests (stampede, cancellation, a fill racing a flush) must pass every time.

Mutation checks. Each one changes the product code, rebuilds, runs the file and must fail the named tests; revert the edit and rebuild before the next one. They show that each test above can fail.

Mutation check (send the caller's address upstream on a cached route). In `crates/gateway-runtime/src/proxy.rs` replace

````rust
            _ if ctx.cache.enabled => None,
````

with

````rust
            _ if ctx.cache.enabled && false => None,
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_the_caller_address_is_not_sent_upstream_on_a_cached_route_but_is_on_a_bypassed_request`. Revert the edit before going on.

Mutation check (the upstream request keeps the `Origin` header on a route that binds `cors`). In `crates/gateway-runtime/src/proxy.rs` replace

````rust
upstream_request.remove_header("origin");
````

with

````rust
let _ = &*upstream_request;
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_hit_carries_the_cors_headers_of_this_request_and_the_upstream_never_sees_origin`. Revert the edit before going on.

Mutation check (a cached answer skips the `ip_access` check). In `crates/gateway-runtime/src/proxy.rs` replace

````rust
if !route.ip_access.iter().all(|p| p.admits(client, fallback)) {
````

with

````rust
if false && !route.ip_access.iter().all(|p| p.admits(client, fallback)) {
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_hit_is_still_refused_by_ip_access`. Revert the edit before going on.

Mutation check (a rejection by the rate limit or the token check is ignored). In `crates/gateway-runtime/src/proxy.rs` replace

````rust
            Ok(identity) => ctx.identity = identity,
            Err(rejection) => {
````

with

````rust
            Ok(identity) => ctx.identity = identity,
            Err(_) if ctx.cache.enabled || true => {}
            Err(rejection) => {
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_hit_still_spends_the_rate_limit`, `test_a_hit_still_needs_a_valid_token`. Revert the edit before going on.

Mutation check (`Accept-Encoding` is not read, so every client shares one entry). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
    let accept_encoding = accept_encoding_class(&lines).ok_or(Bypass::AcceptEncoding)?;
````

with

````rust
    let accept_encoding = {
        let _ = &lines;
        0u32
    };
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_accept_encoding_classes_are_separate_entries`. Revert the edit before going on.

Mutation check (the operator's `bypass_request_headers` list is checked too late to apply to `accept-encoding`). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
        if policy.bypass_request_headers.iter().any(|b| b == name) {
            scan.listed = true;
        }
        if REMOVED_BY_GATEWAY
````

with

````rust
        if REMOVED_BY_GATEWAY
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_listed_accept_encoding_bypasses_although_the_cache_reads_it_itself`, `test_the_operators_lists_decide_what_bypasses_and_what_is_ignored`. Revert the edit before going on.

Mutation check (the operator's `bypass_query_params` list is ignored). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
            || policy
                .bypass_query_params
                .iter()
                .any(|c| c.eq_ignore_ascii_case(name))
````

with

````rust

````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_the_operators_lists_decide_what_bypasses_and_what_is_ignored`. Revert the edit before going on.

Mutation check (a request for an event stream is looked up like any other). In `crates/gateway-runtime/src/cache/eligibility.rs` replace

````rust
    if request.stream {
````

with

````rust
    if false && request.stream {
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_an_event_stream_request_bypasses_the_cache`. Revert the edit before going on.

Mutation check (a reflected `Access-Control-Allow-Origin` is stored). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
    if cors_reflected(policy, head) {
````

with

````rust
    if false && cors_reflected(policy, head) {
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_reflected_allow_origin_is_not_stored_and_a_wildcard_is`. Revert the edit before going on.

Mutation check (a 404 is never stored, whatever `negative_max_seconds` says). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
(policy.negative_max_seconds > 0 && matches!(status, 404 | 410))
````

with

````rust
(false && matches!(status, 404 | 410))
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_404_is_stored_only_with_negative_caching`. Revert the edit before going on.

Mutation check (a 404 keeps the lifetime the upstream asked for instead of `negative_max_seconds`). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
fn is_negative(status: u16) -> bool {
    matches!(status, 404 | 410)
````

with

````rust
fn is_negative(status: u16) -> bool {
    false && matches!(status, 404 | 410)
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_404_is_stored_only_with_negative_caching`. Revert the edit before going on.

Mutation check (a 304 that sets a cookie refreshes the entry). In `crates/gateway-runtime/src/cache/admission.rs` replace

````rust
    if raw.headers.contains_key("set-cookie") {
        return true;
    }
````

with

````rust

````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_304_that_cannot_refresh_removes_the_entry_and_does_not_loop`. Revert the edit before going on.

Mutation check (an entry a 304 cannot refresh stays in the store). In `crates/gateway-runtime/src/cache/hooks.rs` replace

````rust
.remove(&session.cache.cache_key().combined_bin());
````

with

````rust
.remove(&[0u8; 16]);
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_304_that_cannot_refresh_removes_the_entry_and_does_not_loop`. Revert the edit before going on.

Mutation check (`gatewayd explain` never names a bypass reason). In `crates/gateway-runtime/src/cache/admin.rs` replace

````rust
bypass: decision.err().map(|b| b.as_str()),
````

with

````rust
bypass: None,
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_explain_names_the_reason_a_request_would_not_use_the_cache`. Revert the edit before going on.

Mutation check (a header value that is not UTF-8 is read lossily when it is keyed). In `crates/gateway-runtime/src/cache/hooks.rs` replace

````rust
eligibility::header_text(value.as_bytes()),
````

with

````rust
String::from_utf8_lossy(value.as_bytes()).into_owned(),
````

then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_different_non_utf8_values_of_a_vary_header_do_not_share_an_entry`. Revert the edit before going on.

Mutation check (the access log writes the path with its query string). Make all of these edits together.

In `crates/gateway-runtime/src/proxy.rs` replace

````rust
            path: request.uri.path(),
            route_id,
````

with

````rust
            path: request.uri.path_and_query().map_or("/", |p| p.as_str()),
            route_id,
````

In `crates/gateway-telemetry/src/redaction.rs` replace

````rust
    let path = path.split('?').next().unwrap_or(path);
````

with

````rust
    let path = path;
````

Then run `cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py`. Expected: the run fails, and the failing tests include `test_a_credential_in_the_query_bypasses_the_cache`, `test_no_request_secret_reaches_the_log_the_metrics_or_the_status`, `test_no_secret_reaches_the_log_the_metrics_or_the_status_for_any_reason`. Revert the edits before going on.

Run the older end-to-end files that touch the changed code paths, to show nothing else moved:

Run:

````bash
GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_admin.py tests/integration/test_telemetry.py tests/integration/test_proxy.py tests/integration/test_cors.py tests/integration/test_route_filters.py tests/integration/test_reload.py
````

Expected: `passed`

Commit:

````bash
git add tests/integration/cache_upstream.py \
  tests/integration/test_response_cache.py
git commit -m "test: end-to-end tests of the response cache"
````

### Task 19: Managed mode: hot enablement, resize, rollback and flush (open item V13)

**Files:** `tests/integration/test_distribution.py`.

**Interfaces.** Consumes: the fixtures `cp`, `start_node`, `echo`, and the helpers `enrolled`, `converged`, `document` of that file. Produces `test_a_node_applies_the_response_cache_hot_and_flushes_it_while_managed`: a managed node takes four snapshots in a row (no cache; store and policy; resized store; the first document again) and the test checks `status["cache"]` after each, that a flush answers 200 on a managed node, and that the process was never restarted.

**This test needs PostgreSQL 17 and the control plane, so it runs only in `control-plane.yml` (Linux).** It has not been run: this plan was written on a host with no PostgreSQL, so the managed rollout of the cache fields is untested; the reload path it exercises (enable, resize, remove) is covered locally by `test_the_store_resizes_and_is_enabled_by_a_reload_without_a_restart` in Task 18. **Decision rule:** if the managed run reports `RESTART_REQUIRED` for any of the four snapshots, the restart-only comparison in `restart.rs` sees a cache field it must ignore; fix that comparison, do not weaken the test.

Change `tests/integration/test_distribution.py` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/tests/integration/test_distribution.py
+++ b/tests/integration/test_distribution.py
@@ -428,3 +428,41 @@
     fake.no_snapshot(2.5)
     assert len(sent(cp, second.revision.snapshot_id)) == 1
     assert len([e for e in cp.distributor_events("stream_opened") if e.get("node_id") == "edge-2"]) == 1
+
+
+def test_a_node_applies_the_response_cache_hot_and_flushes_it_while_managed(
+    cp: ControlPlane, start_node: Callable[..., ManagedNode], echo: Any
+) -> None:
+    """E4a: the store, a `response_cache` policy and a resize are applied by the running node without a
+    restart, removing them empties the store, and the flush endpoint works on a managed node because it
+    changes no configuration."""
+    set_id = enrolled(cp, "edge-1")
+    node = start_node()
+    a = echo("echo-a")
+    port = free_port()
+
+    def cached(max_entries: int) -> dict[str, Any]:
+        config = document(
+            port, node.socket, [backend("echo-a", a.address)], response_cache_store={"max_entries": max_entries}
+        )
+        config["spec"]["policies"] = [{"id": "cache", "kind": "response_cache"}]
+        config["spec"]["routes"][0]["policy_ids"] = ["cache"]
+        return config
+
+    plain = document(port, node.socket, [backend("echo-a", a.address)])
+    cp.publish(set_id, plain)
+    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the first ACK")
+    assert node.status()["cache"] is None
+    cp.publish(set_id, cached(100))
+    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 15, "the ACK that enables the cache")
+    assert node.status()["cache"]["max_entries"] == 100
+    cp.publish(set_id, cached(50))
+    wait_for(lambda: converged(cp, set_id, "edge-1", 3), 15, "the ACK that resizes the store")
+    assert node.status()["cache"]["max_entries"] == 50
+    code, body = node.request("POST", "/v1/cache/flush")
+    assert code == 200 and body["flushed_entries"] == 0
+    # The first document without the store is a rollback target: it applies hot and leaves the cache dormant.
+    cp.publish(set_id, plain)
+    wait_for(lambda: converged(cp, set_id, "edge-1", 4), 15, "the ACK of the rollback")
+    assert node.status()["cache"] is None
+    assert node.proc.poll() is None
PATCH
````

Run:

````bash
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py -k response_cache
````

Expected: `1 passed`

Commit:

````bash
git add tests/integration/test_distribution.py
git commit -m "test: the response cache applies hot on a managed node"
````

### Task 20: The cache benchmark and the soak (open item V14)

**Files:** `tests/performance/cache_hit_miss.py` (new), `tests/performance/cache_soak.py` (new).

**Interfaces.**

- `cache_hit_miss.py --output FILE [--rate 1000] [--duration 60] [--oha oha]` runs `oha` once per scenario against three routes of one gateway: `/plain` (no cache), `/hit` (always a hit) and `/miss` (a new path every request, so every request is a miss and a fill), a 1 KiB object, and writes the raw `oha` output, the versions and the cache metrics. It judges nothing. Exit 2 when `oha` is not installed.
- `cache_soak.py --output FILE [--duration 600] [--workers 8]` sends mixed object sizes (512 bytes to 256 KiB, 2,000 objects, TTL 5 to 14 s) at a store of 64 MiB and 1,000 entries, reloads an unrelated change every 20 s and flushes every 60 s, and samples `/metrics` every 5 s. It fails when `gatewayd_cache_bytes` or `gatewayd_cache_entries` is above its limit at any sample, when a reload or flush does not answer 200, when fills still hold bytes after the clients stop, and (after a 30 s warm-up) when resident memory grows more than a factor of 1.25 plus 8 MiB or open files grow by more than 16. The last two read `process_resident_memory_bytes` and `process_open_fds`, which gatewayd reads from `/proc`: they are meaningful on Linux only.

**What was measured while this plan was written:** a 40-second `cache_soak.py` run against a debug build on macOS: no failure and no client error. The benchmark was **not run** (`oha` was not installed) and no performance figure is claimed. **Decision rule:** the acceptance figures of the spec (A14, proposed: hit path at most 100 microseconds p99 over the same route without the cache, miss path at most 150 microseconds, 1 KiB at 1,000 requests per second) are compared by whoever runs the benchmark on the reference Linux host; record the raw JSON next to the other NFR-10 evidence and write the measured numbers, whatever they are, in `docs/ACCEPTANCE_MATRIX.md`. If the hit path fails, profile the hit handler before changing the design.

Create `tests/performance/cache_hit_miss.py`:

````python
"""E4 cache cost: the same 1 KiB object through a route without the cache, a
route that always hits, and a route that always misses, at a fixed rate.

Not part of CI. Runs `oha` once per scenario and writes one JSON file with the
raw oha output of each, the versions and the gateway's own cache counters.
Nothing is judged here: the numbers are written as measured, and the
acceptance figures of the E4 design (A14) are compared by whoever runs it, on
the reference host.

    python3 tests/performance/cache_hit_miss.py --output cache.json \
        [--rate 1000] [--duration 60] [--oha oha]

Needs the release binary (`cargo build --release --locked -p gatewayd`, or
GATEWAYD_BIN) and the packages in tests/integration/requirements.txt.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

from cache_upstream import CacheUpstream  # noqa: E402
from conftest import Gateway, backend, make_config  # noqa: E402
from upstreams import free_port  # noqa: E402

OBJECT_BYTES = 1024


def config(port: int, upstream: str) -> dict:
    """Three routes on one backend: /plain (no cache), /hit and /miss (the same policy)."""
    doc = make_config(port, [backend("origin", upstream)], limits={"max_in_flight": 4096})
    template = doc["spec"]["routes"][0]
    doc["spec"]["routes"] = [
        {**template, "id": name, "matches": [{"path": {"type": "PathPrefix", "value": f"/{name}/"}, "methods": ["GET", "HEAD"]}],
         "policy_ids": [] if name == "plain" else ["cache"]}
        for name in ("plain", "hit", "miss")
    ]
    doc["spec"]["policies"] = [{"id": "cache", "kind": "response_cache"}]
    doc["spec"]["response_cache_store"] = {"max_total_bytes": 536_870_912, "max_entries": 1_000_000}
    return doc


def run_oha(oha: str, rate: int, duration: int, url: str, extra: list[str]) -> dict:
    result = subprocess.run(
        [oha, "-q", str(rate), "-z", f"{duration}s", "--no-tui", "--output-format", "json",
         "-H", "host: api.localhost", *extra, url],
        capture_output=True, text=True, check=False,
    )
    if result.stdout.strip().startswith("{"):
        return json.loads(result.stdout)
    return {"stderr": result.stderr, "returncode": result.returncode}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--rate", type=int, default=1000)
    parser.add_argument("--duration", type=int, default=60, help="seconds per scenario")
    parser.add_argument("--oha", default="oha")
    args = parser.parse_args()
    if shutil.which(args.oha) is None:
        print(f"error: load generator `{args.oha}` not found; install oha or pass --oha", file=sys.stderr)
        return 2

    upstream = CacheUpstream()
    upstream.default.body = b"x" * OBJECT_BYTES
    port = free_port()
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-cache-perf-"))
    gw = Gateway(config(port, upstream.address), workdir)
    base = f"http://127.0.0.1:{port}"
    try:
        scenarios = {
            "plain": run_oha(args.oha, args.rate, args.duration, f"{base}/plain/object", []),
            "hit": run_oha(args.oha, args.rate, args.duration, f"{base}/hit/object", []),
            # A new path for every request, so every request is a miss and a fill.
            "miss": run_oha(args.oha, args.rate, args.duration, f"{base}/miss/[0-9]{{12}}", ["--rand-regex-url"]),
        }
        final = gw.metrics()
    finally:
        gw.stop()
        upstream.close()
    result = {
        "versions": {
            "gatewayd": next((l for l in final.splitlines() if l.startswith("gatewayd_build_info")), None),
            "oha": subprocess.run([args.oha, "--version"], capture_output=True, text=True).stdout.strip(),
            "python": platform.python_version(),
            "os": platform.platform(),
        },
        "profile": {"rate": args.rate, "duration_s": args.duration, "object_bytes": OBJECT_BYTES},
        "scenarios": scenarios,
        "cache_metrics": [l for l in final.splitlines() if l.startswith("gatewayd_cache_")],
        "upstream_requests": upstream.count(),
    }
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps({name: (s.get("summary") or {}).get("successRate") for name, s in scenarios.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
````

Create `tests/performance/cache_soak.py`:

````python
"""E4 soak: the response cache under mixed object sizes, reloads and flushes.

Not part of the regular test run; the package and release workflows run it for
a short time, and a manual run of 24 hours is recorded with the other NFR-10
evidence. Checks, at every sample: `gatewayd_cache_bytes` is within
`gatewayd_cache_limit_bytes`, entries are within the entry limit; and at the
end: fill bytes and fills in flight are back to 0, resident memory did not
grow more than the allowed factor after warm-up, and the open file count did
not grow more than the allowed slack. The report is written as measured.

    python3 tests/performance/cache_soak.py --output cache-soak.json [--duration 600]
"""

from __future__ import annotations

import argparse
import copy
import json
import random
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests" / "integration"))

from cache_upstream import CacheUpstream  # noqa: E402
from conftest import Gateway, backend, make_config  # noqa: E402
from test_response_cache import cache_config, flush  # noqa: E402
from upstreams import free_port  # noqa: E402

WARMUP_S = 30
SAMPLE_EVERY_S = 5
RSS_GROWTH_FACTOR = 1.25
RSS_GROWTH_SLACK_KIB = 8 * 1024
FD_GROWTH_MAX = 16
OBJECTS = 2000
SIZES = (512, 4 * 1024, 64 * 1024, 256 * 1024)
STORE = {"max_total_bytes": 64 * 1024 * 1024, "max_entries": 1000}


def sample(text: str, series: str) -> float:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--duration", type=int, default=600, help="seconds")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    upstream = CacheUpstream()
    for i in range(OBJECTS):
        upstream.rule(
            f"/api/o/{i}",
            headers=[("Cache-Control", f"max-age={5 + i % 10}")],
            total_bytes=SIZES[i % len(SIZES)],
        )
    port = free_port()
    workdir = Path(tempfile.mkdtemp(prefix="zaaf-cache-soak-"))
    config = cache_config(port, upstream.address, store=STORE, limits={"max_in_flight": 1024})
    gw = Gateway(config, workdir)
    stop = threading.Event()
    errors: list[str] = []

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        with httpx.Client(timeout=10, base_url=gw.url, headers={"host": "api.localhost"}) as client:
            while not stop.is_set():
                try:
                    r = client.get(f"/api/o/{rng.randrange(OBJECTS)}")
                    if r.status_code != 200:
                        errors.append(f"status {r.status_code}")
                except httpx.HTTPError as e:
                    errors.append(type(e).__name__)
                time.sleep(0.01)

    threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(args.workers)]
    samples: list[dict] = []
    failures: list[str] = []
    started = time.monotonic()
    generation = 1
    last_reload = last_flush = started
    try:
        for t in threads:
            t.start()
        while time.monotonic() - started < args.duration:
            time.sleep(SAMPLE_EVERY_S)
            now = time.monotonic()
            text = gw.metrics()
            row = {
                "t": round(now - started, 1),
                "cache_bytes": sample(text, "gatewayd_cache_bytes"),
                "limit_bytes": sample(text, "gatewayd_cache_limit_bytes"),
                "cache_entries": sample(text, "gatewayd_cache_entries"),
                "limit_entries": sample(text, "gatewayd_cache_limit_entries"),
                "fill_bytes": sample(text, "gatewayd_cache_fill_bytes"),
                "rss_bytes": sample(text, "process_resident_memory_bytes"),
                "open_fds": sample(text, "process_open_fds"),
            }
            samples.append(row)
            if row["cache_bytes"] > row["limit_bytes"] or row["cache_entries"] > row["limit_entries"]:
                failures.append(f"over the limit at {row['t']}s")
            if now - last_reload >= 20:  # an unrelated change: entries must survive it
                generation += 1
                unrelated = copy.deepcopy(config)
                unrelated["spec"]["policies"].append(
                    {"id": f"spare{generation}", "kind": "ip_access", "allow": ["127.0.0.0/8"]}
                )
                gw.write_config(unrelated)
                code, _ = gw.admin("POST", "/v1/reload")
                if code != 200:
                    failures.append(f"reload answered {code}")
                last_reload = now
            if now - last_flush >= 60:
                code, _ = flush(gw)
                if code != 200:
                    failures.append(f"flush answered {code}")
                last_flush = now
        stop.set()
        for t in threads:
            t.join(timeout=15)
        time.sleep(3)
        final = gw.metrics()
    finally:
        stop.set()
        gw.stop()
        upstream.close()

    settled = [s for s in samples if s["t"] >= WARMUP_S]
    if settled:
        first, last = settled[0], settled[-1]
        if last["rss_bytes"] > first["rss_bytes"] * RSS_GROWTH_FACTOR + RSS_GROWTH_SLACK_KIB * 1024:
            failures.append("resident memory grew past the allowed factor")
        if last["open_fds"] - first["open_fds"] > FD_GROWTH_MAX:
            failures.append("open files grew past the allowed slack")
    if sample(final, "gatewayd_cache_fill_bytes") != 0 or sample(final, "gatewayd_cache_fills_in_flight") != 0:
        failures.append("fills still hold bytes after the clients stopped")
    result = {
        "profile": {"duration_s": args.duration, "workers": args.workers, "objects": OBJECTS, "store": STORE},
        "samples": samples,
        "client_errors": len(errors),
        "client_error_kinds": sorted(set(errors))[:10],
        "upstream_requests": upstream.count(),
        "final_cache_metrics": [l for l in final.splitlines() if l.startswith("gatewayd_cache_")],
        "failures": failures,
    }
    args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps({"failures": failures, "client_errors": len(errors)}))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
````

Run:

````bash
python3 -m py_compile tests/performance/cache_hit_miss.py tests/performance/cache_soak.py
````

Expected: the command succeeds.

Run:

````bash
python3 tests/performance/cache_hit_miss.py --output /dev/null --oha definitely-not-installed
````

Expected: the command fails with `not found`.

Run:

````bash
GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 tests/performance/cache_soak.py --output /dev/null --duration 40
````

Expected: `"failures": []`

Commit:

````bash
git add tests/performance/cache_hit_miss.py \
  tests/performance/cache_soak.py
git commit -m "test(performance): add the response cache benchmark and soak"
````

### Task 21: CI wiring

**Files:** `.github/workflows/package.yml`.

**Interfaces.** Consumes: `tests/performance/cache_soak.py` (Task 20) and the end-to-end files of Task 18, which the soak imports. Produces: the step `cache-soak` of the packaging job, its evidence upload and the wider `paths` lists.

**What runs where.** No workflow change is needed for these checks, because the workflows already glob them:

| Check | Workflow | Notes |
|---|---|---|
| `cargo fmt`, `clippy -D warnings`, `scripts/check-tls-backend.sh`, `cargo test --workspace --locked` (every Rust test of this plan, including `cache_contract` and the cache unit tests) | `rust.yml`, both Linux jobs (amd64, arm64) | Triggered by `Cargo.toml`, `Cargo.lock`, `crates/**`, `apps/gatewayd/**`, `contracts/config/**`, `examples/standalone/**`, `tests/integration/**`. |
| `tests/integration/test_response_cache.py` | `rust.yml` ("End-to-end proxy tests", the whole `tests/integration` directory) and `package.yml` (same, after the release build) | Linux only. |
| Console: `pnpm check:types`, `check:validator`, `typecheck`, `lint`, `test`, `build` (generators with `--check`, `tsc`, `vite build` and the chunk budget) and the Playwright browser tests `test:e2e` | `web.yml` | Triggered by `apps/web-console/**`, `contracts/config/**` and `examples/standalone/**`. The demo document (29 policies, with the cache kind) feeds the console and its browser tests. |
| A release `gatewayd` with the admin status keys (`test_apply_real_gateway.py`, edited in Task 15), then the browser tests against `zaaf-console` and `gatewayd` | `local-console.yml` | Triggered by `python/local-console/**`, `apps/web-console/**`, `apps/gatewayd/**`, `crates/**`; Linux amd64. |
| Capability derivation (`test_outbox_consumer.py`), the managed test of Task 19 | `control-plane.yml` | Needs PostgreSQL 17; Linux only. |

The only change: `package.yml` runs `cache_soak.py` after the existing short soak, for `soak-seconds` (default 120) on each architecture. The step has an `id` (`cache-soak`), so a failing cache soak uploads its evidence like a failing short soak: the upload condition names both steps and the upload paths include `dist/cache-soak-${{ matrix.arch }}.json`. Both `paths` lists (pull request and push) gain the script and the files it imports (`tests/integration/cache_upstream.py`, `tests/integration/test_response_cache.py`, `tests/integration/conftest.py`), so a change to any of them runs the workflow. The report ships with the other artifacts when the job succeeds. This step reads `/proc`, so its memory and file checks run for real only on Linux. None of these workflows can run on a host without a container runtime or PostgreSQL.

Change `.github/workflows/package.yml` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/.github/workflows/package.yml
+++ b/.github/workflows/package.yml
@@ -14,6 +14,10 @@
       - "docs/runbooks/**"
       - "examples/standalone/**"
       - "tests/performance/short_soak.py"
+      - "tests/performance/cache_soak.py"
+      - "tests/integration/cache_upstream.py"
+      - "tests/integration/test_response_cache.py"
+      - "tests/integration/conftest.py"
       - ".github/workflows/package.yml"
       - ".github/workflows/release.yml"
   push:
@@ -30,6 +34,10 @@
       - "docs/runbooks/**"
       - "examples/standalone/**"
       - "tests/performance/short_soak.py"
+      - "tests/performance/cache_soak.py"
+      - "tests/integration/cache_upstream.py"
+      - "tests/integration/test_response_cache.py"
+      - "tests/integration/conftest.py"
       - ".github/workflows/package.yml"
       - ".github/workflows/release.yml"
   workflow_dispatch:
@@ -127,16 +135,25 @@
           mkdir -p dist
           .venv-e2e/bin/python tests/performance/short_soak.py --binary target/release/gatewayd \
             --duration "$SOAK_SECONDS" --rate 200 --report "dist/soak-${{ matrix.arch }}.json"
-      # On success the report and the gateway log ship in the dist artifact
+      - name: Response cache soak
+        id: cache-soak
+        env:
+          SOAK_SECONDS: ${{ inputs.soak-seconds || 120 }}
+        run: |
+          mkdir -p dist
+          GATEWAYD_BIN="$PWD/target/release/gatewayd" .venv-e2e/bin/python tests/performance/cache_soak.py \
+            --duration "$SOAK_SECONDS" --output "dist/cache-soak-${{ matrix.arch }}.json"
+      # On success the reports and the gateway log ship in the dist artifact
       # below; a failed soak skips that upload, so keep its evidence here.
       - name: Upload soak evidence
-        if: ${{ failure() && steps.soak.conclusion == 'failure' }}
+        if: ${{ failure() && (steps.soak.conclusion == 'failure' || steps.cache-soak.conclusion == 'failure') }}
         uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
         with:
           name: soak-failure-${{ matrix.arch }}
           path: |
             dist/soak-${{ matrix.arch }}.json
             dist/soak-${{ matrix.arch }}-gateway.log
+            dist/cache-soak-${{ matrix.arch }}.json
           if-no-files-found: warn
           retention-days: 14
       - name: Package tarball
PATCH
````

Check that the file still parses and that the new step has its `id` (this needs PyYAML, for example in the virtual environment of the integration tests):

Run:

````bash
python3 -c "import yaml; d=yaml.safe_load(open('.github/workflows/package.yml')); steps=[s for j in d['jobs'].values() for s in j['steps']]; assert any(s.get('id') == 'cache-soak' and s.get('name') == 'Response cache soak' for s in steps); print('workflow parses')"
````

Expected: `workflow parses`

Commit:

````bash
git add .github/workflows/package.yml
git commit -m "ci: run the response cache soak in the package workflow"
````

### Task 22: Documentation

**Files:** `docs/OPERATIONS.md`, `README.md`, `examples/standalone/README.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `docs/adr/DECISIONS.md`, `docs/PROJECT_STRUCTURE.md`, `python/control-plane/README.md`.

**Interfaces.** Consumes: the behaviour of Tasks 3 to 20 (nothing in this task is code). Produces: documentation only; every claim in it names a command or a test that shows it, or says that it has not been run.

What changes, in the language each file already uses:

- `docs/OPERATIONS.md` (English): a new "Response cache" section before "Reload and admin socket" (what is cached, what bypasses it and the closed header allow-list, what the upstream no longer sees, limits, coalescing, invalidation and flush, status, metrics, access-log fields); the cache rows of the Metrics table; the `cache*` rows of the Access log table; one bullet under "Known limitations" (per node, wall clock, no invalidation by writes, `User-Agent` and `Accept-Language` allowed without being keyed).
- The text states what the code does and what has not been run: an `Origin` header bypasses the cache on a route that does not bind `cors` (on a route that does, the cache ignores it and the gateway removes it before the request goes upstream); the capability list has 20 names (`response_cache` is the last); a reload applies every cache field without a restart on a standalone gateway, and the managed rollout is expected to work the same way but has not been tested (Task 19 has not been run).
- `README.md` (English): a feature row, a status row and a link; both cells say "Implemented (E4a)" together with what is still pending (the Linux CI run, the managed test, the owner's confirmation of the scope), not a bare "Implemented"; `examples/standalone/README.md` (Indonesian): the demo counts (29 policies) and a paragraph on `gateway-cache.json`.
- `docs/ACCEPTANCE_MATRIX.md` (Indonesian): FR-37 gets the E4a evidence and stays partial until E4b; **no performance number is written** because none was measured.
- `docs/IMPLEMENTATION_PLAN.md` (Indonesian): an evidence line under E4. Boxes 1 and 2 of E4 are met for the public cache; box 3 splits into 3a (public cache tests, met) and 3b (partitions and tenant tests, E4b): tick the boxes when the owner confirms D21.
- `docs/DOCUMENTATION_CHANGELOG.md` and `docs/adr/DECISIONS.md` (Indonesian): the changelog entry and ADR-021 (status: working choice, confirmed by the owner at release).
- `docs/PROJECT_STRUCTURE.md` (Indonesian): the runtime row lists `cache/{admin,admission,eligibility,hooks,key,route,store}.rs`. `python/control-plane/README.md`: the list of capabilities a document can require gains `response_cache`.

The text is part of the diffs below. Check each claim against the code before committing: the status list, the allow-list and the metric names in `docs/OPERATIONS.md` must equal the ones in `eligibility.rs`, `admission.rs` and `admin.rs`.

Change `docs/OPERATIONS.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/docs/OPERATIONS.md
+++ b/docs/OPERATIONS.md
@@ -26,7 +26,7 @@
   - Reload. An unchanged server definition keeps its connection, circuit and queue across a reload (no new `Describe`); a changed definition gets a new client and logs `state_reset` with `kind` `plugin_server` and `id` the server id. A reload with a server down succeeds when nothing about that server or the bindings on it changed; a reload that changes a binding (its plugin, config, server or `failure_mode`) or adds an entry or a server verifies it with a handshake of at most 1 s per server, run in parallel. The handshake checks every bound entry of that server, not only the new one, so when one entry of a server is new all its entries are verified again, and a problem in an older fail-closed entry of the same server (or the server being down) also refuses the change; an entry that only warned while fail-open is verified again when it becomes fail-closed.
   - Events (stderr, JSON): `plugin_server_connected` (info), `plugin_server_disconnected` (warn, with `reason` and `retry_in_ms`; info with `reason: "shutdown"`, when the client is released), `plugin_server_incompatible` (error), `plugin_server_unverified` (warn, with `code` and `pointer`), `plugin_server_root_peer` (warn), `plugin_circuit_open` (warn), `plugin_circuit_closed` (info) and `plugin_client_fault` (error, with `server`: a call task of the client panicked or was cancelled, which is a gateway bug and is not counted against the server; written once per server client, not per request). They carry the server id and a closed code, never a socket path or a message from the plugin; the `pointer` of `plugin_server_unverified` is a configuration location (`/spec/plugin_servers/N/socket_path` for an unreachable server, `/spec/plugins/N/plugin` or `/spec/plugins/N/config...`, where the part after `config` can name a property of the plugin's own config schema, at most 128 bytes).
   - `gatewayd check --probe-plugins` (needs `--config`; not with `--managed`) also connects to every plugin server a route binds and runs the handshake: exit 0 when all pass, 3 for `PLUGIN_UNAVAILABLE`, 1 for `PLUGIN_INVALID`. The JSON output then has `validation_scope: "static+plugin_servers"` and `plugin_servers_probed` (the number of servers probed), and `plugin_servers_unverified` (a count) with `plugin_servers_unverified_ids` (the server ids, sorted; only when the count is above 0). A server that only fail-open entries bind and that fails the probe does not fail the check: the command exits 0 and lists the server as unverified, as `serve` would start it. When several servers fail, the first fatal problem in the document order of `plugin_servers` decides the exit code (3 for `PLUGIN_UNAVAILABLE`, 1 for `PLUGIN_INVALID`), so a server that is unreachable after one that holds a wrong plugin exits 1. Without the flag `check` and `explain` open no socket.
-  - Capability: the control plane requires `python_plugins` for a document with a `kind: "python"` entry or any `plugin_servers` list, and `lua_plugins` only for entries that are not Python. `gatewayd` lists `python_plugins` (19 names, see [Managed mode](#managed-mode-c2)), so a node that is not older than C4b receives such a document, and answers it with `PLUGIN_MANAGED_UNSUPPORTED` until C4d.
+  - Capability: the control plane requires `python_plugins` for a document with a `kind: "python"` entry or any `plugin_servers` list, and `lua_plugins` only for entries that are not Python. `gatewayd` lists `python_plugins` (20 names, see [Managed mode](#managed-mode-c2)), so a node that is not older than C4b receives such a document, and answers it with `PLUGIN_MANAGED_UNSUPPORTED` until C4d.
   - Nodes older than C4a: they do not know `plugin_servers` or `kind: "python"` and reject the document at parse time. The control plane requires `python_plugins` for every `plugin_servers` list, even an empty one, so such a node is shown as incompatible and is sent nothing. An explicit `kind: "lua"` on a plugin is still not detected; leave it out (an entry without `kind` is Lua) until every node runs C4a or later.
   - The Python generated trees (`python/control-plane/src/gateway_control/proto/` and `python/plugin-server/src/gateway_plugin_server/proto/`) are produced by `grpcio-tools`, which both packages pin to the same version. A `grpcio-tools` bump means regenerating both: `python/control-plane/scripts/gen_proto.sh` and `python/plugin-server/scripts/gen_proto.sh`, each given the Python of an environment that has the `codegen` extra, plus `cargo run -p proto-gen` for the Rust trees when `plugin.proto` or `control.proto` itself changed.
 - Listener ports are probed and held until just before Pingora binds. A busy or overlapping listener address (for example `0.0.0.0:P` together with `127.0.0.1:P`) fails with `LISTENER_UNAVAILABLE` and exit 3.
@@ -79,6 +79,13 @@
 | `gatewayd_plugin_queue_depth` | gauge | none | Lua invocations waiting for a thread of the active generation's executor (0 without plugins). An executor shared across generations has one queue and is counted once, including calls queued by requests on retired generations; a replaced executor that is still draining is not counted. Lua only: a Python server's queue is `gatewayd_plugin_server_queue_depth`. |
 | `gatewayd_reload_total`, `gatewayd_last_reload_timestamp_seconds`, `gatewayd_retained_generations` | counter, gauge, gauge | `result` on the first | Fed by the reloads. `reload_total` counts each reload that ran by `result` (`ok`, `invalid`, `restart_required`, `not_ready`, `shutting_down`, `timeout`, `internal`; a `reload_in_progress` answer is not counted); `last_reload_timestamp_seconds` is the Unix time of the last one. Both are absent until the first reload. `retained_generations` counts the retired generations still held (still in use, draining, or waiting for the janitor), not the active one; it is set at each reload and by the janitor once a second, so it appears about a second after startup. |
 | `process_resident_memory_bytes`, `process_open_fds` | gauge | none | Read from `/proc` at scrape time; present on Linux only. |
+| `gatewayd_cache_requests_total` | counter | `route`, `result` | Requests of routes that bind `response_cache`, by `hit`, `miss`, `expired`, `revalidated` or `bypass`. |
+| `gatewayd_cache_bypass_total`, `gatewayd_cache_not_stored_total` | counter | `reason` | Why a request did not use the cache, and why a response was not stored; closed sets, see [Response cache](#response-cache). |
+| `gatewayd_cache_lock_waits_total`, `gatewayd_cache_lock_wait_seconds` | counter, histogram | `outcome` (counter only) | Requests that waited behind another fill, by `done`, `retry`, `give_up` or `retry_limit`, and how long they waited. |
+| `gatewayd_cache_entries`, `gatewayd_cache_bytes`, `gatewayd_cache_limit_entries`, `gatewayd_cache_limit_bytes`, `gatewayd_cache_fill_bytes`, `gatewayd_cache_fills_in_flight` | gauge | none | The store's totals and its limits, and what fills in progress hold. |
+| `gatewayd_cache_route_bytes` | gauge | `route` | Bytes of each route that uses the cache, in the active generation. |
+| `gatewayd_cache_evictions_total` | counter | `reason` | Entries removed: `capacity`, `route_share` or `sweep` (unreachable after a flush, a changed fingerprint or a removed route). |
+| `gatewayd_cache_verifier_mismatch_total` | counter | none | Lookups whose stored key check differed (a hash collision); should stay 0. |
 
 A plugin removed from the configuration keeps its `gatewayd_plugin_call_seconds` series until the process restarts, and every plugin id ever seen takes one slot of the shared 1024-series cap, so an operator who renames plugin ids on reloads sees stale series. The per-server families (`gatewayd_plugin_server_*`, `gatewayd_plugin_circuit_*`) read the active generation, so a server that a reload removes disappears from them.
 
@@ -122,6 +129,8 @@
 | `deadline_exceeded` | True when the total deadline ended the request. |
 | `path_truncated` | Present, and true, only when `path` was cut. |
 | `retried` | Present, and true, only when the request was [retried](#upstream-retries) once on a new try. The other fields describe the final try; `upstream_ms` counts from the first. Optional like `path_truncated`, so the schema stays 1. |
+| `cache`, `cache_reason` | Present only on a route that binds `response_cache`: `hit`, `miss`, `expired`, `revalidated` or `bypass`, and the closed reason of a bypass or of a response that was not stored. |
+| `cache_age_seconds`, `cache_wait_ms` | Present only when set: the `Age` of a hit, and how long the request waited behind another fill. |
 | `stream` | Present at `debug` only: whether the request was a stream request. |
 
 - `client_ip` and `peer_ip` are personal data (PRD NFR-08). The gateway does not rotate, anonymise or expire logs: retention and access control for the log are the operator's job.
@@ -304,6 +313,40 @@
 
 Authorization follows the route that matched, and a request for `/v1%2Forders/7` matches none of them (404 `no_route`): paths are never decoded.
 
+## Response cache
+
+The response cache is opt-in and local to one gateway process. A route uses it when it binds a `response_cache` policy and the document has a `response_cache_store` object. It stores only public answers to `GET` and `HEAD` requests, and a request that carries anything that could make two callers differ is not looked up and stores nothing.
+
+### What is cached
+
+- Only `GET` and `HEAD` requests of a route that binds the policy. A `HEAD` is answered from a stored `GET`; a `HEAD` never fills the cache.
+- Only responses that an upstream marks as shareable with `Cache-Control: max-age` or `s-maxage` (or `Expires`), or that the policy's `ttl.default_seconds` makes fresh, up to `ttl.max_seconds`. A response with `Set-Cookie`, `private`, `no-store`, `no-cache`, `Vary: *`, a `Vary` on a header that is not keyed, a status other than 200, 204, 301 or 308 (404 and 410 only when `ttl.negative_max_seconds` is above 0), a body above `max_body_bytes`, no framing or a streamed (event-stream) body is not stored. `not_stored` reasons are counted in `gatewayd_cache_not_stored_total`.
+- The key is the route fingerprint, the flush epochs, the effective `Host`, the effective path and query (exact bytes), the `Accept-Encoding` class and the values of the headers named in `vary`.
+
+### Requests that bypass the cache
+
+A request is not looked up, and its answer is not stored, when it has a body, a `Range` or precondition header (`If-Match`, `If-Unmodified-Since`, `If-Range`), `Cache-Control: no-store`, an `Authorization` or `Cookie` header, an `Origin` header on a route that does not bind `cors` (on a route that does, the cache ignores it and the gateway removes it before the request goes upstream, see below), a method override header, a credential in the query (`access_token`, `api_key`, `apikey`, `token`, `signature`, or a name in `bypass_query_params`), a header named in `bypass_request_headers`, a `Host` that differs from the route's effective host or a second `Host` line, or any header that is not on the allow-list. The allow-list is closed: `accept`, `accept-charset`, `accept-language`, `user-agent`, `cache-control`, `pragma`, `connection`, `keep-alive`, `te`, `via`, `referer`, `dnt`, `priority`, `upgrade-insecure-requests`, `traceparent`, `tracestate`, `baggage`, `x-request-id`, `if-none-match`, `if-modified-since`, every `sec-*` header, and the headers named in `vary` or `ignore_request_headers`. `forwarded`, `x-forwarded-*` and `x-real-ip` are removed by the gateway before the request is sent upstream, so they cannot make two callers differ. The reason of each bypass is in the access log (`cache_reason`) and in `gatewayd_cache_bypass_total`; `gatewayd explain --header "Name: Value"` prints it for a request.
+
+### What the upstream does not see
+
+On a request that the cache looks up, the gateway does not send `x-forwarded-for`, because the caller's address would make the stored answer depend on the first caller. On a route that binds `cors`, the `Origin` header is removed from such a request. A request that bypasses the cache is forwarded as before, with its caller address.
+
+### Limits
+
+`response_cache_store` sets `max_total_bytes` (default 64 MiB, counted with a fixed overhead per entry), `max_entries` (default 10,000), `max_fill_bytes` (default 16 MiB, the bytes that fills in progress may hold), and `fill_timeout_ms` (default 2,000, how long a request waits behind another fill of the same object; a waiter waits at most three times this). The totals are strict: an entry that does not fit makes the store evict first, and an entry larger than the store is not stored. A policy's `max_bytes` bounds one route's share. A reload applies every field without a restart (tested on a standalone gateway). Applying them through a managed rollout is expected to work the same way, but that path has not been tested yet.
+
+### Coalescing
+
+Concurrent requests for the same missing object wait for one upstream request. If that request fails or is not storable, waiters go upstream themselves, never more than one request each, and the gateway's `limits.max_in_flight` bounds the total. After the fill timeout a waiter stops waiting and fetches on its own.
+
+### Invalidation
+
+An entry ends at its TTL, when the route's fingerprint changes (a different backend, endpoint, filter, `cors` binding or policy field other than `max_bytes`), when the policy's `revision` is raised, or when it is flushed. `POST /v1/cache/flush` on the admin socket takes `{}` (the whole store) or `{"route_id": "orders"}`, a body of at most 256 bytes, answers `{"flushed_entries", "flushed_bytes", "route_id"}` and writes one `cache_flushed` event with the scope and counts (no keys). It answers 404 for a route that does not use the cache, works on a managed node, and flushes only this node. A write to the origin does not invalidate anything: the answer can be served until its TTL ends or an operator flushes it (a departure from RFC 9111 section 4.4).
+
+### Operating it
+
+`GET /v1/status` has a `cache` object (`entries`, `bytes`, `max_total_bytes`, `max_entries`, `fill_bytes`, `fills_in_flight` and one row per route), `null` when no route uses the cache. The metrics are `gatewayd_cache_requests_total{route,result}`, `gatewayd_cache_bypass_total{reason}`, `gatewayd_cache_not_stored_total{reason}`, `gatewayd_cache_lock_waits_total{outcome}`, `gatewayd_cache_lock_wait_seconds`, `gatewayd_cache_evictions_total{reason}`, the gauges `gatewayd_cache_entries`, `_bytes`, `_limit_bytes`, `_limit_entries`, `_route_bytes{route}`, `_fill_bytes`, `_fills_in_flight`, and `gatewayd_cache_verifier_mismatch_total`, which should stay 0. The access log has `cache` (`hit`, `miss`, `expired`, `revalidated`, `bypass`), `cache_reason`, `cache_age_seconds` and `cache_wait_ms`. A `partition` other than `none` is refused with `CAPABILITY_UNAVAILABLE` until the identity work of E2 exists.
+
 ## Reload and admin socket
 
 `serve` applies a new configuration without restarting and without dropping connections.
@@ -407,7 +450,7 @@
   If the restarted client cannot get a runtime, it logs `managed_client_failed` with `reason: "runtime"` and stays disconnected. A panic while a later snapshot is applied, on the `managed-apply` thread, logs `managed_apply_panic`, and that snapshot is NACKed `INTERNAL`.
 - **Status and metrics.**
   - `/v1/status` adds `managed`, which is `null` in standalone mode. Its fields are `node_id`, `deployment_set_id`, `state` (`waiting_for_snapshot`, `active` or `active_from_cache`), `control_plane{endpoint, connected, connected_at_ms, last_error, next_attempt_at_ms}`, `active`, `last_apply`, `identity{serial, not_after_ms, loaded_at_ms}`, `staleness{max_stale_seconds, last_contact_at_ms, stale_at_ms, stale}`, `cache{enabled, directory, stored{generation, stored_at_ms}, last_write_at_ms, last_write_error, last_load{at_ms, result, reason}}` (`result`: `servable`, `intact`, `rejected` or `absent`), `startup{wait_seconds, source}` (`control_plane`, `cache` or `null`) and `health_address`.
-  - The capability list includes `managed`, `upstream_health` and `managed_staleness` (19 names, with `client_ip`, `ip_access` and `cors` from E1a, `route_filters` from E1b and `python_plugins` from C4b). The distributor requires `upstream_health` from a node only when a backend of the document has `health`, `client_ip` only when a listener has `client_ip`, `ip_access` or `cors` only when a policy of that kind exists, `route_filters` only when a route has a `filters` list (even an empty one), and `managed_staleness` only when the revision has a staleness limit; a node without the name is shown as incompatible and is sent nothing. The distributor requires `python_plugins` when a document has a `kind: "python"` entry or any `plugin_servers` list.
+  - The capability list includes `managed`, `upstream_health` and `managed_staleness` (20 names, with `client_ip`, `ip_access` and `cors` from E1a, `route_filters` from E1b, `python_plugins` from C4b and `response_cache` from E4a). The distributor requires `upstream_health` from a node only when a backend of the document has `health`, `client_ip` only when a listener has `client_ip`, `ip_access` or `cors` only when a policy of that kind exists, `route_filters` only when a route has a `filters` list (even an empty one), and `managed_staleness` only when the revision has a staleness limit; a node without the name is shown as incompatible and is sent nothing. The distributor requires `python_plugins` when a document has a `kind: "python"` entry or any `plugin_servers` list, and `response_cache` when it has a `response_cache_store` object or a policy of kind `response_cache`.
   - Metrics: `gatewayd_managed_connected`, `gatewayd_managed_epoch`, `gatewayd_managed_generation`, `gatewayd_managed_apply_total{result="ack|nack"}`, `gatewayd_managed_reconnects_total`, `gatewayd_managed_stale` (0/1), `gatewayd_managed_last_contact_age_seconds` (seconds since the last control-plane message; after a restart with an intact cache it counts from the persisted last contact, `contact.v1` or else the snapshot's `stored_at_ms`, so it shows that age, not NaN, before the first contact of the new process; NaN only for a node with no persisted contact (no cache, `cache.enabled: false` or a rejected cache) that has not yet heard from the control plane), `gatewayd_managed_max_stale_seconds` (0: none), `gatewayd_managed_serving_from_cache` (0/1), `gatewayd_managed_cache_writes_total{result="ok|error"}` and `gatewayd_managed_identity_not_after_seconds`; `gatewayd_listener_certificate_not_after_seconds{listener}` is exported in standalone mode too; it is read once from the first generation's certificate files when the listeners are bound (listener TLS changes need a restart), not at scrape time.
 - **Python plugin servers.** A managed node does not call plugin servers yet: a snapshot (from the control plane or the cache) with a non-empty `plugin_servers` is NACKed `PLUGIN_MANAGED_UNSUPPORTED` at `/spec/plugin_servers` and never prepared, because the paths a publisher could choose (`socket_path`) are not confined by `files.allowed_roots` until C4d. The code is permanent, so a rollout that reaches such a node halts and a canary stops there. The node keeps serving its previous snapshot. It still advertises `python_plugins`, so the control plane sends it such documents and the node answers them with this NACK.
 - **Logs.** Besides the standalone lines, a managed node writes these events:
@@ -515,3 +558,4 @@
 - A client that disconnects does not cancel a plugin call that is running; the call ends at its `deadline_ms` (at most 1000 ms) or earlier, and the server's in-flight and queue limits bound how many such calls exist.
 - The `plugin_call_seconds{plugin}` series of a plugin that a reload removes stays in `/metrics` until the process restarts (it is keyed by the plugin id, not by route).
 - The plugin server (C4c) runs every plugin on one event loop in one process. A plugin that blocks the loop stalls all calls to that server until the watchdog kills and restarts it (up to about 10 s); a worker-process pool that isolates this is a later milestone (C4e). Plugins are loaded once at start and are not reloaded: a change needs `systemctl restart gateway-plugin`. The installer needs `python3` 3.12 or newer and, unless a wheelhouse is configured, network access to the package index; a managed node cannot use `--with-python-plugins` until C4d.
+- The response cache is per node: N nodes fill N times, and a flush reaches one node. A fleet is invalidated by raising the policy's `revision` in a rollout. Freshness uses the wall clock, so a clock step moves the age of stored entries. A write to the origin does not invalidate the cache. `User-Agent` and `Accept-Language` are allowed without being keyed, as the design records, so an upstream that varies its answer on them must say `Vary` and the operator must list them in `vary`. A `x-request-id` or `traceparent` value that an upstream copies into its answer is stored and served to later callers: the cache ignores those headers for the key but cannot know what the origin does with them.
PATCH
````

Change `README.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/README.md
+++ b/README.md
@@ -188,6 +188,7 @@
 | Control plane C1 (`python/control-plane`, `gateway-control`): Bearer tokens from any OIDC identity provider (RS256, ES256) with four roles (`viewer` < `editor` < `publisher` < `admin`), one draft per deployment set, validation with the real `gatewayd check`, publish to immutable revisions, an audit log and a transactional outbox in PostgreSQL 17. C1 sends nothing to any node and never changes a gateway. See [python/control-plane/README.md](python/control-plane/README.md) | Implemented (C1, merged after v0.1.0) |
 | Upstream health: optional `backends[].health` with active probes (TCP or TLS connect, or HTTP `GET` with an `expected_status` range; healthy and unhealthy thresholds; one `upstream-health` thread, at most 64 probes at once) and passive outlier detection (consecutive real-traffic failures, ejection doubling up to `max_ejection_ms` with ±10 % jitter, a half-open budget), and `max_ejected_percent`. A route skips a backend with no usable endpoint and answers 503 `no_healthy_upstream` only when every backend is down. No retry is added. See [Upstream health](docs/OPERATIONS.md#upstream-health) | Implemented (E3) |
 | Route filters and version routing: route `filters` (`url_rewrite` of the upstream path by prefix or full path and of the upstream host; request and response header modifiers; request query modifier; at most 16 operations per modifier, protected names refused), computed once and applied to the upstream request, the matched route's policies always running on the original request; access log `original_path`, `effective_path` and `effective_host`; `gatewayd explain` shows the rewrite. See [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing) and `examples/standalone/gateway-versioning.json` | Implemented (E1b) |
+| Response cache (E4a): opt-in local cache of public `GET` and `HEAD` answers (`response_cache_store` and the `response_cache` policy), one strict byte and entry bound for the process, a closed list of request headers that may be present, no cache of anything that carries identity, coalescing of concurrent misses, revalidation with the stored validator, flush of a route or the store on the admin socket, `cache` status, metrics and access-log fields, and a `cache` block in `gatewayd explain`. See [Response cache](docs/OPERATIONS.md#response-cache) and `examples/standalone/gateway-cache.json`. Partitions by principal or tenant wait for E2 (E4b) | Implemented (E4a); the Linux CI run, the managed test and the owner's confirmation of the scope are pending |
 | Client IP, IP access and CORS: listener `client_ip` (`trusted_proxies`, `X-Forwarded-For` or `Forwarded`, `max_hops`; a malformed or too long chain falls back to the peer and is counted); policy `ip_access` (IPv4 and IPv6 CIDR `allow` and `deny`, deny wins, 403 `ip_denied`); policy `cors` (exact origins or `*`, preflights answered 204 or 403 `cors_preflight_denied` by the gateway and never forwarded, CORS headers and `Vary: Origin` on every response of the route, gateway errors included). Access log `client_ip` is the resolved client, `peer_ip` the TCP peer. See [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) | Implemented (E1a) |
 | Distribution and node enrollment (C2): `gatewayd serve --managed` receives published revisions from the control plane over one mTLS gRPC stream and answers ACK or NACK, with operator-issued node certificates, a node registry, epoch fencing and a nodes view in the Admin API. See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [python/control-plane/README.md](python/control-plane/README.md#distributor-c2) | [Implemented (C2)](docs/OPERATIONS.md#managed-mode-c2) |
 | Rollout and offline behavior (C3): a publish reaches the canary nodes first and the other nodes after a soak (promoted automatically, halted by a NACK or by hand), rollback republishes old content as a new generation (admin), a set policy sets the soak and an optional staleness limit (503 `config_stale` and readiness `snapshot_stale` once a node has heard nothing for that long), and a node writes its last ACKed snapshot and fencing state to a private cache directory, restarts from it while the control plane is down, confines the paths a document names to `files.allowed_roots`, and serves a plain-HTTP readiness endpoint (`health.address`). See [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) | [Implemented (C3)](docs/runbooks/managed.md) |
@@ -201,6 +202,7 @@
 | Control plane | C1 drafts, validate, publish, audit, outbox | **On `main`** since PR #18 |
 | Upstream health | E3 active and passive health checks, ejection, circuit breaker | Implemented (E3): see [Upstream health](docs/OPERATIONS.md#upstream-health) |
 | Edge policies | E1a client IP, IP access and CORS · E1b route filters and version routing | Implemented: see [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors) (E1a) and [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing) (E1b) |
+| Response cache | E4a local response cache for public GET and HEAD | Implemented (E4a), pending the Linux CI run and the owner's confirmation: see [Response cache](docs/OPERATIONS.md#response-cache); partitions by identity are E4b |
 | Distribution | C2 mTLS snapshot distribution and node enrollment | Implemented (C2): see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) |
 | Rollout and offline | C3 canary rollout, rollback, control-plane outage, offline restart from the disk cache, staleness limit | Implemented (C3): see [Managed mode](docs/OPERATIONS.md#managed-mode-c2) and [the managed runbook](docs/runbooks/managed.md) |
 | Next | E2 control-plane secrets | Planned in [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) |
@@ -248,6 +250,7 @@
 - [Upstream health](docs/OPERATIONS.md#upstream-health): the `health` block, active probes, passive ejection, selection, reload behaviour, events and status.
 - [Client IP, IP access and CORS](docs/OPERATIONS.md#client-ip-ip-access-and-cors): trusted proxies, the resolved client, `ip_access` lists and CORS preflights.
 - [Route filters and version routing](docs/OPERATIONS.md#route-filters-and-version-routing): the four filters, protected headers, rewrite semantics and version routing by path or header.
+- [Response cache](docs/OPERATIONS.md#response-cache): what is cached, what bypasses it, the header allow-list, limits, coalescing, invalidation and flush.
 - [Reload and admin socket](docs/OPERATIONS.md#reload-and-admin-socket): triggers, the pipeline, restart-only changes, generations, state carried over, drain, shutdown and the admin API.
 - [Managed mode (C2)](docs/OPERATIONS.md#managed-mode-c2): `serve --managed`, the bootstrap, node identity and rotation, readiness, ACK and NACK codes, fencing, reconnects and status; the disk cache, staleness limit, allowed roots and readiness endpoint (C3b).
 - [Managed runbook](docs/runbooks/managed.md): installing a managed node, rollouts and rollback, control-plane outages, restarts without the control plane, certificates and troubleshooting.
PATCH
````

Change `examples/standalone/README.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/examples/standalone/README.md
+++ b/examples/standalone/README.md
@@ -77,6 +77,8 @@
 
 ## gateway-demo.json — data contoh yang besar untuk konsol web
 
-`gateway-demo.json` dipakai oleh mode contoh konsol web (`pnpm dev` di `apps/web-console` tanpa API konsol yang menjawab), supaya setiap halaman punya data yang cukup untuk diperiksa: 21 listener, 30 route, 26 upstream, 27 policy, 8 plugin (4 Lua, 4 Python) dan 2 plugin server. Isinya satu skenario per route (toko, katalog, pesanan, pembayaran, pengguna, pencarian, media, WebSocket dan SSE, webhook, gRPC, admin, mitra, API lama, canary dan pemisahan berbobot) dan memakai semua jenis policy, plugin dan filter route yang didukung schema. Semua nama memakai domain example.org, alamat memakai rentang privat atau loopback, dan sertifikat hanya berupa path file; tidak ada kredensial.
+`gateway-demo.json` dipakai oleh mode contoh konsol web (`pnpm dev` di `apps/web-console` tanpa API konsol yang menjawab), supaya setiap halaman punya data yang cukup untuk diperiksa: 21 listener, 30 route, 26 upstream, 29 policy, 8 plugin (4 Lua, 4 Python) dan 2 plugin server. Isinya satu skenario per route (toko, katalog, pesanan, pembayaran, pengguna, pencarian, media, WebSocket dan SSE, webhook, gRPC, admin, mitra, API lama, canary dan pemisahan berbobot) dan memakai semua jenis policy, plugin dan filter route yang didukung schema. Semua nama memakai domain example.org, alamat memakai rentang privat atau loopback, dan sertifikat hanya berupa path file; tidak ada kredensial.
 
 File ini lolos `gatewayd check --config examples/standalone/gateway-demo.json` (jalankan dari direktori kerja mana pun; `plugin_root` relatif terhadap lokasi file). Konfigurasi ini adalah contoh tampilan, bukan konfigurasi yang dijalankan: route `staging-orders`, `billing-grpc` dan lainnya menunjuk alamat 10.x yang tidak ada, dan plugin server Python membutuhkan socket di `/run/gateway-plugin`. Contoh kecil `gateway.json` tetap dipakai oleh pengujian, paket dan dokumentasi; jangan menggantinya dengan file ini.
+
+`gateway-cache.json` menunjukkan cache respons lokal (E4a): satu route `GET`/`HEAD` yang terikat policy `catalog-cache` (`ttl` bawaan 60 detik dan maksimum 300 detik, `vary` pada `accept-language`) dan objek `response_cache_store` dengan nilai bawaan. Jawaban upstream yang memakai `Cache-Control: max-age` disimpan dan disajikan ulang; request dengan `Authorization`, `Cookie` atau header di luar daftar tertutup tidak memakai cache. `gatewayd explain --config examples/standalone/gateway-cache.json --host api.localhost --method GET --path /api/items --header "Authorization: x"` menyebut alasan bypass. Lihat bagian Response cache di `docs/OPERATIONS.md`.
PATCH
````

Change `docs/ACCEPTANCE_MATRIX.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/docs/ACCEPTANCE_MATRIX.md
+++ b/docs/ACCEPTANCE_MATRIX.md
@@ -42,7 +42,7 @@
 | FR-34 | E1 | IPv4/IPv6/CIDR, deny precedence dan trusted proxy chain; client spoof tidak memengaruhi authorization. **Bukti E1a:** unit `crates/gateway-config/src/cidr.rs`, `crates/gateway-runtime/src/client_ip.rs`; E2E `tests/integration/test_ip_access.py` (IPv4, IPv6, deny precedence, allow kosong, interseksi), `tests/integration/test_client_ip.py` (trusted chain, mode `Forwarded`, fallback dihitung, spoof dari peer tidak dipercaya, fallback paksa ditolak setiap policy `ip_access`, rate-limit key); console `ListenerEditorPage.test.tsx` |
 | FR-35 | E2, V3 | Client CA/chain/expiry/mapping, wrong cert rejection, rotation, revocation/freshness dan long-lived connection behavior |
 | FR-36 | E3 | Probe/half-open cap, fail/eject/recover, flapping/slow backend, all unavailable 503 dan zero implicit POST replay. **Bukti E3:** unit `crates/gateway-runtime/src/health/{state,select,registry,probe}.rs`, `crates/gateway-runtime/tests/health.rs`; E2E `tests/integration/test_upstream_health.py` (half-open storm, flapping, slow probe, batas 64 probe, failover backend, 503 `no_healthy_upstream`, tanpa replay POST/PATCH) |
-| FR-37 | E4 | GET/HEAD/conditional subset, no cross-user cache leak, byte/entry/TTL cap, invalidation, private/no-store/Vary dan stream bypass |
+| FR-37 | E4 | GET/HEAD/conditional subset, no cross-user cache leak, byte/entry/TTL cap, invalidation, private/no-store/Vary dan stream bypass. **Bukti E4a (sebagian; baris tetap sebagian sampai E4b):** unit `crates/gateway-runtime/src/cache/{key,eligibility,admission,store,route}.rs`, `crates/gateway-config/tests/response_cache.rs`; kontrak Pingora `crates/gateway-runtime/tests/cache_contract.rs`; E2E `tests/integration/test_response_cache.py` (hit/miss, kebocoran antarpemanggil, header tak terkunci, hit tetap tunduk pada `ip_access`, rate limit, JWT dan CORS, `Origin` tidak sampai ke upstream, kelas `Accept-Encoding`, daftar bypass operator, 304 yang tidak boleh menyegarkan, canary di log/metrik/status untuk setiap alasan, stampede, oversize, pembatalan, flush, reload, HTTP/2); managed `tests/integration/test_distribution.py`; soak `tests/performance/cache_soak.py`. Belum ada: partisi principal/tenant (E4b), angka performa NFR-12 (belum diukur), soak 24 jam. |
 | FR-38 | V7, H1, U4 | Prometheus/log/OTel opt-in export fixtures, bounded labels/queue, collector outage, source/time-window/freshness/no-data dan safe correlation |
 | FR-39 | E5 | Supported OpenAPI subset, no arbitrary remote refs, hostile/deep schema caps, draft+diff+Rust check, opt-in request validation budget |
 | FR-40 | V8, C3 | Reproducible curl/Postman/Next.js-backend/IdP/collector guide; gateway tidak menjalankan backend code atau SQL |
PATCH
````

Change `docs/IMPLEMENTATION_PLAN.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/docs/IMPLEMENTATION_PLAN.md
+++ b/docs/IMPLEMENTATION_PLAN.md
@@ -375,6 +375,8 @@
 - [ ] Security policy tetap dievaluasi pada cache hit; default bypass Authorization/Cookie/Set-Cookie/private/no-store serta error, SSE/WebSocket/gRPC/Range yang belum didukung.
 - [ ] Uji cross-user/tenant leak, stale/invalidation, conditional/304, stampede, cancellation/oversize dan cache poisoning. Tidak ada Redis/shared store wajib.
 
+Bukti (E4a, Desember 2026): spec `docs/design/specs/2026-12-24-response-cache-e4-design.md`, plan `docs/design/plans/2026-12-25-response-cache-e4a.md`. Kotak 1 dan 2 dan sebagian kotak 3 selesai untuk cache publik; partisi principal/tenant dan ujinya (kotak 3b) menunggu E2 (E4b).
+
 ### E5 — OpenAPI draft import dan request schema validation
 
 **Target:** M2-extension. **Depends:** V1+U2, serta V2/V7 bila enforcement diaktifkan. **Files target:** bounded importer/validator, UI diff/warnings dan malformed-spec fixtures.
PATCH
````

Change `docs/DOCUMENTATION_CHANGELOG.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/docs/DOCUMENTATION_CHANGELOG.md
+++ b/docs/DOCUMENTATION_CHANGELOG.md
@@ -1,4 +1,12 @@
 # Changelog dokumentasi
+
+## E4a — Desember 2026
+
+- Cache respons lokal opt-in untuk jawaban publik `GET` dan `HEAD`: objek `response_cache_store` dan policy `response_cache`, batas byte dan entri yang ketat untuk satu proses, daftar header request yang diizinkan (selain itu cache dilewati), tanpa cache untuk request yang membawa identitas, satu permintaan upstream untuk banyak miss bersamaan, revalidasi, flush rute atau seluruh store lewat `POST /v1/cache/flush`, objek `cache` pada `/v1/status`, metrik `gatewayd_cache_*`, field access log `cache*` dan blok `cache` pada `gatewayd explain`.
+- Kapabilitas baru `response_cache` (daftar `CAPABILITIES` kini 20 nama; control plane meminta nama itu untuk dokumen yang memuat store atau policy). `partition` selain `none` ditolak dengan `CAPABILITY_UNAVAILABLE` sampai E2.
+- Fitur `cache` Pingora diaktifkan; dependensi baru `httpdate` pada `gateway-runtime`.
+- Diselaraskan: OPERATIONS (bagian Response cache, tabel metrik dan access log, batasan), README, ACCEPTANCE_MATRIX (FR-37 sebagian), IMPLEMENTATION_PLAN (E4), ADR-021, contoh `gateway-cache.json` dan `gateway-demo.json` (29 policy).
+- Status bukti: unit, kontrak Pingora, E2E lokal dan soak 70 detik dijalankan di macOS. Belum dijalankan: CI Linux, pengujian managed dengan PostgreSQL, ukuran performa dan soak 24 jam.
 
 ## U3-managed, bagian b — 24 Desember 2026
 
PATCH
````

Change `docs/adr/DECISIONS.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/docs/adr/DECISIONS.md
+++ b/docs/adr/DECISIONS.md
@@ -170,3 +170,14 @@
 **Alternatives:** thread atau pool proses per panggilan menambah kompleksitas dan memori sebelum ada ukuran beban (C4e); melewati plugin yang rusak dan tetap berjalan menyembunyikan konfigurasi yang salah di balik `failure_mode: open`; sandbox dalam proses tidak memberi jaminan nyata di Python; mengubah klien C4b agar `Describe` mengikuti `max_response_bytes` melebar dari lingkup C4c; status yang tidak dihitung circuit untuk exception handler membiarkan plugin rusak dipanggil terus; hot reload memerlukan pembersihan modul dan state yang tidak dapat dijamin.
 
 **Consequences:** satu plugin yang menahan CPU menghentikan semua panggilan ke server itu sampai watchdog memulai ulang (sekitar 10 detik); isolasi antarplugin hanya lewat user, unit dan batas sumber daya, bukan sandbox; perubahan plugin memerlukan `systemctl restart gateway-plugin`; node managed belum dapat memakai plugin server. Dokumen desain teknis (§12, §17) dan baris tabel E1 diperbarui bersama C4d. **Status bukti:** hasil run Linux pertama dicatat di changelog dokumentasi dan pada checkbox IMPLEMENTATION_PLAN. Semua butir di atas yang bergantung pada Linux belum dibuktikan dan tidak boleh dibaca sebagai terverifikasi: perilaku systemd nyata (`Type=notify`, `WatchdogSec`, urutan `InaccessiblePaths`, `RestartPreventExitStatus`), test batas credential `python/plugin-server/tests/test_linux_boundary.py` (`SO_PEERCRED`), `deploy/tests/plugin-smoke.sh` dan filter path CI baru. Yang sudah dijalankan hanya di macOS: unit test server, loader, watchdog (logika), paket dan skenario E2E dengan server nyata. **Revisit:** hasil run Linux pertama (CI atau VM lab), percobaan `MemoryDenyWriteExecute`, ukuran beban nyata untuk C4e, dan C4d.
+
+
+## ADR-021 — cache respons lokal: hanya jawaban publik, daftar header tertutup, satu store per proses
+
+**Context:** spec E4 (`docs/design/specs/2026-12-24-response-cache-e4-design.md`) membutuhkan cache yang tidak pernah membagikan jawaban antar pemanggil dan tetap berfungsi di mode managed tanpa store bersama.
+
+**Decision:** satu store di memori per proses (`response_cache_store`) dengan batas total byte dan entri yang ketat; kunci memuat sidik jari rute, epoch flush, host dan target efektif, kelas `Accept-Encoding` dan header `vary`; request dengan header di luar daftar tertutup, identitas (Authorization, Cookie), Range atau prasyarat tidak dicari dan tidak disimpan; `x-forwarded-for` tidak dikirim ke upstream untuk request yang dicari. Partisi identitas (E4b) menunggu E2. Status: usulan kerja, dikonfirmasi pemilik saat rilis E4a.
+
+**Alternatives:** store bersama (Redis) menambah dependensi dan jalur kegagalan; cache per rute menyulitkan batas total; daftar header terbuka (hanya header yang diketahui berbahaya) membiarkan header baru membuat jawaban bergantung pemanggil.
+
+**Consequences:** cache per node (N node mengisi N kali; flush satu node, armada lewat `revision`); upstream tidak melihat alamat pemanggil pada request yang dicari; operator yang memakai header kustom harus memasukkannya ke `vary` atau `ignore_request_headers`.
PATCH
````

Change `docs/PROJECT_STRUCTURE.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/docs/PROJECT_STRUCTURE.md
+++ b/docs/PROJECT_STRUCTURE.md
@@ -78,7 +78,7 @@
 | Binary | `apps/gatewayd/Cargo.toml`, `apps/gatewayd/src/{main,cli,lifecycle,admin}.rs` | Wiring dan proses; algoritma routing tidak berada di CLI |
 | Config | `crates/gateway-config/Cargo.toml`, `crates/gateway-config/src/{lib,model,error,parse,compile,route,runtime_ir}.rs` | Native config → compiled/runtime model; bebas Pingora/Lua |
 | Policy | `crates/gateway-policy/Cargo.toml`, `crates/gateway-policy/src/{lib,identity,jwt,jwks,rate_limit,decision}.rs` | Native policy dan state; JWT fetcher terpisah dari pure evaluation |
-| Runtime | `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/{lib,proxy,context,snapshot,upstream,tls,distribution,plugin_step,python_set,python_plugin}.rs`, `crates/gateway-runtime/src/python_plugin/{circuit,client,describe,error,gate,output,request,socket}.rs` | Adapter Pingora, resource registry dan bounded I/O |
+| Runtime | `crates/gateway-runtime/Cargo.toml`, `crates/gateway-runtime/src/{lib,proxy,context,snapshot,upstream,tls,distribution,plugin_step,python_set,python_plugin}.rs`, `crates/gateway-runtime/src/python_plugin/{circuit,client,describe,error,gate,output,request,socket}.rs`, `crates/gateway-runtime/src/cache/{admin,admission,eligibility,hooks,key,route,store}.rs` | Adapter Pingora, resource registry dan bounded I/O; cache respons lokal (E4a): kunci, kelayakan request, admisi respons, store ber-batas, hook Pingora |
 | Distribution | `crates/gateway-distribution/src/{bootstrap,identity,connector,client,envelope,fence,backoff,status}.rs`, `apps/gatewayd/src/managed.rs` | C2: managed node; tonic over the OpenSSL connector, no Pingora; applies snapshots through the `Apply` trait |
 | Offline and staleness | `crates/gateway-distribution/src/{cache,clock,staleness,paths}.rs`, `crates/gateway-runtime/src/serve_gate.rs`, `crates/gateway-telemetry/src/server.rs` | C3b: disk cache and persisted fencing, startup wait and cache fallback, staleness limit and 503 `config_stale`, allowed roots, readiness endpoint on the metrics server's handler |
 | Lua | `crates/gateway-lua/Cargo.toml`, `crates/gateway-lua/src/{lib,manifest,executor,capability,output}.rs` | Executor, budget, SDK output; tanpa route mutation |
PATCH
````

Change `python/control-plane/README.md` (apply with `git apply`):

````bash
git apply --whitespace=nowarn <<'PATCH'
--- a/python/control-plane/README.md
+++ b/python/control-plane/README.md
@@ -344,7 +344,10 @@
     [Set policy](#set-policy));
   - `python_plugins` when a plugin has `kind: "python"` or the document has a `plugin_servers`
     list (even an empty one). `gatewayd` lists it since C4b; a node that does not (an older one) is
-    shown `incompatible` with such a document.
+    shown `incompatible` with such a document;
+  - `response_cache` when the document has a `response_cache_store` object or a policy of kind
+    `response_cache`. `gatewayd` lists it since E4a; an older node is shown `incompatible` with such a
+    document instead of being sent one it would refuse at parse time.
 
   The names are emitted in the order of `NAMES` in `distributor/capabilities.py`.
 
PATCH
````

Commit:

````bash
git add docs/OPERATIONS.md \
  README.md \
  examples/standalone/README.md \
  docs/ACCEPTANCE_MATRIX.md \
  docs/IMPLEMENTATION_PLAN.md \
  docs/DOCUMENTATION_CHANGELOG.md \
  docs/adr/DECISIONS.md \
  docs/PROJECT_STRUCTURE.md \
  python/control-plane/README.md
git commit -m "docs: describe the response cache, its metrics and its limits"
````

### Task 23: Final check

**Files:** none changed.

**Interfaces.** Consumes: every task above. Produces: nothing; this task has no commit. It is the list of what must be green before the branch is merged.

From a clean checkout of the branch, run everything that can run on the machine, and read the CI results for the rest.

Run:

````bash
cargo fmt --all -- --check
````

Expected: the command succeeds.

Run:

````bash
cargo clippy --workspace --all-targets --locked -- -D warnings
````

Expected: `Finished`

Run:

````bash
scripts/check-tls-backend.sh
````

Expected: `have one TLS backend (OpenSSL)`

Run:

````bash
cargo test --workspace --locked
````

Expected: `test result: ok.`

Run:

````bash
cd apps/web-console && npx tsc -p tsconfig.json --noEmit && node scripts/gen-types.mjs --check && node scripts/gen-validator.mjs --check && npx vitest run && npx eslint .
````

Expected: `passed`

Run:

````bash
cargo build --locked -p gatewayd && GATEWAYD_BIN="$PWD/target/debug/gatewayd" python3 -m pytest -q tests/integration/test_response_cache.py
````

Expected: `47 passed`

Run:

````bash
cd apps/web-console && pnpm build && CI=true pnpm test:e2e
````

Expected: `passed`

Then, in CI (Linux): `rust.yml` on both architectures, `web.yml` (the same console commands and the browser tests), `local-console.yml` (a release `gatewayd` and the browser tests against it), `control-plane.yml` (including the managed test of Task 19 and the capability tests), and `package.yml` (the end-to-end suite on the release build and the cache soak with real memory and file checks). Do not mark the plan done on a macOS run alone: the definition of done of the spec (section 16) names Linux-only checks.

Before release, with the owner: the answers to the rows marked **(ask)** in "Decisions this plan takes by default", the performance run of Task 20 on the reference host, and the 24-hour soak (`cache_soak.py --duration 86400`), recorded as raw results.

## Plan decisions where the spec is silent

- **Admin body handling (Task 15).** The spec fixes the 256-byte limit and the 404 for an unknown route. It does not say what `{"route_id": 5}`, a non-object body or an unknown key do: this plan answers 400 `bad_request` and changes nothing. A `Content-Length` above 256 is refused (413) before the body is read; a declared body that never arrives ends at the existing 5-second head timeout.
- **`/v1/status` shape (P10).** The spec lists `enabled`, `dormant`, `limit_bytes`, `limit_entries`; the plan reports `null` for "no route uses the cache" and uses `max_total_bytes` and `max_entries`, the names of the config. Per-route rows carry the route id and its policy id only.
- **Client conditional requests.** `If-None-Match` and `If-Modified-Since` are on the allow-list; a hit answers 304 to a matching validator (tested). They are not keyed, because a request that carries them gets the same stored answer or a 304 made from it.
- **A 404 or 410** is stored only with `ttl.negative_max_seconds` above 0 and explicit freshness, as the spec says; status 301 and 308 are stored under the same freshness rules.
- **HEAD fills nothing.** A HEAD miss goes upstream as HEAD and stores nothing; only a GET fills.
- **The soak is a separate script (P9)** and the benchmark takes `oha`, the tool `baseline.py` already uses.
- **The janitor sweeps on every tick (one second).** A flush therefore frees its bytes within a tick or two; the spec's "within 10 s of the old generation's drain" holds because the sweep runs after the janitor drops the generation.

## Spec conflicts and open points

1. **A10, A11 and D17 claim bounds the code cannot give.** After the lock age timeout Pingora lets waiters recompete at most twice and then sends each uncached to the upstream (Task 2, V8): a herd is not "capped at three fills" and the upstream can see up to one request per waiting client, never more than without the cache and always bounded by `limits.max_in_flight`. When the first fill is fast, a herd makes one upstream request (tested with 30 clients). The honest criterion is time and held bytes, not a count: a waiter can wait about 3 x `fill_timeout_ms` (`wait_timeout`), the upstream load a herd can cause is bounded by `limits.max_in_flight`, waiters are released together on an oversize or over-budget fill (V3), `gatewayd_cache_fill_bytes` returns to 0, and nothing is stored. Reproduced in Task 2 (V8): with a lock age of 600 ms and an upstream that took 1.5 s, 12 clients caused 12 upstream requests. The plan tests the time and byte bounds.

   Decided by the owner on 2026-12-27: A10/A11/D17. The owner accepted the corrected wording (availability and performance); the spec text is updated to match in the commit that builds this task.
2. **Pingora's documentation of `mark_cacheable` is inverted** (its return value is the opposite of what the comment says); Task 2 pins the real behaviour.
3. **Metric reason sets differ from spec section 10.1** (P5): fewer eviction reasons and derived lock-wait outcomes. **(ask)** only if the owner wants the longer lists; they need Pingora to report what it does not report today.
4. **The last `NOT_ENFORCED` row of spec section 5.3 does not exist** (V12): the request header modifier cannot copy a request value.
5. **Open owner decisions that concern security, scope or compatibility:** P11 (no caller address and no `Origin` upstream on cached requests, D20), P12 (closed header allow-list, D7), P13 (E4a ships with plan box 3 half open, D21), the corrected A10 and A11 (D17), P16 (the admin socket parser accepts a body of at most 256 bytes on one path) and P17 (correlation identifiers are forwarded and not keyed). They are listed with their default in "Owner decisions still open" at the top. Everything else in the P-table is internal.
6. **Not measured, so not claimed:** NFR-12 figures (A14), the 24-hour soak, behaviour on Linux CI, managed hot enablement (V13).
7. **Known simplifications this plan keeps.** The generated TypeScript contract has the `response_cache` policy as an anonymous member of `Policy`, because `gen-types.mjs` is not changed (the console code works with it). A fill's byte budget is returned when its cache key is dropped, not at `finish`, so a slow client keeps up to `max_body_bytes` of the budget for a little longer: conservative, and it only lowers the concurrency of fills. The runtime of the cache is created when a document is prepared (Task 12), so a rejected first document leaves an idle runtime.

## What this plan could not verify

- **Linux and CI.** Every command ran on macOS with a debug build. Nothing ran in GitHub Actions: not the amd64 and arm64 jobs, not `package.yml` with the soak, not `web.yml`, not `local-console.yml`. The Playwright browser tests of `web.yml` were run locally against the final tree and pass. The memory and open-file checks of the soak read `/proc` and were vacuous on macOS.
- **Managed mode (V13).** The managed test of Task 19 needs PostgreSQL 17 and the control plane. It was written against the helpers of that file and not run, so "a managed rollout applies the cache fields without a restart" is expected from reading `restart.rs` and from the standalone reload test, and is not tested. The documentation says so.
- **The Python control-plane suite through `pytest`.** `tests/test_outbox_consumer.py` (the whole file, 41 tests) was run in a virtual environment; the rest of the suite, which needs PostgreSQL (`test_distributor.py` and others), was not. The `python/local-console` test that lists the `/v1/status` keys was edited and not run (it needs that package's environment).
- **Performance (V14).** `cache_hit_miss.py` was only compiled and its missing-tool exit checked: `oha` is not installed. No latency figure exists.
- **Duration.** The longest soak run was well under two minutes, in a debug build; no 24-hour run exists.
- **HTTP/2 with TLS, client disconnects over HTTP/2, and gRPC or WebSocket routes.** The HTTP/2 hit was tested over cleartext only; a disconnect during a fill was tested over HTTP/1 only (V2).
- **Release builds.** Every number and timing in this plan comes from debug builds.
- **The console in a browser.** Unit tests, the type check, `eslint`, `vite build` and the existing Playwright tests pass with the new demo document; no browser test exercises the new policy kind itself.
- **Memory accounting against the real heap (A9).** The store accounts by capacity and a fixed overhead per entry. Task 10 measures that overhead with a counting allocator (about 250 bytes, 320 set) and fails when the accounted size is below the measured heap or more than 10 % above it, for one chunk, many 1-byte chunks and slices of a larger buffer. It was measured in a debug build on macOS; resident memory of the process (page granularity, fragmentation, the allocator in a release build on Linux) was not compared with the accounted bytes, because the soak's memory check reads `/proc`.

## Outline of E4b (not part of this plan)

E4b adds `partition: principal | tenant` once E2 provides identity. It needs: the identity value in the key (`KeyParts.partition` already carries bytes), the authentication policies' canonical settings in the fingerprint (so a subject of another issuer never inherits a partition), removal of the `CAPABILITY_UNAVAILABLE` refusal in `unavailable_capabilities`, the `partition needs an authentication policy` validation (Task 3 does not compile it; E4a refuses every partition other than `none` before it could matter), and the partition and tenant leak tests of plan box 3b: two principals and two tenants, token replay across tenants, a partition value that is a prefix of another, and redaction of the identity in logs, metrics and status. It reuses the store, the hooks and the tests of this plan unchanged.
