# Evidence: managed console, U3m-a and U3m-b

Browser evidence of the managed console (`zaaf-console-managed` serving `apps/web-console`), kept apart from the
design concepts in `docs/ui/concepts/`. Every image here was taken by a test from a real browser, never drawn, and
every name, id, hash and node in them comes from the scripted fake stack (`apps/web-console/scripts/managed-fake-stack.py`).

## What was run

```sh
cd apps/web-console
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
ZAAF_E2E_EVIDENCE=1 ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake     # all four widths: 244 tests, 211 passed and 33 skipped (the 11 write scenarios that run at 1440 px only are skipped at the other three widths); 61 tests per width at 1440 px, 50 at each of the others. The images in this folder were taken by the earlier run of 240 tests (52 screenshots at 1440 px, 50 at each of the others); the one test added since, the publish dialog on a short screen, takes one more screenshot per width that is not stored here
```

The screenshots are written to this folder only when `ZAAF_E2E_EVIDENCE=1` is set. A run without it (the ordinary
`ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake`) writes them to `apps/web-console/test-results/managed-fake/`, so
that running the suite never changes the files committed here. Re-run with the variable only to refresh the evidence,
and commit the images that changed for a reason (a screen that changed), not the ones that only differ by a pixel or two.

Date: 2026-12-24 for the run above and for the ten new states listed below. The older images were not replaced by this run: they were taken on 2026-12-17 and 2026-12-21 and are kept as they are, so a page that gained content since then (the Overview pages now carry a "Current revision" card) still shows its earlier layout in them. Playwright 1.65.1 with Chromium (headless shell build 1255, Chromium 159.0.8154.6), Node 24.16.0, Python 3.15.0, PostgreSQL 17.12,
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
  Every entry can now be opened (the Traffic map included).

## Files

`screenshots/{width}/{name}.png`, for the widths `w1440`, `w1024`, `w768` and `w390`:

| Name | State |
|---|---|
| `sign-in`, `sign-in-denied`, `session-ended` | Signed out, identity provider denied, session ended with a sign-in panel |
| `deployment-sets`, `no-access` | Set list with fleet state, a user with no role |
| `role-viewer`, `role-editor`, `role-publisher` | Disabled editor entries and Publish with the reason for each role |
| `fleet-unknown`, `fleet-unknown-unreadable`, `fleet-active`, `fleet-canary-soak`, `fleet-canary-gate-closed`, `fleet-halted`, `fleet-blocked`, `fleet-refused`, `fleet-retrying`, `fleet-incompatible`, `fleet-no-nodes`, `fleet-partial`, `fleet-pending`, `fleet-stale`, `fleet-unpublished` | The fleet states of the overview card |
| `revisions`, `revision-viewer`, `rollouts`, `rollout-canary`, `rollout-halted`, `policy` | Configuration tabs |
| `api-gateway-nodes`, `untrusted-text` | Nodes panel, hostile node text shown as text |
| `activity`, `activity-drawer`, `my-access`, `control-plane-down` | Activity, entry drawer, My access, outage card |
| `review-valid` | Review and publish: the changes against the current revision and the validation badge with the content hash, publish enabled for a publisher |
| `review-invalid` | Review and publish with a draft the validator refuses: the reason, and publishing waits |
| `publish-result` | The result card after a canary publish, with the fleet following |
| `held-draft-prompt` (1440 px only) | After signing in again: the question about the edits the browser held while the session ended |
| `session-ended-unsaved` (1440 px only) | The sign-in panel when the session ended with edits that were not saved |
| `role-editor-enabled` | An editor: the editors open, Publish disabled with the role it needs |
| `role-publisher-enabled` | A publisher: the editors open and Publish enabled |
| `editor-link-as-viewer` | A viewer who follows an editor link reads why it is closed |
| `new-set-taken` | New deployment set: the name is taken |
| `new-set-empty-draft` | A new deployment set lands on the empty-draft page |

## What running it under the policy found

This was the first time the production build ran under the console server's Content-Security-Policy in a real browser.
It found four defects, fixed with the suite: the schema validator (Ajv builds it with `new Function`, which the policy
forbids) is now built on first use, not when the module loads; react-aria's press handling added a `<style>` element
that `style-src 'self'` blocks, so `index.html` claims the id it checks and `global.css` carries its rule; the tab panel
of Configuration kept the DOM id of the first tab, so `aria-controls` pointed at an id that no longer existed; and at
390 px the page scrolled sideways (visually hidden text inside a table escaped its scroll region, and a grid column
grew with a wide child).

## Real stack

`ZAAF_E2E_MANAGED=1 PG_BIN=/path/to/postgresql-17/bin ZAAF_GATEWAYD=/path/to/gatewayd pnpm test:e2e:managed` (port 8095, one width) signs in
against PostgreSQL 17, the real control plane and a real `gatewayd`, with the same console server and the fake identity
provider. `managed.spec.ts` (U3m-a): a viewer reads the set list, the revisions and the audit trail (axe finds nothing), a
user with no role is told so, and an admin sees the editors open and signs out. `publish.spec.ts` (U3m-b): an editor edits
and the real `gatewayd` validates, a publisher publishes generation 3; a draft equal to the current revision is refused
(409 `no_changes`); the real validator refuses a path with a query and names the pointer; two tabs of one editor get the
conflict banner from the control plane; a revision published while the review is open gets 412 and publishes nothing; the
role rules (a viewer reads why an editor link is closed, only a global admin creates a set, a set without a role is
"no such set", a write by a viewer is 403 with the role that was needed); the name rule of the new-set dialog. It stores
no screenshots. It was run on 2026-12-24: 12 passed, and the 10 tests of
`python/managed-console/tests/test_real_control_plane.py` passed with `ZAAF_MANAGED_REAL=1` (`-W error`).

The `gatewayd` used was a debug build from an earlier revision of the repository (built 2026-12-17), not one built from
the commit that stored this folder; the workflow `managed-console.yml` builds it from the commit. The workflow file was
extended for U3m-b (the tests of the scripted fake control plane, `contracts/diff/**` in the watched paths). The local runs
on this page are the evidence recorded here; it states nothing about CI results.

The other suites of the same run, on the same commit: `pnpm build` (types and validator checks, `tsc`, `vite build`,
chunk budget) passed; Vitest 128 files, 1884 tests passed; `eslint src` and `pnpm typecheck` clean;
`scripts/test_managed_fake_stack.py` 25 passed; the console server's own tests (`-W error`) 1259 passed and 10 skipped
(the real-stack file is skipped without its flag); `python/local-console/tests/test_diff_golden.py` 18 passed.

## Not covered here

Rollback, publish without a canary, halt, promote, the rollout policy editor and step-up (U3m-c);
a real identity provider (Keycloak); and the iOS Safari scroll lock of modal
dialogs, which react-aria injects as a style element that the policy blocks.

Real-stack scenarios of the U3m-b design (section 18 of the spec) that no test runs yet:

- A publish with a canary against nodes: the real stack registers no node, so the dialog says no canary node is
  registered and the publish goes to every node at once. The canary soak, the promotion after the soak and "Active only
  after the nodes report" are not seen against the real control plane, neither with the control plane's scripted gRPC
  nodes nor with a real `gatewayd serve --managed` node.
- A canary node that refuses the revision (NACK) halting the rollout, with the console never showing success.
- A real managed node reporting the generation after a publish (see "What the nodes scenario covered").
- A restart of the control plane and a restart of the console server in the middle of a session (signed out, the draft
  kept by the control plane).
- The identity provider being unavailable (`idp_unavailable`) against the real stack; the session-expiry cases run
  against the scripted fake only.
- A publish whose answer is lost, against the real control plane (the scripted fake covers it).

Force-promote with step-up and rollback (also section 18) belong to U3m-c.

The manual part of NFR-11 (keyboard only, a screen reader, 200 % and 400 % zoom) has not been done. When someone does
it, record who, when, the browser and screen reader versions and the findings below this line.

## Measured for the review page (R13)

The pointer diff of a 4 MiB document (16,000 routes, 3.99 MB of JSON) against a document that differs in every string
value (64,000 changes) ran in 14 to 22 ms in Chromium 159 (headless shell, 7 runs, the first one the slowest) and in 23
to 36 ms under Node 24.16.0 on an Apple M4. The same document with 160 changes (the `pointerDiff` performance case of
`src/managed/pointerDiff.test.ts`, which only asserts under 3 seconds and prints no time) took 13 to 25 ms in Chromium
and 21 to 31 ms under Node. The Chromium numbers come from a standalone bundle of `pointerDiff.ts` run in a blank page
with `performance.now()`, not from the review page, so they cover the diff itself and not the rendering of the result.
The page builds the first 200 changes of each group and offers the rest on request, so the first paint does not wait
for the full list. No worker was needed at this size; if the numbers on the owner's machines are worse than 1 second,
take the owner decision "diff in a worker" listed in the plan.

## Bundle size

Main chunk `index-*.js`: 778.52 kB at 9681adf (the figure recorded in the plan), 633.14 kB now (budget: 790 kB, checked
by `pnpm check:chunks`). The managed chunk `managedRoutes-*.js` is 134.78 kB. The standalone schema validator ended up in
its own chunk, `nativeValidator-*.js` (201.94 kB), loaded when a draft is first checked. `grep -c "new Function"
dist/assets/*.js` prints 0 for every chunk.

## What the nodes scenario covered

The real stack has no managed node: no scenario starts one, and the console server's configuration there has no
distributor listener. The canary path with nodes is covered against the scripted fake control plane (the scenario "edit
a route, validate and publish with a canary node, and watch the fleet follow" of `tests/e2e-managed-fake/managed-write.spec.ts`,
at four widths) and by the control plane's own distributor and rollout tests (`python/control-plane/tests`:
`test_distributor.py`, `test_rollouts.py`, `test_rollout_monitor.py`). A scenario with a real managed node is scheduled
for U3m-c, where the rollout scenarios need nodes anyway.
