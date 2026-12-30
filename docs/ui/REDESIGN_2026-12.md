# Web console redesign: December 2026

Date: 13 December 2026. Status: implemented on branch `feat/console-redesign`. This note records the direction, the token changes, the layout and where each element comes from. It sits beside the [design system](DESIGN_SYSTEM.md) and the [UI/UX design](WEB_CONSOLE_DESIGN.md). Where they differ, this note describes the shipped console.

The owner gave three third-party dashboard shots as visual references:

| Name here | What it is |
|---|---|
| **Jobie** | "Jobie" job-portal admin dashboard template (by Peterdraw) |
| **Flight** | A flight-booking dashboard shot |
| **Smart Home** | A smart-home dashboard shot |

Only their visual language is used. No names, logos, illustrations, avatar photos, copy or data from them appear in the console.

## 1. Direction

- **Product.** A console where the person who runs a ZAAF Gracia gateway edits one draft configuration (listeners, routes, upstreams, policies), checks it with the Rust compiler and asks which route a request would take, before anything goes live.
- **Character.** Exact, unhurried, ribbon-bright.
- **World.** A gate and its passes. A route admits requests that match a host and path and sends them to an upstream, the way a ticket admits a passenger through one gate to one destination. The brand ribbon (violet to blue to cyan) is the one rich colour source.
- **Moments.** (1) The KPI row on the overview: five solid cards whose colours are named semantic tokens, carrying real draft counts. (2) The deep-purple inspector beside the routes list, showing the request path of the selected route step by step.
- **Signature.** The ticket notch: list rows for routes, upstreams and policies are white "passes" with a small half-circle cut on each side. It is used on those lists and nowhere else.

## 2. Token changes

Tokens live in `apps/web-console/src/styles/tokens.css`; the palette table in [DESIGN_SYSTEM.md §2](DESIGN_SYSTEM.md) is the source of truth and is checked by `tokens.test.ts`.

| Token | Before | After | Why |
|---|---|---|---|
| `canvas` | `#F6F4FB` | `#F3F2F7` | Jobie's light grey canvas, kept a touch toward the brand violet so white cards read as raised |
| `sidebar-top` | `#35236B` | `#3B2190` | Deeper, more saturated purple, as in all three references; now the solid sidebar fill |
| `sidebar-bottom` | `#24164F` | `#2C1870` | No longer a gradient end. Used for the inspector panel and pressed states on purple |
| `sidebar-selection` | `#5B438F` | `#5536B0` | Hover on the sidebar; the active item is now the canvas-coloured tab |
| `sidebar-raised` | (new) | `#4A2FA3` | The lighter panel for the user block at the top of the sidebar (Flight) |
| `kpi-teal` | (new) | `#0B7A99` | KPI accent: listeners |
| `kpi-blue` | (new) | `#2754F5` | KPI accent: upstreams; also a ribbon stop in the logo |
| `kpi-green` | (new) | `#17804F` | KPI accent: policies |
| `kpi-lime` | (new) | `#4D7C0F` | KPI accent: plugins |
| `--radius-card` | 22 px | 20 px | Brief: 16 to 20 px cards |
| `--radius-control` | 11 px | 12 px | Fields; buttons now use `--radius-pill` |
| `--radius-panel` | (new) | 28 px | The inset sidebar and the inspector panel |
| `--sidebar-width` | 232 px | 256 px | Room for the user block and the tab |
| `--shadow-card` | two layers | softer, wider | Jobie's soft card shadows |

Routes use `primary` (`#6941C6`) as their KPI colour. Purple stays the primary colour (ADR-009); DT Flow stays the only UI family, loaded with `local()` only.

Contrast of white text on each KPI fill, computed from the token values (WCAG relative luminance): `primary` 6.62:1, `kpi-teal` 4.93:1, `kpi-blue` 5.72:1, `kpi-green` 4.96:1, `kpi-lime` 4.99:1. White on `sidebar-top` 11.63:1, on `sidebar-raised` 9.43:1, on `sidebar-bottom` 14.27:1. `sidebar-muted` on `sidebar-top` 7.29:1, on `sidebar-raised` 5.91:1, on `sidebar-selection` 5.18:1. `muted` on `canvas` 5.68:1, `ink` on `canvas` 15.02:1, `primary` on `canvas` 5.94:1. All meet WCAG 2.2 AA for normal text.

## 3. Layout

```
┌──────────┐  workspace context            ( find in draft )   (A) admin       ▾
│  logo    │  date · chips                                        Administrator
│ ▸ nav    │  ┌───────────────────────────────────────────────────────────┐
│ ███tab═══│  │ schema · Rust validation · draft      Validate Explain Apply│  draft bar
│ ▸ nav    │  └───────────────────────────────────────────────────────────┘
│          │  Overview                                       (h1, in <main>)
│          │  [Listeners][Routes][Upstreams][Policies][Plugins]   KPI row
│          │  ┌ draft changes ─────────────┐ ┌ coverage ─┐ ┌ workspace ┐
│          │  │ diff against the base      │ │ rings     │ │ quick     │
│          │  └────────────────────────────┘ └───────────┘ │ actions   │
└──────────┘  ┌ traffic: empty until V7, link to the map ┐ └───────────┘
```

- **≥ 1200 px:** inset sidebar (16 px from the window edge, 28 px radius) and the workspace.
- **< 1200 px:** the sidebar becomes the existing drawer (focus trap, Escape, focus return). The top bar keeps the round menu button.
- **< 768 px:** the routes table becomes ticket cards and every grid is one column.

## 4. Where each element came from

| Element | From | Used in ZAAF Gracia |
|---|---|---|
| Deep-purple full-height sidebar, white icons and labels | Jobie, Flight, Smart Home | Sidebar |
| Active item as a canvas-coloured tab cut into the sidebar, with inverted corners | Jobie, Flight, Smart Home | Sidebar active item (`aria-current="page"` unchanged) |
| Sidebar as an inset rounded panel, detached from the window edge | Smart Home | Sidebar at ≥ 1200 px |
| Logout pinned at the bottom of the sidebar | Smart Home | Superseded by the user menu (§7): Log out is in the account menu at the top right |
| User block in a lighter purple panel at the top of the sidebar | Flight | Superseded by the user menu (§7): identity shows once, at the top right, at every width |
| User block (avatar, name, level) at the top right of the top bar | Jobie, owner's follow-up | Initials avatar on the brand colour, user name, "Administrator" badge, account menu |
| Proxy diagram: dark pill nodes, curved connectors, dotted service boxes, labelled edges | Traefik proxy diagram (owner's follow-up) | Traffic map (§9) |
| Light grey canvas; large-radius white cards with soft shadows | Jobie | All pages |
| Top bar with a pill search in the centre | Jobie | "Find in draft": a combobox over the draft's routes, upstreams and policies that opens the item |
| Date in the top bar | Smart Home | Today's date, right of the search |
| Row of colourful KPI cards: icon tile, label, big number | Jobie | Overview: listener, route, upstream, policy and plugin counts from the draft |
| Ring indicators | Smart Home | Overview "Coverage": routes with a policy, upstreams in use, policies in use. Each ring is a real ratio with its "n of m" text |
| Right-hand column with a welcome block and quick-action tiles | Smart Home | Overview: a workspace block (user or example workspace, source, gateway state) and tiles that run real actions: Validate draft, Explain a request, Export draft, Add route, Add upstream |
| List rows as separate white "ticket" cards with side notches | Flight | Routes table rows, upstream and policy lists |
| Highlighted purple detail panel beside the list | Flight | Route inspector (request path of the selected route) |
| Selected card shown inverted | Smart Home | The selected route row |
| Pill segmented control and filter chips above the list | Flight | Upstreams (all, in use, unused) and policies (all, rate limit, JWT) |
| Pill tags, outline pill buttons with arrows | Jobie | Status badges, diff tags, buttons; arrows on buttons that open another page |
| Green pill for the primary row action | Flight | Not on buttons, see §5. Green marks positive status (no errors, saved, in use) |

## 5. Deliberately not adopted

- **Invented charts and figures.** The references have line, bar and gauge charts with time series. The console has no runtime telemetry until V7, so the chart slot is an honest empty state ("Runtime metrics arrive with gateway telemetry (V7)") that also carries the disconnected notice. No sparklines, no percentages that are not a real ratio.
- **Notification and message buttons with counters (Jobie).** There is no notification source. Round icon buttons that do nothing would be fake.
- **Avatar photos (all three).** The user is shown as an initial on a tile; the console has no profile pictures.
- **Page title inside the top bar (Jobie).** The `h1` stays the first element of `<main>`, so the skip link lands on the page heading and every heading sits inside the main landmark. The top bar shows the workspace context in that place instead.
- **Greeting headline ("Welcome Annie!", Smart Home).** The welcome block keeps its place and role but is titled by context ("Workspace"), per the unslop rule against greeting headlines.
- **Green buttons for row actions (Flight).** In this console green means a passed check or a saved draft. A green "Edit" or "Delete" would read as a status. Row actions stay purple outline pills; delete stays the danger outline.
- **Illustrations, decorative dot patterns and stock art (Smart Home, Flight's world map).** They describe nothing in the product.
- **The reference purple gradients.** The sidebar and the overview banner were gradients before; both are now solid. The only multi-hue element is the logo itself, shown as it is.
- **Uppercase, tracked labels and side-stripe borders.** The old inspector steps used both. Steps are now numbered tiles, because the request path really is an ordered sequence.
- **An icon rail for tablet widths.** The existing drawer below 1200 px is kept: it already has focus trapping, Escape and focus return, and a second navigation landmark would duplicate "Main navigation".

## 6. Accessibility notes

- The sidebar stays one `<nav aria-label="Main navigation">`; the current page keeps `aria-current="page"`. The focus ring on the purple sidebar is white; on the canvas-coloured tab it is the primary purple, drawn inside the tab.
- The skip link, the single polite schema status, the local `role="status"` save and validation badges and the `role="alert"` conflict and error banners are unchanged in behaviour.
- Overview panels do not add live regions.
- Every ring has its value as text beside it; the SVG is decorative.
- Transitions use `--transition-fast`, which is 0 ms under `prefers-reduced-motion: reduce`.

## 7. Behaviour that moved

- **User and Log out** live in the user menu at the top right of the top bar, at every width (on phones the avatar alone, with the name and level in its accessible name). The trigger shows an initials avatar on `--color-primary`, the user name and a level badge. The level is a typed `ConsoleRole` on the session ("Administrator" is the truth for U2's single local user), so C1/RBAC can supply real roles. The React Aria menu has **Change password** and **Log out**. Log out still saves waiting edits first and asks before discarding unsaved ones. Change password opens the existing page in a voluntary mode (its own title and intro, Cancel back to the console); the loaded console and its unsaved edits stay mounted behind it, as they do after a session loss. Example mode shows "Example workspace · not signed in" with no menu. The sidebar user panel and pinned Log out from the first pass were removed, so the identity is not shown twice.
- **Validate and Explain in example mode** share one visible reason, "Requires local console (U2)", which is each button's accessible description. Apply keeps its own, "Requires runtime apply (U3)".
- **Find in draft** is new. It searches IDs, hostnames, paths, endpoint addresses and policy kinds in the draft and opens the route, upstream or policy. It reads only the draft that is already loaded.

## 8. Verification (13 December 2026, after the late fixes and the follow-up)

Checked here, on the final commit:

- Unit tests (Vitest): 258 passed in 25 files.
- Example-mode end-to-end (Playwright with axe, WCAG 2.0 to 2.2 A/AA tags) at 1440, **1200**, 1024, 768 and 390 px: 111 passed, 4 skipped (the two drawer-only tests at 1440 and 1200). The 1200 px project covers the rail-plus-narrow-workspace band.
- Local-mode end-to-end against the real `gatewayd` and `zaaf-console`: 7 passed, including the draft bar at 1200 px and the user menu (role, both items, axe, voluntary password page and Cancel).
- The no-horizontal-scroll check measures with any `overflow-x` clip switched off, and a self-test proves it reports a too-wide element. The global `overflow-x: clip` was removed.
- Layout checks: the draft bar's checks never overlap its actions; every KPI label and value stays inside its card; the find field, menu button and user menu use `--color-control-border` (3.37:1).
- Bundle: main JS 739.9 kB (gzip 225.2 kB), under the 800 kB warning. Find in draft (60.4 kB) and the Traffic map (18.3 kB) load in their own chunks.
- Contrast: computed from the token values, listed in §2. White text on the inverted method chip: 4.70:1. Traffic map nodes: white on `sidebar-bottom` 14.27:1, `sidebar-muted` on it 8.95:1; edges and edge labels in `muted` on white 6.32:1.
- DT Flow is the computed UI font when installed (existing font test).

Late fixes folded in (on top of `a6f7630`): the draft bar wraps by its own width; KPI cards lay out by their own width (container query, stacked below 200 px); the overflow clip is gone; control boundaries use `control-border`; the overview panels and list filters have tests. Backlog items done: Find in draft is lazy-loaded; the routes table region is "API Routes table"; dead styles and strings removed; masks use `black`; ExplainPage re-indented; filters render no empty list.

Not verified here: Safari and Firefox (`mask`, `:has()`, container queries, SVG `paint-order`), a physical phone, real screen readers, Windows scrollbars (a classic scrollbar in a long sidebar can leave a small gap by the active tab), print.

## 9. Traffic map

Adapted from the Traefik proxy diagram the owner sent: dark pill nodes on a light card, curved connector arrows, dotted group boxes for services and their instances, and labelled edges. Everything comes from the current draft.

**Left to right.**

| Column | What it shows | Source |
|---|---|---|
| Clients | One pill | — |
| Listeners | Transport (`HTTP/1.1`, `HTTP · h2c`, `HTTPS · HTTP/1.1`, `HTTPS · h2`), ID and address, and stream chips only where they apply, drawn inside labelled group boxes (HTTPS, HTTP, gRPC / HTTP/2; sorted by address inside a group) | `listeners[]`; stream rules below |
| Gateway | The ZAAF Gracia logo mark | — |
| Routes | Route ID, first host and match, and pipeline chips in the gateway's order: JWT, Rate limit, Lua (×n) | `routes[]`, `policy_ids`, `plugin_ids`; order from the V4/V5 spec ("route → JWT → local rate limit → Lua `before_upstream`") |
| Load balancing | One edge per backend reference, labelled "weight N · share" | `action.backend_refs` |
| Upstreams | A dotted "Service" box per backend: transport, TLS and SNI, "Not used by any route" or "Not in the draft", with its instances (address, TLS chip, share of the upstream) | `backends[]`, `endpoints[]`, `tls` |

**Stream kinds** follow the repository README's V3 rules, per listener, from the upstreams its routes reach:
- gRPC needs `http2: true` on the listener and an `HTTP2` upstream;
- WebSocket is HTTP/1.1 `Upgrade` only, so it needs an `HTTP1` upstream;
- SSE works on any route that reaches an upstream.

**Rendering.** SVG built by a small layout function (`src/traffic/layout.ts`); no graph library was added.
- Columns are stacked and centred, and edges are horizontal S-curves.
- On narrow workspaces (the 1200 px rail band, tablets) the drawing scrolls sideways inside its own labelled region; the page itself never overflows.
- On phones (< 768 px) the table is the whole map.
- Column gaps are 120 px between Clients, Listeners, Gateway and Routes, and widen by 8 px per edge over four, up to 240 px, each gap from its own edge count. The gap to the upstreams stays 120 px.
- The text alternative is a table named "Topology": routes under listener header rows, with a search box, a "N of M routes" count, pipeline chips, weight bars and live numbers, then a card per upstream. Hovering or focusing a route row lights its path on the map; clicking the row selects it and keeps the highlight until a second click or Esc. Below 900 px each route becomes a stacked block.

**Links and keyboard.**
- Route nodes link to the routes inspector, and service headers to the upstream editor.
- Each link's name is its visible text: "Route echo-route" contains the visible ID, and "Service echo" is the visible title. Long names are clipped, not shortened, which satisfies Label in Name.
- The descriptive text over a node is outside the link, hidden from assistive tech and from pointer events.
- Focus draws a primary ring around the node. Listener, gateway and instance shapes are not interactive and are hidden from assistive tech.

**Text alternative.** The "Topology" table gives the same topology as text:
- each listener is a header row with its ID, group chip, address, transport, stream kinds and route count, in the order of the group boxes; under it, one row per route (host, every method, every match path, pipeline chips with policy IDs in the tooltip and as hidden text for screen readers, where it sends traffic with weight bars and shares, and its live numbers; "—" when nothing is measured, never 0);
- then one card per upstream, with its TLS/SNI, the routes that use it and its instances.

Routes on a listener that is not in the draft sit under an "Unknown listener X" header row.

**Traffic load.** A card between the map and the table shows the load as a 7 × 24 grid (Monday first, hours 0 to 23 in the browser's time zone): the average of the last 35 days of the recorded history, as requests per hour or as the share of 5xx responses. Colours are mixes of `--color-surface-subtle` with `--color-primary` (requests: five steps by share of the busiest cell) or `--color-danger` (error rate: fixed steps 0, < 0.1 %, < 1 %, < 5 %, ≥ 5 %). A cell without data is an outlined empty cell, never a zero. The route select follows the table selection and the other way round; a route that is only in the history (not in the draft) can be chosen in the select and then selects no row. Hovering or focusing a cell writes its value under the grid; the grid moves with the arrow keys, Home and End, and the same numbers are in a table hidden for screen readers. In forced colours the steps are told apart by system colours and a frame that grows with the step. The managed console does not draw the card.

**Highlight precedence.** When several things point at a route, pointer hover wins, then keyboard focus, then the selection. A focused node that the highlight would dim stays at full strength.

**Forced colours.** The selected row gets a thick start border in the system `Highlight` colour and a lit or hovered row a dashed `CanvasText` outline, because shadows and backgrounds are dropped.

**Live traffic.**
- `TrafficMetrics` (optional `requestsPerSecond`, `errorRate`, `p95LatencyMs`) and `TrafficFeed` (per route and per upstream, with `observedAt` and `windowSeconds`) are the typed shape for the future feed.
- The page takes an optional `feed`; with one, edges carry the numbers as labels and get thicker with the request rate.
- Nothing passes a feed today, so the page shows: "Live traffic appears when the console is connected to a running gateway with telemetry (V7 + U3)".
- A dash animation exists only for edges with live numbers and is off under reduced motion.

**Planned capabilities** sit in a collapsed legend below the map, as greyed, dashed pills, each with the task that adds it. They are never drawn on the map:

| Capability | Task |
|---|---|
| Auto-discovery | R1–R3 |
| ACME / Let's Encrypt | R5 |
| TCP and UDP | R6 |
| HTTP/3 | R7 |
| OpenTelemetry export | V7, FR-38 |
| Canary and mirroring | R4 |

**Navigation.**
- "Traffic map" sits in the sidebar right after Overview: it is a view of the whole draft that works today, so it does not belong with the planned items.
- The planned "Diagnostics & Topology" child of Reverse Proxy & Ingress stays: it covers provenance and desired-versus-active state, which need a runtime.
- The overview's Traffic card links to the map.

**Not adopted from the Traefik reference:**
- the "Your infrastructure" title (the column caption "Upstreams" does the job);
- the Let's Encrypt and orchestrator nodes (planned, so in the legend only);
- the canary and mirroring edges (R4).
