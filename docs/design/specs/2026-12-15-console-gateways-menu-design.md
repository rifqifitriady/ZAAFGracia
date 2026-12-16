# Console "Gateways" menu group: design note

Date: 2026-12-15. Branch `feat/console-gateways-menu`. Scope: `apps/web-console` only.

## Goal

Turn the flat "Gateways" sidebar item into a group with four sub-menus and a page for each. Layouts follow
content references supplied by the owner (what to show), not another product's look: every page uses this
console's tokens, components, spacing and copy catalogue.

## Navigation and URLs

`nav.ts` gets a `NavGroup` "Gateways" (basePath `/gateways`, same pattern as "Reverse Proxy & Ingress
Controller", so expansion, `aria-expanded`/`aria-controls` and keyboard behaviour are the existing ones).

| Order | Label | Path | Backing |
|---|---|---|---|
| 1 | API Gateway | `/gateways/api-gateway` (+ `/:gatewayId`) | real data |
| 2 | Event Gateway | `/gateways/event-gateway` (+ `/virtual-clusters/:id`) | sample data |
| 3 | AI Gateway | `/gateways/ai-gateway` (+ `/dashboard`, `/consumption`) | sample data |
| 4 | Networks | `/gateways/networks` | sample data |

The old `/gateways` URL redirects (replace) to `/gateways/api-gateway`, so links, the Configuration page's
"check status" action and existing tests keep working. Sample-data sub-menus carry a quiet "Sample" tag in the
sidebar, as planned pages carry "Planned".

## API Gateway (real)

Extends `GatewaysPage`. A "Gateways" table (search by name or ID, type filter, column chooser, row menu) with one
row per gateway the console knows, which today is the single gateway of the draft: name from `metadata.name`,
deployment type "Self-managed", configuration source "Configuration file" ("Example draft" when the console has no local API, so the bundled example is not shown as a real file), data plane nodes from the runtime
(1 reachable, 0 not, "—" unknown), services = upstream count, analytics = metrics endpoint set, labels =
derived chips (log level, listener protocols) with "+N" overflow. The existing "Running gateway" and
"Draft, desired and active" cards stay below the table, unchanged. "New" is disabled with a written reason (a
gateway is a running `zaaf-gatewayd`; the console edits its draft). The row menu only navigates.

Detail page: breadcrumb, name, state badge, "About this gateway" card (ID with copy button, listeners, metrics
address), tabs Analytics (existing live-traffic card, local mode only) / Routes / Plugins (filter, table) /
Configuration (limits, timeouts), all from the draft. "New plugin" is disabled with a reason.

## Event Gateway, AI Gateway, Networks (sample)

No backend exists, so no request is made. Each page shows a "Sample data" badge in the header and a `role="note"`
notice, and ends with a "What this page will do / Prerequisites" card (the `PlannedPage` pattern, without
turning the route into a `PlannedPage`, because these pages show a layout). All sample rows live in
`src/pages/gateways/fixtures/{eventGateway,aiGateway,networks}.ts`; components import from there only.

- Event Gateway: about card, health counters, backend clusters and virtual clusters tables (filter), detail page
  for a virtual cluster with Configuration (key-value, format select) and Policies tabs.
- AI Gateway: view links Models / Dashboard / Consumption. Models: filter, gateway select, "Showing N models"
  (live region), card grid. Dashboard: time-range select, refresh (local only), tiles: model usage, provider
  usage, status codes, security report, token usage over time, consumer tokens, cost per consumer. Consumption:
  agents to providers flow. "New gateway" opens a form dialog (deployment-type cards in this product's own terms: managed node, standalone node, and two marked Preview because
  they have no backend; name, description, advanced settings) whose create button is disabled with a reason.
- Networks: filter, All/Ready/Initializing/Terminating segment (counts), sortable columns, column chooser, row
  menu (View details opens a read-only dialog; Attach transit gateway and Terminate open a "Preview only" dialog).

Mutating controls are either disabled with visible text or open the shared `PreviewDialog` ("Preview only,
nothing was changed"). The consumption page's "refreshing in N seconds" is not reproduced: nothing refreshes.

## Components reused / added

Reused: `PageHeader`, `Badge`, `Button`, `Segmented`, `Card`/`DataView` CSS, `ConfirmDialog` styling, React Aria
`Tabs`/`Menu`/`Modal` (already dependencies), existing tokens. Added, in `src/pages/gateways/shared/`:
`SampleNotice`, `PreviewDialog`, `RowMenu`, `ColumnChooser`, `CopyId`, `Chips`, and `charts/` (inline SVG/CSS
bar, stacked bar, donut and line charts, each a `figure` with a summary label and a data table). No new
dependency. Copy lives in `src/i18n/gatewaysMenu.ts`, merged into `strings` (precedent: `traffic/copy.ts`);
edits to `nav.ts`, `routes.tsx`, `paths.ts` and `strings.ts` are additive.

## Accessibility and responsive

Labelled controls, real tables with `scope`, captions or region names, scrollable regions focusable, charts with
text alternatives, no colour-only signal. Tables scroll inside their own container at phone width; cards and
toolbars wrap. Vitest covers nav, routes, badges, filters, empty states, redirect; Playwright adds the new
routes at all configured widths with axe, and the sidebar at 390 px.
