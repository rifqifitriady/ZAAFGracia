# ZAAF Gracia — E1: client IP, IP access, CORS, route filters and version routing (M1.1, v0.2)

Date: 2026-12-15. Status: design approved by the owner in conversation (2026-12-15, the seven binding points of §1); spec written from that design. Decisions marked *(spec)* were made while writing it; the owner approved all of them on 2026-12-15 (§8.4).
Builds on: `main` at 0159220 (v0.1, ADR-019, E3). Sources: `docs/IMPLEMENTATION_PLAN.md` §8 E1, `docs/PRD.md` FR-28, FR-29, FR-34 (and FR-59, FR-71, FR-55 for scope edges), `docs/ACCEPTANCE_MATRIX.md` rows FR-28, FR-29, FR-34, `docs/TECHNICAL_DESIGN.md` (native transforms and CORS paragraphs, local limit, consumer quota), `docs/CAPABILITY_GAP_ANALYSIS.md` §2–3, `docs/OPERATIONS.md` (Access log, Known limitations), `contracts/config/native-v1alpha1.schema.json`, `crates/gateway-config/src/{model,structure,compile,route,request,error}.rs`, `crates/gateway-policy/src/{policy_set,decision}.rs`, `crates/gateway-runtime/src/{proxy,policy_step,plugin_step,restart,capability}.rs`, `crates/gateway-lua/src/{input,output}.rs`, `crates/gateway-telemetry/src/{observation,logs,metrics}.rs`, `apps/gatewayd/src/{serve,explain}.rs`, `apps/web-console/src/{contract,schema,pages,draft,shell}`, `python/local-console/src/zaaf_console/{gatewayd,api_console,restart_check}.py`, and on the unmerged branch `feat/distribution-c2`: `apps/gatewayd/src/serve.rs` and `python/control-plane/src/gateway_control/distributor/capabilities.py`.
Scope: one spec, two PRs (§12). **E1a** = listener `client_ip`, policy kinds `ip_access` and `cors`, their console editors and tests. **E1b** = route `filters` and version routing, their console editor and tests. Body transforms (E12), PROXY protocol (R1), redirects (FR-71) and WAF (E12) are out (§13).

## 1. Decisions

| Decision | Choice |
|---|---|
| Client IP | Owner: optional `client_ip` per listener. The TCP peer is the client unless it is in `trusted_proxies`; then the configured header is walked right to left, skipping trusted hops, at most `max_hops` entries. A malformed chain falls back to the peer and is logged. Untrusted peers' `X-Forwarded-For` and `Forwarded` are ignored and removed. The resolved IP feeds `ip_access`, the `client_ip` rate-limit key and the access log (`client_ip` plus a new `peer_ip`). PROXY protocol is R1/FR-59. |
| IP access | Owner: new policy kind `ip_access` `{id, allow, deny}`, IPv4 and IPv6, IPv4-mapped IPv6 normalised, deny wins, empty `allow` means "everyone not denied", refusal is 403 `ip_denied`. Cap: 1000 entries per list *(spec, §2.4)*. |
| CORS | Owner: new policy kind `cors`. `"*"` with `allow_credentials` is a check error; origins compared exactly; preflight answered locally with 204, never forwarded, no JWT, no rate-limit token, grants nothing; disallowed origin or method is a 403 preflight without CORS headers; actual responses (gateway errors included) get CORS headers and `Vary: Origin`; upstream `Access-Control-*` headers are removed. Two `cors` policies on one route: `CONFLICTING_POLICIES` *(spec)*. |
| Route filters | Owner: Gateway-API-style `filters` list per route: `url_rewrite`, `request_header_modifier`, `response_header_modifier`, `request_query_modifier`; at most 16 operations per modifier; header names are tokens, values without CR, LF or NUL; protected headers cannot be modified; the path is rewritten once, no double decode, no re-routing; `replace_prefix_match` only with PathPrefix matches. `authorization`, `proxy-authorization` and `cookie` are protected on requests *(spec, §5.4)*. |
| Version routing | Owner: route match plus a rewrite, no new primitive (§6). |
| Request order | Owner: client IP → route match → `ip_access` → CORS preflight → request filters and rewrite → JWT → rate limit → Lua and Python plugins → upstream → response header modifier → CORS response headers (§7). |
| Console | Owner: full editors in E1: Policies forms for `ip_access` and `cors`, a listener `client_ip` editor, a route "Filters" section, regenerated contract and types, explain output showing the preflight decision and the rewrite, local console validate and apply accept the new fields (§10). |
| Hot reload | Every new field is hot. `restart_required` does not change (§8.1). |
| Capabilities | New `/v1/status` capabilities `client_ip`, `ip_access`, `cors` (E1a) and `route_filters` (E1b); C2's `capabilities.py` derives them from the document (§8.3). |
| Access log | Stays schema 1: new optional fields, and `client_ip` becomes the resolved client (§9.2). |

## 2. Configuration: listener `client_ip` and policy `ip_access` (E1a)

### 2.1 Shapes

```json
"listeners": [{ "id": "public", "address": "0.0.0.0:8443", "protocol": "HTTPS", "http2": true,
  "tls": { "certificate_file": "/etc/gateway/tls/cert.pem", "private_key_file": "/etc/gateway/tls/key.pem" },
  "client_ip": { "trusted_proxies": ["10.0.0.0/8", "2001:db8:10::/48"], "header": "x_forwarded_for", "max_hops": 2 } }]

"policies": [{ "id": "office-only", "kind": "ip_access", "allow": ["203.0.113.0/24", "2001:db8:ff::/48"], "deny": ["203.0.113.66"] }]
```

`$defs/listener` gains the optional `client_ip` object (`additionalProperties: false`). `$defs/policy` gains a third `oneOf` branch for `ip_access` (and a fourth for `cors`, §3); the `ip_access` branch carries an `anyOf` requiring a non-empty `allow` or `deny`. A new `$defs/cidr` string (`minLength` 2, `maxLength` 49, pattern `^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$`) is shared by every address list. Defaults are applied by `compile_config` and written as `default` annotations (annotation only, as in E3).

| Field | Type | Bounds | Default | Meaning |
|---|---|---|---|---|
| `client_ip.trusted_proxies` | array of `cidr` | 1–1000 items | required | Peers allowed to report the client address. |
| `client_ip.header` | enum `x_forwarded_for`, `forwarded` | — | `x_forwarded_for` | Which header carries the chain (RFC 7239 `Forwarded` `for=` parameters, or `X-Forwarded-For`). |
| `client_ip.max_hops` | integer | 1–10 | 1 | Largest number of header entries examined, i.e. trusted proxies a request may pass besides the peer. |
| `ip_access.allow` | array of `cidr` | 0–1000 items | `[]` | Empty: everyone not denied. |
| `ip_access.deny` | array of `cidr` | 0–1000 items | `[]` | Always wins over `allow`. |

A `cidr` is an IPv4 or IPv6 address, optionally with `/prefix` (IPv4 0–32, IPv6 0–128). A bare address means `/32` or `/128`. Accepted only in canonical-parseable literal form: no zone id (`%eth0`), no brackets, no port.

### 2.2 Validation

Structure checks (`structure.rs`, code `SCHEMA_VIOLATION`, mirrored by the schema so Ajv and Rust agree) and semantic checks (`compile.rs`). Messages never echo values. Pointers below `/spec/listeners/{i}/client_ip` or `/spec/policies/{i}`.

| Case | Code | Pointer | Message |
|---|---|---|---|
| Unknown key, wrong type | `UNKNOWN_FIELD` / `INVALID_VALUE` | the key | existing parser messages |
| `trusted_proxies` empty or over 1000; `allow`/`deny` over 1000 | `SCHEMA_VIOLATION` | the array | `must contain at least 1 item(s)` / `must contain at most 1000 item(s)` (new `Checker::max_items`) |
| `ip_access` with both lists empty or absent | `SCHEMA_VIOLATION` | the policy | `must set allow, deny or both` |
| `max_hops` outside 1–10 | `SCHEMA_VIOLATION` | `/max_hops` | `must be between 1 and 10` |
| Entry fails the `cidr` pattern or length | `SCHEMA_VIOLATION` | the entry | `must be an IPv4 or IPv6 address or CIDR range` |
| Entry passes the pattern but does not parse, or the prefix is too long for the family | `INVALID_VALUE` | the entry | `must be an IPv4 or IPv6 address or CIDR range` |
| Host bits set (`10.0.0.1/8`) | `INVALID_VALUE` | the entry | `address bits beyond the prefix length must be zero` |
| IPv4-mapped IPv6 entry (`::ffff:10.0.0.0/104`, `::ffff:10.0.0.1`) | `INVALID_VALUE` | the entry | `write IPv4-mapped addresses as IPv4` |
| A `/0` entry in `trusted_proxies` | `INVALID_VALUE` | the entry | `trusting every address would let any client choose its IP; list the proxies' ranges` *(spec)* |

Duplicate and overlapping entries are allowed and merged. The same range in `allow` and `deny` is allowed (deny wins).

### 2.3 Compiled form

New module `crates/gateway-config/src/cidr.rs`: `CidrSet::parse(&[String]) -> Result<CidrSet, (index, message)>` and `CidrSet::contains(IpAddr) -> bool`. Each list compiles to two sorted, merged vectors of inclusive ranges (`u32` for IPv4, `u128` for IPv6); `contains` first maps the address with `IpAddr::to_canonical()` (IPv4-mapped → IPv4), then binary-searches the vector of its family. `0.0.0.0/0` does not contain any IPv6 address and `::/0` no IPv4 address. `CompiledListener` gains `client_ip: Option<CompiledClientIp { trusted: CidrSet, header: ForwardedHeader, max_hops: u8 }>`. `CompiledRoute` gains `ip_access: Vec<Arc<CompiledIpAccess { id, allow: CidrSet, deny: CidrSet }>>` in `policy_ids` order.

### 2.4 Cap justification

1000 entries per list. The largest public lists an operator puts in `trusted_proxies` are low hundreds (CloudFront origin-facing ranges are about 150, Cloudflare's about 22), and allow/deny lists of a native config are hand-kept, not threat feeds (dynamic block lists belong to E12/WAF). At 1000 entries a list is about 40 KB of JSON, well inside the 4 MiB document cap, and the merged-range binary search is at most 10 comparisons, so lookup cost is independent of the cap in practice.

### 2.5 Client IP resolution (runtime, `crates/gateway-runtime/src/client_ip.rs`)

Pure function `resolve(peer: Option<IpAddr>, config: Option<&CompiledClientIp>, headers: &HeaderMap) -> Resolved { client: Option<IpAddr>, chain: Vec<IpAddr>, fallback: Option<Fallback> }`, unit-tested without sockets. Every address, including the peer, is normalised with `to_canonical()` before any comparison, log or header *(spec: this applies also without `client_ip`, see §8.4)*.

1. No `client_ip` on the listener, or the peer not in `trusted_proxies`, or no peer IP (non-IP socket): `client = peer`, `chain = []`.
2. Trusted peer. Gather the configured header: every `X-Forwarded-For` line joined with `,` in order (RFC 9110 field combination), or every `Forwarded` line's elements. No header, or only empty values: `client = peer`, no fallback.
3. Walk the entries from the right. Each examined entry must parse: for `x_forwarded_for`, optional whitespace around an IPv4 literal, an IPv6 literal, `[IPv6]`, `IPv4:port` or `[IPv6]:port` (the port is dropped); for `forwarded`, the element's single `for` parameter (name case-insensitive), token or quoted-string, whose node is an IPv4 literal or `"[IPv6]"` with an optional `:port`. `unknown`, obfuscated identifiers (`_x`), a missing or repeated `for`, an empty entry, a non-visible-ASCII value or (for `Forwarded`) an unterminated quoted-string make the chain malformed. Entries left of the stopping point are never parsed. The stopping point is the first untrusted entry, or `max_hops` reached. *(Owner, 2026-12-15, §8.4 item 9.)* `Forwarded` is tokenised one header field line at a time. The lines are walked right to left. Each line is tokenised whole, to find its element boundaries (a `,` inside a quoted-string is not one), and its elements are then walked right to left. A line wholly left of the stopping point is never tokenised. An unterminated quoted-string makes the chain malformed only in a line that is tokenised: the line of the stopping point, or a line to its right. So a broken line the client sent on its own does not matter when the proxy appends on a new line. The walk is lazy in both modes: it splits and parses O(`max_hops`) entries and never collects the whole header. Only the "only empty values" check of step 2 reads further, as bytes, and only when the first examined entry is empty.
4. The first examined entry **not** in `trusted_proxies` is the client; it and the trusted entries to its right form `chain`.
5. If all examined entries are trusted and the chain has no more entries, the leftmost entry is the client (an internal caller behind an internal balancer). If `max_hops` entries were examined, all trusted, and more remain: fallback `too_many_hops`.
6. A malformed examined entry: fallback `malformed`.
7. Fallback: `client = peer`, `chain = []`, `fallback = Some(reason)`. It is counted (`gatewayd_client_ip_fallbacks_total`) and the access-log line carries `client_ip_fallback` (§9.2). No event line per request (a flood risk).

**Fallback and `ip_access`** *(owner, 2026-12-15, §8.4 item 9)*: a fallback client is the trusted peer itself, and an attacker can force a fallback by sending a malformed header through the proxy. With `forwarded`, a client can still do so when the proxy appends to the client's own line. So a fallback client, for either reason, is **refused by every `ip_access` policy**, deny-only included, with 403 `ip_denied`. This is the rule for a request with no client IP. For the rate-limit key and the log it is the peer, as the owner decided.

**Upstream headers.** `sanitize_forwarding_headers` keeps removing `forwarded`, `x-forwarded-for`, `x-forwarded-host`, `x-forwarded-proto` and `x-real-ip` from every upstream request (as today) and then sets one `x-forwarded-for`: `client, chain…, peer` when a chain was resolved from a trusted peer (canonical IPs, ports dropped, entries left of the client dropped), else `peer` (as today). The upstream never receives `Forwarded`, whatever `header` says *(spec: one outbound format; emitting `Forwarded`, `X-Forwarded-Proto` and `X-Forwarded-Host` from trusted peers is R1/FR-59)*.

Examples (`trusted_proxies: ["10.0.0.0/8"]`, `max_hops: 2`):

| Peer | Incoming `X-Forwarded-For` | Client | Upstream `x-forwarded-for` | Fallback |
|---|---|---|---|---|
| 198.51.100.9 | `1.2.3.4` | 198.51.100.9 | `198.51.100.9` | — (untrusted peer, header ignored) |
| 10.0.0.5 | absent | 10.0.0.5 | `10.0.0.5` | — |
| 10.0.0.5 | `6.6.6.6, 203.0.113.7` | 203.0.113.7 | `203.0.113.7, 10.0.0.5` | — |
| 10.0.0.5 | `garbage, 203.0.113.7, 10.0.0.9` | 203.0.113.7 | `203.0.113.7, 10.0.0.9, 10.0.0.5` | — (left of the client is never parsed) |
| 10.0.0.5 | `10.1.1.1` | 10.1.1.1 | `10.1.1.1, 10.0.0.5` | — |
| 10.0.0.5 | `203.0.113.7, 10.0.0.8, 10.0.0.9` | 10.0.0.5 | `10.0.0.5` | `too_many_hops` |
| 10.0.0.5 | `203.0.113.7, unknown` | 10.0.0.5 | `10.0.0.5` | `malformed` |
| ::ffff:10.0.0.5 | `[2001:db8::7]:4711` | 2001:db8::7 | `2001:db8::7, 10.0.0.5` | — |

### 2.6 `ip_access` evaluation

After route match (§7), for each `ip_access` policy the route binds, in `policy_ids` order: the client is refused if it is in `deny`, or if `allow` is non-empty and the client is not in it. A request with no client IP (non-IP socket) is refused by any `ip_access` policy *(spec)*. A fallback client (§2.5, `malformed` or `too_many_hops`) is refused by any `ip_access` policy too, deny-only included *(owner, 2026-12-15, §8.4 item 9)*. Only a client that is neither is checked against `deny`, then `allow`. Several `ip_access` policies on one route are an intersection: each must admit the request (TECHNICAL_DESIGN: policies combine as intersection constraints). Refusal: 403, the usual JSON body `{code: "ip_denied", request_id}`, `cache-control: no-store`, CORS headers per §3.4, `policy: "ip_denied"` in the log. IP is a network signal only and never an identity (PRD FR-34): it does not set `identity`, `jwt_policy` or a consumer.

`gateway-policy`: `PolicyState` gains a stateless `Native` variant built for `ip_access` and `cors`; `PolicySet::evaluate` skips it (those kinds are evaluated by the runtime steps of §7), and `carry_over` never emits a `StateReset` for it (no state to reset). `RequestFacts.client_ip` is documented as the resolved client.

## 3. Configuration: policy `cors` (E1a)

### 3.1 Shape and fields

```json
{ "id": "web-app", "kind": "cors",
  "allow_origins": ["https://app.example.com", "http://localhost:5173"],
  "allow_methods": ["GET", "POST", "DELETE"],
  "allow_headers": ["authorization", "content-type", "x-api-version"],
  "expose_headers": ["x-request-id"],
  "allow_credentials": true,
  "max_age_seconds": 600 }
```

| Field | Type | Bounds | Default | Meaning |
|---|---|---|---|---|
| `allow_origins` | array of strings | 1–100 items, each 1–300 chars | required | Exact origins, or the single entry `"*"`. |
| `allow_methods` | array of `Method` (existing enum) | 1–9, unique | required | Methods a preflight may request. |
| `allow_headers` | array of header names | 0–64, unique | `[]` | Request headers a preflight may request. No wildcard. |
| `expose_headers` | array of header names | 0–64, unique | `[]` | Sent as `Access-Control-Expose-Headers`. No wildcard. |
| `allow_credentials` | boolean | — | `false` | Sends `Access-Control-Allow-Credentials: true`. |
| `max_age_seconds` | integer | 0–86400 | absent | Absent: no `Access-Control-Max-Age` header (browser default). |

Header names in every E1 field are lowercase RFC 9110 tokens, 1–128 bytes, pattern ``^[a-z0-9!#$%&'*+.^_`|~-]{1,128}$`` *(spec: lowercase-only lets the schema express protected names exactly, §5.4; the console lowercases on save)*. `allow_headers`/`expose_headers` have no `"*"`: in the Fetch standard `*` never covers `Authorization` and does not apply to credentialed requests, so it would read wider than it acts *(spec)*. The 100-origin cap keeps the per-request lookup a small hash set and the policy readable; a deployment with more origins should use a dedicated edge.

### 3.2 Origin grammar and comparison

An origin is `scheme "://" host [":" port]` with scheme `http` or `https`, host a DNS name (the route-hostname rules of `compile.rs`, punycode for IDNs, no wildcard), an IPv4 literal or a bracketed IPv6 literal, port 1–65535; no path (not even `/`), query, fragment or user info. Compile normalises it: scheme and host lowercased, a default port (`:80` for http, `:443` for https) removed. `null` is not an origin and cannot be configured (`file:` pages, sandboxed iframes and redirects send it; allowing it would allow every such context). A request's `Origin` is parsed with the same grammar and normalised the same way; then compared byte-for-byte with the normalised set. A request with more than one `Origin` value, `null`, or anything that does not parse matches nothing. `"*"` matches every parseable origin.

### 3.3 Validation

| Case | Code | Pointer (below `/spec/policies/{i}`) | Message |
|---|---|---|---|
| Counts, lengths, `max_age_seconds` range, duplicate method or header name, header-name pattern | `SCHEMA_VIOLATION` | the field or entry | existing `Checker` messages; `must be a lowercase HTTP header name`; `items must be unique` |
| Origin does not parse | `INVALID_VALUE` | `/allow_origins/{j}` | `must be an origin such as https://app.example.com (scheme, host, optional port, no path), or *` |
| `"*"` together with other origins | `INVALID_VALUE` | `/allow_origins/{j}` of the `*` | `* must be the only origin` |
| `"*"` with `allow_credentials: true` | `INVALID_VALUE` | `/allow_credentials` | `credentials cannot be allowed for the * origin; list the origins` |
| Two `cors` policies bound to one route | `CONFLICTING_POLICIES` | `/spec/routes/{r}/policy_ids` | `a route can bind at most one CORS policy` |

`CompiledRoute` gains `cors: Option<Arc<CompiledCors>>` (normalised origin set or `Any`, methods, the preformatted `Access-Control-Allow-Methods`, `-Allow-Headers` and `-Expose-Headers` values, credentials, max age).

### 3.4 Runtime behaviour (`crates/gateway-runtime/src/cors.rs`)

**Preflight.** A request is a preflight when its method is `OPTIONS` and it has an `Origin` header and an `Access-Control-Request-Method` (ACRM) header whose value is one of the nine `Method` names. The route is then selected with ACRM as the method (same listener, host, path, query and headers). If that route binds a `cors` policy, the gateway answers locally after `ip_access` (§7):
- Allowed when the origin matches, ACRM is in `allow_methods`, and every name in `Access-Control-Request-Headers` (comma-separated, trimmed, case-insensitive, empty items ignored) is in `allow_headers`. Answer **204** with `Access-Control-Allow-Origin` (the normalised configured origin, or `*`), `Access-Control-Allow-Methods`, `Access-Control-Allow-Headers` (only when the list is non-empty), `Access-Control-Allow-Credentials: true` (only with credentials), `Access-Control-Max-Age` (only when set), `Vary: Origin, Access-Control-Request-Method, Access-Control-Request-Headers`, `x-request-id`; no body and no `content-length` (RFC 9110 §8.6). The configured lists are returned, never the requested ones reflected.
- Otherwise **403** `cors_preflight_denied` (the usual JSON error body, `cache-control: no-store`, `x-request-id`), with no `Access-Control-*` header and the same `Vary`.
- A preflight refused earlier by `ip_access` gets 403 `ip_denied` without `Access-Control-*` headers: no preflight response other than the allowed 204 carries them.
- Either way: never forwarded, no route filter, JWT, rate limit or Lua plugin runs, no rate-limit token is spent, and nothing is remembered for the actual request. The allowed 204 keeps the connection alive when the preflight declared no body; a refusal closes it, like every gateway error.
- If no route matches with ACRM, or the matched route binds no `cors` policy, the request is an ordinary `OPTIONS` request, selected with method `OPTIONS` and forwarded or refused exactly as before E1 (backward compatible: an upstream that answers its own preflights keeps doing so on routes without `cors`).

**Actual requests** on a route that binds `cors`, whatever their method:
- The CORS decision is computed right after route match: allowed when the request has an `Origin` that matches. Disallowed or absent origins still proceed (CORS is not access control) but get no `Access-Control-*` header.
- On every final response (status ≥ 200) the gateway sends for this request, upstream or gateway-generated (401, 403 `ip_denied`, 413, 429, 5xx and every other error after route match): all `access-control-*` headers from the upstream are removed; with an allowed origin, `Access-Control-Allow-Origin`, `Access-Control-Allow-Credentials: true` (with credentials) and `Access-Control-Expose-Headers` (when non-empty) are set; and `Origin` is merged into `Vary` (appended to an existing `Vary` unless already listed case-insensitively or `Vary: *`; never replacing it), with or without an `Origin` on the request.
- Responses produced before route match (503 `overloaded`, 431, 400 `bad_request`, 404 `no_route`) have no CORS headers: there is no route to take a policy from *(spec)*.
- Routes without `cors`: upstream `Access-Control-*` and `Vary` pass through untouched, as today.

## 4. Error codes and HTTP status

| Status | Code | When | Body / headers |
|---|---|---|---|
| 403 | `ip_denied` | An `ip_access` policy refused the client (§2.6). | JSON `{code, request_id}`, `no-store`, CORS per §3.4. |
| 403 | `cors_preflight_denied` | Preflight with a disallowed origin, method or header (§3.4). | JSON `{code, request_id}`, `no-store`, no `Access-Control-*`. |
| 204 | — (error null) | Allowed preflight. | CORS preflight headers. |

E1b adds no runtime error code: filters are validated at check time, and a filter can never fail at runtime (§5.6). Existing codes keep their meaning; on a `cors` route they now carry CORS headers. Config codes are the existing `SCHEMA_VIOLATION`, `INVALID_VALUE`, `CONFLICTING_POLICIES`, `UNKNOWN_FIELD`; no new config code.

## 5. Configuration: route `filters` (E1b)

### 5.1 Shape

```json
"filters": [
  { "type": "url_rewrite", "hostname": "orders.internal", "path": { "type": "replace_prefix_match", "value": "/orders" } },
  { "type": "request_header_modifier", "set": [{ "name": "x-api-version", "value": "1" }], "add": [], "remove": ["x-debug"] },
  { "type": "response_header_modifier", "set": [{ "name": "cache-control", "value": "private" }], "remove": ["server"] },
  { "type": "request_query_modifier", "set": [{ "name": "format", "value": "json" }], "remove": ["debug"] }
]
```

Optional `filters` on `$defs/route`, internally tagged by `type` (the `{type, value}` shape of `PathMatch` and `RouteAction`), deserialised by a hand-written dispatcher that keeps nested error pointers (the `Policy` pattern with `error::nested`). Serialised only when non-empty (`skip_serializing_if = "Vec::is_empty"`); the console never writes `filters: []` (§8.3).

| Filter field | Bounds | Meaning |
|---|---|---|
| `url_rewrite.hostname` | optional; the route-hostname rules (`normalise_route_hostname`), no port | Host sent upstream (`Host` for HTTP/1.1, `:authority` for HTTP/2). Never changes backend selection, SNI or the verified name. |
| `url_rewrite.path.type` | `replace_prefix_match` \| `replace_full_path` | §5.3. |
| `url_rewrite.path.value` | 1–1024 chars | Starts with `/`; visible ASCII except `?`, `#`, `\`; `%` followed by two hex digits; no dot segment (literal, `%2e` or `;` forms, the `has_dot_segment` rules). |
| `url_rewrite` | `hostname`, `path` or both required | — |
| `*_modifier.set` / `.add` | arrays of `{name, value}` | `set` replaces every value of the name (or adds it); `add` appends one value. |
| `*_modifier.remove` | array of names | Removes every value of the name. |
| Operations per modifier | `set` + `add` + `remove` 1–16 | Owner bound. |
| Header `name` | lowercase token, 1–128 bytes, not protected (§5.4) | — |
| Header `value` | 0–4096 bytes; visible ASCII, SP, HTAB; no leading or trailing SP/HTAB | Rejects CR, LF, NUL, other controls, DEL, non-ASCII (the Lua `is_value_byte` rule). |
| Bytes per modifier | names + values ≤ 16 KiB | Matches Lua's `MAX_MUTATION_BYTES`. |
| Query `name` / `value` | 1–128 / 0–1024 chars, raw percent-encoded | The `query_params` match rules: name without `&`, `=`, `#`, whitespace or controls; value without `&`, `#`, whitespace or controls. |
| Filters per route | 0–4, each `type` at most once | — |

### 5.2 Validation

| Case | Code | Pointer (below `/spec/routes/{r}/filters/{k}`) | Message |
|---|---|---|---|
| Unknown `type`, unknown key, wrong JSON type | `INVALID_VALUE` / `UNKNOWN_FIELD` | `/type` or the key | existing parser messages |
| Lengths, counts, patterns, protected name, empty modifier, `url_rewrite` without `hostname` or `path` | `SCHEMA_VIOLATION` | the field | `must contain at most 16 operations`; `must be a lowercase HTTP header name`; `is managed by the gateway and cannot be modified`; `must set at least one operation`; `must set hostname, path or both` |
| A `type` repeated on the route | `INVALID_VALUE` | the repeat (`/filters/{k}`) | `each filter type may appear once per route` |
| One name in two operations of a modifier | `INVALID_VALUE` | the second occurrence | `a name may appear in only one operation of a modifier` |
| Header value bytes, whitespace edges | `INVALID_VALUE` | `/set/{j}/value` or `/add/{j}/value` | `header value must be visible ASCII, space or tab, without leading or trailing whitespace` |
| Path `value` rules, `hostname` rules | `INVALID_VALUE` | `/path/value`, `/hostname` | `must start with / and contain no ?, #, backslash, invalid percent-encoding or dot segment` / existing hostname message |
| `replace_prefix_match` on a route with any `Exact` match | `INVALID_VALUE` | `/path/type` | `replace_prefix_match needs every match of the route to be a PathPrefix match` |
| Modifier over 16 KiB | `INVALID_VALUE` | the modifier | `header changes are too large in total` |

Because a name may appear in only one operation, the order of `set`, `add` and `remove` inside a modifier cannot change the result: each modifier is deterministic by construction.

### 5.3 Path rewrite semantics

The path is the raw on-the-wire path, never percent-decoded, before or after the rewrite. `select_route` gains a sibling `select_route_match(config, request) -> Option<(&CompiledRoute, usize)>` returning the index of the match that selected the request; `select_route` stays for callers that need only the route (the CORS preflight selection), and `explain` uses `select_route_match` because it prints the rewrite.

- `replace_full_path`: the effective path is `value`.
- `replace_prefix_match`: `prefix` is the selecting match's compiled prefix (all trailing `/` removed, `/` for the root). `rest` is the path after `prefix` (empty or starting with `/`); for the root prefix, `rest` is the whole path unless it is `/`, then empty. `head` is `value` with all trailing `/` removed (plan decision 10). Effective path = `head + rest`, or `/` if that is empty.
- The query is unchanged by `url_rewrite`; `request_query_modifier` edits it (§5.5).
- The effective path has no dot segment: `value` has none (check time) and `rest` comes from a path that passed `has_dot_segment` and starts at a segment boundary. A unit test asserts it over the rewrite vectors.

| Prefix | `value` | Request path | Effective path |
|---|---|---|---|
| `/v1` | `/` | `/v1/orders/7` | `/orders/7` |
| `/v1` | `/` | `/v1` | `/` |
| `/v1/` (compiled `/v1`) | `/api/v1/` | `/v1/orders` | `/api/v1/orders` |
| `/` | `/api` | `/orders` | `/api/orders` |
| `/` | `/api` | `/` | `/api` |
| `/v1` | `/orders` | `/v1/a%2Fb%3F` | `/orders/a%2Fb%3F` (bytes kept) |
| (any) `replace_full_path` `/health` | — | `/v1/x?y=1` | `/health?y=1` |

The vectors live in `contracts/config/test-vectors/url-rewrite-v1.json` and are run by both the Rust unit tests and the console's preview tests (§10.2), so the two implementations cannot drift.

### 5.4 Protected headers *(spec, includes the owner's list)*

Request modifier cannot name: `host`, `content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `expect`, `forwarded`, `x-real-ip`, `x-request-id`, any `x-forwarded-*`, **`authorization`, `proxy-authorization`, `cookie`**. This is exactly the set `gateway_lua::output::is_protected` refuses today (its 16 names plus every `x-forwarded-*`); the list moves to `gateway-config` (`protected.rs`) and `gateway-lua` re-exports it, so plugins and filters share one list. Justification for the credential headers: the JWT step runs after filters (§7) and reads `authorization`; a filter that removed it would turn a route into "always 401", and one that set it would put a static credential in a config that is not a secret store (configs are logged in diffs, audited and shown in the console) and could satisfy the route's own JWT check. Upstream credential injection belongs to E2's secret provider. `host` changes only through `url_rewrite.hostname`.

Response modifier cannot name: `content-length`, `transfer-encoding`, `connection`, `keep-alive`, `proxy-connection`, `te`, `trailer`, `upgrade`, `x-request-id`, any `access-control-*` (owned by `cors`). `vary`, `set-cookie`, `cache-control` and `server` may be modified.

The schema expresses both lists: request names are the header-name pattern with a `(?!x-forwarded-)` lookahead plus `not: {enum: [the 16 names above]}`; response names the same with `(?!access-control-)` and `not: {enum: [the 9 names above]}`. `structure.rs` hand-codes the same rules, so Ajv, Rust and the console agree; names are lowercase, so no case folding is needed.

### 5.5 Header and query semantics

- **Request headers**: applied to the upstream request only, after `sanitize_forwarding_headers`, before Lua mutations. `remove` deletes every line of the name; `set` deletes every line then adds one; `add` appends one line, keeping existing ones.
- **Response headers**: applied in `upstream_response_filter` to the final upstream head (status 101 or ≥ 200), never to interim 1xx heads, gateway-generated responses or trailers. The body is never touched or buffered: streaming (SSE, chunked, gRPC) is unchanged.
- **Query**: the raw query is split on `&` into pairs (`name` before the first `=`, a pair without `=` has name = whole pair); names compare byte-for-byte in their encoded form (`a%62` is not `ab`). `remove` drops every pair of the name; `set` replaces the first pair of the name by `name=value` and drops the others, or appends `name=value`; `add` appends `name=value`. Empty pairs (`&&`) are kept as received. An empty result drops the `?`. Duplicate incoming parameters are therefore handled deterministically: `set` collapses them to one, `remove` removes all.

### 5.6 Application

Filters are computed once in `request_filter` into `RequestCtx.rewrite: Option<EffectiveRequest { path_and_query, host, request_header_ops }>` and applied in `upstream_request_filter` to the request Pingora sends upstream; the downstream `session.req_header()` is never mutated, so logging, `is_stream_request` and the ADR-019 retry (which rebuilds the upstream request per try) all see the original. A filter cannot fail at runtime: every value was validated at check time and the effective path is valid by construction.

## 6. Version routing (E1b)

Version routing is route matching plus a rewrite; there is no version primitive. Route precedence is the existing compiled order: `Exact` before `PathPrefix`, then the longer path, then more header and query predicates, then configuration order.

**A. Version in the path.** Upstreams expose unversioned paths.

```json
{ "id": "orders-v1", "listener_id": "public", "hostnames": ["api.example.com"],
  "matches": [{ "path": { "type": "PathPrefix", "value": "/v1/orders" }, "methods": ["GET", "POST"] }],
  "action": { "type": "forward", "backend_refs": [{ "backend_id": "orders-v1", "weight": 1 }] },
  "policy_ids": ["orders-jwt"], "plugin_ids": [],
  "filters": [{ "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/orders" } }] },
{ "id": "orders-v2", "listener_id": "public", "hostnames": ["api.example.com"],
  "matches": [{ "path": { "type": "PathPrefix", "value": "/v2/orders" }, "methods": ["GET", "POST"] }],
  "action": { "type": "forward", "backend_refs": [{ "backend_id": "orders-v2", "weight": 1 }] },
  "policy_ids": ["orders-jwt"], "plugin_ids": [],
  "filters": [{ "type": "url_rewrite", "path": { "type": "replace_prefix_match", "value": "/orders" } }] }
```

**B. Version in a header, path default.** `orders-v2-header` matches `PathPrefix /orders` with header `api-version: 2`; `orders-default` matches `PathPrefix /orders` alone. The header route wins on equal path length because it has one more predicate. In this example it also strips the selector before forwarding with `{"type":"request_header_modifier","remove":["api-version"]}`; neither route rewrites the path.

| Request | Route | Upstream receives |
|---|---|---|
| `GET /v1/orders/7` | `orders-v1` | backend `orders-v1`, `GET /orders/7` |
| `GET /v2/orders/7?x=1` | `orders-v2` | backend `orders-v2`, `GET /orders/7?x=1` |
| `GET /orders/7` + `api-version: 2` | `orders-v2-header` | backend `orders-v2`, `GET /orders/7`, no `api-version` |
| `GET /orders/7` | `orders-default` | backend `orders-v1`, `GET /orders/7` |
| `GET /orders/7` + `api-version: 3` | `orders-default` | backend `orders-v1` (no route asks for 3) |
| `GET /orders/7` + `api-version: 1` and `api-version: 2` | `orders-v2-header` | the existing match rule: any value equal matches; deterministic and tested |
| `GET /v1%2Forders/7` | none of these routes (404 `no_route` when no other route matches) | raw paths are never decoded |

Authorization follows the route that matched: each version route binds its own policies, and since there is no re-routing after the rewrite, the policies that ran are exactly those of the route whose backend receives the effective path. The access log shows both paths (§9.2). The plan's "ambiguous auth/rewrite configuration is refused" is met by: one `url_rewrite` per route, `replace_prefix_match` only with PathPrefix matches, no credential or framing header edits, and no re-routing.

## 7. Request order

| # | Step | Where (Pingora callback) | Outcome on refusal |
|---|---|---|---|
| 1 | Client IP (§2.5) | first in `request_filter` | none (fallback is logged) |
| 1a | Staleness gate (managed mode only; C3 spec §10.6): a node past its `max_stale_seconds` answers every new request, before admission, route match, `ip_access` and the CORS preflight, so a stale node never decides a 404, 403 `ip_denied` or a preflight from a configuration it no longer trusts; the 503 carries no CORS headers | `request_filter`, right after step 1 | 503 `config_stale`; never closed in standalone mode |
| 2 | Admission, header size, dot segments (unchanged) | `request_filter` | 503 `overloaded`, 431, 400 |
| 3 | Route match (`select_route` in E1a, `select_route_match` from E1b, §5.3); preflight re-selection with ACRM (§3.4) | `request_filter` | 404 `no_route` |
| 4 | CORS decision for actual requests (pure, no response yet) | `request_filter` | — |
| 5 | `ip_access` (§2.6) | `request_filter` | 403 `ip_denied` |
| 6 | CORS preflight answer (§3.4) | `request_filter` | 204 or 403 `cors_preflight_denied`; stops |
| 7 | Stream and deadline setup, declared body limit (unchanged) | `request_filter` | 413 |
| 8 | Request filters and rewrite computed (§5.6) | `request_filter` | — (cannot fail) |
| 9 | JWT, then rate limits (`policy_step`, unchanged; `client_ip` key = resolved client) | `request_filter` | 401, 503 `jwks_unavailable`, 429 |
| 10 | Plugins, Lua and Python, in `plugin_ids` order (input per below; a Python plugin sees only the headers its binding lists) | `request_filter` | 500 `plugin_failed`, 503 `plugin_overloaded`, `plugin_timeout`, `plugin_unavailable` |
| 11 | Upstream pick, then the upstream request: forwarding headers, request header modifier, URL and host rewrite, Lua mutations, `x-request-id` | `upstream_peer`, `upstream_request_filter` | 503 `no_healthy_upstream`, 5xx |
| 12 | Response header modifier (§5.5) | `upstream_response_filter` | — |
| 13 | CORS response headers and `Vary` (§3.4); `x-request-id` | `response_filter` (upstream) and `respond_with` (gateway-generated) | — |

This matches the plan's "route match → bounded rewrite → auth resource context → policy → upstream": the rewrite (8) precedes the auth step (9). `ip_access` (5) is a policy that sits before the rewrite; it reads only the client IP, never the path, so its position cannot make the auth context ambiguous, and it must precede the preflight so a denied network cannot probe CORS. Row 1a is the only step that can refuse before admission: a managed node past its staleness limit gives 503 `config_stale` to every new request, including requests `ip_access` would refuse and CORS preflights (the client IP is resolved first, so the access-log line still carries `client_ip`, `peer_ip` and `client_ip_fallback`).

**Lua plugins and the rewrite** *(spec)*. `PluginInput` gets the effective path (after `url_rewrite`, without the query) and the request headers after the request header modifier; credential headers stay hidden (`CREDENTIAL_HEADERS`). Forwarding headers in the plugin view stay as received from the client, as today (plugins must not trust them; documented). A plugin's mutations apply after the filter's operations, so a plugin can re-set a header the filter removed; both use the same protected list. Plugins cannot change the path (unchanged). Without `filters`, the plugin input is byte-for-byte what it is today. Python plugins (C4) see the same effective path and the request headers after the request header modifier, limited to the headers each binding lists (C4 spec section 4.1).

## 8. Compatibility, reload and managed mode

### 8.1 Hot reload

Every E1 field is hot. `client_ip` is read per request from the listener entry of the request's pinned snapshot, so a reload changes it for new requests while in-flight requests finish on their generation. `restart.rs` compares listener fields one by one and is not changed (its unit test gains a case: changing `client_ip` needs no restart); `python/local-console/src/zaaf_console/restart_check.py` likewise needs no change and gains the same test. `ip_access`, `cors` and `filters` hold no runtime state: no carry-over, no `state_reset` event.

### 8.2 Backward compatibility

- A configuration without the new fields is valid and behaves exactly as before, with one deliberate exception: IPv4-mapped peer addresses are normalised everywhere (§2.5), so a dual-stack listener now logs, keys rate limits and forwards `x-forwarded-for` as `1.2.3.4` instead of `::ffff:1.2.3.4` (§8.4, item 2).
- The existing E2E `test_client_forwarding_headers_are_replaced_not_trusted` passes unchanged.
- An older `gatewayd` refuses a document with new fields at `check`, reload or managed apply: `client_ip` and `filters` give `UNKNOWN_FIELD` at `/spec/listeners/{i}/client_ip` and `/spec/routes/{r}/filters`; a new kind gives `INVALID_VALUE` at `/spec/policies/{i}/kind` (the existing message `invalid value, expected one of …`, listing the kinds that build knows). Nothing is silently ignored (deny_unknown_fields), so an old node never runs a route without the policy it was given.
- The schema stays `gateway.example.org/v1alpha1`; every addition is optional.

### 8.3 Capabilities and C2 managed mode

`CAPABILITIES` in `apps/gatewayd/src/serve.rs` (13 names on `main`: the 12 of E3, with `upstream_health`, and C2's `managed`) gains `client_ip`, `ip_access` and `cors` in E1a (16 names) and `route_filters` in E1b (17 names, the count on the E1b branch). `/v1/status` lists them; `capability::unavailable_capabilities` stays empty (all enforced).

On `feat/distribution-c2`, `distributor/capabilities.py` derives `Snapshot.required_capabilities` from the document. Its rules extend as follows (same tolerant style, never raising):

| Capability | Required when |
|---|---|
| `client_ip` | any `/spec/listeners/*/client_ip` is an object |
| `ip_access` | any `/spec/policies/*/kind` is `ip_access` |
| `cors` | any `/spec/policies/*/kind` is `cors` |
| `route_filters` | any `/spec/routes/*` has a `filters` key whose value is a list (even empty: an older node rejects the key itself) |

`NAMES` gains the four; `tests/fake_node.py` `GATEWAYD_CAPABILITIES` gains them; the existing subset test (names ⊆ a real node's list) covers drift. **Merge dependency:** C2 was merged into `main` (`2b80e4f`) before E1b started; while it was unmerged, whichever landed second carried the Python change: an E1 PR that merges after C2 updates `capabilities.py`, `fake_node.py` and their tests for its own capabilities; if C2 merges after an E1 PR, its rebase adds the rules for every E1 capability already on `main`. Either way C2's spec and README sentence "13 in total" must be updated to the new count (17 in total on the E1b branch). The node's own check stays the final authority.

### 8.4 Conflicts with existing documents and code

Recorded for the owner; the spec takes the stated position. Items 1, 2, 3, 6 and 8 were resolved by the owner on 2026-12-15, after the spec was written (each marked **Resolved**). Item 9 is an owner decision taken on 2026-12-15 after the Task 4 review.

1. **Access-log `client_ip` meaning.** `docs/OPERATIONS.md` says changing a field's meaning raises the schema number, and documents `client_ip` as the peer address. E1 makes it the resolved client (owner: access log gets `client_ip` and `peer_ip`, schema 1). Position: keep schema 1, because the value is unchanged unless an operator opts in with `client_ip`; OPERATIONS is reworded and `peer_ip` keeps the old meaning. Alternative: schema 2. **Resolved (owner, 2026-12-15):** keep schema 1. `docs/OPERATIONS.md` documents the exception: `client_ip` is the resolved client only when a listener configures `client_ip`; otherwise it equals `peer_ip`.
2. **IPv4-mapped normalisation without opt-in.** Normalising every address (needed so `ip_access`, logs and rate-limit keys agree) changes `client_ip`, the `client_ip` rate-limit key and the upstream `x-forwarded-for` from `::ffff:a.b.c.d` to `a.b.c.d` on dual-stack listeners for configurations that use no E1 field. **Resolved (owner, 2026-12-15):** normalise IPv4-mapped addresses always, even without E1 configuration, and call it out as a behaviour change in the release notes.
3. **Lua sees the original request.** `docs/OPERATIONS.md` states that each plugin sees the original request. With `filters` (E1b) a plugin sees the effective path and the modified headers (§7). Unchanged for routes without filters. **Resolved (owner, 2026-12-15):** the *(spec)* position of §7 is approved; OPERATIONS is reworded in E1b.
4. **Policy before rewrite.** `IMPLEMENTATION_PLAN.md` E1 orders "route match → bounded rewrite → auth resource context → policy → upstream"; the owner's order evaluates `ip_access` and the CORS preflight before the rewrite. No semantic conflict (neither reads the path, §7); the plan line is reworded when its box is ticked.
5. **"Client-supplied forwarding headers are never trusted."** The doc comment of `sanitize_forwarding_headers` (`proxy.rs`) and README/OPERATIONS say so; with `client_ip`, headers from trusted peers are used. Reworded.
6. **Protected headers and native config.** `TECHNICAL_DESIGN.md` says protected auth/identity/Host/SNI/framing headers are decided by native config, not script output. E1 protects `authorization`, `proxy-authorization` and `cookie` from native filters too (§5.4); `host` changes only through `url_rewrite.hostname`, SNI never. **Resolved (owner, 2026-12-15):** the *(spec)* position of §5.4 is approved.
7. **Capability count.** C2's spec and README said the list has 13 names; with E1 it is 16 names (E1a) and 17 names (E1b), `managed` included. C3b's `managed_staleness` (merged last) makes it 18.
8. **Listener trust before R1.** The console's planned "EntryPoints & Listeners" item lists R1, R4 and FR-59 as prerequisites, and FR-59 puts trusted `Forwarded`/PROXY peers in R1. E1a ships `client_ip` and a client-IP-only listener editor first; R1 must extend `client_ip` (PROXY protocol, outbound `Forwarded`) rather than add a second trust model. **Resolved (owner, 2026-12-15):** the *(spec)* Listeners page of §10.1 is approved, with this constraint on R1.
9. **Forced fallback through `Forwarded`.** The E1a Task 4 review found that an end client behind a trusted proxy could send `Forwarded: for="x` (an unterminated quote). The spec tokenised the whole `Forwarded` value, so the chain became `malformed` and the client fell back to the proxy. A deny-only `ip_access` policy then admitted it, and its real IP was lost from the rate-limit key and the log. `X-Forwarded-For` mode was not affected. **Resolved (owner, 2026-12-15): do both A and B.** **A:** a fallback client, for either reason, is refused with 403 `ip_denied` by every `ip_access` policy, deny-only included (§2.5, §2.6). This matches the rule for a non-IP socket. **B:** `Forwarded` is tokenised one line at a time, right to left, and a line left of the stopping point is never tokenised (§2.5 step 3). A client's broken line no longer matters when the proxy appends on a new line. The same-line append stays `malformed`, and A covers it.

## 9. Observability

### 9.1 Metrics

| Metric | Type | Labels | Notes |
|---|---|---|---|
| `gatewayd_ip_denied_total` | counter | `route` | Requests refused 403 `ip_denied`. Mirrors `rate_limited_total`. |
| `gatewayd_cors_preflights_total` | counter | `route`, `result` | `result` = `allowed` or `denied`. Needed because an allowed preflight is a plain 2xx in `requests_total`. |
| `gatewayd_client_ip_fallbacks_total` | counter | `listener`, `reason` | `reason` = `malformed` or `too_many_hops`. |

All use the shared `slot` budget with `_other` overflow; route-labelled families are pruned by `retain_routes`; listener ids change only with a restart. `requests_total{error="ip_denied"}` and `{error="cors_preflight_denied"}` appear through the existing family. E1b adds no metric (a rewrite counter would duplicate `requests_total{route}`, since filters are per route).

### 9.2 Access log (schema 1)

| Field | Presence | Meaning |
|---|---|---|
| `client_ip` | always (existing) | The **resolved client** (§2.5); equal to `peer_ip` unless the listener has `client_ip` and the peer is trusted. Canonical form. Personal data. |
| `peer_ip` | always (new) | The TCP peer, canonical form, null for non-IP sockets. Personal data. |
| `client_ip_fallback` | only on fallback | `malformed` or `too_many_hops`. |
| `policy` | existing | Gains the value `ip_denied`. |
| `cors` | only on a route with `cors` when the request had `Origin` | `preflight`, `preflight_denied`, `allowed` or `origin_not_allowed`. |
| `original_path`, `effective_path` | both, only when the route has `url_rewrite` | Raw paths without query, each through `log_path` (512-byte cut; `path_truncated` covers `path` only, and a cut is marked by `original_path_truncated` / `effective_path_truncated`). `path` stays the original path. |
| `effective_host` | only when `url_rewrite.hostname` is set | The rewritten host. |

Query, header values and bodies are never logged (unchanged). Preflights log `status` 204 or 403, `route_id`, `backend_id: null`. `OPERATIONS.md` documents that `client_ip` is the resolved client and that consumers wanting the TCP peer read `peer_ip`.

## 10. Console

### 10.1 E1a

**Contract.** `scripts/gen-types.mjs` titles `$defs/policy/oneOf/2` `IpAccessPolicy`, `oneOf/3` `CorsPolicy`, `listener.client_ip` `ClientIp`; the `ip_access` `anyOf` ("allow, deny or both") is deleted from the type input only, as E3 did for `health`. `pnpm gen:types` regenerates `src/contract/native-config.ts`; `pnpm check:types` stays green. `schemaCheck.ts`: `POLICY_KINDS` becomes `['local_rate_limit', 'jwt', 'ip_access', 'cors']`; `describe()` gains messages for patterns ending in `/allow/N`, `/deny/N`, `/trusted_proxies/N` ("Must be an IPv4 or IPv6 address or CIDR range, such as 10.0.0.0/8 or 2001:db8::/32."), header-name lists ("Must be a lowercase HTTP header name."), `maxItems` ("Remove items: at most N."), and the `ip_access` `anyOf` ("Add at least one range to Allow or Deny.").

**Policies page** (`PoliciesPage.tsx`). Header actions: the existing "New rate limit" (primary), "New JWT policy", plus "New IP access" and "New CORS policy" (secondary links to `/policies/new/ip_access` and `/policies/new/cors`; `newPolicyPath` accepts the four kinds). The `Segmented` filter gains "IP access" and "CORS" with counts. Facts: `ip_access` shows "Allow" (`N ranges`, or "Everyone not denied" when empty) and "Deny" (`N ranges`, or "None"); `cors` shows "Origins" (first three, then "+N more"; "Any origin (*)" for `*`), "Methods" and "Credentials" (Yes/No). Icons: `ShieldBan` for `ip_access`, `Globe` for `cors`. Delete stays blocked while routes use the policy. Empty states unchanged ("No policies in this draft.", "No policies match this filter."). A shared `policyKindLabel(kind)` replaces the `jwt ? … : …` ternaries in `PoliciesPage`, `PolicyEditorPage`, `RouteEditorPage`, `RouteInspector` and `FindInDraft`.

**Policy editor** (`PolicyEditorPage.tsx`, `policyForm.ts`). `FieldSpec.type` gains `list` (textarea, one entry per line, trimmed, blank lines dropped on save), `methods` (the route editor's checkbox group over `ALL_METHODS`) and `checkbox`. `PolicyForm` stays `Record<string, string>`: lists are newline-joined, `allow_methods` comma-joined, booleans `"true"`/`"false"`, `max_age_seconds` empty means absent. `blankPolicy('ip_access')` = `{id:'', kind:'ip_access', allow:[], deny:[]}`; `blankPolicy('cors')` = `{id:'', kind:'cors', allow_origins:[], allow_methods:['GET']}`. Header names are lowercased on save; optional lists that end up empty are omitted. Issues at `…/allow/3` show under the Allow textarea as "Line 4: Must be an IPv4 or IPv6 address…". Help texts: Allow — "One address or range per line. Leave empty to allow everyone who is not denied."; Deny — "Deny always wins over Allow."; Origins — "Exact origins such as https://app.example.com, one per line, or * alone."; Credentials — "Lets browsers send cookies and Authorization. Not possible with *.". An immediate console check (non-blocking, like schema issues) under Origins: "A wildcard origin cannot be used with credentials. List the origins instead." A `cors` form also shows the note "Preflight requests are answered by the gateway; the actual request still needs this route's authentication."

**Listeners** *(spec)*. The planned nav item "EntryPoints & Listeners" (`/reverse-proxy/entrypoints`) becomes a real page (`src/pages/listeners/ListenersPage.tsx`) whose `planned` entry is removed from `nav.ts`. One card per listener: id, address, protocol, HTTP/2, TLS (read-only), and "Client IP": "Connection address" without `client_ip`, else "From X-Forwarded-For (or Forwarded) via N trusted ranges, up to M hops". Edit link to `/reverse-proxy/entrypoints/:listenerId/edit` (`ListenerEditorPage.tsx`, `listenerForm.ts`). The editor shows the bind settings read-only with "Address, protocol, HTTP/2 and TLS need a restart; change them in the configuration file." and one fieldset "Client IP": a checkbox "Trust forwarding headers from these proxies" (off writes no `client_ip` key); when on, a "Trusted proxies" textarea (one range per line; help "Only connections from these ranges may report the client address. Forwarding headers from anyone else are removed."), a "Header" select (X-Forwarded-For / Forwarded) and "Maximum hops" (whole number 1–10, default 1; help "How many proxies, besides the one connecting, a request may pass."). A new reducer action `setListenerClientIp { listenerId, clientIp: ClientIp | null }`. Empty state "No listeners in this draft.". Unsaved-changes guard and blocked-submit behaviour as the other editors.

**Route editor (E1a part).** Step 4 "Policy" lists the four kinds with `policyKindLabel` and adds the note "IP access and CORS run before authentication. A route can use one CORS policy."; the Rust `CONFLICTING_POLICIES` issue at `/policy_ids` already maps to that field.

**Explain** (`gatewayd explain`, passed through unchanged by `zaaf-console`): when the input is a preflight, the route is selected with ACRM exactly as at runtime (including the fall-back to an ordinary `OPTIONS` selection) and, when that route binds `cors`, the JSON gains `"cors_preflight": {"policy_id", "status": 204|403, "reason": null|"origin_not_allowed"|"method_not_allowed"|"headers_not_allowed"}`; otherwise the key is absent. `evaluation_scope` keeps its value; IP access, JWT, rate limits and plugins are not evaluated (no client IP input). `api/types.ts` `ExplainMatch` gains the optional field; `ExplainPage` shows a "CORS preflight" row ("Answered by the gateway: 204" or "Refused: 403, origin not allowed").

### 10.2 E1b

**Contract.** Titles `RouteFilter`, `UrlRewriteFilter`, `PathRewrite`, `HeaderModifier`, `QueryModifier`, `HeaderValue`; regenerated types. `describe()` messages for protected names ("This header is managed by the gateway and cannot be changed here.") and `maxItems` on operations.

**Route editor step 5 "Filters"** (`RouteEditorPage.tsx`, new `filtersForm.ts`). Four sub-sections:
- **Rewrite URL**: checkbox "Rewrite the URL sent upstream"; "Path" select — "Keep path", "Replace matched prefix" (disabled with help "Available only when every match of this route is PathPrefix." when any match is Exact), "Replace full path"; "With" input (monospace); "Upstream host" input (optional). A live preview line under the inputs: `GET /v1/orders/7 → /orders/7` (example path = the match value plus `/example`), computed by `rewritePreview()` in TS and tested against `contracts/config/test-vectors/url-rewrite-v1.json`.
- **Request headers**, **Response headers**, **Query parameters**: each a table of rows (operation select Set/Add/Remove, name, value — value disabled for Remove), an "Add change" button disabled at 16 rows with "At most 16 changes.", a remove button per row. Empty states: "No changes. Headers are forwarded as received.", "No changes. Response headers are returned as the upstream sent them.", "No changes. The query is forwarded as received.".
- Names are lowercased on save. Immediate non-blocking console checks: protected names (the shared list, exported from the regenerated schema's enum), duplicate names in one table ("Each name may appear once in this table."), CR/LF in values. Rust issues map by pointer to the row.
- A route without any filter writes no `filters` key.

**Route inspector** (`RouteInspector.tsx`): a "Filters" fact listing the active filter types, and "Rewrites /v1 → /orders" when a prefix rewrite is set.

**Explain**: JSON gains `"rewrite": {"original_target", "effective_target", "effective_host": string|null, "request_headers": {set, add, remove}|null, "response_headers": {set, add, remove}|null}` when the matched route has filters (targets include the query, so the query modifier is visible); text output adds `rewrite: /v1/orders/7 -> /orders/7`. `ExplainPage` shows a "Rewrite" block with the same lines.

### 10.3 Local console

`zaaf-console` validates with `gatewayd check`, explains with `gatewayd explain` and applies through the admin socket, so it accepts the new fields once the paired `gatewayd` does; no Python logic changes. Tests are added (§11.6).

## 11. Testing

### 11.1 Acceptance matrix mapping

| Matrix check | Unit (Rust/TS) | Config check | Runtime / E2E | Console |
|---|---|---|---|---|
| FR-28 preflight allowed/denied | `cors.rs` decision table | origin grammar, `*` rules | `test_cors.py::test_preflight_allowed_is_204_and_never_forwarded`, `::test_preflight_denied_origin_method_header_is_403_without_cors_headers` | `PolicyEditorPage.test.tsx` (cors form) |
| FR-28 credentials + origin | normalisation, no reflection | `*` + credentials → `INVALID_VALUE` | `::test_credentialed_cors_echoes_the_configured_origin` | Origins inline check |
| FR-28 Vary | merge rules | — | `::test_vary_origin_on_every_response_including_no_origin_and_errors`, preflight `Vary` | — |
| FR-28 expose/max-age | header formatting | `max_age_seconds` 0–86400 | `::test_expose_headers_and_max_age` | form fields |
| FR-28 error response CORS | — | — | `::test_gateway_errors_carry_cors_headers` (401, 403 `ip_denied`, 413, 429, 502, 503 `no_healthy_upstream`) | — |
| FR-28 actual request still authenticated | — | — | `::test_preflight_does_not_authorise_the_actual_request` (204, then actual without token → 401 with CORS headers; rate-limit bucket untouched by 20 preflights) | — |
| FR-29 path/query/header | rewrite vectors, query ops, header ops | §5.2 rows | `test_route_filters.py::test_prefix_and_full_path_rewrite`, `::test_query_modifier`, `::test_request_and_response_header_modifiers` | `filtersForm.test.ts`, preview vectors |
| FR-29 version | precedence | — | `test_version_routing.py` (every row of §6) | `RouteEditorPage.test.tsx` |
| FR-29 original/effective auth resource | `select_route_match` | — | `::test_rewrite_is_not_rerouted_and_keeps_the_matched_routes_auth` (route A with JWT rewrites into route B's public prefix: 401 without token, upstream sees effective path, log has both paths) | explain rewrite block |
| FR-29 CRLF / protected mutation | value bytes, protected list shared with Lua | every protected name rejected; CRLF/NUL rejected | `::test_protected_and_framing_headers_reach_upstream_unchanged` | inline protected check |
| FR-29 duplicate / encoded values | query dupes, encoded names | — | `::test_duplicate_query_and_header_values_are_deterministic`, `::test_encoded_path_bytes_are_kept_and_never_decoded` | — |
| FR-29 response streaming | — | — | `::test_response_modifier_keeps_sse_and_chunked_streaming` (first event arrives before the upstream finishes) | — |
| FR-29 response header limits, backward compat | 16-op and 16 KiB caps | over-cap rejected | `::test_routes_without_filters_are_unchanged` | contract drift check |
| FR-34 IPv4/IPv6/CIDR | `cidr.rs` parse, merge, contains, mapped addresses | host bits, mapped, zone ids, `/0` in trusted | `test_ip_access.py::test_ipv4_allow_and_deny`, `::test_ipv6_listener` (on `[::1]`, skipped only where the host has no IPv6 loopback) | Allow/Deny line issues |
| FR-34 deny precedence | evaluation table | — | `::test_deny_wins_over_allow`, `::test_empty_allow_admits_everyone_not_denied`, `::test_two_policies_are_an_intersection` | — |
| FR-34 trusted proxy chain | `client_ip.rs` every row of §2.5 | `max_hops`, list bounds | `test_client_ip.py::test_trusted_chain_resolves_client`, `::test_forwarded_header_mode`, `::test_too_many_hops_and_malformed_fall_back_and_are_counted` | `ListenerEditorPage.test.tsx` |
| FR-34 spoof does not affect authorization | a fallback is refused by every policy; `Forwarded` lines tokenised separately | — | `::test_untrusted_peer_cannot_spoof_xff_into_an_allow_list`, `::test_forced_fallback_is_denied_by_allow_lists`, `::test_spoofed_xff_does_not_change_rate_limit_key_or_identity` | — |

### 11.2 Unit (Rust)

`gateway-config`: `cidr.rs` (IPv4/IPv6 parse, prefix bounds, host bits, mapped addresses, merge, boundaries of `contains`); origin normalisation (case, default ports, IDN rejection, `null`, paths); every error row of §2.2, §3.3, §5.2 in `tests/{parse,compile}.rs`; `select_route_match`; rewrite vectors; protected list equality with `gateway-lua`. `gateway-runtime`: `client_ip::resolve` table (§2.5 plus quoted `Forwarded`, multiple header lines, ports, IPv6 brackets, 10 hops, a garbage prefix left of the client that fills `max_header_bytes` and still resolves without fallback); `cors.rs` (preflight detection, ACRH parsing, `Vary` merge with existing and `*`); `ip_access` evaluation including fallback and non-IP; header and query op application; `restart_required` unchanged by `client_ip`. `gateway-policy`: `Native` state skipped, no reset. `gateway-telemetry`: new fields present only when due, schema stays 1, new metric families and overflow.

### 11.3 E2E (`tests/integration`)

E1a: `test_client_ip.py`, `test_ip_access.py`, `test_cors.py` (names in §11.1), plus in `test_reload.py` a case where a reload changes `trusted_proxies` and the next request resolves differently with no restart, and in `test_telemetry.py` the new metric families and log fields. The local tests run on loopback: a listener with `trusted_proxies: ["127.0.0.1/32"]` makes the test client a trusted proxy whose `X-Forwarded-For` simulates remote clients; `["192.0.2.0/24"]` makes it untrusted. E1b: `test_route_filters.py`, `test_version_routing.py`; the echo upstream (`upstreams.py`) already reports the received path, query and headers. `test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass unchanged.

### 11.4 gatewayd CLI

`apps/gatewayd/tests/config_cli.rs`: `check` on the new examples; `explain` JSON for a preflight (`cors_preflight`) and a rewrite (`rewrite`); `/v1/status` lists the new capabilities (`admin_cli.rs`).

### 11.5 Console

Vitest: `policyForm.test.ts` (blank policies, list/method/boolean encodings, lowercasing, empty optional lists omitted), new `PolicyEditorPage.test.tsx` (ip_access and cors forms, line-numbered issues, wildcard-credentials check), `PoliciesPage.test.tsx` (filters, facts), `listenerForm.test.ts`, `ListenersPage.test.tsx`, `ListenerEditorPage.test.tsx` (toggle writes/removes `client_ip`), `schemaCheck.test.ts` (four policy branches, new messages), `ExplainPage.test.tsx` (preflight and rewrite blocks), `filtersForm.test.ts` and `RouteEditorPage.test.tsx` (E1b: rows, 16 cap, protected names, Exact disables prefix rewrite, no `filters: []`), `idSafety.test.tsx` for the new listener URLs. Playwright: `tests/e2e/console.spec.ts` creates a CORS policy, binds it, edits a listener's client IP and (E1b) adds a rewrite, with the existing axe scan covering the new pages; `tests/e2e-local/local-console.spec.ts` shows the Rust `*`-with-credentials error inline and the explain rewrite.

### 11.6 Python

`python/local-console/tests`: `test_restart_check.py` (a `client_ip` change is not restart-required), `test_api_console.py` (explain passes `cors_preflight` and `rewrite` through), `test_apply_real_gateway.py` (apply a document with `client_ip`, `ip_access`, `cors` and, in E1b, `filters`). With C2 merged: `python/control-plane/tests/test_distributor.py` derivation cases for the four capabilities and the mixed-capability case with a fake node lacking `cors`.

## 12. Delivery

**E1a** (branch `feat/edge-e1a`): schema (`client_ip`, `ip_access`, `cors`, `$defs/cidr`); `gateway-config` (`model`, `structure` with `max_items`, `compile`, new `cidr.rs` and `cors` origin module, `protected.rs` moved from `gateway-lua`); `gateway-policy` `Native` state; `gateway-runtime` (`client_ip.rs`, `cors.rs`, `proxy.rs` steps 1–7 and 13, `sanitize_forwarding_headers` with the chain); `gateway-telemetry` (fields, `PolicyOutcome::IpDenied`, metrics); `gatewayd` (`CAPABILITIES`, explain preflight); `examples/standalone/gateway-edge.json`; tests §11 for FR-28 and FR-34; console §10.1; Python tests; README (status row, Features, Metrics, error codes), `docs/OPERATIONS.md` (new "Client IP, IP access and CORS" section, Access log table, Metrics table, Known limitations), `IMPLEMENTATION_PLAN.md` E1 boxes 2 and 4 with evidence, `ACCEPTANCE_MATRIX.md` rows FR-28 and FR-34.

**E1b** (branch from `main` after E1a merges): schema `filters`; `gateway-config` filters model, checks, `select_route_match`, rewrite vectors; `gateway-runtime` steps 8, 11 (filter part) and 12, Lua input; telemetry path fields; `route_filters` capability; explain rewrite; `examples/standalone/gateway-versioning.json` (§6 A and B); tests for FR-29; console §10.2; docs (OPERATIONS "Route filters and version routing", Lua input change), plan boxes 1 and 3, matrix row FR-29.

**E1b depends on E1a for:** the reordered `request_filter` pipeline and its `RequestCtx` fields (filters slot in at step 8, after the preflight short-circuit); the CORS response step (the response header modifier runs before it and may not touch `access-control-*`); the chain-aware `sanitize_forwarding_headers` the request modifier runs after; `protected.rs`, the lowercase header-name rule and `Checker::max_items`; the access-log and `Observation` extensions; the explain JSON extension point; the console's list-field and line-issue helpers and `policyKindLabel`. E1b needs no E1a runtime state.

## 13. Out of scope and risks

- **Out of scope:** body transforms (E12/FR-55); PROXY protocol v1/v2 and emitting `Forwarded`/`X-Forwarded-Proto`/`X-Forwarded-Host` (R1/FR-59); redirects and security/response-header middleware (FR-71); WAF and threat-feed block lists (E12/FR-54); regex or wildcard origins; rate-limiting preflights; GeoIP; per-consumer IP rules (E2/E8); Lua access to the resolved client IP (needs a `gateway.lua/v1` SDK change).
- **Threat model.**

| Threat | Control |
|---|---|
| Spoofed `X-Forwarded-For`/`Forwarded` from a direct client | Untrusted peers: headers ignored and removed; the upstream gets the peer only. E2E with an allow list proves a spoofed allowed address is denied. |
| Spoof through a trusted proxy that appends | Right-to-left walk; only entries written by trusted proxies are believed; attacker-supplied entries left of the client are never parsed. With `x_forwarded_for` they cannot force a fallback. With `forwarded`, a line left of the stopping point is never tokenised either, but an unbalanced quoted-string in the line the proxy appends to still forces one, which the next row covers. |
| Forced fallback through malformed entries | A fallback is refused by every `ip_access` policy, deny-only included; its rate-limit bucket is the proxy's, shared only with other fallback requests; counted and logged. |
| Over-broad trust | `/0` in `trusted_proxies` refused; console help text; documented. |
| IPv4-mapped bypass (`::ffff:10.0.0.1` vs `10.0.0.0/8`) | Canonical form for peer, entries and lists; mapped entries refused in config; zone ids refused. |
| CRLF and header injection | Values restricted to visible ASCII, SP, HTAB at check time; names are tokens; Pingora's header API rejects invalid bytes as a second layer. |
| Request smuggling via header edits | Framing and hop-by-hop headers (`content-length`, `transfer-encoding`, `te`, `trailer`, `connection`, `keep-alive`, `proxy-connection`, `upgrade`, `expect`) and `host` are protected; framing is decided by Pingora only. |
| Auth bypass via header or path edits | Credential headers protected; JWT reads the unmodified `authorization`; no re-routing after a rewrite; the matched route's policies always run; paths never decoded; replacement values free of dot segments. |
| CORS misconfiguration | `*` with credentials refused; `*` must be alone; `null` and wildcards not configurable; origins normalised and compared exactly; configured values echoed, never the request's; upstream `Access-Control-*` stripped; CORS is not authentication and does not mitigate CSRF (documented). |
| Cache poisoning via `Vary` | `Vary: Origin` on every response of a `cors` route, with or without `Origin`, errors included, merged not replaced; preflight `Vary` includes the request headers it depends on; gateway errors are `no-store`. |
| Preflight floods | Answered locally without upstream I/O, inside `max_in_flight`; not rate-limited in E1 (documented). |
| IP treated as identity | `ip_access` never sets identity or consumer; documented as a network signal only (FR-34). |
| Log exposure | `peer_ip` and `client_ip` are personal data (NFR-08), canonical IPs only; paths cut at 512 bytes; no query, headers or bodies. |

- **Risks.** A trusted proxy that forwards a client's own `X-Forwarded-For` without appending would let that client choose its address: the operator must list only appending proxies (documented). Lua plugins still see client-supplied forwarding headers. The `client_ip` meaning change and the mapped-address normalisation alter log values for some deployments (§8.4).
- **Verify before coding in Pingora 0.9.1:** that `upstream_request_filter` can replace the URI (path and query) and `:authority` for an HTTP/2 upstream; that a locally written 204 with no body works on HTTP/1.1 keep-alive and HTTP/2 downstreams; that header edits in `upstream_response_filter` are visible in `response_filter`; that `Session::client_addr()` on a dual-stack listener returns IPv4-mapped addresses; that `RequestHeader::append_header` rejects CR/LF (second layer).

## 14. Definition of done

E1a and E1b each: every test of §11 for their scope passes locally and on Linux amd64/arm64 CI; `pnpm check:types`, `pnpm test`, `pnpm test:e2e` and the local-console suite are green; `test_upstream_retry.py`, `test_proxy.py` and `test_policy.py` pass unchanged; every metric, log field, error code and capability matches §4, §8.3 and §9; README and OPERATIONS state exactly what is enforced, with no new `NOT_ENFORCED` claim; the plan boxes and matrix rows name their evidence; a final whole-branch review is clean.
