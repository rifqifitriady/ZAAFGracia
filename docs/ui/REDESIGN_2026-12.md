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
┌──────────┐  workspace context · chips          ( find in draft )     date
│  logo    │  ┌───────────────────────────────────────────────────────────┐
│ ┌──────┐ │  │ schema · Rust validation · draft      Validate Explain Apply│  draft bar
│ │ user │ │  └───────────────────────────────────────────────────────────┘
│ └──────┘ │  Overview                                       (h1, in <main>)
│ ▸ nav    │  [Listeners][Routes][Upstreams][Policies][Plugins]   KPI row
│ ███tab═══│  ┌ draft changes ─────────────┐ ┌ coverage ─┐ ┌ workspace ┐
│ ▸ nav    │  │ diff against the base      │ │ rings     │ │ quick     │
│          │  └────────────────────────────┘ └───────────┘ │ actions   │
│ Log out  │  ┌ runtime metrics: empty until V7 ──────────┐ └───────────┘
└──────────┘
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
| Logout pinned at the bottom of the sidebar | Smart Home | Local mode only |
| User block in a lighter purple panel at the top of the sidebar | Flight | Local mode: initial, user name, role. Example mode: the example workspace |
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

- **User and Log out** moved from the header to the sidebar: the user block at the top (the name carries "Signed in as" for screen readers), Log out pinned at the bottom. Below 1200 px both are in the navigation drawer. Logging out still saves waiting edits first and asks before discarding unsaved ones.
- **Validate and Explain in example mode** share one visible reason, "Requires local console (U2)", which is each button's accessible description. Apply keeps its own, "Requires runtime apply (U3)".
- **Find in draft** is new. It searches IDs, hostnames, paths, endpoint addresses and policy kinds in the draft and opens the route, upstream or policy. It reads only the draft that is already loaded.

## 8. Verification (13 December 2026)

Checked here:

- Unit tests (Vitest): 215 passed in 21 files. New: `draft/diff.test.ts` (4), three Find in draft tests in `shell/AppShell.test.tsx`; the token test now reads 22 palette rows. One assertion moved: `LocalMode.test.tsx` checks the user name inside the main navigation with its full "Signed in as admin" text.
- Example-mode end-to-end (Playwright with axe, WCAG 2.0 to 2.2 A/AA tags) at 1440, 1024, 768 and 390 px: 66 passed, 2 skipped (drawer-only tests at 1440, as before). No axe violations and no page-level horizontal scroll on any tested page.
- Local-mode end-to-end against the real `gatewayd` and `zaaf-console`: 5 passed (forced password change, Rust error on a field, Explain, two-tab conflict banner, session loss keeps edits).
- Contrast: computed from the token values, listed in §2. White text on the inverted method chip in a selected route row: 4.70:1.
- DT Flow is the computed UI font when installed (checked by the existing font test).

Not verified here: Safari and Firefox, a physical phone, screen readers other than the accessibility tree that axe and Testing Library read, Windows scrollbars (a classic scrollbar in a long sidebar can leave a small gap between the active tab and the canvas), print.
