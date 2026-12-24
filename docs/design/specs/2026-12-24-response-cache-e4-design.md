# ZAAF Gracia — E4: opt-in local response cache (M2-extension)

Date: 2026-12-24. Status: draft for owner review. Every choice below is written to the recommendation of §14; none is decided until the owner answers. Decisions that need an answer are marked **D1** to **D18**, facts that were not confirmed by reading are marked **V1** to **V13** (§15).
Builds on: `main` at e35ebdd (milestones V1 to V8, C1 to C4, E1, E3; the capability list has 19 names). Reads, as a design only, the E2 spec (`2026-12-24-credentials-e2-design.md`, not merged at the time of writing). Sources: `docs/IMPLEMENTATION_PLAN.md` §1 and §8 (E1, E2, E3, E4, E5, E8), `docs/PRD.md` FR-37 and its neighbours FR-28, FR-29, FR-30, FR-33, FR-38, FR-71, NFR-02, NFR-03, NFR-08, NFR-10, NFR-12, BC-08, `docs/ACCEPTANCE_MATRIX.md` rows FR-37 and NFR-12, `docs/TECHNICAL_DESIGN.md` §18 and §19, `docs/CAPABILITY_GAP_ANALYSIS.md` (row "S1 cache"), `docs/OPERATIONS.md` (Metrics, Access log, Reload, Known limitations), ADR-001, ADR-006, ADR-010, ADR-019, the E1 spec (`2026-12-15-edge-policies-e1-design.md`, §7 request order) and the E3 spec (`2026-12-14-upstream-health-e3-design.md`), `contracts/config/native-v1alpha1.schema.json`, `crates/gateway-config/src/{model,structure,compile,protected,filters,request}.rs`, `crates/gateway-policy/src/decision.rs`, `crates/gateway-runtime/src/{proxy,rewrite,capability,restart,snapshot,generation}.rs`, `crates/gateway-telemetry/src/{observation,metrics}.rs`, `apps/gatewayd/src/{serve,admin,cli}.rs`, `python/control-plane/src/gateway_control/distributor/capabilities.py`, and the sources of Pingora 0.9.1 as read from the local crate registry (`pingora-cache`, `pingora-proxy`, `pingora-core`, `pingora-header-serde`; cited as `crate src/file`).
Scope: one sub-project in two slices (§13). **E4a** is the public cache: the store, the key, the limits, the bypass rules, coalescing, conditional requests, the metrics and log fields, flush and the tests. **E4b** adds identity partitions (`partition: principal | tenant`) and waits for the E2 identity work (§9.2). Shared or distributed stores (BC-08), disk storage, purge by URL, stale serving and the console form are out (§13).

## 1. Purpose and decisions

A gateway node can keep a bounded in-memory copy of selected `GET` responses and answer repeated requests from it, without asking the upstream, **after** every security policy of the route has run. The cache is opt-in per route, local to one node (like local rate limits), and never changes what a client may see: a response is stored only when it is safe to give to any later caller of the same key, and when in doubt it is not stored.

| Decision | Choice |
|---|---|
| Engine | Pingora's cache phases (`request_cache_filter`, `cache_key_callback`, lookup, lock, hit path) with a **gateway-owned bounded in-memory storage**. Pingora's own `MemCache` is documented "for testing only" and has no size bound (§3), so it is not used (D1). |
| Storage tier | Memory only. No disk tier, no Redis, no shared store (ADR-006, BC-08) (D2). |
| Subset | `GET` fills and reads; `HEAD` reads only. Statuses 200, 204, 301, 308 (and 404, 410 only when `negative_max_seconds > 0`). No `Range`, no 206, no streams, no trailers (§7.2). |
| Freshness | Explicit only: `s-maxage`, `max-age`, `Expires − Date`, or the policy's `ttl.default_seconds`; clamped by `ttl.max_seconds`. No heuristic freshness, no stale serving, no `stale-while-revalidate`, no `stale-if-error` (D3, D13). |
| Order | Every route policy (client IP, `ip_access`, CORS decision, authentication, authorization when E2 lands, rate limits) runs in `request_filter` **before** the cache lookup. A hit never skips them (§3, §4.2). |
| Default bypass | A request with `Authorization`, `Proxy-Authorization`, `Cookie`, a credential-like header or a configured API-key header is never looked up and its response never stored (E4a). A response with `Set-Cookie`, `private`, `no-store`, a 4xx/5xx (except opt-in 404/410), `Vary` outside the keyed set, or a stream shape is never stored (D4, D5). |
| Key | `route fingerprint + flush epochs + effective Host + effective path and query (exact bytes) + keyed request headers + partition`. Everything the upstream sees is either keyed, constant for the route, or removed by the gateway (§6). |
| Isolation | The key carries a `partition` component from the first release (constant `none` in E4a). E4b fills it from the validated identity (§6.3, §9.2). |
| Limits | A store (`response_cache_store`: total bytes, entries, in-flight fill bytes) and per-policy limits (body bytes, head bytes, TTL, lock wait) (§5). |
| Coalescing | One fill per key (Pingora cache lock); waiters wait for a **complete** fill, bounded by `lock_wait_ms`, then go to the upstream without caching (D17). |
| Cancellation, oversize | A cancelled or oversize fill stores nothing; the client of an oversize fill still gets the whole response (§7.6). |
| Invalidation | TTL; route fingerprint (any change of what the route sends or stores); an integer `revision` in the policy for managed fleets; admin-socket flush of one route or the whole store. No purge by URL, no `PURGE` method, no invalidation by unsafe methods (D10). |
| Reload | Hot for policies; the store's size is restart-only (D9). Entries of unchanged fingerprints survive reloads. |
| Observability | New metrics (§11.1), optional access-log fields `cache`, `cache_reason`, `cache_age_seconds`, `cache_wait_ms` (schema 1), a `cache` block in `/v1/status` and in `gatewayd explain`. No cache header on responses (D19). |
| Capability | `response_cache` (E4a); `response_cache_partition` (E4b). Older nodes reject the new fields at parse time (§7.10). |

## 2. Requirements traceability and acceptance criteria

Each criterion names what makes it fail. Test names are targets (`tests/integration/test_response_cache.py` unless stated; unit tests are named by module). Numbers marked *proposed* are lab gates to confirm by measurement (NFR-12: no inherited baseline); missing them needs a recorded decision, not a silent relaxation.

| # | Source | Acceptance criterion (fails when…) | Tests |
|---|---|---|---|
| A1 | FR-37 subset; plan E4 box 1 | `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` and `PURGE` are never looked up or stored (entries and `gatewayd_cache_requests_total` unchanged, bypass reason `method`). `GET` fills; `HEAD` hits an existing entry but never fills and reaches the upstream as `HEAD`. A stored status outside {200, 204, 301, 308} (or {404, 410} with `negative_max_seconds > 0`) appears, e.g. a 500, 502, 503, 206, 302 or 429 from the upstream. | `test_only_get_fills_and_head_reads`, `test_unsafe_methods_bypass`, `test_status_allow_list`, `test_head_miss_is_forwarded_as_head` |
| A2 | FR-37 Cache-Control, Expires, Age | `s-maxage` beats `max-age` beats `Expires − Date`; `no-store`, `private`, `no-cache`, `max-age=0`, an invalid or repeated `Expires` store nothing; `ttl.max_seconds` caps the lifetime; a hit carries `Age` equal to the entry's age plus the upstream's `Age` (±1 s); an entry is not served after its freshness ends; a response without explicit freshness is stored only with `ttl.default_seconds`. | `test_freshness_precedence`, `test_uncacheable_directives`, `test_expires_uses_date_not_gateway_clock`, `test_ttl_cap`, `test_age_header_on_hit`, `test_expiry_revalidates_or_refetches`, `test_default_ttl_only_when_configured` |
| A3 | FR-37 conditional, 304 | A request with `If-None-Match` matching the stored `ETag` (weak comparison) or `If-Modified-Since` ≥ `Last-Modified` gets 304 from the cache with no upstream request; non-matching gets 200; `If-Match`, `If-Unmodified-Since` and `If-Range` bypass (reason `precondition`) so the upstream answers 412 or the range. After expiry the gateway revalidates with the stored validators; an upstream 304 refreshes the entry (`revalidated`), a 200 replaces it. A 304 that carries `Set-Cookie` or `private` leaves no servable entry. | `test_if_none_match_hit_is_304`, `test_if_modified_since`, `test_strict_preconditions_bypass`, `test_revalidation_304_refreshes`, `test_revalidation_200_replaces`, `test_revalidation_with_private_304` |
| A4 | FR-37 Vary subset | `Accept-Encoding` and every `vary` header are part of the key whether or not the upstream sends `Vary`; an upstream `Vary` naming a header outside the keyed set, `Vary: *`, `Vary: Cookie` or `Vary: Authorization` stores nothing (`vary_unsupported`); two clients with different `Accept-Language` never receive each other's entry when `accept-language` is in `vary`. | `test_vary_subset`, `test_accept_encoding_always_keyed`, `test_vary_star_and_cookie_not_stored`, `test_vary_origin_on_cors_route` |
| A5 | FR-37 Range; stream bypass | A request with `Range` or `If-Range` is forwarded untouched and its 206 is never stored; a request whose shape is a WebSocket upgrade, gRPC or `Accept: text/event-stream` bypasses; a response with status 101, `Content-Type` `text/event-stream` or `application/grpc*`, a `Trailer` header or no framing is never stored even when the request looked ordinary; SSE and WebSocket tests of `test_streams.py` pass unchanged. | `test_range_bypass`, `test_stream_requests_bypass`, `test_streaming_responses_are_not_stored`, `tests/integration/test_streams.py` and `test_grpc.py` unchanged |
| A6 | FR-37, plan box 2 default bypass | A request with `Authorization`, `Proxy-Authorization`, `Cookie`, a built-in credential-like header (§7.1) or a name in `bypass_request_headers` is never looked up and never fills; a response with `Set-Cookie` (also one added by the route's `response_header_modifier`) is never stored; `private` and `no-store` are never stored. | `test_credentialed_requests_bypass`, `test_set_cookie_response_not_stored`, `test_modifier_added_set_cookie_not_stored`, `test_private_and_no_store` |
| A7 | FR-37, TD §18, plan box 2 | On a hit every policy still runs and decides on **this** request: `ip_access` deny gives 403, an exhausted rate limit gives 429 (the hit costs a token), an expired or missing JWT gives 401, a managed node past its staleness limit gives 503, `max_in_flight` gives 503, CORS headers and `Vary: Origin` are computed for this request's `Origin`, `x-request-id` is this request's. With E2: a revoked credential gives 401 within E2's revocation bound although the entry is still stored. | `test_hit_still_enforces_ip_access`, `test_hit_still_rate_limited`, `test_hit_still_requires_jwt`, `test_hit_gets_this_requests_cors_headers`, `test_hit_after_overload`, `test_hit_on_stale_managed_node` (in `test_cp_outage.py`), E4b: `test_revoked_credential_on_a_cached_url` |
| A8 | FR-37, NFR-12 leak | No response produced for one caller reaches another caller who would not have received it from the upstream: cookie user to anonymous user, `Authorization` user to another, `Set-Cookie` response, `private` response, header-dependent response behind an unkeyed header (the credential-like list and `bypass_request_headers`). E4b: principal A to principal B, tenant A to tenant B, token with scope X to token with scope Y of the same subject, a consumer that changed tenant. | `test_leak_cookie_to_anonymous`, `test_leak_authorization_to_anonymous`, `test_leak_between_credentialed_users`, `test_leak_custom_credential_header`; E4b: `test_partition_principal_isolation`, `test_partition_tenant_isolation`, `test_partition_scope_isolation`, `test_partition_tenant_change` |
| A9 | FR-37 bounds, plan box 1 | The store never exceeds `max_total_bytes` or `max_entries` at any sampling during a run of 100,000 distinct keys; the accounted fill bytes never exceed `max_fill_bytes`; an object above `max_body_bytes` or `max_head_bytes` is not stored; eviction is LRU; `gatewayd_cache_bytes` equals the sum of accounted entry sizes in a unit test; RSS growth with a full store ≤ 1.25 × `max_total_bytes` + `max_fill_bytes` + 16 MiB over the empty baseline (*proposed*). | `test_store_never_exceeds_limits`, `test_fill_budget`, `test_object_size_caps`, `test_eviction_is_lru`, unit `store::accounting`, `test_rss_with_full_store` (soak) |
| A10 | plan box 3 stampede | 1,000 concurrent requests for one cold key (100 KiB object, 200 ms upstream) cause exactly 1 upstream request and all 1,000 receive identical bytes; with the writer's client cancelled at 50 ms, at most 2 upstream requests happen in total and no waiter fails; waiters give up after `lock_wait_ms` and are served from the upstream, uncached; gateway-level `max_in_flight` is the bound of waiters. | `test_stampede_one_upstream_request`, `test_writer_cancelled_waiters_recover`, `test_lock_wait_timeout_goes_upstream`, `test_waiters_hold_in_flight_slots` |
| A11 | plan box 3 cancellation, oversize | A client that disconnects mid-miss leaves no entry, no leaked fill bytes, no held lock; a chunked response of 3 × `max_body_bytes` is delivered completely to its client, nothing is stored, `fill_bytes` returns to 0, and the reason `too_large_streamed` is counted; a response whose `Content-Length` exceeds the cap is not even buffered (`too_large`); a response shorter than its `Content-Length` is not stored (`incomplete`). | `test_client_cancel_mid_fill`, `test_oversize_chunked_still_delivered`, `test_oversize_by_content_length`, `test_truncated_upstream_not_stored` |
| A12 | plan box 3 poisoning | A request with `X-Forwarded-Host`, `X-Forwarded-For`, `X-Forwarded-Proto`, `Forwarded`, `X-Real-IP`, `X-Original-URL` or `X-Rewrite-URL` set to attacker values never changes the entry another client receives (the first four are removed by the gateway, the last two are not keyed and not special-cased, and tests show the echo upstream sees them: the rule that protects is §6.1, not the strip); `X-HTTP-Method-Override`, `X-HTTP-Method`, `X-Method-Override` bypass; `Host` spelling variants, a `Host` that differs from the request authority, query order, percent-encoding case, a trailing slash and a duplicate header line are separate keys or bypasses, never a shared entry; a hostile response head (obs-text, 100 headers, duplicate `Content-Length`, `Content-Length` with `Transfer-Encoding`) is never stored or never misframed. | `test_poisoning_forwarding_headers`, `test_method_override_headers_bypass`, `test_host_variants_are_separate_keys`, `test_query_and_path_variants_are_separate_keys`, `test_duplicate_header_lines_in_key`, `test_hostile_response_heads`, `test_cache_deception_authenticated_path` |
| A13 | plan box 3 stale, invalidation | A reload that changes anything of the fingerprint (§6.4) makes old entries unreachable at once and releases their bytes within 10 s of the old generation's drain; a reload that changes only an unrelated route leaves the entries; a rejected reload changes nothing; `revision` and flush invalidate; a fill that started before a flush is discarded; flush of route A leaves route B. | `test_reload_changes_fingerprint`, `test_reload_unrelated_keeps_entries`, `test_failed_reload_keeps_cache`, `test_revision_invalidates`, `test_flush_route_and_all`, `test_flush_during_fill` |
| A14 | NFR-12 profile | Hit path adds ≤ 100 µs p99 over the same route without the cache, miss path ≤ 150 µs p99, for a 1 KiB object at 1,000 req/s on the NFR-02 rig (*proposed*); a store of 64 MiB at default settings and 10,000 entries needs no more than the figures of A9; a reload sweep or flush of a full store raises request p99 of other routes by at most 2× (no starvation). Reported separately, never added to NFR-02's stage. | `bench/cache_hit_miss` (rig), `test_sweep_does_not_starve_other_routes`, soak with cache traffic (NFR-10) |
| A15 | FR-38, NFR-08 | Every cache metric and field of §10 exists with the stated labels, labels are closed enums or route ids, no key, URL, query, header value, subject, tenant or partition appears in any log, metric, status, event or error; the series count stays ≤ 1024 with 2 × `MAX_SERIES` routes. | `test_cache_metrics_and_log_fields`, `test_cache_redaction_canary`, `crates/gateway-telemetry` cardinality unit |
| A16 | ADR-010, plan "capability gates" | A document with `response_cache_store` or a `response_cache` policy gives, on a node without the capability, `UNKNOWN_FIELD` at `/spec/response_cache_store` or `INVALID_VALUE` at `/spec/policies/{i}/kind`; a managed fleet shows such a node `incompatible`; `check` refuses every invalid value of §5 with the stated code and pointer. | `crates/gateway-config/tests/{parse,compile}.rs`, `tests/integration/test_distribution.py` (capability case), `apps/gatewayd/tests/config_cli.rs` |

## 3. What exists today (read from the code and the crate sources)

Gateway (`main`):

| Fact | Where |
|---|---|
| `request_filter` runs, in order: client IP, staleness gate, admission, header size and dot segments, route match, CORS decision, `ip_access`, preflight, stream and deadline setup, body-size check, route filters (rewrite computed), JWT then rate limits, Lua and Python plugins. Gateway answers (401, 403, 404, 413, 429, 503) are written there and end the request. | `crates/gateway-runtime/src/proxy.rs` `request_filter`; E1 spec §7 |
| The gateway does not use `session.cache`, the Pingora compression modules or the `pingora/cache` feature; `pingora` is built with `openssl` and `proxy` only. `pingora-cache` is already compiled as a dependency of `pingora-proxy`. | `Cargo.toml`, `Cargo.lock`, grep of `crates` and `apps` |
| The request the upstream sees is built later, in `upstream_request_filter`: `sanitize_forwarding_headers` removes `forwarded`, `x-forwarded-for`, `x-forwarded-host`, `x-forwarded-proto`, `x-real-ip` and sets `x-forwarded-for` to the resolved client; the route's request header modifier and URL rewrite, the Lua and Python header mutations and `x-request-id` follow. The effective path, query and host are computed once in `request_filter` (`ctx.rewrite`). | `proxy.rs` `upstream_request_filter`, `shape_upstream_request`; `rewrite.rs`; `gateway-config/src/filters.rs` `Effective` |
| The route's response header modifier runs in `upstream_response_filter`, before anything else sees the head; CORS headers and `x-request-id` are added in `response_filter`. | `proxy.rs` |
| A request is a stream when it asks for a WebSocket upgrade, has `Content-Type: application/grpc*` or `Accept: text/event-stream` (`ctx.stream`); streams are exempt from the total deadline. | `proxy.rs` `is_stream_request` |
| `Identity` is `{policy_id, subject}` from the JWT policy; `Authorization` is forwarded to the upstream. Plugins may set upstream request headers. | `gateway-policy/src/decision.rs`; `proxy.rs`; `plugin_step.rs` |
| `CAPABILITIES` has 19 names; `unavailable_capabilities` is an empty refusal seam kept for the next capability; `restart_required` compares listeners, the admin socket path and the metrics address. | `apps/gatewayd/src/serve.rs`; `capability.rs`; `restart.rs` |
| The admin socket serves `GET /v1/status` and `POST /v1/reload` over a Unix socket with socket-permission checks. Metrics use one shared 1024-series budget with `_other` overflow and `retain_*` pruning after drained generations. | `apps/gatewayd/src/admin.rs`; `gateway-telemetry/src/metrics.rs` |

Pingora 0.9.1 (read, not run):

| # | Fact | Source |
|---|---|---|
| P1 | `request_filter` returns before `proxy_cache`; a hit is returned from `process_request` before `proxy_upstream_filter`, `upstream_peer` and every upstream callback. So on a hit nothing in `request_filter` is skipped, and `upstream_peer`, `upstream_request_filter`, `upstream_response_filter` and E3's passive outcome do not run. | `pingora-proxy src/lib.rs` `process_request` |
| P2 | On a hit Pingora runs `cache_not_modified_filter`, `range_header_filter`, **`response_filter`** and, per chunk, **`response_body_filter`**; so CORS, `x-request-id`, the deadline check and the drain check (`generation_drained`) apply to hits. It inserts `Age` (from `CacheMeta::age`) and, when the stored head has no `Content-Length`, a `Transfer-Encoding: chunked` header. | `src/proxy_cache.rs` `proxy_cache_hit`, `cache_hit_header` |
| P3 | On a miss, `upstream_response_filter` runs **before** `cache_http_task` (H1: `h1_response_filter`; H2 and custom likewise). The stored head is the head after the route's response header modifier. `response_cache_filter` is called with that head. | `src/proxy_h1.rs`, `proxy_h2.rs`, `proxy_cache.rs` |
| P4 | `ProxyHttp` defaults are deny-by-default for caching: `request_cache_filter` does nothing, `response_cache_filter` returns `Uncacheable("default")`, `cache_key_callback` panics, `cache_vary_filter` returns none (no variance), `should_serve_stale` is true only for upstream errors and only if the stored meta allows it, `allow_spawning_subrequest` is false. | `src/proxy_trait.rs` |
| P5 | `pingora-cache`'s only storage is `MemCache`: "Hash map based in memory cache. For testing only, not for production use", an unbounded `HashMap`. `HttpCache::enable` takes `&'static` storage, optional eviction manager, predictor and cache lock. | `pingora-cache src/memory.rs`, `src/lib.rs` |
| P6 | `Storage`, `HandleHit`, `HandleMiss` are public traits; `support_streaming_partial_write` defaults to false. Eviction managers (`simple_lru::Manager::new_with_watermark(limit, items)`) are byte and item bounded and return victims for the storage to purge. | `src/storage.rs`, `src/eviction/` |
| P7 | `filters::resp_cacheable` stores nothing for `private` or `no-store`, treats `no-cache` as always stale, takes `s-maxage` over `max-age` over `Expires` (as an absolute time, not `Expires − Date`) over the status default, and refuses authorized requests unless `public`, `s-maxage` or `must-revalidate`. It does not look at `Set-Cookie`, `Vary` or framing. | `src/filters.rs`, `src/cache_control.rs` |
| P8 | With the cache enabled, the request sent upstream is changed by `filters::upstream::request_filter` **before** the gateway's `upstream_request_filter`: `HEAD` becomes `GET`, `If-Match`, `If-None-Match`, `If-Modified-Since`, `If-Unmodified-Since`, `If-If-Range` and `Range` are removed, and on revalidation the stored validators are added. | `src/filters.rs`, `pingora-proxy src/proxy_h1.rs` |
| P9 | The cache lock coalesces readers behind one writer; readers get `Done`, `TransientError`, `GiveUp`, `Abandoned`, `WaitTimeout` or `AgeTimeout`; `WaitTimeout` and `GiveUp` send the request upstream with the cache disabled. The writer's age timeout is store-wide; the reader's wait timeout can be overridden per request. The lock has no cap on the number of waiters. | `pingora-cache src/lock.rs`; `pingora-proxy src/proxy_cache.rs` `handle_lock_wait_outcome` |
| P10 | A chunked response that exceeds `set_max_file_size_bytes` makes `cache_http_task` return `ERR_RESPONSE_TOO_LARGE`; when the storage does not stream partial writes the error is logged and the response continues to the client (`serve_from_cache.is_miss_body()` is false); a known `Content-Length` over the cap disables caching before any body is read. | `pingora-proxy src/proxy_cache.rs`, `src/proxy_h1.rs` (`h1_response_filter`) |
| P11 | When the storage does not stream partial writes, a downstream error during a miss is **not** ignored (`wait_for_cache_fill` is false): the exchange ends with the error and the upstream read stops. | `pingora-proxy src/proxy_h1.rs` (`tokio::select` on the downstream body) |
| P12 | `revalidate_merge_header` merges only `cache-control`, `expires`, `cache-tag`, `cdn-cache-control` and `etag` from a 304 and ignores a changed `Vary`; `response_cache_filter` is run again on the merged head. | `pingora-cache src/lib.rs`, `pingora-proxy src/proxy_cache.rs` |
| P13 | `CacheMeta` has `epoch_override` (reference for age) and `fresh_until` as an absolute `SystemTime`; freshness uses `SystemTime::now()`. Serialised meta is limited by `pingora-header-serde` (128 KiB buffer, 256 headers). | `src/meta.rs`; `pingora-header-serde src/lib.rs` |

## 4. Architecture

### 4.1 Components

- **`response_cache` policy** (config): a route binds at most one through `policy_ids`, like `cors`. Compiled into `CompiledRoute.cache: Option<Arc<CompiledCache>>` with every default resolved.
- **`response_cache_store`** (config, top level of `spec`): sizing of the one process-wide store. The store is allocated once at startup, when the first configuration has the object, and lives for the process (Pingora needs `&'static` storage). It is a startup resource like a listener (§7.9).
- **`ResponseCacheStore`** (`crates/gateway-runtime/src/cache/store.rs`): implements `pingora_cache::Storage` with sharded maps from the 128-bit key hash to entries; an entry holds the serialised `CacheMeta`, the body as a list of `Bytes` chunks (no copy on hit), a second 128-bit verifier hash of the framed key, the route fingerprint and the epochs it was filled under, and its accounted size. Eviction uses Pingora's `simple_lru::Manager` with the byte limit and an item watermark (V10). It does not support streaming partial writes (D17).
- **Fill budget**: a counter of the bytes held by fills in progress (heads and body chunks received but not committed), bounded by `max_fill_bytes`.
- **Route state** (`cache/route.rs`): per bound route, the fingerprint (§6.4), a shared flush epoch (`Arc<AtomicU64>`), and the parameters. Carried over by a reload when the fingerprint is unchanged, like E3's endpoint state; dropped, with a sweep request, when the last generation holding it is dropped on the janitor thread.
- **`ProxyHttp` hooks** in `proxy.rs`: `request_cache_filter` (eligibility and `enable`), `cache_key_callback`, `cache_miss` (HEAD stays read-only), `cache_hit_filter` (HEAD on a stale entry is a miss; defence-in-depth check of the verifier), `response_cache_filter` (admission), `should_serve_stale` (always false), `logging` (reads `session.cache.phase()`). `cache_vary_filter` stays unimplemented: the keyed headers make Pingora's secondary variance slots unnecessary.
- **Admin**: `POST /v1/cache/flush` on the admin socket (§7.8). **Telemetry**: §10. **Explain**: `gatewayd explain` gets a `cache` block from the same pure eligibility function.

### 4.2 Request order (E1 §7 extended)

| # | Step | Callback | Outcome |
|---|---|---|---|
| 1 to 10 | Client IP, staleness gate, admission, route match, CORS decision, `ip_access`, preflight, stream/deadline, body limit, filters, JWT/authorization and rate limits, plugins (refused on cached routes, §5.3) | `request_filter` | unchanged; any refusal ends the request before the cache |
| 11 | Eligibility (§8.1); enable the cache and record the bypass reason | `request_cache_filter` (sync) | not eligible: the request proceeds as today, with no cache cost |
| 12 | Key (§7) | `cache_key_callback` (sync) | a key error disables the cache for this request |
| 13 | Lookup, wait on the fill lock, hit or miss | Pingora `proxy_cache` | hit: steps 14 to 15; miss: step 16 |
| 14 | Hit: conditional answer (304) or full response; `Age`; CORS headers; `x-request-id`; deadline and drain checks per chunk | Pingora hit path with `response_filter`, `response_body_filter` | no `upstream_peer`, no E3 outcome |
| 15 | Hit access log: `backend_id` and `upstream` null, `upstream_status` null, `cache: "hit"` | `logging` | |
| 16 | Miss: E3 pick; Pingora strips `If-*` and `Range` and sends `GET`; the gateway's upstream request shape; response head; route response modifier; admission; body written to the fill; commit at the end | `upstream_peer`, `upstream_request_filter`, `upstream_response_filter`, `response_cache_filter`, body tasks | stored or not, with a closed reason |

The lookup for a key whose last answer was uncacheable is skipped by a bounded predictor of uncacheable keys (16 shards, `max_entries` in total), so no request queues behind a fill that will not be stored. A later cacheable answer clears the mark (V9).

## 5. Configuration schema and validation

### 5.1 `spec.response_cache_store` (optional)

```json
"response_cache_store": { "max_total_bytes": 67108864, "max_entries": 10000,
                          "max_fill_bytes": 16777216, "fill_timeout_ms": 10000 }
```

| Field | Type | Min | Max | Default | Meaning |
|---|---|---|---|---|---|
| `max_total_bytes` | integer | 1048576 | 17179869184 | 67108864 | Hard cap on the accounted size of all stored entries (§7.7). |
| `max_entries` | integer | 16 | 10000000 | 10000 | Hard cap on stored entries; also sizes the uncacheable-key predictor. |
| `max_fill_bytes` | integer | 65536 | `max_total_bytes` | `min(16 MiB, max_total_bytes)` | Cap on the bytes held by fills in progress, all keys together. |
| `fill_timeout_ms` | integer | 1000 | 60000 | 10000 | Longest a fill may hold the lock of a key before waiters may compete again (Pingora's lock age timeout). |

### 5.2 Policy `response_cache`

```json
{ "id": "catalog-cache", "kind": "response_cache",
  "ttl": { "default_seconds": 60, "max_seconds": 300, "negative_max_seconds": 0 },
  "max_body_bytes": 1048576, "max_head_bytes": 16384,
  "vary": ["accept-language"], "bypass_request_headers": ["x-auth-token"],
  "lock_wait_ms": 2000, "revision": 0, "partition": "none" }
```

| Field | Type | Min | Max | Default | Meaning |
|---|---|---|---|---|---|
| `ttl.default_seconds` | integer | 1 | 86400 | absent | Lifetime for a cacheable-status response with no explicit freshness. Absent: such a response is not stored (D13). Never overrides `no-store`, `private`, `no-cache` or `max-age=0`. |
| `ttl.max_seconds` | integer | 1 | 86400 | 300 | Cap on any lifetime, explicit or default. Must be `>= default_seconds`. |
| `ttl.negative_max_seconds` | integer | 0 | 3600 | 0 | Cap on the lifetime of a 404 or 410; 0 means these are not stored (D14). Needs explicit freshness or `default_seconds`. |
| `max_body_bytes` | integer | 1 | 67108864 | 1048576 | Largest response body stored. |
| `max_head_bytes` | integer | 1024 | 65536 | 16384 | Largest stored response head (serialised status line and headers). |
| `vary` | array of header names | 0 | 8 | `[]` | Request headers that are always part of the key (§6.1), whether or not the upstream sends `Vary`. `accept-encoding` is always keyed and need not be listed. |
| `bypass_request_headers` | array of header names | 0 | 16 | `[]` | Request headers whose presence bypasses the cache, in addition to the built-in list (§7.1). |
| `lock_wait_ms` | integer | 100 | 30000 | 2000 | Longest a request waits behind another fill of its key. Must not exceed `timeouts.total_ms` (or a bound route's `total_timeout_ms`) when that is non-zero. |
| `revision` | integer | 0 | 2147483647 | 0 | Part of the route fingerprint: raising it invalidates the route's entries on every node after the rollout (§7.8). |
| `partition` | `none`, `principal`, `tenant` | | | `none` | E4a accepts `none` only; the others are E4b (§6.3). |

The **object size** of an entry is `body + head + 512` bytes (the fixed 512 covers the key, the maps and the metadata). The largest possible object, `max_body_bytes + max_head_bytes + 512`, is the "max object bytes" of the plan.

### 5.3 Validation

Messages never echo values. Pointers are absolute. Range, length and token checks live in `structure.rs` (so the console's Ajv check and Rust agree); cross-field and cross-object checks live in `compile.rs`, as `jwks_url` and E3's `timeout_ms` do. The new objects use `additionalProperties: false`; defaults are applied by `compile_config` and written as `default` annotations in the schema.

| Case | Code | Pointer | Message |
|---|---|---|---|
| Unknown key anywhere | `UNKNOWN_FIELD` | the key | existing parser message |
| Wrong JSON type, unknown `partition` | `INVALID_VALUE` | the field | existing parser message |
| Integer out of range | `SCHEMA_VIOLATION` | the field | `must be between {min} and {max}` |
| `ttl.default_seconds > ttl.max_seconds` | `INVALID_VALUE` | `/spec/policies/{i}/ttl/default_seconds` | `default_seconds must not exceed max_seconds` |
| `negative_max_seconds > max_seconds` | `INVALID_VALUE` | `/spec/policies/{i}/ttl/negative_max_seconds` | `negative_max_seconds must not exceed max_seconds` |
| Largest object above a quarter of the store | `INVALID_VALUE` | `/spec/policies/{i}/max_body_bytes` | `an object must not exceed a quarter of response_cache_store.max_total_bytes` |
| `vary` or `bypass_request_headers` entry that is not a lowercase token of at most 128 bytes, or is repeated | `SCHEMA_VIOLATION` | the entry | existing header-name message |
| `vary` entry that the cache decides on itself: `authorization`, `proxy-authorization`, `cookie`, `host`, `range`, `if-*`, `content-length`, `transfer-encoding`, `connection`, `forwarded`, `x-forwarded-*`, `x-real-ip`, `x-request-id`, `x-zaaf-auth*`, the configured API-key headers | `INVALID_VALUE` | the entry | `is decided by the cache and cannot be keyed` (uses `protected.rs`) |
| `lock_wait_ms` above the effective total timeout | `INVALID_VALUE` | `/spec/policies/{i}/lock_wait_ms` | `lock_wait_ms must not exceed the total timeout of a route that binds it` |
| `max_fill_bytes > max_total_bytes` | `INVALID_VALUE` | `/spec/response_cache_store/max_fill_bytes` | `max_fill_bytes must not exceed max_total_bytes` |
| A route binds `response_cache` but `spec.response_cache_store` is absent | `MISSING_DEPENDENCY` | the route's `policy_ids` entry | `response_cache needs spec.response_cache_store` |
| `partition` other than `none` on a route with no authentication policy | `MISSING_DEPENDENCY` | `/spec/policies/{i}/partition` | `partition needs an authentication policy on the route` |
| Two `response_cache` policies on one route | `CONFLICTING_POLICIES` | the route's `policy_ids` | `a route can bind at most one response_cache policy` |
| A route that binds `response_cache` also binds plugins (D11) | `CONFLICTING_PLUGINS` | the route's `plugin_ids` | `a route with response_cache cannot bind plugins` |
| `partition` other than `none` on a build without the E2 identity capability | `CAPABILITY_UNAVAILABLE` | `/spec/policies/{i}/partition` | `this build cannot partition the cache by identity` (the `unavailable_capabilities` seam) |
| Store present, no route binds a policy | `NOT_ENFORCED` (warning) | `/spec/response_cache_store` | `the store is not allocated because no route binds response_cache` |
| Route binds the policy but none of its methods can match `GET` or `HEAD` | `NOT_ENFORCED` (warning) | the route | `response_cache never applies: the route does not match GET or HEAD` |
| Route binds an authentication policy and `partition` is `none` | `NOT_ENFORCED` (warning) | `/spec/policies/{i}/partition` | `requests that carry credentials bypass the cache while partition is none` |

## 6. Cache key and the unkeyed-input rule

### 6.1 The rule

**Every input of the upstream request is keyed, constant for the route, or removed by the gateway; and every input the upstream is told about the caller is covered by the partition.** The cache is wrong exactly where this rule is broken, so the key is built from what the upstream will actually see, not from what the client sent.

| Upstream-visible input | Treatment |
|---|---|
| Method | `GET`; a `HEAD` hit uses the `GET` entry. Other methods never reach the cache. |
| Effective path and query | The exact bytes of the target after the route's URL rewrite and query modifier (`ctx.rewrite`, else the request target), never decoded, never reordered, never normalised. `/a/`, `/a`, `?x=1&y=2`, `?y=2&x=1` and `%2f` versus `%2F` are different keys (D15). Dot segments are already refused with 400. |
| `Host` | The `Host` the upstream will receive: the rewrite's hostname, else the request's `Host` (or the authority of an absolute-form target), verbatim. A request whose `Host` header differs from its authority bypasses (`host_mismatch`). Routing normalises the host (lowercase, no port) and only matches configured hostnames, so the number of spellings an attacker can add is bounded by the LRU, not by an unbounded namespace. |
| Route | The fingerprint (§6.4) covers the route id, its backends, filters and cache settings, so two routes never share an entry even for the same URL. |
| `Accept-Encoding` | Always keyed, as the sorted set of accepted codings among `br`, `deflate`, `gzip`, `zstd` (a `q=0` coding is excluded; `*` is its own class; unknown tokens are ignored; more than 16 tokens bypass). The gateway does not transcode, so a stored encoding is served only to clients that accept it. |
| Headers in `vary` | Always keyed: all lines in order joined with `, `, surrounding whitespace trimmed, case kept; the effective value after the route's request header modifier (so a header the modifier sets or removes is keyed as the upstream sees it). A value above 256 bytes bypasses (`vary_value_too_long`). |
| Other request headers | Forwarded as today and **not** keyed. The upstream's `Vary` must name only keyed headers (§6.1); the built-in credential-like list and `bypass_request_headers` bypass; everything else is trusted to be irrelevant, and that is the residual risk the operator accepts by caching a route (§13, D7). |
| `x-forwarded-for` | Set by the gateway to the resolved client IP on a miss. An upstream that varies its answer by client address must not be cached (documented; a risk, not a key component). |
| `Forwarded`, `X-Forwarded-Host/-Proto`, `X-Real-IP` | Removed by the gateway before the upstream sees them (`sanitize_forwarding_headers`); never read by the cache. |
| `Origin` | Not forwarded as a decision input: the gateway owns CORS (E1). Upstream `Vary: Origin` is accepted on a route that binds `cors` and unsupported elsewhere unless `origin` is in `vary`. |
| Request body | A cached request has none: any `Content-Length` above 0 or `Transfer-Encoding` bypasses (`request_body`). |
| `x-request-id` | Per request; never stored (removed from the stored head, set again on every response). |
| Method-override headers | `x-http-method-override`, `x-http-method`, `x-method-override` bypass (`method_override`); an upstream that honours them could answer a `GET` with the result of another method. |
| Caller identity | `partition` (§6.3). In E4a the caller carries no identity into the key because a request with credentials bypasses. |

### 6.2 Key construction

`primary` is hashed (Pingora's `CacheKey::new(primary, "")`, 128-bit) from length-prefixed fields (u32 big-endian length, then bytes), so no two field splits give the same bytes (the crate's own note on key framing): `"zgc1"`, fingerprint (16 bytes), route flush epoch (u64), store flush epoch (u64), effective `Host`, effective target, `Accept-Encoding` class, each `vary` header as `name NUL value`, partition bytes. `variance` is unused. The entry stores a second 128-bit hash of the same bytes under a different salt (the verifier); a lookup whose verifier differs is a miss (`gatewayd_cache_verifier_mismatch_total` rises; it should stay 0). The primary bytes are never stored, logged or exposed.

### 6.3 Partitions (E4b)

`partition` bytes are `0x00` for `none` (E4a: every cached request is anonymous). In E4b they are `0x01 || len || policy id || method-qualified principal` for `principal` and `0x02 || len || tenant` for `tenant`, always from the validated identity of this request (never from a header or an unverified claim; E2 strips `x-zaaf-auth*` before anything reads headers). A partitioned route is valid only when everything the upstream is told about the caller is covered, otherwise the policy is refused at `check`:

- the credential is not forwarded to the upstream (E2's `forward_credential: false` for the route's authentication policies), because an upstream that reads the token itself can vary on claims the partition does not contain; and
- identity headers are not forwarded (`identity.forward: false`), or their values are hashed into the partition bytes (`principal` only), because scopes and roles can differ per token for one subject.

In E4b, a response to a credentialed request is stored only when the upstream marks it shareable within that partition: `Cache-Control: public` or `s-maxage` (RFC 9111 §3.5); `private` is never stored (D4).

### 6.4 Route fingerprint and epochs

The fingerprint is a 128-bit hash of, in this order: a format tag; the route id; for each backend reference its id, protocol, endpoints as written, `tls` block and `ca_file` path; the route's `filters` (canonical form); the `response_cache` policy (every field except `lock_wait_ms`); when `partition` is not `none`, the canonical settings of every bound authentication policy (a JWT policy's issuer, audience and JWKS URL, so that a subject of another issuer never inherits a partition). It excludes weights, health, listeners, hostnames, other policies, `ip_access`, CORS, and rate limits (they run on every request and do not shape the stored response). The route flush epoch changes on `POST /v1/cache/flush`; the store flush epoch on a whole-store flush.

## 7. Runtime behaviour

### 7.1 Eligibility (bypass) — `request_cache_filter`

A pure function of the request, the route and the policy; the first rule that applies gives the reason. Order matters for the log, not for the outcome.

| Reason | Rule |
|---|---|
| `method` | not `GET` or `HEAD` |
| `stream` | `ctx.stream` (WebSocket upgrade, gRPC content type, `Accept: text/event-stream`) |
| `request_body` | `Content-Length` > 0 or `Transfer-Encoding` present |
| `range` | `Range` or `If-Range` present |
| `precondition` | `If-Match` or `If-Unmodified-Since` present (`If-None-Match` and `If-Modified-Since` are answered by the cache) |
| `request_no_store` | the request's `Cache-Control` has `no-store` (D12) |
| `authorization`, `cookie` | `Authorization` or `Proxy-Authorization`; `Cookie` or `Cookie2` (D5) |
| `credentials` | a built-in credential-like name: `x-api-key`, `api-key`, `apikey`, `x-auth-token`, `x-access-token`, `x-token`, `x-csrf-token`, `x-xsrf-token`, any name ending in `-token`, `-key` or `-secret`, any name starting with `x-auth` or `x-zaaf-auth`; the route's configured API-key header (E2); any name in `bypass_request_headers` |
| `method_override` | the three override headers of §6.1 |
| `host_mismatch` | `Host` differs from the request authority |
| `vary_value_too_long`, `accept_encoding` | a keyed value above its bound (§6.1) |
| `partition_unavailable` | E4b: `partition` is not `none` and the request carries no validated identity |

Request `Cache-Control: no-cache`, `max-age=0` and `Pragma: no-cache` are **ignored**: honouring them would let any client force every request upstream (D12). The cache is an operator's performance setting, not a client's.

### 7.2 Admission — `response_cache_filter`

Runs on the head after the route's response header modifier (P3), so an operator can steer storage with that modifier (for example set `cache-control: public, max-age=60`). The first failing rule gives the closed `cache_reason` of the log:

| Reason | Rule |
|---|---|
| `status` | status not in {200, 204, 301, 308} or, with `negative_max_seconds > 0`, {404, 410} (206 never, 304 is a revalidation answer, not stored) |
| `set_cookie` | any `Set-Cookie` |
| `no_store`, `private` | those directives (field-qualified `private="…"` counts as `private`) |
| `zero_ttl` | `no-cache`, `max-age=0`, `s-maxage=0`, a lifetime of 0 after the clamp, an invalid or repeated `Expires` |
| `no_ttl` | no explicit freshness and no `ttl.default_seconds` |
| `vary_star`, `vary_unsupported` | `Vary: *`; a `Vary` name outside {`accept-encoding`} ∪ `vary` (plus `origin` on a route that binds `cors`), any `Vary` that names `cookie` or `authorization` |
| `streaming_response` | status 101, `Content-Type` `text/event-stream` or `application/grpc*`, a `Trailer` header |
| `content_range` | `Content-Range` present (a 200 must not carry one) |
| `unframed` | neither `Content-Length` nor chunked framing on HTTP/1.1 (a close-delimited body cannot prove it is complete); HTTP/2 upstream bodies are accepted |
| `ambiguous_framing` | `Content-Length` with `Transfer-Encoding`, more than one distinct `Content-Length` |
| `upstream_age` | an `Age` that does not parse |
| `head_too_large` | serialised head above `max_head_bytes` or more than 128 headers |
| `too_large` | `Content-Length` above `max_body_bytes` |
| `authenticated_not_public` | E4b: the request carried a validated identity and the response is not `public` or `s-maxage` |

A stored head has `x-request-id`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `transfer-encoding`, `upgrade` and `age` removed (`age` is carried as the entry's reference epoch instead, V5); `Date`, `ETag`, `Last-Modified`, `Content-Type`, `Content-Encoding`, `Vary`, `Cache-Control`, `Expires`, `Location` and the rest stay as the upstream sent them. A stored value is a typed header value, so it cannot contain CR or LF; the round trip through the meta serialisation is tested with hostile values (V11).

### 7.3 Freshness

`lifetime` is `s-maxage` (the cache is shared), else `max-age`, else `Expires − Date` (both must parse; a missing `Date` makes `Expires` unusable), else `ttl.default_seconds`; then `min(lifetime − upstream Age, ttl.max_seconds)` (for 404 and 410 also `negative_max_seconds`). `must-revalidate`, `proxy-revalidate`, `immutable`, `stale-*` and extensions are accepted and have no effect, because stale entries are never served. `CDN-Cache-Control`, `Surrogate-Control` and `Cache-Tag` are ignored. A hit sends `Age` = seconds since the entry's reference epoch (storage time minus the upstream's `Age`). Pingora reads the wall clock, so a clock step shifts freshness by the step; `ttl.max_seconds` bounds the damage and §13 lists it as a risk.

### 7.4 Conditional requests, `HEAD`, `Range`, revalidation

- `If-None-Match` is compared weakly against the stored `ETag` (and `*` matches); with no `If-None-Match`, `If-Modified-Since` ≥ `Last-Modified` matches. A match is a 304 built from the stored head without `Content-Length`, `Content-Type`, `Content-Encoding`, `Transfer-Encoding` and `Accept-Ranges`; only stored 200s are answered 304 (P2, `pingora-core conditional_filter`). `If-Match`, `If-Unmodified-Since` and `If-Range` bypass so the upstream decides.
- On a miss the cache fetches the whole resource with the client's conditional headers and `Range` removed by Pingora (P8), stores the 200, then answers this client's condition from it.
- `HEAD` hits a fresh entry and is answered without a body. A `HEAD` miss or a `HEAD` on an expired entry is forwarded **as `HEAD`**, with the cache disabled for that request (`cache_miss` and `cache_hit_filter` hooks, V4), so a `HEAD` never costs the upstream a full `GET` and never fills the cache (D6).
- An expired entry with a validator is revalidated by the first request (one upstream request carries `If-None-Match` or `If-Modified-Since`); an upstream 304 refreshes it (`cache: "revalidated"`); a 200 replaces it (`expired`). Other requests for the key wait on the lock like any miss. If the revalidation fails (502, 503, timeout) the failure is returned as today and nothing stale is served (D3).

### 7.5 Coalescing and stampede control

The cache lock gives one writer per key. A reader waits at most `lock_wait_ms`, then proceeds upstream with the cache disabled for that request (`cache_reason: lock_timeout`, `gatewayd_cache_lock_waits_total{outcome="timeout"}`); a writer that finds its response uncacheable releases every reader at once (`give_up`), and the predictor stops later requests from queueing behind that key. A writer older than `fill_timeout_ms` lets waiters recompete. Waiters hold their `max_in_flight` slots while they wait, so a flash crowd on a cold key is bounded by `limits.max_in_flight` and `lock_wait_ms`, not by the cache (V8); this is why the lock wait must stay below the total timeout. Waiters are all of the same key, hence the same partition, route fingerprint and keyed headers: they receive a response that was a valid answer for their own request.

### 7.6 Cancellation and oversize while streaming

- The cache does not stream partial fills: a request's response is written to the client as it arrives and to the fill in parallel; readers of the same key see the entry only after commit (D17).
- A client that disconnects during a miss ends the exchange (P11): the upstream read stops, the fill is dropped without commit (no entry, bytes released, lock released with a transient outcome), and one of the waiters becomes the writer. A fill is never completed on behalf of a client that has gone: this bounds the work a cancelling client can cause to what a normal request costs. (V2)
- A response above `max_body_bytes` is detected by `Content-Length` before any byte is buffered, or, when chunked, as soon as the running count passes the cap: the fill is discarded, `fill_bytes` is released, the predictor marks the key, and the client keeps receiving the response untouched (P10, V3). Memory held for such a response never exceeds `max_body_bytes` plus one chunk.
- A fill whose reserved bytes would push the fills in progress over `max_fill_bytes` is abandoned the same way (`fill_budget`); the client is not affected.
- A fill is committed only when the body is complete and, with a `Content-Length`, its length equals the bytes received; otherwise the fill is dropped (`incomplete`). The commit is the single point where bytes move from the fill budget to the store; if it would exceed `max_total_bytes` or `max_entries`, the LRU victims are removed first. If the epochs captured at lookup differ from the current ones (a flush happened during the fill), the commit is refused (`flushed`).

### 7.7 Limits, memory accounting and eviction

- **Accounting.** An entry costs `body bytes + serialised head bytes + 512`. The store holds one atomic total; commit adds and eviction subtracts exactly the entry's recorded cost. Expired entries count until they are evicted or swept. The fill budget is separate and counts bytes per chunk when they arrive. The uncacheable-key predictor costs 64 bytes per slot and is bounded at `max_entries` slots (included in the soak check of A9).
- **Eviction.** Least recently used by Pingora's `simple_lru::Manager` (limit `max_total_bytes`, item watermark `max_entries`). Victims returned by an admit are purged from the store before the commit returns. Eviction is global across routes (D18): one route with a flood of distinct keys can evict another's entries; this is documented and measured (`gatewayd_cache_evictions_total{reason}`), and the answer to it is a bigger store or `bypass_request_headers`, not per-route budgets in E4.
- **Concurrency.** The store's maps are sharded (64 shards); no lock is held across an `.await`, a body copy or a metric call. Sweeps (below) run on the janitor and take at most 256 entries per lock hold.
- **What is not counted.** Allocator slack and `Bytes` chunk overhead are not counted; the RSS check of A9 includes a 1.25 factor for them.

### 7.8 Invalidation

1. **TTL** (always).
2. **Route fingerprint** (§6.4): any change of what the route sends upstream, how it stores, or whom a subject belongs to makes the old entries unreachable at once, because the key changes. They are removed by a sweep on the janitor once no live generation holds that fingerprint (a draining generation can still serve its own entries); the sweep is O(entries), chunked, and does not run on a worker.
3. **`revision`**: an integer in the policy; raising it changes the fingerprint on every node after the rollout. This is the invalidation that works across a managed fleet without a per-node call.
4. **Flush**: `POST /v1/cache/flush` on the admin socket, body `{}` or `{"route_id":"orders"}` (at most 256 bytes, same trust as `POST /v1/reload`: Unix socket, mode and peer checks). It bumps the route's (or the store's) epoch, so entries become unreachable immediately, and then sweeps. Reply `{"flushed_entries":N,"flushed_bytes":B,"route_id":…}` counted at the time of the epoch change. Allowed in managed mode (it changes no configuration; `POST /v1/reload` stays 409 there). Per node only: a fleet is flushed through `revision`.
5. **Not in E4**: purge by URL or tag, a `PURGE` method on listeners (it is a method outside the subset and bypasses), invalidation by a successful unsafe request to the same URL (RFC 9111 §4.4), cluster-wide purge fan-out (D10). Writes through the gateway therefore do not invalidate; the operator chooses `ttl.max_seconds` accordingly.

### 7.9 Reload and restart

- Hot: every `response_cache` policy field, `vary`, `revision`, the route's binding. A reload prepares the new state without touching the store or registering any fingerprint; only the published generation registers its fingerprints (a rejected reload changes nothing, like E3's probes). A reload that changes nothing of a route's fingerprint keeps its entries and its flush epoch; a changed fingerprint gets a new epoch and its old entries are swept after drain. A failed fill of the old generation never publishes into a fingerprint no generation holds.
- Restart-only: `spec.response_cache_store` (adding, removing or changing it) is refused with `RESTART_REQUIRED` at `/spec/response_cache_store` by `restart_required` and `restart_required_managed`, because the store is `'static` and sized once (D9). A reload that binds the first `response_cache` policy while no store exists is refused with `MISSING_DEPENDENCY`.
- In-flight requests keep their pinned generation: a hit on a draining generation is served under that generation's fingerprint; after the 60 s drain deadline the next chunk fails with `generation_drained` as for any response.
- Managed mode: the same snapshot path. A snapshot that changes the store is a listener-class change (V13).

### 7.10 Capabilities and older nodes

`CAPABILITIES` gains `response_cache` (E4a) and `response_cache_partition` (E4b). `capabilities.py` derives `required_capabilities`: `response_cache` when `/spec/response_cache_store` is an object or any `/spec/policies/*/kind` is `response_cache`; `response_cache_partition` when such a policy has `partition` other than `none`. `NAMES` and `fake_node.py` gain both. An older node rejects the document at parse time (`UNKNOWN_FIELD`, `INVALID_VALUE`), so it never runs a route without the cache's bypass rules; a mixed fleet shows it `incompatible` rather than NACKing. `unavailable_capabilities` refuses `partition` other than `none` until the build has the E2 identity work.

## 8. Failure and edge cases

| Case | Behaviour |
|---|---|
| Upstream down or erroring on a miss | The error is returned exactly as today (502, 503 `no_healthy_upstream`, 504); never stored; no stale answer (D3). E3 sees the miss like any request. |
| Upstream 304 to an unconditional miss | Not expected; treated as an uncacheable `status`. |
| Upstream slow-drips a body | The request's total deadline, then `fill_timeout_ms` for waiters, end it; the partial fill is dropped. |
| Entry larger than the store | Prevented at `check` (object ≤ ¼ of the store); at runtime a commit that cannot fit after evicting everything is refused (`storage_error`). |
| Store full of live entries | LRU eviction at every commit; the request that triggered it is unaffected. |
| Hash collision of two keys | The verifier hash differs: a miss, counted. |
| Flush during a fill, reload during a fill | The fill's captured epochs or fingerprint no longer match: commit refused (`flushed` or `fingerprint`). |
| Reload that removes the policy or the route | Entries unreachable immediately, swept after drain. |
| Request arrives while the store sweeps | Lookups are not blocked by sweeps (chunked, at most 256 entries per lock hold); tested for starvation (A14). |
| Wall-clock step | Freshness moves with it (P13); bounded by `ttl.max_seconds`; counted as a risk. |
| Store allocation fails | The process aborts as for any allocation failure; the accounted bound and the fill budget make it avoidable by sizing. |
| 103 Early Hints and other 1xx from the upstream | Ignored for admission (Pingora skips interim heads); never stored. |
| HTTP/2 downstream hit | The stored head's synthetic `transfer-encoding: chunked` (P2) must not reach an HTTP/2 client (V6). |
| Gateway-generated answers (401, 403, 404, 413, 429, 503, 504) | Never pass the cache; they carry `cache-control: no-store` already. |
| `gatewayd check` of a route with no `hostnames` | Not allowed by the compiler today; the `Host` component of the key relies on that. |

## 9. Security

### 9.1 Threats and controls

| Threat | Control |
|---|---|
| Cross-user leak through a shared entry (the main risk) | A request with any credential never reads or fills (§7.1); a response with `Set-Cookie`, `private`, `no-store` is never stored (§7.2); the key is built from what the upstream sees (§6.1); E4b partitions per validated identity and refuses configurations where the upstream is told more about the caller than the partition covers (§6.3). Tests A8. |
| Cross-tenant leak | Partition `tenant` (E4b), `authorization` of E2 on the route, the fingerprint covering the authentication policies (so a changed issuer cannot inherit a partition). Tests A8. |
| Web cache deception (an authenticated page cached under a static-looking path) | Credentialed requests bypass; with `ttl.default_seconds` an anonymous 200 is stored by design, so the operator must not enable the default on routes that serve personal data to unauthenticated requests (documented next to the field). Test `test_cache_deception_authenticated_path`. |
| Cache poisoning through an unkeyed header | §6.1: forwarding headers are removed or never read; method-override headers bypass; credential-like names bypass; `Vary` outside the keyed set is not stored; the operator list `vary` is keyed even if the upstream forgets `Vary`; the residual (a custom unkeyed header the upstream varies on without `Vary`) is listed in §13 and in `docs/OPERATIONS.md` (D7). |
| Poisoning through `Host`, absolute-form, `X-Original-URL`, path or query spelling | Exact bytes keyed; a `Host`/authority mismatch bypasses; dot segments are 400; the matched route's hostnames bound the `Host` spellings. |
| Response splitting and smuggling through a stored head | Stored values are typed header values (no CR/LF); ambiguous framing, duplicate `Content-Length` and a head with more than 128 headers are not stored; the stored head loses hop-by-hop and framing headers; the downstream framing is decided by Pingora on every hit. |
| Poisoning with error pages | 4xx and 5xx are not stored (404 and 410 only on explicit opt-in with a short cap, D14). |
| Poisoning the uncacheable-key predictor to switch the cache off for a URL | The predictor only skips lookups; every response is still evaluated and a clean cacheable response clears the mark (V9). |
| Memory exhaustion by many keys (cache busting), by many concurrent fills, by many entries, by huge objects | LRU with a byte and entry cap; fill budget; per-object caps; request `Cache-Control` ignored; documented effect on other routes (D18). |
| Stampede or waiter flood | One fill per key; bounded `lock_wait_ms`; waiters bounded by `max_in_flight` (A10). |
| Stale content after a revocation or permission change | The cache never decides access: authentication, authorization and rate limits run first; E2's revocation bound applies to hits unchanged (test with a revoked key on a cached URL, E4b). Content stored for a principal stays reachable only by that partition. |
| Operator flush endpoint abuse | Admin Unix socket only, same checks as reload; no data-plane purge method. |
| Information in logs, metrics, status | Keys, URLs with queries, header values, subjects, tenants and partitions are never logged or labelled; the redaction canary test (A15) exercises every bypass and not-stored reason. |
| Hit as an oracle (timing, `Age`) | Public entries only in E4a; per-partition entries in E4b; no `x-cache` style header (D19). |
| Compression and decompression bombs | The cache never decompresses; sizes are of stored bytes. |

### 9.2 Interaction with E2 (`2026-12-24-credentials-e2-design.md`)

This is a design-to-design contract; names are those of the E2 spec at the time of writing and are rechecked when E2 merges (V12).

- **Order.** E2 steps 9a (authentication), 9b (authorization) and 9c (rate limits) are in `request_filter`, before the cache. A hit therefore needs a valid credential and an allowed identity exactly like a miss, and a revoked or expired credential is refused within E2's own bound (3 s p99 on acknowledging nodes) although its partition's entries are still stored.
- **Identity in the key.** `partition` uses E2's `Identity` (method-qualified `consumer`, `tenant`), never the raw credential, a header, or a claim that was not validated. E2's strip of `x-zaaf-auth*` at step 1b guarantees the cache never reads an identity header the client sent.
- **What the upstream is told.** E2's `forward_credential` (default false for API keys, true for bearer policies) and `identity.forward` decide whether the upstream can vary on the caller beyond the partition. §6.3 requires `forward_credential: false` and no identity headers (or hashed into the partition) on a partitioned route; this is why E4b waits for E2 and E4a ships public caching only (D4).
- **Credentialed responses.** In E4b a response to a credentialed request is stored only when it says `public` or `s-maxage`; `private` is never stored.
- **Revocation and tenant change.** Entries are keyed by the identity at fill time; a consumer that moves to another tenant reads the new tenant's partition and never the old; entries of a deleted consumer expire by TTL and are swept by LRU (they cannot be reached by anyone else).
- **Metric labels.** Consumer and tenant are never labels (E2 §12 and the technical design), so cache metrics stay per route and per closed reason.
- **Capability seam.** `partition` other than `none` is refused with `CAPABILITY_UNAVAILABLE` on a build without E2's identity; `response_cache_partition` is required on managed nodes by the distributor.

## 10. Observability

### 10.1 Metrics

| Metric | Type | Labels | Notes |
|---|---|---|---|
| `gatewayd_cache_requests_total` | counter | `route`, `result` | `result` = `hit`, `miss`, `expired`, `revalidated`, `bypass`. Only routes that bind the policy. Uses the shared `slot` budget (`_other` overflow, pruned by `retain_routes`). |
| `gatewayd_cache_bypass_total` | counter | `reason` | Closed set of §7.1 (about 14 values); no route label (justification below). |
| `gatewayd_cache_not_stored_total` | counter | `reason` | Closed set of §7.2 plus `incomplete`, `too_large_streamed`, `fill_budget`, `lock_timeout`, `flushed`, `fingerprint`, `storage_error`. |
| `gatewayd_cache_evictions_total` | counter | `reason` | `capacity_bytes`, `capacity_entries`, `expired`, `flushed`, `fingerprint`. |
| `gatewayd_cache_lock_waits_total` | counter | `outcome` | `done`, `retry`, `give_up`, `timeout`. |
| `gatewayd_cache_lock_wait_seconds` | histogram | none | Time requests spent waiting behind a fill; existing `DURATION_BUCKETS`. |
| `gatewayd_cache_bytes`, `gatewayd_cache_entries` | gauge | none | Accounted bytes and entries now (including expired, not yet evicted). |
| `gatewayd_cache_limit_bytes`, `gatewayd_cache_limit_entries` | gauge | none | The configured caps, so an alert needs no config lookup. |
| `gatewayd_cache_fill_bytes`, `gatewayd_cache_fills_in_flight` | gauge | none | The fill budget in use and the fills in progress. |
| `gatewayd_cache_verifier_mismatch_total` | counter | none | Must stay 0. |

**Cardinality justification.** The per-route family has five results per bound route and shares the `slot` budget. Reasons would multiply routes by about 30 values if they carried a route label, so they are global closed enums (at most about 45 series in total); the access log carries the route with the reason. Counters and the lock histogram are fed from `logging` and the lock outcome, never from the key, URL or identity. The whole scrape stays within `MAX_SERIES` (1024).

### 10.2 Access log (schema 1, optional fields)

| Field | Presence | Meaning |
|---|---|---|
| `cache` | only on a route that binds `response_cache` | `hit`, `miss`, `expired`, `revalidated` or `bypass`, from `session.cache.phase()` and the recorded bypass reason (V12) |
| `cache_reason` | with `bypass`, and with `miss` or `expired` when the response was not stored | the closed reason of §7.1 or §7.2 |
| `cache_age_seconds` | on `hit` | the `Age` sent |
| `cache_wait_ms` | when the request waited behind another fill | milliseconds |

A hit has `backend_id`, `upstream` and `upstream_status` null and no `gatewayd_upstream_responses_total` sample (nothing was contacted), like `no_healthy_upstream`; `status`, `bytes_out`, `duration` and `route_id` are as for any request, and `requests_total` counts it.

### 10.3 Status and explain

`/v1/status` gains `cache`: `{"enabled":true,"entries":N,"bytes":B,"limit_bytes":L,"limit_entries":E,"fills_in_flight":F}` for the active generation, `null` when no store exists; no keys, routes' URLs or counts per key. `gatewayd explain` prints, for the request it is given with `--header`, whether the cache would look up the request and, if not, the reason (the same pure function), and shows the policy's effective values.

## 11. Testing strategy

**Unit (`crates/gateway-runtime/src/cache/`, `gateway-config`):** the eligibility table (one row per reason of §7.1, with case, duplicates, underscore and hyphen spellings and the E2 API-key header); key framing (every field boundary, ambiguity vectors, an `Accept-Encoding` class table, a `vary` value with duplicate lines, effective-request values after a rewrite and a request header modifier); admission (every row of §7.2 including `Expires − Date`, repeated `Expires`, `Vary` lists, framing combinations); freshness arithmetic with injected `now`; store accounting (commit, evict, flush, sweep keep `bytes` and `entries` equal to the sum of the entries; no lock across await); fill budget races; fingerprint stability (a fixture of canonical forms) and sensitivity (each field of §6.4 changes it, each excluded field does not); validation (every row of §5.3 in `tests/{parse,compile}.rs`); `restart_required` for the store; capability derivation in Python; telemetry cardinality with 2 × `MAX_SERIES` routes.

**E2E (`tests/integration/test_response_cache.py`; the echo upstream and `ControlledServer` of E3 are extended with counted requests per method, path and header, controllable `Cache-Control`, `Vary`, `Set-Cookie`, `Age`, `ETag`, chunking, `Content-Length` and a slow drip):** every test named in §2, plus the leakage matrix below, the reload and flush cases, `test_admin.py` for the flush endpoint, `test_telemetry.py` for the new families and fields, `test_distribution.py` for the capability, and the existing `test_proxy.py`, `test_policy.py`, `test_cors.py`, `test_route_filters.py`, `test_upstream_health.py`, `test_upstream_retry.py`, `test_streams.py` and `test_grpc.py` unchanged.

**Leakage matrix** (each case runs with the entry present, then asserts the second caller reaches the upstream or gets only its own data, and the entry count and `gatewayd_cache_not_stored_total` change as stated):

| Case | Expected |
|---|---|
| Cookie user then anonymous, response `max-age=60` | Cookie request bypasses; nothing stored; anonymous request reaches the upstream |
| JWT user A then B, `partition: none` | both bypass; each gets its own data |
| Anonymous request, response with `Set-Cookie` and `max-age` | not stored |
| `Cache-Control: private, max-age=60`, then `no-store` | not stored |
| `x-auth-token` (built-in list) and an operator-listed `x-tenant-key` | bypass |
| `Accept-Language: en` then `fr` with `vary: ["accept-language"]`; then without the entry in `vary` and with upstream `Vary: Accept-Language` | separate entries; second case not stored (`vary_unsupported`) |
| `Accept-Encoding: gzip` then `identity` | separate entries; the encoded body is never served to a client that did not accept it |
| E4b principal A then B; same subject with scope X token then scope Y; tenant A consumer then tenant B consumer; a consumer re-assigned to tenant B | never a shared entry; reassigned consumer sees only tenant B's partition |
| E4b revoked key on a cached URL | 401 within E2's bound |

**Pingora spikes before coding** (one short test each, results recorded in the plan): V1 to V13 of §15.

**Performance and soak:** a bench on the NFR-02 rig for hit and miss overhead (A14); the 24 h soak of NFR-10 gains a cache route with mixed object sizes, a reload every minute that changes an unrelated route and a flush every 10 minutes, and checks RSS, open files, `gatewayd_cache_bytes` against the limit and the fill gauges returning to 0.

**Console and contract:** `pnpm gen:types` regenerates `native-config.ts`; `pnpm check:types` stays green; `schemaCheck` accepts the new kind and object; `policyKind.ts` lists `response_cache` with a label and a read-only summary (no editor form, D16); `PoliciesPage` and `FindInDraft` keep working for the new kind.

## 12. Delivery

**E4a** (branch from `main`): schema (`response_cache_store`, `$defs/policy` branch `response_cache`); `gateway-config` (`model`, `structure`, `compile`, `CompiledCache`, protected-name reuse); `gateway-runtime` (`cache/{mod,store,key,eligibility,admission,fill,route,sweep}.rs`, `proxy.rs` hooks and `RequestCtx` fields, `snapshot.rs` carry-over and drop on the janitor, `restart.rs`, `capability.rs`); `gateway-telemetry` (fields and families); `gatewayd` (`CAPABILITIES`, `admin.rs` flush, `explain`, `/v1/status`, store allocation at startup); `Cargo.toml` (`pingora` feature `cache`, V1); `python/control-plane` capability derivation and `fake_node.py`; console contract and the minimal kind support; `examples/standalone/gateway-cache.json`; the tests of §11; README status row, Features, Metrics, error codes; `docs/OPERATIONS.md` new "Response cache" section, Access log and Metrics tables, Known limitations (per-node cache, wall clock, no unsafe-method invalidation, global LRU, `x-forwarded-for` and unkeyed headers); `IMPLEMENTATION_PLAN.md` E4 boxes with evidence; `ACCEPTANCE_MATRIX.md` row FR-37; an ADR recording D1 and D2 once the owner answers.

**E4b** (after E2b1 and E2b2 merge): `partition` modes and the `check` rules of §6.3, the E2 identity adapter, `response_cache_partition`, the partition tests of A7 and A8, the matrix rows marked E4b; documentation of the identity rules.

E4b depends on E4a for the key layout (the partition field exists from the first release, so entries never need migrating) and on E2 for `Identity` fields and `forward_credential`.

## 13. Risks and out of scope

**Out of scope, explicitly:** Redis or any shared or distributed cache (BC-08, needs its own contract for invalidation, partition and store outage); a disk tier or persistence across restarts; stale-while-revalidate, stale-if-error and any stale serving; heuristic freshness; `Range` and partial content, multipart ranges; caching `POST` or any unsafe method; purge by URL or tag, `PURGE` on listeners, invalidation by unsafe methods, cluster-wide purge (`revision` is the managed-fleet invalidation); streaming partial fills to waiters; per-route budgets and admission policies such as minimum uses (the LRU is global); transformation, compression or decompression; `CDN-Cache-Control`, `Surrogate-Control`, `Cache-Tag`; request `Cache-Control` freshness directives; Kubernetes (Gateway API has no cache field, so the Kubernetes-native source cannot express this policy; K1 defines no extension); a console editor form (D16); response headers that expose cache status (D19).

**Risks:**

- An upstream that varies on an unkeyed request header without sending `Vary`, or on the client address it receives in `x-forwarded-for`, will serve one caller's variant to another. The built-in credential names, `bypass_request_headers` and `vary` shrink this; they cannot remove it. Documented prominently, covered by a checklist in `docs/OPERATIONS.md` (D7).
- A route with `ttl.default_seconds` caches anonymous 200s that the upstream never marked cacheable; an upstream that returns personal data to unauthenticated callers on that route is exposed. Documented next to the field.
- Global LRU: one route's cache-busting traffic evicts others (D18).
- Cache memory is process memory: sizing above the RSS budget of NFR-03 is the operator's decision; the defaults (64 MiB, 10,000 entries) fit inside it; the limits and gauges make the use visible.
- Wall-clock steps move freshness (P13).
- Restart-only store sizing makes enabling the first cache on a running node a restart (D9).
- Per-node caches: N nodes fill N times; a managed fleet's flush is a `revision` rollout, not a call; a mixed-version fleet shows old nodes incompatible.
- A flash crowd on a cold key holds `max_in_flight` slots for up to `lock_wait_ms` (V8).
- Pingora's cache code is the one place where the gateway depends on behaviour that is not exercised by the existing suites; V1 to V13 are the spikes that retire that risk before coding.

## 14. Owner decisions

Each has options and a recommendation; the spec is written to the recommendation.

| # | Decision | Options | Recommendation |
|---|---|---|---|
| D1 | Engine | (a) Pingora cache phases with a gateway-owned bounded in-memory `Storage` (b) a cache written outside Pingora's cache phases, in `request_filter` and the body filters (c) Pingora's `MemCache` | **(a)**: lock, hit path, conditional answers and the miss tee exist and were read; (b) re-implements them and the stream edge cases; (c) is "for testing only" and unbounded (P5) |
| D2 | Storage tier | (a) memory only (b) memory plus a disk tier | **(a)**: ADR-006 (no external storage), simpler failure model, no cleanup or corruption cases; revisit with a measured need |
| D3 | Serving stale | (a) never (b) `stale-while-revalidate` (c) `stale-if-error` | **(a)**: background revalidation re-runs the whole policy chain on a copied request, spends rate-limit tokens and repeats a user's request for others; serving stale on errors hides outages. Both can be added behind their own gate |
| D4 | Authenticated caching | (a) E4a public only; partitions in E4b after E2 (b) partitions in E4a using only the subject of the existing JWT policy (c) never cache a credentialed request | **(a)**: with the existing JWT policy alone the bearer token is forwarded and the upstream can vary on claims the subject does not contain (§6.3); (b) would ship a known leak path; (c) loses the identity dimension the plan asks for |
| D5 | `Cookie` requests | (a) always bypass (b) opt-in list of cookie names ignored in the key | **(a)**: a cookie is session state the gateway cannot scope; (b) can be added later with a leak test per upstream |
| D6 | `HEAD` | (a) read-only: a hit is served, a miss goes upstream as `HEAD` and does not fill (b) `HEAD` fills as Pingora does by default (turns into `GET`) (c) `HEAD` never cached | **(a)**: FR-37 lists `HEAD`, and (b) lets any client make the upstream send full bodies; relies on V4 |
| D7 | Unkeyed request headers | (a) built-in credential-like deny list, `bypass_request_headers`, always-keyed `vary`, upstream `Vary` limited to the keyed set (b) strict allow list: any request header outside a known-benign set bypasses unless the operator declares it irrelevant or keyed (c) trust the upstream's `Vary` only | **(a)**: standard HTTP semantics with explicit operator controls; (b) is safer against upstream bugs but removes most hits for API clients that send custom headers and can be added as an option; (c) leaves credentials to chance |
| D8 | Config surface | (a) policy `response_cache` bound by `policy_ids` plus `spec.response_cache_store` (b) a route field (c) one global switch | **(a)**: same binding, validation, carry-over and console path as `cors` and `ip_access`; the store is process-wide by nature |
| D9 | Store size changes | (a) restart-only (`RESTART_REQUIRED`) (b) hot resize through an own eviction manager | **(a)**: `'static` storage and Pingora's fixed-limit manager; resizing is rare; (b) is more code on the hottest lock |
| D10 | Invalidation scope | (a) TTL, fingerprint, `revision`, admin flush of a route or the store; nothing else (b) also invalidate the effective URL on a successful unsafe request (c) a purge API by URL or tag (d) TTL only | **(a)**: covers config change, managed fleets and an emergency; (b) needs an index from URL to every variant and partition and still misses writes that bypass the gateway; (c) needs the same index and a cluster fan-out; (d) leaves no emergency tool. Departs from RFC 9111 §4.4 for (a); stated in OPERATIONS |
| D11 | Plugins on a cached route | (a) refused at `check` (b) allowed, with a hash of the plugins' header mutations in the key (c) allowed | **(a)**: plugins run before the lookup and may add upstream headers or fail open, which is exactly an unkeyed input; revisit when plugins declare their outputs |
| D12 | Request `Cache-Control` and `Pragma` | (a) ignored, except `no-store` which bypasses that request (b) honour `no-cache` and `max-age=0` (c) ignore all | **(a)**: (b) lets any client force every request upstream; (c) would store a response the client asked not to be stored |
| D13 | Freshness and `no-cache` | (a) explicit freshness or `ttl.default_seconds`; `no-cache` and `max-age=0` are not stored (b) heuristic freshness from `Last-Modified` (c) store `no-cache` and always revalidate | **(a)**: no guessing; the operator opts into a default per route; (c) is a later option when validators are common |
| D14 | Negative caching | (a) off by default, opt-in per policy with a short cap (b) on with 30 s (c) never | **(a)**: a 404 caused by an unkeyed header would otherwise be served to everyone; opt-in keeps the choice with the operator |
| D15 | Query in the key | (a) exact bytes (b) sorted parameters (c) allow or ignore lists | **(a)**: no semantic guess (duplicates, encoding, order can all matter to an upstream); (c) is a follow-up for tracking parameters |
| D16 | Console | (a) type regeneration, label and read-only summary of the kind; edit through JSON (b) a full editor form in E4 | **(a)**: the plan lists no UI for E4 and the console's policy switch is exhaustive over generated kinds, so a minimal change is unavoidable; a form fits the next console task |
| D17 | Waiters | (a) wait for a complete fill, bounded by `lock_wait_ms`, then go upstream uncached (b) stream partial bodies to waiters | **(a)**: (b) needs a partial-read storage, seek and length bookkeeping and ties a waiter to a slow writer; revisit if large objects dominate |
| D18 | Isolation between routes in the store | (a) one global LRU, documented (b) per-policy byte budgets | **(a)**: (b) needs one eviction manager per policy, resizing on reload and a sum check; the metrics expose evictions per reason so the need can be measured |
| D19 | Cache status for clients | (a) no response header (b) `x-cache: hit/miss` opt-in per policy | **(a)**: a hit/miss signal is an oracle for what other callers requested and the log and metrics already carry it; (b) can be added per policy with a threat note |

## 15. Unverified items (V1 to V13)

Read in the Pingora 0.9.1 sources but not run, or dependent on a design that is not merged. Each is a short spike or test before coding, recorded in the plan.

| # | Item | What to check |
|---|---|---|
| V1 | Build | Enabling the `cache` feature of `pingora` leaves `Cargo.lock` unchanged (`pingora-cache` is already resolved) and `cargo check --locked` passes on both Linux targets; no second TLS backend is pulled in. |
| V2 | Cancellation | With a storage that does not stream partial writes, a downstream disconnect during a miss ends the exchange (P11), drops the miss handler without calling `finish`, releases the cache lock so that exactly one waiter becomes the writer, and leaves no entry and no reserved fill bytes. |
| V3 | Oversize | A chunked response above `max_body_bytes` still reaches the client completely (P10), the `HandleMiss` is dropped uncommitted, `fill_bytes` returns to 0, and the predictor mark does not suppress the next cacheable response. Also with an HTTP/2 upstream (`proxy_h2.rs`). |
| V4 | `HEAD` read-only | Overriding `cache_miss` to disable the cache keeps the upstream method `HEAD` (P8 applies only when the cache is enabled), releases the lock, and a stale entry turned into a miss through `ForcedFreshness::ForceMiss` behaves the same. |
| V5 | `Age` | `CacheMeta::set_epoch_override` makes the hit-time `Age` equal now minus (storage time minus upstream `Age`) without changing `fresh_until`; a revalidation resets or preserves the override as intended. |
| V6 | HTTP/2 hit | A stored head without `Content-Length` gets `Transfer-Encoding: chunked` from `cache_hit_header` (P2); confirm an HTTP/2 downstream does not send that header. |
| V7 | Revalidation | `revalidate_merge_header` plus a second `response_cache_filter` makes a 304 with `Set-Cookie` or `Cache-Control: private` leave no servable entry; the first request's wait and failure path (upstream 502 on revalidation) return the error and serve no stale body. |
| V8 | Lock | The lock has no waiter cap (P9); 1,000 waiters on one key hold 1,000 `max_in_flight` slots and release together; per-request `wait_timeout` is honoured; the store-wide age timeout equals `fill_timeout_ms`. |
| V9 | Predictor | A key marked uncacheable by a poisoned response is cleared by the next cacheable response through the bypass path; the memory bound equals the configured slots. |
| V10 | Eviction | `simple_lru::Manager::new_with_watermark` evicts by bytes and items under concurrent admit, access and our own sweep or flush removals, and the sum of recorded costs stays equal to `total_size()`. |
| V11 | Meta round trip | `CacheMeta` serialisation through `pingora-header-serde` keeps duplicate header lines and order, obs-text values and a 64 KiB head, and refuses (does not truncate) above its 256-header and 128 KiB limits; our caps (`max_head_bytes` ≤ 65536, 128 headers) are inside them. |
| V12 | Logging and E2 | `session.cache.phase()` and the `Disabled(Custom(reason))` strings are readable in `logging` after the response, so `cache` and `cache_reason` can be written; the E2 names used in §6.3 and §9.2 (`forward_credential`, `identity.forward`, the identity fields) match the merged E2 work. |
| V13 | Managed restart | A snapshot that changes `/spec/response_cache_store` is reported by the node as `RESTART_REQUIRED` in the way a listener change is (C3 apply and rollout monitor), and the distributor's `response_cache` capability gating shows old nodes `incompatible`. |

## 16. Definition of done

E4a: every test of §11 for its scope passes locally and on Linux amd64/arm64 CI, including the leakage matrix and the V1 to V13 spikes (recorded); `pnpm check:types`, `pnpm test` and the local-console suite are green; `test_proxy.py`, `test_policy.py`, `test_cors.py`, `test_route_filters.py`, `test_upstream_health.py`, `test_upstream_retry.py`, `test_streams.py` and `test_grpc.py` pass unchanged; the hit and miss overhead, RSS and sweep figures of A9 and A14 are measured and stored as raw results (NFR-12); every metric, log field, error code and capability matches §5, §7.10 and §10; README and OPERATIONS state exactly what is enforced and what is not (including the unkeyed-header and `x-forwarded-for` residual risks), with no new `NOT_ENFORCED` claim; the plan boxes and the FR-37 row name their evidence; a final whole-branch review is clean. E4b adds the partition tests of A7 and A8 and the E2 identity checks before it is released.
