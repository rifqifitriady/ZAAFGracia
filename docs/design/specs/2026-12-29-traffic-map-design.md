# ZAAF Gracia — U5: Traffic Map readability, client groups and traffic load

Date: 2026-12-29. Status: **design accepted by the owner on 2026-12-29; nothing is implemented yet.** The decisions are listed in §2. Statements about code refer to `main` at 010baf8.
Builds on: U3 (local console, Traffic Map, live traffic from V7 metrics), V7 (gateway metrics), C2/C3 (managed capability gate), E1 (capability names). Sources: `apps/web-console/src/traffic/{layout,topology,useTraffic,trafficMetrics,fixture}.ts`, `apps/web-console/src/pages/traffic/{TrafficDiagram,TopologyList,TrafficMapPage,MapCanvas}.tsx`, `apps/web-console/src/pages/routes/RouteEditorPage.tsx`, `python/local-console/src/zaaf_console/{traffic,api_traffic,files}.py`, `crates/gateway-config/src/model.rs` (`Route`), `crates/gateway-runtime/src/capability.rs`, `crates/gateway-telemetry/src/metrics.rs`, `contracts/config/native-v1alpha1.schema.json`, `contracts/config/test-vectors/`.
Scope: four slices (§9). **U5a** map spacing, listener groups and the topology table. **U5b** traffic-load history and the weekday × hour chart. **U5c** declared client types on routes and client groups on the map. **U5d** observed client types from the User-Agent.

## 1. Goals and non-goals

Goals:

1. The map stays readable with many connections. Columns are far enough apart, and listeners are grouped.
2. The Clients column shows **which kind** of client a route serves (web, mobile, application, partner, others), not one "Clients" box.
3. "Topology as a list" becomes a structured, scannable table that is still the diagram's full text alternative.
4. The Traffic Map shows **when** traffic arrives: a weekday × hour chart of the last 35 days, in the console's own visual style.

Non-goals:

- No traffic effect from client types. The `clients` field is descriptive, and the observed class is a best guess for display. Neither is a security control or a routing input.
- No User-Agent text is stored, logged or exported. Only the class counter exists.
- No managed-mode traffic numbers. Managed mode has no measured traffic today. It shows the declared client groups and the table, but not the load chart.
- No load tests or benchmarks (owner rule, 2026-12-28).

## 2. Owner decisions (2026-12-29)

| Question | Decision |
|---|---|
| Client type source | Declared on routes **and** observed from traffic |
| Listener grouping | By protocol and TLS: HTTPS, HTTP (plain), gRPC / HTTP/2 |
| Where client types are declared | On routes |
| Client groups | Web, Mobile, Application, Partner, Others |
| List layout | Grouped route table (routes under listener header rows; upstream cards below) |
| Load chart cell | 7 weekday rows × 24 hours; each cell is the **average** of the matching hours over the **last 35 days** |
| Load chart measures | Requests per hour by default, with a switch to error rate (5xx share); a route filter |
| Spec shape | One spec for all four parts, one plan split into small tasks |

## 3. What exists today

| Fact | Where |
|---|---|
| Column gaps are 36 px (`clients` ends at 88, `listener` starts at 124; `listener` ends at 308, `gateway` starts at 344; `gateway` ends at 488, `route` starts at 524) | `src/traffic/layout.ts` `GEOMETRY` |
| One "Clients" node with a cloud icon feeds every listener | `src/pages/traffic/TrafficDiagram.tsx` |
| The list is nested `<ul>` text lines | `src/pages/traffic/TopologyList.tsx` |
| Live traffic: the console scrapes gatewayd `/metrics` every 5 s, keeps a 15-minute ring buffer, and stops 120 s after the last viewer | `python/local-console/src/zaaf_console/traffic.py` |
| Console state is JSON files in `STATE_DIR`, written private (0600) | `files.py` `write_json_private` |
| `Route` has no client field; unknown fields are refused (`deny_unknown_fields`) | `crates/gateway-config/src/model.rs` |
| Requests are counted by `requests_total{route,status_class,error}` | `crates/gateway-telemetry/src/metrics.rs` |

## 4. U5a — map spacing, listener groups, topology table

### 4.1 Spacing

- **Gaps:** the gap between Clients, Listeners, Gateway and Routes becomes **120 px**. The Routes → Services gap keeps its current value (120 px today: route ends at 732, service starts at 852).
- **Widening:** where a column pair carries more than 4 edges, the gap widens by **8 px per extra edge**, up to **240 px**. Each of the three gaps is computed on its own from its own edge count.
- Zoom, pan and the existing controls are unchanged. `layout.test.ts` pins the 120 / 240 values and the per-edge growth.

### 4.2 Listener groups

- **Grouping:** listeners are drawn inside labelled group boxes, in this order:
  - **HTTPS**: TLS, HTTP/1.1 or HTTP/2.
  - **HTTP**: plain.
  - **gRPC / HTTP/2**: a listener whose streams include gRPC, or h2c.
- **Group rule:** a listener with TLS and gRPC goes to gRPC / HTTP/2. The rule is a pure function `listenerGroup(listener)` in `topology.ts`, with unit tests per case.
- **Drawing:** inside a group, listeners are sorted by address. An empty group is not drawn. A group box has a 12 px inner pad and a 20 px gap to the next group.

### 4.3 Topology table (replaces `TopologyList`)

The card keeps its title ("Topology as a list" becomes **"Topology"**) and stays the diagram's text alternative, with live numbers included.

**Toolbar:** a search box filters rows by route id, hostname, path or upstream id, ignoring case. A count reads "N of M routes".

**Routes table:** a real `<table>` with a `<caption>` and `<th scope>`. Rows are grouped under listener header rows, and header rows are ordered by the §4.2 groups.

| Part | Content |
|---|---|
| Listener header row | Listener id, protocol chip (HTTPS / HTTP / gRPC), address (mono), stream kinds, route count, total live req/s when available |
| Route | Route id as a link to the route editor. Declared client chips after U5c. |
| Match | Method chips, host (or "any host"), path (mono, truncated with the full text in `title`) |
| Pipeline | One chip per step kind (auth, rate limit, cache, …), with its ids in the chip's tooltip; more than 3 chips collapse to "+N" |
| Upstreams | Per backend: id, a weight bar and its share in % |
| Live | req/s, 5xx %, p95 (prefixed "≥" when capped); "—" without a feed, never 0 |

Rules for special rows and states:

- A listener without routes shows one "No routes" row.
- Routes whose listener is missing sit under a header row "Unknown listener X" with the warning tone.

**Upstreams section:** a responsive grid of cards under the table. Each card holds:

- the id link, transport chip and SNI;
- "missing" in the danger tone;
- instances with weight bars;
- "used by" route chips;
- a live line.

**Selection:** hovering or focusing a route row highlights its path on the map. Clicking the row (not the link) **selects** the route. The map keeps the highlight, and the load chart (U5b) filters to that route. Esc or a second click clears the selection. The selection state lives in `TrafficMapPage`.

**Responsive:** below 900 px the table becomes stacked route blocks, one block per route, with the same fields as label/value pairs.

**Style:** use only the existing tokens (`--color-primary`, `--color-surface`, `--color-surface-subtle`, `--color-muted`, `--color-warning`, `--color-danger`, `--radius-card`, `--shadow-card`, `--space-*`). Add no new colours. Chips reuse the `Badge` component's tones.

## 5. U5b — traffic-load history and the weekday × hour chart

### 5.1 Recording (local console)

- **Recorder:** a new history recorder runs **whenever the console runs**, independent of the on-demand 5 s poller (which keeps its 120 s idle stop).
  - It scrapes gatewayd `/metrics` every **60 s**. It uses the same loopback target rules, fetch limits and parser as `traffic.py`.
  - It reads only `requests_total` and does not need the other families.
- **Increase per interval:**
  - Between two consecutive scrapes, the recorder takes the increase per route of all requests, of the 4xx class and of the 5xx class. A counter reset counts the new value, as `increase()` does today.
  - Two scrapes more than **150 s** apart are a gap. That interval is not counted, and nothing is interpolated.
  - A counted interval adds its increases and its length in seconds (`covered_s`) to the **UTC hour that contains the later scrape**.
- **Store:** an SQLite file `STATE_DIR/traffic-history.sqlite` (standard library `sqlite3`, no new dependency), created with mode 0600. The table is `hourly(hour_utc INTEGER, route TEXT, requests INTEGER, r4xx INTEGER, r5xx INTEGER, covered_s INTEGER, PRIMARY KEY(hour_utc, route))`.
  - `hour_utc` is the hour start in epoch seconds.
  - Coverage is per hour, not per route. It is stored on a row with the reserved route `""`, which also holds the hour's total requests, so an hour with coverage but no traffic still exists.
  - Writes are one transaction per scrape, run off the event loop.
- **Retention:** rows older than **36 days** are deleted once per hour.
- **Bounds:** at most **1,000** route ids per hour. Further ids fold into the reserved id `"(other)"`.
- **Failure:** if the file cannot be opened or written, the recorder logs once per hour and keeps running. The history API then answers `{available:false, reason:"history_unavailable"}`.
- **Privacy:** only route ids and counts are stored. No IPs, User-Agents, paths or hosts.

### 5.2 API

`GET /api/runtime/traffic/history?route=<id>` (session required, like `/api/runtime/traffic`). If `route` is absent, the answer covers all routes.

```json
{ "available": true, "days": 35, "now_ms": 0,
  "hours": [ { "t_ms": 0, "requests": 0, "r4xx": 0, "r5xx": 0, "covered_s": 0 } ],
  "routes": ["orders", "users"] }
```

- **`hours`:** every hour from now − 35 days to now that has coverage, ascending. Hours without coverage are absent.
- **`routes`:** every route id seen in the window, so the filter can offer routes that no longer exist in the draft. The console marks those "(not in configuration)".
- **When unavailable:** `available:false` with the existing reasons (`telemetry_disabled`, `metrics_unreachable`, …) when no history exists yet and the gateway cannot be scraped, or `history_unavailable` (§5.1).

### 5.3 Folding into cells (browser)

- **Time zone:** each hour is placed in the browser's local time zone. The cell is (weekday, hour) of the hour's start in local time; Monday is the first row.
  - For a zone with a non-whole-hour offset, an hour lands in the local hour that contains its start. The chart's footnote says so.
- **Requests cell:** `sum(requests) / sum(covered_s) × 3600` over the hours in that cell, which is requests per hour, coverage-weighted. Partial hours count for what they covered.
- **Error-rate cell:** `sum(r5xx) / sum(requests)`. If requests are 0, the cell reads "no requests".
- **No data:** a cell with no covered hour is "no data". It is drawn as an outlined empty cell, never as 0.
- **Days:** the tooltip says how many of the 5 matching days contributed.

The fold is a pure function `foldHeatmap(hours, timeZone)` with unit tests:

- a DST change;
- a +05:30 zone;
- partial coverage;
- an empty input;
- a counter-reset day.

### 5.4 Chart (`TrafficLoadCard`)

- **Placement:** a card between the map and the Topology table. The title is **"Traffic load"**, and the subtitle reads "requests per hour by weekday and hour, average of the last 35 days".
- **Controls:**
  - a segmented switch, **Requests** / **Error rate**;
  - a route select, "All routes" / one route, which follows the table selection (§4.3).
- **Grid:** 7 rows (Mon … Sun) × 24 columns, with hour labels at 0, 6, 12 and 18. Cells are square, minimum 14 px with a 3 px gap, and the grid scrolls horizontally on narrow screens.
- **Colour, Requests:** 5 steps from `--color-surface-subtle` to `--color-primary`, with mixes in between made by `color-mix()` on those two tokens. A step is the cell's share of the largest cell: 0 < x ≤ 20 %, ≤ 40 %, ≤ 60 %, ≤ 80 %, ≤ 100 %.
- **Colour, Error rate:** fixed thresholds 0, < 0.1 %, < 1 %, < 5 %, ≥ 5 %, from `--color-surface-subtle` to `--color-danger`. A cell with exactly 0 % uses the lightest step.
- **Legend:** "Fewer ▢▢▢▢▢ More" for Requests, with the threshold labels for Error rate. "No data" gets its own swatch.
- **Tooltip:** on hover and keyboard focus, for example "Mon 14:00–15:00 · 1,240 requests/hour · 5 of 5 days" or "… · 0.42 % errors (52 of 12,400)".
- **Accessibility:**
  - The grid is a `role="grid"` with a roving tabindex; arrow keys move between cells. Each cell has an `aria-label` with the tooltip text.
  - A visually hidden `<table>` holds the same numbers as the text alternative.
  - Colour is never the only carrier, because the label and tooltip carry the value.
- **States:**
  - loading: a skeleton grid;
  - unavailable: the existing notice style with the reason;
  - fewer than 7 days of data: a note, "Averages become steadier after 35 days of history".
- **Refresh:** on mount and every 5 minutes while visible.
- **Modes:**
  - Example mode: the chart uses a deterministic 35-day fixture, with a weekday business-hours pattern, a quiet weekend and one error spike.
  - Managed mode: the card is not rendered.

## 6. U5c — declared client types on routes

### 6.1 Configuration field

- **Field:** `Route.clients`, an optional list of `web`, `mobile`, `application` and `partner`. It holds at most 4 values, no duplicates, sorted on output, and is never written when empty.
- **No `others` value:** `others` is not a value; a route without the field counts as Others.
- **Where it changes:** the Rust model (`#[serde(default, skip_serializing_if = "Vec::is_empty")]`), the JSON schema, the TypeScript validator, and a shared parity vector file `contracts/config/test-vectors/route-clients-parity-v1.json`, used by both the Rust and the web-console parity tests. The vector cases are:
  - empty;
  - each value;
  - all four;
  - a duplicate (refused);
  - `others` (refused);
  - an unknown value (refused);
  - more than 4 (refused).
- **Capability:** a new managed capability name, **`route_clients`**. The control plane already refuses to send a document that uses a capability a node lacks, so an older node never receives it. Standalone `gatewayd check` accepts the field. Tests must not pin the capability count or order.
- **No runtime effect:** the compiled route carries the field only for `explain` output; no request decision and no metric label reads it. A test asserts that two configurations differing only in `clients` route a request identically.

### 6.2 Editing

The route editor gets a **Client types** multi-select (checkbox group), with the four values and a hint: "Leave empty for Others. Descriptive only; does not change how traffic is handled." The managed console reads and edits the same field through the shared editor.

### 6.3 Map client groups

- **Client nodes:** the Clients column becomes up to five nodes: **Web, Mobile, Application, Partner, Others**, in that order.
  - A group is drawn only when at least one route serves it, by declaration or (U5d) by observation.
  - Each group connects to the listeners of the routes it serves.
  - The edge weight comes from live traffic when available, otherwise from the minimum stroke.
- **Hover:** hovering or focusing a group highlights its routes on the map and in the table.
- **Icons** (lucide, already a dependency):
  - Web: `Globe`;
  - Mobile: `Smartphone`;
  - Application: `Server`;
  - Partner: `Handshake`;
  - Others: `CircleHelp`.

## 7. U5d — observed client types

### 7.1 Classification (gateway)

`client_class(user_agent: Option<&[u8]>) -> ClientClass`, a pure function in `gateway-telemetry`. It looks at only the first **512 bytes**, matches ASCII case-insensitively, and allocates nothing. The first rule that matches wins:

| Order | Class | Rule (substring of the User-Agent) |
|---|---|---|
| 1 | mobile | `CFNetwork`, `okhttp`, `Dart/`, `Dalvik/`, `ReactNative`, `Expo`, `Alamofire`, or a browser token **together with** `Mobile` / `Android` / `iPhone` / `iPad` |
| 2 | web | `Mozilla/` with one of `Chrome/`, `Firefox/`, `Safari/`, `Edg/`, `OPR/` |
| 3 | application | `curl/`, `Wget/`, `python-requests`, `python-httpx`, `aiohttp`, `Go-http-client`, `Java/`, `Apache-HttpClient`, `node-fetch`, `undici`, `axios/`, `PostmanRuntime`, `insomnia`, `grpc-` |
| 4 | others | anything else, or no User-Agent |

- **Partner is not observed:** a User-Agent cannot identify a partner, so Partner stays declared-only.
- **Shared cases:** the classification table lives in `contracts/traffic/test-vectors/client-class-v1.json`, with real User-Agent strings and their expected class. The Rust unit test reads it.
- **Best effort:** the docs state that the class is a guess that any client can spoof, and that it is never a security control.

### 7.2 Counting and console

- **Counter:** a new family, `client_requests_total{route,client_class}`. `client_class` is one of 4 values, so the series count is bounded by routes × 4. It is incremented once per request, next to `requests_total`, and added to the `BUILT_IN` names list.
- **Console:** `traffic.py` reads the family and adds `clients: [{route_id, client_class, rps}]` to `/api/runtime/traffic`. The map's client groups show their req/s when live (local mode).
- **Old gateways:** an older gatewayd without the family gives no `clients` entries, and the map falls back to declared groups only.
- **History:** the client class is not added to the load history (§5).

## 8. Testing

| Part | Tests |
|---|---|
| U5a | `layout.test.ts`: gaps 120 / 240 and per-edge growth, group order, group box geometry. `topology.test.ts`: `listenerGroup` cases. Page tests: table rows grouped and ordered, search filter count, special rows, selection (hover, click, Esc), the stacked layout under 900 px, accessible names. |
| U5b | Python: the recorder's increase, gap and reset rules, the hour attribution, the retention delete, the 1,000-route fold, file mode 0600, the write-failure path, and the history API (session required, route filter, `routes` list). TypeScript: `foldHeatmap` cases (§5.3), the colour steps, the card states, keyboard navigation and the hidden table, and the example fixture. |
| U5c | Rust and TypeScript parity on the shared vector; the schema round trip; the capability gate in the control plane (an old node is not sent `clients`); the "no runtime effect" test; the editor multi-select; the map client groups and hover highlight. |
| U5d | A Rust unit test over `client-class-v1.json`. A metrics render test for the new family. An integration test that sends browser, mobile, curl-style and empty User-Agent requests and reads the counter. A console test that `/traffic` carries `clients`, and that it falls back when the family is absent. |

No load tests or benchmarks.

## 9. Slices and order

| Slice | Content | Depends on |
|---|---|---|
| U5a | §4: spacing, listener groups, topology table, selection | — |
| U5b | §5: recorder, store, history API, `TrafficLoadCard`, example fixture | U5a (selection state) |
| U5c | §6: `clients` field end to end, capability, editor, client group nodes | U5a |
| U5d | §7: classifier, counter, console `clients`, live client groups | U5c |

U5a and U5b are console-only. U5c touches the config contract (Rust, schema, TypeScript, control plane). U5d touches the gateway data path. Each slice is one branch, one PR and one merge.

## 10. Documentation

- `docs/IMPLEMENTATION_PLAN.md` gets a U5 entry with four boxes.
- `docs/OPERATIONS.md` describes the history file (location, retention, privacy) and the new metric family.
- The configuration reference describes `clients`.
- `docs/DOCUMENTATION_CHANGELOG.md` gets one entry per merged slice.
