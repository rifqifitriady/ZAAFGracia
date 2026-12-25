# Evidence: managed console, U3m-a, U3m-b and U3m-c

Browser evidence of the managed console (`zaaf-console-managed` serving `apps/web-console`), kept apart from the
design concepts in `docs/ui/concepts/`. Every image here was taken by a test from a real browser, never drawn, and
every name, id, hash and node in them comes from the scripted fake stack (`apps/web-console/scripts/managed-fake-stack.py`).

## What was run

```sh
cd apps/web-console
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake     # all four widths: 344 tests, 302 passed and 42 skipped (86 tests per width; the write scenarios that run at 1440 px only are skipped at the other three widths); 57 screenshot files at 1440 px and 54 at each of the others
ZAAF_E2E_EVIDENCE=1 ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake tests/e2e-managed-fake/operations.spec.ts     # the run whose images are stored here: 92 tests, 89 passed and 3 skipped (the 61-second step-up scenario runs at 1440 px only)
```

The screenshots are written to this folder only when `ZAAF_E2E_EVIDENCE=1` is set. A run without it (the ordinary
`ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake`) writes them to `apps/web-console/test-results/managed-fake/`, so
that running the suite never changes the files committed here. Re-run with the variable only to refresh the evidence,
and commit the images that changed for a reason (a screen that changed), not the ones that only differ by a pixel or two.

Date: 2026-12-26 for the two runs above (the full suite on 62cc5b2 without the evidence variable, so it wrote nothing here, and the operations spec with it) and for the six new states of U3m-c listed below. The ten states of 2026-12-24 and the older images were not replaced: they were taken on 2026-12-17, 2026-12-21 and 2026-12-24 and are kept as they are, so a page that gained content since then (the Overview pages now carry a "Current revision" card) still shows its earlier layout in them. Playwright 1.65.1 with Chromium (headless shell build 1255, Chromium 159.0.8154.6), Node 24.16.0, Python 3.14.8 (the console server's virtual environment), macOS 27.3 on Apple silicon,
`@axe-core/playwright` with the WCAG 2.2 AA tags. The code under test is 62cc5b2; the commit that stored the folder is
`git log -1 --format=%H -- docs/evidence/console-u3-managed`. The Playwright reports and traces of a run are not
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
- The rollout operations (halt, force promote, rollback, the policy editor, Skip canary) for each role, with the answer to each
  write lost, and the step-up round trip: on each screenshot of them the same axe and scroll checks run.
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
| `halt-dialog` | A publisher opens "Halt the rollout of generation 6?" on an open canary rollout |
| `promote-dialog` | An administrator opens "Force promote generation 6?" on a halted rollout: the warning, what the nodes said, the typed set name one letter short (the confirm button disabled) |
| `rollback-dialog` | An administrator opens "Roll back to generation 4?": what is published, the number of changes, the draft box unchecked |
| `policy-editor` | An administrator edits the rollout policy: the canary soak field with its help and the staleness limit |
| `skip-canary` | The publish dialog of an administrator with "Skip canary" ticked and the set name typed one letter short |
| `step-up-panel` (1440 px only) | The force-promote dialog of a session whose sign-in is older than the step-up window: the "Confirm it is you" panel with "Sign in again" |

The six images of U3m-c are of dialogs and forms in the state a test reached; the page behind a dialog is the rollout, review or policy page. They are full-page captures, so a dialog that is taller than the window is cut at the window's edge: at 390 px the `skip-canary` dialog shows down to its typed-name field and its buttons are cut at the lower edge of the image, and at 1440 px the `step-up-panel` dialog is cut below the panel. A dialog scrolls inside itself (`overflow-y: auto`, a maximum height of the window less a margin); `managed-write.spec.ts` checks that the Publish and Cancel buttons of the publish dialog can be scrolled into view on a 320 px high window, but no test does this for the confirm buttons of these six states. The 390 px images were looked at once by eye: nothing is cut off sideways and the focus ring is on the field that has it. The sentences in them show a gap before each full stop; the strings of the catalogue have none, so this looks like the way the font is drawn in the headless browser (not investigated further).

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

Step-up against a real identity provider (Keycloak or another): whether it honours `prompt=login` and `max_age=0` and returns `auth_time` was never tried,
only the fake provider's `auth_time_offset` setting; the iOS Safari scroll lock of modal
dialogs, which react-aria injects as a style element that the policy blocks; Linux and systemd (every run here was on macOS); and a run of CI, which does not exist until the branch is pushed.

Real-stack scenarios of the design (section 18 of the spec) that no test runs yet:

- The canary soak with a non-zero soak and "Active only after the nodes report" against a real node: the real-node scenario
  sets the soak to 0, so the rollout is normally promoted before the page loads.
- A restart of the control plane and a restart of the console server in the middle of a session (signed out, the draft
  kept by the control plane).
- The identity provider being unavailable (`idp_unavailable`) against the real stack; the session-expiry cases run
  against the scripted fake only.
- A publish, halt, promote, rollback or policy write whose answer is lost, against the real control plane (the scripted
  fake covers all of them).
- A step-up against a real identity provider (see above).

## Manual accessibility pass (NFR-11): protocol and record

The automated checks (axe at four widths, the overflow measure, the keyboard paths of the dialogs in Playwright) do not
replace this. It is done once per release that changes a screen, by a person, and recorded here.

What to do, on the built console against the scripted fake stack. The Playwright command starts the same stack only for
the length of a test run and stops it afterwards, so start it by hand and leave it running:

- From `apps/web-console`, run `pnpm build`, then `../../python/managed-console/.venv/bin/python scripts/managed-fake-stack.py`
  (the Python of the console server's virtual environment; set up `python/managed-console` first) in a terminal that stays
  open. It is ready when `http://127.0.0.1:8094/health/ready` answers; stop it with Ctrl-C.
- Open `http://127.0.0.1:8094`. The fake identity provider signs in whoever it is told to: before choosing "Sign in with your organisation account", run
  `curl -X POST http://127.0.0.1:8196/idp -d '{"login_as":"adm"}'` for the administrator (`pub` is a publisher, `ed` an
  editor, `vera` a viewer). The header of `scripts/managed-fake-stack.py` lists every call the stack accepts.
- An open rollout: `curl -X POST http://127.0.0.1:8196/scenario -d '{"name":"open_rollout","set":"payments"}'`; add the
  same call with `"name":"nack"` to halt it. Reload the page afterwards.
- A sign-in older than the step-up window, for the "Sign in again" panel and the `?stepup=` notice: run
  `curl -X POST http://127.0.0.1:8196/idp -d '{"auth_time_offset":-300}'` before signing in, or sign in at
  `http://127.0.0.1:8098` (a second console of the same stack whose window is 60 seconds) and wait a minute. Set
  `{"auth_time_offset":0}` to sign in normally again.
- A write whose answer is lost: `POST /state` with a `write_faults` list (see the header of the script).

The steps:

1. Keyboard only, no pointer: reach and operate Halt, Force promote (type the name, confirm), the Roll back dialog
   (open it from the revision list and from a revision page, tick and untick the draft box, confirm), Edit policy
   (an invalid value, a valid one, Save), and Publish with Skip canary. Check that focus goes to Cancel when a dialog
   opens, stays inside it, and returns to the control that opened it; that Escape closes it only when nothing is being
   sent; that the disabled controls can be reached and say why.
2. A screen reader (one per platform you support, for example VoiceOver with Safari and NVDA with Firefox): each of
   the same dialogs is announced as an alert dialog with its title; the typed-confirmation field has its label and
   the reason the button is disabled; the "Sign in again" panel is read; the `?stepup=` notice is announced once after
   the return; the rollout state change after a halt or a promotion is announced once; the rollout page does not
   announce itself every 5 seconds.
3. Zoom to 200 % and to 400 % at a 1280 px window, and use a 320 px wide window: no content is lost, no sideways
   scrolling except inside a table, every dialog button stays reachable.
4. Forced colours (Windows High Contrast) and a reduced-motion setting: the disabled, focus and warning states are
   still visible without colour alone.

Record below, one block per pass:

| Date | Who | Browser and version | Screen reader and version | OS | Result per step (pass, or the finding) |
|---|---|---|---|---|---|
| (not done yet) | | | | | |

Any finding is an issue, with the step number, before the release it blocks is tagged.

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

## What the real stack covers for nodes and rollout operations

`tests/e2e-managed/operations.spec.ts` (one width, 1440 px, the real control plane behind the real console server) has seven
scenarios: a scripted node refuses the revision with `ROUTE_BACKEND_MISSING`, the distributor halts the rollout, and an
administrator force promotes it after typing the set name (the audit row says `forced: true`); a publisher halts an open
canary rollout, the audit row names the publisher, the reason is `MANUAL_HALT`, and a publisher's promote is refused by the
control plane; the role matrix on an open rollout, in which what a role cannot do is also sent to the control plane and
refused with the role that was needed; an administrator rolls back to generation 1 with "replace the draft" and the control
plane lists generation 3 as a rollback of 1; a publisher and an editor cannot roll back; the policy is edited through the
console and kept; and one real `gatewayd serve --managed` canary node applies a revision and the distributor promotes the
rollout. The pytest side is `python/managed-console/tests/test_real_operations.py` and `test_real_fleet.py`, which need
`ZAAF_MANAGED_REAL=1`.

The last recorded run of the real-stack browser suite was while the operations spec was written and fixed (about commit
2264d73): 7 of 7 for `operations.spec.ts` and 19 of 19 for the whole `tests/e2e-managed` folder, one width, on macOS. The real-stack spec and its stack script were edited afterwards (48ab536), so these counts are of the earlier version of both. It was
not repeated for 62cc5b2, the commit the fake-stack numbers above belong to, and the pytest files with `ZAAF_MANAGED_REAL=1`
were not run again for this commit. The `gatewayd` used was the debug build of 2026-12-17 mentioned above, not
one built from the commit.

What is still scripted: every node except one per deployment set document (a document has one listener port, so a second real
node in the same set is not possible), the distributor's peers other than that node, and the identity provider (the same fake
as in the other suites, with an `auth_time_offset` setting). The fake-stack suite scripts the control plane as well.
