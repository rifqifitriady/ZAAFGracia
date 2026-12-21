# Evidence: managed console, U3m-a

Browser evidence of the managed console (`zaaf-console-managed` serving `apps/web-console`), kept apart from the
design concepts in `docs/ui/concepts/`. Every image here was taken by a test from a real browser, never drawn, and
every name, id, hash and node in them comes from the scripted fake stack (`apps/web-console/scripts/managed-fake-stack.py`).

## What was run

```sh
cd apps/web-console
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
ZAAF_E2E_EVIDENCE=1 ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake     # all four widths, 152 tests: 38 per width, 35 screenshots per width
```

The screenshots are written to this folder only when `ZAAF_E2E_EVIDENCE=1` is set. A run without it (the ordinary
`ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake`) writes them to `apps/web-console/test-results/managed-fake/`, so
that running the suite never changes the files committed here. Re-run with the variable only to refresh the evidence,
and commit the images that changed for a reason (a screen that changed), not the ones that only differ by a pixel or two.

Date: 2026-12-21 (the images of states that did not change were taken on 2026-12-17 and are kept as they are). Playwright 1.65.1 with Chromium (headless shell build 1255), Node 24.16.0, Python 3.15.0,
`@axe-core/playwright` with the WCAG 2.2 AA tags. The commit is the one that stored this folder
(`git log -1 --format=%H -- docs/evidence/console-u3-managed`). The Playwright reports and traces of a run are not
stored: this folder keeps the images, and the command, the date and the versions above are what a reader needs to
repeat the run.

The stack is the real console server (`zaaf-console-managed`) serving the built console under its
Content-Security-Policy, a fake OpenID Connect identity provider (the same one the server's own tests use) and a
scripted fake control plane, with a small control server that a test uses to say what the control plane answers.
One worker, and every test starts from a reset of the stack. One thing differs from a production server: the
sign-in rate limit of the console server (a burst of 20, then one every 2 seconds per client address, covered by
the server's own tests) is lifted, because the suite signs in about 150 times from one address within minutes.

## What the runs check

- Every state of the derived fleet status (section 10 of the spec), the three role levels, the sign-in failures,
  the control plane being down and coming back, a session that ends, node-supplied hostile text, and every read-only page.
- On each screenshot: no axe violation (wcag2a, wcag2aa, wcag21a, wcag21aa, wcag22aa) and no horizontal page scroll.
  For the whole of each test: zero Content-Security-Policy violation reports and no uncaught exception.
- Every entry of the sidebar that can be opened, inside a set and outside one, and My access in the account menu,
  open a page and never "Page not found" (axe and the scroll check run on each of them, without a screenshot).
  An entry that cannot be opened (Traffic map) is shown disabled with its reason.

## Files

`screenshots/<width>/<name>.png`, for the widths `w1440`, `w1024`, `w768` and `w390`:

| Name | State |
|---|---|
| `sign-in`, `sign-in-denied`, `session-ended` | Signed out, identity provider denied, session ended with a sign-in panel |
| `deployment-sets`, `no-access` | Set list with fleet state, a user with no role |
| `role-viewer`, `role-editor`, `role-publisher` | Disabled editor entries and Publish with the reason for each role |
| `fleet-unknown`, `fleet-unknown-unreadable`, `fleet-active`, `fleet-canary-soak`, `fleet-canary-gate-closed`, `fleet-halted`, `fleet-blocked`, `fleet-refused`, `fleet-retrying`, `fleet-incompatible`, `fleet-no-nodes`, `fleet-partial`, `fleet-pending`, `fleet-stale`, `fleet-unpublished` | The fleet states of the overview card |
| `revisions`, `revision-viewer`, `rollouts`, `rollout-canary`, `rollout-halted`, `policy` | Configuration tabs |
| `api-gateway-nodes`, `untrusted-text` | Nodes panel, hostile node text shown as text |
| `activity`, `activity-drawer`, `my-access`, `control-plane-down` | Activity, entry drawer, My access, outage card |

## What running it under the policy found

This was the first time the production build ran under the console server's Content-Security-Policy in a real browser.
It found four defects, fixed with the suite: the schema validator (Ajv builds it with `new Function`, which the policy
forbids) is now built on first use, not when the module loads; react-aria's press handling added a `<style>` element
that `style-src 'self'` blocks, so `index.html` claims the id it checks and `global.css` carries its rule; the tab panel
of Configuration kept the DOM id of the first tab, so `aria-controls` pointed at an id that no longer existed; and at
390 px the page scrolled sideways (visually hidden text inside a table escaped its scroll region, and a grid column
grew with a wide child).

## Real stack smoke

`ZAAF_E2E_MANAGED=1 PG_BIN=<postgresql 17 bin> ZAAF_GATEWAYD=<gatewayd> pnpm test:e2e:managed` (port 8095, one width) signs in
against PostgreSQL 17, the real control plane and a real `gatewayd`, with the same console server and the fake identity
provider: a viewer reads the set list, the revisions and the audit trail (axe finds nothing), a user with no role is told
so, and an admin sees the editor family disabled and signs out. It stores no screenshots. It was run on 2026-12-21: 3 passed,
and the 4 tests of `python/managed-console/tests/test_real_control_plane.py` passed with `ZAAF_MANAGED_REAL=1`. The
`gatewayd` used was a debug build from an earlier revision of the repository, not one built from the commit that stored
this folder; the workflow `managed-console.yml` builds it from the commit, but GitHub Actions has not run it (billing), so
no CI result is claimed.

## Not covered here

Publish, rollback, the rollout policy editor, set creation and step-up (U3m-b, U3m-c); a real identity provider
(Keycloak); and the iOS Safari scroll lock of modal
dialogs, which react-aria injects as a style element that the policy blocks.

The manual part of NFR-11 (keyboard only, a screen reader, 200 % and 400 % zoom) has not been done. When someone does
it, record who, when, the browser and screen reader versions and the findings below this line.
