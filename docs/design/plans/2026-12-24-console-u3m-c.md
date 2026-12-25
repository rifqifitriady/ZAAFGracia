# Console U3-managed, part c (U3m-c): rollout operations and step-up — Implementation Plan

**How to use this plan:** execute the tasks in order, one at a time, and have each task reviewed before the next one starts. A task is done when its tests pass, its commit is made and the reviewer has no open finding. Each task can be rejected on its own.

**Depends on U3m-b.** This plan is written against the branch `feat/console-u3m-b` as of its final fix wave (the symbols below were read at commit `5464f4d`; a later review against `07825e5` listed no mismatch; the fix wave softens the reconcile copy, returns focus after the dialogs, narrows the masking of key names, rejects a null own rollout and guards the publish dialog against re-entry, and the plan relies on none of that beyond the symbols listed). If a symbol differs on the merged branch, the task that uses it is adjusted, not the merged code. That branch must be merged into `main` before Task 1 starts; nothing here compiles without it. The U3m-b symbols this plan uses, by file:

- Console server (`python/managed-console/src/zaaf_console_managed`): `forward.py` (`Route`, `ALLOW_LIST`, `publish_body_guard`, `ControlPlane.handle`, `ControlPlane._call`, `ControlPlane._read_body`, `WRITE_TIMEOUT_SECONDS`, `BIGINT_MAX`, `Problem`), `app.py` (`create_app`, `Services`, `signed_in`, `callback`, `sign_in_failed`, `get_session`, `SIGNIN_ERRORS`, the constant `STEP_UP_WINDOW_SECONDS`), `sessions.py` (`Session`, `SessionStore.create`, `LoginStore.create`, `LoginState`, `safe_return_path`), `oidc.py` (`OidcClient.authorization_url`, `OidcClient.exchange_code`, `Identity.auth_time`, `IdpUnavailable`, `IdpRejected`, `IdTokenInvalid`), `settings.py` (`Settings`, `SessionSettings`, `_object`, `_integer`, the `_session` parser pattern), `ratelimit.py` (`ClientRateLimit`, `LOGIN_BURST`).
- Console server tests: `tests/test_forward.py` (`build_stack`, `Stack`, `WRITE_ROUTES`, `HEADERS`), `tests/test_app.py` (`Console`, `build`, `settings_for`), `tests/fake_idp.py` (`FakeIdp.authorize(url, sub=, auth_time=)`, `id_overrides`, `available`), `tests/fake_control_plane.py` (`FakeControlPlane.on`, `on_call`), `tests/real_stack.py` (`RealStack`, `real_stack`, `SCRATCH_SETS`, `USERS`, `variant`), `tests/pki.py` (`TestCa.issue`), `tests/test_real_control_plane.py` (`console_for`, `as_user`, `send`).
- SPA (`apps/web-console/src`): `managed/ManagedApi.ts` (`ManagedApi`, `createManagedHttpApi`, `ReadOptions`, `RolloutRead`, `WRITE_TIMEOUT_MS`), `managed/types.ts` (`RolloutDetail`, `RolloutPolicy`, `RevisionSummary`, `PublishedRevision`, `HaltReason`, `ManagedSession`), `managed/guard.ts` (`guardManaged`), `managed/managedErrors.ts` (`describeProblem`, `ProblemView`, `problemText`, `isSessionEnded`), `managed/publishFailure.ts` (`classifyPublishFailure`), `managed/publishFlow.ts` (`publishDraft`, `PublishTarget`, `PublishOutcome`, `RECHECK_DELAY_MS`), `managed/ManagedContext.tsx` (`ManagedSessionValue`, `useManagedSet`), `managed/ManagedRoot.tsx` (`holder`, `endSession`, `HoldResult`), `managed/DisabledWithReason.tsx`, `managed/roles.ts` (`CAPABILITY_ROLE`, `allowed`), `managed/pointerDiff.ts`, `managed/usePolled.ts`, `managed/useRolloutProgress.ts`, `managed/ui.tsx` (`ProblemCardBody`, `Announcer`), `managed/managedPaths.ts`, `i18n/managed.ts`, `i18n/managedPublish.ts` (`writeProblems`), `pages/managed/{PublishDialog,PublishResult,RolloutDetailPage,RolloutParts,PolicyTab,RevisionsTab,RevisionViewerPage,UseAsDraftButton}.tsx`, `pages/managed/format.ts`, `ui/ConfirmDialog.module.css`.
- Test support: `src/test/fakeManagedApi.ts` (`fakeManagedApi`, `rolloutDetail`, `policy`, `revision`, `publishedRevision`, `session`), `src/test/sessionValue.ts` (`fakeSessionValue`), `src/test/renderManaged.tsx`.
- Browser: `apps/web-console/scripts/managed-fake-stack.py`, `scripts/managed-real-stack.py`, `tests/e2e-managed-fake/helpers.ts`, `tests/e2e-managed/helpers.ts`, `playwright.managed-fake.config.ts`, `playwright.managed.config.ts`; CI: `.github/workflows/managed-console.yml`.

**Goal:** An administrator or publisher can operate a rollout from the managed console and recover from a bad one: halt an open rollout, force-promote one, roll back to an earlier revision, change the rollout policy and publish without a canary. The four sensitive actions (immediate publish, force promote, rollback and policy update; halt does not need it) are protected by a step-up at the identity provider that the console server enforces. Every operation tells the truth when the answer is lost, and the real-stack tests prove the NACK halt, the promotion, the rollback and the per-role matrix end to end.

**Architecture:** The console server gains a `step_up` configuration section, a per-session `stepped_up_at`, a `GET /auth/step-up` route that repeats the OIDC sign-in with `prompt=login&max_age=0` and accepts the result only for the same `sub` and an `auth_time` at most 60 s old, and a check in the forwarder that answers 403 `step_up_required` before it forwards a sensitive request. Four allow-list rows are added (rollback, halt, promote, policy `PUT`) and the publish body guard is replaced. The SPA gets the write calls, a `stepUp` module that sends the person through the step-up and back, a typed-confirmation field, the halt, force-promote, rollback, policy and "Skip canary" controls, and one reconciliation module that reads back what happened when an answer is lost. The browser suites gain the new scenarios and the real-stack suites gain a small fleet helper (a distributor process, scripted nodes and one real `gatewayd` canary node).

**Tech Stack:** As U3m-a and U3m-b: Python 3.12 (FastAPI, `httpx2`, pytest with `-W error`), TypeScript 6, React 19, react-router 8, react-aria-components, Vitest 5, Playwright 1.65 with axe. No new runtime dependency in either package. The real-stack helper uses `grpc` and the control plane's generated protobuf modules, which the control-plane lock already installs.

## Global Constraints

The values below are copied from `docs/design/specs/2026-12-16-console-u3-managed-design.md` (the spec governs; the section is in brackets). Every task's requirements implicitly include this section.

**Step-up and exposing the canary bypasses [D5, D12, D13]**
- D5: Step-up at the IdP (`prompt=login`, `max_age=0`, the returned `auth_time` must be at most 60 s old and `sub` must equal the session's) for: forced promotion, publish with `rollout.mode = immediate`, rollback, and a policy update. The console server refuses these with 403 `step_up_required` unless the session was authenticated or stepped up within 10 minutes (a sign-in counts only when the identity provider reports an `auth_time` at most 60 s old, at most 30 s ahead of the console clock, and not earlier than 30 s before the sign-in request started, decision 26). Configurable (`step_up.enabled`, `window_seconds`); turning it off is documented as a lowered posture.
- D12: Both controls exist in the UI, for admin only: "Skip canary" on publish (the server requires admin) and "Force promote". Both sit behind a typed confirmation of the set name, the D5 step-up, and a visible warning that the canary is a safety net against mistakes, not a security boundary (C3 §13). Non-admins see them disabled with the reason.
- D13: Rollback is an action on a revision in the Revisions tab (admin only: the control plane requires the admin role of the set, owner decision 2026-12-16). The dialog states "publishes a new generation N+1 with the content of generation g and sends it to every node at once; nothing is undone or reused". The optional `reset_draft` is an unchecked box. Separately, "Use as draft" (editor) copies a revision's document into the draft with the normal `PUT` and `If-Match`. The 422 `revision_invalid` errors, `validator_busy` and `no_changes` are shown as what they are.
- Configuration table [§5.1]: `step_up.enabled` (true), `step_up.window_seconds` (600).
- `GET /auth/step-up?return=PATH` [§5.2]: Like login with `prompt=login&max_age=0`; the callback accepts it only for a session whose `sub` matches and an `auth_time` within 60 s, then records `step_up_until`. A mismatch leaves the session unchanged and shows a fixed error.
- `GET /api/auth/session` [§5.2]: `{subject, display, csrf_token, expires_at, idle_expires_at, step_up_until}`. No token is ever returned.
- Expiry [§6, item 4]: A step-up redirect loses only the open dialog.

**Allow-list rows and limits [§5.3]**
- `/sets/{id}/publish` → `…/publish`, POST, publisher; `rollout.mode = immediate` needs admin and step-up.
- `/sets/{id}/rollback` → `…/rollback`, POST, admin; step-up.
- `/sets/{id}/rollouts/{rollout_id}/halt` → `…/halt`, POST, publisher.
- `/sets/{id}/rollouts/{rollout_id}/promote` → `…/promote`, POST, admin; step-up.
- `/sets/{id}/policy` → `…/policy`, PUT, admin; step-up.
- Request body at most 4 MiB (the control plane's cap), fully received within 30 s (else 408; the read holds one of the session's six slots), and `Content-Type` must be JSON; response at most 8 MiB; control-plane timeouts 10 s for reads, 20 s for validate, publish and rollback.
- A mutation is never retried automatically; a control-plane 403 never ends the session.
- Console-server problem codes include `step_up_required`. At sign-in the same codes arrive as `/signin?error=` values: `state_invalid`, `idp_unavailable`, `login_cancelled`, `access_denied`, `login_failed`, `too_many_sessions`.

**Role matrix [§7]** (the server is the only authority: the UI uses the role to pre-disable controls with a reason, never to skip a request the user chose to make, and always shows the server's refusal when it differs)
- Halt an open rollout: publisher, admin. Publish with "Skip canary": admin. Roll back (new generation; admin since the 2026-12-16 owner decision): admin. Force-promote a rollout: admin. Edit the rollout policy: admin. Viewers and editors cannot do any of these.

**Outcome unknown and conflicts [§9]**
- No answer, timeout, or 5xx on publish or rollback: **Outcome unknown**. Never "failed". The page re-reads the revisions: if the newest generation is `expected + 1`, was published by this user and carries the reviewed content hash (or, for rollback, `kind: rollback` with the chosen `rollback_of`), it reports "Published as generation N" and continues; if not, "No new generation was created". The control plane has no idempotency key (C1 §7), so a blind retry is not offered.
- 403 `forbidden`: "Requires <required_role>. Your role on this set: <role>." and `/me` is refetched.
- 422 `request_invalid`, `revision_invalid`: pointers mapped to fields or listed. 502 `gatewayd_failed`, `gatewayd_output_too_large`, 504 `gatewayd_timeout`, 503 `validator_busy`, `set_busy`, `database_timeout`, `database_unavailable`: a retryable message; `Retry-After` shown; "Nothing was published" only when the code proves it.

**Rollout, rollback and policy UI [§11]**
- Header: state badge with a one-sentence explanation by state. `halted`: "Held. Nothing was reverted: nodes that accepted G keep it, nodes that refused keep what they ran. Publish a fix, or (admin) roll back or force-promote."
- `halt_reason`: node, code, pointer; `MANUAL_HALT` is shown as "Halted by a publisher".
- Actions (each an `If-Match` on the rollout `version`, so a stale view gets 412 and a refresh, never an accidental action):
  - **Halt** (publisher; open `canary` or `blocked` rollouts): confirm dialog. 409 `rollout_not_open` re-reads and shows the state it is in.
  - **Force promote** (admin; `canary`, `blocked` or `halted`): D12. Dialog lists the cohort NACK reasons, states that nodes that refused will refuse again, requires typing the set name, needs step-up; the action is audited with `forced: true` (the page links to the audit row).
  - Both end in the refreshed rollout and never in a toast claiming success.
- **Rollback dialog.** States the new generation, the diff between the current revision and the target content, that it is sent to every node at once with no canary, that the draft is untouched unless "Replace the draft with this revision" is ticked (unchecked by default; when ticked the dialog sends the draft version it holds), and that the server re-validates the old content with the running `gatewayd`. Needs the D5 step-up. On 201 the result card shows the new generation, `rollback_of`, the rollout, and `draft_differs` ("Your draft differs from the rolled-back content"). 422 `revision_invalid` lists the errors and says "This revision no longer passes validation; choose another or fix the draft"; 409 `no_changes` says the revision already equals the current one; 503 `validator_busy` and `set_busy` are retryable.
- **Policy tab.** Admins edit: soak 0–86 400 s (a number field with unit text and a human duration); staleness limit either "No limit" or 1 800–31 536 000 s with a human duration. Rules shown next to the fields: "Takes effect at the next publish or rollback"; each revision carries the limit it was published with; a limit makes a node answer 503 `config_stale` and report not ready after that long without hearing from the control plane; a node without the `managed_staleness` capability is shown incompatible instead of receiving it; the default is no limit. Saving needs the D5 step-up and an `If-Match` on the policy version; 412 re-reads and shows the other change. Viewers see the values read-only.

**Accessibility [§15] and untrusted text [§17.4]**
- NFR-11, WCAG 2.2 AA: React Aria `Modal` for dialogs; focus returns to the trigger on close; the typed-confirmation field has a visible label and the confirm button stays disabled with a described reason until it matches; destructive dialogs focus Cancel first; every status has text and an icon; targets are at least 24 CSS px; focus is always visible; reduced motion removes transitions. Transitions of a state badge are announced once through a polite `role="status"` region. A poll never moves focus or scroll. Layouts are verified at 1440, 1024, 768 and 390 px with no horizontal page scroll. Automated axe checks run on every managed page and state in Playwright, plus a manual keyboard, screen-reader, 200 % and 400 % zoom pass recorded in the evidence README.
- Strings that did not come from the signed-in user are rendered as React text children in `<span>`/`<code>` only: node-reported `last_result.errors[].message`, audit `actor`, `display`, problem `title` and `errors[].message`, and `halt_reason` codes.

**Tests [§18] and the scope of this part [§21]**
- Console server (pytest): unit tests with the fake issuer and a scripted fake control plane; against the real control plane behind `ZAAF_MANAGED_REAL=1`: "halt, promote, rollback, policy, and a per-role matrix of every allow-list route proving the control plane's own 403s are passed through; audit rows carry the user's `sub`, not a service identity."
- SPA (Vitest): "`ManagedApi` (… problem mapping, 401 versus 403 versus `step_up_required` handling, deadlines, "outcome unknown" reconciliation for publish, rollback, halt and promote)"; the Policy form bounds; role gating over the §7 matrix and the disabled-with-reason text.
- `e2e-managed-fake` (`ZAAF_E2E_MANAGED_FAKE=1`, port 8094, and 8098 for the one stale step-up scenario) and `e2e-managed` (`ZAAF_E2E_MANAGED=1`, port 8095). Real-stack scenarios: "a NACKing canary halts the rollout and the console never shows success; force-promote by an admin with step-up; rollback creates a new generation and the old content returns; a publisher cannot skip the canary and the control plane's 403 is shown"; "at least one real `gatewayd serve --managed` node … for the happy path".
- U3m-c row [§21]: The IdP step-up flow and its enforcement; the sensitive allow-list entries (immediate publish, rollback, halt, promote, policy PUT); Halt, Force promote with typed confirmation, Rollback dialog with `reset_draft`, the Policy editor, "Skip canary"; reconciliation for each; the real-stack scenarios for NACK halt, promotion, rollback and the full per-role matrix; the evidence README with the manual accessibility pass; documentation updates.
- Done criteria [§24] that this part carries: no path in the UI shows success before the §10 Active state; every conflict, unknown-outcome, refused, halted, blocked, partial, pending and stale case of §9 and §10 is covered by a test; the per-role matrix of §7 is proved end to end, including that the control plane's 403 is shown when the UI's pre-check is bypassed; real screenshots at 1440, 1024, 768 and 390 px, axe results and the manual NFR-11 pass are in `docs/evidence/console-u3-managed/`; the README of `python/managed-console` documents the config, the risks R1, R2 and R4.
- R2: A user's access token also works directly against the control plane, so console step-up does not stop a token thief; said plainly in the README. R4: IdPs differ (`auth_time`, `max_age`); step-up can be disabled by config.

**Earlier owner decisions still in force**
- Halt is publisher. Forced promote and immediate publish are admin. Rollback needs admin. 409 `no_changes` only when content and limit both equal. A cohort that is lost halts the rollout (`COHORT_LOST`).

**Evidence and process [§18, D22]**
- Real screenshots and run logs go to `docs/evidence/console-u3-managed/`, never into `docs/ui/concepts/`. CI runs on GitHub. No CI result exists for the branch of this work until it is pushed; after that, the result of each job (`server`, `fake-e2e`, `real-stack`) is recorded in the pull request, as it ran.
- Commits: conventional message, plain English, no trailers. A local commit is the unit of done; nothing is pushed by this plan.

## Pre-coding verification

These are answered in the pull request before Task 3. This plan was written against the control-plane source on `main`; the answers below are what that source says, to be re-checked at merge.

1. **Rollout operation contract** (`python/control-plane/src/gateway_control/rollouts.py`): `POST …/rollouts/{rid}/halt` (publisher) and `…/promote` (admin) take `If-Match: "<rollout.version>"`, read no request body, answer the rollout detail with an `ETag`, and refuse with 404 `rollout_not_found`, 412 `version_conflict`, 409 `rollout_not_open` (extra field `state`) and 503 `set_busy`. Halt is allowed in `canary` and `blocked`; promote in `canary`, `blocked` and `halted`.
2. **Rollback contract** (`publish.py`): body `{generation: int ≥ 1, reset_draft: bool, draft_version: int | null}` with the rule `reset_draft == (draft_version is not None)` (else 422 `request_invalid` with pointer `/draft_version`), `If-Match` is the current generation, answers 201 with the revision plus `rollout{id, mode, state}` and `draft_differs`; errors 404 `revision_not_found`, 422 `revision_invalid`, 409 `not_validated` and `no_changes`, 412 `generation_conflict` and `version_conflict`, 503 `set_busy` and `validator_busy`, 502 `gatewayd_failed`, 504 `gatewayd_timeout`.
3. **Policy contract** (`set_policy.py`): `PUT` admin, `If-Match` is the policy version, body `{canary_soak_seconds: 0..86400, max_stale_seconds: null | 1800..31536000}` with both keys required and no others, 412 `version_conflict` with the current `ETag`.
4. **An empty cohort promotes at once** (`plan.py`, `create`): a publish with no registered canary node is `immediate` and `promoted`. Every real-stack scenario that needs an open rollout therefore registers a canary node identity first (global admin, `POST /node-identities`); the node does not have to connect.
5. **`auth_time` at the IdP.** The fake issuer stamps `auth_time`. The real IdP of the C1 example must be asked whether it returns `auth_time` for `prompt=login` and honours `max_age=0` (spec R4). This plan cannot answer it (see "What this plan could not verify").

## Plan decisions where the spec is silent or this plan differs from it

Each is also listed with a recommendation under "Spec conflicts and decisions for the owner".

1. **The step-up callback is bound to the session when the step-up starts.** The session cookie is `SameSite=Strict`, so the browser does not send it on the redirect back from a cross-site IdP. `GET /auth/step-up` therefore stores the session id inside the pending login state (the cookie is present on that same-site navigation), and the callback finds the session from that state. The Lax login cookie still ties the pending state to one browser.
2. **A step-up result is a redirect to the return path with `?stepup=ok` or `?stepup=<code>`**, where the code is one of `step_up_failed`, `idp_unavailable`, `login_cancelled`, `access_denied`. The spec says "a fixed error"; the SPA keeps the page the person was on and shows the fixed sentence for the code, instead of the sign-in page. An unknown or expired `state` still goes to `/signin?error=state_invalid`.
3. **The tokens of a step-up are not applied.** Only `stepped_up_at` changes; the session keeps its tokens, id and CSRF token. This changes the least and cannot swap the session's identity.
4. **`step_up_until` when step-up is disabled** is reported as the session's absolute end, so the SPA never asks for a step-up that the server would not ask for.
5. **The console's `step_up_required` comes before the control plane's role check.** A publisher who sends an immediate publish with a stale session gets `step_up_required`, not `forbidden`. The SPA pre-disables the control by role, so a publisher does not reach it. A request that reaches the control plane with a fresh session shows the control plane's 403.
6. **Step-up is asked for `rollout.mode = "immediate"` only.** `{"rollout": {"mode": "canary"}}` is accepted without it and forwarded unchanged. The publish body is checked strictly: only `draft_version` and `rollout`, `rollout` an object with only `mode`, and a repeated key is a 400.
7. **Halt and promote bodies must be `{}`.** The control plane ignores the body; the console refuses anything else (422), so a body cannot carry a surprise.
8. **A real canary node is covered by a trimmed fleet helper**, `python/managed-console/tests/real_fleet.py`, not by importing `tests/integration/control_plane.py`: that module imports pytest fixtures, `httpx` and a `pki` module that clashes with the console tests' `pki.py`, and the console's real stack has no distributor. One document has one listener port, so there is at most one real node per document; the other nodes are scripted `FakeNode`s.
9. **Rollback gets the step-up but no typed confirmation.** The spec asks for typed confirmation only for "Skip canary" and "Force promote". Rollback is as dangerous in effect (it goes to every node at once) but it is reversible by another rollback, and D13 asks for a plain dialog. Recommendation in the owner list.
10. **All four new write rows use the 20 s write deadline**, not only rollback (the spec names validate, publish and rollback). Halt, promote and the policy write take the same set lock, so they get the same wait.
11. **A halted rollout keeps being polled every 5 s.** `isSettled` already returns false for `halted`; this plan adds tests that prove it and that a force promote by another admin is seen.
12. **"New deployment set" stays in U3m-b**, where the spec puts it. The U3m-b branch already says so in `docs/IMPLEMENTATION_PLAN.md`; Task 16 checks that line after the merge and marks the U3-managed bullet done only when all three parts are.
13. **The real-stack scratch sets grow from 8 to 40.** `RealStack.fresh_set` keeps the last scratch set back for the set-creation test, so 40 gives 39 usable sets. `test_real_operations.py` takes about 17 (one per scenario that changes a set; the refusal cases share two sets from module fixtures), `test_real_fleet.py` takes two, and the browser scenarios of Task 15 about eight, each on its own stack. The margin is deliberate: a scenario added later should not have to touch the cap.

## File structure

| Path | Responsibility | Task |
|---|---|---|
| `python/managed-console/src/zaaf_console_managed/settings.py` | `StepUpSettings`, the `step_up` section | 1 |
| `python/managed-console/src/zaaf_console_managed/sessions.py` | `Session.stepped_up_at`, `LoginState.step_up_session`, `Session.step_up_fresh` | 1, 2 |
| `python/managed-console/src/zaaf_console_managed/oidc.py` | `authorization_url(step_up=True)` | 2 |
| `python/managed-console/src/zaaf_console_managed/app.py` | `/auth/step-up`, the callback branch, `step_up_until` | 1, 2 |
| `python/managed-console/src/zaaf_console_managed/forward.py` | four rows, `Route.step_up`, the new body guards, the enforcement | 3 |
| `python/managed-console/tests/{test_settings,test_sessions,test_app,test_forward,test_oidc}.py` | unit tests for the above | 1, 2, 3 |
| `python/managed-console/tests/real_fleet.py` (new), `pki.py`, `real_stack.py` | distributor, scripted nodes, one real node | 4 |
| `python/managed-console/tests/test_real_operations.py` (new), `test_real_control_plane.py` | the operations against the real control plane, the role matrix | 5 |
| `apps/web-console/src/managed/{types,ManagedApi,guard}.ts`, `src/i18n/managedOps.ts` (new), `src/test/fakeManagedApi.ts` | write calls, types, copy, test doubles | 6 |
| `apps/web-console/src/managed/{stepUp.ts,StepUpPanel.tsx,TypedConfirm.tsx}` (new), `ManagedContext.tsx`, `ManagedRoot.tsx` | the step-up in the SPA, the typed confirmation | 7 |
| `apps/web-console/src/managed/opsFlow.ts` (new) | reconciliation for halt, promote, rollback, policy | 8 |
| `apps/web-console/src/managed/OperationDialog.tsx` (new), `src/pages/managed/{RolloutOperation,RolloutActions}.tsx` (new), `RolloutDetailPage.tsx` | halt and force promote | 9 |
| `apps/web-console/src/pages/managed/{RollbackDialog,RollbackResultCard}.tsx` (new), `RevisionsTab.tsx`, `RevisionViewerPage.tsx` | rollback | 10 |
| `apps/web-console/src/pages/managed/PolicyEditor.tsx`, `src/managed/policyInput.ts` (new), `PolicyTab.tsx` | the policy editor | 11 |
| `apps/web-console/src/pages/managed/SkipCanaryOption.tsx` (new), `PublishDialog.tsx`, `src/managed/publishFlow.ts` | "Skip canary" | 12 |
| `apps/web-console/scripts/managed-fake-stack.py`, `scripts/test_managed_fake_stack.py`, `tests/e2e-managed-fake/helpers.ts`, `python/managed-console/tests/fake_idp.py` | the fake stack accepts the new writes, the fake identity provider can age a step-up | 13 |
| `apps/web-console/tests/e2e-managed-fake/operations.spec.ts` (new) | browser scenarios at four widths | 14 |
| `apps/web-console/scripts/managed-real-stack.py`, `tests/e2e-managed/operations.spec.ts` (new) | real-stack scenarios | 15 |
| `docs/OPERATIONS.md`, `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/ui/WEB_CONSOLE_DESIGN.md`, `python/managed-console/README.md`, `apps/web-console/README.md`, `docs/evidence/console-u3-managed/README.md` | documentation and the manual accessibility pass protocol | 16 |
| `.github/workflows/managed-console.yml` | CI wiring and the final check | 17 |

---

### Task 1: Console server: the `step_up` configuration and the step-up clock of a session

Spec: D5, §5.1 configuration table, §5.2 `GET /api/auth/session`.

**Files:**
- Modify: `python/managed-console/src/zaaf_console_managed/settings.py`
- Modify: `python/managed-console/src/zaaf_console_managed/sessions.py`
- Modify: `python/managed-console/src/zaaf_console_managed/app.py`
- Modify: `python/managed-console/tests/test_settings.py`
- Modify: `python/managed-console/tests/test_sessions.py`
- Modify: `python/managed-console/tests/test_app.py`

**Interfaces:**
- Consumes: `Settings`, `_object`, `_integer`, `SessionStore.create`, `get_session`.
- Produces: `StepUpSettings(enabled: bool, window_seconds: int)`; `Settings.step_up`; `Session.stepped_up_at: float` (equal to `authenticated_at` at creation); `Session.step_up_fresh(now: float, window: int) -> bool`; `step_up_until` in the session answer follows the setting.

- [ ] **Step 1: Write the failing tests**

Append to `python/managed-console/tests/test_settings.py`:

```python
def test_step_up_defaults_and_values() -> None:
    settings = parse_settings(document())
    assert (settings.step_up.enabled, settings.step_up.window_seconds) == (True, 600)
    custom = parse_settings(document(step_up={"enabled": False, "window_seconds": 120}))
    assert (custom.step_up.enabled, custom.step_up.window_seconds) == (False, 120)
    partial = parse_settings(document(step_up={"window_seconds": 3600}))
    assert (partial.step_up.enabled, partial.step_up.window_seconds) == (True, 3600)


@pytest.mark.parametrize("value", [
    {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}, {"window_seconds": 59}, {"window_seconds": 3601},
    {"window_seconds": True}, {"window_seconds": 60.5}, {"window_seconds": "600"}, {"unknown": 1}, "x", [], 7,
])
def test_step_up_refuses_a_wrong_section(value: Any) -> None:
    with pytest.raises(ConfigError):
        parse_settings(document(step_up=value))
```

Append to `python/managed-console/tests/test_sessions.py`:

```python
def test_a_new_session_is_stepped_up_at_sign_in(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock))
    assert session.stepped_up_at == session.authenticated_at == clock()


def test_step_up_fresh_counts_the_window_inclusively(clock: FakeClock) -> None:
    session = store(clock).create(IDENTITY, tokens(clock))
    assert session.step_up_fresh(clock() + 600, 600) is True
    assert session.step_up_fresh(clock() + 601, 600) is False
    assert session.step_up_fresh(clock() - 5, 600) is True  # a clock that stepped back is not "stale"
```

Append to `python/managed-console/tests/test_app.py`:

```python
def test_step_up_until_follows_the_configured_window(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, step_up={"window_seconds": 120})
    with build(idp, clock, static_dir, settings=settings) as console:
        console.sign_in()
        assert console.session()["step_up_until"] == "2023-11-14T22:15:20Z"  # sign-in plus 120 s


def test_step_up_until_is_the_absolute_end_when_step_up_is_off(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    settings = settings_for(idp, static_dir, step_up={"enabled": False})
    with build(idp, clock, static_dir, settings=settings) as console:
        console.sign_in()
        info = console.session()
        assert info["step_up_until"] == info["expires_at"]  # the SPA never asks for a step-up the server would not ask for
```

- [ ] **Step 2: Run the tests and see them fail**

Run from `python/managed-console`: `python -m pytest tests/test_settings.py tests/test_sessions.py tests/test_app.py -W error -q -k "step_up"`.
Expected: failures with `AttributeError: 'Settings' object has no attribute 'step_up'` and `unknown key 'step_up'`.

- [ ] **Step 3: Implement**

In `settings.py`, add after `SessionSettings`:

```python
@dataclass(frozen=True)
class StepUpSettings:
    """Spec D5. Turning it off lowers the posture: forced promotion, immediate publish, rollback and the
    policy write are then protected by the session alone."""

    enabled: bool = True
    window_seconds: int = 600
```

Add the field to `Settings` after `static_dir`: `step_up: StepUpSettings = field(default_factory=StepUpSettings)`. Add `"step_up"` to the allowed keys in `_parse`, pass `step_up=_step_up(top.get("step_up", {}))` in the `Settings(...)` call, and add:

```python
def _boolean(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{key}: must be true or false")
    return value


def _step_up(value: Any) -> StepUpSettings:
    section = _object(value, "step_up", {"enabled", "window_seconds"})
    defaults = StepUpSettings()
    return StepUpSettings(
        _boolean(section.get("enabled", defaults.enabled), "step_up.enabled"),
        _integer(section.get("window_seconds", defaults.window_seconds), "step_up.window_seconds", 60, 3600),
    )
```

In `sessions.py`, add to `Session` after `in_flight`:

```python
    # The last sign-in or step-up. Dangerous actions need it to be within `step_up.window_seconds` (spec D5).
    stepped_up_at: float = 0.0

    def step_up_fresh(self, now: float, window: int) -> bool:
        """True while the last sign-in or step-up is at most `window` seconds old (a clock that stepped back counts as fresh)."""
        return now - self.stepped_up_at <= window
```

and in `SessionStore.create` pass `stepped_up_at=now` to `Session(...)`.

In `app.py` remove the constant `STEP_UP_WINDOW_SECONDS` and its comment, and replace the `step_up_until` line in `get_session` with:

```python
            "step_up_until": _iso(
                session.stepped_up_at + settings.step_up.window_seconds if settings.step_up.enabled else absolute_end
            ),
```

- [ ] **Step 4: Run the tests and see them pass**

`python -m pytest tests -W error -q -x` (the whole console suite, real-stack tests skip without the flag).
Expected: all pass. The existing `test_the_session_endpoint_reports_the_limits_as_utc_timestamps` still reports `22:23:20Z` because the default window is 600 s.

- [ ] **Step 5: Commit**

`git add python/managed-console && git commit -m "feat(console-server): step_up settings and a step-up clock on every session"`

---

### Task 2: Console server: the step-up flow

Spec: D5, §5.2 `GET /auth/step-up`, §6 item 4, plan decisions 1 to 3.

**Files:**
- Modify: `python/managed-console/src/zaaf_console_managed/oidc.py`
- Modify: `python/managed-console/src/zaaf_console_managed/sessions.py`
- Modify: `python/managed-console/src/zaaf_console_managed/app.py`
- Modify: `python/managed-console/tests/test_app.py`
- Modify: `python/managed-console/tests/test_oidc.py`
- Modify: `python/managed-console/tests/test_sessions.py`

**Interfaces:**
- Consumes: Task 1 (`stepped_up_at`, `settings.step_up`), `OidcClient.authorization_url`, `exchange_code`, `ClientRateLimit`, `safe_return_path`.
- Produces: `OidcClient.authorization_url(..., step_up: bool = False)` (adds `prompt=login`, `max_age=0`); `LoginState.step_up_session: str | None`; `LoginStore.create(return_path, step_up_session=None)`; `GET /auth/step-up?return=PATH`; the callback redirects a step-up to `<return>?stepup=<ok|step_up_failed|idp_unavailable|login_cancelled|access_denied>`; constants `STEP_UP_MAX_AGE_SECONDS = 60`, `STEP_UP_CLOCK_SKEW_SECONDS = 30`, `STEP_UP_RESULTS`.

- [ ] **Step 1: Write the failing tests**

Append to `python/managed-console/tests/test_oidc.py` (it uses the file's own `make` and `run` helpers, as `test_authorization_url_carries_pkce_and_extras` does):

```python
def test_a_step_up_authorization_url_asks_for_a_fresh_login(idp: FakeIdp) -> None:
    client = make(idp)
    plain = {k: v[0] for k, v in parse_qs(urlsplit(run(client.authorization_url(state="st", nonce="nn", challenge="ch"))).query).items()}
    stepped = {k: v[0] for k, v in parse_qs(urlsplit(run(client.authorization_url(state="st", nonce="nn", challenge="ch", step_up=True))).query).items()}
    assert "prompt" not in plain and "max_age" not in plain
    assert stepped["prompt"] == "login" and stepped["max_age"] == "0"
    assert {k: v for k, v in stepped.items() if k not in ("prompt", "max_age")} == plain
```

Append to `python/managed-console/tests/test_sessions.py`:

```python
def test_a_step_up_login_remembers_the_session_it_belongs_to(clock: FakeClock) -> None:
    logins = LoginStore(clock)
    assert logins.create("/x").step_up_session is None
    pending = logins.create("/x", step_up_session="session-id")
    assert pending.step_up_session == "session-id"
    assert "session-id" not in repr(pending)  # a credential: never in a log line
    assert logins.take(pending.state) == pending
```

Append to `python/managed-console/tests/test_app.py`:

```python
RETURN = "/sets/prod/configuration/policy"


def start_step_up(console: Console, return_path: str = RETURN) -> httpx2.Response:
    return console.client.get("/auth/step-up", params={"return": return_path}, follow_redirects=False)


def finish_step_up(console: Console, start: httpx2.Response, **claims: Any) -> httpx2.Response:
    """Plays the IdP and the browser coming back. The Strict session cookie is not sent on a cross-site redirect back, so the
    test client's copy is taken out of the jar for the callback and put back after it."""
    claims.setdefault("auth_time", int(console.clock()))
    callback = console.idp.authorize(start.headers["location"], **claims)
    jar = console.client.cookies
    kept = jar.get(SESSION_COOKIE)
    jar.delete(SESSION_COOKIE)
    try:
        return console.client.get("/auth/callback", params=callback, follow_redirects=False)
    finally:
        if kept is not None:
            jar.set(SESSION_COOKIE, kept)


def test_step_up_without_a_session_goes_to_sign_in_and_back(console: Console) -> None:
    response = start_step_up(console)
    assert response.status_code == 302
    assert response.headers["location"] == f"/auth/login?return={RETURN.replace('/', '%2F')}"
    assert not console.services.logins._pending  # noqa: SLF001 - nothing was created, nobody was asked


def test_step_up_sends_the_browser_to_the_idp_for_a_fresh_login(console: Console) -> None:
    console.sign_in()
    response = start_step_up(console)
    assert response.status_code == 302
    query = {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}
    assert query["prompt"] == "login" and query["max_age"] == "0" and query["code_challenge_method"] == "S256"
    assert query["redirect_uri"] == ORIGIN + "/auth/callback"
    assert "max-age=600" in cookie_headers(response)[LOGIN_COOKIE].lower() and "samesite=lax" in cookie_headers(response)[LOGIN_COOKIE].lower()
    assert SESSION_COOKIE not in cookie_headers(response)  # the session cookie is not touched
    assert "no-store" in response.headers["cache-control"]


def test_a_good_step_up_renews_the_window_and_changes_nothing_else(console: Console) -> None:
    console.sign_in()
    before = console.stored()
    id_before, tokens_before = before.id, (before.access_token, before.refresh_token, before.id_token, before.csrf_token)
    console.clock.advance(700)  # the window (600 s) has passed
    assert console.session()["step_up_until"] == "2023-11-14T22:23:20Z"
    start = start_step_up(console)
    done = finish_step_up(console, start)
    assert done.status_code == 302 and done.headers["location"] == RETURN + "?stepup=ok"
    assert "max-age=0" in cookie_headers(done)[LOGIN_COOKIE].lower() and SESSION_COOKIE not in cookie_headers(done)
    assert "no-store" in done.headers["cache-control"]
    after = console.stored()
    assert after.id == id_before and (after.access_token, after.refresh_token, after.id_token, after.csrf_token) == tokens_before
    assert console.session()["step_up_until"] == "2023-11-14T22:35:00Z"  # 700 s after sign-in plus 600 s
    assert after.authenticated_at == before.authenticated_at  # sign-in time stays; only the step-up clock moved


def test_the_return_path_keeps_its_query_and_fragment(console: Console) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console, "/sets/prod/configuration/policy?tab=1#top"))
    assert done.headers["location"] == "/sets/prod/configuration/policy?tab=1&stepup=ok#top"


@pytest.mark.parametrize("given", ["//evil.example.com/x", "https://evil.example.com", "/auth/login", "/api/managed/me", "/%2fevil"])
def test_an_unsafe_return_path_lands_on_the_root(console: Console, given: str) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console, given))
    assert done.headers["location"] == "/?stepup=ok"


@pytest.mark.parametrize("claims", [
    {"sub": "mallory"},                                       # another person signed in at the IdP
    {"auth_time": 1_700_000_000 - 120},                       # a login older than 60 s (the clock stands at 1 700 000 000)
    {"auth_time": 1_700_000_000 + 120},                       # from the future, beyond the allowed skew
])
def test_a_step_up_that_does_not_match_leaves_the_session_unchanged(console: Console, claims: dict[str, Any]) -> None:
    console.sign_in()
    console.clock.advance(700)
    stepped = console.stored().stepped_up_at
    claims = {**claims, **({"auth_time": claims["auth_time"] + 700} if "auth_time" in claims else {})}
    done = finish_step_up(console, start_step_up(console), **claims)
    assert done.status_code == 302 and done.headers["location"] == RETURN + "?stepup=step_up_failed"
    assert console.stored().stepped_up_at == stepped
    assert console.session()["subject"] == "alice"  # still signed in, as before


def test_a_step_up_without_auth_time_fails(console: Console) -> None:
    console.sign_in()
    console.idp.id_overrides = {"auth_time": None}
    done = finish_step_up(console, start_step_up(console))
    assert done.headers["location"] == RETURN + "?stepup=step_up_failed"


def test_a_little_clock_skew_is_allowed(console: Console) -> None:
    console.sign_in()
    done = finish_step_up(console, start_step_up(console), auth_time=int(console.clock()) + 5)
    assert done.headers["location"] == RETURN + "?stepup=ok"


@pytest.mark.parametrize("error, code", [("access_denied", "access_denied"), ("login_required", "login_cancelled"), ("server_error", "login_cancelled")])
def test_an_idp_refusal_comes_back_as_a_fixed_code(console: Console, error: str, code: str) -> None:
    console.sign_in()
    start = start_step_up(console)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    done = console.client.get("/auth/callback", params={"error": error, "state": state, "error_description": "<script>"}, follow_redirects=False)
    assert done.headers["location"] == RETURN + f"?stepup={code}"
    assert "script" not in done.text and console.session()["subject"] == "alice"


def test_an_idp_that_goes_down_between_the_two_steps_says_so(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    console.idp.available = False
    done = finish_step_up(console, start)
    assert done.headers["location"] == RETURN + "?stepup=idp_unavailable"


def test_a_step_up_whose_session_ended_in_between_is_a_state_error(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    console.services.sessions.delete(console.stored().id)
    done = finish_step_up(console, start)
    assert location_error(done) == "state_invalid"


def test_a_step_up_state_works_once_and_only_for_the_browser_that_started_it(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    callback = console.idp.authorize(start.headers["location"], auth_time=int(console.clock()))
    console.client.cookies.delete(LOGIN_COOKIE)  # another browser: no login cookie
    assert location_error(console.client.get("/auth/callback", params=callback, follow_redirects=False)) == "state_invalid"
    again = start_step_up(console)
    first = finish_step_up(console, again)
    assert first.headers["location"].endswith("stepup=ok")
    replay = console.client.get("/auth/callback", params=console.idp.authorize(again.headers["location"], auth_time=int(console.clock())), follow_redirects=False)
    assert location_error(replay) == "state_invalid"  # the state was used up


def test_step_up_is_not_found_when_it_is_off(idp: FakeIdp, clock: FakeClock, static_dir: Path) -> None:
    with build(idp, clock, static_dir, settings=settings_for(idp, static_dir, step_up={"enabled": False})) as console:
        console.sign_in()
        assert start_step_up(console).status_code == 404


def test_step_up_starts_share_the_sign_in_rate_limit(console: Console) -> None:
    console.sign_in()
    codes = [start_step_up(console).status_code for _ in range(LOGIN_BURST + 3)]
    assert codes[0] == 302 and codes[-1] == 429
    assert console.client.get("/auth/step-up", follow_redirects=False).headers.get("retry-after") is not None


def test_the_step_up_redirects_never_carry_the_code_state_or_a_token(console: Console) -> None:
    console.sign_in()
    start = start_step_up(console)
    done = finish_step_up(console, start)
    stored = console.stored()
    for secret in (stored.access_token, stored.refresh_token, stored.id_token, stored.csrf_token, stored.id):
        assert secret and secret not in done.headers["location"] and secret not in str(done.headers)
    assert "code=" not in done.headers["location"] and "state=" not in done.headers["location"]


def test_the_step_up_results_are_the_codes_the_spa_knows() -> None:
    assert STEP_UP_RESULTS == ("ok", "step_up_failed", "idp_unavailable", "login_cancelled", "access_denied")
```

(The imports `parse_qs`, `urlsplit`, `LOGIN_BURST`, `SESSION_COOKIE`, `LOGIN_COOKIE`, `cookie_headers`, `location_error` already exist in `test_app.py`. Add `STEP_UP_RESULTS` to the file's existing `from zaaf_console_managed.app import ...` line at the top.)

- [ ] **Step 2: Run the tests and see them fail**

`python -m pytest tests/test_oidc.py tests/test_sessions.py tests/test_app.py -W error -q -k "step_up or stepup or step-up or fresh_login"`.
Expected: `TypeError: authorization_url() got an unexpected keyword argument 'step_up'`, `ImportError: cannot import name 'STEP_UP_RESULTS'`, and 404 for `/auth/step-up`.

- [ ] **Step 3: Implement**

`oidc.py`, change `authorization_url`:

```python
    async def authorization_url(self, *, state: str, nonce: str, challenge: str, step_up: bool = False) -> str:
        discovery = await self.discovery()
        params: dict[str, str] = {
            **self._settings.extra_authorize_params,
            "response_type": "code",
            "client_id": self._settings.client_id,
            "redirect_uri": self._redirect_uri,
            "scope": " ".join(self._settings.scopes),
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if step_up:
            # Spec D5. `prompt` and `max_age` are reserved names: the operator's extra parameters cannot set them.
            params["prompt"] = "login"
            params["max_age"] = "0"
        separator = "&" if urlsplit(discovery.authorization_endpoint).query else "?"
        return discovery.authorization_endpoint + separator + urlencode(params)
```

`sessions.py`, add to `LoginState` (after `created_at`, with a default so existing constructors keep working):

```python
    # Set only for a step-up: the id of the session it renews. The Strict session cookie is not sent on the redirect
    # back from the IdP, so the callback finds the session through this field. A credential: never in repr().
    step_up_session: str | None = field(default=None, repr=False)
```

and change `LoginStore.create` to `def create(self, return_path: str | None, step_up_session: str | None = None)` passing `step_up_session=step_up_session` into `LoginState(...)`.

`app.py`: add imports `from urllib.parse import urlencode` and `from dataclasses import replace` is not needed. Add near the constants:

```python
STEP_UP_MAX_AGE_SECONDS = 60  # spec D5: the IdP's `auth_time` may be at most this old
STEP_UP_CLOCK_SKEW_SECONDS = 30  # an IdP clock slightly ahead of this server's is not a failure
# The `?stepup=` values the SPA has copy for (the result of a step-up is a redirect back to the page the person was on).
STEP_UP_RESULTS = ("ok", "step_up_failed", "idp_unavailable", "login_cancelled", "access_denied")


def with_step_up_result(path: str, result: str) -> str:
    """`path` (already a safe return path) with `stepup=<result>` added to its query, before any fragment."""
    base, hash_mark, fragment = path.partition("#")
    separator = "&" if "?" in base else "?"
    return f"{base}{separator}stepup={result}{hash_mark}{fragment}"
```

Inside `create_app`, add after the `login` handler:

```python
    @app.get("/auth/step-up", include_in_schema=False)
    async def step_up(request: Request) -> Response:
        if not settings.step_up.enabled:
            raise Problem(404, "not_found", "Not found.")
        return_path = request.query_params.get("return")
        cookie = request.cookies.get(services.session_cookie)
        session = services.sessions.get(cookie, touch=False) if cookie else None
        if session is None:  # nothing to renew: an ordinary sign-in that comes back to the same page
            return RedirectResponse(f"{LOGIN_URL}?{urlencode({'return': safe_return_path(return_path)})}", status_code=302)
        wait = services.login_limit.take(client_key(request.client.host if request.client else None))
        if wait > 0:
            raise Problem(429, "console_busy", "Too many sign-in attempts. Try again in a moment.",
                          headers={"Retry-After": str(math.ceil(wait))})
        pending = services.logins.create(return_path, step_up_session=session.id)
        try:
            url = await oidc.authorization_url(
                state=pending.state, nonce=pending.nonce, challenge=pkce_challenge(pending.verifier), step_up=True
            )
        except IdpUnavailable:
            return step_up_done(request, pending.return_path, "idp_unavailable", "IdpUnavailable")
        response = RedirectResponse(url, status_code=302)
        response.set_cookie(
            services.login_cookie, pending.binder, max_age=LOGIN_COOKIE_SECONDS, path="/", secure=settings.secure,
            httponly=True, samesite="lax",
        )
        return response
```

Add `safe_return_path` to the `sessions` import and `from urllib.parse import urlencode` to the imports. Add the helper next to `sign_in_failed`:

```python
    def step_up_done(request: Request, return_path: str, result: str, reason: str) -> Response:
        """The end of a step-up: back to the page the person was on, with a fixed result code and no other data. The
        session is not touched, whatever the result."""
        if result != "ok":
            log("step_up_failed", level="warn", request_id=getattr(request.state, "request_id", None), code=result, reason=reason)
        response = RedirectResponse(with_step_up_result(return_path, result), status_code=302)
        clear(response, services.login_cookie, samesite="lax")
        return response
```

In `callback`, replace the `"error" in query` branch and add the step-up branch after the `code` check. The error branch becomes:

```python
        if "error" in query:
            denied = query["error"] == "access_denied"
            code = "access_denied" if denied else "login_cancelled"
            if pending is not None and pending.step_up_session is not None and binder is not None and hmac.compare_digest(binder.encode(), pending.binder.encode()):
                return step_up_done(request, pending.return_path, code, "access_denied" if denied else "idp_error")
            return sign_in_failed(request, code, "access_denied" if denied else "idp_error")
```

and after `if not query.get("code"): ...`:

```python
        if pending.step_up_session is not None:
            return await finish_step_up(request, pending, query["code"])
```

Add inside `create_app` (before `callback`):

```python
    async def finish_step_up(request: Request, pending: Any, code: str) -> Response:
        session = services.sessions.get(pending.step_up_session, touch=False)
        if session is None:  # it ended while the person was at the IdP: there is nothing to renew
            return sign_in_failed(request, "state_invalid", "step_up_session_gone")
        try:
            _, identity = await oidc.exchange_code(code, pending.verifier, pending.nonce)
        except IdpUnavailable:
            return step_up_done(request, pending.return_path, "idp_unavailable", "IdpUnavailable")
        except IdpRejected:
            return step_up_done(request, pending.return_path, "step_up_failed", "IdpRejected")
        except IdTokenInvalid as error:
            return step_up_done(request, pending.return_path, "step_up_failed", f"id_token_{error.reason}")
        # The tokens of this exchange are not kept (plan decision 3): the session keeps what it has.
        if identity.subject != session.subject:
            return step_up_done(request, pending.return_path, "step_up_failed", "subject_mismatch")
        age = clock() - identity.auth_time if identity.auth_time is not None else None
        if age is None:
            return step_up_done(request, pending.return_path, "step_up_failed", "auth_time_missing")
        if not -STEP_UP_CLOCK_SKEW_SECONDS <= age <= STEP_UP_MAX_AGE_SECONDS:
            return step_up_done(request, pending.return_path, "step_up_failed", "auth_time_out_of_range")
        session.stepped_up_at = clock()
        return step_up_done(request, pending.return_path, "ok", "ok")
```

- [ ] **Step 4: Run the tests and see them pass**

`python -m pytest tests -W error -q -x`. Expected: all pass, including every U3m-a and U3m-b sign-in test (the login path is unchanged).

- [ ] **Step 5: Commit**

`git add python/managed-console && git commit -m "feat(console-server): step-up at the identity provider with the session bound to the pending login"`

---

### Task 3: Console server: the sensitive allow-list rows and the step-up enforcement

Spec: §5.3, D5, D12, plan decisions 5 to 7 and 10.

**Files:**
- Modify: `python/managed-console/src/zaaf_console_managed/forward.py`
- Modify: `python/managed-console/tests/test_forward.py`
- Modify: `python/managed-console/tests/test_app.py`

**Interfaces:**
- Consumes: Task 1 (`Session.step_up_fresh`, `settings.step_up`), `Route`, `ControlPlane.handle`.
- Produces: `Route.step_up: bool = False`; `Route.body_guard: Callable[[bytes], bool] | None` where the return value says "this body needs a step-up"; `publish_body_guard` (accepts `rollout.mode` `canary` and `immediate`, returns True for `immediate`); `empty_object_guard`; the rows `POST /sets/{set}/rollback`, `POST /sets/{set}/rollouts/{rollout}/halt`, `POST /sets/{set}/rollouts/{rollout}/promote`, `PUT /sets/{set}/policy`; 403 `step_up_required` when the window has passed.

- [ ] **Step 1: Write the failing tests**

In `tests/test_forward.py`, change `build_stack` to take step-up settings (add the parameter `step_up: dict[str, Any] | None = None` and put `**({"step_up": step_up} if step_up is not None else {})` into the settings document it passes to `parse_settings`). Add rows to `WRITE_ROUTES`:

```python
    ("POST", f"/sets/{SET}/rollback", f"/api/v1/deployment-sets/{SET}/rollback", {"generation": 2, "reset_draft": False, "draft_version": None}),
    ("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/halt", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/halt", {}),
    ("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/promote", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/promote", {}),
    ("PUT", f"/sets/{SET}/policy", f"/api/v1/deployment-sets/{SET}/policy", {"canary_soak_seconds": 600, "max_stale_seconds": None}),
```

(The parametrized tests on `WRITE_ROUTES` then cover forwarding, problems, the 401 never-retried rule, the 504 rule, the body cap and the no-query rule for the new rows.) Add `f"/sets/{SET}/rollouts/not-a-uuid/halt"`, `f"/sets/{SET}/rollouts/not-a-uuid/promote"`, `"/sets/not-a-uuid/rollback"` and `"/sets/not-a-uuid/policy"` to the malformed-path list, and `("GET", f"/sets/{SET}/rollback"), ("PUT", f"/sets/{SET}/rollback"), ("GET", f"/sets/{SET}/rollouts/{ROLLOUT}/halt"), ("DELETE", f"/sets/{SET}/policy"), ("POST", f"/sets/{SET}/policy")` to the other-methods list.

In the same file, `NOT_FOUND` lists four requests that are real routes after this task, so the test that expects 404 for them would fail. Delete these four entries: `("PUT", f"/sets/{SET}/policy")`, `("POST", f"/sets/{SET}/rollback")`, `("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/promote")` and `("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/halt")`. Put the wrong-method forms of the same paths in their place, so the 404 for a method that is not allowed stays covered: `("POST", f"/sets/{SET}/policy")`, `("DELETE", f"/sets/{SET}/policy")`, `("PUT", f"/sets/{SET}/rollback")`, `("PUT", f"/sets/{SET}/rollouts/{ROLLOUT}/promote")`, `("PUT", f"/sets/{SET}/rollouts/{ROLLOUT}/halt")`. Before the implementation `test_everything_else_is_404_and_never_reaches_the_control_plane` passes for the four old entries and, after only the allow-list change, would fail for them: that is the reason for the edit.

Replace the three tests `test_publish_refuses_any_rollout_option_until_step_up_exists`, `test_a_repeated_key_next_to_a_rollout_option_is_still_a_step_up_refusal` and the `{"draft_version": 1, "rollout": ...}` cases with the following, and add the rest:

```python
SENSITIVE = [
    ("POST", f"/sets/{SET}/rollback", f"/api/v1/deployment-sets/{SET}/rollback", {"generation": 2, "reset_draft": False, "draft_version": None}),
    ("POST", f"/sets/{SET}/rollouts/{ROLLOUT}/promote", f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/promote", {}),
    ("PUT", f"/sets/{SET}/policy", f"/api/v1/deployment-sets/{SET}/policy", {"canary_soak_seconds": 600, "max_stale_seconds": None}),
    ("POST", f"/sets/{SET}/publish", f"/api/v1/deployment-sets/{SET}/publish", {"draft_version": 4, "rollout": {"mode": "immediate"}}),
]
STEP_UP_HEADERS = {**HEADERS, "If-Match": '"5"'}


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_sensitive_request_is_forwarded_while_the_step_up_is_fresh(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on(method, target, 200, {"ok": True})
    stack.clock.advance(600)  # the window is inclusive
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 200 and stack.cp.calls[0].json() == body


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_sensitive_request_after_the_window_is_refused_and_never_reaches_the_control_plane(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.clock.advance(601)
    response = stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 403 and code_of(response) == "step_up_required"
    assert stack.cp.calls == []
    assert stack.session.in_flight == 0 and stack.plane._in_flight == 0  # noqa: SLF001 - the refusal gave its slot back
    assert stack.ended == []  # the session is not ended by it


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_a_new_step_up_makes_the_same_request_pass(stack: Stack, method: str, browser: str, target: str, body: dict) -> None:
    stack.cp.on(method, target, 200, {"ok": True})
    stack.clock.advance(601)
    assert stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS).status_code == 403
    stack.session.stepped_up_at = stack.clock()
    assert stack.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS).status_code == 200


@pytest.mark.parametrize("method, browser, target, body", SENSITIVE)
def test_the_step_up_check_can_be_switched_off(idp: FakeIdp, clock: FakeClock, method: str, browser: str, target: str, body: dict) -> None:
    with build_stack(idp, clock, step_up={"enabled": False}) as built:
        built.cp.on(method, target, 200, {"ok": True})
        clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
        assert built.client.request(method, "/api/managed" + browser, content=json.dumps(body), headers=STEP_UP_HEADERS).status_code == 200


def test_the_window_is_the_configured_one(idp: FakeIdp, clock: FakeClock) -> None:
    with build_stack(idp, clock, step_up={"window_seconds": 60}) as built:
        built.cp.on("PUT", f"/api/v1/deployment-sets/{SET}/policy", 200, {"ok": True})
        body = json.dumps({"canary_soak_seconds": 0, "max_stale_seconds": None})
        clock.advance(61)
        assert built.client.put(f"/api/managed/sets/{SET}/policy", content=body, headers=STEP_UP_HEADERS).status_code == 403


def test_halt_needs_no_step_up(stack: Stack) -> None:
    target = f"/api/v1/deployment-sets/{SET}/rollouts/{ROLLOUT}/halt"
    stack.cp.on("POST", target, 200, {"state": "halted"})
    stack.clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
    assert stack.client.post(f"/api/managed/sets/{SET}/rollouts/{ROLLOUT}/halt", content=b"{}", headers=STEP_UP_HEADERS).status_code == 200


@pytest.mark.parametrize("body", [{"draft_version": 4}, {"draft_version": 4, "rollout": {"mode": "canary"}}])
def test_a_canary_publish_needs_no_step_up_with_or_without_the_explicit_mode(stack: Stack, body: dict) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 201, {"generation": 6})
    stack.clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=json.dumps(body), headers=STEP_UP_HEADERS)
    assert response.status_code == 201 and stack.cp.calls[0].json() == body


def test_an_immediate_publish_by_a_role_that_is_too_low_shows_the_control_planes_403_when_the_step_up_is_fresh(stack: Stack) -> None:
    stack.cp.on("POST", f"/api/v1/deployment-sets/{SET}/publish", 403, {"code": "forbidden", "status": 403, "required_role": "admin", "title": "x"})
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"draft_version": 4, "rollout": {"mode": "immediate"}}', headers=STEP_UP_HEADERS)
    assert response.status_code == 403 and code_of(response) == "forbidden" and response.json()["required_role"] == "admin"


@pytest.mark.parametrize("raw, status", [
    (b'{"draft_version": 1, "rollout": null}', 422), (b'{"draft_version": 1, "rollout": []}', 422),
    (b'{"draft_version": 1, "rollout": {}}', 422), (b'{"draft_version": 1, "rollout": {"mode": "fast"}}', 422),
    (b'{"draft_version": 1, "rollout": {"mode": "immediate", "extra": 1}}', 422), (b'{"draft_version": 1, "rollout": {"mode": 1}}', 422),
    (b'{"rollout": {"mode": "immediate"}}', 422), (b'{"draft_version": 1, "roll\\u006fut": {}}', 422),
    (b'{"draft_version": 1, "rollout": {"mode": "canary"}, "rollout": {"mode": "immediate"}}', 400),
    (b'{"draft_version": 1, "draft_version": 2, "rollout": {}}', 400),
    (b'{"draft_version": 1, "rollout": {"mode": "canary", "mode": "immediate"}}', 400),
])
def test_publish_checks_the_rollout_option_strictly_before_any_step_up_question(stack: Stack, raw: bytes, status: int) -> None:
    stack.clock.advance(700)  # a stale session, still inside the session and access-token limits: the answer must still be the body's problem, not a step-up refusal
    response = stack.client.post(f"/api/managed/sets/{SET}/publish", content=raw, headers=STEP_UP_HEADERS)
    assert response.status_code == status and code_of(response) == "request_invalid"
    assert stack.cp.calls == []


@pytest.mark.parametrize("path", [f"/sets/{SET}/rollouts/{ROLLOUT}/halt", f"/sets/{SET}/rollouts/{ROLLOUT}/promote"])
@pytest.mark.parametrize("raw, status", [
    (b'{"x": 1}', 422), (b"[]", 422), (b"null", 422), (b'"x"', 422), (b"", 400), (b"{", 400), (b'{"a": 1, "a": 2}', 400),
])
def test_halt_and_promote_take_an_empty_object_and_nothing_else(stack: Stack, path: str, raw: bytes, status: int) -> None:
    response = stack.client.post("/api/managed" + path, content=raw, headers=STEP_UP_HEADERS)
    assert response.status_code == status and code_of(response) == "request_invalid" and stack.cp.calls == []


def test_a_sensitive_request_without_a_json_body_is_a_body_problem_not_a_step_up_refusal(stack: Stack) -> None:
    stack.clock.advance(700)  # past the 600 s window, well inside the session and access-token limits
    response = stack.client.post(f"/api/managed/sets/{SET}/rollback", content=b"x", headers={**STEP_UP_HEADERS, "Content-Type": "text/plain"})
    assert response.status_code == 415 and stack.cp.calls == []
```

Keep `test_publish_forwards_a_body_that_is_only_the_reviewed_draft_version`, `test_publish_refuses_a_body_that_is_not_exactly_the_draft_version`, `test_publish_refuses_a_body_that_is_not_one_json_document`, `test_publish_accepts_the_largest_draft_version_and_refuses_one_more` and `test_a_refusal_by_the_guard_gives_its_slot_back` as they are.

In `tests/test_app.py`, replace `test_the_publish_guard_refusal_is_logged_with_its_code_and_without_the_body` with:

```python
def test_the_step_up_refusal_is_logged_with_its_code_and_without_the_body(console: Console, capfd: pytest.CaptureFixture[str]) -> None:
    console.sign_in()
    console.clock.advance(601)
    headers = console.mutation_headers()
    capfd.readouterr()
    console.client.post(f"/api/managed/sets/{SET}/publish", content=b'{"draft_version": 1, "rollout": {"mode": "immediate"}}', headers={**headers, "If-Match": '"1"'})
    lines = [json.loads(line) for line in capfd.readouterr().err.splitlines() if line.startswith("{")]
    request = [line for line in lines if line.get("event") == "request" and line.get("code") == "step_up_required"]
    assert len(request) == 1 and request[0]["status"] == 403 and request[0]["route"].endswith("{path:path}")
    assert "immediate" not in json.dumps(lines)
```

- [ ] **Step 2: Run the tests and see them fail**

`python -m pytest tests/test_forward.py tests/test_app.py -W error -q -k "sensitive or step_up or halt or promote or rollout_option or publish"`.
Expected: failures: the new routes answer 404, and an immediate publish still answers 403 `step_up_required` from the old guard.

- [ ] **Step 3: Implement**

In `forward.py`: change the module docstring sentence "U3m-c appends…" to "U3m-c added the sensitive rows and the step-up check." In `Route`, change the guard type and add the field:

```python
    # Called with the whole request body before anything is sent; raises Problem to refuse, and returns True when this
    # body needs a step-up (publish with `rollout.mode = "immediate"`).
    body_guard: Callable[[bytes], bool] | None = None
    # The request always needs a step-up (rollback, promote, policy): spec D5.
    step_up: bool = False
```

Replace `publish_body_guard` and add its helpers:

```python
def _json_once(body: bytes) -> Any:
    """The one JSON document in `body`. A repeated key is refused, because the console and the control plane could pick
    different values for it."""
    repeated: list[str] = []

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            repeated.append("key")
        return dict(items)

    try:
        document = json.loads(body.decode("utf-8"), parse_constant=_no_constant, object_pairs_hook=pairs)
    except (ValueError, RecursionError):
        raise Problem(400, "request_invalid", "The request is not valid.") from None
    if repeated:
        raise Problem(400, "request_invalid", "The request is not valid.")
    return document


def publish_body_guard(body: bytes) -> bool:
    """The publish body is the reviewed draft version and, optionally, `rollout: {mode}` (spec §5.3). Anything else never
    reaches the control plane. Returns True for `mode = "immediate"`, which needs a step-up (D5)."""
    document = _json_once(body)
    version = document.get("draft_version") if isinstance(document, dict) else None
    ok = isinstance(document, dict) and set(document) <= {"draft_version", "rollout"} and type(version) is int and 0 <= version <= BIGINT_MAX
    if not ok:
        raise Problem(422, "request_invalid", "The request is not valid.")
    rollout = document.get("rollout")
    if "rollout" not in document:
        return False
    if not (isinstance(rollout, dict) and set(rollout) == {"mode"} and rollout["mode"] in ("canary", "immediate")):
        raise Problem(422, "request_invalid", "The request is not valid.")
    return rollout["mode"] == "immediate"


def empty_object_guard(body: bytes) -> bool:
    """Halt and promote carry no data (the control plane ignores the body): `{}` and nothing else."""
    document = _json_once(body)
    if not (isinstance(document, dict) and not document):
        raise Problem(422, "request_invalid", "The request is not valid.")
    return False
```

Append the rows to `ALLOW_LIST`:

```python
    Route("POST", SET + "/rollback", CP_SET + "/rollback", timeout=WRITE_TIMEOUT_SECONDS, step_up=True),
    Route("POST", SET + "/rollouts/{rollout}/halt", CP_SET + "/rollouts/{rollout}/halt", timeout=WRITE_TIMEOUT_SECONDS, body_guard=empty_object_guard),
    Route("POST", SET + "/rollouts/{rollout}/promote", CP_SET + "/rollouts/{rollout}/promote", timeout=WRITE_TIMEOUT_SECONDS, body_guard=empty_object_guard, step_up=True),
    Route("PUT", SET + "/policy", CP_SET + "/policy", timeout=WRITE_TIMEOUT_SECONDS, step_up=True),
```

and edit the comment above `ALLOW_LIST` to "Phase a (read-only), phase b (U3m-b: create a set, read and write the draft, validate, publish) and phase c (U3m-c: rollback, halt, promote, policy)." In `ControlPlane.__init__` add `self._step_up = settings.step_up`. In `handle`, replace the body block with:

```python
            body = await self._read_body(request) if route.method in BODY_METHODS else None
            needs_step_up = route.step_up
            if body is not None:
                if route.body_guard is not None:
                    needs_step_up = route.body_guard(body) or needs_step_up
                headers["Content-Type"] = "application/json"
            if needs_step_up:
                self._require_step_up(session)  # after the body checks: a malformed body is its own problem, not a step-up refusal
            return await self._call(request, session, route, target, query, headers, body, on_session_end)
```

and add the method to `ControlPlane`:

```python
    def _require_step_up(self, session: Session) -> None:
        """Spec D5: a dangerous request needs a sign-in or step-up within `step_up.window_seconds`. The refusal does not end the
        session; the browser sends the person to `/auth/step-up` and back."""
        if self._step_up.enabled and not session.step_up_fresh(self._clock(), self._step_up.window_seconds):
            raise Problem(403, "step_up_required", "Confirm your identity again to do this.")
```

- [ ] **Step 4: Run the tests and see them pass**

`python -m pytest tests -W error -q -x`. Expected: all pass.

- [ ] **Step 5: Commit**

`git add python/managed-console && git commit -m "feat(console-server): rollback, halt, promote and policy rows behind the step-up check"`

---

### Task 4: Console server tests: a small fleet for the real stack (distributor, scripted nodes, one real node)

Spec: §18 (real-stack nodes: "the control plane's gRPC fake nodes (scripted ACK, NACK, disconnect) for the failure paths, and at least one real `gatewayd serve --managed` node … for the happy path"); plan decision 8.

**Files:**
- Modify: `python/managed-console/tests/pki.py`
- Modify: `python/managed-console/tests/real_stack.py`
- Create: `python/managed-console/tests/real_fleet.py`
- Create: `python/managed-console/tests/test_real_fleet.py`

**Interfaces:**
- Consumes: `TestCa.issue`, `real_stack`, `RealStack`, `variant`, `gatewayd_binary`, `free_port`, the control plane's `tests/fake_node.py` (`FakeNode`, `hello`, `apply_result`) and `gateway_control.proto`.
- Produces: `TestCa.issue_client(label, uris)`; `real_stack(directory, idp, pg=, publishes=, ca=)` starts a `gateway-control distributor` process when `ca` is given; `RealStack.ca`, `RealStack.distributor_port`, `RealStack.publish(..., set_id=)`; `real_fleet.wait_for`, `register_node`, `scripted_node`, `nack`, `RealNode`, `node_document`, `rollout_of`, `SCRATCH_SETS` of 16.

- [ ] **Step 1: Write the failing test**

Create `python/managed-console/tests/test_real_fleet.py`:

```python
"""The fleet helper itself (spec §18): a scripted node receives the canary revision and a NACK halts the rollout; a real
`gatewayd serve --managed` node applies a revision and the control plane sees it converge. Runs only with
ZAAF_MANAGED_REAL=1, like `test_real_control_plane.py`."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import FakeIdp, SigningKey
    from pki import TestCa
    from real_fleet import RealNode, nack, node_document, register_node, rollout_of, scripted_node, wait_for
    from real_stack import PgServer, RealStack, postgres_17, real_stack, variant


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="module")
def stack(pg: PgServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealStack]:
    directory = tmp_path_factory.mktemp("fleet")
    ca = TestCa(directory)
    idp = FakeIdp(ca, SigningKey("rsa-1", "RS256"))
    try:
        with real_stack(directory, idp, pg=pg, ca=ca) as running:
            yield running
    finally:
        idp.stop()


def test_a_scripted_node_that_refuses_the_canary_halts_the_rollout(stack: RealStack) -> None:
    _, set_id = stack.fresh_set()
    register_node(stack, "fleet-nack", set_id, canary=True)
    node = scripted_node(stack, "fleet-nack")
    try:
        published = stack.publish(variant(11), 0, 0, set_id=set_id)
        rollout_id = published.json()["rollout"]["id"]
        assert published.json()["rollout"]["state"] == "canary"
        nack(node, "fleet-nack", node.snapshot(), code="BAD_ROUTE", pointer="/spec/routes/0")
        halted = wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "halted", 30, "the rollout to halt")
        assert halted
        detail = rollout_of(stack, set_id, rollout_id)
        assert detail["halt_reason"] == [{"node_id": "fleet-nack", "code": "BAD_ROUTE", "pointer": "/spec/routes/0"}]
    finally:
        node.close()


def test_a_real_gatewayd_node_applies_the_canary_and_the_control_plane_promotes(stack: RealStack) -> None:
    _, set_id = stack.fresh_set()
    soak = stack.call("GET", f"/deployment-sets/{set_id}/policy", "root")
    changed = stack.call("PUT", f"/deployment-sets/{set_id}/policy", "root", json={"canary_soak_seconds": 0, "max_stale_seconds": None},
                         headers={"If-Match": soak.headers["ETag"]})
    assert changed.status_code == 200, changed.text
    register_node(stack, "fleet-real", set_id, canary=True)
    node = RealNode(stack, "fleet-real")
    try:
        published = stack.publish(node_document(node, 12), 0, 0, set_id=set_id)
        rollout_id = published.json()["rollout"]["id"]
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "promoted", 60, "the rollout to be promoted")
        nodes = stack.call("GET", f"/deployment-sets/{set_id}/nodes", "root").json()
        (item,) = nodes["items"]
        assert item["connected"] and item["active"]["generation"] == 1 and item["converged"] is True
        assert rollout_of(stack, set_id, rollout_id)["promoted_by"] == "system:distributor"
    finally:
        node.stop()
```

- [ ] **Step 2: Run the test and see it fail**

Run `ZAAF_MANAGED_REAL=1 python -m pytest tests/test_real_fleet.py -W error -q` from `python/managed-console`.
Expected: `ModuleNotFoundError: No module named 'real_fleet'`.

- [ ] **Step 3: Implement**

`pki.py`: add to `TestCa` (after `issue`):

```python
    def issue_client(self, label: str, uris: list[str]) -> Issued:
        """A client certificate whose SANs are `uris` (a node identity is `zaaf://node/<id>`). The key file has mode 0600."""
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(_name(label))
            .issuer_name(self.cert.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.UniformResourceIdentifier(uri) for uri in uris]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self.key.public_key()), critical=False)
            .sign(self.key, hashes.SHA256())
        )
        issued = Issued(self.directory / f"{label}.crt", self.directory / f"{label}.key")
        issued.cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        issued.key_file.write_bytes(
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        issued.key_file.chmod(0o600)
        return issued
```

`real_stack.py`: change `SCRATCH_SETS = [f"scratch-{n}" for n in range(1, 41)]` (and the comment above it: "Forty are mapped; `fresh_set` hands out 39 and keeps the last one for the set-creation test"); in `RealStack` add after `_used: int = 0`:

```python
    # Set only when the stack was started with a CA: the distributor listens on `distributor_port` and the nodes' certificates come from `ca`.
    ca: Any = None
    distributor_port: int = 0
```

and change `publish`:

```python
    def publish(self, document: dict[str, Any], generation: int, draft_version: int, set_id: str | None = None) -> httpx2.Response:
        """PUT the draft, validate it with the real gatewayd, publish it as the next generation (of `set_id`, default the main set)."""
        base = f"/deployment-sets/{set_id or self.set_id}"
```

(the rest unchanged). Change the signature `def real_stack(directory, idp, *, pg=None, publishes=2, ca: Any = None)`. When `ca is not None`, before `config.write_text(...)` build the distributor section:

```python
        settings: dict[str, Any] = {
            "listen": {"address": f"127.0.0.1:{port}"},
            "database": {"dsn_file": str(dsn_file)},
            "gatewayd": {"binary": str(gatewayd_binary())},
            "oidc": {"issuer": idp.issuer, "audience": AUDIENCE, "role_claim": ["groups"], "ca_file": str(idp.ca_file)},
            "role_mapping": ROLE_MAPPING,
        }
        distributor_port = 0
        if ca is not None:
            server_cert = ca.issue("distributor", ["127.0.0.1"])
            server_cert.key_file.chmod(0o600)
            distributor_port = free_port()
            settings["distributor"] = {
                "listen": {"address": f"127.0.0.1:{distributor_port}"}, "health_address": f"127.0.0.1:{free_port()}",
                "tls_cert_file": str(server_cert.cert_file), "tls_key_file": str(server_cert.key_file), "client_ca_file": str(ca.ca_file),
            }
        config.write_text(json.dumps(settings))
```

(replacing the inline `json.dumps({...})`), and after the control plane has started (after `cleanup.callback(setattr, uvicorn_server, "should_exit", True)`), add:

```python
        if ca is not None:
            _start_distributor(config, directory, cleanup)
```

with `stack = RealStack(idp, f"http://127.0.0.1:{port}", dsn, "", ca=ca, distributor_port=distributor_port)`. Add to the module (imports `signal`, `subprocess` at the top):

```python
def _start_distributor(config: Path, directory: Path, cleanup: contextlib.ExitStack) -> None:
    """`gateway-control distributor` as a process of its own, as in production; stopped when the stack ends."""
    log = directory / "distributor.stderr"
    with open(log, "ab") as stderr:
        process = subprocess.Popen([sys.executable, "-m", "gateway_control", "distributor", "--config", str(config)], stderr=stderr)

    def stop() -> None:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(10)

    cleanup.callback(stop)
    deadline = time.monotonic() + 30
    while True:
        assert process.poll() is None, "the distributor exited: " + log.read_text()[-2000:]
        if any(line.startswith("{") and json.loads(line).get("event") == "distributor_listening" for line in log.read_text().splitlines()):
            return
        assert time.monotonic() < deadline, "the distributor did not start"
        time.sleep(0.05)
```

Create `python/managed-console/tests/real_fleet.py`:

```python
"""Nodes for the console's real-stack tests: scripted gRPC nodes (the control plane's `FakeNode`) and one real
`gatewayd serve --managed` process. A trimmed copy of what `tests/integration/control_plane.py` does for the C2 suites:
that module imports pytest fixtures and a `pki` module that clashes with ours, so it is not imported here.

One document has one listener port, so a document can feed at most one real node; the other nodes of a test are scripted.
"""

from __future__ import annotations

import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fake_node import FakeNode, apply_result, hello  # the control plane's tests directory is on sys.path (see real_stack.py)
from real_stack import REPO_ROOT, RealStack, free_port, gatewayd_binary, variant

from gateway_control.proto.gateway.control.v1 import control_pb2 as pb


def wait_for(condition: Callable[[], Any], timeout: float, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = condition()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.1)


def register_node(stack: RealStack, node_id: str, set_id: str, *, canary: bool) -> None:
    """Registers a node identity (global admin only, spec C1). A registered canary node is what makes a publish open a canary."""
    response = stack.call("POST", "/node-identities", "root", json={"node_id": node_id, "set_id": set_id, "canary": canary})
    assert response.status_code == 201, response.text


def rollout_of(stack: RealStack, set_id: str, rollout_id: str) -> dict[str, Any]:
    response = stack.call("GET", f"/deployment-sets/{set_id}/rollouts/{rollout_id}", "root")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def scripted_node(stack: RealStack, node_id: str) -> FakeNode:
    """Connects a scripted node (it says Hello and then does what the test sends)."""
    assert stack.ca is not None, "start the stack with a CA to get a distributor"
    cert = stack.ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"])
    return FakeNode(stack.distributor_port, stack.ca.ca_file, cert.cert_file, cert.key_file, hello(node_id))


def ack(node: FakeNode, node_id: str, snapshot: pb.Snapshot) -> None:
    node.send(apply_result(node_id, snapshot))


def nack(node: FakeNode, node_id: str, snapshot: pb.Snapshot, *, code: str, pointer: str) -> None:
    node.send(apply_result(node_id, snapshot, ack=False, errors=(pb.ApplyError(code=code, pointer=pointer, message="refused by the test node"),)))


class RealNode:
    """`gatewayd serve --managed` with a node certificate from the test CA, in a private 0700 directory under /tmp (the admin
    socket path must be short)."""

    def __init__(self, stack: RealStack, node_id: str) -> None:
        assert stack.ca is not None
        self.node_id = node_id
        self.dir = Path(tempfile.mkdtemp(prefix="zgn-", dir="/tmp"))
        self.dir.chmod(0o700)
        cert = stack.ca.issue_client(f"{node_id}-real", [f"zaaf://node/{node_id}"])
        self.cert_file, self.key_file = self.dir / "node.crt", self.dir / "node.key"
        shutil.copyfile(cert.cert_file, self.cert_file)
        shutil.copyfile(cert.key_file, self.key_file)
        self.key_file.chmod(0o600)
        self.socket = str(self.dir / "admin.sock")
        self.listener_port = free_port()
        self.log_path = self.dir / "gatewayd.stderr"
        (self.dir / "cache").mkdir()
        bootstrap = {
            "apiVersion": "gateway.example.org/v1alpha1", "kind": "ManagedBootstrap",
            "control_plane": {"endpoint": f"https://127.0.0.1:{stack.distributor_port}"},
            "identity": {"certificate_file": str(self.cert_file), "private_key_file": str(self.key_file), "ca_file": str(stack.ca.ca_file)},
            "admin": {"socket_path": self.socket},
            "telemetry": {"metrics_address": "127.0.0.1:0"},
            "cache": {"directory": str(self.dir / "cache"), "startup_wait_seconds": 2},
            "files": {"allowed_roots": [str(self.dir), str(stack.ca.directory), str(REPO_ROOT / "plugins")]},
            "health": {"address": f"127.0.0.1:{free_port()}"},
        }
        (self.dir / "bootstrap.json").write_text(json.dumps(bootstrap))
        with open(self.log_path, "ab") as stderr:
            self.proc = subprocess.Popen([str(gatewayd_binary()), "serve", "--managed", str(self.dir / "bootstrap.json")], stderr=stderr, env=dict(os.environ))
        try:
            wait_for(lambda: self.admin("/health/live")[0] == 200, 30, "the node's admin socket")
        except BaseException:
            self.stop()  # never orphan a node whose start failed
            raise

    def admin(self, path: str) -> tuple[int, Any]:
        """A GET on the admin socket (plain HTTP over a Unix socket); (0, None) when the socket is not there yet."""
        socket_path = self.socket

        class Connection(http.client.HTTPConnection):
            def connect(self) -> None:
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(10)
                self.sock.connect(socket_path)

        try:
            connection = Connection("localhost")
            connection.request("GET", path)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        except (OSError, ValueError):
            return 0, None

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(10)
        shutil.rmtree(self.dir, ignore_errors=True)


def node_document(node: RealNode, n: int) -> dict[str, Any]:
    """The example configuration with the node's own listener port, admin socket and metrics address. The bootstrap owns the
    last two, so the document carries the same values and the node logs no warning."""
    document = variant(n)
    spec = document["spec"]
    spec["listeners"][0]["address"] = f"127.0.0.1:{node.listener_port}"
    spec["admin"]["socket_path"] = node.socket
    spec["telemetry"]["metrics_address"] = "127.0.0.1:0"
    return document
```

- [ ] **Step 4: Run the test and see it pass**

`ZAAF_MANAGED_REAL=1 python -m pytest tests/test_real_fleet.py -W error -q` (needs PostgreSQL 17 binaries and `target/release/gatewayd`, or `ZAAF_GATEWAYD`). Then run `python -m pytest tests -W error -q` without the flag: the new file is skipped and everything else passes.
Expected: 2 passed with the flag. If the real node does not converge, read `$TMPDIR/zgn-*/gatewayd.stderr` and the distributor log in the stack's directory before changing the helper.

- [ ] **Step 5: Commit**

`git add python/managed-console && git commit -m "test(console-server): a distributor, scripted nodes and one real node for the real-stack tests"`

---

### Task 5: Console server against the real control plane: the operations, step-up and the per-role matrix

Spec: §18 (real control plane), §7, D5, D12, D13, §9.

**Files:**
- Create: `python/managed-console/tests/test_real_operations.py`
- Modify: `python/managed-console/tests/test_real_control_plane.py`

**Interfaces:**
- Consumes: Tasks 1 to 4; `console_for`, `as_user`, `send` of `test_real_control_plane.py`.
- Produces: tests only. The rollout, rollback, policy and immediate-publish contracts that Tasks 6 to 12 build on are pinned here against the real control plane.

- [ ] **Step 1: Write the failing tests**

In `test_real_control_plane.py` delete `test_publish_with_a_rollout_option_is_refused_by_the_console_and_leaves_no_audit_row` (the console no longer refuses an immediate publish for a fresh session; `test_real_operations.py` proves the replacement). Do not touch the other tests there.

Create `python/managed-console/tests/test_real_operations.py`:

```python
"""Halt, force promote, rollback, policy and immediate publish through the console server against the real control plane,
the step-up gate, and the per-role matrix of the new routes (spec §7, D5). Needs ZAAF_MANAGED_REAL=1."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("ZAAF_MANAGED_REAL") != "1", reason="set ZAAF_MANAGED_REAL=1 to run against the real control plane")

if os.environ.get("ZAAF_MANAGED_REAL") == "1":
    from fake_idp import FakeIdp, SigningKey
    from fastapi.testclient import TestClient
    from pki import TestCa
    from real_fleet import RealNode, nack, node_document, register_node, rollout_of, scripted_node, wait_for
    from real_stack import PgServer, RealStack, postgres_17, real_stack, variant
    from test_real_control_plane import SESSION_COOKIE, console_for, send


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture(scope="module")
def stack(pg: PgServer, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealStack]:
    directory = tmp_path_factory.mktemp("operations")
    ca = TestCa(directory)
    idp = FakeIdp(ca, SigningKey("rsa-1", "RS256"))
    try:
        with real_stack(directory, idp, pg=pg, ca=ca) as running:
            yield running
    finally:
        idp.stop()


@pytest.fixture
def as_user(stack: RealStack, static_dir: Path) -> Iterator[Any]:
    clients: list[TestClient] = []

    def make(sub: str) -> TestClient:
        clients.append(console_for(stack, static_dir, sub))
        return clients[-1]

    yield make
    for client in clients:
        client.__exit__(None, None, None)


# --- helpers ---------------------------------------------------------------------------------------


def open_canary(stack: RealStack, n: int) -> tuple[str, str, str]:
    """A fresh set with one registered canary node (never connected) and a published canary rollout: (set_id, rollout_id, node_id)."""
    _, set_id = stack.fresh_set()
    node_id = f"canary-{n}"
    register_node(stack, node_id, set_id, canary=True)
    published = stack.publish(variant(n), 0, 0, set_id=set_id)
    assert published.json()["rollout"]["state"] == "canary"
    return set_id, published.json()["rollout"]["id"], node_id


def etag(client: TestClient, path: str) -> str:
    response = client.get("/api/managed" + path)
    assert response.status_code == 200, response.text
    return response.headers["etag"]


def age_step_up(client: TestClient, seconds: int = 700) -> None:
    """Makes the session's last sign-in older than the window, as ten idle minutes would."""
    (session,) = client.app.state.services.sessions._sessions.values()  # noqa: SLF001
    session.stepped_up_at -= seconds


def step_up(client: TestClient, stack: RealStack, sub: str) -> str:
    """The real flow: the console starts it, the fake IdP logs the person in again, the callback comes back to the return path."""
    start = client.get("/auth/step-up", params={"return": "/sets/x/configuration/policy"}, follow_redirects=False)
    assert start.status_code == 302 and "prompt=login" in start.headers["location"]
    callback = stack.idp.authorize(start.headers["location"], sub=sub)
    jar = client.cookies
    kept = jar.get(SESSION_COOKIE)
    jar.delete(SESSION_COOKIE)  # a cross-site redirect back carries no Strict cookie
    try:
        done = client.get("/auth/callback", params=callback, follow_redirects=False)
    finally:
        jar.set(SESSION_COOKIE, kept)
    return str(done.headers["location"])


def audit(client: TestClient, set_id: str, action: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/managed/audit?set_id={set_id}&action={action}&limit=200")
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


# --- halt --------------------------------------------------------------------------------------------


def test_a_publisher_halts_an_open_rollout_and_the_audit_row_names_the_publisher(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 21)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    halted = send(pub, "POST", path + "/halt", body={}, if_match=etag(pub, path))
    assert halted.status_code == 200, halted.text
    body = halted.json()
    assert body["state"] == "halted" and body["halted_by"] == "pub"
    assert body["halt_reason"] == [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]
    assert halted.headers["etag"] == f'"{body["version"]}"'
    (row,) = audit(pub, set_id, "rollout.halt")
    assert row["actor"] == "pub" and row["result"] == "ok" and row["details"]["rollout_id"] == rollout_id


def test_halting_a_rollout_that_is_not_open_is_409_with_its_state(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 22)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    send(pub, "POST", path + "/halt", body={}, if_match=etag(pub, path))
    again = send(pub, "POST", path + "/halt", body={}, if_match=etag(pub, path))
    assert again.status_code == 409 and again.json()["code"] == "rollout_not_open" and again.json()["state"] == "halted"


def test_a_stale_rollout_version_is_a_412_with_the_current_etag_and_nothing_changes(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 23)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    stale = send(pub, "POST", path + "/halt", body={}, if_match='"999"')
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict" and stale.headers["etag"]
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary"
    missing = send(pub, "POST", path + "/halt", body={})
    assert missing.status_code == 428 and missing.json()["code"] == "precondition_required"


# --- force promote -----------------------------------------------------------------------------------


def test_force_promote_needs_the_step_up_and_the_audit_row_says_forced(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 24)
    adm = as_user("adm")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    version = etag(adm, path)
    age_step_up(adm)
    refused = send(adm, "POST", path + "/promote", body={}, if_match=version)
    assert refused.status_code == 403 and refused.json()["code"] == "step_up_required"
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary" and audit(adm, set_id, "rollout.promote") == []  # it never reached the control plane
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    promoted = send(adm, "POST", path + "/promote", body={}, if_match=version)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["state"] == "promoted" and promoted.json()["promoted_by"] == "adm"
    (row,) = audit(adm, set_id, "rollout.promote")
    assert row["actor"] == "adm" and row["details"]["forced"] is True and row["details"]["previous_state"] == "canary"


def test_a_halted_rollout_can_be_force_promoted_and_a_promoted_one_cannot(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 25)
    adm = as_user("adm")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    send(adm, "POST", path + "/halt", body={}, if_match=etag(adm, path))
    promoted = send(adm, "POST", path + "/promote", body={}, if_match=etag(adm, path))
    assert promoted.status_code == 200 and promoted.json()["state"] == "promoted"
    again = send(adm, "POST", path + "/promote", body={}, if_match=etag(adm, path))
    assert again.status_code == 409 and again.json()["code"] == "rollout_not_open" and again.json()["state"] == "promoted"


def test_a_publisher_with_a_fresh_session_sees_the_control_planes_403_on_promote(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 26)
    pub = as_user("pub")
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    denied = send(pub, "POST", path + "/promote", body={}, if_match=etag(pub, path))
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden" and denied.json()["required_role"] == "admin"
    assert pub.get("/api/auth/session").status_code == 200  # a 403 never ends the session
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary"


# --- rollback ----------------------------------------------------------------------------------------


def two_generations(stack: RealStack) -> str:
    """A set with generation 1 and 2 published and no registered node (each is promoted at once). Returns its id."""
    _, set_id = stack.fresh_set()
    stack.publish(variant(31), 0, 0, set_id=set_id)
    stack.publish(variant(32), 1, 1, set_id=set_id)
    return set_id


@pytest.fixture(scope="module")
def refusal_set(stack: RealStack) -> str:
    """One set at generation 2 for the cases that are refused: nothing in them changes it, so they share it instead of taking a set each."""
    return two_generations(stack)


@pytest.fixture(scope="module")
def idle_set(stack: RealStack) -> str:
    """One set nobody publishes to, for the policy cases the control plane refuses."""
    return stack.fresh_set()[1]


def test_rollback_publishes_the_old_content_as_a_new_generation(stack: RealStack, as_user: Any) -> None:
    set_id = two_generations(stack)
    adm = as_user("adm")
    age_step_up(adm)
    body = {"generation": 1, "reset_draft": False, "draft_version": None}
    stale = send(adm, "POST", f"/sets/{set_id}/rollback", body=body, if_match='"2"')
    assert stale.status_code == 403 and stale.json()["code"] == "step_up_required"
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 2
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    done = send(adm, "POST", f"/sets/{set_id}/rollback", body=body, if_match='"2"')
    assert done.status_code == 201, done.text
    result = done.json()
    assert (result["generation"], result["kind"], result["rollback_of"], result["published_by"]) == (3, "rollback", 1, "adm")
    assert result["rollout"]["mode"] == "immediate" and result["rollout"]["state"] == "promoted" and isinstance(result["draft_differs"], bool)
    first = adm.get(f"/api/managed/sets/{set_id}/revisions/1").json()
    assert result["content_sha256"] == first["content_sha256"]
    (row,) = audit(adm, set_id, "revision.rollback")
    assert row["actor"] == "adm" and row["details"]["rollback_of"] == 1 and row["details"]["reset_draft"] is False


def test_rollback_with_reset_draft_replaces_the_draft_and_needs_its_version(stack: RealStack, as_user: Any) -> None:
    set_id = two_generations(stack)
    adm = as_user("adm")
    draft = adm.get(f"/api/managed/sets/{set_id}/draft").json()
    wrong = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": True, "draft_version": None}, if_match='"2"')
    assert wrong.status_code == 422 and wrong.json()["code"] == "request_invalid"
    assert any(error["pointer"] == "/draft_version" for error in wrong.json()["errors"])
    done = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": True, "draft_version": draft["version"]}, if_match='"2"')
    assert done.status_code == 201 and done.json()["draft_differs"] is False
    after = adm.get(f"/api/managed/sets/{set_id}/draft").json()
    assert after["version"] == draft["version"] + 1 and after["document"]["metadata"]["name"] == "variant-31"


@pytest.mark.parametrize("generation, if_match, status, code", [
    (2, '"2"', 409, "no_changes"),          # the current content again
    (99, '"2"', 404, "revision_not_found"),
    (1, '"1"', 412, "generation_conflict"),  # someone published since the page was read
])
def test_rollback_refusals_are_the_control_planes_and_create_nothing(refusal_set: str, as_user: Any, generation: int, if_match: str, status: int, code: str) -> None:
    set_id = refusal_set
    adm = as_user("adm")
    refused = send(adm, "POST", f"/sets/{set_id}/rollback", body={"generation": generation, "reset_draft": False, "draft_version": None}, if_match=if_match)
    assert refused.status_code == status and refused.json()["code"] == code
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 2


def test_rollback_without_if_match_is_428(refusal_set: str, as_user: Any) -> None:
    set_id = refusal_set
    missing = send(as_user("adm"), "POST", f"/sets/{set_id}/rollback", body={"generation": 1, "reset_draft": False, "draft_version": None})
    assert missing.status_code == 428 and missing.json()["code"] == "precondition_required"


# --- policy ------------------------------------------------------------------------------------------


def test_the_policy_write_needs_the_step_up_and_the_policy_version(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    adm = as_user("adm")
    version = etag(adm, f"/sets/{set_id}/policy")
    body = {"canary_soak_seconds": 30, "max_stale_seconds": 3600}
    age_step_up(adm)
    assert send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=version).json()["code"] == "step_up_required"
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    saved = send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=version)
    assert saved.status_code == 200, saved.text
    assert (saved.json()["canary_soak_seconds"], saved.json()["max_stale_seconds"], saved.json()["updated_by"]) == (30, 3600, "adm")
    assert saved.headers["etag"] == f'"{saved.json()["version"]}"'
    stale = send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=version)
    assert stale.status_code == 412 and stale.json()["code"] == "version_conflict"
    (row,) = audit(adm, set_id, "deployment_set.policy_update")
    assert row["actor"] == "adm" and row["details"]["canary_soak_seconds"] == 30


@pytest.mark.parametrize("body", [
    {"canary_soak_seconds": 86401, "max_stale_seconds": None}, {"canary_soak_seconds": -1, "max_stale_seconds": None},
    {"canary_soak_seconds": 0, "max_stale_seconds": 1799}, {"canary_soak_seconds": 0, "max_stale_seconds": 31536001},
    {"canary_soak_seconds": 0}, {"canary_soak_seconds": "0", "max_stale_seconds": None}, {"canary_soak_seconds": 0, "max_stale_seconds": None, "x": 1},
])
def test_the_policy_bounds_are_the_control_planes_and_say_which_field(idle_set: str, as_user: Any, body: dict) -> None:
    set_id = idle_set
    adm = as_user("adm")
    refused = send(adm, "PUT", f"/sets/{set_id}/policy", body=body, if_match=etag(adm, f"/sets/{set_id}/policy"))
    assert refused.status_code == 422 and refused.json()["code"] == "request_invalid" and refused.json()["errors"]


# --- immediate publish -------------------------------------------------------------------------------


def draft_ready(stack: RealStack, set_id: str, n: int) -> int:
    put = stack.call("PUT", f"/deployment-sets/{set_id}/draft", "ed", json={"document": variant(n)}, headers={"If-Match": '"0"'})
    assert put.status_code == 200, put.text
    assert stack.call("POST", f"/deployment-sets/{set_id}/draft/validate", "ed").json()["valid"] is True
    return int(put.json()["version"])


def test_an_immediate_publish_by_an_admin_needs_the_step_up(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    register_node(stack, "canary-41", set_id, canary=True)
    version = draft_ready(stack, set_id, 41)
    adm = as_user("adm")
    body = {"draft_version": version, "rollout": {"mode": "immediate"}}
    age_step_up(adm)
    refused = send(adm, "POST", f"/sets/{set_id}/publish", body=body, if_match='"0"')
    assert refused.status_code == 403 and refused.json()["code"] == "step_up_required"
    assert adm.get(f"/api/managed/sets/{set_id}").json()["generation"] == 0
    assert step_up(adm, stack, "adm").endswith("?stepup=ok")
    done = send(adm, "POST", f"/sets/{set_id}/publish", body=body, if_match='"0"')
    assert done.status_code == 201, done.text
    assert done.json()["rollout"]["mode"] == "immediate" and done.json()["rollout"]["state"] == "promoted"  # the registered canary node was skipped


def test_a_publisher_cannot_skip_the_canary_and_the_control_planes_403_is_shown(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    version = draft_ready(stack, set_id, 42)
    pub = as_user("pub")
    denied = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": version, "rollout": {"mode": "immediate"}}, if_match='"0"')
    assert denied.status_code == 403 and denied.json()["code"] == "forbidden" and denied.json()["required_role"] == "admin"
    assert pub.get(f"/api/managed/sets/{set_id}").json()["generation"] == 0
    explicit = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": version, "rollout": {"mode": "canary"}}, if_match='"0"')
    assert explicit.status_code == 201 and explicit.json()["rollout"]["mode"] in ("canary", "immediate")  # no canary node registered: promoted at once


# --- the per-role matrix of the new routes ------------------------------------------------------------


def test_the_roles_below_the_required_one_get_the_control_planes_403_on_every_new_route(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 51)
    path = f"/sets/{set_id}/rollouts/{rollout_id}"
    policy = {"canary_soak_seconds": 5, "max_stale_seconds": None}
    rollback = {"generation": 1, "reset_draft": False, "draft_version": None}
    immediate = {"draft_version": 1, "rollout": {"mode": "immediate"}}
    routes: list[tuple[str, str, Any, str]] = [  # (method, path, body, role the control plane asks for)
        ("POST", path + "/halt", {}, "publisher"), ("POST", path + "/promote", {}, "admin"),
        ("POST", f"/sets/{set_id}/rollback", rollback, "admin"), ("PUT", f"/sets/{set_id}/policy", policy, "admin"),
        ("POST", f"/sets/{set_id}/publish", immediate, "admin"),
    ]
    below = {"vera": ("halt", "promote", "rollback", "policy", "publish"), "ed": ("halt", "promote", "rollback", "policy", "publish"),
             "pub": ("promote", "rollback", "policy", "publish")}
    names = ("halt", "promote", "rollback", "policy", "publish")
    for sub, denied in below.items():
        client = as_user(sub)
        for name, (method, route, body, required) in zip(names, routes, strict=True):
            if name not in denied:
                continue
            response = send(client, method, route, body=body, if_match='"1"')
            assert response.status_code == 403, (sub, name, response.text)
            assert response.json()["code"] == "forbidden" and response.json()["required_role"] == required, (sub, name)
            assert client.get("/api/auth/session").status_code == 200, (sub, name)  # a 403 never ends the session
    assert rollout_of(stack, set_id, rollout_id)["state"] == "canary"
    assert stack.call("GET", f"/deployment-sets/{set_id}", "root").json()["generation"] == 1


def test_denied_writes_are_audited_with_the_users_own_subject(stack: RealStack, as_user: Any) -> None:
    set_id, rollout_id, _ = open_canary(stack, 52)
    ed = as_user("ed")
    send(ed, "POST", f"/sets/{set_id}/rollouts/{rollout_id}/halt", body={}, if_match='"1"')
    adm = as_user("adm")
    rows = adm.get(f"/api/managed/audit?set_id={set_id}&result=denied&limit=50").json()["items"]
    assert any(row["actor"] == "ed" and row["action"] == "rollout.halt" for row in rows)


# --- nodes: a NACK halts, and the console never shows success; a real canary node converges -----------


def test_a_nacking_canary_halts_the_rollout_and_the_node_is_not_converged(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    register_node(stack, "canary-61", set_id, canary=True)
    node = scripted_node(stack, "canary-61")
    try:
        published = stack.publish(variant(61), 0, 0, set_id=set_id)
        rollout_id = published.json()["rollout"]["id"]
        nack(node, "canary-61", node.snapshot(), code="BAD_ROUTE", pointer="/spec/routes/0")
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "halted", 30, "the rollout to halt")
        vera = as_user("vera")
        detail = vera.get(f"/api/managed/sets/{set_id}/rollouts/{rollout_id}").json()
        assert detail["state"] == "halted" and detail["halt_reason"][0]["code"] == "BAD_ROUTE"
        (item,) = vera.get(f"/api/managed/sets/{set_id}/nodes").json()["items"]
        assert item["converged"] is False and item["last_result"]["status"] == "nack"
        adm = as_user("adm")  # the halted rollout can still be force-promoted; the node that refused still refuses
        promoted = send(adm, "POST", f"/sets/{set_id}/rollouts/{rollout_id}/promote", body={}, if_match=etag(adm, f"/sets/{set_id}/rollouts/{rollout_id}"))
        assert promoted.status_code == 200 and promoted.json()["state"] == "promoted"
        (after,) = adm.get(f"/api/managed/sets/{set_id}/nodes").json()["items"]
        assert after["converged"] is False
    finally:
        node.close()


def test_a_real_canary_node_gets_the_revision_a_publisher_published_through_the_console(stack: RealStack, as_user: Any) -> None:
    _, set_id = stack.fresh_set()
    adm = as_user("adm")
    version = etag(adm, f"/sets/{set_id}/policy")
    assert send(adm, "PUT", f"/sets/{set_id}/policy", body={"canary_soak_seconds": 0, "max_stale_seconds": None}, if_match=version).status_code == 200
    register_node(stack, "canary-62", set_id, canary=True)
    node = RealNode(stack, "canary-62")
    try:
        ed, pub = as_user("ed"), as_user("pub")
        saved = send(ed, "PUT", f"/sets/{set_id}/draft", body={"document": node_document(node, 62)}, if_match='"0"')
        assert saved.status_code == 200 and send(ed, "POST", f"/sets/{set_id}/draft/validate").json()["valid"] is True
        published = send(pub, "POST", f"/sets/{set_id}/publish", body={"draft_version": saved.json()["version"]}, if_match='"0"')
        assert published.status_code == 201 and published.json()["rollout"]["state"] == "canary"
        rollout_id = published.json()["rollout"]["id"]
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "promoted", 60, "the soak to end and the rollout to be promoted")
        (item,) = adm.get(f"/api/managed/sets/{set_id}/nodes").json()["items"]
        assert item["connected"] and item["converged"] is True and item["active"]["generation"] == 1
    finally:
        node.stop()
```

- [ ] **Step 2: Run the tests and see them fail**

`ZAAF_MANAGED_REAL=1 python -m pytest tests/test_real_operations.py -W error -q`.
Expected before Tasks 1 to 4 are merged: import errors. With them merged, the first run is the proof: the only expected failures are in assertions about the control plane's exact answers (a field name or code that differs from what this plan read). The test is corrected to the real answer and the difference is noted in the pull request; the console is not changed to fit a test.

- [ ] **Step 3: Implement**

No production code. This task pins the contract. If a test shows the console is wrong (for example it strips a header the control plane sends), fix `forward.py` in this task and add a unit test for it in `test_forward.py`.

- [ ] **Step 4: Run the tests and see them pass**

`ZAAF_MANAGED_REAL=1 python -m pytest tests -W error -q`. Expected: all pass, none skipped (the flag is set).

- [ ] **Step 5: Commit**

`git add python/managed-console && git commit -m "test(console-server): rollout operations, step-up and the per-role matrix against the real control plane"`

---

### Task 6: SPA: the write calls, their types, the guard and the copy for the operations

Spec: §5.3 (the four rows), §9 (problem rows), §16 (strings in one catalogue), §17.4.

**Files:**
- Modify: `apps/web-console/src/managed/types.ts`
- Modify: `apps/web-console/src/managed/ManagedApi.ts`
- Modify: `apps/web-console/src/managed/guard.ts`
- Create: `apps/web-console/src/i18n/managedOps.ts`
- Modify: `apps/web-console/src/i18n/managedPublish.ts`
- Modify: `apps/web-console/src/test/fakeManagedApi.ts`
- Create: `apps/web-console/src/managed/managedOpsApi.test.ts`
- Create: `apps/web-console/src/managed/guardOps.test.ts`

**Interfaces:**
- Consumes: `call`, `write`, `shaped`, `quoted`, `seg`, `set`, `managed` inside `createManagedHttpApi`; `ApiError`, `BackendUnavailable`.
- Produces: `RollbackResult`; `ManagedApi.rollback`, `haltRollout`, `promoteRollout`, `putPolicy`; `publish` with an optional `mode`; `opsStrings`; the problem copy for `step_up_required` and `rollout_not_open`; fake API defaults for the four calls.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/managedOpsApi.test.ts`:

```ts
import { describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable } from '../api/client';
import { createManagedHttpApi } from './ManagedApi';
import { policy, publishedRevision, rolloutDetail, revision } from '../test/fakeManagedApi';

const SET = '11111111-1111-4111-8111-111111111111';
const ROLLOUT = '33333333-3333-4333-8333-333333333333';

const reply = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': status >= 400 ? 'application/problem+json' : 'application/json', ...headers } });

function apiWith(answer: Response) {
  const fetchImpl = vi.fn(async () => answer);
  return { api: createManagedHttpApi(fetchImpl as unknown as typeof fetch), fetchImpl };
}

const sent = (fetchImpl: ReturnType<typeof vi.fn>) => {
  const [path, init] = fetchImpl.mock.calls[0] as [string, RequestInit];
  return { path, init, headers: init.headers as Record<string, string>, body: init.body === undefined ? undefined : JSON.parse(String(init.body)) };
};

describe('the operation calls', () => {
  it('halts with the rollout version as If-Match, an empty object and the CSRF token', async () => {
    const detail = rolloutDetail({ state: 'halted', version: 5, halted_by: 'user-1' });
    const { api, fetchImpl } = apiWith(reply(200, detail, { etag: '"5"', date: 'Wed, 16 Dec 2026 12:00:00 GMT' }));
    const read = await api.haltRollout('csrf-1', SET, ROLLOUT, 4);
    const call = sent(fetchImpl);
    expect(call.path).toBe(`/api/managed/sets/${SET}/rollouts/${ROLLOUT}/halt`);
    expect(call.init.method).toBe('POST');
    expect(call.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-1', 'X-ZAAF-Console': '1', 'If-Match': '"4"', 'Content-Type': 'application/json' });
    expect(call.body).toEqual({});
    expect(read.rollout.state).toBe('halted');
    expect(read.etag).toBe('"5"');
    expect(read.serverNow).toBe(Date.parse('2026-12-16T12:00:00Z'));
  });

  it('promotes the same way, on its own path', async () => {
    const { api, fetchImpl } = apiWith(reply(200, rolloutDetail({ state: 'promoted', version: 6 }), { etag: '"6"' }));
    const read = await api.promoteRollout('csrf-1', SET, ROLLOUT, 5);
    expect(sent(fetchImpl).path).toBe(`/api/managed/sets/${SET}/rollouts/${ROLLOUT}/promote`);
    expect(sent(fetchImpl).headers['If-Match']).toBe('"5"');
    expect(read.serverNow).toBeNull();
  });

  it('takes an answer that is not a rollout for an unreadable answer', async () => {
    await expect(apiWith(reply(200, { ok: true })).api.haltRollout('c', SET, ROLLOUT, 1)).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(apiWith(reply(200, [])).api.promoteRollout('c', SET, ROLLOUT, 1)).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('rolls back to a generation, with the current generation as If-Match, and sends the draft version only with reset_draft', async () => {
    const answer = { ...revision(7, { kind: 'rollback', rollback_of: 3 }), rollout: { id: ROLLOUT, mode: 'immediate', state: 'promoted' }, draft_differs: true };
    const { api, fetchImpl } = apiWith(reply(201, answer));
    const result = await api.rollback('csrf-1', SET, { generation: 3, currentGeneration: 6, draftVersion: null });
    const call = sent(fetchImpl);
    expect(call.path).toBe(`/api/managed/sets/${SET}/rollback`);
    expect(call.headers['If-Match']).toBe('"6"');
    expect(call.body).toEqual({ generation: 3, reset_draft: false, draft_version: null });
    expect(result.draft_differs).toBe(true);
    const again = apiWith(reply(201, answer));
    await again.api.rollback('csrf-1', SET, { generation: 3, currentGeneration: 6, draftVersion: 9 });
    expect(sent(again.fetchImpl).body).toEqual({ generation: 3, reset_draft: true, draft_version: 9 });
  });

  it('takes a rollback answer without a generation or a rollout for an unreadable answer', async () => {
    await expect(apiWith(reply(201, { generation: 7 })).api.rollback('c', SET, { generation: 1, currentGeneration: 6, draftVersion: null })).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('writes the policy with both fields, null for no limit, and the policy version as If-Match', async () => {
    const { api, fetchImpl } = apiWith(reply(200, policy({ version: 3, canary_soak_seconds: 90 }), { etag: '"3"' }));
    const saved = await api.putPolicy('csrf-1', SET, { canarySoakSeconds: 90, maxStaleSeconds: null, version: 2 });
    const call = sent(fetchImpl);
    expect(call.init.method).toBe('PUT');
    expect(call.path).toBe(`/api/managed/sets/${SET}/policy`);
    expect(call.headers['If-Match']).toBe('"2"');
    expect(call.body).toEqual({ canary_soak_seconds: 90, max_stale_seconds: null });
    expect(saved.version).toBe(3);
  });

  it('sends a rollout mode on publish only for immediate', async () => {
    const plain = apiWith(reply(201, publishedRevision()));
    await plain.api.publish('csrf-1', SET, { draftVersion: 3, generation: 5 });
    expect(sent(plain.fetchImpl).body).toEqual({ draft_version: 3 });
    const canary = apiWith(reply(201, publishedRevision()));
    await canary.api.publish('csrf-1', SET, { draftVersion: 3, generation: 5, mode: 'canary' });
    expect(sent(canary.fetchImpl).body).toEqual({ draft_version: 3 });
    const immediate = apiWith(reply(201, publishedRevision()));
    await immediate.api.publish('csrf-1', SET, { draftVersion: 3, generation: 5, mode: 'immediate' });
    expect(sent(immediate.fetchImpl).body).toEqual({ draft_version: 3, rollout: { mode: 'immediate' } });
  });

  it.each([
    ['haltRollout', (api: ReturnType<typeof createManagedHttpApi>) => api.haltRollout('c', SET, ROLLOUT, 1)],
    ['promoteRollout', (api: ReturnType<typeof createManagedHttpApi>) => api.promoteRollout('c', SET, ROLLOUT, 1)],
    ['rollback', (api: ReturnType<typeof createManagedHttpApi>) => api.rollback('c', SET, { generation: 1, currentGeneration: 2, draftVersion: null })],
    ['putPolicy', (api: ReturnType<typeof createManagedHttpApi>) => api.putPolicy('c', SET, { canarySoakSeconds: 0, maxStaleSeconds: null, version: 1 })],
  ])('%s keeps the code, status and request id of a refusal, including step_up_required', async (_name, run) => {
    const { api } = apiWith(reply(403, { code: 'step_up_required', request_id: 'req-9', title: 'x' }));
    const error = await run(api).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 403, code: 'step_up_required' });
  });
});
```

Create `apps/web-console/src/managed/guardOps.test.ts`:

```ts
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { fakeManagedApi } from '../test/fakeManagedApi';
import { guardManaged } from './guard';

const calls = {
  haltRollout: (api: ReturnType<typeof guardManaged>) => api.haltRollout('c', 's', 'r', 1),
  promoteRollout: (api: ReturnType<typeof guardManaged>) => api.promoteRollout('c', 's', 'r', 1),
  rollback: (api: ReturnType<typeof guardManaged>) => api.rollback('c', 's', { generation: 1, currentGeneration: 2, draftVersion: null }),
  putPolicy: (api: ReturnType<typeof guardManaged>) => api.putPolicy('c', 's', { canarySoakSeconds: 0, maxStaleSeconds: null, version: 1 }),
} as const;

describe.each(Object.entries(calls))('the guard around %s', (name, run) => {
  it('ends the session on a 401 session_expired and never on a 403', async () => {
    const onSessionEnded = vi.fn();
    const onForbidden = vi.fn();
    const ended = guardManaged(fakeManagedApi({ [name]: async () => { throw new ApiError(401, 'session_expired', '', {}, null); } } as never), { onSessionEnded, onForbidden });
    await expect(run(ended)).rejects.toBeInstanceOf(ApiError);
    expect(onSessionEnded).toHaveBeenCalledTimes(1);
    const refused = guardManaged(fakeManagedApi({ [name]: async () => { throw new ApiError(403, 'step_up_required', '', {}, null); } } as never), { onSessionEnded, onForbidden });
    await expect(run(refused)).rejects.toBeInstanceOf(ApiError);
    expect(onSessionEnded).toHaveBeenCalledTimes(1);
    expect(onForbidden).toHaveBeenCalledWith({ poll: false });
  });
});
```

(`step_up_required` is a 403; the guard refetches `/me` for it like any 403, which is harmless: the roles are read again and nothing else changes.)

- [ ] **Step 2: Run the tests and see them fail**

`pnpm --filter web-console vitest run src/managed/managedOpsApi.test.ts src/managed/guardOps.test.ts` (from `apps/web-console`: `pnpm vitest run …`).
Expected: type errors and `api.haltRollout is not a function`.

- [ ] **Step 3: Implement**

`types.ts`, after `PublishedRevision`:

```ts
/** `POST .../rollback` (201): the new revision (`kind: "rollback"`), the rollout it opened, and whether the draft differs from what was rolled back to. */
export interface RollbackResult extends RevisionSummary {
  rollout: { id: string; mode: RolloutMode; state: RolloutState };
  draft_differs: boolean;
}
```

`ManagedApi.ts`: replace the `publish` member of the interface with

```ts
  /**
   * Publishes the saved draft as the next generation. `generation` is the generation the caller saw (`If-Match`);
   * `draftVersion` is the draft it reviewed. `mode: 'immediate'` is "Skip canary": the server needs an admin and a step-up for it.
   * Never retried by anything: a failure without an answer has an unknown outcome (see `classifyPublishFailure`).
   */
  publish(csrfToken: string, setId: string, request: { draftVersion: number; generation: number; mode?: RolloutMode }): Promise<PublishedRevision>;
  /**
   * Publishes the content of an earlier revision as a new generation, to every node at once (admin, step-up). `generation` is
   * the revision to go back to, `currentGeneration` the one the caller saw (`If-Match`). A `draftVersion` also replaces the draft
   * (`reset_draft`); `null` leaves it alone. Never retried: see `opsFlow`.
   */
  rollback(csrfToken: string, setId: string, request: { generation: number; currentGeneration: number; draftVersion: number | null }): Promise<RollbackResult>;
  /** Halts an open rollout (publisher). `version` is the rollout version the caller saw (`If-Match`). */
  haltRollout(csrfToken: string, setId: string, rolloutId: string, version: number): Promise<RolloutRead>;
  /** Force-promotes a rollout (admin, step-up). */
  promoteRollout(csrfToken: string, setId: string, rolloutId: string, version: number): Promise<RolloutRead>;
  /** Writes the rollout policy (admin, step-up). `version` is the policy version the caller saw (`If-Match`). */
  putPolicy(csrfToken: string, setId: string, request: { canarySoakSeconds: number; maxStaleSeconds: number | null; version: number }): Promise<RolloutPolicy>;
```

Add `RolloutMode` and `RollbackResult` to the type import. In `createManagedHttpApi`, add after `write`:

```ts
  const rolloutRead = (data: unknown, response: Response): RolloutRead => {
    const rollout = shaped<RolloutDetail>(data, (d) => typeof d.id === 'string' && typeof d.state === 'string' && typeof d.version === 'number');
    const date = Date.parse(response.headers.get('date') ?? '');
    return { rollout, etag: response.headers.get('etag'), serverNow: Number.isNaN(date) ? null : date };
  };
  const rolloutAction = async (action: 'halt' | 'promote', csrfToken: string, id: string, rolloutId: string, version: number) => {
    const { data, response } = await call(
      'POST',
      `${set(id)}/rollouts/${seg(rolloutId)}/${action}`,
      { 'X-CSRF-Token': csrfToken, 'Content-Type': 'application/json', 'If-Match': quoted(version) },
      undefined,
      { body: '{}', timeoutMs: WRITE_TIMEOUT_MS },
    );
    return rolloutRead(data, response);
  };
```

Replace the `publish` implementation and add the new members:

```ts
    publish: async (csrfToken, id, { draftVersion, generation, mode }) =>
      shaped<PublishedRevision>(
        await write('POST', `${set(id)}/publish`, csrfToken, { draft_version: draftVersion, ...(mode === 'immediate' ? { rollout: { mode } } : {}) }, { 'If-Match': quoted(generation) }),
        (d) => typeof d.generation === 'number' && typeof d.content_sha256 === 'string',
      ),
    rollback: async (csrfToken, id, { generation, currentGeneration, draftVersion }) =>
      shaped<RollbackResult>(
        await write('POST', `${set(id)}/rollback`, csrfToken, { generation, reset_draft: draftVersion !== null, draft_version: draftVersion }, { 'If-Match': quoted(currentGeneration) }),
        (d) => typeof d.generation === 'number' && typeof d.content_sha256 === 'string' && isRecord(d.rollout) && typeof d.draft_differs === 'boolean',
      ),
    haltRollout: (csrfToken, id, rolloutId, version) => rolloutAction('halt', csrfToken, id, rolloutId, version),
    promoteRollout: (csrfToken, id, rolloutId, version) => rolloutAction('promote', csrfToken, id, rolloutId, version),
    putPolicy: async (csrfToken, id, { canarySoakSeconds, maxStaleSeconds, version }) =>
      shaped<RolloutPolicy>(
        await write('PUT', `${set(id)}/policy`, csrfToken, { canary_soak_seconds: canarySoakSeconds, max_stale_seconds: maxStaleSeconds }, { 'If-Match': quoted(version) }),
        (d) => typeof d.version === 'number' && typeof d.canary_soak_seconds === 'number',
      ),
```

`guard.ts`: add inside the returned object, after `publish`:

```ts
    rollback: guard((...args: Args<'rollback'>) => api.rollback(...args)),
    haltRollout: guard((...args: Args<'haltRollout'>) => api.haltRollout(...args)),
    promoteRollout: guard((...args: Args<'promoteRollout'>) => api.promoteRollout(...args)),
    putPolicy: guard((...args: Args<'putPolicy'>) => api.putPolicy(...args)),
```

`fakeManagedApi.ts`: import `RollbackResult`, and add defaults to `api`:

```ts
    rollback: async (_csrf, _setId, { generation }) => ({ ...revision(6, { kind: 'rollback', rollback_of: generation, published_by: 'user-1' }), rollout: { id: '66666666-6666-4666-8666-666666666666', mode: 'immediate', state: 'promoted' }, draft_differs: false }) satisfies RollbackResult,
    haltRollout: async () => ({ rollout: rolloutDetail({ state: 'halted', version: 5, halted_by: 'user-1', halt_reason: [{ node_id: null, code: 'MANUAL_HALT', pointer: '' }] }), etag: '"5"', serverNow: null }),
    promoteRollout: async () => ({ rollout: rolloutDetail({ state: 'promoted', version: 5, promoted_by: 'user-1' }), etag: '"5"', serverNow: null }),
    putPolicy: async (_csrf, _setId, { canarySoakSeconds, maxStaleSeconds, version }) => policy({ canary_soak_seconds: canarySoakSeconds, max_stale_seconds: maxStaleSeconds, version: version + 1, updated_by: 'user-1' }),
```

`i18n/managedPublish.ts`, in `writeProblems` replace the `step_up_required` line and add:

```ts
  step_up_required: 'This needs a recent sign-in. Sign in again, then repeat the action.',
  rollout_not_open: 'The rollout is not open any more. Another person may have changed it.',
  revision_not_found: 'That revision does not exist.',
```

(`revision_not_found` is already in `problemText`'s switch; leave it there and do not add the line if `p.revision_not_found` already covers it, since the switch is consulted first.)

Create `apps/web-console/src/i18n/managedOps.ts`:

```ts
/**
 * Copy for U3m-c: the step-up, the typed confirmation, halt, force promote, rollback, the policy editor, "Skip canary", and
 * what the page says when an answer was lost. Plain sentences; the words are Publish, Roll back, Halt, Promote, Rollout,
 * Deployment set, Generation and Node. Spec sentences that are quoted in the spec are quoted here.
 */

const warning = 'The canary is a safety net against mistakes, not a security boundary.';

export const opsStrings = {
  stepUp: {
    title: 'Confirm it is you',
    body: 'This needs a recent sign-in. You will go to your identity provider and come back to this page. The dialog closes; press the button again afterwards.',
    start: 'Sign in again',
    starting: 'Going to your identity provider…',
    draftKept: 'Unsaved edits stay in this browser tab while you sign in again.',
    // Said instead of `draftKept` when keeping the edits did not work. They are lost if the person goes on.
    holdFailed: {
      too_large: 'Your unsaved edits are too large to keep in this browser tab, so they are lost when you sign in again. Save them to the draft first if you can, or sign in anyway.',
      unavailable: 'This browser does not let the console keep your unsaved edits, so they are lost when you sign in again. Save them to the draft first if you can, or sign in anyway.',
    },
    startAnyway: 'Sign in anyway',
    noticeLabel: 'Identity check',
    results: {
      ok: 'The sign-in again step finished. You can repeat the action now.',
      step_up_failed: 'The identity check did not complete, so nothing changed. Try again and sign in as yourself when the identity provider asks. If it keeps failing, ask an administrator to check the identity provider settings.',
      idp_unavailable: 'The identity provider could not be reached, so nothing changed. Try again in a moment.',
      login_cancelled: 'The sign-in did not complete at the identity provider: it was cancelled or ended with an error. Nothing changed.',
      access_denied: 'The identity provider refused the sign-in. Nothing changed.',
    },
    dismiss: 'Dismiss',
  },
  typed: {
    label: (name: string) => `Type the deployment set name, ${name}, to confirm`,
    reason: 'The confirm button stays disabled until the name matches exactly.',
    mismatch: 'The name does not match yet.',
  },
  common: {
    cancel: 'Cancel',
    close: 'Close',
    cannotCancel: 'This cannot be cancelled while it is being sent.',
    checking: 'No answer came. Checking what happened…',
    retryAfter: (seconds: number) => `Try again in about ${seconds} ${seconds === 1 ? 'second' : 'seconds'}.`,
    tryAgain: 'Try again',
    reading: 'Reading the current state…',
    reload: 'Read again',
    stale: (what: string) => `${what} changed since you opened this. Read it again and look before you act.`,
  },
  halt: {
    button: 'Halt rollout',
    title: (generation: string) => `Halt the rollout of generation ${generation}?`,
    body: 'Nodes that already accepted it keep it. Nodes that have not received it will not. Nothing is reverted. A publisher can publish a fix; an administrator can roll back or promote it anyway.',
    confirm: 'Halt rollout',
    sending: 'Halting the rollout…',
    notOpen: (state: string) => `The rollout is not open any more: it is ${state}. Nothing was halted by this.`,
    reason: 'Only a rollout that is canary or blocked can be halted.',
    done: 'The rollout is halted. Read the state below.',
    notDone: 'No halt was seen, and the rollout is still open. A slow control plane can still apply it, so read the rollout again before you try again.',
    changed: (state: string) => `The rollout is now ${state}. Someone else changed it; this page did not.`,
    cannotTell: 'The page could not find out whether the rollout was halted. Read the rollout again before you do anything else.',
  },
  promote: {
    button: 'Force promote',
    title: (generation: string) => `Force promote generation ${generation}?`,
    warning,
    body: 'Every node will be told to run it now, without waiting for the canary soak or for the canary nodes to accept it.',
    refused: 'Nodes that refused it will refuse it again.',
    refusals: 'What the nodes said',
    noRefusals: 'No node reported a refusal.',
    confirm: 'Force promote',
    sending: 'Promoting the rollout…',
    reason: 'Only an open rollout (canary, blocked or halted) can be promoted.',
    notOpen: (state: string) => `The rollout is not open any more: it is ${state}. Nothing was promoted by this.`,
    done: 'The rollout was promoted by force. The node table shows what each node runs.',
    notDone: 'No promotion was seen. A slow control plane can still apply it, so read the rollout again before you try again.',
    changed: (state: string) => `The rollout is now ${state}. Someone else changed it; this page did not.`,
    cannotTell: 'The page could not find out whether the rollout was promoted. Read the rollout again before you do anything else.',
    auditLink: 'See the audit row',
  },
  rollback: {
    button: 'Roll back to this revision',
    buttonOf: (generation: string) => `Roll back to generation ${generation}`,
    title: (target: string) => `Roll back to generation ${target}?`,
    publishes: (next: string, target: string) => `This publishes a new generation ${next} with the content of generation ${target} and sends it to every node at once. Nothing is undone or reused.`,
    noCanary: 'There is no canary: every node is told to run it now.',
    revalidated: 'The control plane checks the old content again with the running gateway before it publishes.',
    diffTitle: 'What changes against the current revision',
    diff: (add: number, remove: number, replace: number) => `${add + remove + replace} ${add + remove + replace === 1 ? 'change' : 'changes'}: ${add} added, ${remove} removed, ${replace} changed.`,
    sameContent: 'This revision has the same content as the current one.',
    resetDraft: 'Replace the draft with this revision',
    resetDraftHelp: 'Unchecked, your draft is left as it is.',
    resetDraftOverwrites: 'The saved draft is replaced by this revision. The old draft is not kept.',
    confirm: 'Roll back',
    sending: 'Rolling back…',
    reading: 'Reading the revision and the current state…',
    unreadable: 'The revision or the current state could not be read, so the dialog cannot say what will change.',
    invalidTitle: 'This revision no longer passes validation; choose another or fix the draft.',
    noChanges: 'This revision already equals the current one. Nothing was published.',
    moved: 'A newer generation was published since you opened this dialog. Close it, read the revision list again and choose again.',
    draftUnreadable: 'The draft could not be read, so it cannot be replaced from here.',
    draftChanged: 'The draft was saved by someone since you opened this dialog. Close it and open it again to see what it holds now.',
    notCreated: 'No new generation was seen. A slow control plane can still create it, so open the revision list before you try again.',
    cannotTell: 'The page could not find out whether the rollback happened. Open the revision list and look at the newest generation before you try again.',
    openRevisions: 'Open the revision list',
    retryable: 'Nothing was published. You can try again.',
    done: (generation: number) => `Rolled back: generation ${generation} was published.`,
    resultTitle: 'Rolled back',
    resultGeneration: 'New generation',
    resultOf: 'Content of generation',
    resultRollout: 'Rollout',
    resultFleet: 'Nodes',
    draftDiffers: 'Your draft differs from the rolled-back content.',
    draftReplaced: 'The draft was replaced by this revision.',
    recovered: 'The answer was lost; the revision list shows that it happened.',
    noRole: 'Only an administrator can roll back.',
  },
  policy: {
    edit: 'Edit policy',
    title: 'Edit the rollout policy',
    soak: 'Canary soak, in seconds',
    soakHelp: 'From 0 to 86 400. 0 promotes as soon as every canary node runs the new revision.',
    stale: 'Staleness limit',
    noLimit: 'No limit',
    limit: 'Limit, in seconds',
    limitHelp: 'From 1 800 to 31 536 000.',
    takesEffect: 'Takes effect at the next publish or rollback.',
    soakInvalid: 'Enter a whole number from 0 to 86 400.',
    limitInvalid: 'Enter a whole number from 1 800 to 31 536 000.',
    save: 'Save policy',
    saving: 'Saving…',
    saved: 'The policy was saved.',
    changedElsewhere: 'The policy was changed by someone else while you edited. The values below are theirs; look before you save again.',
    unchanged: 'Nothing changed.',
    notSaved: 'No change to the policy was seen. A slow control plane can still apply it, so read the policy again before you save again.',
    cannotTell: 'The page could not find out whether the policy was saved. Read the policy again before you save.',
    otherSame: 'The saved policy has the values you entered, so the save went through.',
  },
  skip: {
    legend: 'Skip canary',
    label: 'Publish to every node at once',
    help: 'The canary nodes do not get it first and there is no soak.',
    warning,
    notAdmin: 'Only an administrator can skip the canary.',
    effect: (generation: number) => `This publishes generation ${generation} to every node at once.`,
    confirm: 'Publish without a canary',
  },
  fleet: {
    reading: 'Reading what the nodes run…',
  },
  actions: {
    label: 'Rollout actions',
  },
};
```

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src/managed` then `pnpm typecheck` (or `pnpm tsc -b --noEmit`, whichever the package defines) and `pnpm lint`.
Expected: all pass; no type error in `fakeManagedApi.ts` (the four new members satisfy the interface).

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): the rollback, halt, promote and policy calls, their copy and their guard"`

---

### Task 7: SPA: the step-up round trip and the typed confirmation

Spec: D5, D12, §6 item 4, §15 (the typed-confirmation field has a visible label and the confirm button stays disabled with a described reason).

**Files:**
- Create: `apps/web-console/src/managed/stepUp.ts`
- Create: `apps/web-console/src/managed/stepUp.test.ts`
- Create: `apps/web-console/src/managed/StepUpPanel.tsx`
- Create: `apps/web-console/src/managed/StepUpNotice.tsx`
- Create: `apps/web-console/src/managed/TypedConfirm.tsx`
- Create: `apps/web-console/src/managed/StepUp.test.tsx`
- Modify: `apps/web-console/src/managed/ManagedContext.tsx`
- Modify: `apps/web-console/src/managed/ManagedRoot.tsx`
- Modify: `apps/web-console/src/test/sessionValue.ts`

**Interfaces:**
- Consumes: `ManagedSession.step_up_until`, `ManagedSessionValue`, the draft `holder`, `opsStrings`, `isRecord`.
- Produces: `STEP_UP_PATH`, `StepUpResult`, `stepUpHref(location)`, `readStepUpResult(search)`, `withoutStepUpResult(search)`, `stepUpFresh(until, now)`; `ManagedSessionValue.stepUpUntil`, `.startStepUp()` and `.stepUpHold` (a `HoldResult`: what keeping the unsaved edits came to at the last press); `<StepUpPanel />` (the "sign in again" block that a dialog shows); `<StepUpNotice />` (the banner after the return); `<TypedConfirm name value onChange id />` and `typedMatches(name, value)`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/stepUp.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { readStepUpResult, STEP_UP_PATH, stepUpFresh, stepUpHref, withoutStepUpResult } from './stepUp';

describe('stepUpHref', () => {
  it('returns to the page the person is on, with its query and fragment, encoded', () => {
    const href = stepUpHref({ pathname: '/sets/prod/configuration/policy', search: '?a=1', hash: '#x' });
    expect(href).toBe(`${STEP_UP_PATH}?return=${encodeURIComponent('/sets/prod/configuration/policy?a=1#x')}`);
  });

  it('drops an earlier step-up result so that it is not shown twice', () => {
    const href = stepUpHref({ pathname: '/sets/prod/configuration/policy', search: '?stepup=ok&a=1', hash: '' });
    expect(decodeURIComponent(href.split('return=')[1]!)).toBe('/sets/prod/configuration/policy?a=1');
  });

  it('never builds an address outside this origin', () => {
    expect(stepUpHref({ pathname: '/x', search: '', hash: '' }).startsWith('/auth/step-up?return=')).toBe(true);
  });
});

describe('the result in the address', () => {
  it.each(['ok', 'step_up_failed', 'idp_unavailable', 'login_cancelled', 'access_denied'])('reads %s', (code) => {
    expect(readStepUpResult(`?x=1&stepup=${code}`)).toBe(code);
  });

  it('ignores a value it has no copy for and an absent one', () => {
    expect(readStepUpResult('?stepup=<script>')).toBeNull();
    expect(readStepUpResult('?stepup=')).toBeNull();
    expect(readStepUpResult('')).toBeNull();
  });

  it('removes only the result from the query', () => {
    expect(withoutStepUpResult('?a=1&stepup=ok&b=2')).toBe('?a=1&b=2');
    expect(withoutStepUpResult('?stepup=ok')).toBe('');
    expect(withoutStepUpResult('')).toBe('');
  });
});

describe('stepUpFresh', () => {
  const now = Date.parse('2026-12-16T12:00:00Z');
  it('is fresh until five seconds before the end, so a request does not race the window', () => {
    expect(stepUpFresh('2026-12-16T12:10:00Z', now)).toBe(true);
    expect(stepUpFresh('2026-12-16T12:00:04Z', now)).toBe(false);
    expect(stepUpFresh('2026-12-16T11:59:00Z', now)).toBe(false);
  });
  it('leaves the decision to the server when the time cannot be read', () => {
    expect(stepUpFresh('soon', now)).toBe(true);
    expect(stepUpFresh(null, now)).toBe(true);
  });
});
```

Create `apps/web-console/src/managed/StepUp.test.tsx`:

```tsx
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { MemoryRouter, useLocation } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { opsStrings } from '../i18n/managedOps';
import { fakeSessionValue } from '../test/sessionValue';
import { ManagedSessionContext } from './ManagedContext';
import { StepUpNotice } from './StepUpNotice';
import { StepUpPanel } from './StepUpPanel';
import { TypedConfirm, typedMatches } from './TypedConfirm';

const t = opsStrings;

describe('StepUpPanel', () => {
  it('explains, says edits are kept and starts the step-up on press', async () => {
    const startStepUp = vi.fn();
    render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', startStepUp })}>
        <StepUpPanel />
      </ManagedSessionContext.Provider>,
    );
    expect(screen.getByText(t.stepUp.body)).toBeInTheDocument();
    expect(screen.getByText(t.stepUp.draftKept)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.start }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });
});

describe('StepUpNotice', () => {
  function Where() {
    const { search } = useLocation();
    return <output aria-label="search">{search}</output>;
  }

  it('shows the fixed sentence for the result in the address and removes the result from the address', async () => {
    render(
      <MemoryRouter initialEntries={['/sets/prod/configuration/policy?stepup=step_up_failed&a=1']}>
        <StepUpNotice />
        <Where />
      </MemoryRouter>,
    );
    expect(await screen.findByText(t.stepUp.results.step_up_failed!)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText('search')).toHaveTextContent('?a=1'));
    expect(screen.getByLabelText('search')).not.toHaveTextContent('stepup');
  });

  it('keeps the sentence after the address is cleaned, until it is dismissed', async () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=ok']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(await screen.findByText(t.stepUp.results.ok!)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.dismiss }));
    expect(screen.queryByText(t.stepUp.results.ok!)).toBeNull();
  });

  it('shows nothing for a value it does not know', () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=%3Cb%3E']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(screen.queryByRole('status')).toBeNull();
  });
});

describe('TypedConfirm', () => {
  function Harness({ name }: { name: string }) {
    const [value, setValue] = useState('');
    return (
      <>
        <TypedConfirm name={name} value={value} onChange={setValue} />
        <button type="button" aria-disabled={!typedMatches(name, value)} aria-describedby="typed-reason">
          Go
        </button>
      </>
    );
  }

  it('has a visible label that names the set, and the reason sentence', () => {
    render(<Harness name="payments" />);
    expect(screen.getByLabelText(t.typed.label('payments'))).toBeVisible();
    expect(screen.getByText(t.typed.reason)).toBeVisible();
  });

  it.each([
    ['payments', true],
    ['payment', false],
    ['Payments', false],
    [' payments', false],
    ['payments ', false],
    ['', false],
  ])('matches %j exactly: %s', (typed, ok) => {
    expect(typedMatches('payments', typed)).toBe(ok);
  });

  it('never matches an empty set name', () => {
    expect(typedMatches('', '')).toBe(false);
  });
});
```

- [ ] **Step 2: Run the tests and see them fail**

`pnpm vitest run src/managed/stepUp.test.ts src/managed/StepUp.test.tsx`. Expected: `Failed to resolve import './stepUp'`.

- [ ] **Step 3: Implement**

`apps/web-console/src/managed/stepUp.ts`:

```ts
/** The step-up round trip, as the browser sees it (spec D5): where to go, what came back, and whether to ask at all. */

export const STEP_UP_PATH = '/auth/step-up';

export const STEP_UP_RESULTS = ['ok', 'step_up_failed', 'idp_unavailable', 'login_cancelled', 'access_denied'] as const;
export type StepUpResult = (typeof STEP_UP_RESULTS)[number];

/** The address that starts a step-up and comes back to `location`, without any earlier result in its query. */
export function stepUpHref(location: { pathname: string; search: string; hash: string }): string {
  const back = `${location.pathname}${withoutStepUpResult(location.search)}${location.hash}`;
  return `${STEP_UP_PATH}?return=${encodeURIComponent(back)}`;
}

/** The result the console server put in the address, when it is one the page has copy for. */
export function readStepUpResult(search: string): StepUpResult | null {
  const value = new URLSearchParams(search).get('stepup');
  return (STEP_UP_RESULTS as readonly string[]).includes(value ?? '') ? (value as StepUpResult) : null;
}

/** The query without `stepup` (empty string when nothing else is left). */
export function withoutStepUpResult(search: string): string {
  const params = new URLSearchParams(search);
  params.delete('stepup');
  const text = params.toString();
  return text === '' ? '' : `?${text}`;
}

/** Five seconds before the end counts as the end: a request sent now could arrive after it. */
const MARGIN_MS = 5_000;

/**
 * Whether a dangerous action can be sent without asking for a step-up first. A time that cannot be read says "fresh": the
 * console server decides, and its 403 `step_up_required` opens the same panel.
 */
export function stepUpFresh(until: string | null | undefined, now: number): boolean {
  const end = Date.parse(until ?? '');
  return Number.isNaN(end) ? true : now < end - MARGIN_MS;
}
```

`StepUpPanel.tsx`:

```tsx
import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import styles from './Managed.module.css';
import { useRequiredManaged } from './ManagedContext';

const t = opsStrings.stepUp;

/**
 * What a dialog shows when the action needs a recent sign-in: one button, and what is true about the unsaved edits. Every dialog
 * renders this panel and none calls `startStepUp` itself, so the sentence about the edits is said in one place. When the edits
 * could not be kept, the first press said so and did not go; the button then reads "Sign in anyway".
 */
export function StepUpPanel() {
  const session = useRequiredManaged();
  const hold = session.stepUpHold;
  const lost = hold === 'too_large' || hold === 'unavailable' ? hold : null;
  return (
    <div role="group" aria-label={t.title} className={styles.notice}>
      <p>
        <strong>{t.title}</strong>
      </p>
      <p>{t.body}</p>
      {lost === null ? <p className={styles.muted}>{t.draftKept}</p> : <p role="alert">{t.holdFailed[lost]}</p>}
      <Button variant="primary" onPress={session.startStepUp}>
        {lost === null ? t.start : t.startAnyway}
      </Button>
    </div>
  );
}
```

`StepUpNotice.tsx`:

```tsx
import { useEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router';
import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import styles from './Managed.module.css';
import { readStepUpResult, withoutStepUpResult, type StepUpResult } from './stepUp';

const t = opsStrings.stepUp;

/**
 * The banner after the person comes back from the identity provider. The result is in the address (`?stepup=`); the notice
 * keeps it, takes it out of the address (so a reload does not show it again) and stays until it is dismissed.
 */
export function StepUpNotice() {
  const location = useLocation();
  const navigate = useNavigate();
  const [result, setResult] = useState<StepUpResult | null>(null);
  const found = readStepUpResult(location.search);
  useEffect(() => {
    if (found === null) return;
    setResult(found);
    void navigate({ pathname: location.pathname, search: withoutStepUpResult(location.search), hash: location.hash }, { replace: true });
  }, [found, location.pathname, location.search, location.hash, navigate]);
  if (result === null) return null;
  return (
    // A step-up that did not work is announced at once; the one that did is a polite note.
    <div role={result === 'ok' ? 'status' : 'alert'} aria-label={t.noticeLabel} className={result === 'ok' ? styles.notice : styles.problem}>
      <p>{t.results[result]}</p>
      <Button variant="quiet" onPress={() => setResult(null)}>
        {t.dismiss}
      </Button>
    </div>
  );
}
```

`TypedConfirm.tsx`:

```tsx
import { useId } from 'react';
import { opsStrings } from '../i18n/managedOps';
import forms from '../ui/forms.module.css';
import styles from './Managed.module.css';

const t = opsStrings.typed;

/** The typed name matches the set name exactly (case, spaces and all). An empty set name never matches. */
export const typedMatches = (name: string, typed: string): boolean => name !== '' && typed === name;

/**
 * The confirmation field of D12: a visible label that names the set, and the sentence that says why the confirm button is
 * disabled. The button points at `reasonId` with `aria-describedby`.
 */
export function TypedConfirm({ name, value, onChange, reasonId }: { name: string; value: string; onChange: (value: string) => void; reasonId?: string }) {
  const field = useId();
  const reason = reasonId ?? 'typed-reason';
  return (
    <div className={styles.stack}>
      <label htmlFor={field}>{t.label(name)}</label>
      <input
        id={field}
        className={forms.input}
        type="text"
        value={value}
        autoComplete="off"
        autoCapitalize="off"
        spellCheck={false}
        aria-describedby={reason}
        onChange={(event) => onChange(event.target.value)}
      />
      <span id={reason} className={styles.disabledReason}>
        {t.reason}
      </span>
    </div>
  );
}
```

`ManagedContext.tsx`, add to `ManagedSessionValue`:

```ts
  /** When the last sign-in or step-up stops being recent enough for a dangerous action (ISO time); read at load. */
  stepUpUntil: string;
  /** Saves the unsaved edits in this tab, then goes to the identity provider and comes back to this page (spec D5). */
  startStepUp: () => void;
```

`ManagedRoot.tsx`: import `stepUpHref` and `StepUpNotice`; add to `value`:

```ts
    stepUpUntil: mode.session.step_up_until,
    stepUpHold,
    startStepUp: () => {
      // The same hold as an ended session: unsaved edits survive the redirect in this tab (spec §6 item 4).
      const held = holder.current?.() ?? 'none';
      // Edits that could not be kept are not lost without being told: the first press only says so (the panel reads `stepUpHold`),
      // and the press after it goes on anyway.
      if ((held === 'too_large' || held === 'unavailable') && stepUpHold === 'none') {
        setStepUpHold(held);
        return;
      }
      env.assign(stepUpHref(window.location));
    },
```

with `const [stepUpHold, setStepUpHold] = useState<HoldResult>('none');` next to `heldResult`, and `stepUpHold: HoldResult` added to `ManagedSessionValue` in `ManagedContext.tsx` (`startStepUp` stays `() => void`).

and in `banners` after the `AccessStaleBanner` line: `<StepUpNotice />`.

`sessionValue.ts`, add to the default object: `stepUpUntil: '2999-01-01T00:00:00Z', startStepUp: () => undefined, stepUpHold: 'none',`.

Tests that go with the amendments above (they are in the code, `StepUp.test.tsx`, `stepUp.test.ts` and `ManagedRoot.stepUp.test.tsx`): the panel with `stepUpHold` `too_large` and `unavailable` does not show `draftKept`, shows the matching `holdFailed` sentence and offers only "Sign in anyway"; against the real root, a hold that fails does not call `assign` on the first press and does on the second, and a hold that works calls it on the first; the five `results` sentences are non-empty, different and keyed exactly like `STEP_UP_RESULTS` (the catalogue types them `Record<StepUpResult, string>`, so a missing one does not compile); a dismissed notice moves focus to `#main`; a failed result is announced with `role="alert"` and `ok` with `role="status"`; the held draft written before the redirect is offered again after the return.

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src` (the whole unit suite: existing `ManagedRoot` tests must pass unchanged), `pnpm typecheck`, `pnpm lint`.
Expected: all pass. If an existing `ManagedRoot.test.tsx` asserts the exact `value` shape, add the two fields there.

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): the step-up round trip, its notice and the typed confirmation"`

---

### Task 8: SPA: reconciliation for halt, force promote, rollback and the policy

Spec: §9 (outcome unknown), D13, plan decision for "never retried".

**Files:**
- Create: `apps/web-console/src/managed/opsFlow.ts`
- Create: `apps/web-console/src/managed/opsFlow.test.ts`

**Interfaces:**
- Consumes: `ManagedApi`, `ApiError`, `describeProblem`, `ProblemView`, `RECHECK_DELAY_MS`, `classifyPublishFailure` semantics, `opsStrings`.
- Produces: `classifyWriteFailure(error)`; `haltRollout`, `promoteRollout`, `rollBack`, `savePolicy` flows returning outcome unions; `publishDraft` is reused unchanged for an immediate publish (its `mode` goes in `PublishTarget`, Task 12).

Outcome shapes (all flows never retry; they read twice, `RECHECK_DELAY_MS` apart, when no answer came):

```ts
type Refused = { kind: 'refused'; problem: ProblemView; next: 'read_again' | 'step_up' | 'none' };
type NotDone = { kind: 'not_done'; problem: ProblemView };       // 503 set_busy / validator_busy: raised before any write
type Settled<T> = { kind: 'done'; value: T; recovered: boolean }
                | Refused | NotDone
                | { kind: 'not_applied'; problem: ProblemView }  // no answer, two reads agree nothing happened
                | { kind: 'changed_by_other'; problem: ProblemView; state: string } // halt/promote: the rollout is in a state we did not cause
                | { kind: 'cannot_tell'; problem: ProblemView };
```

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/opsFlow.test.ts`:

```ts
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer, TimedOut } from '../api/client';
import { fakeManagedApi, policy, rolloutDetail, revision } from '../test/fakeManagedApi';
import { classifyWriteFailure, haltRollout, promoteRollout, rollBack, savePolicy } from './opsFlow';
import { RECHECK_DELAY_MS } from './publishFlow';

const wait = vi.fn(async (_ms: number) => undefined);
beforeEach(() => wait.mockClear());
const ctx = (api: ReturnType<typeof fakeManagedApi>) => ({ api, csrfToken: 'csrf-1', wait });
const problem = (status: number, code: string, body: Record<string, unknown> = {}) => new ApiError(status, code, '', { code, ...body }, null);
const read = (over = {}) => ({ rollout: rolloutDetail(over), etag: '"4"', serverNow: null });

describe('classifyWriteFailure', () => {
  it.each([
    [problem(412, 'version_conflict'), 'refused'],
    [problem(409, 'rollout_not_open', { state: 'halted' }), 'refused'],
    [problem(403, 'step_up_required'), 'refused'],
    [problem(403, 'forbidden'), 'refused'],
    [problem(422, 'revision_invalid'), 'refused'],
    [problem(503, 'set_busy'), 'not_done'],
    [problem(503, 'validator_busy'), 'not_done'],
    [problem(503, 'database_unavailable'), 'unknown'],
    [problem(504, 'gatewayd_timeout'), 'unknown'],
    [problem(502, 'gatewayd_failed'), 'unknown'],
    [problem(500, 'internal'), 'unknown'],
    [new NoAnswer(), 'unknown'],
    [new TimedOut(), 'unknown'],
  ])('%#: %s', (error, kind) => {
    expect(classifyWriteFailure(error).kind).toBe(kind);
  });

  it('keeps the errors list of a 422, cleaned and cut', () => {
    const failure = classifyWriteFailure(problem(422, 'revision_invalid', { errors: [{ code: 'E1', pointer: '/spec/routes/0', message: 'bad\u202e' }, 'x', 7] }));
    expect(failure.errors).toEqual([{ code: 'E1', pointer: '/spec/routes/0', message: 'bad\ufffd' }]);
    expect(classifyWriteFailure(problem(422, 'revision_invalid')).errors).toEqual([]);
  });

  it('keeps the state a 409 rollout_not_open names, cleaned', () => {
    expect(classifyWriteFailure(problem(409, 'rollout_not_open', { state: 'halted' })).state).toBe('halted');
    expect(classifyWriteFailure(problem(409, 'rollout_not_open', { state: 'a\u202eb' })).state).toBe('a\ufffdb');
    expect(classifyWriteFailure(problem(412, 'version_conflict')).state).toBeNull();
  });

  it('says what the person can do next for a stale version and for a missing step-up', () => {
    expect(classifyWriteFailure(problem(412, 'version_conflict')).next).toBe('read_again');
    expect(classifyWriteFailure(problem(409, 'rollout_not_open')).next).toBe('read_again');
    expect(classifyWriteFailure(problem(403, 'step_up_required')).next).toBe('step_up');
    expect(classifyWriteFailure(problem(422, 'revision_invalid')).next).toBe('none');
  });

  it('never carries a wait-and-retry hint for an unknown outcome', () => {
    expect(classifyWriteFailure(problem(504, 'gatewayd_timeout')).problem.retryAfter).toBeNull();
  });
});

describe('haltRollout', () => {
  const target = { setId: 'set-1', rolloutId: 'r-1', version: 4, subject: 'user-1' };

  it('returns the halted rollout on an answer', async () => {
    const api = fakeManagedApi();
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome.kind).toBe('done');
    expect(api.haltRollout).toHaveBeenCalledWith('csrf-1', 'set-1', 'r-1', 4);
  });

  it('does not read anything after a refusal and never calls the write twice', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw problem(409, 'rollout_not_open', { state: 'promoted' }); } });
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'refused', next: 'read_again' });
    expect(api.getRollout).not.toHaveBeenCalled();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('says not done for a busy set without reading', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw problem(503, 'set_busy'); } });
    expect((await haltRollout(ctx(api), target)).kind).toBe('not_done');
    expect(api.getRollout).not.toHaveBeenCalled();
  });

  it('with no answer, finds the halt by this person in the first read and stops', async () => {
    const api = fakeManagedApi({
      haltRollout: async () => { throw new NoAnswer(); },
      getRollout: async () => read({ state: 'halted', halted_by: 'user-1', version: 5 }),
    });
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: true });
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    expect(wait).not.toHaveBeenCalled();
  });

  it('with no answer and the rollout halted by someone else, says someone else changed it', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new TimedOut(); }, getRollout: async () => read({ state: 'halted', halted_by: 'pat-publisher', version: 5 }) });
    expect(await haltRollout(ctx(api), target)).toMatchObject({ kind: 'changed_by_other', state: 'halted' });
  });

  it('with no answer and the rollout unchanged in two reads 3 s apart, says it did not happen', async () => {
    wait.mockClear();
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'canary', version: 4 }) });
    expect((await haltRollout(ctx(api), target)).kind).toBe('not_applied');
    expect(api.getRollout).toHaveBeenCalledTimes(2);
    expect(wait).toHaveBeenCalledWith(RECHECK_DELAY_MS);
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('cannot tell when the reads fail or the version moved without the state', async () => {
    const failing = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => { throw new NoAnswer(); } });
    expect((await haltRollout(ctx(failing), target)).kind).toBe('cannot_tell');
    const moved = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'canary', version: 9 }) });
    expect((await haltRollout(ctx(moved), target)).kind).toBe('cannot_tell');
  });
});

describe('promoteRollout', () => {
  const target = { setId: 'set-1', rolloutId: 'r-1', version: 4, subject: 'user-1' };

  it('recognises its own forced promotion by the subject, and not the distributor automatic one', async () => {
    const own = fakeManagedApi({ promoteRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'promoted', promoted_by: 'user-1', version: 5 }) });
    expect(await promoteRollout(ctx(own), target)).toMatchObject({ kind: 'done', recovered: true });
    const automatic = fakeManagedApi({ promoteRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'promoted', promoted_by: 'system:distributor', version: 5 }) });
    expect(await promoteRollout(ctx(automatic), target)).toMatchObject({ kind: 'changed_by_other', state: 'promoted' });
  });

  it('shows a halt or a replacement that happened meanwhile as a change by someone else', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'superseded', version: 5 }) });
    expect(await promoteRollout(ctx(api), target)).toMatchObject({ kind: 'changed_by_other', state: 'superseded' });
  });
});

describe('rollBack', () => {
  const target = { setId: 'set-1', targetGeneration: 3, currentGeneration: 6, contentSha256: 'cd'.repeat(32), draftVersion: null, subject: 'user-1' };
  const ours = (over = {}) => revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1', content_sha256: 'cd'.repeat(32), ...over });

  it('returns the new revision on an answer', async () => {
    const api = fakeManagedApi();
    const outcome = await rollBack(ctx(api), target);
    expect(outcome.kind).toBe('done');
    expect(api.rollback).toHaveBeenCalledWith('csrf-1', 'set-1', { generation: 3, currentGeneration: 6, draftVersion: null });
  });

  it('with no answer, finds a rollback revision by this person with the chosen rollback_of and the target content', async () => {
    const api = fakeManagedApi({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [ours()], next_before: null }) });
    const outcome = await rollBack(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: true });
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['another person', { published_by: 'pat-publisher' }],
    ['a publish, not a rollback', { kind: 'publish' as const, rollback_of: null }],
    ['another rollback target', { rollback_of: 2 }],
    ['other content', { content_sha256: 'ee'.repeat(32) }],
    ['the wrong generation', { generation: 8 }],
  ])('does not take a revision by %s for its own', async (_name, over) => {
    const api = fakeManagedApi({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [ours(over)], next_before: null }) });
    const outcome = await rollBack(ctx(api), target);
    expect(outcome.kind).not.toBe('done');
  });

  it('finds its own rollback although another person published after it', async () => {
    const api = fakeManagedApi({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [revision(8, { published_by: 'pat-publisher' }), ours()], next_before: null }) });
    expect(await rollBack(ctx(api), target)).toMatchObject({ kind: 'done', recovered: true });
    expect(api.listRevisions).toHaveBeenCalledWith('set-1', { limit: 3 });
  });

  it('says no generation was created when two reads both show the generation it started from', async () => {
    wait.mockClear();
    const api = fakeManagedApi({ rollback: async () => { throw new TimedOut(); }, listRevisions: async () => ({ items: [revision(6)], next_before: null }) });
    expect((await rollBack(ctx(api), target)).kind).toBe('not_applied');
    expect(api.listRevisions).toHaveBeenCalledTimes(2);
    expect(wait).toHaveBeenCalledWith(RECHECK_DELAY_MS);
  });

  it('cannot tell when a newer generation is not ours, and when a 504 from the validator leaves no proof', async () => {
    const api = fakeManagedApi({ rollback: async () => { throw problem(504, 'gatewayd_timeout'); }, listRevisions: async () => ({ items: [revision(7, { published_by: 'pat-publisher' })], next_before: null }) });
    expect((await rollBack(ctx(api), target)).kind).toBe('cannot_tell');
  });

  it.each([['revision_invalid', 422], ['no_changes', 409], ['not_validated', 409], ['generation_conflict', 412], ['revision_not_found', 404]])('shows %s as a refusal and reads nothing', async (code, status) => {
    const api = fakeManagedApi({ rollback: async () => { throw problem(status, code); } });
    expect(await rollBack(ctx(api), target)).toMatchObject({ kind: 'refused' });
    expect(api.listRevisions).not.toHaveBeenCalled();
  });

  it('passes the draft version on when the draft is to be replaced', async () => {
    const api = fakeManagedApi();
    await rollBack(ctx(api), { ...target, draftVersion: 9 });
    expect(api.rollback).toHaveBeenCalledWith('csrf-1', 'set-1', { generation: 3, currentGeneration: 6, draftVersion: 9 });
  });
});

describe('savePolicy', () => {
  const target = { setId: 'set-1', version: 2, canarySoakSeconds: 90, maxStaleSeconds: null, subject: 'user-1' };

  it('returns the saved policy on an answer', async () => {
    const outcome = await savePolicy(ctx(fakeManagedApi()), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: false });
  });

  it('with no answer, finds version + 1 by this person with the same values', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 90, max_stale_seconds: null }) });
    expect(await savePolicy(ctx(api), target)).toMatchObject({ kind: 'done', recovered: true });
  });

  it('does not take version + 1 with other values or by another person for its own', async () => {
    const other = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'ada-admin', canary_soak_seconds: 90 }) });
    expect((await savePolicy(ctx(other), target)).kind).toBe('changed_by_other');
    const values = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 91 }) });
    expect((await savePolicy(ctx(values), target)).kind).toBe('changed_by_other');
  });

  it('says it was not saved when two reads show the version it started from', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 2 }) });
    expect((await savePolicy(ctx(api), target)).kind).toBe('not_applied');
  });

  it('keeps a 412 as a refusal that says to read again', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw problem(412, 'version_conflict'); } });
    expect(await savePolicy(ctx(api), target)).toMatchObject({ kind: 'refused', next: 'read_again' });
  });
});
```

- [ ] **Step 2: Run the tests and see them fail**

`pnpm vitest run src/managed/opsFlow.test.ts`. Expected: `Failed to resolve import './opsFlow'`.

- [ ] **Step 3: Implement**

`apps/web-console/src/managed/opsFlow.ts`:

```ts
import { ApiError } from '../api/client';
import { opsStrings } from '../i18n/managedOps';
import type { ManagedApi } from './ManagedApi';
import { describeProblem, type ProblemView } from './managedErrors';
import { RECHECK_DELAY_MS } from './publishFlow';
import { isRecord } from './shape';
import { cleanShort } from './untrusted';
import type { RolloutDetail, RolloutPolicy, RollbackResult, RevisionSummary } from './types';

/**
 * What the page does with a write whose answer may be lost (spec §9, last row). The control plane has no idempotency key,
 * so nothing in this file ever sends a write a second time: when no answer came, it reads the state twice, 3 s apart, and
 * says only what the reads prove. A person decides about the next attempt.
 */

/** `state` is the state a 409 `rollout_not_open` names (a short, cleaned value), else null. */
export type Refused = { kind: 'refused'; problem: ProblemView; next: 'read_again' | 'step_up' | 'none'; state: string | null; errors: ProblemItem[] };

/** One entry of a 422's `errors` list, cleaned and cut. */
export interface ProblemItem {
  code: string;
  pointer: string;
  message: string;
}
export type NotDone = { kind: 'not_done'; problem: ProblemView };

export type Outcome<T> =
  | { kind: 'done'; value: T; recovered: boolean }
  | Refused
  | NotDone
  /** No answer, and two reads agree that nothing happened. */
  | { kind: 'not_applied'; problem: ProblemView }
  /** The state is one this person did not cause (someone else halted, promoted or saved). */
  | { kind: 'changed_by_other'; problem: ProblemView; state: string }
  /** No answer, and the reads could not settle it. */
  | { kind: 'cannot_tell'; problem: ProblemView };

export interface Ctx {
  api: ManagedApi;
  csrfToken: string;
  wait?: (ms: number) => Promise<void>;
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/** Raised before the control plane writes anything: a busy lock or a busy validator. */
const BEFORE_THE_WRITE = ['set_busy', 'validator_busy'];
const READ_AGAIN = ['version_conflict', 'generation_conflict', 'rollout_not_open', 'precondition_required', 'if_match_invalid'];

/**
 * `refused`: a 4xx, so nothing was written. `not_done`: 503 `set_busy` or `validator_busy`. `unknown`: no answer, a timeout,
 * an answer that is not JSON, or a 5xx that does not say it came before the write. An unknown outcome carries no retry hint.
 */
export function classifyWriteFailure(error: unknown): { kind: 'refused' | 'not_done' | 'unknown'; problem: ProblemView; next: 'read_again' | 'step_up' | 'none'; state: string | null; errors: ProblemItem[] } {
  const problem = describeProblem(error);
  if (error instanceof ApiError) {
    if (error.status === 503 && BEFORE_THE_WRITE.includes(error.code)) return { kind: 'not_done', problem, next: 'none', state: null, errors: [] };
    if (error.status >= 400 && error.status < 500) {
      const next = error.code === 'step_up_required' ? 'step_up' : READ_AGAIN.includes(error.code) ? 'read_again' : 'none';
      const state = error.code === 'rollout_not_open' && typeof error.body.state === 'string' ? cleanShort(error.body.state) : null;
      return { kind: 'refused', problem, next, state, errors: itemsOf(error.body.errors) };
    }
  }
  return { kind: 'unknown', problem: { ...problem, retryAfter: null }, next: 'none', state: null, errors: [] };
}

/** At most 50 entries of a server's `errors` list; anything that is not an object is skipped. */
const itemsOf = (value: unknown): ProblemItem[] =>
  Array.isArray(value)
    ? value
        .filter(isRecord)
        .slice(0, 50)
        .map((entry) => ({ code: cleanShort(entry.code, 64), pointer: cleanShort(entry.pointer, 200), message: cleanShort(entry.message, 300) }))
    : [];

const unknownText = (problem: ProblemView, text: string): ProblemView => ({ ...problem, text });

/** Two reads of the same thing, `RECHECK_DELAY_MS` apart. The first answer that proves something ends it. */
async function twice<T>(
  read: () => Promise<T>,
  judge: (value: T) => 'ours' | 'other' | 'unchanged' | 'unclear',
  wait: (ms: number) => Promise<void>,
): Promise<{ result: 'ours' | 'other' | 'not_applied' | 'cannot_tell'; value: T | null }> {
  try {
    const first = await read();
    const a = judge(first);
    if (a === 'ours' || a === 'other') return { result: a, value: first };
    await wait(RECHECK_DELAY_MS);
    const second = await read();
    const b = judge(second);
    if (b === 'ours' || b === 'other') return { result: b, value: second };
    return a === 'unchanged' && b === 'unchanged' ? { result: 'not_applied', value: second } : { result: 'cannot_tell', value: second };
  } catch {
    return { result: 'cannot_tell', value: null };
  }
}

// --- rollout actions ----------------------------------------------------------------------------------

export interface RolloutTarget {
  setId: string;
  rolloutId: string;
  /** The rollout version the person saw (`If-Match`). */
  version: number;
  subject: string;
}

export type RolloutDone = { rollout: RolloutDetail; etag: string | null; serverNow: number | null };

type RolloutAction = {
  call: (api: ManagedApi, csrf: string, target: RolloutTarget) => Promise<RolloutDone>;
  /** Did this person's action produce this state? */
  ours: (rollout: RolloutDetail, subject: string) => boolean;
  /** The states in which the rollout is still as it was before the action. */
  unchanged: (rollout: RolloutDetail, target: RolloutTarget) => boolean;
};

async function rolloutFlow({ api, csrfToken, wait = sleep }: Ctx, target: RolloutTarget, action: RolloutAction, text: { cannotTell: string; notDone: string; changed: (state: string) => string }): Promise<Outcome<RolloutDone>> {
  try {
    return { kind: 'done', value: await action.call(api, csrfToken, target), recovered: false };
  } catch (error) {
    const failure = classifyWriteFailure(error);
    if (failure.kind === 'not_done') return { kind: 'not_done', problem: failure.problem };
    if (failure.kind === 'refused') return { kind: 'refused', problem: failure.problem, next: failure.next, state: failure.state, errors: failure.errors };
    const judged = await twice(
      () => api.getRollout(target.setId, target.rolloutId),
      (read) => (action.ours(read.rollout, target.subject) ? 'ours' : action.unchanged(read.rollout, target) ? 'unchanged' : read.rollout.state === 'canary' || read.rollout.state === 'blocked' ? 'unclear' : 'other'),
      wait,
    );
    if (judged.result === 'ours' && judged.value) return { kind: 'done', value: judged.value, recovered: true };
    if (judged.result === 'other' && judged.value) return { kind: 'changed_by_other', problem: unknownText(failure.problem, text.changed(judged.value.rollout.state)), state: judged.value.rollout.state };
    if (judged.result === 'not_applied') return { kind: 'not_applied', problem: unknownText(failure.problem, text.notDone) };
    return { kind: 'cannot_tell', problem: unknownText(failure.problem, text.cannotTell) };
  }
}

export const haltRollout = (ctx: Ctx, target: RolloutTarget) =>
  rolloutFlow(
    ctx,
    target,
    {
      call: (api, csrf, t) => api.haltRollout(csrf, t.setId, t.rolloutId, t.version),
      ours: (rollout, subject) => rollout.state === 'halted' && rollout.halted_by === subject,
      unchanged: (rollout, t) => (rollout.state === 'canary' || rollout.state === 'blocked') && rollout.version === t.version,
    },
    opsStrings.halt,
  );

export const promoteRollout = (ctx: Ctx, target: RolloutTarget) =>
  rolloutFlow(
    ctx,
    target,
    {
      call: (api, csrf, t) => api.promoteRollout(csrf, t.setId, t.rolloutId, t.version),
      // The distributor promotes by itself as `system:distributor`: that is not this person's action.
      ours: (rollout, subject) => rollout.state === 'promoted' && rollout.promoted_by === subject,
      unchanged: (rollout, t) => (rollout.state === 'canary' || rollout.state === 'blocked' || rollout.state === 'halted') && rollout.version === t.version,
    },
    opsStrings.promote,
  );

// --- rollback -----------------------------------------------------------------------------------------

export interface RollbackTarget {
  setId: string;
  /** The revision the content comes from. */
  targetGeneration: number;
  /** The generation the person saw: the new one is this plus one. */
  currentGeneration: number;
  /** The content hash of the revision the person chose. */
  contentSha256: string;
  /** The draft version to send when the draft is to be replaced; null leaves the draft alone. */
  draftVersion: number | null;
  subject: string;
}

const isOurRollback = (revision: RevisionSummary, t: RollbackTarget) =>
  revision.generation === t.currentGeneration + 1 &&
  revision.kind === 'rollback' &&
  revision.rollback_of === t.targetGeneration &&
  revision.published_by === t.subject &&
  revision.content_sha256 === t.contentSha256;

export async function rollBack({ api, csrfToken, wait = sleep }: Ctx, target: RollbackTarget): Promise<Outcome<RollbackResult | (RevisionSummary & { rollout: null; draft_differs: null })>> {
  try {
    const value = await api.rollback(csrfToken, target.setId, { generation: target.targetGeneration, currentGeneration: target.currentGeneration, draftVersion: target.draftVersion });
    return { kind: 'done', value, recovered: false };
  } catch (error) {
    const failure = classifyWriteFailure(error);
    if (failure.kind === 'not_done') return { kind: 'not_done', problem: failure.problem };
    if (failure.kind === 'refused') return { kind: 'refused', problem: failure.problem, next: failure.next, state: failure.state, errors: failure.errors };
    // The newest three, not only the newest: somebody may have published after our rollback landed.
    const judged = await twice(
      async () => (await api.listRevisions(target.setId, { limit: 3 })).items,
      (newest) => (newest.some((revision) => isOurRollback(revision, target)) ? 'ours' : (newest[0]?.generation ?? 0) === target.currentGeneration ? 'unchanged' : 'unclear'),
      wait,
    );
    const mine = judged.value?.find((revision) => isOurRollback(revision, target));
    if (judged.result === 'ours' && mine) return { kind: 'done', value: { ...mine, rollout: null, draft_differs: null }, recovered: true };
    if (judged.result === 'not_applied') return { kind: 'not_applied', problem: unknownText(failure.problem, opsStrings.rollback.notCreated) };
    return { kind: 'cannot_tell', problem: unknownText(failure.problem, opsStrings.rollback.cannotTell) };
  }
}

// --- policy -------------------------------------------------------------------------------------------

export interface PolicyTarget {
  setId: string;
  /** The policy version the person saw (`If-Match`). */
  version: number;
  canarySoakSeconds: number;
  maxStaleSeconds: number | null;
  subject: string;
}

export async function savePolicy({ api, csrfToken, wait = sleep }: Ctx, target: PolicyTarget): Promise<Outcome<RolloutPolicy>> {
  try {
    const value = await api.putPolicy(csrfToken, target.setId, { canarySoakSeconds: target.canarySoakSeconds, maxStaleSeconds: target.maxStaleSeconds, version: target.version });
    return { kind: 'done', value, recovered: false };
  } catch (error) {
    const failure = classifyWriteFailure(error);
    if (failure.kind === 'not_done') return { kind: 'not_done', problem: failure.problem };
    if (failure.kind === 'refused') return { kind: 'refused', problem: failure.problem, next: failure.next, state: failure.state, errors: failure.errors };
    const judged = await twice(
      () => api.getPolicy(target.setId),
      (read) =>
        read.version === target.version + 1 && read.updated_by === target.subject && read.canary_soak_seconds === target.canarySoakSeconds && read.max_stale_seconds === target.maxStaleSeconds
          ? 'ours'
          : read.version === target.version
            ? 'unchanged'
            : 'other',
      wait,
    );
    if (judged.result === 'ours' && judged.value) return { kind: 'done', value: judged.value, recovered: true };
    if (judged.result === 'other') return { kind: 'changed_by_other', problem: unknownText(failure.problem, opsStrings.policy.changedElsewhere), state: 'changed' };
    if (judged.result === 'not_applied') return { kind: 'not_applied', problem: unknownText(failure.problem, opsStrings.policy.notSaved) };
    return { kind: 'cannot_tell', problem: unknownText(failure.problem, opsStrings.policy.cannotTell) };
  }
}
```

(An immediate publish is reconciled by `publishDraft`, unchanged: it already looks for `generation + 1`, `kind: publish`, this subject and the reviewed content hash, which is what an immediate publish creates.)

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src/managed`, `pnpm typecheck`, `pnpm lint`. Expected: all pass. In the halt "unchanged" test the second read keeps the same version, so the outcome is `not_applied`; in the "version moved" test `unchanged` is false and the state is `canary`, which `judge` returns as `unclear`, so the outcome is `cannot_tell`.

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): read back what happened when a halt, promote, rollback or policy answer is lost"`

---

### Task 9: SPA: Halt and Force promote on the rollout page

Spec: §11 (Actions: Halt, Force promote), D12, §7, §15.

**Files:**
- Create: `apps/web-console/src/managed/OperationDialog.tsx`
- Create: `apps/web-console/src/pages/managed/RolloutOperation.tsx`
- Create: `apps/web-console/src/pages/managed/RolloutActions.tsx`
- Create: `apps/web-console/src/pages/managed/RolloutActions.test.tsx`
- Create: `apps/web-console/src/pages/managed/haltedPolling.test.tsx`
- Modify: `apps/web-console/src/pages/managed/RolloutDetailPage.tsx`

**Interfaces:**
- Consumes: Tasks 6 to 8 (`opsStrings`, `haltRollout`, `promoteRollout`, `stepUpFresh`, `StepUpPanel`, `TypedConfirm`, `typedMatches`), `DisabledWithReason`, `ProblemCardBody`, `UntrustedText`, `targetText`.
- Produces: `OperationDialog`, `CancelButton`, `OutcomeProblem` (shared with Task 10); `RolloutOperation({kind, rollout, onChanged})`; `RolloutActions({rollout, onChanged})`.
- Step-up rule (Force promote): the dialog renders `<StepUpPanel />` and nothing else for the sign-in again step. It never calls `session.startStepUp` itself, never calls `session.assign` with the step-up address, and carries no copy of the sentence about the unsaved edits: `StepUpPanel` says it, and says the opposite (and offers "Sign in anyway") when `session.stepUpHold` is `too_large` or `unavailable`. The first press that cannot keep the edits does not navigate (proved once, against the real root, in Task 7's `ManagedRoot.stepUp.test.tsx`).

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/RolloutActions.test.tsx`:

```tsx
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { managedStrings } from '../../i18n/managed';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import type { ManagedRole, RolloutDetail } from '../../managed/types';
import { fakeManagedApi, rolloutDetail } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { RolloutActions } from './RolloutActions';

const t = opsStrings;
const open = (over: Partial<RolloutDetail> = {}) => rolloutDetail({ state: 'canary', version: 4, promoted_by: null, promoted_at: null, ...over });

function mount(role: ManagedRole, rollout: RolloutDetail, api = fakeManagedApi({}, role), session: Partial<Parameters<typeof fakeSessionValue>[0]> = {}) {
  const onChanged = vi.fn();
  const value = fakeSessionValue({ api, role, ...session });
  const tree = (current: RolloutDetail) => (
    <MemoryRouter>
      <ManagedSessionContext.Provider value={value}>
        <RolloutActions rollout={current} onChanged={onChanged} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>
  );
  const view = render(tree(rollout));
  // What the page does when its poll reads the rollout again.
  return { api, onChanged, rerender: (next: RolloutDetail) => view.rerender(tree(next)) };
}

afterEach(() => vi.useRealTimers());

describe('which controls each role gets', () => {
  it.each(['canary', 'blocked'] as const)('a publisher can halt a %s rollout and sees force promote disabled with the reason', (state) => {
    mount('publisher', open({ state }));
    expect(screen.getByRole('button', { name: t.halt.button })).not.toHaveAttribute('aria-disabled');
    const promote = screen.getByRole('button', { name: t.promote.button });
    expect(promote).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText(managedStrings.roles.requires('admin', 'publisher'))).toBeVisible();
  });

  it('an admin can do both on a canary rollout', () => {
    mount('admin', open());
    expect(screen.getByRole('button', { name: t.halt.button })).not.toHaveAttribute('aria-disabled');
    expect(screen.getByRole('button', { name: t.promote.button })).not.toHaveAttribute('aria-disabled');
  });

  it.each(['viewer', 'editor'] as const)('a %s sees both disabled with the role reason, and pressing does nothing', async (role) => {
    const { api } = mount(role, open());
    for (const name of [t.halt.button, t.promote.button]) {
      const button = screen.getByRole('button', { name });
      expect(button).toHaveAttribute('aria-disabled', 'true');
      await userEvent.click(button);
    }
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(api.haltRollout).not.toHaveBeenCalled();
  });

  it('a halted rollout cannot be halted again but an admin can promote it', () => {
    mount('admin', open({ state: 'halted' }));
    expect(screen.getByRole('button', { name: t.halt.button })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText(t.halt.reason)).toBeVisible();
    expect(screen.getByRole('button', { name: t.promote.button })).not.toHaveAttribute('aria-disabled');
  });

  it.each(['promoted', 'superseded'] as const)('a %s rollout has no actions', (state) => {
    mount('admin', open({ state }));
    expect(screen.queryByRole('button', { name: t.halt.button })).toBeNull();
    expect(screen.queryByRole('button', { name: t.promote.button })).toBeNull();
  });

  it('shows nothing for a rollout whose version is not a number', () => {
    mount('admin', open({ version: 'x' as unknown as number }));
    expect(screen.queryByRole('button', { name: t.halt.button })).toBeNull();
  });
});

describe('Halt', () => {
  it('asks first, focuses Cancel, sends the version it saw and asks the page to read again; it claims nothing', async () => {
    const { api, onChanged } = mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const dialog = screen.getByRole('alertdialog', { name: t.halt.title('5') });
    expect(within(dialog).getByRole('button', { name: t.common.cancel })).toHaveFocus();
    expect(within(dialog).getByText(t.halt.body)).toBeVisible();
    expect(api.haltRollout).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.haltRollout).toHaveBeenCalledWith('csrf-1', expect.any(String), '33333333-3333-4333-8333-333333333333', 4);
    expect(screen.queryByText(t.halt.done)).toBeNull(); // no success text of its own: the page shows the state it read
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('Cancel sends nothing', async () => {
    const { api, onChanged } = mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.common.cancel }));
    expect(api.haltRollout).not.toHaveBeenCalled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it('a 409 rollout_not_open names the state and offers to read again', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(409, 'rollout_not_open', '', { code: 'rollout_not_open', state: 'halted' }, null); } }, 'publisher');
    const { onChanged } = mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByText(t.halt.notOpen('halted'))).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: t.common.reload }));
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('a 412 asks to read again and never sends a second time', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null); } }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByRole('button', { name: t.common.reload })).toBeVisible();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('a busy set says nothing was halted and offers Try again, which is a person pressing a button', async () => {
    let busy = true;
    const api = fakeManagedApi({ haltRollout: async () => {
      if (busy) throw new ApiError(503, 'set_busy', '', { code: 'set_busy' }, 1);
      return { rollout: open({ state: 'halted' }), etag: '"5"', serverNow: null };
    } }, 'publisher');
    const { onChanged } = mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    await userEvent.click(await screen.findByRole('button', { name: t.common.tryAgain }));
    busy = false;
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(api.haltRollout).toHaveBeenCalledTimes(2);
  });

  it('with no answer it says it is checking, reads the rollout and never sends again', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => ({ rollout: open({ state: 'canary', version: 4 }), etag: '"4"', serverNow: null }) }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByText(t.common.checking)).toBeVisible();
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.halt.notDone)).toBeVisible();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
    expect(api.getRollout).toHaveBeenCalledTimes(2);
  });
});

describe('what the dialog was opened on', () => {
  it('sends the version of the moment it was opened; when the poll reads a newer one, Confirm is off, the dialog stays and says to read again', async () => {
    const { api, rerender, onChanged } = mount('publisher', open({ version: 4 }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const dialog = screen.getByRole('alertdialog');
    rerender(open({ version: 5, state: 'halted' }));
    expect(screen.getByRole('alertdialog')).toBeVisible(); // not unmounted although the trigger is now disabled
    expect(within(dialog).getByText(t.common.stale('The rollout'))).toBeVisible();
    expect(within(dialog).getByRole('button', { name: t.halt.confirm })).toBeDisabled();
    expect(api.haltRollout).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: t.common.reload }));
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('keeps the dialog open and the typed name when the rollout leaves the open states under it', async () => {
    const { rerender } = mount('admin', open({ state: 'halted', version: 4 }));
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    rerender(open({ state: 'promoted', version: 5 }));
    expect(screen.getByRole('alertdialog')).toBeVisible();
    expect(screen.getByLabelText(t.typed.label('payments'))).toHaveValue('payments');
    expect(screen.getByRole('button', { name: t.promote.confirm })).toBeDisabled();
  });

  it('sends once when the button is pressed twice in the same tick', async () => {
    const api = fakeManagedApi({ haltRollout: () => new Promise(() => undefined) }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const confirm = within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm });
    act(() => {
      fireEvent.click(confirm);
      fireEvent.click(confirm);
    });
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('after an operation went through, the focus is on the group of actions, not lost to the page', async () => {
    const { onChanged } = mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole('group', { name: t.actions.label })).toHaveFocus());
  });
});

describe('Force promote', () => {
  const refused = open({ state: 'halted', halt_reason: [{ node_id: 'edge-1', code: 'BAD_ROUTE', pointer: '/spec/routes/0' }] });

  it('lists what the nodes refused, warns, and keeps Confirm disabled until the set name is typed exactly', async () => {
    const { api } = mount('admin', refused);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    const dialog = screen.getByRole('alertdialog', { name: t.promote.title('5') });
    expect(within(dialog).getByRole('button', { name: t.common.cancel })).toHaveFocus();
    expect(within(dialog).getByText(t.promote.warning)).toBeVisible();
    expect(within(dialog).getByText(t.promote.refused)).toBeVisible();
    expect(within(dialog).getByText('edge-1', { exact: false })).toBeVisible();
    expect(within(dialog).getByText('BAD_ROUTE')).toBeVisible();
    const confirm = within(dialog).getByRole('button', { name: t.promote.confirm });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(t.typed.reason);
    const field = within(dialog).getByLabelText(t.typed.label('payments'));
    await userEvent.type(field, 'payment');
    expect(confirm).toBeDisabled();
    await userEvent.type(field, 's');
    expect(confirm).toBeEnabled();
    await userEvent.click(confirm);
    await waitFor(() => expect(api.promoteRollout).toHaveBeenCalledWith('csrf-1', expect.any(String), expect.any(String), 4));
  });

  it('says that no node reported a refusal when none did', async () => {
    mount('admin', open());
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    expect(screen.getByText(t.promote.noRefusals)).toBeVisible();
  });

  it('when the step-up is no longer fresh, shows the sign-in-again panel instead of a usable Confirm, and pressing it starts the step-up', async () => {
    const startStepUp = vi.fn();
    const { api } = mount('admin', refused, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    expect(screen.getByRole('button', { name: t.promote.confirm })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.start }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    expect(api.promoteRollout).not.toHaveBeenCalled();
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the dialog does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mount('admin', refused, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'too_large', startStepUp, assign });
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    expect(screen.queryByText(t.stepUp.draftKept)).toBeNull();
    expect(screen.getByText(t.stepUp.holdFailed.too_large)).toBeVisible();
    expect(screen.queryByRole('button', { name: t.stepUp.start })).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(api.promoteRollout).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });

  it('when the server says step_up_required although the page thought it was fresh, the same panel appears and nothing else changes', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }, 'admin');
    mount('admin', refused, api);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByRole('button', { name: t.stepUp.start })).toBeVisible();
    expect(api.promoteRollout).toHaveBeenCalledTimes(1);
  });

  it('a 403 forbidden is shown as the control plane said it', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new ApiError(403, 'forbidden', '', { code: 'forbidden', required_role: 'admin' }, null); } }, 'admin');
    mount('admin', refused, api);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByText(managedStrings.problems.forbidden('admin'))).toBeVisible();
  });

  it('an unknown outcome where the distributor promoted it by itself is not claimed as this person action', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const api = fakeManagedApi({
      promoteRollout: async () => { throw new NoAnswer(); },
      getRollout: async () => ({ rollout: open({ state: 'promoted', promoted_by: 'system:distributor', version: 5 }), etag: '"5"', serverNow: null }),
    }, 'admin');
    mount('admin', refused, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.promote.button }));
    await user.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await user.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByText(t.promote.changed('promoted'))).toBeVisible();
  });
});
```

Create `apps/web-console/src/pages/managed/haltedPolling.test.tsx`:

```tsx
import { act, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { managedStrings } from '../../i18n/managed';
import { fakeManagedApi, rolloutDetail } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';
import { ROLLOUT_POLL_MS } from './RolloutDetailPage';

const ID = '33333333-3333-4333-8333-333333333333';
const PATH = `/sets/payments/configuration/rollouts/${ID}`;
const reading = (rollout: ReturnType<typeof rolloutDetail>) => async () => ({ rollout, etag: `"${rollout.version}"`, serverNow: null });

beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('a halted rollout', () => {
  it('is read every 5 s for as long as it is halted, because an administrator can still promote it', async () => {
    const api = fakeManagedApi({ getRollout: reading(rolloutDetail({ state: 'halted', version: 5, halt_reason: [{ node_id: 'a', code: 'BAD', pointer: '' }] })) }, 'admin');
    renderManaged(PATH, api);
    await tick(0);
    await tick(ROLLOUT_POLL_MS * 6);
    expect(api.getRollout.mock.calls.length).toBe(7);
  });

  it('turns into the promoted state, announced once, when another administrator force-promotes it, and then settles', async () => {
    let current = rolloutDetail({ state: 'halted', version: 5, halt_reason: [{ node_id: 'a', code: 'BAD', pointer: '' }] });
    const api = fakeManagedApi({ getRollout: async () => ({ rollout: current, etag: `"${current.version}"`, serverNow: null }) }, 'viewer');
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText(managedStrings.rollout.explain.halted)).toBeInTheDocument();
    current = rolloutDetail({ state: 'promoted', version: 6, promoted_by: 'ada-admin', counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 } });
    await tick(ROLLOUT_POLL_MS);
    expect(screen.queryByText(managedStrings.rollout.explain.halted)).toBeNull();
    const announced = screen.getAllByRole('status').filter((el) => el.classList.contains('visually-hidden')).map((el) => el.textContent).join('|');
    expect(announced).toContain('Promoted');
    const calls = api.getRollout.mock.calls.length;
    await tick(ROLLOUT_POLL_MS * 4);
    expect(api.getRollout.mock.calls.length).toBe(calls); // promoted with every node on the target: settled
  });
});
```

(If `rolloutStateText('promoted')` is not the word "Promoted", use `rolloutStateText` imported from `./RolloutStateBadge` in the assertion; the file already exports it.)

- [ ] **Step 2: Run the tests and see them fail**

`pnpm vitest run src/pages/managed/RolloutActions.test.tsx src/pages/managed/haltedPolling.test.tsx`. Expected: `Failed to resolve import './RolloutActions'`; the polling test fails only if `isSettled` were changed, so it is the guard that keeps U3m-b's behaviour.

- [ ] **Step 3: Implement**

`apps/web-console/src/managed/OperationDialog.tsx`:

```tsx
import type { ReactNode } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { opsStrings } from '../i18n/managedOps';
import { Button } from '../ui/Button';
import dialog from '../ui/ConfirmDialog.module.css';
import { DisabledWithReason } from './DisabledWithReason';
import type { Outcome } from './opsFlow';
import styles from './Managed.module.css';
import { ProblemCardBody } from './ui';

/** The frame of a dangerous operation: an alert dialog that cannot be dismissed while something is being sent. */
export function OperationDialog({ isOpen, title, busy, onClose, children, actions }: { isOpen: boolean; title: string; busy: boolean; onClose: () => void; children: ReactNode; actions: ReactNode }) {
  return (
    <ModalOverlay isOpen={isOpen} isDismissable={!busy} isKeyboardDismissDisabled={busy} onOpenChange={(next) => !next && !busy && onClose()} className={dialog.overlay}>
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog}>
          <Heading slot="title" className={dialog.title}>
            {title}
          </Heading>
          <div className={styles.stack}>{children}</div>
          <div className={dialog.actions}>{actions}</div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}

/** Cancel gets the focus when the dialog opens (destructive dialogs focus Cancel first). While sending it cannot be pressed, and says why. */
export function CancelButton({ busy, onPress, label = opsStrings.common.cancel }: { busy: boolean; onPress: () => void; label?: string }) {
  return busy ? (
    <DisabledWithReason variant="secondary" reason={opsStrings.common.cannotCancel}>
      {label}
    </DisabledWithReason>
  ) : (
    <Button variant="secondary" onPress={onPress} autoFocus>
      {label}
    </Button>
  );
}

/** What a settled outcome that is not a success looks like. `text` replaces the sentence the code would give. */
export function OutcomeProblem({ outcome, text }: { outcome: Exclude<Outcome<unknown>, { kind: 'done' }>; text?: string }) {
  const calm = outcome.kind === 'not_applied' || outcome.kind === 'not_done';
  return (
    <div role="alert" className={calm ? styles.notice : styles.problem}>
      <ProblemCardBody problem={text === undefined ? outcome.problem : { ...outcome.problem, text }} />
    </div>
  );
}
```

`apps/web-console/src/pages/managed/RolloutOperation.tsx`:

```tsx
import { useRef, useState } from 'react';
import { opsStrings } from '../../i18n/managedOps';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import { OperationDialog, CancelButton, OutcomeProblem } from '../../managed/OperationDialog';
import { haltRollout, promoteRollout, type Outcome, type RolloutDone } from '../../managed/opsFlow';
import { isRecord } from '../../managed/shape';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { stepUpFresh } from '../../managed/stepUp';
import { TypedConfirm, typedMatches } from '../../managed/TypedConfirm';
import type { RolloutDetail } from '../../managed/types';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';
import { targetText } from './RolloutParts';

type Settled = Exclude<Outcome<RolloutDone>, { kind: 'done' }>;
type Phase = { name: 'confirm' } | { name: 'sending' } | { name: 'checking' } | { name: 'done'; outcome: Settled };

/** What the person was looking at when the dialog opened: the operation is sent against this, not against whatever the next poll reads. */
interface Seen {
  version: number;
  state: string;
}

/**
 * Halt (publisher) and Force promote (admin, step-up, typed set name). The action is sent once, against the version the
 * dialog was opened on; whatever comes back, the page reads the rollout again and shows the state it finds, never a
 * message of its own that says it worked. The dialog stays mounted when the page's poll changes the rollout under it:
 * the trigger may turn into a disabled control, Confirm turns off and the dialog says to read again.
 */
export function RolloutOperation({ kind, rollout, disabledReason, onEngage, onChanged }: {
  kind: 'halt' | 'promote';
  rollout: RolloutDetail;
  /** Why the trigger is disabled (the role or the state), or null when it can be used. */
  disabledReason: string | null;
  /** Called when a dialog is opened, so the parent keeps this component mounted while the rollout changes. */
  onEngage: () => void;
  onChanged: () => void;
}) {
  const { session, set } = useManagedSet();
  const s = kind === 'halt' ? opsStrings.halt : opsStrings.promote;
  const [open, setOpen] = useState(false);
  const [seen, setSeen] = useState<Seen | null>(null);
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' });
  const [typed, setTyped] = useState('');
  const [needStepUp, setNeedStepUp] = useState(false);
  const sending = useRef(false);
  const busy = phase.name === 'sending' || phase.name === 'checking';
  const outcome = phase.name === 'done' ? phase.outcome : null;
  const reasons = Array.isArray(rollout.halt_reason) ? rollout.halt_reason.filter(isRecord) : [];
  const typedOk = kind === 'halt' || typedMatches(set.name, typed);
  const stale = open && phase.name === 'confirm' && seen !== null && (rollout.version !== seen.version || rollout.state !== seen.state);

  const show = () => {
    setSeen({ version: rollout.version, state: rollout.state });
    setPhase({ name: 'confirm' });
    setTyped('');
    setNeedStepUp(kind === 'promote' && !stepUpFresh(session.stepUpUntil, Date.now()));
    setOpen(true);
    onEngage();
  };
  const close = () => setOpen(false);
  const readAgain = () => {
    setOpen(false);
    onChanged();
  };

  const send = async () => {
    if (sending.current || seen === null) return;
    sending.current = true;
    try {
      setPhase({ name: 'sending' });
      const run = kind === 'halt' ? haltRollout : promoteRollout;
      const result = await run(
        {
          api: session.api,
          csrfToken: session.csrfToken,
          wait: (ms) => {
            setPhase({ name: 'checking' });
            return new Promise((resolve) => setTimeout(resolve, ms));
          },
        },
        { setId: set.id, rolloutId: rollout.id, version: seen.version, subject: session.subject },
      );
      if (result.kind === 'done') {
        setOpen(false);
        onChanged();
        return;
      }
      if (result.kind === 'refused' && result.next === 'step_up') {
        setNeedStepUp(true);
        setPhase({ name: 'confirm' });
        return;
      }
      setPhase({ name: 'done', outcome: result });
    } finally {
      sending.current = false;
    }
  };

  const status = phase.name === 'sending' ? s.sending : phase.name === 'checking' ? opsStrings.common.checking : '';
  const refusedText = outcome?.kind === 'refused' && outcome.state !== null ? s.notOpen(outcome.state) : undefined;
  const confirmDisabled = busy || needStepUp || !typedOk || stale;

  return (
    <>
      {disabledReason !== null ? (
        <DisabledWithReason variant={kind === 'halt' ? 'secondary' : 'danger'} reason={disabledReason}>
          {s.button}
        </DisabledWithReason>
      ) : (
        <Button variant={kind === 'halt' ? 'secondary' : 'danger'} onPress={show}>
          {s.button}
        </Button>
      )}
      <OperationDialog
        isOpen={open}
        title={s.title(targetText(rollout))}
        busy={busy}
        onClose={close}
        actions={
          <>
            {(stale || (outcome && (outcome.kind === 'refused' || outcome.kind === 'changed_by_other' || outcome.kind === 'not_applied' || outcome.kind === 'cannot_tell'))) && (
              <Button variant="primary" onPress={readAgain}>
                {opsStrings.common.reload}
              </Button>
            )}
            {outcome?.kind === 'not_done' && (
              <Button variant="primary" onPress={() => setPhase({ name: 'confirm' })}>
                {opsStrings.common.tryAgain}
              </Button>
            )}
            <CancelButton busy={busy} onPress={close} label={outcome ? opsStrings.common.close : opsStrings.common.cancel} />
            {!outcome && (
              <Button variant="danger" isDisabled={confirmDisabled} aria-describedby={kind === 'promote' ? 'typed-reason' : undefined} onPress={() => void send()}>
                {s.confirm}
              </Button>
            )}
          </>
        }
      >
        <p>{s.body}</p>
        {stale && (
          <p role="alert" className={styles.notice}>
            {opsStrings.common.stale('The rollout')}
          </p>
        )}
        {kind === 'promote' && (
          <>
            <p role="note" className={styles.notice}>
              {opsStrings.promote.warning}
            </p>
            <p>{opsStrings.promote.refused}</p>
            <h3>{opsStrings.promote.refusals}</h3>
            {reasons.length === 0 ? (
              <p>{opsStrings.promote.noRefusals}</p>
            ) : (
              <ul>
                {reasons.map((reason, index) => (
                  <li key={index}>
                    <UntrustedText value={reason.node_id ?? ''} code /> <UntrustedText value={reason.code} code /> {reason.pointer ? <UntrustedText value={reason.pointer} code /> : null}
                  </li>
                ))}
              </ul>
            )}
            {!outcome && <TypedConfirm name={set.name} value={typed} onChange={setTyped} />}
          </>
        )}
        {needStepUp && !outcome && <StepUpPanel />}
        <p role="status" aria-live="polite">
          {status}
        </p>
        {outcome && <OutcomeProblem outcome={outcome} text={refusedText} />}
      </OperationDialog>
    </>
  );
}
```

`apps/web-console/src/pages/managed/RolloutActions.tsx`:

```tsx
import { useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { useManagedSet } from '../../managed/ManagedContext';
import { allowed } from '../../managed/roles';
import type { RolloutDetail } from '../../managed/types';
import styles from '../../managed/Managed.module.css';
import { RolloutOperation } from './RolloutOperation';

const t = opsStrings;

/**
 * Halt and Force promote for an open rollout (spec §7, §11): shown to everyone, disabled with the reason for a role that
 * cannot. Once a dialog has been opened the group stays, even if the poll finds the rollout promoted or halted, so the
 * dialog is never unmounted in the middle of a confirmation or a send. After an operation went through, the focus moves to
 * the group itself: the control that opened the dialog may be a different, disabled control by then.
 */
export function RolloutActions({ rollout, onChanged }: { rollout: RolloutDetail; onChanged: () => void }) {
  const { session } = useManagedSet();
  const [engaged, setEngaged] = useState(false);
  const group = useRef<HTMLDivElement>(null);
  const open = rollout.state === 'canary' || rollout.state === 'blocked' || rollout.state === 'halted';
  if ((!open && !engaged) || typeof rollout.version !== 'number') return null;
  const role = session.role ?? 'none';
  const haltable = rollout.state === 'canary' || rollout.state === 'blocked';
  const changed = () => {
    onChanged();
    requestAnimationFrame(() => group.current?.focus());
  };
  const haltReason = !allowed(session.role, 'haltRollout') ? managedStrings.roles.requires('publisher', role) : !haltable ? t.halt.reason : null;
  const promoteReason = !allowed(session.role, 'forcePromote') ? managedStrings.roles.requires('admin', role) : !open ? t.promote.reason : null;
  return (
    <div ref={group} tabIndex={-1} role="group" aria-label={t.actions.label} className={styles.row}>
      <RolloutOperation kind="halt" rollout={rollout} disabledReason={haltReason} onEngage={() => setEngaged(true)} onChanged={changed} />
      <RolloutOperation kind="promote" rollout={rollout} disabledReason={promoteReason} onEngage={() => setEngaged(true)} onChanged={changed} />
    </div>
  );
}
```

`RolloutDetailPage.tsx`: add imports `import { opsStrings } from '../../i18n/managedOps';` and `import { RolloutActions } from './RolloutActions';`. After `<p>{explanation(rollout)}</p>` insert:

```tsx
          <RolloutActions rollout={rollout} onChanged={() => void read.refresh()} />
```

and after the `</dl>` of the facts list insert:

```tsx
          {rollout.state === 'promoted' && typeof rollout.promoted_by === 'string' && rollout.promoted_by !== 'system:distributor' && (
            <p>
              <Link to="/activity">{opsStrings.promote.auditLink}</Link>
            </p>
          )}
```

(The link goes to Activity, which lists the `rollout.promote` row with `forced: true`; a link to one row needs an audit id the rollout detail does not carry.)

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src/pages/managed src/managed`, `pnpm typecheck`, `pnpm lint`. Expected: all pass, including the existing `rollouts.test.tsx` (the page gained a group of buttons only for open rollouts; where an existing test counts buttons, update the count and say why in the commit).

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): halt a rollout and force promote it, with a typed confirmation and a step-up"`

---

### Task 10: SPA: the Rollback dialog and its result

Spec: D13, §9, §11 (Rollback dialog), §7.

**Files:**
- Create: `apps/web-console/src/pages/managed/RollbackDialog.tsx`
- Create: `apps/web-console/src/pages/managed/RollbackResultCard.tsx`
- Create: `apps/web-console/src/pages/managed/RollbackDialog.test.tsx`
- Modify: `apps/web-console/src/pages/managed/RevisionsTab.tsx`
- Modify: `apps/web-console/src/pages/managed/RevisionViewerPage.tsx`

**Interfaces:**
- Consumes: Tasks 6 to 9 (`rollBack`, `OperationDialog`, `OutcomeProblem`, `StepUpPanel`, `stepUpFresh`), `pointerDiff`, `useRolloutProgress`, `rolloutPath`, `revisionsTabPath`.
- Step-up rule (Rollback): the dialog renders `<StepUpPanel />` and nothing else for the sign-in again step. It never calls `session.startStepUp` itself, never calls `session.assign` with the step-up address, and carries no copy of the sentence about the unsaved edits: `StepUpPanel` says it, and says the opposite (and offers "Sign in anyway") when `session.stepUpHold` is `too_large` or `unavailable`. The first press that cannot keep the edits does not navigate (proved once, against the real root, in Task 7's `ManagedRoot.stepUp.test.tsx`).
- Produces: `RollbackAction({ generation, onRolledBack })` (the trigger and the dialog); `RollbackResultCard`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/pages/managed/RollbackDialog.test.tsx`:

```tsx
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import type { ManagedApi } from '../../managed/ManagedApi';
import { draftRead, fakeManagedApi, revision } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { RollbackAction } from './RollbackDialog';

const t = opsStrings.rollback;
const doc = (name: string, extra: unknown[] = []) => ({ spec: { listeners: [], routes: extra, backends: [], policies: [], plugins: [] }, metadata: { name } });
const target = { ...revision(3, { content_sha256: 'cd'.repeat(32) }), document: doc('old') };
const current = { ...revision(6, { content_sha256: 'ee'.repeat(32) }), document: doc('new', [{ id: 'r1' }]) };

function apiFor(over: Partial<ManagedApi> = {}) {
  return fakeManagedApi({
    listRevisions: async () => ({ items: [revision(6)], next_before: null }),
    getRevision: async (_id: string, generation: number) => (generation === 3 ? target : current),
    getDraft: async () => draftRead({ version: 9 }),
    ...over,
  }, 'admin');
}

function mount(api = apiFor(), session: Parameters<typeof fakeSessionValue>[0] = {}) {
  const onRolledBack = vi.fn();
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'admin', ...session })}>
        <RollbackAction generation={3} onRolledBack={onRolledBack} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, onRolledBack };
}

const openIt = async () => {
  await userEvent.click(screen.getByRole('button', { name: t.buttonOf('3') }));
  return await screen.findByRole('alertdialog', { name: t.title('3') });
};

afterEach(() => vi.useRealTimers());

describe('the Rollback dialog', () => {
  it('reads first, then states the new generation, the effect, the diff and the unchecked draft box; Cancel has the focus', async () => {
    mount();
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.publishes('7', '3'))).toBeVisible();
    expect(within(dialog).getByText(t.noCanary)).toBeVisible();
    expect(within(dialog).getByText(t.revalidated)).toBeVisible();
    expect(within(dialog).getByText(t.diff(0, 1, 1))).toBeVisible(); // the route list loses an entry and the name changes
    const box = within(dialog).getByRole('checkbox', { name: t.resetDraft });
    expect(box).not.toBeChecked();
    expect(within(dialog).getByRole('button', { name: opsStrings.common.cancel })).toHaveFocus();
  });

  it('says so when the revision has the same content as the current one, and still lets the control plane decide', async () => {
    mount(apiFor({ getRevision: async () => target, listRevisions: async () => ({ items: [revision(3)], next_before: null }) }));
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.sameContent)).toBeVisible();
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeEnabled();
  });

  it('cannot say what changes when the reads fail, and offers nothing to confirm', async () => {
    mount(apiFor({ getRevision: async () => { throw new ApiError(502, 'control_plane_unreachable', '', {}, null); } }));
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.unreadable)).toBeVisible();
    expect(within(dialog).queryByRole('button', { name: t.confirm })).toBeNull();
  });

  it('sends the generation, the generation it saw and no draft version by default, and shows the result card', async () => {
    const { api, onRolledBack } = mount();
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await screen.findByRole('heading', { name: t.resultTitle })).toBeVisible();
    expect(api.rollback).toHaveBeenCalledWith('csrf-1', expect.any(String), { generation: 3, currentGeneration: 6, draftVersion: null });
    expect(onRolledBack).toHaveBeenCalledTimes(1);
    expect(screen.getByText(opsStrings.rollback.resultOf)).toBeVisible();
  });

  it('with the box ticked, warns that the draft is replaced and sends the draft version the dialog read', async () => {
    const { api } = mount();
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('checkbox', { name: t.resetDraft }));
    expect(within(dialog).getByText(t.resetDraftOverwrites)).toBeVisible();
    await userEvent.click(within(dialog).getByRole('button', { name: t.confirm }));
    await waitFor(() => expect(api.rollback).toHaveBeenCalledWith('csrf-1', expect.any(String), { generation: 3, currentGeneration: 6, draftVersion: 9 }));
  });

  it('with an unreadable draft, the box is disabled and says why', async () => {
    mount(apiFor({ getDraft: async () => { throw new ApiError(502, 'control_plane_unreachable', '', {}, null); } }));
    const dialog = await openIt();
    expect(await within(dialog).findByRole('checkbox', { name: t.resetDraft })).toBeDisabled();
    expect(within(dialog).getByText(t.draftUnreadable)).toBeVisible();
  });

  it('says in the result card when the draft differs from the content that was rolled back to', async () => {
    mount(apiFor({ rollback: async () => ({ ...revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1' }), rollout: { id: '66666666-6666-4666-8666-666666666666', mode: 'immediate', state: 'promoted' }, draft_differs: true }) }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await screen.findByText(t.draftDiffers)).toBeVisible();
    expect(screen.getByRole('link', { name: /rollout/i })).toHaveAttribute('href', expect.stringContaining('66666666-6666-4666-8666-666666666666'));
  });

  it('sends once when Confirm is pressed twice in the same tick', async () => {
    const { api } = mount(apiFor({ rollback: () => new Promise(() => undefined) }));
    const dialog = await openIt();
    const confirm = await within(dialog).findByRole('button', { name: t.confirm });
    act(() => {
      fireEvent.click(confirm);
      fireEvent.click(confirm);
    });
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it('with a stale step-up shows the sign-in-again panel and keeps Confirm disabled', async () => {
    const startStepUp = vi.fn();
    const { api } = mount(apiFor(), { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeDisabled();
    await userEvent.click(within(dialog).getByRole('button', { name: opsStrings.stepUp.start }));
    expect(startStepUp).toHaveBeenCalled();
    expect(api.rollback).not.toHaveBeenCalled();
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the dialog does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mount(apiFor(), { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'unavailable', startStepUp, assign });
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    expect(within(dialog).queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(within(dialog).getByText(opsStrings.stepUp.holdFailed.unavailable)).toBeVisible();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeDisabled();
    await userEvent.click(within(dialog).getByRole('button', { name: opsStrings.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    expect(api.rollback).not.toHaveBeenCalled();
  });

  it('lists the errors of a 422 revision_invalid and says to choose another', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(422, 'revision_invalid', '', { code: 'revision_invalid', errors: [{ code: 'BAD_ROUTE', pointer: '/spec/routes/0', message: 'no such backend' }] }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.invalidTitle)).toBeVisible();
    expect(within(dialog).getByText('/spec/routes/0')).toBeVisible();
    expect(within(dialog).getByText(/no such backend/)).toBeVisible();
  });

  it('says a 409 no_changes means the revision already equals the current one', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(409, 'no_changes', '', { code: 'no_changes' }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.noChanges)).toBeVisible();
  });

  it('says a 412 generation_conflict means a newer generation exists, and a draft 412 that the draft moved', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(412, 'generation_conflict', '', { code: 'generation_conflict' }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.moved)).toBeVisible();
  });

  it.each(['set_busy', 'validator_busy'])('a %s answer says nothing was published and offers Try again', async (code) => {
    mount(apiFor({ rollback: async () => { throw new ApiError(503, code, '', { code }, 2); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByRole('button', { name: opsStrings.common.tryAgain })).toBeVisible();
    expect(within(dialog).getByText(opsStrings.common.retryAfter(2))).toBeVisible();
  });

  it('with no answer, checks the revision list twice and finds its own rollback', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const ours = revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1', content_sha256: 'cd'.repeat(32) });
    let reads = 0;
    const { api } = mount(apiFor({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [++reads > 1 ? ours : revision(6)], next_before: null }) }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await screen.findByText(opsStrings.common.checking)).toBeVisible();
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.recovered)).toBeVisible();
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it('with no answer and nothing created in two reads, says no new generation was seen', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    mount(apiFor({ rollback: async () => { throw new NoAnswer(); } }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.notCreated)).toBeVisible();
  });

  it('when the checks cannot settle it, says so, offers the revision list and never sends again', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const { api } = mount(apiFor({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [revision(7, { published_by: 'pat-publisher' })], next_before: null }) }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.cannotTell)).toBeVisible();
    expect(screen.getByRole('link', { name: t.openRevisions })).toBeVisible();
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });
});
```

(The first test's expected counts are `diff(0, 1, 1)`: `pointerDiff` of the current document against the target document yields one removal and one replacement for the fixture above. If the diff library orders operations differently, the fixture changes, not the production code.)

- [ ] **Step 2: Run the tests and see them fail**

`pnpm vitest run src/pages/managed/RollbackDialog.test.tsx`. Expected: `Failed to resolve import './RollbackDialog'`.

- [ ] **Step 3: Implement**

`apps/web-console/src/pages/managed/RollbackResultCard.tsx`:

```tsx
import { Link } from 'react-router';
import { opsStrings } from '../../i18n/managedOps';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionsTabPath, rolloutPath } from '../../managed/managedPaths';
import { cleanShort } from '../../managed/untrusted';
import { Announcer, FleetBadge } from '../../managed/ui';
import { useRolloutProgress } from '../../managed/useRolloutProgress';
import type { RevisionSummary, RolloutMode, RolloutState } from '../../managed/types';

const t = opsStrings.rollback;

export interface RollbackShown extends RevisionSummary {
  /** Null when the answer was lost and the revision was found in the revision list. */
  rollout: { id: string; mode: RolloutMode; state: RolloutState } | null;
  draft_differs: boolean | null;
}

/**
 * What a 201 (or a recovered revision) turns the dialog into. Neutral in tone: the control plane stored a revision, no node
 * is said to run it until the fleet reading (the same fail-closed one as after a publish) says so.
 */
export function RollbackResultCard({ result, recovered, resetDraft }: { result: RollbackShown; recovered: boolean; resetDraft: boolean }) {
  const { session, set } = useManagedSet();
  const progress = useRolloutProgress(session.api, set, result.generation);
  const found = progress.reported && !progress.superseded ? progress.data?.rollout : null;
  const rolloutId = result.rollout?.id ?? found?.id ?? null;
  return (
    <div className={styles.stack}>
      <h3>{t.resultTitle}</h3>
      <dl>
        <div>
          <dt>{t.resultGeneration}</dt>
          <dd>{cleanShort(String(result.generation), 20)}</dd>
        </div>
        <div>
          <dt>{t.resultOf}</dt>
          <dd>{cleanShort(String(result.rollback_of ?? ''), 20)}</dd>
        </div>
        {result.rollout && (
          <div>
            <dt>{t.resultRollout}</dt>
            <dd>
              {cleanShort(result.rollout.mode)} · {cleanShort(result.rollout.state)}
            </dd>
          </div>
        )}
      </dl>
      {recovered && <p className={styles.muted}>{t.recovered}</p>}
      {resetDraft && result.draft_differs !== null && <p>{t.draftReplaced}</p>}
      {result.draft_differs === true && <p role="note">{t.draftDiffers}</p>}
      {!progress.reported && <p role="status">{opsStrings.fleet.reading}</p>}
      {progress.reported && !progress.superseded && progress.fleet && (
        <>
          <p>
            {t.resultFleet}: <FleetBadge fleet={progress.fleet} />
          </p>
          <p>{progress.fleet.detail}</p>
          <Announcer text={progress.fleet.label} />
        </>
      )}
      {rolloutId && <Link to={rolloutPath(rolloutId)}>{t.resultRollout}</Link>}
      <Link to={revisionsTabPath}>{t.openRevisions}</Link>
    </div>
  );
}
```

`apps/web-console/src/pages/managed/RollbackDialog.tsx`:

```tsx
import { useRef, useState } from 'react';
import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import { OperationDialog, CancelButton, OutcomeProblem } from '../../managed/OperationDialog';
import { rollBack, type Outcome } from '../../managed/opsFlow';
import { revisionsTabPath } from '../../managed/managedPaths';
import { describeProblem } from '../../managed/managedErrors';
import { pointerDiff } from '../../managed/pointerDiff';
import { allowed } from '../../managed/roles';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { stepUpFresh } from '../../managed/stepUp';
import type { Revision } from '../../managed/types';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { ProblemCardBody } from '../../managed/ui';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';
import { RollbackResultCard, type RollbackShown } from './RollbackResultCard';

const t = opsStrings.rollback;

interface Loaded {
  target: Revision;
  current: Revision;
  /** The version of the saved draft, or null when it could not be read. */
  draftVersion: number | null;
}

type Failed = Exclude<Outcome<unknown>, { kind: 'done' }>;
type Phase =
  | { name: 'reading' }
  | { name: 'unreadable'; error: unknown }
  | { name: 'ready' }
  | { name: 'sending' }
  | { name: 'checking' }
  | { name: 'failed'; outcome: Failed }
  | { name: 'done'; result: RollbackShown; recovered: boolean; resetDraft: boolean };

const counts = (changes: { op: string }[]) => ({
  add: changes.filter((c) => c.op === 'add').length,
  remove: changes.filter((c) => c.op === 'remove').length,
  replace: changes.filter((c) => c.op === 'replace').length,
});

/**
 * "Roll back to this revision" (admin, step-up). The dialog reads the revision, the newest revision and the draft when it
 * opens, says what will happen, and sends one request when the person confirms. Nothing here retries.
 */
export function RollbackAction({ generation, onRolledBack }: { generation: number; onRolledBack: () => void }) {
  const { session, set } = useManagedSet();
  const [open, setOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>({ name: 'reading' });
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [reset, setReset] = useState(false);
  const [needStepUp, setNeedStepUp] = useState(false);
  // A read that was cancelled (the dialog closed, or opened again) must not fill in a dialog that moved on.
  const attempt = useRef(0);
  // One request at a time, even for two presses in the same tick (the button is only disabled on the next render).
  const sending = useRef(false);
  const label = cleanShort(String(generation), 20);
  const busy = phase.name === 'sending' || phase.name === 'checking';

  const read = async (mine: number) => {
    try {
      const newest = (await session.api.listRevisions(set.id, { limit: 1 })).items[0];
      if (!newest) throw new Error('no revision');
      const target = await session.api.getRevision(set.id, generation);
      const current = newest.generation === generation ? target : await session.api.getRevision(set.id, newest.generation);
      const draft = await session.api.getDraft(set.id).catch(() => null);
      if (attempt.current !== mine) return;
      setLoaded({ target, current, draftVersion: draft && typeof draft.version === 'number' ? draft.version : null });
      setPhase({ name: 'ready' });
    } catch (error) {
      if (attempt.current === mine) setPhase({ name: 'unreadable', error });
    }
  };

  const show = () => {
    const mine = ++attempt.current;
    setLoaded(null);
    setReset(false);
    setPhase({ name: 'reading' });
    setNeedStepUp(!stepUpFresh(session.stepUpUntil, Date.now()));
    setOpen(true);
    void read(mine);
  };
  const close = () => {
    attempt.current += 1;
    setOpen(false);
  };

  const send = async () => {
    if (!loaded || sending.current) return;
    sending.current = true;
    const resetDraft = reset && loaded.draftVersion !== null;
    setPhase({ name: 'sending' });
    const outcome = await rollBack(
      {
        api: session.api,
        csrfToken: session.csrfToken,
        wait: (ms) => {
          setPhase({ name: 'checking' });
          return new Promise((resolve) => setTimeout(resolve, ms));
        },
      },
      {
        setId: set.id,
        targetGeneration: generation,
        currentGeneration: loaded.current.generation,
        contentSha256: loaded.target.content_sha256,
        draftVersion: resetDraft ? loaded.draftVersion : null,
        subject: session.subject,
      },
    );
    sending.current = false;
    if (outcome.kind === 'done') {
      setPhase({ name: 'done', result: outcome.value, recovered: outcome.recovered, resetDraft });
      onRolledBack();
      return;
    }
    if (outcome.kind === 'refused' && outcome.next === 'step_up') {
      setNeedStepUp(true);
      setPhase({ name: 'ready' });
      return;
    }
    setPhase({ name: 'failed', outcome });
  };

  const next = loaded ? loaded.current.generation + 1 : null;
  const changes = loaded ? counts(pointerDiff(loaded.current.document, loaded.target.document)) : null;
  const sameContent = loaded !== null && loaded.current.content_sha256 === loaded.target.content_sha256;
  const failed = phase.name === 'failed' ? phase.outcome : null;
  const status = phase.name === 'reading' ? t.reading : phase.name === 'sending' ? t.sending : phase.name === 'checking' ? opsStrings.common.checking : '';
  const failedText =
    failed?.kind === 'refused'
      ? failed.problem.code === 'no_changes'
        ? t.noChanges
        : failed.problem.code === 'revision_invalid'
          ? t.invalidTitle
          : failed.problem.code === 'generation_conflict'
            ? t.moved
            : failed.problem.code === 'version_conflict'
              ? t.draftChanged
              : undefined
      : failed?.kind === 'not_done'
        ? t.retryable
        : undefined;
  const ready = phase.name === 'ready' && loaded !== null;
  const done = phase.name === 'done' ? phase : null;

  return (
    <>
      <Button variant="secondary" aria-label={t.buttonOf(label)} onPress={show}>
        {t.button}
      </Button>
      <OperationDialog
        isOpen={open}
        title={t.title(label)}
        busy={busy}
        onClose={close}
        actions={
          <>
            {failed && (failed.kind === 'not_done') && (
              <Button variant="primary" onPress={() => setPhase({ name: 'ready' })}>
                {opsStrings.common.tryAgain}
              </Button>
            )}
            {phase.name === 'unreadable' && (
              <Button variant="primary" onPress={show}>
                {opsStrings.common.tryAgain}
              </Button>
            )}
            <CancelButton busy={busy} onPress={close} label={done || failed || phase.name === 'unreadable' ? opsStrings.common.close : opsStrings.common.cancel} />
            {ready && (
              <Button variant="danger" isDisabled={needStepUp} onPress={() => void send()}>
                {t.confirm}
              </Button>
            )}
          </>
        }
      >
        {phase.name === 'unreadable' && (
          <div role="alert" className={styles.problem}>
            <p>{t.unreadable}</p>
            <ProblemCardBody problem={describeProblem(phase.error)} />
          </div>
        )}
        {(ready || busy || failed) && loaded && next !== null && changes && (
          <>
            <p>{t.publishes(String(next), label)}</p>
            <p>{t.noCanary}</p>
            <p>{t.revalidated}</p>
            <h3>{t.diffTitle}</h3>
            <p>{sameContent ? t.sameContent : t.diff(changes.add, changes.remove, changes.replace)}</p>
            <div>
              <input
                id={`reset-${generation}`}
                type="checkbox"
                checked={reset && loaded.draftVersion !== null}
                disabled={loaded.draftVersion === null || busy}
                onChange={(event) => setReset(event.target.checked)}
                aria-describedby={`reset-help-${generation}`}
              />{' '}
              <label htmlFor={`reset-${generation}`}>{t.resetDraft}</label>
              <p id={`reset-help-${generation}`} className={styles.muted}>
                {loaded.draftVersion === null ? t.draftUnreadable : reset ? t.resetDraftOverwrites : t.resetDraftHelp}
              </p>
            </div>
            {needStepUp && <StepUpPanel />}
          </>
        )}
        <p role="status" aria-live="polite">
          {status}
        </p>
        {failed && (
          <>
            <OutcomeProblem outcome={failed} text={failedText} />
            {failed.kind === 'refused' && failed.problem.code === 'revision_invalid' && failed.errors.length > 0 && (
              <ul>
                {failed.errors.map((error, index) => (
                  <li key={index}>
                    <UntrustedText value={error.pointer} code /> <UntrustedText value={error.code} code /> <UntrustedText value={error.message} />
                  </li>
                ))}
              </ul>
            )}
            {failed.kind === 'cannot_tell' && <Link to={revisionsTabPath}>{t.openRevisions}</Link>}
          </>
        )}
        {done && <RollbackResultCard result={done.result} recovered={done.recovered} resetDraft={done.resetDraft} />}
      </OperationDialog>
    </>
  );
}

/** The trigger for a role that cannot roll back: shown, disabled, with the reason (spec §7). */
export function RollbackUnavailable({ role }: { role: string | null }) {
  return <DisabledWithReason reason={managedStrings.roles.requires('admin', role ?? 'none')}>{t.button}</DisabledWithReason>;
}

export const canRollBack = (role: Parameters<typeof allowed>[0]) => allowed(role, 'rollback');
```

`RevisionsTab.tsx`: import `RollbackAction, canRollBack`; compute `const isAdmin = canRollBack(session.role); const showActions = canUse || isAdmin;`; change the header cell to `{showActions && <th scope="col">{a.actions}</th>}`; replace the actions cell with

```tsx
                    {showActions && (
                      <td>
                        <div className={styles.row}>
                          {canUse && <UseAsDraftButton generation={revision.generation} onReplaced={setReplaced} />}
                          {isAdmin && <RollbackAction generation={revision.generation} onRolledBack={refresh} />}
                        </div>
                      </td>
                    )}
```

and above the table, next to the `needsEditor` line, add `{!isAdmin && <p className={styles.muted}>{opsStrings.rollback.noRole}</p>}` (import `opsStrings`). Update the doc comment "rolling back is U3m-c" to "an administrator can roll back".

`RevisionViewerPage.tsx`: import `RollbackAction, RollbackUnavailable, canRollBack`; after the `{isEditor && !canUse && <DraftUnavailable />}` line insert

```tsx
          <div className={styles.row}>
            {canRollBack(session.role) ? <RollbackAction generation={generation} onRolledBack={() => void liveRead.refresh()} /> : <RollbackUnavailable role={session.role} />}
          </div>
```

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src`, `pnpm typecheck`, `pnpm lint`. Expected: all pass. Add to the existing `configuration.test.tsx` (or the viewer's test) one assertion per role: a publisher on a revision page sees "Roll back to this revision" with `aria-disabled="true"` and the requires-admin text; an admin sees it enabled; a viewer's revision list shows no button and the `noRole` sentence. Write them next to the existing role tests, in the same style.

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): roll back to a revision, with the diff, an unchecked draft box and the result card"`

---

### Task 11: SPA: the rollout policy editor

Spec: §11 (Policy tab), D5, §9.

**Files:**
- Create: `apps/web-console/src/pages/managed/PolicyEditor.tsx`
- Create: `apps/web-console/src/pages/managed/PolicyEditor.test.tsx`
- Create: `apps/web-console/src/managed/policyInput.ts`
- Create: `apps/web-console/src/managed/policyInput.test.ts`
- Modify: `apps/web-console/src/pages/managed/PolicyTab.tsx`
- Modify: `apps/web-console/src/i18n/managed.ts` (remove `policy.editNotYet`)

**Interfaces:**
- Consumes: `savePolicy`, `StepUpPanel`, `stepUpFresh`, `humanDuration`, `usePolled`'s `read.refresh`.
- Step-up rule (the policy save): the dialog renders `<StepUpPanel />` and nothing else for the sign-in again step. It never calls `session.startStepUp` itself, never calls `session.assign` with the step-up address, and carries no copy of the sentence about the unsaved edits: `StepUpPanel` says it, and says the opposite (and offers "Sign in anyway") when `session.stepUpHold` is `too_large` or `unavailable`. The first press that cannot keep the edits does not navigate (proved once, against the real root, in Task 7's `ManagedRoot.stepUp.test.tsx`).
- Produces: `parseSoak(text)`, `parseLimit(text)`, `SOAK_MAX`, `LIMIT_MIN`, `LIMIT_MAX`; `PolicyEditor({ policy, onChanged })`.

- [ ] **Step 1: Write the failing tests**

Create `apps/web-console/src/managed/policyInput.test.ts`:

```ts
import { describe, expect, it } from 'vitest';
import { LIMIT_MAX, LIMIT_MIN, parseLimit, parseSoak, SOAK_MAX } from './policyInput';

describe('the soak field', () => {
  it.each([['0', 0], ['600', 600], [String(SOAK_MAX), SOAK_MAX], [' 90 ', 90]])('accepts %j', (text, value) => {
    expect(parseSoak(text)).toBe(value);
  });
  it.each(['', ' ', '-1', '86401', '1.5', '1e3', '0x10', 'abc', '1 000', '٣'])('refuses %j', (text) => {
    expect(parseSoak(text)).toBeNull();
  });
});

describe('the limit field', () => {
  it.each([[String(LIMIT_MIN), LIMIT_MIN], ['3600', 3600], [String(LIMIT_MAX), LIMIT_MAX]])('accepts %j', (text, value) => {
    expect(parseLimit(text)).toBe(value);
  });
  it.each(['', '0', '1799', '31536001', '-5', '1.5', 'x'])('refuses %j', (text) => {
    expect(parseLimit(text)).toBeNull();
  });
});
```

Create `apps/web-console/src/pages/managed/PolicyEditor.test.tsx`:

```tsx
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import type { ManagedRole, RolloutPolicy } from '../../managed/types';
import { fakeManagedApi, policy } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { PolicyEditor } from './PolicyEditor';

const t = opsStrings.policy;

function mount(role: ManagedRole, current: RolloutPolicy = policy({ version: 2, canary_soak_seconds: 600, max_stale_seconds: null }), api = fakeManagedApi({}, role), session: Parameters<typeof fakeSessionValue>[0] = {}) {
  const onChanged = vi.fn();
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role, ...session })}>
        <PolicyEditor policy={current} onChanged={onChanged} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, onChanged };
}
const edit = async () => userEvent.click(screen.getByRole('button', { name: t.edit }));
const soakField = () => screen.getByLabelText(t.soak);

afterEach(() => vi.useRealTimers());

describe('who can edit', () => {
  it.each(['viewer', 'editor', 'publisher'] as const)('a %s sees the control disabled with the reason', async (role) => {
    mount(role);
    expect(screen.getByRole('button', { name: t.edit })).toHaveAttribute('aria-disabled', 'true');
    await userEvent.click(screen.getByRole('button', { name: t.edit }));
    expect(screen.queryByLabelText(t.soak)).toBeNull();
  });
  it('an admin opens a form with the current values', async () => {
    mount('admin', policy({ canary_soak_seconds: 90, max_stale_seconds: 7200 }));
    await edit();
    expect(soakField()).toHaveValue('90');
    expect(screen.getByRole('radio', { name: t.limit })).toBeChecked();
    expect(screen.getByLabelText(t.limit)).toHaveValue('7200');
    expect(screen.getByText(t.takesEffect)).toBeVisible();
  });
});

describe('the fields', () => {
  it('shows a human duration under each value and the bounds as text', async () => {
    mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '3600');
    expect(screen.getByText(/1 h/)).toBeVisible();
    expect(screen.getByText(t.soakHelp)).toBeVisible();
  });

  it.each(['86401', '-1', '1.5', 'abc', ''])('refuses a soak of %j with a message and a disabled Save', async (text) => {
    mount('admin');
    await edit();
    await userEvent.clear(soakField());
    if (text) await userEvent.type(soakField(), text);
    expect(screen.getByText(t.soakInvalid)).toBeVisible();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
    expect(soakField()).toHaveAttribute('aria-invalid', 'true');
  });

  it('No limit is the default for a policy without one, and choosing a limit needs a valid number', async () => {
    mount('admin');
    await edit();
    expect(screen.getByRole('radio', { name: t.noLimit })).toBeChecked();
    await userEvent.click(screen.getByRole('radio', { name: t.limit }));
    await userEvent.clear(screen.getByLabelText(t.limit));
    await userEvent.type(screen.getByLabelText(t.limit), '1799');
    expect(screen.getByText(t.limitInvalid)).toBeVisible();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
  });

  it('keeps Save disabled while nothing differs from the saved policy', async () => {
    mount('admin');
    await edit();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
    expect(screen.getByText(t.unchanged)).toBeVisible();
  });
});

describe('saving', () => {
  it('sends both fields and the policy version, null for no limit, and asks the page to read again', async () => {
    const { api, onChanged } = mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '90');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.putPolicy).toHaveBeenCalledWith('csrf-1', expect.any(String), { canarySoakSeconds: 90, maxStaleSeconds: null, version: 2 });
  });

  it('sends the limit when one is chosen', async () => {
    const { api } = mount('admin');
    await edit();
    await userEvent.click(screen.getByRole('radio', { name: t.limit }));
    await userEvent.type(screen.getByLabelText(t.limit), '3600');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await waitFor(() => expect(api.putPolicy).toHaveBeenCalledWith('csrf-1', expect.any(String), { canarySoakSeconds: 600, maxStaleSeconds: 3600, version: 2 }));
  });

  it('sends once when Save is pressed twice in the same tick, and the focus goes to the note after the save', async () => {
    const { api, onChanged } = mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '90');
    const save = screen.getByRole('button', { name: t.save });
    act(() => {
      fireEvent.click(save);
      fireEvent.click(save);
    });
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByText(t.saved)).toHaveFocus());
  });

  it('with a stale step-up shows the panel and sends nothing; the server step_up_required shows the same panel', async () => {
    const startStepUp = vi.fn();
    const stale = mount('admin', undefined, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await userEvent.click(await screen.findByRole('button', { name: opsStrings.stepUp.start }));
    expect(startStepUp).toHaveBeenCalled();
    expect(stale.api.putPolicy).not.toHaveBeenCalled();
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the page does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const stale = mount('admin', undefined, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'too_large', startStepUp, assign });
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(opsStrings.stepUp.holdFailed.too_large)).toBeVisible();
    expect(screen.queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(stale.api.putPolicy).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: opsStrings.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });

  it('shows the control planes refusal for a bound the page did not catch, with the field it names', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new ApiError(422, 'request_invalid', '', { code: 'request_invalid', errors: [{ code: 'less_than_equal', pointer: '/canary_soak_seconds', message: 'too big' }] }, null); } }, 'admin');
    mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText('/canary_soak_seconds')).toBeVisible();
  });

  it('a 412 reads the policy again, says someone else changed it and shows their values; nothing was sent twice', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null); } }, 'admin');
    const { onChanged } = mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(t.changedElsewhere)).toBeVisible();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('with no answer it checks the policy twice: version + 1 by this person with the same values counts as saved', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 90, max_stale_seconds: null }) }, 'admin');
    const { onChanged } = mount('admin', undefined, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.edit }));
    await user.clear(soakField());
    await user.type(soakField(), '90');
    await user.click(screen.getByRole('button', { name: t.save }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(await screen.findByText(t.otherSame)).toBeVisible();
    expect(onChanged).toHaveBeenCalled();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('with no answer and the policy unchanged in two reads, says no change was seen', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 2 }) }, 'admin');
    mount('admin', undefined, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.edit }));
    await user.clear(soakField());
    await user.type(soakField(), '90');
    await user.click(screen.getByRole('button', { name: t.save }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.notSaved)).toBeVisible();
  });
});
```

- [ ] **Step 2: Run the tests and see them fail**

`pnpm vitest run src/managed/policyInput.test.ts src/pages/managed/PolicyEditor.test.tsx`. Expected: unresolved imports.

- [ ] **Step 3: Implement**

`apps/web-console/src/managed/policyInput.ts`:

```ts
/** The bounds of the policy (spec §11; the control plane enforces them too and its refusal is shown when this page missed one). */
export const SOAK_MAX = 86_400;
export const LIMIT_MIN = 1_800;
export const LIMIT_MAX = 31_536_000;

/** Digits only (ASCII), no sign, no fraction, no exponent: a count of seconds. */
const parseCount = (text: string): number | null => {
  const trimmed = text.trim();
  return /^[0-9]{1,10}$/.test(trimmed) ? Number(trimmed) : null;
};

/** The canary soak in seconds, or null when the text is not a whole number from 0 to 86 400. */
export function parseSoak(text: string): number | null {
  const value = parseCount(text);
  return value !== null && value <= SOAK_MAX ? value : null;
}

/** The staleness limit in seconds, or null when the text is not a whole number from 1 800 to 31 536 000. */
export function parseLimit(text: string): number | null {
  const value = parseCount(text);
  return value !== null && value >= LIMIT_MIN && value <= LIMIT_MAX ? value : null;
}
```

`apps/web-console/src/pages/managed/PolicyEditor.tsx`:

```tsx
import { useEffect, useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import { OutcomeProblem } from '../../managed/OperationDialog';
import { savePolicy, type Outcome } from '../../managed/opsFlow';
import { parseLimit, parseSoak } from '../../managed/policyInput';
import { allowed } from '../../managed/roles';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { stepUpFresh } from '../../managed/stepUp';
import type { RolloutPolicy } from '../../managed/types';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import styles from '../../managed/Managed.module.css';
import { humanDuration } from './format';

const t = opsStrings.policy;

type Failed = Exclude<Outcome<RolloutPolicy>, { kind: 'done' }>;

/**
 * The edit control of the Policy tab. Admin only (disabled with the reason for the others). The outer part keeps what
 * happened to the last save; the form is keyed by the policy version, so a policy someone else saved replaces the entries
 * instead of being saved over by accident.
 */
export function PolicyEditor({ policy, onChanged }: { policy: RolloutPolicy; onChanged: () => void }) {
  const { session } = useManagedSet();
  const [open, setOpen] = useState(false);
  const [note, setNoteState] = useState<{ text: string; n: number } | null>(null);
  const noteRef = useRef<HTMLParagraphElement>(null);
  const setNote = (text: string) => setNoteState((previous) => ({ text, n: (previous?.n ?? 0) + 1 }));
  // The form that held the focus is gone after a save: the focus goes to the sentence that says what happened.
  useEffect(() => {
    if (note) noteRef.current?.focus();
  }, [note]);
  if (!allowed(session.role, 'editPolicy')) {
    return <DisabledWithReason reason={managedStrings.roles.requires('admin', session.role ?? 'none')}>{t.edit}</DisabledWithReason>;
  }
  return (
    <div className={styles.stack}>
      {note && (
        <p ref={noteRef} tabIndex={-1} role="status" className={styles.notice}>
          {note.text}
        </p>
      )}
      {!open ? (
        <Button variant="secondary" onPress={() => setOpen(true)}>
          {t.edit}
        </Button>
      ) : (
        <PolicyForm
          key={policy.version}
          policy={policy}
          onClose={() => setOpen(false)}
          onSaved={(text) => {
            setNote(text);
            setOpen(false);
            onChanged();
          }}
          onOtherChange={(text) => {
            setNote(text);
            onChanged();
          }}
        />
      )}
    </div>
  );
}

function PolicyForm({ policy, onClose, onSaved, onOtherChange }: { policy: RolloutPolicy; onClose: () => void; onSaved: (text: string) => void; onOtherChange: (text: string) => void }) {
  const { session, set } = useManagedSet();
  const [soak, setSoak] = useState(String(policy.canary_soak_seconds));
  const [limited, setLimited] = useState(policy.max_stale_seconds !== null);
  const [limit, setLimit] = useState(policy.max_stale_seconds === null ? '' : String(policy.max_stale_seconds));
  const [needStepUp, setNeedStepUp] = useState(false);
  const [sending, setSending] = useState<'no' | 'sending' | 'checking'>('no');
  const [failed, setFailed] = useState<Failed | null>(null);
  const sendingRef = useRef(false);

  const soakValue = parseSoak(soak);
  const limitValue = limited ? parseLimit(limit) : null;
  const valid = soakValue !== null && (!limited || limitValue !== null);
  const nextLimit = limited ? limitValue : null;
  const same = valid && soakValue === policy.canary_soak_seconds && nextLimit === policy.max_stale_seconds;
  const busy = sending !== 'no';

  const save = async () => {
    if (sendingRef.current || !valid || same || soakValue === null) return;
    if (!stepUpFresh(session.stepUpUntil, Date.now())) {
      setNeedStepUp(true);
      return;
    }
    sendingRef.current = true;
    setFailed(null);
    setSending('sending');
    const outcome = await savePolicy(
      {
        api: session.api,
        csrfToken: session.csrfToken,
        wait: (ms) => {
          setSending('checking');
          return new Promise((resolve) => setTimeout(resolve, ms));
        },
      },
      { setId: set.id, version: policy.version, canarySoakSeconds: soakValue, maxStaleSeconds: nextLimit, subject: session.subject },
    );
    setSending('no');
    sendingRef.current = false;
    if (outcome.kind === 'done') {
      onSaved(outcome.recovered ? t.otherSame : t.saved);
      return;
    }
    if (outcome.kind === 'refused' && outcome.next === 'step_up') {
      setNeedStepUp(true);
      return;
    }
    if (outcome.kind === 'refused' && outcome.next === 'read_again') {
      onOtherChange(t.changedElsewhere);
      return;
    }
    if (outcome.kind === 'changed_by_other') {
      onOtherChange(t.changedElsewhere);
      return;
    }
    setFailed(outcome);
  };

  const status = sending === 'sending' ? t.saving : sending === 'checking' ? opsStrings.common.checking : '';
  return (
    <form
      className={styles.stack}
      aria-label={t.title}
      onSubmit={(event) => {
        event.preventDefault();
        void save();
      }}
    >
      <div>
        <label htmlFor="policy-soak">{t.soak}</label>
        <input id="policy-soak" type="text" inputMode="numeric" value={soak} aria-invalid={soakValue === null} aria-describedby="policy-soak-help" onChange={(event) => setSoak(event.target.value)} />
        <p id="policy-soak-help" className={styles.muted}>
          {t.soakHelp} {soakValue === null ? <span role="alert">{t.soakInvalid}</span> : <span>({humanDuration(soakValue)})</span>}
        </p>
      </div>
      <fieldset>
        <legend>{t.stale}</legend>
        <label>
          <input type="radio" name="stale" checked={!limited} onChange={() => setLimited(false)} /> {t.noLimit}
        </label>
        <label>
          <input type="radio" name="stale" checked={limited} onChange={() => setLimited(true)} /> {t.limit}
        </label>
        <label htmlFor="policy-limit" className="visually-hidden">
          {t.limit}
        </label>
        <input id="policy-limit" type="text" inputMode="numeric" value={limit} disabled={!limited} aria-invalid={limited && limitValue === null} aria-describedby="policy-limit-help" onChange={(event) => setLimit(event.target.value)} />
        <p id="policy-limit-help" className={styles.muted}>
          {t.limitHelp} {limited && (limitValue === null ? <span role="alert">{t.limitInvalid}</span> : <span>({humanDuration(limitValue)})</span>)}
        </p>
      </fieldset>
      <p className={styles.muted}>{t.takesEffect}</p>
      {same && <p>{t.unchanged}</p>}
      {needStepUp && <StepUpPanel />}
      <p role="status" aria-live="polite">
        {status}
      </p>
      {failed && (
        <>
          <OutcomeProblem outcome={failed} />
          {failed.kind === 'refused' && failed.errors.length > 0 && (
            <ul>
              {failed.errors.map((error, index) => (
                <li key={index}>
                  <UntrustedText value={error.pointer} code /> <UntrustedText value={error.message} />
                </li>
              ))}
            </ul>
          )}
        </>
      )}
      <div className={styles.row}>
        <Button variant="primary" type="submit" isDisabled={!valid || same || busy || needStepUp}>
          {t.save}
        </Button>
        <Button variant="secondary" isDisabled={busy} onPress={onClose}>
          {opsStrings.common.cancel}
        </Button>
      </div>
    </form>
  );
}
```

(Two label elements, a visible "Limit, in seconds" radio label and a hidden field label with the same text, would give the field and the radio the same accessible name. The test therefore finds the radio by role and the field by `getByLabelText`, which returns the field because the radio's label wraps text only. If axe or the tests report an ambiguous name, change the hidden label to `t.limit` plus " (value)" through a new string; do not drop the label.)

`PolicyTab.tsx`: import `PolicyEditor`; delete the `editReason` constant and the `<DisabledWithReason reason={editReason}>{t.edit}</DisabledWithReason>` line and the `DisabledWithReason` import; render after the rules list `{isRecord(policy) && isCount(policy.version) && typeof policy.canary_soak_seconds === 'number' && <PolicyEditor policy={policy as unknown as RolloutPolicy} onChanged={() => void read.refresh()} />}` (import the `RolloutPolicy` type); change the doc comment to "The rollout policy of the set. An admin edits it (with a step-up)". In `i18n/managed.ts` delete the `editNotYet` line and the `edit` string only if nothing else uses it (`t.edit` of `managedStrings.policy` is replaced by `opsStrings.policy.edit`; grep for `managedStrings.policy.edit` first).

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src`, `pnpm typecheck`, `pnpm lint`. Expected: all pass; the existing policy tests that looked for the "not available yet" sentence now look for the disabled role reason or the enabled admin button (update them and say so in the commit).

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): edit the rollout policy, with bounds, a step-up and a read-back when the answer is lost"`

---

### Task 12: SPA: "Skip canary" on publish

Spec: D12, §7, §11 (Publish dialog), §9.

**Files:**
- Create: `apps/web-console/src/pages/managed/SkipCanaryOption.tsx`
- Modify: `apps/web-console/src/pages/managed/PublishDialog.tsx`
- Modify: `apps/web-console/src/managed/publishFlow.ts`
- Modify: `apps/web-console/src/pages/managed/PublishDialog.test.tsx`
- Modify: `apps/web-console/src/managed/publishFlow.test.ts` (or the file that tests `publishDraft`; add the cases below)

**Interfaces:**
- Consumes: Tasks 6 and 7, `PublishTarget`, `publishDraft`.
- Produces: `PublishTarget.mode?: 'canary' | 'immediate'`; `SkipCanaryOption`.
- Step-up rule (Skip canary): the dialog renders `<StepUpPanel />` and nothing else for the sign-in again step. It never calls `session.startStepUp` itself, never calls `session.assign` with the step-up address, and carries no copy of the sentence about the unsaved edits: `StepUpPanel` says it, and says the opposite (and offers "Sign in anyway") when `session.stepUpHold` is `too_large` or `unavailable`. The first press that cannot keep the edits does not navigate (proved once, against the real root, in Task 7's `ManagedRoot.stepUp.test.tsx`).

- [ ] **Step 1: Write the failing tests**

Append to `apps/web-console/src/pages/managed/PublishDialog.test.tsx`:

```tsx
import { opsStrings } from '../../i18n/managedOps';
import type { ManagedRole } from '../../managed/types';
import { NoAnswer } from '../../api/client';

function mountAs(role: ManagedRole, api = fakeManagedApi({}, role), session: Parameters<typeof fakeSessionValue>[0] = {}) {
  const props = { isOpen: true, review: review(), reviewedSha: SHA, reviewedGeneration: 5, changes: { add: 1, remove: 2, replace: 3 }, refreshing: false, onClose: vi.fn(), onPublished: vi.fn(), onReviewAgain: vi.fn() };
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role, ...session })}>
        <PublishDialog {...props} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, props };
}

describe('PublishDialog: Skip canary', () => {
  const s = opsStrings.skip;

  it('is a usable box for an admin and unchecked by default; the normal publish is unchanged', async () => {
    const { api } = mountAs('admin');
    expect(screen.getByRole('checkbox', { name: s.label })).not.toBeChecked();
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 }));
  });

  it('is shown to a publisher as a disabled box with the reason, and ticking it does nothing', async () => {
    mountAs('publisher');
    const box = screen.getByRole('checkbox', { name: s.label });
    expect(box).toBeDisabled();
    expect(box).toHaveAccessibleDescription(new RegExp(s.notAdmin));
    await userEvent.click(box);
    expect(box).not.toBeChecked();
  });

  it('when ticked: warns, states the effect, replaces Publish by the typed confirmation and keeps it disabled until the name matches', async () => {
    const { api } = mountAs('admin');
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    expect(screen.getByText(s.warning)).toBeVisible();
    expect(screen.getByText(s.effect(6))).toBeVisible();
    const confirm = screen.getByRole('button', { name: s.confirm });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(opsStrings.typed.reason);
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    expect(confirm).toBeEnabled();
    await userEvent.click(confirm);
    await waitFor(() => expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5, mode: 'immediate' }));
  });

  it('unticking goes back to the normal publish and forgets what was typed', async () => {
    mountAs('admin');
    const box = screen.getByRole('checkbox', { name: s.label });
    await userEvent.click(box);
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'pay');
    await userEvent.click(box);
    expect(screen.getByRole('button', { name: 'Publish' })).toBeEnabled();
    await userEvent.click(box);
    expect(screen.getByLabelText(opsStrings.typed.label('payments'))).toHaveValue('');
  });

  it('with a stale step-up shows the panel and keeps the confirm disabled', async () => {
    const startStepUp = vi.fn();
    const { api } = mountAs('admin', undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    expect(screen.getByRole('button', { name: s.confirm })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: opsStrings.stepUp.start }));
    expect(startStepUp).toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the dialog does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mountAs('admin', undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'too_large', startStepUp, assign });
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    expect(screen.queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(screen.getByText(opsStrings.stepUp.holdFailed.too_large)).toBeVisible();
    expect(screen.getByRole('button', { name: s.confirm })).toBeDisabled();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: opsStrings.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });

  it('shows the same panel when the server says step_up_required', async () => {
    const api = fakeManagedApi({ publish: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }, 'admin');
    mountAs('admin', api);
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: s.confirm }));
    expect(await screen.findByRole('button', { name: opsStrings.stepUp.start })).toBeVisible();
  });

  it('shows the control planes 403 for a role the page thought was enough', async () => {
    const api = fakeManagedApi({ publish: async () => { throw new ApiError(403, 'forbidden', '', { code: 'forbidden', required_role: 'admin' }, null); } }, 'admin');
    mountAs('admin', api);
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: s.confirm }));
    expect(await screen.findByText(/Requires admin/)).toBeVisible();
  });

  it('with no answer, reads the revisions like any publish and never sends again', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const ours = revision(6, { content_sha256: SHA, published_by: 'user-1', draft_version: 3 });
    const api = fakeManagedApi({ publish: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [ours], next_before: null }) }, 'admin');
    const { props } = mountAs('admin', api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('checkbox', { name: s.label }));
    await user.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await user.click(screen.getByRole('button', { name: s.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(props.onPublished).toHaveBeenCalledWith(expect.objectContaining({ generation: 6 }), true);
    expect(api.publish).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });

  it('starts over each time the dialog opens', async () => {
    const { rerender } = (() => {
      const props = { isOpen: true, review: review(), reviewedSha: SHA, reviewedGeneration: 5, changes: { add: 0, remove: 0, replace: 0 }, refreshing: false, onClose: vi.fn(), onPublished: vi.fn(), onReviewAgain: vi.fn() };
      const view = render(
        <MemoryRouter>
          <ManagedSessionContext.Provider value={fakeSessionValue({ api: fakeManagedApi({}, 'admin'), role: 'admin' })}>
            <PublishDialog {...props} />
          </ManagedSessionContext.Provider>
        </MemoryRouter>,
      );
      return { rerender: (open: boolean) => view.rerender(
        <MemoryRouter>
          <ManagedSessionContext.Provider value={fakeSessionValue({ api: fakeManagedApi({}, 'admin'), role: 'admin' })}>
            <PublishDialog {...props} isOpen={open} />
          </ManagedSessionContext.Provider>
        </MemoryRouter>) };
    })();
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    rerender(false);
    rerender(true);
    expect(screen.getByRole('checkbox', { name: s.label })).not.toBeChecked();
  });
});
```

(Add `act` to the file's `@testing-library/react` import if it is not there already. `revision` is imported from `fakeManagedApi` at the top of the file already.)

Add to the `publishDraft` tests:

```ts
it('sends the mode only when the target has one, and an immediate publish that lost its answer is found by the same read', async () => {
  const api = fakeManagedApi({ publish: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [revision(6, { content_sha256: SHA, published_by: 'user-1' })], next_before: null }) });
  const outcome = await publishDraft({ api, csrfToken: 'c', wait: async () => undefined }, { setId: 's', draftVersion: 3, generation: 5, contentSha256: SHA, subject: 'user-1', mode: 'immediate' });
  expect(api.publish).toHaveBeenCalledWith('c', 's', { draftVersion: 3, generation: 5, mode: 'immediate' });
  expect(outcome).toMatchObject({ kind: 'published', recovered: true });
});
```

- [ ] **Step 2: Run the tests and see them fail**

`pnpm vitest run src/pages/managed/PublishDialog.test.tsx src/managed`. Expected: the checkbox is missing and `mode` is not passed.

- [ ] **Step 3: Implement**

`publishFlow.ts`: import `RolloutMode` and add `/** "Skip canary": publish to every node at once (admin, step-up). */ mode?: RolloutMode;` to `PublishTarget`; in `publishDraft` call

```ts
    const revision = await api.publish(csrfToken, target.setId, {
      draftVersion: target.draftVersion,
      generation: target.generation,
      ...(target.mode ? { mode: target.mode } : {}),
    });
```

`SkipCanaryOption.tsx`:

```tsx
import { useId } from 'react';
import { opsStrings } from '../../i18n/managedOps';
import { useManagedSet } from '../../managed/ManagedContext';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { TypedConfirm } from '../../managed/TypedConfirm';
import styles from '../../managed/Managed.module.css';

const t = opsStrings.skip;

/**
 * The admin-only box of spec D12. Other roles see it disabled, with the reason as its description (spec §7). When it is
 * ticked the dialog shows the warning, the effect, the typed confirmation and, when a recent sign-in is needed, the panel.
 * The dialog owns the check of the typed name; this only draws the field.
 */
export function SkipCanaryOption({ canSkip, skip, onSkip, typed, onTyped, generation, needStepUp }: {
  canSkip: boolean;
  skip: boolean;
  onSkip: (skip: boolean) => void;
  typed: string;
  onTyped: (text: string) => void;
  generation: number;
  needStepUp: boolean;
}) {
  const { set } = useManagedSet();
  const box = useId();
  const reason = useId();
  return (
    <fieldset className={styles.stack}>
      <legend>{t.legend}</legend>
      <div>
        <input id={box} type="checkbox" checked={skip && canSkip} disabled={!canSkip} aria-describedby={canSkip ? undefined : reason} onChange={(event) => onSkip(event.target.checked)} />{' '}
        <label htmlFor={box}>{t.label}</label>
        <p className={styles.muted}>{t.help}</p>
        {!canSkip && (
          <p id={reason} className={styles.disabledReason}>
            {t.notAdmin}
          </p>
        )}
      </div>
      {skip && canSkip && (
        <>
          <p role="note" className={styles.notice}>
            {t.warning}
          </p>
          <p>{t.effect(generation)}</p>
          <TypedConfirm name={set.name} value={typed} onChange={onTyped} />
          {needStepUp && <StepUpPanel />}
        </>
      )}
    </fieldset>
  );
}
```

`PublishDialog.tsx`: imports `opsStrings`, `SkipCanaryOption`, `typedMatches`, `stepUpFresh`, `StepUpPanel`; inside the component add

```tsx
  const [skip, setSkip] = useState(false);
  const [typed, setTyped] = useState('');
  const [needStepUp, setNeedStepUp] = useState(false);
```

reset them where the dialog resets: in the `if (isOpen) setPhase({ name: 'confirm' });` block also `setSkip(false); setTyped(''); setNeedStepUp(false);`. Add handler

```tsx
  const chooseSkip = (next: boolean) => {
    setSkip(next);
    setTyped('');
    setNeedStepUp(next && !stepUpFresh(session.stepUpUntil, Date.now()));
  };
```

The dialog already guards `send` with its `sending` ref (U3m-b); the skip send goes through the same function, so no second guard is added. In `send`, add the mode to the target: `{ setId: set.id, ..., subject: session.subject, ...(skip ? { mode: 'immediate' as const } : {}) }`, and after `publishDraft` returns, when `outcome.kind === 'refused' && outcome.problem.code === 'step_up_required'` call `setNeedStepUp(true)` before `setPhase({ name: 'done', outcome })`. Render, after the `effect` paragraph inside `{review && (...)}`, the option for everyone who can publish (the dialog is only opened by a publisher):

```tsx
            <SkipCanaryOption canSkip={session.canAtLeast('admin')} skip={skip} onSkip={chooseSkip} typed={typed} onTyped={setTyped} generation={generation} needStepUp={needStepUp} />
```

Render the existing `effect` sentence only when the box is not ticked, `{!skip && <p>{effect}</p>}` (the sentence for the skip case is inside the option), and replace the confirm button block with

```tsx
            {!outcome && !changed && (
              <Button
                variant={skip ? 'danger' : 'primary'}
                isDisabled={!fresh || busy || review.draft.content_sha256 === null || (skip && (!typedMatches(set.name, typed) || needStepUp))}
                aria-describedby={skip ? 'typed-reason' : undefined}
                onPress={() => void send()}
              >
                {skip ? opsStrings.skip.confirm : t.publish}
              </Button>
            )}
```

In `Outcome`, for `outcome.kind === 'refused'` and `outcome.problem.code === 'step_up_required'` also render `<StepUpPanel />` under the problem card (the dialog keeps the box ticked, so the person signs in again and starts over).

- [ ] **Step 4: Run the tests and see them pass**

`pnpm vitest run src`, `pnpm typecheck`, `pnpm lint`. Expected: all pass, the existing U3m-b publish tests unchanged (the box is unchecked by default and the button name is still "Publish").

- [ ] **Step 5: Commit**

`git add apps/web-console && git commit -m "feat(web-console): skip the canary on publish, for an administrator, behind a typed confirmation and a step-up"`

---

### Task 13: Browser test support: the fake stack learns the four operations, and the fake identity provider learns `auth_time`

Spec: §18 (browser tests against a scripted fake), §9, D5.

**Files:**
- Modify: `apps/web-console/scripts/managed-fake-stack.py`
- Modify: `apps/web-console/scripts/test_managed_fake_stack.py`
- Modify: `python/managed-console/tests/fake_idp.py`
- Modify: `apps/web-console/tests/e2e-managed-fake/helpers.ts`

**Interfaces:**
- Consumes: Task 2 (the console server runs the step-up; the fake stack runs the real console server, so it needs no step-up code of its own), the existing `apply_write`, `create_set`, `advance`.
- Produces: in the fake control plane, `POST /rollback`, `POST /rollouts/{id}/halt`, `POST /rollouts/{id}/promote`, `PUT /policy` with the roles, `If-Match` rules and refusals of the real routes; `create_revision` (the tail of a publish, shared with rollback); the scenarios `open_rollout`, `nack`, `other_halts`, `other_promotes`, `other_policy`; in stack control `GET /rollout?set=NAME`, `GET /idp/queries`, and the `auth_time_offset` key of `POST /idp`; in `FakeIdp`, `auth_time_offset` and `queries`; in `helpers.ts`, `stack.rollout`, `stack.idpQueries` and the wider `calls` type; a second console server on port 8098 with a 60-second step-up window, for the one stale step-up scenario.

The fake stays a simplification, and says so: it checks the same things in the order of the control plane's routes (role, `If-Match`, body, version, state), but its validator is the `bad-` rule and it has no distributor. What it proves is the console's behaviour; what the control plane really answers is proved in Task 5 and Task 15.

- [ ] **Step 1: Write the failing tests**

Append to `apps/web-console/scripts/test_managed_fake_stack.py`:

```python
ROLLOUTS = f"/deployment-sets/{PAYMENTS}/rollouts"
POLICY = f"/deployment-sets/{PAYMENTS}/policy"
ROLLBACK = f"/deployment-sets/{PAYMENTS}/rollback"


def open_one(cp) -> dict:
    """The default data plus the `editing` data and an open canary rollout of generation 6; returns the rollout detail."""
    stack.STATE.update(stack.editing_state())
    stack.open_rollout(stack.STATE, PAYMENTS)
    return stack.STATE["rollout_detail"][stack.STATE["rollouts"][PAYMENTS][0]["id"]]


def test_halting_needs_a_publisher_the_version_and_an_open_rollout(cp):
    detail = open_one(cp)
    path = f"{ROLLOUTS}/{detail['id']}/halt"
    assert cp("POST", path, "ed", {}, {"If-Match": '"1"'})[1]["code"] == "forbidden"
    assert cp("POST", path, "pub", {})[1]["code"] == "precondition_required"
    assert cp("POST", path, "pub", {}, {"If-Match": "1"})[1]["code"] == "if_match_invalid"
    status, body, headers = cp("POST", path, "pub", {}, {"If-Match": '"7"'})
    assert (status, body["code"], headers["ETag"]) == (412, "version_conflict", '"1"')
    status, body, headers = cp("POST", path, "pub", {}, {"If-Match": '"1"'})
    assert status == 200 and body["state"] == "halted" and body["version"] == 2 and headers["ETag"] == '"2"'
    assert body["halted_by"] == "pub" and body["halt_reason"] == [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]
    again = cp("POST", path, "pub", {}, {"If-Match": '"2"'})
    assert again[0] == 409 and again[1]["code"] == "rollout_not_open" and again[1]["state"] == "halted"
    assert stack.STATE["audit"][0]["action"] == "rollout.halt" and stack.STATE["audit"][0]["details"]["previous_state"] == "canary"
    assert cp("POST", f"{ROLLOUTS}/{'0' * 8}-0000-4000-8000-{'0' * 12}/halt", "pub", {}, {"If-Match": '"1"'})[1]["code"] == "rollout_not_found"


def test_force_promote_needs_an_admin_and_works_on_a_halted_rollout(cp):
    detail = open_one(cp)
    stack.nack(stack.STATE, PAYMENTS)
    path = f"{ROLLOUTS}/{detail['id']}/promote"
    assert cp("POST", path, "pub", {}, {"If-Match": '"2"'})[1]["code"] == "forbidden"
    status, body, _ = cp("POST", path, "adm", {}, {"If-Match": '"2"'})
    assert status == 200 and body["state"] == "promoted" and body["promoted_by"] == "adm"
    audit = stack.STATE["audit"][0]
    assert audit["action"] == "rollout.promote" and audit["details"]["forced"] is True and audit["details"]["previous_state"] == "halted"
    assert cp("POST", path, "adm", {}, {"If-Match": '"3"'})[1]["code"] == "rollout_not_open"


def test_rollback_makes_the_next_generation_from_an_old_revision(cp):
    stack.STATE.update(stack.editing_state())
    assert cp("POST", ROLLBACK, "pub", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})[1]["code"] == "forbidden"
    assert cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None})[1]["code"] == "precondition_required"
    bad_pair = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": True, "draft_version": None}, {"If-Match": '"5"'})
    assert bad_pair[0] == 422 and bad_pair[1]["errors"][0]["pointer"] == "/draft_version"
    assert cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"4"'})[1]["code"] == "generation_conflict"
    assert cp("POST", ROLLBACK, "adm", {"generation": 9, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})[1]["code"] == "revision_not_found"
    assert cp("POST", ROLLBACK, "adm", {"generation": 5, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})[1]["code"] == "no_changes"
    assert cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": True, "draft_version": 1}, {"If-Match": '"5"'})[1]["code"] == "version_conflict"
    status, body, headers = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": True, "draft_version": 3}, {"If-Match": '"5"'})
    assert status == 201 and body["generation"] == 6 and body["kind"] == "rollback" and body["rollback_of"] == 4
    assert body["rollout"]["mode"] == "immediate" and body["rollout"]["state"] == "promoted" and body["draft_differs"] is False
    assert headers["ETag"] == '"6"' and stack.STATE["drafts"][PAYMENTS]["version"] == 4
    assert stack.STATE["audit"][0]["action"] == "revision.rollback" and stack.STATE["audit"][0]["details"]["rollback_of"] == 4


def test_rollback_without_resetting_the_draft_says_whether_the_draft_differs(cp):
    stack.STATE.update(stack.editing_state())
    status, body, _ = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})
    assert status == 201 and body["draft_differs"] is True and stack.STATE["drafts"][PAYMENTS]["version"] == 3


def test_a_revision_the_validator_refuses_cannot_be_rolled_back_to(cp):
    stack.STATE.update(stack.editing_state())
    stack.STATE["revisions"][PAYMENTS][1]["document"]["spec"]["routes"][0]["id"] = "bad-route"
    status, body, _ = cp("POST", ROLLBACK, "adm", {"generation": 4, "reset_draft": False, "draft_version": None}, {"If-Match": '"5"'})
    assert status == 422 and body["code"] == "revision_invalid" and body["errors"][0]["pointer"] == "/spec/routes/0"


def test_the_policy_is_an_admins_and_both_fields_are_required(cp):
    good = {"canary_soak_seconds": 90, "max_stale_seconds": None}
    assert cp("PUT", POLICY, "pub", good, {"If-Match": '"2"'})[1]["code"] == "forbidden"
    assert cp("PUT", POLICY, "adm", good)[1]["code"] == "precondition_required"
    for bad in ({"canary_soak_seconds": 90}, {**good, "extra": 1}, {"canary_soak_seconds": 86401, "max_stale_seconds": None},
                {"canary_soak_seconds": 90, "max_stale_seconds": 1799}, {"canary_soak_seconds": "90", "max_stale_seconds": None}):
        assert cp("PUT", POLICY, "adm", bad, {"If-Match": '"2"'})[0] == 422
    assert cp("PUT", POLICY, "adm", good, {"If-Match": '"1"'})[1]["code"] == "version_conflict"
    status, body, headers = cp("PUT", POLICY, "adm", good, {"If-Match": '"2"'})
    assert status == 200 and body["version"] == 3 and body["canary_soak_seconds"] == 90 and body["updated_by"] == "adm" and headers["ETag"] == '"3"'
    assert stack.STATE["audit"][0]["action"] == "deployment_set.policy_update"


def test_the_scenarios_of_other_people_move_the_versions_on(cp):
    detail = open_one(cp)
    stack.other_halts(stack.STATE, PAYMENTS)
    assert detail["state"] == "halted" and detail["version"] == 2 and detail["halted_by"] == "pat-publisher"
    stack.other_promotes(stack.STATE, PAYMENTS)
    assert detail["state"] == "promoted" and detail["version"] == 3 and detail["promoted_by"] == "ada-admin"
    stack.other_policy(stack.STATE, PAYMENTS)
    assert stack.STATE["policy"][PAYMENTS]["version"] == 3 and stack.STATE["policy"][PAYMENTS]["updated_by"] == "ada-admin"


def test_the_control_server_names_the_newest_rollout_and_the_identity_provider_queries(cp):
    server = stack.Server(("127.0.0.1", 0), stack.Control)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    port = server.server_address[1]

    def control(method: str, path: str, body: object = None, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={"content-type": "application/json", **(headers or {})})
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data

    stack.IDP = type("Idp", (), {"login_as": None, "deny": None, "available": True, "fail_refresh": False, "delay": 0.0, "auth_time_offset": 0, "queries": [{"prompt": "login", "max_age": "0"}]})()
    try:
        detail = open_one(cp)
        status, data = control("GET", "/rollout?set=payments")
        assert status == 200 and json.loads(data) == {"id": detail["id"], "version": 1, "state": "canary"}
        assert control("GET", "/rollout?set=missing")[0] == 400
        assert control("GET", "/rollout?set=payments", headers={"Origin": "http://evil.example"})[0] == 403
        assert json.loads(control("GET", "/idp/queries")[1]) == [{"prompt": "login", "max_age": "0"}]
        assert control("POST", "/idp", {"auth_time_offset": -300})[0] == 204 and stack.IDP.auth_time_offset == -300
        assert control("POST", "/idp", {"auth_time_offset": "x"})[0] == 400
        for name in ("open_rollout", "nack", "other_halts", "other_promotes", "other_policy"):
            stack.STATE.update(stack.editing_state())
            if name != "open_rollout":
                stack.open_rollout(stack.STATE, PAYMENTS)
            assert control("POST", "/scenario", {"name": name})[0] == 204, name
    finally:
        server.shutdown()
        server.server_close()
        stack.IDP = None
```

(`stack.STATE.update(stack.editing_state())` replaces only the keys `editing_state` returns, so the users and the policy of the default data stay.)

- [ ] **Step 2: Run the tests and see them fail**

`pytest apps/web-console/scripts/test_managed_fake_stack.py -q` from the repository root. Expected: failures on `stack.open_rollout` (an `AttributeError`) and, for the writes, `404 not_found`.

- [ ] **Step 3: Implement**

In `python/managed-console/tests/fake_idp.py`, in `__init__` after `self.drip = 0.0 ...`:

```python
        self.auth_time_offset = 0  # seconds added to the `auth_time` of a browser sign-in: negative makes a step-up look old
        self.queries: list[dict[str, str]] = []  # the `prompt` and `max_age` of each browser `GET /authorize`, oldest first
```

in `_grant` change the `auth_time` entry to `"auth_time": auth_time if auth_time is not None else int(time.time()) + self.auth_time_offset,` and in `browser_authorize`, right after the `_request_ok` refusal line, add:

```python
        self.queries.append({name: query[name] for name in ("prompt", "max_age") if name in query})
```

In `apps/web-console/scripts/managed-fake-stack.py`:

1. Docstring: add the lines

```
    GET  /rollout?set=NAME                the id, version and state of the newest rollout of a set
    GET  /idp/queries                     the prompt and max_age of each sign-in request the identity provider received
    POST /idp     {"auth_time_offset": -300}   shifts the auth_time of the next browser sign-ins (a step-up that looks old)
    POST /scenario {"name": "open_rollout" | "nack" | "other_halts" | "other_promotes" | "other_policy", "set": "payments"}
```

and in the paragraph about the fake control plane: "It accepts the nine writes of the console (create a set, save the draft, validate, publish, roll back, halt, force promote, edit the policy)".

2. Replace the tail of `apply_write` and add the new functions. In `apply_write`, replace the lines from `needed = {("PUT", "draft"): "editor", ...` through the 404 for an unknown `needed` with:

```python
    if rest[0] in ("rollback", "policy") or (rest[0] == "rollouts" and len(rest) == 3):
        return operation(state, target, role, subject, method, rest, body, if_match)
    needed = {("PUT", "draft"): "editor", ("POST", "draft/validate"): "editor", ("POST", "publish"): "publisher"}.get((method, "/".join(rest)))
    if needed is None:
        return refusal(404, "not_found")
    if not at_least(role, needed):
        return refusal(403, "forbidden", required_role=needed)
```

and replace everything after the `no_changes` check (from `newest = generation + 1` to the final `return 201, ...`) with:

```python
    return create_revision(state, target, role, subject, document=draft["document"], sha=sha, draft_version=draft["version"], mode=mode)
```

Add, above `advance`:

```python
def audit_row(state: dict, subject: str, role: str | None, action: str, set_id: str, details: dict, stamp: str | None = None) -> None:
    state["audit"].insert(0, {
        "id": max([r["id"] for r in state["audit"]] or [0]) + 1, "ts": stamp or now(), "actor": subject, "role": role, "action": action,
        "set_id": set_id, "result": "ok", "request_id": REQUEST_ID, "details": details,
    })


def create_revision(state: dict, target: dict, role: str | None, subject: str, *, document: dict, sha: str, draft_version: int, mode: str,
                    kind: str = "publish", rollback_of: int | None = None) -> tuple[int, dict, dict]:
    """What a publish and a rollback do once every check has passed: the next generation, its rollout and the nodes' desired state."""
    sid, generation = target["id"], target["generation"]
    revisions, policy = state["revisions"][sid], state["policy"][sid]
    newest = generation + 1
    revision = {
        "set_id": sid, "generation": newest, "content_sha256": sha, "draft_version": draft_version, "published_by": subject, "published_at": now(),
        "kind": kind, "rollback_of": rollback_of, "max_stale_seconds": policy["max_stale_seconds"],
    }
    revisions.insert(0, {**revision, "document": copy.deepcopy(document)})
    target["generation"] = newest
    items = state["nodes"][sid]["items"]
    # A canary request takes the set's canary nodes and the cohort of the open rollout it supersedes; no cohort means
    # the rollout is promoted at once, as an immediate one (plan.create).
    inherited = {c["node_id"] for older in state["rollouts"][sid] if older["state"] in OPEN_ROLLOUT for c in state["rollout_detail"][older["id"]]["cohort"]}
    cohort = [] if mode == "immediate" else sorted(n["node_id"] for n in items if n["canary"] or n["node_id"] in inherited)
    promoted_generations = [r["target_generation"] for r in state["rollouts"][sid] if r["state"] == "promoted"]
    baseline = max(promoted_generations) if promoted_generations else None
    baseline_revision = next((r for r in revisions if r["generation"] == baseline), None)
    rollout_id, stamp = str(uuid.uuid4()), now()
    row = {
        "id": rollout_id, "state": "canary" if cohort else "promoted", "mode": "canary" if cohort else "immediate", "target_generation": newest,
        "baseline_generation": baseline, "cohort_size": len(cohort), "created_by": subject, "created_at": stamp,
        "promoted_at": None if cohort else stamp, "ended_at": None if cohort else stamp,
    }
    for older in state["rollouts"][sid]:
        if older["state"] in OPEN_ROLLOUT:
            older.update(state="superseded", ended_at=stamp)
            state["rollout_detail"][older["id"]].update(state="superseded", ended_at=stamp, version=state["rollout_detail"][older["id"]]["version"] + 1)
    state["rollouts"][sid].insert(0, row)
    reference = {"epoch": 1, "generation": newest, "content_sha256": sha}
    state["rollout_detail"][rollout_id] = {
        "id": rollout_id, "set_id": sid, "state": row["state"], "mode": row["mode"], "version": 1,
        "target": {"generation": newest, "content_sha256": sha, "kind": kind, "rollback_of": rollback_of},
        "baseline": {"generation": baseline, "content_sha256": baseline_revision["content_sha256"]} if baseline_revision else None,
        "soak_seconds": policy["canary_soak_seconds"], "gate_since": None, "promote_after": None, "created_by": subject, "created_at": stamp,
        "promoted_by": None if cohort else subject, "promoted_at": row["promoted_at"], "halted_by": None, "halt_reason": [], "ended_at": row["ended_at"],
        "cohort": [cohort_row(n, reference) for n in items if n["node_id"] in cohort],
        "counts": {"on_target": 0, "on_baseline": len(items), "other": 0, "none": 0},
    }
    state["nodes"][sid]["desired"] = {"set_id": sid, **reference}
    for item in items:
        item["cohort"] = item["node_id"] in cohort
        if item["cohort"] or not cohort:
            item["desired"], item["converged"] = dict(reference), False
    state["nodes"][sid]["summary"] = summary_of(items)
    details = {"generation": newest, "rollout_id": rollout_id, "rollout_mode": row["mode"], "draft_version": draft_version, "content_sha256": sha}
    audit_row(state, subject, role, f"revision.{kind}", sid, {**details, **({"rollback_of": rollback_of} if kind == "rollback" else {})}, stamp)
    summary = {"id": rollout_id, "mode": row["mode"], "state": row["state"], "cohort_size": len(cohort), "soak_seconds": policy["canary_soak_seconds"]}
    return 201, {**revision, "rollout": summary}, {"ETag": f'"{newest}"', "Location": f"/api/v1/deployment-sets/{sid}/revisions/{newest}"}


def whole(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def operation(state: dict, target: dict, role: str | None, subject: str, method: str, rest: list[str], body: object, if_match: str | None) -> tuple[int, dict, dict]:
    """Rollback, halt, force promote and the policy write, in the order of the control plane's routes: role, If-Match, body, version, state."""
    verb = rest[-1]
    needed = {("POST", "rollback"): "admin", ("PUT", "policy"): "admin", ("POST", "halt"): "publisher", ("POST", "promote"): "admin"}.get((method, verb))
    if needed is None or (verb in ("halt", "promote")) != (rest[0] == "rollouts") or (rest[0] != "rollouts" and len(rest) != 1):
        return refusal(404, "not_found")
    if not at_least(role, needed):
        return refusal(403, "forbidden", required_role=needed)
    if if_match is None:
        return refusal(428, "precondition_required")
    found = ETAG.fullmatch(if_match.strip())
    if not found:
        return refusal(400, "if_match_invalid")
    expected = int(found.group(1))
    if verb == "policy":
        return put_policy(state, target, role, subject, body, expected)
    if verb == "rollback":
        return rollback(state, target, role, subject, body, expected)
    if body not in ({}, None):
        return refusal(422, "request_invalid")
    return rollout_action(state, target, role, subject, rest[1], verb, expected)


def rollout_action(state: dict, target: dict, role: str | None, subject: str, rollout_id: str, verb: str, expected: int) -> tuple[int, dict, dict]:
    sid = target["id"]
    detail = state["rollout_detail"].get(rollout_id)
    if detail is None or detail["set_id"] != sid:
        return refusal(404, "rollout_not_found")
    if expected != detail["version"]:
        return refusal(412, "version_conflict", {"ETag": f'"{detail["version"]}"'})
    if detail["state"] not in (("canary", "blocked") if verb == "halt" else OPEN_ROLLOUT):
        return refusal(409, "rollout_not_open", state=detail["state"])
    previous, stamp = detail["state"], now()
    row = next(r for r in state["rollouts"][sid] if r["id"] == rollout_id)
    details = {"rollout_id": rollout_id, "previous_state": previous, "generation": detail["target"]["generation"]}
    if verb == "halt":
        detail.update(state="halted", halted_by=subject, halt_reason=[{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}])
        row["state"] = "halted"
    else:
        detail.update(state="promoted", promoted_by=subject, promoted_at=stamp, ended_at=stamp)
        row.update(state="promoted", promoted_at=stamp, ended_at=stamp)
        reference = {"epoch": 1, "generation": detail["target"]["generation"], "content_sha256": detail["target"]["content_sha256"]}
        for node in state["nodes"][sid]["items"]:
            node["desired"], node["converged"] = dict(reference), False
        state["nodes"][sid]["desired"] = {"set_id": sid, **reference}
        details["forced"] = True
    detail["version"] += 1
    audit_row(state, subject, role, f"rollout.{verb}", sid, details, stamp)
    return 200, copy.deepcopy(detail), {"ETag": f'"{detail["version"]}"'}


def rollback(state: dict, target: dict, role: str | None, subject: str, body: object, expected: int) -> tuple[int, dict, dict]:
    sid = target["id"]
    if not isinstance(body, dict) or set(body) - {"generation", "reset_draft", "draft_version"} or not {"generation", "reset_draft"} <= set(body):
        return refusal(422, "request_invalid")
    generation, reset, draft_version = body["generation"], body["reset_draft"], body.get("draft_version")
    if not whole(generation, 1, 2**63 - 1) or not isinstance(reset, bool) or not (draft_version is None or whole(draft_version, 0, 2**63 - 1)):
        return refusal(422, "request_invalid")
    if reset != (draft_version is not None):
        return refusal(422, "request_invalid", errors=[{"code": "value_error", "pointer": "/draft_version", "message": "draft_version is required with reset_draft, and only then"}])
    if expected != target["generation"]:
        return refusal(412, "generation_conflict", {"ETag": f'"{target["generation"]}"'})
    old = next((r for r in state["revisions"][sid] if r["generation"] == generation), None)
    if old is None:
        return refusal(404, "revision_not_found")
    errors = check(old["document"])
    if errors:
        return refusal(422, "revision_invalid", errors=errors)
    newest, policy, draft = state["revisions"][sid][0], state["policy"][sid], state["drafts"][sid]
    if newest["content_sha256"] == old["content_sha256"] and newest["max_stale_seconds"] == policy["max_stale_seconds"]:
        return refusal(409, "no_changes")
    if reset and draft_version != draft["version"]:
        return refusal(412, "version_conflict", {"ETag": f'"{draft["version"]}"'})
    status, created, headers = create_revision(
        state, target, role, subject, document=old["document"], sha=old["content_sha256"], draft_version=draft["version"], mode="immediate", kind="rollback", rollback_of=generation,
    )
    if reset:
        draft.update(version=draft["version"] + 1, document=copy.deepcopy(old["document"]), updated_by=subject, updated_at=now())
        target["draft_version"] = draft["version"]
    differs = not reset and draft["document"] is not None and sha_of(draft["document"]) != old["content_sha256"]
    return status, {**created, "draft_differs": differs}, headers


def put_policy(state: dict, target: dict, role: str | None, subject: str, body: object, expected: int) -> tuple[int, dict, dict]:
    sid, policy = target["id"], state["policy"][target["id"]]
    if not isinstance(body, dict) or set(body) != {"canary_soak_seconds", "max_stale_seconds"}:
        return refusal(422, "request_invalid")
    soak, limit = body["canary_soak_seconds"], body["max_stale_seconds"]
    errors = [{"code": "out_of_range", "pointer": f"/{name}", "message": "out of range"} for name, ok in (
        ("canary_soak_seconds", whole(soak, 0, 86_400)), ("max_stale_seconds", limit is None or whole(limit, 1_800, 31_536_000))) if not ok]
    if errors:
        return refusal(422, "request_invalid", errors=errors)
    if expected != policy["version"]:
        return refusal(412, "version_conflict", {"ETag": f'"{policy["version"]}"'})
    stamp = now()
    policy.update(canary_soak_seconds=soak, max_stale_seconds=limit, version=policy["version"] + 1, updated_by=subject, updated_at=stamp)
    audit_row(state, subject, role, "deployment_set.policy_update", sid, {"canary_soak_seconds": soak, "max_stale_seconds": limit}, stamp)
    return 200, dict(policy), {"ETag": f'"{policy["version"]}"'}
```

3. Scenarios, below `other_publishes`:

```python
def open_rollout(state: dict, set_id: str) -> None:
    """A publish by `pat-publisher` that is still in its canary: generation + 1 with one cohort node, rollout version 1."""
    target = next(s for s in state["sets"] if s["id"] == set_id)
    document = with_host(EXAMPLE, f"open-{target['generation'] + 1}.example")
    create_revision(state, target, "publisher", "pat-publisher", document=document, sha=sha_of(document), draft_version=state["drafts"][set_id]["version"], mode="canary")


def newest_open(state: dict, set_id: str) -> tuple[dict, dict]:
    row = next(r for r in state["rollouts"][set_id] if r["state"] in OPEN_ROLLOUT)
    return row, state["rollout_detail"][row["id"]]


def nack(state: dict, set_id: str) -> None:
    """The canary node refuses the new revision and the distributor halts the rollout (rollout version + 1)."""
    row, detail = newest_open(state, set_id)
    node_id = detail["cohort"][0]["node_id"]
    items = state["nodes"][set_id]["items"]
    for item in items:
        if item["node_id"] == node_id:
            item["converged"] = False
            item["last_result"] = {"status": "nack", "epoch": 1, "generation": detail["target"]["generation"], "at": now(),
                                   "errors": [{"code": "ROUTE_BACKEND_MISSING", "pointer": "/spec/routes/0/backend"}]}
    state["nodes"][set_id]["summary"] = summary_of(items)
    row["state"] = "halted"
    detail.update(state="halted", halted_by="system:distributor", version=detail["version"] + 1,
                  halt_reason=[{"node_id": node_id, "code": "ROUTE_BACKEND_MISSING", "pointer": "/spec/routes/0/backend"}])


def other_halts(state: dict, set_id: str) -> None:
    """Somebody else halts the open rollout: its version moves on."""
    row, detail = newest_open(state, set_id)
    row["state"] = "halted"
    detail.update(state="halted", halted_by="pat-publisher", version=detail["version"] + 1, halt_reason=[{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}])


def other_promotes(state: dict, set_id: str) -> None:
    """An administrator promotes the open rollout by force."""
    row, detail = newest_open(state, set_id)
    stamp = now()
    row.update(state="promoted", promoted_at=stamp, ended_at=stamp)
    detail.update(state="promoted", promoted_by="ada-admin", promoted_at=stamp, ended_at=stamp, version=detail["version"] + 1)


def other_policy(state: dict, set_id: str) -> None:
    """Somebody else saves the policy: its version moves on and the soak changes."""
    policy = state["policy"][set_id]
    policy.update(canary_soak_seconds=policy["canary_soak_seconds"] + 60, version=policy["version"] + 1, updated_by="ada-admin", updated_at=now())
```

4. In `ControlPlane.write`, extend the call record so the browser tests can read what was sent:

```python
            STATE["calls"].append({
                "method": method, "path": path, "subject": subject, "if_match": self.headers.get("if-match"),
                "draft_version": sent.get("draft_version") if isinstance(sent, dict) else None,
                "generation": sent.get("generation") if isinstance(sent, dict) else None,
                "reset_draft": sent.get("reset_draft") if isinstance(sent, dict) else None,
                "mode": (sent.get("rollout") or {}).get("mode") if isinstance(sent, dict) and isinstance(sent.get("rollout"), dict) else None,
                "sha": sha_of(sent["document"]) if isinstance(sent, dict) and isinstance(sent.get("document"), dict) else None,
                "status": answer[0] if answer else None,
            })
```

In `ControlPlane.do_PUT`/`do_POST` nothing changes (`write` already takes the method). `faults_valid` needs no change: the fault key is `"POST halt"`, `"POST promote"`, `"POST rollback"`, `"PUT policy"` (the last path segment).

5. `IDP_KEYS = {"login_as", "deny", "available", "fail_refresh", "delay", "auth_time_offset"}`; in the `/idp` branch of `Control.do_POST`, before the `setattr` loop: `if "auth_time_offset" in body and (not isinstance(body["auth_time_offset"], int) or isinstance(body["auth_time_offset"], bool)): return self.reply(400)`; in `reset_idp` add `IDP.auth_time_offset = 0` and `IDP.queries.clear()`; the `/scenario` branch gets the five names:

```python
                elif name == "open_rollout":
                    open_rollout(STATE, target["id"])
                elif name == "nack":
                    nack(STATE, target["id"])
                elif name == "other_halts":
                    other_halts(STATE, target["id"])
                elif name == "other_promotes":
                    other_promotes(STATE, target["id"])
                elif name == "other_policy":
                    other_policy(STATE, target["id"])
```

A scenario that needs an open rollout and finds none must not crash the stack: wrap the whole `if name == ...` chain so that `StopIteration` (from `next(...)` in `newest_open`) answers 409 and changes nothing.

6. `Control.do_GET`:

```python
    def do_GET(self) -> None:  # noqa: N802
        if self.headers.get("origin") is not None:
            return self.reply(403)
        parts = urlsplit(self.path)
        if parts.path == "/calls":
            with LOCK:
                found: object = STATE["calls"]
                raw = json.dumps(found).encode()
        elif parts.path == "/idp/queries" and IDP is not None:
            raw = json.dumps(IDP.queries).encode()
        elif parts.path == "/rollout":
            name = parse_qs(parts.query).get("set", [""])[0]
            with LOCK:
                target = next((s for s in STATE["sets"] if s["name"] == name), None)
                rows = STATE["rollouts"].get(target["id"], []) if target else []
                if target is None or not rows:
                    return self.reply(400)
                detail = STATE["rollout_detail"][rows[0]["id"]]
                raw = json.dumps({"id": detail["id"], "version": detail["version"], "state": detail["state"]}).encode()
        else:
            return self.reply(404)
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
```

7. In `main()`, start a second console server for the one scenario that needs a stale step-up, next to the ordinary one. The ordinary console keeps the default window (600 s), so no other test is ever asked for a step-up by the clock. The second one listens on port 8098 with the shortest window the configuration allows (60 s). Add `STALE_PORT = 8098` next to the other ports and replace the single configuration and `Popen` of `main()` with:

```python
    def start_console(port: int, extra: dict) -> subprocess.Popen:
        config = work / f"console-{port}.json"
        config.write_text(json.dumps({
            "listen": {"address": f"127.0.0.1:{port}"},
            "public_origin": f"http://127.0.0.1:{port}",
            "control_plane": {"url": f"http://127.0.0.1:{CP_PORT}"},
            "oidc": {"issuer": IDP.issuer, "client_id": "zaaf-console", "ca_file": str(IDP.ca_file)},
            "static_dir": str(WEB / "dist"),
            **extra,
        }))
        # The console server logs one JSON line per request to stderr: silent unless ZAAF_E2E_STACK_LOG=1.
        quiet = None if os.environ.get("ZAAF_E2E_STACK_LOG") == "1" else subprocess.DEVNULL
        return subprocess.Popen([sys.executable, "-c", LAUNCH, "serve", "--config", str(config)], stdout=quiet, stderr=quiet)

    consoles = [start_console(CONSOLE_PORT, {}), start_console(STALE_PORT, {"step_up": {"window_seconds": 60}})]
```

and make the loop and the shutdown use the list: the wait loop runs `while not stop.is_set() and all(c.poll() is None for c in consoles)`; a console ending on its own is a failure (`status = next(c.returncode or 1 for c in consoles if c.returncode is not None)`); the `finally` terminates and waits for each, killing after 8 s. Both consoles share the identity provider, the control plane and the session cookie name; the browser sends the cookie of one to the other (cookies ignore the port), which is harmless: a session id the other console does not know is "no session". The one test that uses port 8098 starts from a fresh browser context.

`helpers.ts`: add to `stack`:

```ts
  /** The id, version and state of the newest rollout of a set (stack control `GET /rollout`). */
  rollout: async (set = 'payments'): Promise<{ id: string; version: number; state: string }> => {
    const response = await fetch(`${CONTROL}/rollout?set=${set}`);
    if (!response.ok) throw new Error(`stack control /rollout answered ${response.status}`);
    return (await response.json()) as never;
  },
  /** The `prompt` and `max_age` of each sign-in request the identity provider received, oldest first. */
  idpQueries: async (): Promise<{ prompt?: string; max_age?: string }[]> => {
    const response = await fetch(`${CONTROL}/idp/queries`);
    if (!response.ok) throw new Error(`stack control /idp/queries answered ${response.status}`);
    return (await response.json()) as never;
  },
```

change the `scenario` parameter type to `'editing' | 'advance' | 'other_saves' | 'other_publishes' | 'open_rollout' | 'nack' | 'other_halts' | 'other_promotes' | 'other_policy'`, add `auth_time_offset?: number` to the `idp` settings type, and widen the `calls` element type with `generation: number | null; reset_draft: boolean | null; mode: string | null;`.

- [ ] **Step 4: Run the tests and see them pass**

`pytest apps/web-console/scripts/test_managed_fake_stack.py -q` and `ruff check apps/web-console/scripts python/managed-console/tests` (the repository's Python lint). Expected: all pass; the existing fake-stack tests keep passing (the publish tail moved into `create_revision` without a change of behaviour; the audit row of a publish is now written by `audit_row`, with the same fields). If an existing test compares whole `calls` entries, add the three new keys to its expectation.

- [ ] **Step 5: Commit**

`git add apps/web-console/scripts apps/web-console/tests/e2e-managed-fake/helpers.ts python/managed-console/tests/fake_idp.py && git commit -m "test(web-console): the fake stack answers rollback, halt, promote and policy writes, and the fake identity provider can age a step-up"`

---

### Task 14: Browser tests against the fake stack: the operations at four widths

Spec: §18 (browser tests, four widths, axe), §15, §9, D5, D12, D13.

**Files:**
- Create: `apps/web-console/tests/e2e-managed-fake/operations.spec.ts`

**Interfaces:**
- Consumes: Task 13 (the scenarios, `stack.rollout`, `stack.idpQueries`, the wider `calls`), Tasks 6 to 12 (the UI), the existing `helpers.ts` (`signIn`, `checkPage`, `checkAccessible`, `stack`, `test`).
- Produces: the browser scenarios of §24, run at 1440, 1024, 768 and 390.

The ordinary fake console (port 8094) uses the default step-up window of 600 s, so a signed-in session never needs a step-up during a test. The one test that needs a stale step-up uses the second console of the fake stack (port 8098, window 60 s), waits 61 s once and runs only in the 1440 project.

- [ ] **Step 1: Write the tests**

Create `apps/web-console/tests/e2e-managed-fake/operations.spec.ts`:

```ts
import { expect, type Page } from '@playwright/test';
import { checkAccessible, checkPage, signIn, stack, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED_FAKE !== '1', 'needs the fake stack (set ZAAF_E2E_MANAGED_FAKE=1)');

const rolloutUrl = (id: string) => `/sets/payments/configuration/rollouts/${id}`;
const REVISIONS = '/sets/payments/configuration/revisions';
const POLICY = '/sets/payments/configuration/policy';
const REVIEW = '/sets/payments/configuration/review';
const lastWrite = async (suffix: string) => [...(await stack.calls())].reverse().find((call) => call.path.endsWith(suffix));
const writes = async (suffix: string) => (await stack.calls()).filter((call) => call.path.endsWith(suffix));

/** An open canary rollout of generation 6 (version 1), and the page of it opened as `user`. */
async function openRolloutAs(page: Page, user: string, scenarios: Parameters<typeof stack.scenario>[0][] = []) {
  await stack.scenario('editing');
  await stack.scenario('open_rollout');
  for (const name of scenarios) await stack.scenario(name);
  const { id } = await stack.rollout();
  await signIn(page, user, rolloutUrl(id));
  await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeVisible();
  return id;
}

test.describe('halt and force promote', () => {
  test('a publisher halts an open rollout; the page shows the state it reads afterwards', async ({ page }, testInfo) => {
    await openRolloutAs(page, 'pub');
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Halt the rollout of generation 6?' });
    await expect(dialog.getByRole('button', { name: 'Cancel' })).toBeFocused();
    await checkPage(page, 'halt-dialog', testInfo);
    await dialog.getByRole('button', { name: 'Halt rollout' }).click();
    await expect(dialog).toBeHidden();
    // The control that opened the dialog is a disabled one now: the focus is on the group of actions, not lost to the page.
    await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeFocused();
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAccessibleDescription('Only a rollout that is canary or blocked can be halted.');
    const call = await lastWrite('/halt');
    expect(call).toMatchObject({ method: 'POST', subject: 'pub', if_match: '"1"', status: 200 });
    expect(await writes('/halt')).toHaveLength(1);
    await checkAccessible(page);
  });

  test('Cancel sends nothing, and Escape closes the dialog', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.getByRole('button', { name: 'Cancel' }).click();
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('alertdialog')).toBeHidden();
    expect(await writes('/halt')).toHaveLength(0);
  });

  test('somebody else halted it while the dialog was open: the page reads it again, Confirm turns off and nothing is sent', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    const dialog = page.getByRole('alertdialog');
    await stack.scenario('other_halts');
    // The page polls every 5 s; the dialog stays, says the rollout changed and refuses to send against the version it was opened on.
    await expect(dialog.getByText('The rollout changed since you opened this.')).toBeVisible({ timeout: 20_000 });
    await expect(dialog.getByRole('button', { name: 'Halt rollout' })).toBeDisabled();
    expect(await writes('/halt')).toHaveLength(0);
    await dialog.getByRole('button', { name: 'Read again' }).click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
  });

  test('an administrator force promotes a halted rollout: the refusals are listed, the set name is typed, and the audit link appears', async ({ page }, testInfo) => {
    await openRolloutAs(page, 'adm', ['nack']);
    await page.getByRole('button', { name: 'Force promote' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Force promote generation 6?' });
    await expect(dialog.getByText('ROUTE_BACKEND_MISSING')).toBeVisible();
    await expect(dialog.getByText('The canary is a safety net against mistakes, not a security boundary.')).toBeVisible();
    const confirm = dialog.getByRole('button', { name: 'Force promote' });
    await expect(confirm).toBeDisabled();
    const field = dialog.getByLabel('Type the deployment set name, payments, to confirm');
    await field.fill('payment');
    await expect(confirm).toBeDisabled();
    await checkPage(page, 'promote-dialog', testInfo);
    await field.fill('payments');
    await expect(confirm).toBeEnabled();
    await confirm.click();
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeFocused();
    await expect(page.getByRole('link', { name: 'See the audit row' })).toBeVisible();
    expect(await lastWrite('/promote')).toMatchObject({ method: 'POST', subject: 'adm', if_match: '"2"', status: 200 });
    await checkAccessible(page);
  });

  test('every role sees the controls it can use and the reason for the others', async ({ page }) => {
    const expectations: Record<string, { halt: string | null; promote: string | null }> = {
      vera: { halt: 'Requires publisher role. Your role on this set: viewer.', promote: 'Requires admin role. Your role on this set: viewer.' },
      ed: { halt: 'Requires publisher role. Your role on this set: editor.', promote: 'Requires admin role. Your role on this set: editor.' },
      pub: { halt: null, promote: 'Requires admin role. Your role on this set: publisher.' },
      adm: { halt: null, promote: null },
    };
    const id = await openRolloutAs(page, 'vera');
    for (const [user, expected] of Object.entries(expectations)) {
      await page.context().clearCookies();
      await signIn(page, user, rolloutUrl(id));
      for (const [name, reason] of [['Halt rollout', expected.halt], ['Force promote', expected.promote]] as const) {
        const button = page.getByRole('button', { name, exact: true });
        if (reason === null) await expect(button).not.toHaveAttribute('aria-disabled', 'true');
        else {
          await expect(button).toHaveAttribute('aria-disabled', 'true');
          await expect(button).toHaveAccessibleDescription(reason);
        }
      }
      await checkAccessible(page);
    }
    // Pressing a disabled control opens nothing and sends nothing.
    await page.context().clearCookies();
    await signIn(page, 'vera', rolloutUrl(id));
    await page.getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden();
    expect(await writes('/promote')).toHaveLength(0);
  });

  test('a halted rollout is read again every few seconds and shows the promotion of another administrator', async ({ page }) => {
    const id = await openRolloutAs(page, 'vera', ['nack']);
    await expect(page.getByRole('button', { name: 'Force promote' })).toBeVisible();
    await stack.scenario('other_promotes');
    // The page polls every 5 s; the buttons go away when it reads the promoted rollout.
    await expect(page.getByRole('button', { name: 'Force promote' })).toBeHidden({ timeout: 20_000 });
    await expect(page).toHaveURL(new RegExp(id));
    await checkAccessible(page);
  });
});

test.describe('when the answer is lost', () => {
  test('halt: the write went through, the page finds it and closes the dialog without claiming anything', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await stack.faults([{ match: 'POST halt', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Halt rollout' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden({ timeout: 30_000 });
    await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
    expect(await writes('/halt')).toHaveLength(1);
  });

  test('halt: the write never arrived, the page says no halt was seen and does not send again by itself', async ({ page }) => {
    await openRolloutAs(page, 'pub');
    await stack.faults([{ match: 'POST halt', mode: 'drop_uncommitted' }]);
    await page.getByRole('button', { name: 'Halt rollout' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Halt rollout' }).click();
    await expect(page.getByText('No halt was seen, and the rollout is still open. A slow control plane can still apply it, so read the rollout again before you try again.')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible();
    expect(await writes('/halt')).toHaveLength(1);
  });

  test('force promote: the write went through and somebody else cannot be blamed for it', async ({ page }) => {
    await openRolloutAs(page, 'adm', ['nack']);
    await stack.faults([{ match: 'POST promote', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Force promote' }).click();
    await page.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await page.getByRole('alertdialog').getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden({ timeout: 30_000 });
    expect(await writes('/promote')).toHaveLength(1);
  });

  test('policy: a lost answer is read back and the saved values are shown', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', POLICY);
    await stack.faults([{ match: 'PUT policy', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Edit policy' }).click();
    await page.getByLabel('Canary soak, in seconds').fill('90');
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The saved policy has the values you entered, so the save went through.')).toBeVisible({ timeout: 30_000 });
    expect(await writes('/policy')).toHaveLength(1);
  });

  test('rollback: a lost answer is found in the revision list', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await stack.faults([{ match: 'POST rollback', mode: 'drop' }]);
    await page.getByRole('button', { name: 'Roll back to generation 4' }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(page.getByText('The answer was lost; the revision list shows that it happened.')).toBeVisible({ timeout: 30_000 });
    expect(await writes('/rollback')).toHaveLength(1);
  });
});

test.describe('rollback', () => {
  test('an administrator rolls back to generation 4: the dialog says what changes, the draft box is unchecked, and the result is neutral', async ({ page }, testInfo) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await page.getByRole('button', { name: 'Roll back to generation 4' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Roll back to generation 4?' });
    await expect(dialog.getByText('This publishes a new generation 6 with the content of generation 4')).toBeVisible();
    await expect(dialog.getByText('There is no canary: every node is told to run it now.')).toBeVisible();
    await expect(dialog.getByRole('checkbox', { name: 'Replace the draft with this revision' })).not.toBeChecked();
    await checkPage(page, 'rollback-dialog', testInfo);
    await dialog.getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(dialog.getByRole('heading', { name: 'Rolled back' })).toBeVisible();
    await expect(dialog.getByText('Your draft differs from the rolled-back content.')).toBeVisible();
    expect(await lastWrite('/rollback')).toMatchObject({ subject: 'adm', if_match: '"5"', generation: 4, reset_draft: false, draft_version: null, status: 201 });
    await checkAccessible(page);
  });

  test('with "replace the draft" ticked the draft version the dialog read is sent, and the page says the draft was replaced', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await page.getByRole('button', { name: 'Roll back to generation 4' }).click();
    const dialog = page.getByRole('alertdialog');
    await dialog.getByRole('checkbox', { name: 'Replace the draft with this revision' }).check();
    await expect(dialog.getByText('The saved draft is replaced by this revision.')).toBeVisible();
    await dialog.getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(dialog.getByText('The draft was replaced by this revision.')).toBeVisible();
    expect(await lastWrite('/rollback')).toMatchObject({ generation: 4, reset_draft: true, draft_version: 3, status: 201 });
  });

  test('another generation was published while the dialog was open: the console says the dialog is out of date and sends nothing new', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', REVISIONS);
    await page.getByRole('button', { name: 'Roll back to generation 4' }).click();
    await expect(page.getByRole('alertdialog').getByText('This publishes a new generation 6')).toBeVisible();
    await stack.scenario('other_publishes');
    await page.getByRole('alertdialog').getByRole('button', { name: 'Roll back', exact: true }).click();
    await expect(page.getByText('A newer generation was published since you opened this dialog.')).toBeVisible();
    expect((await writes('/rollback')).filter((call) => call.status === 201)).toHaveLength(0);
  });

  test('a publisher sees the button disabled with the reason, a viewer sees a single sentence and no button', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'pub', '/sets/payments/configuration/revisions/4');
    const disabled = page.getByRole('button', { name: 'Roll back to this revision' });
    await expect(disabled).toHaveAttribute('aria-disabled', 'true');
    await expect(disabled).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
    await page.context().clearCookies();
    await signIn(page, 'vera', REVISIONS);
    await expect(page.getByText('Only an administrator can roll back.')).toBeVisible();
    await expect(page.getByRole('button', { name: /Roll back to generation/ })).toHaveCount(0);
    await checkAccessible(page);
  });
});

test.describe('the rollout policy', () => {
  test('an administrator edits it: bounds are checked on the page, the version is sent, the second edit uses the new version', async ({ page }, testInfo) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', POLICY);
    await page.getByRole('button', { name: 'Edit policy' }).click();
    const soak = page.getByLabel('Canary soak, in seconds');
    await soak.fill('86401');
    await expect(page.getByText('Enter a whole number from 0 to 86 400.')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Save policy' })).toBeDisabled();
    await soak.fill('90');
    await expect(page.getByText('(1 min 30 s)')).toBeVisible();
    await checkPage(page, 'policy-editor', testInfo);
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The policy was saved.')).toBeVisible();
    expect(await lastWrite('/policy')).toMatchObject({ method: 'PUT', if_match: '"2"', status: 200 });
    await page.getByRole('button', { name: 'Edit policy' }).click();
    await page.getByLabel('Canary soak, in seconds').fill('120');
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The policy was saved.')).toBeVisible();
    expect(await lastWrite('/policy')).toMatchObject({ if_match: '"3"', status: 200 });
  });

  test('somebody else saved it first: the page reads it again, says so and shows their values', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'adm', POLICY);
    await page.getByRole('button', { name: 'Edit policy' }).click();
    await stack.scenario('other_policy');
    await page.getByLabel('Canary soak, in seconds').fill('90');
    await page.getByRole('button', { name: 'Save policy' }).click();
    await expect(page.getByText('The policy was changed by someone else while you edited.')).toBeVisible();
    expect(await writes('/policy')).toHaveLength(1);
  });

  test('a publisher sees the control disabled with the reason', async ({ page }) => {
    await stack.scenario('editing');
    await signIn(page, 'pub', POLICY);
    const edit = page.getByRole('button', { name: 'Edit policy' });
    await expect(edit).toHaveAttribute('aria-disabled', 'true');
    await expect(edit).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
  });
});

test.describe('skip canary', () => {
  async function toPublishDialog(page: Page, user: string) {
    await stack.scenario('editing');
    await stack.scenario('other_saves');
    await signIn(page, user, REVIEW);
    await page.getByRole('button', { name: 'Validate' }).first().click();
    await expect(page.getByText('Valid', { exact: true })).toBeVisible();
    await page.getByRole('button', { name: 'Publish this draft' }).click();
    return page.getByRole('alertdialog', { name: 'Publish generation 6' });
  }

  test('an administrator publishes to every node at once after typing the set name', async ({ page }, testInfo) => {
    const dialog = await toPublishDialog(page, 'adm');
    const box = dialog.getByRole('checkbox', { name: 'Publish to every node at once' });
    await expect(box).not.toBeChecked();
    await box.check();
    await expect(dialog.getByText('This publishes generation 6 to every node at once.')).toBeVisible();
    const confirm = dialog.getByRole('button', { name: 'Publish without a canary' });
    await expect(confirm).toBeDisabled();
    await checkPage(page, 'skip-canary', testInfo);
    await dialog.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await confirm.click();
    await expect(dialog.getByRole('heading', { name: /Published/ })).toBeVisible();
    expect(await lastWrite('/publish')).toMatchObject({ subject: 'adm', mode: 'immediate', status: 201 });
  });

  test('a publisher sees the box disabled with the reason, and the ordinary publish is the canary one', async ({ page }) => {
    const dialog = await toPublishDialog(page, 'pub');
    const box = dialog.getByRole('checkbox', { name: 'Publish to every node at once' });
    await expect(box).toBeDisabled();
    await expect(box).toHaveAccessibleDescription(/Only an administrator can skip the canary/);
    await dialog.getByRole('button', { name: 'Publish', exact: true }).click();
    await expect(dialog.getByRole('heading', { name: /Published/ })).toBeVisible();
    expect(await lastWrite('/publish')).toMatchObject({ subject: 'pub', mode: null, status: 201 });
  });
});

// The second console of the fake stack: the step-up window is 60 s there and 600 s on the one every other test uses.
const STALE = 'http://127.0.0.1:8098';

async function signInAtStale(page: Page, user: string, path: string) {
  await expect.poll(async () => (await fetch(`${STALE}/health/ready`).catch(() => null))?.status ?? 0, { timeout: 30_000 }).toBe(200);
  await stack.idp({ login_as: user });
  await page.goto(STALE + path);
  await page.getByRole('link', { name: 'Sign in with your organisation account' }).click();
  await expect(page.getByRole('banner')).toBeVisible();
}

test.describe('step-up', () => {
  test('a sign-in older than the window makes the dialog ask for a new one; the round trip returns with a notice and the action then works', async ({ page }, testInfo) => {
    test.skip(testInfo.project.name !== 'w1440', 'one width: the wait is 61 s');
    test.setTimeout(150_000);
    await stack.scenario('editing');
    await stack.scenario('open_rollout');
    await stack.scenario('nack');
    const { id } = await stack.rollout();
    await signInAtStale(page, 'adm', rolloutUrl(id));
    await expect(page.getByRole('group', { name: 'Rollout actions' })).toBeVisible();
    await page.waitForTimeout(61_000);
    await page.getByRole('button', { name: 'Force promote' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Force promote generation 6?' });
    await dialog.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await expect(dialog.getByText('Confirm it is you')).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Force promote' })).toBeDisabled();
    await checkPage(page, 'step-up-panel', testInfo);
    await dialog.getByRole('button', { name: 'Sign in again' }).click();
    await expect(page.getByText('The sign-in again step finished. You can repeat the action now.')).toBeVisible();
    await expect(page).toHaveURL(new RegExp(`${id}$`));
    expect(await stack.idpQueries()).toContainEqual({ prompt: 'login', max_age: '0' });
    expect(await writes('/promote')).toHaveLength(0);
    await checkAccessible(page);
    await page.getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog').getByText('Confirm it is you')).toHaveCount(0);
    await page.getByLabel('Type the deployment set name, payments, to confirm').fill('payments');
    await page.getByRole('alertdialog').getByRole('button', { name: 'Force promote' }).click();
    await expect(page.getByRole('alertdialog')).toBeHidden();
    expect(await lastWrite('/promote')).toMatchObject({ subject: 'adm', status: 200 });
  });

  test('an identity check that does not match changes nothing and says so', async ({ page }) => {
    const id = await openRolloutAs(page, 'adm', ['nack']);
    const cases: { setting: Parameters<typeof stack.idp>[0]; text: string }[] = [
      { setting: { auth_time_offset: -300 }, text: 'The identity check did not complete, so nothing changed. Try again and sign in as yourself when the identity provider asks. If it keeps failing, ask an administrator to check the identity provider settings.' },
      { setting: { auth_time_offset: 0, login_as: 'vera' }, text: 'The identity check did not complete, so nothing changed. Try again and sign in as yourself when the identity provider asks. If it keeps failing, ask an administrator to check the identity provider settings.' },
      { setting: { login_as: 'adm', deny: 'access_denied' }, text: 'The identity provider refused the sign-in. Nothing changed.' },
    ];
    for (const { setting, text } of cases) {
      await stack.idp(setting);
      await page.goto(`/auth/step-up?return=${encodeURIComponent(rolloutUrl(id))}`);
      await expect(page.getByText(text)).toBeVisible();
      await expect(page).toHaveURL(new RegExp(`${id}$`));
      await checkAccessible(page);
    }
    // The session is the original one: still signed in as the administrator, and nothing was promoted.
    await stack.idp({ login_as: 'adm', deny: null, auth_time_offset: 0 });
    await expect(page.getByRole('button', { name: 'Force promote' })).toBeVisible();
    expect(await writes('/promote')).toHaveLength(0);
  });

  test('a step-up with no session signs in and returns to the page, and an unknown state is a fixed error', async ({ page }) => {
    await stack.idp({ login_as: 'adm' });
    await page.goto('/auth/step-up?return=%2Fsets%2Fpayments');
    await expect(page).toHaveURL(/\/sets\/payments$/);
    await expect(page.getByRole('banner')).toBeVisible();
    await page.context().clearCookies();
    await page.goto('/auth/callback?code=x&state=unknown');
    await expect(page).toHaveURL(/\/signin\?error=state_invalid/);
    await checkAccessible(page);
  });
});
```

(Strings the page shows that this plan does not define, such as the exact heading after a publish and the sign-in failure sentence, are assumptions from the U3m-b tests; the first run against the stack settles them. "What this plan could not verify" lists the two.)

- [ ] **Step 2: Run the specs and see them fail**

`ZAAF_E2E_MANAGED_FAKE=1 pnpm exec playwright test --config playwright.managed-fake.config.ts operations.spec.ts` from `apps/web-console` (the config builds the console and starts the fake stack). Expected before Tasks 9 to 13 are in: every test fails on the first missing control or scenario. With them in, all pass at the four widths; the 61 s test runs once.

- [ ] **Step 3: Fix what the browser finds**

Each failure is either a text that differs from `opsStrings` (change the spec to the shipped text, never the other way round, unless the shipped text breaks spec §11), a layout problem at 390 px (fix the CSS of the dialog; the check is the overflow measure of `checkAccessible`), or an axe finding (fix the markup; do not disable a rule). Record any change to a string in the commit message.

- [ ] **Step 4: Run the whole fake suite**

`ZAAF_E2E_MANAGED_FAKE=1 pnpm exec playwright test --config playwright.managed-fake.config.ts` and `pnpm test`. Expected: the existing U3m-b specs pass unchanged.

- [ ] **Step 5: Commit**

`git add apps/web-console/tests/e2e-managed-fake && git commit -m "test(web-console): halt, force promote, rollback, policy, skip canary and step-up at four widths against the fake stack"`

---

### Task 15: Browser tests against the real stack: NACK halt, promotion, rollback, the role matrix and a real canary node

Spec: §18 (real stack), §24, §21 U3m-c row.

**Files:**
- Modify: `apps/web-console/scripts/managed-real-stack.py`
- Create: `apps/web-console/tests/e2e-managed/operations.spec.ts`
- Modify: `apps/web-console/tests/e2e-managed/helpers.ts`

**Interfaces:**
- Consumes: Task 4 (`real_stack(work, idp, ca=ca)` starts a distributor; `register_node`, `rollout_of`, `scripted_node`, `nack`, `RealNode`, `node_document`, `wait_for`; `RealStack.fresh_set`, `publish`, `call`), Task 5's knowledge of the control plane, Tasks 6 to 12.
- Produces: stack control `POST /fleet` (below) and the browser scenarios against the real control plane, the real distributor and one real `gatewayd` node.

What the browser tests need and a plain request cannot give: an open rollout (needs a registered canary node identity), a NACK (needs a node that connects over mTLS and refuses), and a node that really applies (needs `gatewayd`). The stack-control server therefore gets one extra route, `POST /fleet`, that does those things with the helpers of Task 4. It answers JSON. Like the rest of stack control it refuses a request that carries an `Origin` header.

| `action` | other keys | does | answers |
| --- | --- | --- | --- |
| `fresh_set` | none | takes the next scratch set, `stack.fresh_set()` | `{"name", "id"}` |
| `canary` | `set` | registers a canary node identity `canary-<set>` that never connects, publishes variant `n` (canary), so the rollout stays open | `{"rollout_id", "generation"}` |
| `nack` | `set` | as `canary`, then connects a scripted node that refuses the revision, and waits until the rollout is halted | `{"rollout_id", "generation"}` |
| `real_node` | `set`, `soak` (seconds, default 0) | sets the soak, registers a canary node, starts a real `gatewayd` node, publishes a revision it can apply | `{"rollout_id", "generation"}` |
| `publish_twice` | `set` | publishes two revisions with no cohort (immediate), so the set has generations 1 and 2 | `{"generation": 2}` |
| `reset_nodes` | none | stops scripted and real nodes | `{}` |

- [ ] **Step 1: Write the stack-control extension**

In `apps/web-console/scripts/managed-real-stack.py`: add `import itertools`, `from real_fleet import RealNode, node_document, nack, register_node, rollout_of, scripted_node, wait_for` and `from real_stack import real_stack, variant`; keep `STACK`, `NODES` and `VARIANTS = itertools.count(50)` as module globals (`STACK: object | None = None`, `NODES: list = []`); change the main part so the CA is shared and the stack is published to the control server:

```python
    ca = TestCa(work)
    IDP = FakeIdp(ca, SigningKey("e2e-real-key"))
    ...
        with real_stack(work, IDP, ca=ca) as stack:
            STACK = stack
```

(`global STACK` in `main`, and `IDP = FakeIdp(TestCa(work), ...)` becomes the two lines above.) Replace `Control.do_POST` with:

```python
    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("origin") is not None:
            return self.reply(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)) or b"{}")
        except (ValueError, TypeError):
            return self.reply(400)
        if not isinstance(body, dict):
            return self.reply(400)
        if self.path == "/idp":
            if IDP is None or not set(body) <= {"login_as", "auth_time_offset"} or not body:
                return self.reply(400)
            if "login_as" in body and not (body["login_as"] is None or isinstance(body["login_as"], str)):
                return self.reply(400)
            if "auth_time_offset" in body and (not isinstance(body["auth_time_offset"], int) or isinstance(body["auth_time_offset"], bool)):
                return self.reply(400)
            for key, value in body.items():
                setattr(IDP, key, value)
            return self.reply(204)
        if self.path == "/fleet" and STACK is not None:
            try:
                answer = fleet(STACK, body)
            except (KeyError, TypeError, ValueError, AssertionError) as error:
                return self.reply(400, {"error": str(error)})
            return self.reply(200, answer)
        self.reply(404)
```

with `reply(self, status, body=None)` writing JSON and `content-length` when `body` is given, and these functions above `main`:

```python
def set_id_of(stack, name: str) -> str:
    return next(s["id"] for s in stack.call("GET", "/deployment-sets", "root").json()["items"] if s["name"] == name)


def fleet(stack, body: dict) -> dict:
    action = body.get("action")
    if action == "fresh_set":
        name, set_id = stack.fresh_set()
        return {"name": name, "id": set_id}
    if action == "reset_nodes":
        for node in NODES:
            node.stop() if isinstance(node, RealNode) else node.close()
        NODES.clear()
        return {}
    name = body["set"]
    if not isinstance(name, str):
        raise TypeError("set must be a name")
    set_id = set_id_of(stack, name)
    n = next(VARIANTS)
    if action == "publish_twice":
        for _ in range(2):
            current = stack.call("GET", f"/deployment-sets/{set_id}", "root").json()
            assert stack.publish(variant(next(VARIANTS)), current["generation"], current["draft_version"], set_id=set_id).status_code == 201
        return {"generation": 2}
    if action == "canary":
        register_node(stack, f"canary-{name}", set_id, canary=True)
        published = stack.publish(variant(n), 0, 0, set_id=set_id)
        assert published.status_code == 201, published.text
        return {"rollout_id": published.json()["rollout"]["id"], "generation": published.json()["generation"]}
    if action == "nack":
        node_id = f"nack-{name}"
        register_node(stack, node_id, set_id, canary=True)
        node = scripted_node(stack, node_id)
        NODES.append(node)
        published = stack.publish(variant(n), 0, 0, set_id=set_id)
        assert published.status_code == 201, published.text
        rollout_id = published.json()["rollout"]["id"]
        nack(node, node_id, node.snapshot(), code="ROUTE_BACKEND_MISSING", pointer="/spec/routes/0/backend")
        wait_for(lambda: rollout_of(stack, set_id, rollout_id)["state"] == "halted", 30, "the rollout to halt")
        return {"rollout_id": rollout_id, "generation": published.json()["generation"]}
    if action == "real_node":
        soak = body.get("soak", 0)
        policy = stack.call("GET", f"/deployment-sets/{set_id}/policy", "root")
        changed = stack.call("PUT", f"/deployment-sets/{set_id}/policy", "root", json={"canary_soak_seconds": soak, "max_stale_seconds": None},
                             headers={"If-Match": policy.headers["ETag"]})
        assert changed.status_code == 200, changed.text
        register_node(stack, f"real-{name}", set_id, canary=True)
        node = RealNode(stack, f"real-{name}")
        NODES.append(node)
        published = stack.publish(node_document(node, n), 0, 0, set_id=set_id)
        assert published.status_code == 201, published.text
        return {"rollout_id": published.json()["rollout"]["id"], "generation": published.json()["generation"]}
    raise ValueError("unknown action")
```

In the `finally` block of `main`, before `control.shutdown()`, stop every node in `NODES` the same way `reset_nodes` does. Update the module docstring: the stack now also runs the distributor and offers `POST /fleet` (the table above), and "Rollout, policy and node-detail endpoints exist only once C3a is merged" is replaced by "Needs the control plane with C3a (rollouts, policy, nodes) and C2 (the distributor)".

`tests/e2e-managed/helpers.ts`: add

```ts
export async function fleet(body: Record<string, unknown>): Promise<Record<string, unknown>> {
  const response = await fetch('http://127.0.0.1:8197/fleet', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
  if (!response.ok) throw new Error(`stack control /fleet answered ${response.status}: ${await response.text()}`);
  return (await response.json()) as Record<string, unknown>;
}
```

and let `signIn` keep working unchanged.

- [ ] **Step 2: Write the specs**

Create `apps/web-console/tests/e2e-managed/operations.spec.ts`:

```ts
import { expect, type Page } from '@playwright/test';
import { expectNoAxeViolations, fleet, signIn, test } from './helpers';

test.skip(process.env.ZAAF_E2E_MANAGED !== '1', 'needs the real stack (set ZAAF_E2E_MANAGED=1)');
test.describe.configure({ mode: 'serial' });

async function api(page: Page, method: 'GET', path: string) {
  const response = await page.request.fetch(path, { method });
  return { status: response.status(), body: (await response.json()) as Record<string, unknown> & { items: { id: string; name: string }[] } };
}

const setIdOf = async (page: Page, name: string) =>
  ((await api(page, 'GET', '/api/managed/sets')).body.items as { id: string; name: string }[]).find((item) => item.name === name)!.id;
const rolloutPage = (set: string, id: string) => `/sets/${set}/configuration/rollouts/${id}`;
const typed = (page: Page) => page.getByLabel(/Type the deployment set name, scratch-\d+, to confirm/);

test.afterEach(async () => {
  await fleet({ action: 'reset_nodes' });
});

test('a scripted canary node refuses the revision: the distributor halts the rollout, and an administrator promotes it by force', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'nack', set: name })) as { rollout_id: string };
  await signIn(page, 'adm', rolloutPage(name, id));
  await expect(page.getByText('ROUTE_BACKEND_MISSING')).toBeVisible();
  await page.getByRole('button', { name: 'Force promote' }).click();
  const dialog = page.getByRole('alertdialog');
  await expect(dialog.getByText('ROUTE_BACKEND_MISSING')).toBeVisible();
  await expectNoAxeViolations(page);
  const confirm = dialog.getByRole('button', { name: 'Force promote' });
  await expect(confirm).toBeDisabled();
  await typed(page).fill(name);
  await confirm.click();
  await expect(dialog).toBeHidden();
  await expect(page.getByRole('link', { name: 'See the audit row' })).toBeVisible();
  const setId = await setIdOf(page, name);
  const detail = await api(page, 'GET', `/api/managed/sets/${setId}/rollouts/${id}`);
  expect(detail.body.state).toBe('promoted');
  expect(detail.body.promoted_by).toBe('adm');
  // The audit row of the promotion says it was forced and who did it.
  const audit = await api(page, 'GET', `/api/managed/audit?set_id=${setId}&action=rollout.promote`);
  expect(audit.body.items[0]).toMatchObject({ actor: 'adm', result: 'ok', details: { forced: true, previous_state: 'halted' } });
  await expectNoAxeViolations(page);
});

test('a publisher halts an open canary rollout; the control plane records who, and a publisher cannot promote it', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'canary', set: name })) as { rollout_id: string };
  await signIn(page, 'pub', rolloutPage(name, id));
  await expect(page.getByRole('button', { name: 'Force promote' })).toHaveAttribute('aria-disabled', 'true');
  await expect(page.getByRole('button', { name: 'Force promote' })).toHaveAccessibleDescription(/Requires admin role/);
  await page.getByRole('button', { name: 'Halt rollout' }).click();
  await page.getByRole('alertdialog').getByRole('button', { name: 'Halt rollout' }).click();
  await expect(page.getByRole('alertdialog')).toBeHidden();
  await expect(page.getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
  await expect(page.getByText('MANUAL_HALT')).toBeVisible();
  const audit = await api(page, 'GET', `/api/managed/audit?set_id=${await setIdOf(page, name)}&action=rollout.halt`);
  expect(audit.body.items[0]).toMatchObject({ actor: 'pub', result: 'ok' });
  await expectNoAxeViolations(page);
});

test('the role matrix on an open rollout: what each role can press, with the control plane agreeing', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'canary', set: name })) as { rollout_id: string };
  const expected: Record<string, { halt: boolean; promote: boolean }> = {
    vera: { halt: false, promote: false },
    ed: { halt: false, promote: false },
    pub: { halt: true, promote: false },
    adm: { halt: true, promote: true },
  };
  for (const [user, can] of Object.entries(expected)) {
    await signIn(page, user, rolloutPage(name, id));
    for (const [button, allowed] of [['Halt rollout', can.halt], ['Force promote', can.promote]] as const) {
      const control = page.getByRole('button', { name: button, exact: true });
      if (allowed) await expect(control).not.toHaveAttribute('aria-disabled', 'true');
      else await expect(control).toHaveAttribute('aria-disabled', 'true');
    }
    await expectNoAxeViolations(page);
  }
});

test('an administrator rolls back to generation 1 with "replace the draft": the real control plane publishes generation 3 as a rollback', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  await fleet({ action: 'publish_twice', set: name });
  await signIn(page, 'adm', `/sets/${name}/configuration/revisions`);
  await page.getByRole('button', { name: 'Roll back to generation 1' }).click();
  const dialog = page.getByRole('alertdialog', { name: 'Roll back to generation 1?' });
  await expect(dialog.getByText('This publishes a new generation 3 with the content of generation 1')).toBeVisible();
  await dialog.getByRole('checkbox', { name: 'Replace the draft with this revision' }).check();
  await expectNoAxeViolations(page);
  await dialog.getByRole('button', { name: 'Roll back', exact: true }).click();
  await expect(dialog.getByRole('heading', { name: 'Rolled back' })).toBeVisible();
  await expect(dialog.getByText('The draft was replaced by this revision.')).toBeVisible();
  const revisions = await api(page, 'GET', `/api/managed/sets/${await setIdOf(page, name)}/revisions`);
  expect(revisions.body.items[0]).toMatchObject({ generation: 3, kind: 'rollback', rollback_of: 1, published_by: 'adm' });
  await expectNoAxeViolations(page);
});

test('a publisher and an editor cannot roll back: the button is disabled, and the control plane refuses what is sent anyway', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  await fleet({ action: 'publish_twice', set: name });
  await signIn(page, 'pub', `/sets/${name}/configuration/revisions/1`);
  const button = page.getByRole('button', { name: 'Roll back to this revision' });
  await expect(button).toHaveAttribute('aria-disabled', 'true');
  await expect(button).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
  const session = (await (await page.request.get('/api/auth/session')).json()) as { csrf_token: string };
  const response = await page.request.post(`/api/managed/sets/${await setIdOf(page, name)}/rollback`, {
    headers: { origin: new URL(page.url()).origin, 'x-zaaf-console': '1', 'x-csrf-token': session.csrf_token, 'content-type': 'application/json', 'if-match': '"2"' },
    data: { generation: 1, reset_draft: false, draft_version: null },
  });
  // The console's step-up check comes first (a sign-in that really authenticated the person counts as a step-up), then the control plane says the role is not enough.
  expect(response.status()).toBe(403);
  expect(((await response.json()) as { code: string; required_role?: string }).required_role).toBe('admin');
});

test('the policy: an administrator edits it through the console and the control plane keeps it', async ({ page }) => {
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  await signIn(page, 'adm', `/sets/${name}/configuration/policy`);
  await page.getByRole('button', { name: 'Edit policy' }).click();
  await page.getByLabel('Canary soak, in seconds').fill('120');
  await page.getByRole('radio', { name: 'Limit, in seconds' }).check();
  await page.getByLabel('Limit, in seconds', { exact: true }).last().fill('3600');
  await expectNoAxeViolations(page);
  await page.getByRole('button', { name: 'Save policy' }).click();
  await expect(page.getByText('The policy was saved.')).toBeVisible();
  const policy = await api(page, 'GET', `/api/managed/sets/${await setIdOf(page, name)}/policy`);
  expect(policy.body).toMatchObject({ canary_soak_seconds: 120, max_stale_seconds: 3600, updated_by: 'adm' });
});

test('a real gatewayd canary node applies the revision and the distributor promotes it; the console shows who promoted it', async ({ page }) => {
  test.setTimeout(180_000);
  const { name } = (await fleet({ action: 'fresh_set' })) as { name: string };
  const { rollout_id: id } = (await fleet({ action: 'real_node', set: name, soak: 0 })) as { rollout_id: string };
  await signIn(page, 'vera', rolloutPage(name, id));
  // The rollout page polls every 5 s: a canary that applies and a distributor that promotes show up without a reload.
  await expect(page.getByText(/promoted/i).first()).toBeVisible({ timeout: 90_000 });
  await expect(page.getByText('system:distributor')).toBeVisible();
  await expect(page.getByRole('link', { name: 'See the audit row' })).toHaveCount(0);
  await expectNoAxeViolations(page);
});
```

- [ ] **Step 3: Run the specs and see them pass**

`ZAAF_E2E_MANAGED=1 pnpm exec playwright test --config playwright.managed.config.ts` from `apps/web-console`, with PostgreSQL 17 (`PG_BIN` or `GATEWAY_CONTROL_TEST_DSN`) and `ZAAF_GATEWAYD` set. The first run settles three things this plan could not check: the exact text of a halted rollout on the page (the second assertion of the first test is deliberately loose and should be tightened to the shipped sentence), the revision-list route names of the console (`/api/managed/sets/{id}/revisions`), and how long a real node takes to apply (the 90 s timeout). Expected afterwards: all pass; no test depends on the order except through the serial mode of the file.

- [ ] **Step 4: Commit**

`git add apps/web-console/scripts/managed-real-stack.py apps/web-console/tests/e2e-managed && git commit -m "test(web-console): NACK halt, force promote, rollback, policy, the role matrix and a real canary node against the real stack"`

---

### Task 16: Documentation, the accessibility pass protocol and the evidence

Spec: §18 (documentation), §24 (done criteria), §15 (NFR-11), R2, R4.

**Files:**
- Modify: `docs/OPERATIONS.md`, `docs/PROJECT_STRUCTURE.md`, `docs/IMPLEMENTATION_PLAN.md`, `docs/DOCUMENTATION_CHANGELOG.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/ui/WEB_CONSOLE_DESIGN.md`
- Modify: `python/managed-console/README.md`, `apps/web-console/README.md`
- Modify: `docs/evidence/console-u3-managed/README.md`
- Modify (only with `ZAAF_E2E_EVIDENCE=1` runs): `docs/evidence/console-u3-managed/screenshots/{w1440,w1024,w768,w390}/`

**Interfaces:**
- Consumes: Tasks 1 to 15 (every behaviour described here exists and its test is named).
- Produces: documentation that says what the console does now, what it still does not do, and what was and was not tested.

Documentation is checked by reading it against the code and the tests, not by a tool. Write each sentence so that it is true of the merged code; where a sentence depends on a decision of the owner (see the last section), write the plan's default and change it only when the owner decides otherwise.

- [ ] **Step 1: `python/managed-console/README.md`**

1. In the configuration table add two rows after the `session.*` row:

```
| `step_up.enabled` (true) | Whether the server asks for a recent sign-in before a forced promotion, a publish with `rollout.mode` `immediate`, a rollback or a policy update (D5). `false` turns the check off and says so in the log at start-up: it lowers the protection against a left-open or borrowed browser session, nothing else. |
| `step_up.window_seconds` (600; 60 to 3600) | How recent the last sign-in or step-up must be. A sign-in counts only when the identity provider reports an `auth_time` at most 60 s old; one that reuses a single sign-on session does not, and the first dangerous action asks for a step-up. |
```

2. In "What the server does and refuses": replace the sentence "`GET /api/auth/session` also reports `step_up_until`; nothing uses it until step-up exists (U3m-c)." with "`GET /api/auth/session` reports `step_up_until`: the time until which the session counts as recently signed in (the end of the session when `step_up.enabled` is `false`), which the SPA uses to decide whether to ask before it shows a destructive button as ready."

3. After the **Sign-out** bullet add:

```
- **Step-up.** `GET /auth/step-up?return=PATH` (404 when `step_up.enabled` is `false`; the same rate limit as the
  sign-in) sends the browser through the identity provider again with `prompt=login` and `max_age=0`. The session
  cookie is `SameSite=Strict`, so the browser does not send it on the way back from the provider; the server therefore
  stores the id of the session in the pending sign-in when the step-up starts, and the `__Host-zaaf_login` cookie
  still ties that pending state to one browser. On the callback the ID token is checked as for a sign-in, and in
  addition its `sub` must equal the session's and its `auth_time` must be present, at most 60 seconds old and not
  more than 30 seconds in the future. Then, and only then, `stepped_up_at` becomes now. The session keeps its tokens,
  id and CSRF token. Every result is a redirect to the return path with `?stepup=ok` or `?stepup=<code>`
  (`step_up_failed`, `idp_unavailable`, `login_cancelled`, `access_denied`); a state that is unknown, used or older
  than 10 minutes, or a session that ended in between, goes to `/signin?error=state_invalid`. A failed step-up
  changes nothing. The log line `step_up_failed` carries a fixed `reason` (`subject_mismatch`, `auth_time_missing`,
  `auth_time_out_of_range`, ...), never a token or a claim. An identity provider whose clock runs more than 60
  seconds behind the console server's makes every step-up fail with `auth_time_out_of_range`: keep both clocks on
  the same time source. The step-up route shares the sign-in rate limit; when it is exceeded the browser shows the
  JSON problem the sign-in route gives in the same case. The pending step-up is tied to the browser by the single
  `__Host-zaaf_login` cookie, so two step-ups started in two tabs overwrite each other's cookie and the second
  to come back ends in `/signin?error=state_invalid`: start one at a time.
- **The check.** For a forced promotion, a rollback, a policy update and a publish whose body names
  `rollout.mode` `immediate`, the server answers 403 `step_up_required` unless the session signed in or stepped up
  within `step_up.window_seconds`, before it forwards anything. This check comes before the control plane's role
  check: a role that is too low with a stale session is told to step up first, and is then refused by the control
  plane. Halting a rollout needs no step-up.
```

4. In the **Forwarding** bullet replace "Writes (set creation, `PUT` draft, validate, publish) have a 20-second deadline once the body has arrived (30 seconds at most), are never retried, and a publish body that carries any `rollout` key (even `null`) is refused with 403 `step_up_required` until step-up exists (U3m-c). Everything else is 404." with "Writes (set creation, `PUT` draft, validate, publish, rollback, halt, promote, `PUT` policy) have a 20-second deadline once the body has arrived (30 seconds at most) and are never retried. A publish body is checked strictly (`draft_version` and, optionally, a `rollout` object holding only `mode`; a repeated key is 400, anything else 422). A halt or promote body must be `{}`. Everything else is 404."

5. In the SPA contract section extend **A write is sent once** with: "Halt, force promote, rollback and the policy write follow the same rule: when no answer comes, the SPA reads the rollout, the revisions or the policy twice, 3 seconds apart, and says what it found; 'nothing changed' means nothing changed in those two reads, and the dialog never sends a second time by itself."

6. In **R2** replace "(such as the step-up of U3m-c)" with "(such as the step-up)" and add: "The step-up protects a session that is left open or borrowed in a browser; it does not protect against a stolen access token, which works against the control plane without the console." In **R4** add: "Step-up needs the identity provider to honour `prompt=login` and `max_age=0` and to return `auth_time`; one that does not makes every step-up fail with `step_up_failed` and the operations that need it unusable, and the owner then chooses between a different provider setting and `step_up.enabled: false`. Test this against the provider before the first release (the plan could only test it against a fake)."

- [ ] **Step 2: `docs/OPERATIONS.md`**

Rename the heading to "Managed console server (U3m-a, U3m-b and U3m-c)". In the **Editing and publishing (U3m-b)** bullet replace "The server refuses a publish that carries any `rollout` option with 403 `step_up_required`: until U3m-c, the console only publishes with the canary, and "no canary node registered" means every node gets it at once." with "A publish whose body says `rollout.mode` `immediate` ("Skip canary") needs a recent sign-in (see the next bullet). A set with no canary node registered publishes to every node at once, as before." Add after it:

```
- **Rollout operations and step-up (U3m-c).** Four more calls go to the control plane with the user's own token: halt a rollout (publisher), promote it by force (admin), roll back to a revision (admin) and edit the rollout policy (admin). None is retried. Four of the operations (force promote, publish with `rollout.mode` `immediate`, rollback, policy update) need a recent sign-in: the console answers 403 `step_up_required`, and the web console shows "Sign in again", which sends the person to the identity provider with `prompt=login` and `max_age=0` and back to the same page. Configure it with `step_up.enabled` and `step_up.window_seconds` (README). Turning it off is a lowered posture: a browser session that was left open can then force a promotion. Your identity provider must return `auth_time` and honour `max_age=0`; check this before relying on it. Force promote and "Skip canary" also ask for the name of the deployment set to be typed. The canary is a safety net against mistakes, not a security boundary: an administrator can always promote by force or publish to every node at once, and the control plane's audit log records it (`rollout.promote` with `forced: true`, `revision.publish` with the immediate mode). A halt records `rollout.halt` under the publisher's subject; the reason on the rollout is `MANUAL_HALT`.
- **An operation whose answer is lost.** The console reads the rollout, the revision list or the policy twice, 3 seconds apart, and says what it found, including "the rollout is now promoted: someone else changed it" when another person or the distributor got there first. It never sends the operation a second time by itself. If it says it cannot tell, read the rollout, the revisions or the policy again before you act.
- **Roll back.** An administrator picks a revision in Configuration > Revisions; the console shows the number of changes against the current revision, optionally replaces the draft with the old content (unchecked by default), and publishes a new generation (`kind: rollback`) to every node at once. A rollback to content that equals the current revision with the same staleness limit is refused (409 `no_changes`); the control plane validates the old content again with the running gateway.
- **Halted rollouts keep being read.** An open rollout, halted ones included, is read every 5 seconds, because an administrator can still promote a halted rollout. A promoted rollout with every node on its target stops being polled.
```

- [ ] **Step 3: `docs/PROJECT_STRUCTURE.md` and `docs/IMPLEMENTATION_PLAN.md`**

In the "Managed console" row replace "U3m-a and U3m-b: console server (...), the managed views, and the editors, the review and the publish flow;" by the same text ending "..., the managed views, the editors, the review and the publish flow, and the rollout operations with the step-up (halt, force promote, rollback, policy, Skip canary);". Add `python/managed-console/tests/real_fleet.py` to the file list of that row.

In `docs/IMPLEMENTATION_PLAN.md` read the bullet that starts "Managed dibagi menurut". It must say that "buat set" belongs to U3m-b (it does on the U3m-b branch; fix it if a merge conflict put the old text back) and that U3m-c is rollback, publish immediate, halt, promote, kebijakan rollout and step-up. When U3m-c is merged and every task of the three parts is done, change its checkbox to `[x]` and append "**U3m-c** (selesai; plan `plans/2026-12-24-console-u3m-c.md`)". Read every other bullet of the file that names U3m-c and update only those whose statement changed. Keep unchecked anything the three parts did not do (for example the manual accessibility pass, see Step 7).

- [ ] **Step 4: `docs/DOCUMENTATION_CHANGELOG.md`, `docs/ACCEPTANCE_MATRIX.md`, `docs/ui/WEB_CONSOLE_DESIGN.md`**

At the top of the changelog, above "## U3-managed, bagian b", add (use the day of the commit in place of the date shown, in the same Indonesian format):

```
## U3-managed, bagian c — 24 Desember 2026

- Console managed kini punya operasi rollout dan step-up: halt (publisher), force promote dengan konfirmasi ketik nama set (admin), rollback ke revisi dengan opsi mengganti draft (admin), editor kebijakan rollout (admin) dan "Skip canary" pada publish (admin), semuanya dengan rekonsiliasi saat jawaban hilang. Step-up IdP (`prompt=login`, `max_age=0`, `auth_time` paling lama 60 detik, `sub` sama) menjaga force promote, publish immediate, rollback dan kebijakan; dikonfigurasi lewat `step_up.enabled` dan `step_up.window_seconds`. Console server menambah empat route ke allow-list dan `GET /auth/step-up`. Rollout yang halted tetap di-poll tiap 5 detik. Uji skenario nyata memakai distributor, node skrip dan satu node `gatewayd` asli. Panduan uji aksesibilitas manual (NFR-11) ada di `docs/evidence/console-u3-managed/README.md`; ujinya belum dijalankan.
```

In `ACCEPTANCE_MATRIX.md` after the "Bukti U3-managed, bagian b" line add a line "Bukti U3-managed, bagian c (U3m-c, operasi rollout dan step-up; FR-25, FR-41, FR-58, NFR-08, NFR-11): ..." listing: `python/managed-console/tests` (settings, sesi, alur step-up, enforcement per route, `test_real_fleet.py` dan `test_real_operations.py` dengan `ZAAF_MANAGED_REAL=1`), `apps/web-console` Vitest (`opsFlow`, `stepUp`, dialog, editor kebijakan, polling halted), Playwright `test:e2e:managed-fake` (`operations.spec.ts`, empat lebar; satu skenario step-up kedaluwarsa pada 1440 px saja) dan `test:e2e:managed` (`operations.spec.ts`: NACK halt, force promote, rollback, kebijakan, matriks role, node `gatewayd` asli), screenshot di `docs/evidence/console-u3-managed/`. State what remains planned: uji aksesibilitas manual NFR-11, step-up terhadap IdP sungguhan, dan, kalau pemilik memutuskan, konfirmasi ketik untuk rollback. In the U3m-b line change "Publish immediate, rollback, halt, promote, kebijakan rollout dan step-up (U3m-c) tetap planned." to "Bagian itu dibuat di U3m-c, lihat baris berikutnya."

In `docs/ui/WEB_CONSOLE_DESIGN.md` section 8 (the managed note at the line that starts "Catatan (U3-managed)") add one sentence: "Operasi rollout (halt, force promote, rollback, kebijakan, Skip canary) dan step-up berada di mode managed saja; mode lokal tidak punya rollout." (Nothing else in that file changes; verify that the local mode really has none before writing it.)

- [ ] **Step 5: `apps/web-console/README.md`**

After the U3m-b paragraph add a U3m-c paragraph: `tests/e2e-managed-fake/operations.spec.ts` (halt, force promote, rollback, policy, skip canary, lost answers, the role matrix, the step-up round trip; four widths, the 61-second stale-step-up scenario at 1440 only); the fake stack's new scenarios (`open_rollout`, `nack`, `other_halts`, `other_promotes`, `other_policy`) and calls (`GET /rollout?set=NAME`, `GET /idp/queries`, the `auth_time_offset` key of `POST /idp`); that the fake stack runs a second console on port 8098 with `step_up.window_seconds: 60` for the one stale step-up scenario, the ordinary one (8094) keeping the default; `tests/e2e-managed/operations.spec.ts` and stack control `POST /fleet` of the real stack (the table of Task 15, as prose); that `pnpm test:e2e:managed` now also needs the control plane's gRPC dependencies (the control-plane lock file) and builds a real `gatewayd` node on demand.

- [ ] **Step 6: Run the browser suites for the evidence**

`ZAAF_E2E_EVIDENCE=1 ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake` from `apps/web-console`. New screenshots, at four widths: `halt-dialog`, `promote-dialog`, `rollback-dialog`, `policy-editor`, `skip-canary`, and `step-up-panel` (1440 only). Each of them is looked at by eye at 390 px before it is committed: nothing cut off, the confirm button reachable without sideways scrolling, the focus ring visible. Only the images of the new states and those that changed for a reason are committed.

- [ ] **Step 7: The evidence README and the manual accessibility pass**

In `docs/evidence/console-u3-managed/README.md`: change the title to "Evidence: managed console, U3m-a, U3m-b and U3m-c"; update the "What was run" command with the counts the run printed (tests, passed, skipped, screenshots per width) and the date and versions of that run; add the six names to the Files table (`halt-dialog`, `promote-dialog`, `rollback-dialog`, `policy-editor`, `skip-canary`, `step-up-panel` (1440 px only)); replace the paragraph "What the nodes scenario covered" with what the real stack now covers (the NACK halt, force promote, rollback, policy and role matrix scenarios, and one real `gatewayd` canary node, in `tests/e2e-managed/operations.spec.ts`, and the pytest scenarios of `test_real_operations.py` and `test_real_fleet.py`), and say what is still scripted (every node except one per document, the identity provider).

Replace the two lines that say the manual part of NFR-11 "has not been done" with the protocol below. The plan does not do the pass: it is a person's work, and nothing in the repository may say it was done until a person has done it.

```
## Manual accessibility pass (NFR-11): protocol and record

The automated checks (axe at four widths, the overflow measure, the keyboard paths of the dialogs in Playwright) do not
replace this. It is done once per release that changes a screen, by a person, and recorded here.

What to do, on the built console against the scripted fake stack (`pnpm test:e2e:managed-fake` starts it; or run
`scripts/managed-fake-stack.py` and open `http://127.0.0.1:8094`), signed in as an administrator:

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
```

(The table row says "not done yet" on purpose: that is the true state.)

- [ ] **Step 8: Check the documents against the code**

Read each new sentence against the code and say, in the commit message, which ones could not be checked. Run the repository's link and path checks if it has any (`grep -rn "U3m-c" docs python/managed-console/README.md apps/web-console/README.md` should show no sentence that still says U3m-c is future), and `git diff --check`.

- [ ] **Step 9: Commit**

`git add docs python/managed-console/README.md apps/web-console/README.md && git commit -m "docs: rollout operations and step-up in the managed console, and the protocol for the manual accessibility pass"`

---

### Task 17: CI wiring and the final check

Spec: §18 (CI), §21 U3m-c row, §24.

**Files:**
- Modify: `.github/workflows/managed-console.yml`

**Interfaces:**
- Consumes: the files of Tasks 4, 5, 13, 14, 15.
- Produces: a workflow that runs everything this plan added. CI runs on GitHub, but no CI result exists for the branch until it is pushed. The commands below are run by hand first; after the push, the actual result of each job (`server`, `fake-e2e`, `real-stack`) is recorded in the pull request.

- [ ] **Step 1: Edit the workflow**

1. Job `real-stack`, step "Real-stack tests (control plane behind the console server)": change the command to

```yaml
        run: .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py tests/test_real_fleet.py tests/test_real_operations.py
```

(the three files skip themselves unless `ZAAF_MANAGED_REAL=1`, which the step sets; the console-server job `server` collects them and skips them, so `pytest -q` there needs no change). The step already has the control plane's lock installed, which brings gRPC and the generated protocol classes; the new node tests need nothing else. If `tests/real_fleet.py` needs a package that `requirements.lock` of the control plane does not carry, add it to the lock in the control plane's own change, not here.

2. Job `real-stack`: raise `timeout-minutes` from 60 to 75 (one real node, a distributor and about thirty more real-stack tests; measure the first run and set the number to twice what it took).

3. Job `fake-e2e`: raise `timeout-minutes` from 30 to 45 (about 85 more tests, one of them a 61-second wait). The step "Playwright (managed fake stack)" already runs every spec of the project, including `operations.spec.ts`; no new step. The step "Tests of the scripted fake control plane" already runs `scripts/test_managed_fake_stack.py`.

4. Job `real-stack`, step "Playwright (real stack smoke)": rename it "Playwright (real stack)". Its environment (`ZAAF_E2E_MANAGED`, the PostgreSQL DSN and `ZAAF_GATEWAYD`) already covers the new spec, which the config picks up through its `testDir`.
5. Both Playwright steps keep `CI: "true"` (no retries in the real-stack config: its scenarios are serial and a retry would start from test 1).

6. No path filter changes: `python/managed-console/**` and `apps/web-console/**` already trigger the workflow.

Validate the YAML by loading it (`python3 -c "import yaml,sys; yaml.safe_load(open('.github/workflows/managed-console.yml'))"`) and, if `actionlint` is installed, run it. Do not report a CI result before a run exists.

- [ ] **Step 2: Run everything by hand and record what ran**

From the repository root, in this order. Each line says what a pass looks like; what is recorded is the real result (or "not run: reason"), never an expectation.

```sh
cd python/managed-console && .venv/bin/python -W error -m pytest -q                                   # server unit tests; the real ones skip
ZAAF_MANAGED_REAL=1 PG_BIN=... ZAAF_GATEWAYD=... .venv/bin/python -W error -m pytest -q tests/test_real_control_plane.py tests/test_real_fleet.py tests/test_real_operations.py
cd ../../apps/web-console && pnpm typecheck && pnpm lint && pnpm test && pnpm check:chunks         # Vitest, types, lint, bundle budget
../../python/managed-console/.venv/bin/python -m pytest -q -p no:cacheprovider scripts/test_managed_fake_stack.py
ZAAF_E2E_MANAGED_FAKE=1 pnpm test:e2e:managed-fake                                                  # four widths
ZAAF_E2E_MANAGED=1 PG_BIN=... ZAAF_GATEWAYD=... pnpm test:e2e:managed                               # the real stack, one real node
```

`pnpm check:chunks` matters here: the new components go into the managed chunk, and the main chunk budget (790 kB) must still hold. If the managed chunk grew a lot, say so in the report.

- [ ] **Step 3: Check the result against the spec**

Each of these is checked against the spec, the code and the tests, naming the test that proves it:

| Spec | What to confirm | Where |
|---|---|---|
| §21 U3m-c | Rollback, immediate publish, halt, promote, policy edit, step-up, E2E on a canary | Tasks 3 to 5, 9 to 15 |
| D5 | The IdP is asked for `prompt=login&max_age=0`; `auth_time` at most 60 s; `sub` equal; the window; four operations behind it; halt not | `test_app.py`, `test_forward.py`, `operations.spec.ts` (`idpQueries`) |
| D12 | "Skip canary" and "Force promote" need the typed set name | Tasks 9, 12, 14 |
| D13 | `reset_draft` is unchecked and sends the draft version | Tasks 5, 10, 14 |
| §9 | Every operation has a reconciliation for "no answer" and each is tested | Task 8 and the lost-answer tests of Tasks 9 to 12, 14 |
| §7 | Disabled with the reason for each role | Tasks 9 to 12, 14, 15 |
| §15 | Axe at four widths on every new state; the manual pass has a protocol and is not claimed | Tasks 14, 16 |
| §24 | Done criteria: nothing claims a node runs a revision without the fleet reading; no write retried; the evidence and documents match | all |
| R2, R4 | Both said plainly in the README | Task 16 |

If anything on this list fails, add a task to the plan instead of closing it.

- [ ] **Step 4: Commit**

`git add .github/workflows/managed-console.yml && git commit -m "ci: run the fleet and operation tests and give the browser jobs the time they need"`

---

## What this plan could not verify

This is a plan: nothing in it was compiled, type-checked, linted or run, and no test was executed. All code blocks are unexecuted. The tests are written to fail first for the reason given in each task, but a typing slip or a wrong helper name is likely somewhere in about forty files of new code, and the first run will find them. What was read and what was not:

- **Read for this plan (so the contracts are known):** the spec; the control plane's routes for halt, promote, rollback and policy with their status codes, headers and audit rows; `plan.create` (an empty cohort makes an immediate, promoted rollout); the distributor monitor's actor and `automatic` flag; the console server's `forward.py`, `app.py`, `sessions.py`, `oidc.py`, `settings.py`; the U3m-b plan and branch at commit `5464f4d` (the SPA modules and tests this plan extends); the existing fake stack, its tests and both browser configurations; the CI workflow.
- **The identity provider.** Whether the real provider returns `auth_time` for `prompt=login`, honours `max_age=0` and signs the same `sub` after a re-login is not known (R4). Only the fake issuer is tested. The first real use needs a try against the provider the owner runs.
- **The manual accessibility pass (NFR-11)** is a person's work and is not done. Task 16 writes the protocol and an empty record. Screen-reader announcements (one announcement after a halt, none every 5 seconds) are designed and unit-tested, not heard.
- **CI.** No run of the changed workflow exists until the branch is pushed. The timeouts (45 and 75 minutes) are estimates until then, and `real_fleet.py` needs `grpcio`, which is assumed to be in the control plane's lock file (check with `grep -i grpcio python/control-plane/requirements.lock` before Task 4 starts).
- **Shapes of the real control plane's answers and console routes that the real-stack tests assume:** `item["active"]["generation"]`, `last_result.status` and `halt_reason` of the nodes and rollout answers, `/api/managed/audit` with `set_id`, `action` and `result` filters, `/api/managed/sets/{id}/revisions`, and `/api/managed/sets/{id}/rollouts/{id}`. They follow the control plane source that was read, and the first run settles them.
- **Names in existing files that were assumed.** `LOGIN_BURST` semantics in the rate-limit test of Task 2, the `ManagedRoot` test fixtures used by the step-up notice test, `fakeManagedApi` helpers (`rolloutDetail`, `policy`, `draftRead`, `revision`, `publishedRevision`) and `fakeSessionValue` options used by Tasks 9 to 12, the exact text of the existing rollout explanations and of the heading after a publish (Task 14 assumes `Published`), `humanDuration` output (`1 min 30 s`), and the console's API paths for audit and revisions in the real-stack spec (Task 15). Each is a one-line fix when the first run says so; none changes the design.
- **The real node.** `RealNode` and `node_document` (Task 4) must produce a document that the example `gatewayd` configuration accepts and applies; this is modelled on the control plane's own integration harness, not run. One document has one listener port, so a second real node in the same set is not possible; the plan uses one.
- **Timing.** The 61-second wait of the stale step-up test, the 90-second wait for a real node to apply and the 3-second reconciliation gap are chosen, not measured. The workflow time limits (45 and 75 minutes) are estimates.
- **Layout at 390 px** of the new dialogs (typed confirmation, the draft box with its help text, the policy form) is checked only by the overflow measure and axe; whether it looks right is a person's look (Task 16, Step 6).
- **`LOGIN_BURST` and the step-up rate limit.** The step-up route shares the sign-in limit. Whether that is the right limit for a person who retries after a failed step-up is a judgement, not a measurement.

## Spec conflicts and decisions for the owner

Each item says what the plan did and what it recommends. The owner decides; the plan changes only the task named.

1. **How the step-up callback finds the session (Task 2).** The spec says the callback "accepts it only for a session whose `sub` matches". The session cookie is `SameSite=Strict` and is not sent on the redirect back from the provider, so a callback cannot read it. The plan stores the session id in the pending login state when the step-up starts. Recommendation: keep it; the alternative (a `Lax` session cookie) weakens the cookie for every request.
2. **A step-up result is a redirect with `?stepup=<code>`, not "a fixed error" page (Task 2, 7).** The spec says a mismatch "shows a fixed error". The plan returns to the page the person was on and shows a fixed sentence for the code, so the person keeps their place and their unsaved edits. Recommendation: keep it. An unknown `state` still goes to the sign-in page with a fixed error.
3. **The tokens of a step-up are not applied (Task 2).** Only `stepped_up_at` changes. Recommendation: keep it; replacing the tokens would add a way to change the session's identity in the middle of a session.
4. **`step_up_until` is the end of the session when step-up is off (Task 1).** Otherwise the SPA would ask for a step-up the server never requires. Recommendation: keep it.
5. **`step_up_required` is answered before the control plane's role check (Task 3).** A publisher with an old session who sends an immediate publish is told to step up, then refused by the control plane. The SPA disables the control for roles that cannot use it. Recommendation: keep it (it is cheaper and reveals nothing), or move the check after the role check by asking the control plane first, which costs a forwarded request per refusal.
6. **Step-up only for `rollout.mode` `immediate`; an explicit `{"rollout":{"mode":"canary"}}` is allowed without (Task 3).** The spec lists "publish with `rollout.mode = immediate`". Recommendation: keep it. Refusing every `rollout` key, as U3m-b did, would block a request the control plane accepts and that is safe.
7. **Halt and promote bodies must be `{}` (Task 3).** The control plane ignores the body. Recommendation: keep it; the console is the place to refuse anything a person did not intend to send.
8. **A real canary node uses a trimmed `real_fleet.py`, not the control plane's integration harness (Task 4).** One real `gatewayd` node per document, the rest scripted. Recommendation: keep it; importing the harness would pull in fixtures and a clashing module and would not give the console a distributor.
9. **Rollback has the step-up but no typed confirmation (Task 10).** The spec asks for typed confirmation only for "Skip canary" and "Force promote". A rollback goes to every node at once like "Skip canary" does. The owner is asked to confirm the omission on purpose, because a rollback reaches every node at once just as "Skip canary" does. Recommendation: keep the plan's version (D13 asks for a plain dialog, and a rollback can be undone by another rollback); if the owner wants it, the change is the same `TypedConfirm` as in Task 9, about twenty lines and two tests.
10. **"New deployment set" stays in U3m-b (Task 16).** `docs/IMPLEMENTATION_PLAN.md` once listed it under U3m-c. Recommendation: keep it in U3m-b, where the spec puts it and where it was built.
11. **Halted rollouts are polled every 5 seconds without end (Task 9).** Because an administrator can still promote a halted rollout, and another administrator may do it. A tab left open on a halted rollout keeps reading, but the poll mark keeps it from extending the session. Recommendation: keep it; slow it (for example to 30 seconds after ten minutes) only if the control plane's read rate becomes a problem.
12. **The manual accessibility pass is not done by this plan (Task 16).** It writes the protocol and an empty record and says "not done". Recommendation: have a person do it before the release is tagged; do not tag v0.3 as accessibility-verified until then.
13. **The console's step-up does not stop a stolen access token (R2).** It protects a left-open or borrowed browser session only; the README and OPERATIONS say so. Recommendation: keep the wording; if the owner wants more, the control plane itself would need to ask for a recent authentication, which is a change to the control plane and out of scope here.
14. **A rollback to the same content with a changed staleness limit succeeds (control-plane rule).** The 409 `no_changes` applies only when the content and the limit are both equal, as decided earlier; the dialog says "same content" but does not block it. Recommendation: keep it; the control plane decides.
15. **One 20-second deadline for all four new writes (Task 3).** The spec names validate, publish and rollback. Halt, promote and the policy write take the same set lock, so they wait as long. Recommendation: keep it.
16. **The revision list shows the Roll back button to administrators only, with one sentence for the others (Task 10).** Per-row disabled buttons for every role would add a button to every row of a long list for the roles that cannot use it; the revision page itself shows a disabled button with the reason. Recommendation: keep it; the spec's "disabled with the reason" is met on the revision page and by the sentence.
17. **The audit link goes to the Activity page, not to one row (Task 9).** The rollout detail carries no audit row id. Recommendation: keep it; linking to a row would need the console to search the audit log by request id.
18. **The real-stack scratch sets grow from 8 to 40 (Task 4).** Every scenario that changes a set needs one of its own and each real stack is built once per module or run; 39 usable sets cover the roughly 17 that `test_real_operations.py` takes with room to grow. Recommendation: keep it; the cost is 32 more role mappings in the test role file, and a larger cap is cheaper than a test module that fails on its 16th set.
19. **The session id is not rotated by a step-up (Task 2).** A step-up keeps the session id, and the CSRF token. Recommendation: keep it; rotation would end the session in other tabs of the same browser and the step-up does not change who is signed in.
20. **The stale-step-up browser test waits 61 seconds, at 1440 px only, against a second fake console (Task 13, 14).** The configuration allows no window under 60 seconds and the console's clock cannot be moved from a browser test, so the test waits in real time; the second console (port 8098, window 60 s) keeps that short window away from every other test, which uses the ordinary console with the default 600 s. Recommendation: keep it; the clock cases are covered in milliseconds by the unit tests of Tasks 1 to 3. The alternative, a test-only endpoint that moves the console's clock, would put test code into the server.
21. **Dialogs send against the version they were opened on (Tasks 9, 14).** Halt and Force promote capture the rollout's version and state when the dialog opens and send that version as `If-Match`. If the page's poll reads something newer while the dialog is open, the dialog stays, says the rollout changed and turns Confirm off until the person reads again. Without this, a poll between opening and confirming would send a newer version the person never looked at. Recommendation: keep it.
22. **Whether the step-up also requires `auth_time` to be later than the moment the step-up started (Task 2).** The plan checks only the age (at most 60 s, at most 30 s in the future). An identity provider that ignores `prompt=login` and returns an old `auth_time` is caught by the 60 s limit; one that returns a recent but earlier `auth_time` is not. Requiring `auth_time >= started_at - 30 s` closes that, at the cost of failing step-ups for a provider whose clock is slow (R4). Recommendation: do not add it now; add it if the real provider turns out to ignore `prompt=login`.
23. **What is recorded as the CI result (Task 17).** CI runs on GitHub. The plan records no result until the branch is pushed, then the real result of `server`, `fake-e2e` and `real-stack` in the pull request, and treats the workflow timeouts (45 and 75 minutes) as estimates until a run exists. Recommendation: keep it, and set the timeouts to about twice the first measured run.
24. **Where the focus goes when the control that opened a dialog is gone (Tasks 9, 11).** After a halt or a promotion the trigger becomes a different, disabled control, and after a policy save the form is gone. The plan moves the focus to the group of actions (rollout) or to the sentence that says what happened (policy), and tests it. Whether react-aria restores focus by itself for a controlled dialog is not verified. Recommendation: keep the explicit fallback; it costs a `tabIndex={-1}` and one effect.
25. **The words for an unknown outcome of halt, promote, rollback and policy (Task 8).** After two reads 3 seconds apart the copy says "No halt was seen" (and likewise for the others), not "nothing was halted", and tells the person to read again before trying again, because a request still in flight at the control plane could land later. A retry cannot double-apply (the `If-Match` fails), but the stronger wording would claim more than two reads show. Rollback reads the newest three revisions, so a rollback that landed before another person's publish is still found. Recommendation: keep it.
26. **A sign-in counts as a step-up only when the person really authenticated (Tasks 1, 2, 3).** The spec said a sign-in always counts. An identity provider that reuses its own single sign-on session then gave an unattended browser a fresh step-up without a password. Now the login callback stamps the step-up clock only when the ID token's `auth_time` is at most 60 s old, at most 30 s ahead and not earlier than 30 s before the sign-in request started (the age rule is the step-up callback's; the last condition, `auth_time >= pending.created_at - 30`, is for sign-in only because a person authenticates after the request began); with no usable `auth_time` (missing, not an integer, a boolean, old or in the future) the person is signed in and the clock stays at zero, so `step_up_until` lies in the past and the first dangerous action asks for a step-up. Decided by the owner on 2026-12-24 with the recommendation. The spec's D5 says so.
