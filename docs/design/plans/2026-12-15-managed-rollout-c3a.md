# Control Plane C3a (managed rollout, rollback, set policy, inventory) Implementation Plan

**Goal:** Make a publish safe to send to a fleet: every publish opens a rollout whose canary nodes get the new revision first and whose other nodes follow automatically after a soak, or stay on the baseline when a canary refuses it; an admin can force or skip the canary, a publisher can halt it, and an admin's rollback republishes old content as a new generation to every node at once. A per-set policy holds the soak and an opt-in staleness limit that travels with each revision to the node. `/nodes` and `/rollouts` show each node's desired revision, the cohort and the fleet's generations.

**Architecture:** All of it is in the Python control plane (`python/control-plane/src/gateway_control/`). Migration `0003_rollout.sql` adds `set_policies`, `rollouts` (with a transition trigger and one open rollout per set), `node_identities.canary` and three `revisions` columns. `plan.py` holds the pure rules (cohort, desired revision per node, NACK classes, gate and soak). The Admin API gains `set_policy.py`, `rollouts.py`, rollout creation and the rollback route in `publish.py`, and the `/nodes` extensions in `nodes.py`. In the distributor, `plan_cache.py` replaces `snapshots.py` (a set's plan: the newest rollout with its target and baseline snapshots), each stream is offered its own node's desired snapshot, and `rollout_monitor.py` evaluates the gate and writes automatic halts, blocks and promotions. `control.proto` changes comments only, pinned by a descriptor hash.

**Tech Stack:** Python ≥ 3.12 with C1/C2's locked dependencies (`fastapi` 0.165.0, `pydantic` 2.14.4, `psycopg` 3.3.9 with `psycopg-pool` 3.3.3, `grpcio` 1.85.4, `protobuf` 7.36.2, `uvicorn` 0.55.0); PostgreSQL 17; the end-to-end tests use `tests/integration/requirements.txt` (`pytest` 9.2.0, `httpx` 0.29.0, `grpcio` 1.85.4, `cryptography` 50.0.2) and a release `gatewayd`; Rust 1.99.1 only to regenerate `gateway.control.v1.rs` (doc comments). No new dependency.

**Spec:** `docs/design/specs/2026-12-15-managed-rollout-c3-design.md` (commit 0f05420 on this branch). **Builds on:** `main` at 15317d5 (C1 and C2 merged). **Beside:** C3b (`docs/design/plans/2026-12-15-managed-rollout-c3b.md`, node side), which merges after this plan (spec §20).

## Global Constraints

Every task's requirements include this section. Values are exact.

**Scope (spec §1, §20, §21)**
- C3a content (spec §20): Migration 0003; `plan.py`; rollouts, policy, rollback and the `immediate` RBAC; `canary` registrations; `/nodes` and `/rollouts`; distributor plan, per-node offers and the rollout monitor; `max_stale_seconds` on revisions and snapshots with `managed_staleness`; proto comments and descriptor pin; C2 fixes L1, N-6. Tests: Python suite; `test_rollout.py` (all of 16.1 except the readiness-endpoint assertions, and 16.4). Ends with `python/control-plane/README.md`, TD §10, plan wording (K10, K11).
- C3b owns (not this plan): the node cache, offline restart, staleness enforcement on the node, the readiness endpoint, allowed roots, C2 fixes L3, L4, N-7, A20, the managed unit, the nightly workflow, the integration requirements lock, `test_cp_outage.py`, `test_cp_outage_30min.py`, `test_secret_bootstrap.py`, the readiness-endpoint assertions in `test_rollout.py`, `docs/runbooks/managed.md`, OPERATIONS, TD §8/§11/§22, the rest of §19 and the breakpoint commit `feat: harden managed rollout and offline behavior`.
- Out of scope (spec §21): control-plane secret bundles, API credentials and a secret store (E2); load-balancer integration and rolling updates of the binary, distributor HA and leader election, certificate pinning, revocation and EKU checks (E9); fleet-wide `/nodes` (U4); managed console screens (U3-managed, U4); environments and promotion (E7); metric-based canary verdicts and percentage waves; hot listener changes (V6 follow-up); snapshot signing.
- Proto: comment changes only; no field, number, name or type changes (spec §8).
- No secrets (spec §16.5, NFR-08): the C1 canary and a node private key never appear in distributor logs, node stderr, `/v1/status`, `/nodes`, `/rollouts`, `node_status`, `rollouts` or `audit_log`. Logs are JSON lines; no event carries a payload.
- C2 behaviour that stays: one snapshot in flight per stream, newest waiting only, `is_new` on `(epoch, generation)`; D3 temporary NACK codes `RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY` resent after 1 s doubling to 60 s; `connected` means `node_status.connected` and `last_seen_at` within 90 s.
- Add only the files a task names; never `git add -A`. Never push.

**The spec's rules, verbatim (spec §4–§9, §11, §12)**

#### 4. Rollout model

##### 4.1 States

| State | Meaning | Open |
|---|---|---|
| `canary` | Cohort nodes get the target; the others keep the baseline; the gate is evaluated. | yes |
| `blocked` | A cohort node NACKed the target with `RESTART_REQUIRED` (and no other permanent code). Waits for that node's restart. | yes |
| `halted` | A cohort node NACKed permanently, a cohort node is incompatible, or a publisher halted it. Held until a newer publish, a rollback or a forced promotion. | yes |
| `promoted` | Every node's desired revision is the target. Terminal. | no |
| `superseded` | A newer publish or rollback replaced it while open. Terminal. | no |

At most one rollout per set is open. Every revision has exactly one rollout, created in the publish or rollback transaction.

##### 4.2 Creation, cohort and supersede

In the publish or rollback transaction, after the set lock (§7.2):
1. **Open rollout.** Read the set's open rollout `FOR UPDATE`, if any.
2. **Baseline.** The `target_generation` of the newest `promoted` rollout of the set, or `NULL` when none was ever promoted.
3. **Cohort.** For a publish with mode `canary`: (nodes of the set with `canary = true`) ∪ (the open rollout's cohort), restricted to nodes registered in the set now. For mode `immediate` and for a rollback: empty.
4. **Effective mode and state.** A non-empty cohort gives mode `canary`, state `canary`. An empty cohort gives mode `immediate`, state `promoted` with `promoted_by` = the actor. So a set with no canary node rolls out at once.
5. **Supersede.** The open rollout, if any, becomes `superseded` (`ended_at = now()`, version + 1). Its id goes into the new audit row as `superseded_rollout_id`.
6. Insert the rollout with the set policy's `canary_soak_seconds` as its `soak_seconds`.

The cohort never changes after creation. A `canary` flag changed during an open rollout applies to the next rollout. A cohort node whose registration is deleted leaves the gate (§4.4).

##### 4.3 Transitions

| From | To | Trigger | Actor and audit |
|---|---|---|---|
| `canary` | `blocked` | A cohort node's result for the target is a NACK whose codes are all in {`RESTART_REQUIRED`, `RELOAD_BUSY`, `PREPARE_TIMEOUT`, `NOT_READY`} and include `RESTART_REQUIRED`. | `system:distributor`; log `rollout_state` only. |
| `blocked` | `canary` | No cohort node's latest result for the target is such a NACK (the restarted node ACKed it). | `system:distributor`; log only. |
| `canary`, `blocked` | `halted` | A cohort node's result for the target is a NACK with any code outside that set (a permanent NACK; `RESTART_REQUIRED` together with any other permanent code counts as permanent), or a cohort node is `incompatible` for the target. | `system:distributor`; audit `rollout.halt` (`automatic: true`, `node_id`, `error_codes`). |
| `canary`, `blocked` | `halted` | The cohort was not empty at creation and no member is registered any more (every cohort node was deleted or replaced): halt reason `COHORT_LOST`. | `system:distributor`; audit `rollout.halt` (`automatic: true`, `error_codes: ["COHORT_LOST"]`, no `node_id`). |
| `canary`, `blocked` | `halted` | `POST …/halt`. | The publisher; audit `rollout.halt`. |
| `canary` | `promoted` | The gate (§4.4) has held for `soak_seconds`. | `system:distributor`; audit `rollout.promote` (`automatic: true`). |
| `canary`, `blocked`, `halted` | `promoted` | `POST …/promote` (forced). | The admin; audit `rollout.promote` (`forced: true`). |
| any open | `superseded` | A newer publish or rollback (§4.2). | Recorded on the new publish or rollback audit row. |

A NACK whose codes are all temporary changes no state: C2's D3 retry runs. `halted` never returns to `canary`. Nothing is reverted automatically: cohort nodes that ACKed keep the target; cohort nodes that NACKed keep what they ran.

##### 4.4 Gate and soak

**Cohort members** are the frozen cohort ∩ nodes currently registered in the set. **The gate holds** when every member is connected (C2's rule: `node_status.connected` and `last_seen_at` within 90 s) and its active revision equals `(current epoch, target generation, target content_sha256)`. A rollout whose cohort was empty at creation is never evaluated (it is created `promoted`, §4.2). A rollout whose cohort was not empty but has **no member left** does not hold the gate trivially: no canary ran the target, so the monitor halts it with reason `COHORT_LOST` (an automatic halt by `system:distributor`, audited like the others) instead of promoting it after the soak; an operator can force-promote it or publish again. The decision is in `plan.evaluate`, which takes the frozen cohort's size (final review I3, owner decision 2026-12-16).

`rollouts.gate_since` is the time the gate last became true, `NULL` while it is false. A cohort node that disconnects, NACKs, or changes its active revision (a fence's new epoch included) sets it back to `NULL`; its next ACK of the target restarts the soak. The distributor promotes when `now − gate_since ≥ soak_seconds`. The distributor's own startup sets `gate_since = NULL` on every open rollout, because it marks every node disconnected (C2 §7.1), so the soak restarts after a distributor restart.

**When it is evaluated.** On every `ApplyResult` from a cohort node, on every stream accept and close of a cohort node, after each outbox pass (fences reach the plan there), and every 5 s for every rollout in `canary` or `blocked`. **Bounds:** promotion happens at most 5 s after the soak ended; each transition writes `pg_notify('gateway_control_outbox', set_id)` in its transaction, so nodes receive the new desired revision within C2's bounds (≤ 2 s with NOTIFY, ≤ 7 s without).

The monitor takes the time from an injected clock (`time.time` in production), so unit tests drive the 300 s soak without waiting.

##### 4.5 Desired revision per node

`plan.desired(plan, node_id)`, a pure function. With R the set's newest rollout:

1. No rollout (the set was never published) → none.
2. R `promoted` → R's target.
3. R open and `node_id` in R's cohort → R's target.
4. R open, node not in the cohort → R's baseline, or none when the baseline is `NULL` (a first publish with canaries: the node stays without a listener until promotion).

`superseded` is never the newest rollout. The epoch is the set's current epoch for every desired revision; a fence resends each node its own desired revision under the new epoch. A node's desired generation never decreases: the baseline only rises, and a node that may have received a target stays in every later open cohort (§4.2 step 3).

#### 5. Rollback

`POST /api/v1/deployment-sets/{id}/rollback`, role admin (it skips the canary, as `immediate` does), `If-Match: "<current generation>"`. Body (strict JSON integers, `extra="forbid"`):

| Field | Rule |
|---|---|
| `generation` | Required; 1 ≤ g. The revision whose content is republished. |
| `reset_draft` | Optional, default `false`. |
| `draft_version` | Required when `reset_draft` is true (the draft version the caller reviewed), forbidden otherwise; 422 `request_invalid` with a pointer when the rule is broken. |

**Steps.**
1. Read revision g (404 `revision_not_found`).
2. **Re-validate.** Look up `validations(set, g's content_sha256, running gatewayd version)`. When there is no row, run C1's validator on g's document (the same 4-slot limit and 5 s deadline; 503 `validator_busy`, 502/504 `gatewayd_*` as in `validate.py`) and upsert the row. When the row, found or new, is invalid, answer 422 `revision_invalid` with its `errors[]` (≤ 200) and write an audit row with result `invalid`.
3. One transaction, as publish: `READ COMMITTED`, `lock_timeout` 5 s (503 `set_busy`), set lock; `If-Match` against the current generation (412 `generation_conflict`); the validation row must still be valid for the running version (409 `not_validated` otherwise, a race with a re-validation); g's content equal to the newest revision's **and** the current policy's `max_stale_seconds` equal to the newest revision's stored limit gives 409 `no_changes`; a different limit makes it a change (the new generation carries the new limit; final review I2, owner decision 2026-12-16).
4. With `reset_draft`: compare-and-set the draft to g's bytes at `draft_version` (412 `version_conflict` with the draft's ETag when it moved).
5. Insert revision g′ = current + 1 with g's document and sha, `kind = 'rollback'`, `rollback_of = g`, `draft_version` copied from revision g, `max_stale_seconds` from the current set policy (not from g).
6. Create its rollout: mode `immediate`, state `promoted`, empty cohort, superseding any open rollout (§4.2). Every node's desired revision becomes g′ at once; the canary is not used.
7. Audit `revision.rollback` (details `generation` g′, `rollback_of` g, `content_sha256`, `rollout_id`, `superseded_rollout_id`, `reset_draft`, `draft_version` when reset). Outbox row and NOTIFY as publish.

**Response** 201, `Location` and `ETag` of g′, body `revision_json(g′)` plus `rollout{id, mode, state}` and `draft_differs` (true when the draft's content sha differs from g's after the call). Generations stay gapless and increasing (ADR-005, FR-15).

#### 6. Data model: `0003_rollout.sql`

C3 adds tables and columns; no C1 or C2 column changes meaning. The C1 runner and checksum rule apply. `serve` and `distributor` require schema version 3.

| Object | Definition |
|---|---|
| `set_policies` (new) | `set_id uuid` PK, FK to `deployment_sets`; `canary_soak_seconds integer NOT NULL DEFAULT 300 CHECK (0..86400)`; `max_stale_seconds bigint NULL CHECK (NULL OR 1800..31536000)`; `version bigint NOT NULL DEFAULT 0` (ETag); `updated_by text NULL`; `updated_at timestamptz`. Backfilled for existing sets; an `AFTER INSERT` trigger on `deployment_sets` inserts the default row (as `set_epochs`); `DELETE` and `TRUNCATE` rejected. |
| `node_identities.canary` (new column) | `boolean NOT NULL DEFAULT false`. |
| `revisions.kind` (new column) | `text NOT NULL DEFAULT 'publish' CHECK (kind IN ('publish','rollback'))`. |
| `revisions.rollback_of` (new column) | `bigint NULL`; `CHECK ((kind = 'rollback') = (rollback_of IS NOT NULL))`, `CHECK (rollback_of < generation)`, FK `(set_id, rollback_of)` to `revisions`. |
| `revisions.max_stale_seconds` (new column) | `bigint NULL CHECK (NULL OR 1800..31536000)`; copied from the policy at insert. Outside `content_sha256`; immutable with the row (the C1 append-only trigger stays). |
| `rollouts` (new) | `id uuid` PK (`gen_random_uuid()`); `set_id uuid NOT NULL`; `target_generation bigint NOT NULL`, FK `(set_id, target_generation)` to `revisions`, `UNIQUE (set_id, target_generation)`; `baseline_generation bigint NULL`, FK to `revisions`, `CHECK (baseline_generation < target_generation)`; `mode text CHECK IN ('canary','immediate')`; `state text CHECK IN ('canary','blocked','halted','promoted','superseded')`; `cohort text[] NOT NULL DEFAULT '{}'` (`CHECK ((mode = 'canary') = (cardinality(cohort) > 0))`); `soak_seconds integer NOT NULL`; `gate_since timestamptz NULL`; `version bigint NOT NULL DEFAULT 1` (ETag); `halt_reason jsonb NULL` (array ≤ 200 of `{node_id, code, pointer}`, never a message); `created_by text`, `created_at`, `promoted_by text NULL`, `promoted_at NULL`, `halted_by text NULL`, `ended_at NULL`. Partial unique index `rollouts_one_open ON rollouts (set_id) WHERE state IN ('canary','blocked','halted')`. A `BEFORE UPDATE` trigger rejects changes to `id`, `set_id`, `target_generation`, `baseline_generation`, `mode`, `cohort`, `soak_seconds`, `created_*`; allows only the transitions of §4.3; requires `version = OLD.version + 1` on a state change and unchanged otherwise (a `gate_since` update does not move the ETag). `DELETE` and `TRUNCATE` rejected. |
| Backfill | For every set with a revision: one rollout, target = its newest generation, baseline `NULL`, mode `immediate`, state `promoted`, empty cohort, `soak_seconds` 300, `created_by` and `promoted_by` = `system:migration`, `promoted_at` and `ended_at` = the migration time. Existing revisions get `kind = 'publish'`. |

`node_status` keeps its columns (§11). A database restore restores rollouts with their revisions (the FKs keep them consistent); C2's fence procedure is unchanged.

#### 7. Admin API (`/api/v1`), RBAC and audit

##### 7.1 Endpoints

| Method and path | Role | Notes |
|---|---|---|
| `POST /deployment-sets/{id}/publish` | publisher; `rollout.mode = "immediate"` needs admin | Body gains optional `rollout: {mode: "canary" \| "immediate"}` (default `canary`). §7.2. |
| `POST /deployment-sets/{id}/rollback` | admin | §5. |
| `GET /deployment-sets/{id}/revisions[/{generation}]` | viewer | Items gain `kind`, `rollback_of`, `max_stale_seconds`. |
| `GET /deployment-sets/{id}/rollouts?before=&limit=` | viewer | Newest first by `target_generation`; `limit` default 50, max 200; `next_before`. Items: `id, state, mode, target_generation, baseline_generation, cohort_size, created_by, created_at, promoted_at, ended_at`. |
| `GET /deployment-sets/{id}/rollouts/{rollout_id}` | viewer | §7.3. `ETag: "<version>"`. Unknown id, or a rollout of another set, 404 `rollout_not_found`. |
| `POST /deployment-sets/{id}/rollouts/{rollout_id}/promote` | admin | Forced promotion. `If-Match` rollout version (412 `version_conflict`, 428 when absent). From `canary`, `blocked` or `halted`; otherwise 409 `rollout_not_open`. 200 with the rollout. |
| `POST /deployment-sets/{id}/rollouts/{rollout_id}/halt` | publisher | `If-Match` rollout version. From `canary` or `blocked`; otherwise 409 `rollout_not_open`. 200 with the rollout. |
| `GET /deployment-sets/{id}/policy` | viewer | `{set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at}`; `ETag: "<version>"`. |
| `PUT /deployment-sets/{id}/policy` | admin on the set | `If-Match` policy version. Body `{canary_soak_seconds, max_stale_seconds}`, both required (`null` = no limit). Out-of-range values 422 `request_invalid` with a pointer. Takes effect at the next publish or rollback. |
| `POST /node-identities` | global admin (C2 OD1) | Body gains optional `canary` (default `false`). |
| `PUT /node-identities/{node_id}` | admin on its set | Body gains optional `canary`; omitted means unchanged. |
| `GET /node-identities[/{node_id}]` | as C2 | Items gain `canary`. |
| `GET /deployment-sets/{id}/nodes` | viewer | Extended, §11. |

Promote and halt lock only the rollout row (`SELECT … FOR UPDATE`, `lock_timeout` 5 s, 503 `set_busy` on timeout); publish and rollback lock the set row, then the open rollout row; the distributor locks only the rollout row. The lock order is fixed, so these never deadlock. Each transition writes `pg_notify('gateway_control_outbox', set_id)` in its transaction.

##### 7.2 Publish response

Still 201 with C1's `Location`, `ETag` and `revision_json` (K7). The body adds `kind`, `rollback_of` (`null`), `max_stale_seconds` and `rollout: {id, mode, state, cohort_size, soak_seconds}`. A non-admin asking `immediate` gets 403 `forbidden` with `required_role: "admin"`, audited.

##### 7.3 Rollout detail

`{id, set_id, state, mode, version, target{generation, content_sha256, kind, rollback_of}, baseline{generation, content_sha256} | null, soak_seconds, gate_since, promote_after (gate_since + soak, or null), created_by, created_at, promoted_by, promoted_at, halted_by, ended_at, halt_reason[], cohort[], counts}`.
- `cohort[]`: each frozen cohort node ordered by `node_id`: `node_id`, `registered`, `connected`, `active{epoch, generation, content_sha256} | null`, `on_target`, `last_result{status, epoch, generation, at, errors[]} | null` (C2's shape).
- `counts`: over the set's registered nodes: `on_target`, `on_baseline`, `other`, `none` (no active revision).

##### 7.4 Audit

New actions: `revision.rollback`, `rollout.promote`, `rollout.halt`, `deployment_set.policy_update`. `revision.publish`, `node_identity.create` and `node_identity.update` gain details. `DETAIL_KEYS` in `audit.py` gains `rollout_id`, `rollout_mode`, `superseded_rollout_id`, `rollback_of`, `reset_draft`, `forced`, `automatic`, `state`, `previous_state`, `canary`, `canary_soak_seconds`, `max_stale_seconds`. Rows written by the distributor use actor `system:distributor`, role `NULL`, a fresh `request_id` (uuid4) and result `ok`. `rollout.halt` written by the distributor carries the first offending `node_id` (in id order) and up to 20 `error_codes`. `blocked` and its return to `canary` are logged, not audited.

#### 8. Protocol and proto changes

**No field changes.** Rollout is decided in the control plane; a node only ever sees "your snapshot". Field use differs from C2 (§5.1 of C2) in two places:
- `Snapshot.max_stale_seconds`: the revision's `max_stale_seconds`, or 0 when `NULL`.
- `Snapshot.required_capabilities`: also `managed_staleness` when `max_stale_seconds > 0`.

**Comment changes** in `control.proto`:
- `Snapshot.secrets`: "Unused until E2 (control-plane secret bundles). Nodes NACK a non-empty list with SECRETS_UNSUPPORTED. Listener and upstream TLS material is operator-mounted files named in the payload."
- `Snapshot.max_stale_seconds`: "Staleness limit of this revision, stored with it at publish time and outside payload_sha256. 0 (the default): no limit, a disconnected node keeps serving its active config. N > 0 (at least 1800): N seconds after the last message the node received from the control plane, it answers 503 config_stale and reports not ready, until a message arrives."
- `SecretMaterial`: "Reserved for E2; never sent before it."

**Descriptor pin** (C2 review A14): `python/control-plane/tests/test_proto.py` asserts the SHA-256 of `control_pb2.DESCRIPTOR.serialized_pb`, which excludes comments, against a constant. A field change fails CI until the constant is updated on purpose.

#### 9. Distributor

**Plan instead of newest snapshot (K6).** `distributor/plan_cache.py` loads a `SetPlan` per set: `epoch`, the newest rollout (`id`, `version`, `state`, `cohort`), its target `SetSnapshot` and its baseline `SetSnapshot` (or none), each read from `revisions` and digest-checked as in C2. At most two documents per set are held. The plan key is `(epoch, rollout_id, rollout_version, target_generation, target_sha256)`; C2's `current_keys` and `_reconcile` compare this key instead of `(epoch, newest generation, sha)`. `SetSnapshot.message()` sets `max_stale_seconds` from the revision.

**Per-node offers.** `SessionRegistry.offer(plan)` offers each stream `plan.desired(node_id)`; none offers nothing. Hello uses `snapshot_for` → plan → desired. C2's rules stay: one in flight, newest waiting only, `is_new` on `(epoch, generation)`. `retract(plan)` cancels a stream's pending D3 retry when the retry's key differs from that node's new desired key.

**Rollout monitor** (`distributor/rollout_monitor.py`). Runs the evaluation of §4.3–§4.4 in one transaction per rollout (row lock, `plan.py` functions, state write, audit row, NOTIFY). It is called by `server.py` after each `StatusWriter.result`, `accepted` and `closed` for a cohort node, by the consumer after each pass, and by a 5 s ticker. Startup adds `UPDATE rollouts SET gate_since = NULL WHERE state IN ('canary','blocked')` after C2's `disconnect_all`.

**Status writes** (C2 §7.4) are unchanged, plus two fixes C3 picks up: `accepted` resets `compatibility` to `unknown` and `missing_capabilities` to `{}` (review N-6), and it inserts only when `(node_id, set_id)` is still registered, refusing the stream with `PERMISSION_DENIED node_not_registered` otherwise (review L1).

**Logs** (JSON lines, never a payload): `rollout_created{set_id, rollout_id, mode, state, target_generation, cohort_size}`, `rollout_state{rollout_id, from, to, reason}`, `rollout_gate{rollout_id, open}`, and C2's lines.

#### 11. `node_status`, `converged` and the inventory

`node_status` is unchanged in shape; its meaning is unchanged except that `last_sent_*` now records the node's own desired revision.

**`GET /deployment-sets/{id}/nodes`** (one `REPEATABLE READ READ ONLY` transaction, as C2):
- `desired` keeps C2's meaning, the set's newest revision `{set_id, epoch, generation, content_sha256}` (the rollout target).
- New top-level `rollout{id, state, mode, target_generation, baseline_generation} | null` for the newest rollout.
- `summary` gains `cohort` (open-rollout cohort members) and `generations[]`: `{epoch, generation, nodes}` over registered nodes by active revision, with `epoch` and `generation` `null` for nodes with none, ordered by generation descending, nulls last.
- `converged` in the summary counts nodes converged per the new item rule.
- Each item gains:
  - `canary` (the registration flag);
  - `cohort` (in the open rollout's cohort);
  - `desired{epoch, generation, content_sha256} | null` from `plan.desired`;
  - `stale_after`: for a disconnected node whose active revision has a limit, `max(last_seen_at, disconnected_at) + max_stale_seconds` (an estimate: the node's own `stale_at_ms` is authoritative); otherwise `null`.

**`converged`** is true when `active` equals the node's own `desired`; a node whose `desired` is `null` is not converged. During a canary a default node on the baseline is converged; the set reaches `converged == registered` only after promotion.

#### 12. Error codes

| Where | New codes |
|---|---|
| Admin API problems | 404 `rollout_not_found`; 409 `rollout_not_open`; 422 `revision_invalid` (rollback content fails validation, with `errors[]`). Reused: 404 `revision_not_found`, 409 `no_changes`, 409 `not_validated`, 412 `generation_conflict`, 412 `version_conflict` (draft, rollout, policy), 428 `precondition_required`, 403 `forbidden`, 503 `set_busy`, 503 `validator_busy`. |
| NACK (`ApplyError.code`) | `PATH_NOT_ALLOWED`. `CAPABILITY_MISSING` now also covers `managed_staleness`. |
| Traffic response | 503 `config_stale`. |
| Readiness reason | `snapshot_stale`. |
| Startup | exit 1 `CACHE_DIRECTORY_INVALID`; exit 3 `HEALTH_ENDPOINT_UNAVAILABLE`; exit 1 `BOOTSTRAP_INVALID` for new bootstrap fields. |
| Rollout `halt_reason` | Node NACK codes, `CAPABILITY_MISSING` for an incompatible cohort node, `COHORT_LOST` and `MANUAL_HALT` (both with `node_id` null). |

## Plan decisions beyond the spec text

1. **Materialised while planning.** Every change below was written and run on a clone of this branch at 0f05420, one commit per task: at every task state the whole Python suite passed with `-W error`, Task 8's `cargo fmt --check`, `clippy -D warnings` and `cargo test --workspace` were clean, and the end-to-end files named in each task passed on macOS with PostgreSQL 17. Every Step 2 failure and Step 4 result below is the captured output of replaying this document's blocks onto a fresh checkout of 0f05420, and the replayed tree equals the one the code was written in.
2. **`plan_cache.py` replaces `snapshots.py` outright** (spec §3, §9): `SetSnapshot` moves into it unchanged apart from `max_stale_seconds`, so there is one module for what the distributor caches.
3. **The newest rollout is the one with the highest `target_generation`.** Generations are gapless and every revision has exactly one rollout, so this is the newest publish or rollback.
4. **The plan key is `(epoch, rollout id, rollout version, target generation, target sha)`** (spec §9), so a state change (version + 1) or a fence reaches the cache on the next pass with no outbox row.
5. **The monitor's incompatibility comes from the node's current Hello against the cached target's required capabilities**, not from `node_status.compatibility`, which a node outside the target never gets written; only a connected cohort node can be incompatible.
6. **The monitor is poked through the distributor's `retract` hook**, which the consumer calls once per changed set at the end of each pass (a new rollout, a fence, a restore), and by `poke_if_cohort` after a cohort node's accept, close and ApplyResult; pokes coalesce into one worker, plus the 5 s tick.
7. **A rollout row the monitor cannot lock within its `lock_timeout` is skipped**; the change holding it (promote, halt, publish) NOTIFYs, and the tick re-evaluates.
8. **`promoted_at` and `ended_at` use the database's `now()`; `gate_since` uses the monitor's injected clock**, which is what the soak is measured against.
9. **Promote and halt check in this order:** 403 (role, from `set_access`), 428/400 (`If-Match`), 404 `rollout_not_found` for a malformed id, 503 `set_busy` (row lock), 404 for an id unknown in this set, 412 `version_conflict`, 409 `rollout_not_open` with `state`.
10. **Log reasons for `rollout_state`:** `soak_elapsed`, `nack`, `capability_missing`, `cohort_lost`, `restart_required`, `restart_done` from the distributor; `forced` and `manual` from the API. `rollout_created` is logged by the API after commit.
11. **Halt reasons:** a NACK without codes gives one entry with `code: ""`; `CAPABILITY_MISSING`, `COHORT_LOST` and `MANUAL_HALT` have `pointer: ""` (and `COHORT_LOST` and `MANUAL_HALT` `node_id: null`).
12. **Audit details:** on a refused publish, `rollout_mode` is recorded only when the request asked for one; the `ok` row carries the effective mode. A rollback's row has no `rollout_mode` (always `immediate`), and its `draft_version` is the caller's when `reset_draft` is true. A rollback copies `draft_version` from revision g (spec §5 step 5).
13. **Rollback lives in `publish.py`** (K10) and imports `validate.py` inside the function, because `validate.py` imports `publish.py`.
14. **`draft_version` rule on rollback** is checked by hand after parsing: 422 `request_invalid` with code `draft_version_rule` and pointer `/draft_version`.
15. **The publish response's `rollout`** is `{id, mode, state, cohort_size, soak_seconds}` (§7.2); the rollback's is `{id, mode, state}` (§5).
16. **`counts` in the rollout detail compare against the set's current epoch**, as `converged` does.
17. **`stale_after`** is `max(last_seen_at, disconnected_at) + the active revision's max_stale_seconds`, only for a node that is not connected under the 90 s rule; otherwise `null`.
18. **`canary` on `PUT /node-identities/{id}`:** omitted means unchanged; `null` is 422. The create row always audits `canary`; the update row only when it was given.
19. **`reported_epoch` is not added to `/nodes`.** Spec §11 does not list it; C2's fence already reads it.
20. **`required_capabilities(document, *, max_stale_seconds=None)`** takes the limit as a keyword, so C2 callers stay valid.
21. **Test helpers:** `tests/conftest.py`'s `publish_document`, the new `add_rollout` and `restore_losing` keep `rollouts` consistent with `revisions`, since every revision must have a rollout.
22. **`tests/integration/control_plane.py` and `fake_node.GATEWAYD_CAPABILITIES` are not changed** here; C3b changes both (its Tasks 12 and 15), and leaving them alone avoids merge conflicts.
23. **C2's `test_mixed_capabilities`** now leaves `managed_staleness` out of the names it expects a capability-less node to miss, because a revision without a limit does not require it.
24. **E2E shape:** one real `gatewayd --managed` per test (one listener port per document on one host) plus fake nodes for the canary and the rest. The spec's "backend `ca_file` missing on the canary" and "SIGHUP the canary" become a fake canary that NACKs `ROUTE_INVALID` and a fake canary stream that closes; the real node is always a default node, so the traffic assertions are on it.
25. **Task 11 has no failing run:** it adds end-to-end coverage for Tasks 1–10 and no production code.
26. **Names.** The consumer's `snapshot_for` becomes `plan_for` (returns the `SetPlan`; the caller takes `.desired(node_id)`), C2's `load_current` becomes `load_plan` and `current_keys` becomes `plan_cache.plan_keys` returning `PlanKey`s; spec §9 still uses the C2 names.
27. **The monitor's clock is a `datetime` callable** (`utc_now`, injected as `clock=`), not `time.time`, because `gate_since` is a `timestamptz`.
28. **CI wording:** the `rust.yml`/`package.yml` comment becomes "The managed-mode files need PostgreSQL and run in control-plane.yml." C3b's own patches rewrite these same lines; its Task 15 already lists the merged result.
29. **Final-review decisions (owner, 2026-12-16), applied after Task 12.** (I2) Publish and rollback refuse `no_changes` only when the content AND the policy's `max_stale_seconds` equal the newest revision's; a different limit (set, changed, cleared with `PUT policy null`) produces a new generation with the new limit and the normal rollout, draft and outbox behaviour (`publish.unchanged`). (I3) `plan.evaluate` takes the frozen cohort's size (`cohort_size=`, keyword-only); a non-empty cohort with no registered member left halts with `COHORT_LOST` (`system:distributor`, audited with `automatic: true`, `error_codes: ["COHORT_LOST"]`, no `node_id`; log reason `cohort_lost`, lowercase like the other log reasons) instead of promoting after the soak; an empty cohort by design is created `promoted` and never evaluated. (m1) `sessions.TEMPORARY_NACK_CODES` is `plan.TEMPORARY_CODES`. (m2) `load_plan` does not read the baseline of a `promoted` rollout.

## Interface C3b expects (its "Interface expected from C3a")

| Item | Where this plan produces it |
|---|---|
| `Snapshot.max_stale_seconds` (u64): the revision's value, or 0 when NULL | Task 8 (`SetSnapshot.message()`), carried into `plan_cache.py` in Task 9 |
| `required_capabilities` lists `managed_staleness` when the limit is above 0; `capabilities.NAMES` includes it | Task 8 |
| `GET /api/v1/deployment-sets/{id}/policy` → `{set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at}`, `ETag: "<version>"` | Task 3 |
| `PUT` the same path (admin, `If-Match`) with `{canary_soak_seconds, max_stale_seconds}`, both required, `null` = no limit → 200; the limit is copied onto the next revision | Task 3 (route), Task 4 (copied at publish), Task 5 (at rollback) |
| `POST /api/v1/node-identities` accepts optional `canary` (default `false`) → 201 | Task 7 |
| A set with no canary node rolls out at once | Task 4 (`plan.create`: empty cohort → `immediate`/`promoted`), Task 9 (every node desires the target) |
| `tests/integration/test_rollout.py` with a `cp` fixture as in `test_distribution.py` | Task 11 |
| Every other C2 field and route unchanged | Tasks 4–9 only add fields; C2's tests pass at every task |

## File map

| File | Responsibility | Task |
|---|---|---|
| `python/control-plane/src/gateway_control/migrations/0003_rollout.sql` | schema | 1 |
| `python/control-plane/src/gateway_control/plan.py` | pure rollout rules | 2 |
| `python/control-plane/src/gateway_control/{set_policy,audit,app}.py`, `store/set_policies.py` | set policy API, audit keys | 3 (6) |
| `python/control-plane/src/gateway_control/{publish,logs}.py`, `store/{rollouts,revisions}.py` | rollout creation at publish, rollback | 4, 5 |
| `python/control-plane/src/gateway_control/rollouts.py`, `store/node_status.py`, `store/revisions.py`, `nodes.py` | rollouts API | 6 |
| `python/control-plane/src/gateway_control/nodes.py`, `store/{node_identities,node_status}.py` | canary flag, `/nodes` | 7 |
| `contracts/proto/gateway/control/v1/control.proto`, `crates/gateway-distribution/src/proto/gateway.control.v1.rs`, `distributor/{capabilities,snapshots}.py` | staleness limit on snapshots, proto comments | 8 |
| `distributor/{plan_cache,outbox_consumer,sessions,status,server}.py`, `store/node_status.py` | per-node offers, L1, N-6 | 9 |
| `distributor/{rollout_monitor,server}.py`, `rollouts.py` | the rollout monitor | 10 |
| `tests/integration/test_rollout.py`, `.github/workflows/{control-plane,rust,package}.yml` | end-to-end, CI | 11 |
| `python/control-plane/README.md`, `docs/{TECHNICAL_DESIGN,IMPLEMENTATION_PLAN}.md` | documentation | 12 |
| `python/control-plane/tests/{test_migrations,test_cli,test_plan,test_set_policy,test_publication,test_rollback,test_rollouts,test_nodes,test_proto,test_distributor,test_outbox_consumer,test_rollout_monitor,conftest}.py`, `tests/integration/test_distribution.py` | unit, API and distributor tests | 1–10 |

## Common commands

Work in the worktree `.worktrees/feat-managed-rollout-c3a` on branch `feat/managed-rollout-c3a`, never on `main`. Once, from the repository root (macOS; Linux uses the distribution's PostgreSQL 17 and `libssl-dev`):

```bash
cargo build --release --locked -p gatewayd
python3 -m venv python/control-plane/.venv
python/control-plane/.venv/bin/python -m pip install --require-hashes --only-binary=:all: -r python/control-plane/requirements.lock
python/control-plane/.venv/bin/python -m pip install --no-deps --no-build-isolation -e python/control-plane
python/control-plane/.venv/bin/python -m pip install -r tests/integration/requirements.txt
export PG_BIN=/opt/homebrew/opt/postgresql@17/bin PATH="/opt/homebrew/opt/postgresql@17/bin:$PATH" GATEWAYD_BIN="$PWD/target/release/gatewayd"
```

Every command below runs from the repository root with that environment. The Python tests start a throwaway PostgreSQL 17 cluster with `initdb` (or use `GATEWAY_CONTROL_TEST_DSN`) and need the release `gatewayd`; none is skipped. The end-to-end files run the editable install, so never edit `src/` while they run.

Patches: a `diff` block is applied from the repository root by saving it to a file and running `git apply --verbose FILE` (`git apply --check FILE` first). A "Create" block is the whole file. All blocks were generated against 0f05420 and applied cleanly, in this order, while planning. When a test patch and an implementation patch touch different files of one task, apply the test patch in Step 1 and the rest in Step 3. If a patch no longer applies because the branch changed there, apply its hunks by hand; never change the intended result. Expected outputs omit pytest's timing suffix (`in 12.34s`).

If `git commit` reports an `index.lock`, wait a few seconds and retry; never delete the lock file.

---

### Task 1: Migration 0003: set policies, canary flag, rollback revisions and rollouts

Spec §6. The schema every later task builds on: `set_policies`, `node_identities.canary`, `revisions.{kind, rollback_of, max_stale_seconds}` and `rollouts` with its transition trigger, the one-open-rollout index and the backfill. The C1 runner applies it; `serve` and `distributor` then require schema version 3.

**Files:**
- Create: `python/control-plane/src/gateway_control/migrations/0003_rollout.sql`
- Modify: `python/control-plane/tests/test_cli.py`, `python/control-plane/tests/test_migrations.py`

**Interfaces:**
- Consumes: C1's migration runner (`gateway_control.migrations`, checksum rule) and C2's `0002` schema (`node_identities`, `node_status`, `set_epochs`).
- Produces:
  - Tables `set_policies` (trigger `set_policies_default` inserts the default row for every new set) and `rollouts` (trigger `rollouts_guard`, CHECK `rollouts_immediate_promoted`, partial unique index `rollouts_one_open`).
  - Columns `node_identities.canary boolean NOT NULL DEFAULT false`, `revisions.kind text NOT NULL DEFAULT 'publish'`, `revisions.rollback_of bigint NULL`, `revisions.max_stale_seconds bigint NULL`.
  - Backfill: one `immediate`/`promoted` rollout by `system:migration` for each set's newest revision.

- [ ] **Step 1: Write the failing tests**

Patch for `python/control-plane/tests/test_cli.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_cli.py b/python/control-plane/tests/test_cli.py
index 9f51f26..d2d39b1 100644
--- a/python/control-plane/tests/test_cli.py
+++ b/python/control-plane/tests/test_cli.py
@@ -16,12 +16,14 @@ from collections.abc import Iterator
 from pathlib import Path
 from typing import Any
 
+import psycopg
 import pytest
 from conftest import FakeIssuer, execute, rows, write_config
 from psycopg import sql
 from psycopg.conninfo import conninfo_to_dict, make_conninfo
 
 from gateway_control import cli
+from gateway_control.store.migrate import load_migrations, migrate
 
 
 @pytest.fixture
@@ -35,9 +37,9 @@ def config_for(tmp_path: Path, issuer: FakeIssuer, gatewayd_bin: Path) -> Any:
 def test_migrate_then_check(empty_database: str, config_for: Any, capsys: pytest.CaptureFixture[str]) -> None:
     config = config_for(empty_database)
     assert cli.main(["migrate", "--config", config, "--check"]) == 1
-    assert "pending migrations: 0001, 0002" in capsys.readouterr().out
+    assert "pending migrations: 0001, 0002, 0003" in capsys.readouterr().out
     assert cli.main(["migrate", "--config", config]) == 0
-    assert "applied migrations: 0001, 0002" in capsys.readouterr().out
+    assert "applied migrations: 0001, 0002, 0003" in capsys.readouterr().out
     assert cli.main(["migrate", "--config", config]) == 0
     assert "schema is up to date" in capsys.readouterr().out
     assert cli.main(["migrate", "--config", config, "--check"]) == 0
@@ -52,6 +54,22 @@ def test_serve_refuses_a_schema_that_is_behind_and_never_migrates(
     assert rows(empty_database, "SELECT to_regclass('schema_migrations')") == [(None,)]
 
 
+def test_serve_and_the_distributor_need_schema_version_3(
+    empty_database: str, config_for: Any, distributor_section: dict[str, Any], monkeypatch: pytest.MonkeyPatch,
+    capsys: pytest.CaptureFixture[str],
+) -> None:
+    """C3 spec §6: a database migrated to 0002 (C2) is behind until `migrate` applies 0003."""
+    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("serve must not start"))
+    monkeypatch.setattr("gateway_control.distributor.server.serve", lambda settings: pytest.fail("must not start"))
+    with psycopg.connect(empty_database, autocommit=True) as conn:
+        assert migrate(conn, load_migrations()[:2]) == [1, 2]
+    assert cli.main(["serve", "--config", config_for(empty_database)]) == 3
+    assert cli.main(["distributor", "--config", config_for(empty_database, distributor=distributor_section)]) == 3
+    assert capsys.readouterr().err.count("schema_outdated") == 2
+    assert cli.main(["migrate", "--config", config_for(empty_database)]) == 0
+    assert "applied migrations: 0003" in capsys.readouterr().out
+
+
 def test_a_changed_migration_stops_migrate_and_serve(
     database: str, config_for: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
 ) -> None:
```

Patch for `python/control-plane/tests/test_migrations.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_migrations.py b/python/control-plane/tests/test_migrations.py
index 1d07b34..81d340b 100644
--- a/python/control-plane/tests/test_migrations.py
+++ b/python/control-plane/tests/test_migrations.py
@@ -14,8 +14,8 @@ from conftest import PgServer
 from gateway_control.store.migrate import Migration, MigrationError, load_migrations, migrate, pending
 
 TABLES = {"deployment_sets", "drafts", "validations", "revisions", "audit_log", "outbox", "role_assignments", "schema_migrations",
-          "set_epochs", "node_identities", "node_status"}
-SHIPPED = [m.version for m in load_migrations()]  # [1, 2] since C2
+          "set_epochs", "node_identities", "node_status", "set_policies", "rollouts"}
+SHIPPED = [m.version for m in load_migrations()]  # [1, 2, 3] since C3
 NEXT = SHIPPED[-1] + 1  # a version after every shipped migration, for test-only migrations
 
 
@@ -23,9 +23,9 @@ def connect(dsn: str) -> psycopg.Connection:
     return psycopg.connect(dsn, autocommit=True)
 
 
-def test_the_package_ships_0001_initial_and_0002_distribution() -> None:
+def test_the_package_ships_0001_initial_0002_distribution_and_0003_rollout() -> None:
     migrations = load_migrations()
-    assert [(m.version, m.name) for m in migrations] == [(1, "initial"), (2, "distribution")]
+    assert [(m.version, m.name) for m in migrations] == [(1, "initial"), (2, "distribution"), (3, "rollout")]
     assert all(len(m.sha256) == 64 for m in migrations)
 
 
@@ -311,7 +311,7 @@ def test_outbox_rows_are_never_deleted(database: str) -> None:
 
 
 def test_0002_backfills_an_epoch_for_every_existing_set(empty_database: str) -> None:
-    initial, distribution = load_migrations()
+    initial, distribution = load_migrations()[:2]
     with connect(empty_database) as conn:
         migrate(conn, [initial])
         conn.execute("INSERT INTO deployment_sets (name) VALUES ('payments')")
@@ -387,3 +387,169 @@ def test_node_status_defaults_and_constraints(database: str) -> None:
             with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation)):
                 conn.execute(statement)
         conn.execute("UPDATE node_status SET last_result = 'nack', compatibility = 'incompatible', last_errors = (SELECT jsonb_agg(i) FROM generate_series(1, 200) i)")
+
+
+# --- C3: 0003_rollout ----------------------------------------------------------------------------
+
+
+def _rollout(conn: psycopg.Connection, set_id: uuid.UUID, target: int, *, mode: str = "immediate", state: str = "promoted",
+             cohort: list[str] | None = None, baseline: int | None = None) -> uuid.UUID:
+    row = conn.execute(
+        """INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by)
+           VALUES (%s, %s, %s, %s, %s, %s, 300, 'test') RETURNING id""",
+        (set_id, target, baseline, mode, state, cohort or []),
+    ).fetchone()
+    assert row is not None
+    return row[0]
+
+
+def test_0003_backfills_policies_and_one_promoted_rollout_per_published_set(empty_database: str) -> None:
+    initial, distribution, rollout = load_migrations()[:3]
+    with connect(empty_database) as conn:
+        migrate(conn, [initial, distribution])
+        published, empty = _set(conn), _set(conn)
+        for generation in (1, 2, 3):
+            _revision(conn, published, generation)
+        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (published,))
+        assert migrate(conn, [initial, distribution, rollout]) == [3]
+        policies = conn.execute("SELECT set_id, canary_soak_seconds, max_stale_seconds, version, updated_by FROM set_policies ORDER BY set_id").fetchall()
+        assert sorted(policies) == sorted([(published, 300, None, 0, None), (empty, 300, None, 0, None)])
+        assert conn.execute(
+            """SELECT target_generation, baseline_generation, mode, state, cohort, soak_seconds, version, created_by, promoted_by,
+                      promoted_at IS NOT NULL, ended_at IS NOT NULL, gate_since, halt_reason FROM rollouts WHERE set_id = %s""",
+            (published,),
+        ).fetchall() == [(3, None, "immediate", "promoted", [], 300, 1, "system:migration", "system:migration", True, True, None, None)]
+        assert conn.execute("SELECT count(*) FROM rollouts WHERE set_id = %s", (empty,)).fetchone() == (0,)
+        assert conn.execute("SELECT DISTINCT kind, rollback_of, max_stale_seconds FROM revisions").fetchall() == [("publish", None, None)]
+        assert conn.execute("SELECT canary FROM node_identities").fetchall() == [(False,)]
+
+
+def test_a_new_set_gets_its_policy_and_policies_are_bounded_and_never_deleted(database: str) -> None:
+    with connect(database) as conn:
+        set_id = _set(conn)
+        assert conn.execute("SELECT canary_soak_seconds, max_stale_seconds, version FROM set_policies WHERE set_id = %s", (set_id,)).fetchone() == (300, None, 0)
+        update = "UPDATE set_policies SET canary_soak_seconds = %s, max_stale_seconds = %s WHERE set_id = %s"
+        for soak, limit in ((0, 1800), (86400, 31536000), (5, None)):
+            conn.execute(update, (soak, limit, set_id))
+        for soak, limit in ((-1, None), (86401, None), (0, 1799), (0, 31536001), (0, 0)):
+            with pytest.raises(psycopg.errors.CheckViolation):
+                conn.execute(update, (soak, limit, set_id))
+        with pytest.raises(psycopg.errors.RestrictViolation):
+            conn.execute("DELETE FROM set_policies WHERE set_id = %s", (set_id,))
+        with pytest.raises(psycopg.errors.RestrictViolation):
+            conn.execute("TRUNCATE set_policies")
+
+
+def test_revision_kind_rollback_of_and_limit_rules(database: str) -> None:
+    insert = """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version, kind, rollback_of, max_stale_seconds)
+                VALUES (%s, %s, sha256(%s::bytea), %s::bytea, 'test', 1, %s, %s, %s)"""
+    with connect(database) as conn:
+        set_id = _set(conn)
+        conn.execute(insert, (set_id, 1, b"a", b"a", "publish", None, 1800))
+        for kind, rollback_of, limit in (("rollback", None, None), ("publish", 1, None), ("rollback", 2, None), ("other", None, None), ("publish", None, 1799)):
+            with pytest.raises((psycopg.errors.CheckViolation, psycopg.errors.ForeignKeyViolation)):
+                conn.execute(insert, (set_id, 2, b"b", b"b", kind, rollback_of, limit))
+        conn.execute(insert, (set_id, 2, b"a", b"a", "rollback", 1, None))
+        assert conn.execute("SELECT generation, kind, rollback_of, max_stale_seconds FROM revisions ORDER BY 1").fetchall() == [
+            (1, "publish", None, 1800), (2, "rollback", 1, None),
+        ]
+        with pytest.raises(psycopg.errors.RestrictViolation):
+            conn.execute("UPDATE revisions SET max_stale_seconds = NULL")  # still append-only
+
+
+def test_rollouts_follow_their_revisions_and_one_is_open_per_set(database: str) -> None:
+    with connect(database) as conn:
+        set_id = _set(conn)
+        with pytest.raises(psycopg.errors.ForeignKeyViolation):
+            _rollout(conn, set_id, 1)  # no such revision
+        for generation in (1, 2, 3, 4):
+            _revision(conn, set_id, generation)
+        _rollout(conn, set_id, 1)
+        with pytest.raises(psycopg.errors.UniqueViolation):
+            _rollout(conn, set_id, 1)  # one rollout per revision
+        for kwargs in (
+            {"mode": "canary", "state": "canary", "cohort": []},  # a canary needs a cohort
+            {"mode": "immediate", "state": "promoted", "cohort": ["edge-1"]},  # an immediate one has none
+            {"mode": "immediate", "state": "canary"},  # immediate is promoted at creation
+            {"mode": "canary", "state": "halted", "cohort": ["edge-1"]},  # a canary starts in canary
+            {"mode": "canary", "state": "canary", "cohort": ["edge-1"], "baseline": 2},  # the baseline is older
+        ):
+            with pytest.raises(psycopg.errors.CheckViolation):
+                _rollout(conn, set_id, 2, **kwargs)  # type: ignore[arg-type]
+        _rollout(conn, set_id, 2, mode="canary", state="canary", cohort=["edge-1"], baseline=1)
+        with pytest.raises(psycopg.errors.UniqueViolation):
+            _rollout(conn, set_id, 3, mode="canary", state="canary", cohort=["edge-1"], baseline=1)  # one open per set
+        _rollout(conn, set_id, 3)  # a promoted one beside the open one
+
+
+@pytest.mark.parametrize(
+    ("path", "legal"),
+    [
+        (["blocked", "canary", "halted", "promoted"], True),
+        (["blocked", "halted", "superseded"], True),
+        (["superseded"], True),
+        (["blocked", "promoted"], True),
+        (["halted", "canary"], False),
+        (["promoted", "superseded"], False),
+        (["superseded", "canary"], False),
+    ],
+)
+def test_rollout_transitions_follow_the_state_machine(database: str, path: list[str], legal: bool) -> None:
+    with connect(database) as conn:
+        set_id = _set(conn)
+        for generation in (1, 2):
+            _revision(conn, set_id, generation)
+        rollout_id = _rollout(conn, set_id, 2, mode="canary", state="canary", cohort=["edge-1"], baseline=1)
+        *legal_steps, last = path
+        for state in legal_steps:
+            conn.execute("UPDATE rollouts SET state = %s, version = version + 1 WHERE id = %s", (state, rollout_id))
+        step = "UPDATE rollouts SET state = %s, version = version + 1 WHERE id = %s"
+        if legal:
+            conn.execute(step, (last, rollout_id))
+            assert conn.execute("SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)).fetchone() == (last, len(path) + 1)
+        else:
+            with pytest.raises(psycopg.errors.CheckViolation, match="illegal rollout transition"):
+                conn.execute(step, (last, rollout_id))
+
+
+def test_rollout_versions_identity_and_deletes(database: str) -> None:
+    with connect(database) as conn:
+        set_id = _set(conn)
+        for generation in (1, 2):
+            _revision(conn, set_id, generation)
+        rollout_id = _rollout(conn, set_id, 2, mode="canary", state="canary", cohort=["edge-1"], baseline=1)
+        conn.execute("UPDATE rollouts SET gate_since = now() WHERE id = %s", (rollout_id,))  # no state change: same version
+        for statement in (
+            "UPDATE rollouts SET gate_since = NULL, version = 2 WHERE id = %s",  # the ETag moves only with the state
+            "UPDATE rollouts SET state = 'halted' WHERE id = %s",  # a state change moves it by one
+            "UPDATE rollouts SET state = 'halted', version = 3 WHERE id = %s",
+        ):
+            with pytest.raises(psycopg.errors.CheckViolation):
+                conn.execute(statement, (rollout_id,))
+        for statement in (
+            "UPDATE rollouts SET cohort = '{edge-2}' WHERE id = %s",
+            "UPDATE rollouts SET soak_seconds = 1 WHERE id = %s",
+            "UPDATE rollouts SET target_generation = 1 WHERE id = %s",
+            "UPDATE rollouts SET created_by = 'mallory' WHERE id = %s",
+            "DELETE FROM rollouts WHERE id = %s",
+        ):
+            with pytest.raises(psycopg.errors.RestrictViolation):
+                conn.execute(statement, (rollout_id,))
+        with pytest.raises(psycopg.errors.RestrictViolation):
+            conn.execute("TRUNCATE rollouts")
+        halt = """UPDATE rollouts SET state = 'halted', version = 2, halted_by = 'root', halt_reason = %s::jsonb WHERE id = %s"""
+        with pytest.raises(psycopg.errors.CheckViolation):
+            conn.execute(halt, (json.dumps([{"node_id": "edge-1", "code": "X", "pointer": ""}] * 201), rollout_id))
+        conn.execute(halt, (json.dumps([{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]), rollout_id))
+        assert conn.execute("SELECT state, version FROM rollouts WHERE id = %s", (rollout_id,)).fetchone() == ("halted", 2)
+
+
+def test_node_identities_gain_a_canary_flag(database: str) -> None:
+    with connect(database) as conn:
+        set_id = _set(conn)
+        conn.execute("INSERT INTO node_identities (node_id, set_id, created_by, updated_by) VALUES ('edge-1', %s, 'a', 'a')", (set_id,))
+        conn.execute("INSERT INTO node_identities (node_id, set_id, canary, created_by, updated_by) VALUES ('edge-c', %s, true, 'a', 'a')", (set_id,))
+        assert conn.execute("SELECT node_id, canary FROM node_identities ORDER BY 1").fetchall() == [("edge-1", False), ("edge-c", True)]
+        conn.execute("UPDATE node_identities SET canary = true WHERE node_id = 'edge-1'")
+        with pytest.raises(psycopg.errors.NotNullViolation):
+            conn.execute("UPDATE node_identities SET canary = NULL WHERE node_id = 'edge-1'")
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_migrations.py tests/test_cli.py)
```

Expected:

```text
FAILED tests/test_migrations.py::test_the_package_ships_0001_initial_0002_distribution_and_0003_rollout
FAILED tests/test_migrations.py::test_fresh_apply_then_rerun_is_a_no_op - Ass...
FAILED tests/test_migrations.py::test_0003_backfills_policies_and_one_promoted_rollout_per_published_set
FAILED tests/test_migrations.py::test_a_new_set_gets_its_policy_and_policies_are_bounded_and_never_deleted
FAILED tests/test_migrations.py::test_revision_kind_rollback_of_and_limit_rules
FAILED tests/test_migrations.py::test_rollouts_follow_their_revisions_and_one_is_open_per_set
FAILED tests/test_migrations.py::test_rollout_transitions_follow_the_state_machine[path0-True]
FAILED tests/test_migrations.py::test_rollout_transitions_follow_the_state_machine[path1-True]
... (9 more)
17 failed, 49 passed
```

- [ ] **Step 3: Implement**

Create `python/control-plane/src/gateway_control/migrations/0003_rollout.sql`:

```sql
-- ZAAF Gracia control plane C3: managed rollout (C3 spec §6).
-- Adds tables and columns; no C1 or C2 column changes meaning. Never edit after release: the runner
-- refuses a database whose recorded checksum differs from this file.

-- One rollout policy per deployment set. `version` is its ETag.
CREATE TABLE set_policies (
    set_id uuid PRIMARY KEY REFERENCES deployment_sets (id),
    canary_soak_seconds integer NOT NULL DEFAULT 300 CHECK (canary_soak_seconds BETWEEN 0 AND 86400),
    max_stale_seconds bigint NULL CHECK (max_stale_seconds IS NULL OR max_stale_seconds BETWEEN 1800 AND 31536000),
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    updated_by text NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO set_policies (set_id) SELECT id FROM deployment_sets;

-- C1 code creates sets unchanged: the policy row follows by trigger, as the epoch row does.
CREATE FUNCTION set_policies_create() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO set_policies (set_id) VALUES (NEW.id);
    RETURN NEW;
END
$$;

CREATE TRIGGER deployment_sets_policy AFTER INSERT ON deployment_sets
    FOR EACH ROW EXECUTE FUNCTION set_policies_create();
CREATE TRIGGER set_policies_no_delete BEFORE DELETE ON set_policies
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER set_policies_no_truncate BEFORE TRUNCATE ON set_policies
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- A canary node receives a publish before the other nodes of its set.
ALTER TABLE node_identities ADD COLUMN canary boolean NOT NULL DEFAULT false;

-- Constant defaults: no existing row is rewritten, so the append-only trigger never fires.
ALTER TABLE revisions
    ADD COLUMN kind text NOT NULL DEFAULT 'publish' CHECK (kind IN ('publish', 'rollback')),
    ADD COLUMN rollback_of bigint NULL,
    ADD COLUMN max_stale_seconds bigint NULL
        CHECK (max_stale_seconds IS NULL OR max_stale_seconds BETWEEN 1800 AND 31536000),
    ADD CONSTRAINT revisions_rollback_of_kind CHECK ((kind = 'rollback') = (rollback_of IS NOT NULL)),
    ADD CONSTRAINT revisions_rollback_of_older CHECK (rollback_of < generation),
    ADD CONSTRAINT revisions_rollback_of_fk FOREIGN KEY (set_id, rollback_of) REFERENCES revisions (set_id, generation);

-- Exactly one rollout per revision, created in the publish or rollback transaction.
CREATE TABLE rollouts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    set_id uuid NOT NULL REFERENCES deployment_sets (id),
    target_generation bigint NOT NULL,
    baseline_generation bigint NULL,
    mode text NOT NULL CHECK (mode IN ('canary', 'immediate')),
    state text NOT NULL CHECK (state IN ('canary', 'blocked', 'halted', 'promoted', 'superseded')),
    cohort text[] NOT NULL DEFAULT '{}',
    soak_seconds integer NOT NULL CHECK (soak_seconds BETWEEN 0 AND 86400),
    gate_since timestamptz NULL,
    version bigint NOT NULL DEFAULT 1 CHECK (version >= 1),
    halt_reason jsonb NULL
        CHECK (halt_reason IS NULL OR (jsonb_typeof(halt_reason) = 'array' AND jsonb_array_length(halt_reason) <= 200)),
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    promoted_by text NULL,
    promoted_at timestamptz NULL,
    halted_by text NULL,
    ended_at timestamptz NULL,
    CONSTRAINT rollouts_set_target UNIQUE (set_id, target_generation),
    CONSTRAINT rollouts_target_fk FOREIGN KEY (set_id, target_generation) REFERENCES revisions (set_id, generation),
    CONSTRAINT rollouts_baseline_fk FOREIGN KEY (set_id, baseline_generation) REFERENCES revisions (set_id, generation),
    CONSTRAINT rollouts_baseline_older CHECK (baseline_generation < target_generation),
    CONSTRAINT rollouts_cohort_mode CHECK ((mode = 'canary') = (cardinality(cohort) > 0)),
    -- An immediate rollout is promoted when it is created, and `promoted` is terminal.
    CONSTRAINT rollouts_immediate_promoted CHECK (mode = 'canary' OR state = 'promoted')
);

-- At most one open rollout per set.
CREATE UNIQUE INDEX rollouts_one_open ON rollouts (set_id) WHERE state IN ('canary', 'blocked', 'halted');

-- Creation and the legal transitions (C3 spec §4.3). A state change moves `version` (the ETag) by
-- exactly one; any other update (`gate_since`) leaves it.
CREATE FUNCTION rollouts_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.version <> 1 OR (NEW.mode = 'canary' AND NEW.state <> 'canary') THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'a rollout starts at version 1, in state canary or (immediate) promoted';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id OR NEW.set_id IS DISTINCT FROM OLD.set_id
        OR NEW.target_generation IS DISTINCT FROM OLD.target_generation
        OR NEW.baseline_generation IS DISTINCT FROM OLD.baseline_generation
        OR NEW.mode IS DISTINCT FROM OLD.mode OR NEW.cohort IS DISTINCT FROM OLD.cohort
        OR NEW.soak_seconds IS DISTINCT FROM OLD.soak_seconds
        OR NEW.created_by IS DISTINCT FROM OLD.created_by OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION USING ERRCODE = 'restrict_violation', MESSAGE = 'a rollout''s identity and plan are immutable';
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF NOT ((OLD.state = 'canary' AND NEW.state IN ('blocked', 'halted', 'promoted', 'superseded'))
                OR (OLD.state = 'blocked' AND NEW.state IN ('canary', 'halted', 'promoted', 'superseded'))
                OR (OLD.state = 'halted' AND NEW.state IN ('promoted', 'superseded'))) THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation',
                MESSAGE = 'illegal rollout transition ' || OLD.state || ' -> ' || NEW.state;
        END IF;
        IF NEW.version <> OLD.version + 1 THEN
            RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'a rollout state change moves version by one';
        END IF;
    ELSIF NEW.version <> OLD.version THEN
        RAISE EXCEPTION USING ERRCODE = 'check_violation', MESSAGE = 'rollouts.version moves only with the state';
    END IF;
    RETURN NEW;
END
$$;

CREATE TRIGGER rollouts_guard BEFORE INSERT OR UPDATE ON rollouts
    FOR EACH ROW EXECUTE FUNCTION rollouts_guard();
CREATE TRIGGER rollouts_no_delete BEFORE DELETE ON rollouts
    FOR EACH ROW EXECUTE FUNCTION reject_change();
CREATE TRIGGER rollouts_no_truncate BEFORE TRUNCATE ON rollouts
    FOR EACH STATEMENT EXECUTE FUNCTION reject_change();

-- Every set published before C3 gets one promoted rollout of its newest revision.
INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, soak_seconds, created_by,
                      promoted_by, promoted_at, ended_at)
SELECT set_id, max(generation), NULL, 'immediate', 'promoted', 300, 'system:migration', 'system:migration', now(), now()
FROM revisions GROUP BY set_id;
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_migrations.py tests/test_cli.py)
```

Expected:

```text
66 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
709 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/migrations/0003_rollout.sql \
  python/control-plane/tests/test_cli.py \
  python/control-plane/tests/test_migrations.py
git commit -m "feat(control-plane): migration 0003 for set policies, rollouts and rollback revisions"
```

---

### Task 2: `plan.py`: pure rollout planning

Spec §3, §4.2–§4.5, §2.3. No I/O: the cohort and mode at creation, the desired generation per node, NACK classes, the capability check and the gate/soak evaluation, shared by the Admin API and the distributor and table-tested here.

**Files:**
- Create: `python/control-plane/src/gateway_control/plan.py`, `python/control-plane/tests/test_plan.py`

**Interfaces:**
- Consumes: Nothing new (standard library only).
- Produces:
  - `STATES`, `OPEN_STATES`, `EVALUATED_STATES = {canary, blocked}`, `PROMOTABLE_STATES`, `HALTABLE_STATES`, `TRANSITIONS: dict[str, frozenset[str]]`, `TEMPORARY_CODES`, `RESTART_REQUIRED`, `CAPABILITY_MISSING`, `MANUAL_HALT`, `COHORT_LOST = "COHORT_LOST"`, `MAX_HALT_REASONS = 200`, `Key = tuple[int, int, bytes]`, `NackClass = Literal['temporary', 'blocking', 'permanent']`.
  - `can_transition(current: str, new: str) -> bool`; `create(requested_mode: str, canary_nodes, open_cohort, registered) -> Creation(mode, state, cohort: tuple[str, ...])`.
  - `RolloutView(state, target_generation, baseline_generation: int | None, cohort: frozenset[str])`; `desired_generation(rollout: RolloutView | None, node_id: str) -> int | None`.
  - `classify(codes: Sequence[str]) -> NackClass`; `missing_capabilities(required, capabilities, payload_formats, payload_format: str) -> list[str]`.
  - `Member(node_id, connected, active: Key | None, missing=(), result=None, errors=())`; `Evaluation(state, gate_since, halt_reason=(), offender=None, error_codes=())`; `evaluate(state, gate_since, soak_seconds, target: Key, members, now) -> Evaluation`.

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_plan.py`:

```python
"""Rollout planning (C3 spec §4): the pure functions of `gateway_control.plan`, table by table."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from gateway_control import plan
from gateway_control.plan import Member, RolloutView

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
TARGET = (1, 3, b"t" * 32)
BASELINE = (1, 2, b"b" * 32)


# --- transitions ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "allowed"),
    [
        ("canary", {"blocked", "halted", "promoted", "superseded"}),
        ("blocked", {"canary", "halted", "promoted", "superseded"}),
        ("halted", {"promoted", "superseded"}),
        ("promoted", set()),
        ("superseded", set()),
    ],
)
def test_every_legal_and_illegal_transition(current: str, allowed: set[str]) -> None:
    for new in plan.STATES:
        assert plan.can_transition(current, new) is (new in allowed), (current, new)
    assert plan.PROMOTABLE_STATES == plan.OPEN_STATES and plan.HALTABLE_STATES == {"canary", "blocked"}


# --- creation and cohort (§4.2) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "canaries", "open_cohort", "registered", "expected"),
    [
        ("canary", ["c1"], [], ["c1", "d1"], ("canary", "canary", ("c1",))),
        # Inheritance: a node unflagged during an open rollout stays in the next cohort.
        ("canary", ["c2"], ["c1"], ["c1", "c2", "d1"], ("canary", "canary", ("c1", "c2"))),
        ("canary", [], ["c1"], ["c1", "d1"], ("canary", "canary", ("c1",))),
        # Only nodes registered in the set now: a deleted cohort node leaves.
        ("canary", ["c1"], ["gone"], ["c1"], ("canary", "canary", ("c1",))),
        ("canary", [], ["gone"], ["d1"], ("immediate", "promoted", ())),
        # A set with no canary node rolls out at once.
        ("canary", [], [], ["d1", "d2"], ("immediate", "promoted", ())),
        ("immediate", ["c1"], ["c2"], ["c1", "c2"], ("immediate", "promoted", ())),
    ],
)
def test_the_cohort_and_the_effective_mode(
    mode: str, canaries: list[str], open_cohort: list[str], registered: list[str], expected: tuple[str, str, tuple[str, ...]]
) -> None:
    created = plan.create(mode, canaries, open_cohort, registered)
    assert (created.mode, created.state, created.cohort) == expected


# --- desired revision per node (§4.5) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("rollout", "node_id", "expected"),
    [
        (None, "d1", None),
        (RolloutView("promoted", 3, 2, frozenset()), "d1", 3),
        (RolloutView("promoted", 3, None, frozenset({"c1"})), "c1", 3),
        (RolloutView("canary", 3, 2, frozenset({"c1"})), "c1", 3),
        (RolloutView("canary", 3, 2, frozenset({"c1"})), "d1", 2),
        (RolloutView("blocked", 3, 2, frozenset({"c1"})), "d1", 2),
        (RolloutView("halted", 3, 2, frozenset({"c1"})), "c1", 3),
        # A first publish with canaries: the other nodes have nothing until the promotion.
        (RolloutView("canary", 1, None, frozenset({"c1"})), "d1", None),
    ],
)
def test_the_desired_generation_of_each_node(rollout: RolloutView | None, node_id: str, expected: int | None) -> None:
    assert plan.desired_generation(rollout, node_id) == expected


# --- NACK classification (§4.3) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        (["RELOAD_BUSY"], "temporary"),
        (["PREPARE_TIMEOUT", "NOT_READY"], "temporary"),
        (["RESTART_REQUIRED"], "blocking"),
        (["RESTART_REQUIRED", "RELOAD_BUSY"], "blocking"),
        (["RESTART_REQUIRED", "TLS_UNAVAILABLE"], "permanent"),
        (["GENERATION_STALE"], "permanent"),
        (["INTERNAL"], "permanent"),
        ([], "permanent"),
    ],
)
def test_nack_classification(codes: list[str], expected: str) -> None:
    assert plan.classify(codes) == expected


def test_missing_capabilities() -> None:
    fmt = "gateway.example.org/v1alpha1+json"
    assert plan.missing_capabilities(["routing", "managed"], ["routing", "managed", "jwt"], [fmt], fmt) == []
    assert plan.missing_capabilities(["routing", "managed_staleness"], ["routing"], [], fmt) == ["payload_format", "managed_staleness"]


# --- the gate, the soak and the automatic transitions (§4.3, §4.4) -------------------------------


def member(node_id: str = "c1", **fields: object) -> Member:
    values: dict[str, object] = {"connected": True, "active": TARGET}
    values.update(fields)
    return Member(node_id, **values)  # type: ignore[arg-type]


def test_the_gate_opens_and_the_soak_promotes_at_300_seconds_not_299() -> None:
    opened = plan.evaluate("canary", None, 300, TARGET, [member()], T0)
    assert (opened.state, opened.gate_since) == ("canary", T0)
    at_299 = plan.evaluate("canary", T0, 300, TARGET, [member()], T0 + timedelta(seconds=299))
    assert (at_299.state, at_299.gate_since) == ("canary", T0)
    at_300 = plan.evaluate("canary", T0, 300, TARGET, [member()], T0 + timedelta(seconds=300))
    assert (at_300.state, at_300.gate_since) == ("promoted", T0)


def test_a_soak_of_zero_promotes_at_the_first_evaluation_and_a_rollout_without_a_cohort_holds_trivially() -> None:
    assert plan.evaluate("canary", None, 0, TARGET, [member()], T0).state == "promoted"
    empty = plan.evaluate("canary", None, 300, TARGET, [], T0, cohort_size=0)
    assert (empty.state, empty.gate_since) == ("canary", T0)
    assert plan.evaluate("canary", T0, 300, TARGET, [], T0 + timedelta(seconds=300), cohort_size=0).state == "promoted"


@pytest.mark.parametrize(
    "fields",
    [
        {"connected": False},  # disconnected
        {"active": None},  # nothing active yet
        {"active": BASELINE},  # still on the baseline
        {"active": (2, 3, b"t" * 32)},  # a fence's new epoch: the target at another epoch
        {"result": "nack", "errors": (("RELOAD_BUSY", ""),), "active": BASELINE},  # a temporary NACK
    ],
)
def test_the_gate_closes_and_the_soak_restarts(fields: dict[str, object]) -> None:
    closed = plan.evaluate("canary", T0, 300, TARGET, [member(), member("c2", **fields)], T0 + timedelta(seconds=400))
    assert (closed.state, closed.gate_since) == ("canary", None)
    reopened = plan.evaluate("canary", None, 300, TARGET, [member(), member("c2")], T0 + timedelta(seconds=500))
    assert (reopened.state, reopened.gate_since) == ("canary", T0 + timedelta(seconds=500))


def test_restart_required_blocks_and_an_ack_returns_to_canary() -> None:
    restart = member("c2", active=BASELINE, result="nack", errors=(("RESTART_REQUIRED", "/spec/listeners/0/address"),))
    blocked = plan.evaluate("canary", T0, 300, TARGET, [member(), restart], T0 + timedelta(seconds=10))
    assert (blocked.state, blocked.gate_since, blocked.halt_reason) == ("blocked", None, ())
    still = plan.evaluate("blocked", None, 300, TARGET, [member(), restart], T0 + timedelta(seconds=20))
    assert still.state == "blocked"
    acked = plan.evaluate("blocked", None, 300, TARGET, [member(), member("c2", result="ack")], T0 + timedelta(seconds=30))
    assert (acked.state, acked.gate_since) == ("canary", T0 + timedelta(seconds=30))


@pytest.mark.parametrize("state", ["canary", "blocked"])
def test_a_permanent_nack_halts_with_every_error_and_the_first_offender(state: str) -> None:
    members = [
        member("c3", active=BASELINE, result="nack", errors=(("RESTART_REQUIRED", "/spec/listeners/0/address"), ("TLS_UNAVAILABLE", "/spec/backends/0/tls/ca_file"))),
        member("c1", active=BASELINE, result="nack", errors=(("GENERATION_STALE", ""),)),
        member("c2", active=BASELINE, result="nack", errors=(("RESTART_REQUIRED", ""),)),
    ]
    halted = plan.evaluate(state, None, 300, TARGET, members, T0)
    assert halted.state == "halted" and halted.gate_since is None
    assert halted.halt_reason == (
        {"node_id": "c1", "code": "GENERATION_STALE", "pointer": ""},
        {"node_id": "c3", "code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address"},
        {"node_id": "c3", "code": "TLS_UNAVAILABLE", "pointer": "/spec/backends/0/tls/ca_file"},
    )
    assert (halted.offender, halted.error_codes) == ("c1", ("GENERATION_STALE",))


def test_an_incompatible_cohort_node_halts_with_capability_missing() -> None:
    halted = plan.evaluate("canary", T0, 300, TARGET, [member(), member("c2", active=None, missing=("managed_staleness",))], T0)
    assert halted.state == "halted"
    assert halted.halt_reason == ({"node_id": "c2", "code": "CAPABILITY_MISSING", "pointer": ""},)
    assert (halted.offender, halted.error_codes) == ("c2", ("CAPABILITY_MISSING",))


def test_halt_reasons_are_capped_and_a_nack_without_codes_is_permanent() -> None:
    many = tuple((f"CODE_{n}", f"/p/{n}") for n in range(250))
    halted = plan.evaluate("canary", None, 300, TARGET, [member(result="nack", errors=many, active=None)], T0)
    assert len(halted.halt_reason) == plan.MAX_HALT_REASONS
    bare = plan.evaluate("canary", None, 300, TARGET, [member(result="nack", errors=(), active=None)], T0)
    assert bare.halt_reason == ({"node_id": "c1", "code": "", "pointer": ""},)


@pytest.mark.parametrize("state", ["halted", "promoted", "superseded"])
def test_only_canary_and_blocked_are_evaluated(state: str) -> None:
    result = plan.evaluate(state, None, 0, TARGET, [member()], T0)
    assert (result.state, result.gate_since) == (state, None)
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_plan.py)
```

Expected:

```text
E   ImportError: cannot import name 'plan' from 'gateway_control' (.../src/gateway_control/__init__.py)
ERROR tests/test_plan.py
1 error
```

- [ ] **Step 3: Implement**

Create `python/control-plane/src/gateway_control/plan.py`:

```python
"""Rollout planning (C3 spec §4): pure functions shared by the Admin API and the distributor.

No I/O. Callers read the rows, call these functions and write what they return:
- `create`: cohort, mode and state of a new rollout (§4.2);
- `desired_generation`: the revision a node should run (§4.5);
- `classify`: what a NACK means for a rollout (§4.3);
- `evaluate`: the gate, the soak and the automatic transitions (§4.3, §4.4);
- `can_transition`: the legal state changes, which migration 0003's trigger enforces as well.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

STATES = ("canary", "blocked", "halted", "promoted", "superseded")
OPEN_STATES = frozenset({"canary", "blocked", "halted"})
# The states the distributor evaluates; `halted` waits for a person (§4.3).
EVALUATED_STATES = frozenset({"canary", "blocked"})
PROMOTABLE_STATES = frozenset({"canary", "blocked", "halted"})
HALTABLE_STATES = frozenset({"canary", "blocked"})
TRANSITIONS: dict[str, frozenset[str]] = {
    "canary": frozenset({"blocked", "halted", "promoted", "superseded"}),
    "blocked": frozenset({"canary", "halted", "promoted", "superseded"}),
    "halted": frozenset({"promoted", "superseded"}),
    "promoted": frozenset(),
    "superseded": frozenset(),
}
# C2 owner decision D3: the distributor resends a snapshot NACKed only with these codes.
TEMPORARY_CODES = frozenset({"RELOAD_BUSY", "PREPARE_TIMEOUT", "NOT_READY"})
RESTART_REQUIRED = "RESTART_REQUIRED"
CAPABILITY_MISSING = "CAPABILITY_MISSING"
MANUAL_HALT = "MANUAL_HALT"
COHORT_LOST = "COHORT_LOST"  # final review I3: a non-empty cohort with no registered member left
MAX_HALT_REASONS = 200

Key = tuple[int, int, bytes]
"""(epoch, generation, content sha256) of a revision as a node runs it."""
NackClass = Literal["temporary", "blocking", "permanent"]


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, frozenset())


@dataclass(frozen=True)
class Creation:
    mode: str
    state: str
    cohort: tuple[str, ...]


def create(requested_mode: str, canary_nodes: Iterable[str], open_cohort: Iterable[str], registered: Iterable[str]) -> Creation:
    """§4.2 steps 3-4. A `canary` request takes the set's canary nodes plus the cohort of the open
    rollout it supersedes, limited to the nodes registered in the set now; `immediate` (and every
    rollback) takes none. An empty cohort rolls out at once: mode `immediate`, state `promoted`."""
    cohort: tuple[str, ...] = ()
    if requested_mode == "canary":
        cohort = tuple(sorted((set(canary_nodes) | set(open_cohort)) & set(registered)))
    if cohort:
        return Creation("canary", "canary", cohort)
    return Creation("immediate", "promoted", ())


@dataclass(frozen=True)
class RolloutView:
    """The fields of a set's newest rollout that decide what each node runs."""

    state: str
    target_generation: int
    baseline_generation: int | None
    cohort: frozenset[str]


def desired_generation(rollout: RolloutView | None, node_id: str) -> int | None:
    """§4.5: none before the first publish; the target once promoted or for a cohort node of an open
    rollout; otherwise the baseline (none on a first publish with canaries)."""
    if rollout is None:
        return None
    if rollout.state == "promoted" or node_id in rollout.cohort:
        return rollout.target_generation
    return rollout.baseline_generation


def classify(codes: Sequence[str]) -> NackClass:
    """`temporary`: every code is temporary (C2's D3 retry runs, nothing changes). `blocking`: the
    codes are temporary or `RESTART_REQUIRED`, and `RESTART_REQUIRED` is one of them. Anything else,
    a NACK without codes included, is `permanent`."""
    present = set(codes)
    if present and present <= TEMPORARY_CODES:
        return "temporary"
    if RESTART_REQUIRED in present and present <= TEMPORARY_CODES | {RESTART_REQUIRED}:
        return "blocking"
    return "permanent"


def missing_capabilities(
    required: Iterable[str], capabilities: Iterable[str], payload_formats: Iterable[str], payload_format: str
) -> list[str]:
    """What a node lacks for a snapshot: `payload_format` when it does not accept the native format,
    then each required capability it does not list. Empty means compatible."""
    offered = set(capabilities)
    missing = [] if payload_format in set(payload_formats) else ["payload_format"]
    return missing + [name for name in required if name not in offered]


@dataclass(frozen=True)
class Member:
    """A cohort node registered in the set, as the distributor sees it now.

    `missing`: what it lacks for the target, from its current stream's Hello (empty when it is not
    connected). `result` and `errors`: its last result when it was for the target at the current
    epoch, else None and ()."""

    node_id: str
    connected: bool
    active: Key | None
    missing: tuple[str, ...] = ()
    result: str | None = None
    errors: tuple[tuple[str, str], ...] = ()  # (code, pointer) of that NACK


@dataclass(frozen=True)
class Evaluation:
    state: str
    gate_since: datetime | None
    # Set when `state` became `halted` here: what goes to `rollouts.halt_reason`, and for the audit
    # row the first offending node (in id order) with its codes.
    halt_reason: tuple[dict[str, Any], ...] = ()
    offender: str | None = None
    error_codes: tuple[str, ...] = ()


def evaluate(
    state: str, gate_since: datetime | None, soak_seconds: int, target: Key, members: Sequence[Member], now: datetime,
    *, cohort_size: int,
) -> Evaluation:
    """§4.3 and §4.4 for a rollout in `canary` or `blocked`; any other state is returned unchanged.

    1. A cohort node that is incompatible with the target, or whose result for it is a permanent
       NACK, halts the rollout.
    2. Otherwise a `blocking` NACK puts it in `blocked`; without one, `blocked` returns to `canary`.
    3. In `canary` the gate holds when every member is connected and runs the target; `gate_since`
       is when it last became true (kept while it holds, None while it does not). With no member and
       `cohort_size` 0 the gate holds trivially. The rollout is promoted once the gate has held for
       `soak_seconds`.
    4. `cohort_size` > 0 and no member left: halted with `COHORT_LOST` (final review I3)."""
    if state not in EVALUATED_STATES:
        return Evaluation(state, gate_since)
    ordered = sorted(members, key=lambda m: m.node_id)
    reasons: list[dict[str, Any]] = []
    offender: str | None = None
    offender_codes: tuple[str, ...] = ()
    for member in ordered:
        if member.missing:
            found = [{"node_id": member.node_id, "code": CAPABILITY_MISSING, "pointer": ""}]
        elif member.result == "nack" and classify([code for code, _ in member.errors]) == "permanent":
            found = [{"node_id": member.node_id, "code": code, "pointer": pointer} for code, pointer in member.errors]
            found = found or [{"node_id": member.node_id, "code": "", "pointer": ""}]
        else:
            continue
        if offender is None:
            offender, offender_codes = member.node_id, tuple(dict.fromkeys(r["code"] for r in found))
        reasons.extend(found)
    if reasons:
        return Evaluation("halted", None, tuple(reasons[:MAX_HALT_REASONS]), offender, offender_codes)
    if any(m.result == "nack" and classify([code for code, _ in m.errors]) == "blocking" for m in ordered):
        return Evaluation("blocked", None)
    if not all(m.connected and m.active == target for m in ordered):
        return Evaluation("canary", None)
    since = gate_since if gate_since is not None else now
    if (now - since).total_seconds() >= soak_seconds:
        return Evaluation("promoted", since)
    return Evaluation("canary", since)
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_plan.py)
```

Expected:

```text
44 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
753 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/plan.py \
  python/control-plane/tests/test_plan.py
git commit -m "feat(control-plane): pure rollout planning (cohort, desired revision, NACK classes, gate and soak)"
```

---

### Task 3: Set policy API (canary soak, staleness limit) and the C3 audit keys

Spec §7.1 (policy rows), §7.4. `GET`/`PUT /deployment-sets/{id}/policy` with ETag and `If-Match`, audited as `deployment_set.policy_update`; `DETAIL_KEYS` gains every C3 key so later tasks can audit them. This is the endpoint C3b's tests call.

**Files:**
- Create: `python/control-plane/src/gateway_control/set_policy.py`, `python/control-plane/src/gateway_control/store/set_policies.py`, `python/control-plane/tests/test_set_policy.py`
- Modify: `python/control-plane/src/gateway_control/app.py`, `python/control-plane/src/gateway_control/audit.py`

**Interfaces:**
- Consumes: Task 1's `set_policies`; C1's `set_access`, `audited`, `parse_if_match`, `read_json`, `Problem`.
- Produces:
  - `store/set_policies.py`: `SetPolicy(set_id, canary_soak_seconds, max_stale_seconds: int | None, version, updated_by, updated_at)`, `get(conn, set_id) -> SetPolicy`, `update(conn, set_id, expected_version, canary_soak_seconds, max_stale_seconds, actor) -> SetPolicy | None`.
  - `set_policy.py`: `SOAK_MAX_SECONDS = 86_400`, `STALE_MIN_SECONDS = 1_800`, `STALE_MAX_SECONDS = 31_536_000`, `PolicyBody`, `policy_json(policy) -> dict`, routes `GET` (viewer) and `PUT` (admin) `/api/v1/deployment-sets/{set_id}/policy` → `{set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at}` with `ETag: "<version>"`.
  - `audit.DETAIL_KEYS` gains `rollout_id`, `rollout_mode`, `superseded_rollout_id`, `rollback_of`, `reset_draft`, `forced`, `automatic`, `state`, `previous_state`, `canary`, `canary_soak_seconds`, `max_stale_seconds` (`node_id` and `error_codes`, which the distributor's halt rows use, are already there from C1/C2).

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_set_policy.py`:

```python
"""The set policy (C3 spec §7.1): GET for viewers, PUT for admins of the set with If-Match, bounds
with pointers, and the audit row."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from conftest import create_set, rows
from fastapi.testclient import TestClient

from gateway_control.audit import clean_details

Headers = Callable[..., dict[str, str]]


@pytest.fixture
def admin(token_for: Headers) -> dict[str, str]:
    return token_for("root", "gc-admins")


@pytest.fixture
def payments(client: TestClient, admin: dict[str, str]) -> str:
    return create_set(client, admin, "payments")


def put_policy(client: TestClient, headers: dict[str, str], set_id: str, body: Any, version: int | None = 0) -> Any:
    extra = {} if version is None else {"If-Match": f'"{version}"'}
    return client.put(f"/api/v1/deployment-sets/{set_id}/policy", json=body, headers={**headers, **extra})


def test_a_new_set_has_the_default_policy_for_its_viewers(client: TestClient, payments: str, token_for: Headers) -> None:
    response = client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=token_for("v", "pay-viewers"))
    assert response.status_code == 200
    assert response.headers["ETag"] == '"0"'
    body = response.json()
    assert {k: body[k] for k in ("set_id", "canary_soak_seconds", "max_stale_seconds", "version", "updated_by")} == {
        "set_id": payments, "canary_soak_seconds": 300, "max_stale_seconds": None, "version": 0, "updated_by": None,
    }
    assert body["updated_at"].endswith("Z")
    assert client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=token_for("nobody")).status_code == 403


def test_an_admin_of_the_set_updates_it_with_if_match(client: TestClient, database: str, payments: str, token_for: Headers) -> None:
    pam = token_for("pam", "pay-admins")
    updated = put_policy(client, pam, payments, {"canary_soak_seconds": 5, "max_stale_seconds": 1800})
    assert updated.status_code == 200, updated.text
    assert updated.headers["ETag"] == '"1"'
    assert {k: updated.json()[k] for k in ("canary_soak_seconds", "max_stale_seconds", "version", "updated_by")} == {
        "canary_soak_seconds": 5, "max_stale_seconds": 1800, "version": 1, "updated_by": "pam",
    }
    assert client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=pam).json() == updated.json()
    cleared = put_policy(client, pam, payments, {"canary_soak_seconds": 0, "max_stale_seconds": None}, version=1)
    assert (cleared.status_code, cleared.json()["max_stale_seconds"], cleared.json()["version"]) == (200, None, 2)
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'deployment_set.policy_update' ORDER BY id") == [
        ("pam", "admin", "ok", {"canary_soak_seconds": 5, "max_stale_seconds": 1800}),
        ("pam", "admin", "ok", {"canary_soak_seconds": 0}),
    ]


def test_preconditions_and_roles(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
    body = {"canary_soak_seconds": 5, "max_stale_seconds": None}
    missing = put_policy(client, admin, payments, body, version=None)
    assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
    stale = put_policy(client, admin, payments, body, version=7)
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", '"0"')
    denied = put_policy(client, token_for("pub", "gc-publishers"), payments, body)
    assert (denied.status_code, denied.json()["code"], denied.json()["required_role"]) == (403, "forbidden", "admin")
    assert rows(database, "SELECT actor, result, details->>'problem_code' FROM audit_log WHERE action = 'deployment_set.policy_update' ORDER BY id") == [
        ("root", "conflict", "precondition_required"), ("root", "conflict", "version_conflict"), ("pub", "denied", "forbidden"),
    ]
    assert client.get(f"/api/v1/deployment-sets/{payments}/policy", headers=admin).json()["version"] == 0


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({"canary_soak_seconds": -1, "max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 86401, "max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 1.0, "max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": 1799}, "/max_stale_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": 31536001}, "/max_stale_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": "1800"}, "/max_stale_seconds"),
        ({"canary_soak_seconds": 5}, "/max_stale_seconds"),
        ({"max_stale_seconds": None}, "/canary_soak_seconds"),
        ({"canary_soak_seconds": 5, "max_stale_seconds": None, "extra": 1}, "/extra"),
    ],
)
def test_out_of_range_values_are_422_with_a_pointer(client: TestClient, payments: str, admin: dict[str, str], body: dict[str, Any], pointer: str) -> None:
    response = put_policy(client, admin, payments, body)
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert [e["pointer"] for e in response.json()["errors"]] == [pointer]


def test_the_bounds_themselves_are_accepted(client: TestClient, payments: str, admin: dict[str, str]) -> None:
    for version, body in enumerate(({"canary_soak_seconds": 0, "max_stale_seconds": 1800}, {"canary_soak_seconds": 86400, "max_stale_seconds": 31536000})):
        assert put_policy(client, admin, payments, body, version=version).status_code == 200


def test_unknown_sets_and_the_audit_keys(client: TestClient, admin: dict[str, str]) -> None:
    unknown = client.get("/api/v1/deployment-sets/00000000-0000-0000-0000-000000000000/policy", headers=admin)
    assert (unknown.status_code, unknown.json()["code"]) == (404, "deployment_set_not_found")
    c3 = {"rollout_id": "r", "rollout_mode": "canary", "superseded_rollout_id": "s", "rollback_of": 1, "reset_draft": False, "forced": True,
          "automatic": True, "state": "halted", "previous_state": "canary", "canary": True, "canary_soak_seconds": 5, "max_stale_seconds": 1800}
    assert clean_details(c3) == c3
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_set_policy.py)
```

Expected:

```text
FAILED tests/test_set_policy.py::test_a_new_set_has_the_default_policy_for_its_viewers
FAILED tests/test_set_policy.py::test_an_admin_of_the_set_updates_it_with_if_match
FAILED tests/test_set_policy.py::test_preconditions_and_roles - AssertionErro...
FAILED tests/test_set_policy.py::test_out_of_range_values_are_422_with_a_pointer[body0-/canary_soak_seconds]
FAILED tests/test_set_policy.py::test_out_of_range_values_are_422_with_a_pointer[body1-/canary_soak_seconds]
FAILED tests/test_set_policy.py::test_out_of_range_values_are_422_with_a_pointer[body2-/canary_soak_seconds]
FAILED tests/test_set_policy.py::test_out_of_range_values_are_422_with_a_pointer[body3-/max_stale_seconds]
FAILED tests/test_set_policy.py::test_out_of_range_values_are_422_with_a_pointer[body4-/max_stale_seconds]
... (6 more)
14 failed
```

- [ ] **Step 3: Implement**

Patch for `python/control-plane/src/gateway_control/app.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/app.py b/python/control-plane/src/gateway_control/app.py
index 6ca4a1f..fe3c2e5 100644
--- a/python/control-plane/src/gateway_control/app.py
+++ b/python/control-plane/src/gateway_control/app.py
@@ -22,7 +22,7 @@ from pydantic import BaseModel, ConfigDict, Field
 from starlette.datastructures import MutableHeaders
 from starlette.types import ASGIApp, Message, Receive, Scope, Send
 
-from gateway_control import nodes, publish, rbac, validate
+from gateway_control import nodes, publish, rbac, set_policy, validate
 from gateway_control.audit import AuditEntry, audited, write
 from gateway_control.auth import KeyCache, TokenVerifier
 from gateway_control.logs import log
@@ -136,6 +136,7 @@ def create_app(
     app.include_router(publish.router)
     app.include_router(validate.router)
     app.include_router(nodes.router)
+    app.include_router(set_policy.router)
     return app
 
 
```

Patch for `python/control-plane/src/gateway_control/audit.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/audit.py b/python/control-plane/src/gateway_control/audit.py
index ad9edb1..5e49ec7 100644
--- a/python/control-plane/src/gateway_control/audit.py
+++ b/python/control-plane/src/gateway_control/audit.py
@@ -40,6 +40,19 @@ DETAIL_KEYS = frozenset(
         "epoch",
         "previous_epoch",
         "reported_epochs",  # fence: [{node_id, reported_epoch}] of the nodes above the current epoch
+        # C3
+        "rollout_id",
+        "rollout_mode",
+        "superseded_rollout_id",
+        "rollback_of",
+        "reset_draft",
+        "forced",
+        "automatic",
+        "state",
+        "previous_state",
+        "canary",
+        "canary_soak_seconds",
+        "max_stale_seconds",
     }
 )
 MAX_ERROR_CODES = 20
```

Create `python/control-plane/src/gateway_control/set_policy.py`:

```python
"""The deployment set's rollout policy (C3 spec §7.1): `GET` (viewer) and `PUT` (admin on the set,
`If-Match` on the policy version) `/api/v1/deployment-sets/{id}/policy`.

`canary_soak_seconds` (0-86,400) is how long the canary gate must hold before an automatic
promotion; `max_stale_seconds` (null, or 1800-31,536,000) is the staleness limit stored on every
revision published after the change. Both are required on `PUT`; `null` means no limit.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from gateway_control.audit import audited, write
from gateway_control.problems import Problem, if_match_of, parse_if_match, read_json
from gateway_control.rbac import SetAccess, set_access
from gateway_control.services import get_services
from gateway_control.store import set_policies as policies_store
from gateway_control.store.pool import utc_iso

SOAK_MAX_SECONDS = 86_400
STALE_MIN_SECONDS = 1_800
STALE_MAX_SECONDS = 31_536_000

router = APIRouter(prefix="/api/v1")


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Strict JSON integers; both fields are required, `max_stale_seconds: null` is no limit.
    canary_soak_seconds: int = Field(ge=0, le=SOAK_MAX_SECONDS, strict=True)
    max_stale_seconds: int | None = Field(ge=STALE_MIN_SECONDS, le=STALE_MAX_SECONDS, strict=True)


def policy_json(policy: policies_store.SetPolicy) -> dict[str, Any]:
    return {
        "set_id": str(policy.set_id),
        "canary_soak_seconds": policy.canary_soak_seconds,
        "max_stale_seconds": policy.max_stale_seconds,
        "version": policy.version,
        "updated_by": policy.updated_by,
        "updated_at": utc_iso(policy.updated_at),
    }


@router.get("/deployment-sets/{set_id}/policy")
async def get_policy(request: Request, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    async with get_services(request).db.connection() as conn, conn.transaction():
        policy = await policies_store.get(conn, access.deployment_set.id)
    return JSONResponse(policy_json(policy), headers={"ETag": f'"{policy.version}"'})


@router.put("/deployment-sets/{set_id}/policy")
async def put_policy(request: Request, access: SetAccess = Depends(set_access("admin", "deployment_set.policy_update"))) -> JSONResponse:
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, "deployment_set.policy_update")
    async with audited(services.db, entry):
        expected = parse_if_match(if_match_of(request))
        body = await read_json(request, PolicyBody)
        entry.details.update(canary_soak_seconds=body.canary_soak_seconds, max_stale_seconds=body.max_stale_seconds)
        async with services.db.connection() as conn, conn.transaction():
            policy = await policies_store.update(
                conn, set_id, expected, body.canary_soak_seconds, body.max_stale_seconds, access.caller.subject
            )
            if policy is None:
                current = await policies_store.get(conn, set_id)
                raise Problem(412, "version_conflict", "The policy changed.", headers={"ETag": f'"{current.version}"'})
            await write(conn, entry, "ok")
    return JSONResponse(policy_json(policy), headers={"ETag": f'"{policy.version}"'})
```

Create `python/control-plane/src/gateway_control/store/set_policies.py`:

```python
"""`set_policies` (C3 spec §6): one rollout policy per deployment set, created with the set (0003
trigger), never deleted. `version` is the ETag of `GET/PUT .../policy`. A change takes effect at the
next publish or rollback: the soak is copied onto the rollout and the limit onto the revision."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class SetPolicy:
    set_id: UUID
    canary_soak_seconds: int
    max_stale_seconds: int | None
    version: int
    updated_by: str | None
    updated_at: datetime


_COLUMNS = "set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at"


async def get(conn: Connection, set_id: UUID) -> SetPolicy:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM set_policies WHERE set_id = %s", (set_id,))
    row = await cursor.fetchone()
    assert row is not None, "every set has a policy row (0003 trigger)"
    return SetPolicy(**row)


async def update(
    conn: Connection, set_id: UUID, expected_version: int, canary_soak_seconds: int, max_stale_seconds: int | None, actor: str
) -> SetPolicy | None:
    """Compare-and-set on `version`; None when the stored version is not `expected_version`."""
    cursor = await conn.execute(
        f"""UPDATE set_policies SET canary_soak_seconds = %s, max_stale_seconds = %s, version = version + 1,
                   updated_by = %s, updated_at = now()
            WHERE set_id = %s AND version = %s RETURNING {_COLUMNS}""",
        (canary_soak_seconds, max_stale_seconds, actor, set_id, expected_version),
    )
    row = await cursor.fetchone()
    return SetPolicy(**row) if row else None
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_set_policy.py)
```

Expected:

```text
14 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
767 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/app.py \
  python/control-plane/src/gateway_control/audit.py \
  python/control-plane/src/gateway_control/set_policy.py \
  python/control-plane/src/gateway_control/store/set_policies.py \
  python/control-plane/tests/test_set_policy.py
git commit -m "feat(control-plane): set policy API (canary soak, staleness limit) and C3 audit keys"
```

---

### Task 4: Every publish opens a rollout

Spec §4.2, §7.2. Inside C1's publish transaction, after the set lock: lock the open rollout, compute the cohort, supersede, insert the rollout with the policy's soak, and copy the policy's limit onto the revision. `rollout.mode = "immediate"` needs admin (403, audited). The response gains `kind`, `rollback_of`, `max_stale_seconds` and `rollout{id, mode, state, cohort_size, soak_seconds}`.

**Files:**
- Create: `python/control-plane/src/gateway_control/store/rollouts.py`
- Modify: `python/control-plane/src/gateway_control/logs.py`, `python/control-plane/src/gateway_control/publish.py`, `python/control-plane/src/gateway_control/store/revisions.py`, `python/control-plane/tests/test_publication.py`

**Interfaces:**
- Consumes: Task 2's `plan.create`, `plan.RolloutView`; Task 3's `set_policies_store.get`; C1's `publish.py` transaction and `revision_json`.
- Produces:
  - `store/rollouts.py`: `Rollout` (all columns, `.view() -> plan.RolloutView`), `get(conn, set_id, rollout_id)`, `lock(conn, set_id, rollout_id)` (`FOR UPDATE`), `newest(conn, set_id)`, `page(conn, set_id, before, limit)`, `open_ids(conn, states) -> list[tuple[UUID, UUID]]`, `create(conn, set_id, target_generation, *, requested_mode, actor, soak_seconds) -> tuple[Rollout, UUID | None]` (the superseded id), `promote(conn, rollout_id, actor)`, `halt(conn, rollout_id, actor, reasons)`, `set_state`, `set_gate`, `reset_gates(conn)`.
  - `store/revisions.insert(conn, set_id, generation, sha, document, actor, draft_version, *, max_stale_seconds, rollback_of=None)`; `Revision` gains `kind`, `rollback_of`, `max_stale_seconds`.
  - `publish.py`: `RolloutOption(mode: Literal['canary', 'immediate'] = 'canary')`, `rollout_details`, `rollout_summary`, `log_rollout_created`; log event `rollout_created{set_id, rollout_id, mode, state, target_generation, cohort_size}` (`logs.FIELDS` additions).

- [ ] **Step 1: Write the failing tests**

Patch for `python/control-plane/tests/test_publication.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_publication.py b/python/control-plane/tests/test_publication.py
index 48050b6..0bfaa7a 100644
--- a/python/control-plane/tests/test_publication.py
+++ b/python/control-plane/tests/test_publication.py
@@ -6,6 +6,7 @@ from __future__ import annotations
 import asyncio
 import copy
 import itertools
+import json
 import stat
 import threading
 import time
@@ -17,7 +18,7 @@ import httpx2
 import psycopg
 import psycopg.sql
 import pytest
-from conftest import create_set, example_document, execute, publish, put_draft, rows, run_app, validate
+from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, run_app, validate
 from fastapi import FastAPI
 from fastapi.testclient import TestClient
 
@@ -78,8 +79,9 @@ def test_publish_creates_generation_1(client: TestClient, roles: dict[str, dict[
     assert revision["document"] == variant(1) and revision["generation"] == 1
     assert rows(database, "SELECT document FROM revisions") == [(canonical_bytes(variant(1)),)]
     assert rows(database, "SELECT set_id::text, generation, delivered_at FROM outbox") == [(set_id, 1, None)]
+    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts")
     assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish'") == [
-        ("ok", {"draft_version": version, "content_sha256": sha, "generation": 1})
+        ("ok", {"draft_version": version, "content_sha256": sha, "generation": 1, "rollout_id": rollout_id, "rollout_mode": "immediate"})
     ]
     assert client.get(f"/api/v1/deployment-sets/{set_id}", headers=roles["editor"]).json()["generation"] == 1
 
@@ -231,10 +233,11 @@ def test_refusals_are_audited_with_their_code(client: TestClient, roles: dict[st
     assert publish(client, roles["publisher"], set_id, 0, version + 1).status_code == 412
     assert publish(client, roles["publisher"], set_id, 0, version).status_code == 201
     assert publish(client, roles["publisher"], set_id, 1, version).status_code == 409
+    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts")
     assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.publish' ORDER BY id") == [
         ("conflict", {"draft_version": version, "problem_code": "generation_conflict"}),
         ("conflict", {"draft_version": version + 1, "problem_code": "version_conflict"}),
-        ("ok", {"draft_version": version, "content_sha256": sha, "generation": 1}),
+        ("ok", {"draft_version": version, "content_sha256": sha, "generation": 1, "rollout_id": rollout_id, "rollout_mode": "immediate"}),
         ("conflict", {"draft_version": version, "content_sha256": sha, "problem_code": "no_changes"}),
     ]
 
@@ -255,7 +258,8 @@ def test_a_revision_is_the_exact_published_bytes(client: TestClient, roles: dict
     set_id = create_set(client, roles["admin"])
     version = ready_draft(client, roles, set_id, variant(1), 0)
     body = publish(client, roles["publisher"], set_id, 0, version).json()
-    assert set(body) == {"set_id", "generation", "content_sha256", "draft_version", "published_by", "published_at"}
+    assert set(body) == {"set_id", "generation", "content_sha256", "draft_version", "published_by", "published_at", "kind", "rollback_of",
+                         "max_stale_seconds", "rollout"}
     assert body["published_at"].endswith("Z")
     [(document, sha)] = rows(database, "SELECT document, content_sha256 FROM revisions")
     assert sha.hex() == body["content_sha256"] == sha256_hex(document)
@@ -466,8 +470,9 @@ def hold_the_set_row(dsn: str, set_id: str, strength: str = "NO KEY UPDATE") ->
 
 def nothing_was_published(database: str) -> bool:
     counts = rows(database, """SELECT (SELECT count(*) FROM revisions), (SELECT count(*) FROM outbox),
-                                      (SELECT count(*) FROM audit_log WHERE action = 'revision.publish' AND result = 'ok')""")
-    return counts == [(0, 0, 0)]
+                                      (SELECT count(*) FROM audit_log WHERE action = 'revision.publish' AND result = 'ok'),
+                                      (SELECT count(*) FROM rollouts)""")
+    return counts == [(0, 0, 0, 0)]
 
 
 def test_a_set_locked_for_5_seconds_is_set_busy(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
@@ -766,3 +771,129 @@ def test_the_outbox_keeps_its_rows(client: TestClient, roles: dict[str, dict[str
         with pytest.raises(psycopg.errors.RestrictViolation):
             rows(database, statement)
     assert rows(database, "SELECT count(*) FROM outbox") == [(1,)]
+
+
+# --- C3: every publish creates a rollout (C3 spec §4.2, §7.2) ------------------------------------
+
+
+def publish_with(client: TestClient, headers: dict[str, str], set_id: str, generation: int, version: int, mode: str) -> httpx2.Response:
+    return client.post(
+        f"/api/v1/deployment-sets/{set_id}/publish",
+        json={"draft_version": version, "rollout": {"mode": mode}},
+        headers={**headers, "If-Match": f'"{generation}"'},
+    )
+
+
+def canaries(database: str, set_id: str, *node_ids: str) -> None:
+    for node_id in node_ids:
+        register_node(database, node_id, set_id)
+    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = ANY(%s)", (list(node_ids),))
+
+
+def rollout_rows(database: str) -> list[tuple[Any, ...]]:
+    return rows(database, """SELECT target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by, promoted_by,
+                                    promoted_at IS NOT NULL, ended_at IS NOT NULL, version FROM rollouts ORDER BY target_generation""")
+
+
+def test_a_set_with_no_canary_node_rolls_out_at_once(
+    client: TestClient, roles: dict[str, dict[str, str]], database: str, capsys: pytest.CaptureFixture[str]
+) -> None:
+    set_id = create_set(client, roles["admin"])
+    register_node(database, "edge-1", set_id)
+    version = ready_draft(client, roles, set_id, variant(1), 0)
+    response = publish(client, roles["publisher"], set_id, 0, version)
+    assert response.status_code == 201, response.text
+    body = response.json()
+    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts")
+    assert body["rollout"] == {"id": rollout_id, "mode": "immediate", "state": "promoted", "cohort_size": 0, "soak_seconds": 300}
+    assert (body["kind"], body["rollback_of"], body["max_stale_seconds"]) == ("publish", None, None)
+    assert rollout_rows(database) == [(1, None, "immediate", "promoted", [], 300, "pub", "pub", True, True, 1)]
+    [created] = [json.loads(line) for line in capsys.readouterr().err.splitlines() if '"rollout_created"' in line]
+    assert {k: created[k] for k in ("set_id", "rollout_id", "mode", "state", "target_generation", "cohort_size")} == {
+        "set_id": set_id, "rollout_id": rollout_id, "mode": "immediate", "state": "promoted", "target_generation": 1, "cohort_size": 0,
+    }
+
+
+def test_canary_nodes_open_a_canary_rollout_with_the_policy_soak_and_limit(
+    client: TestClient, roles: dict[str, dict[str, str]], database: str
+) -> None:
+    set_id = create_set(client, roles["admin"])
+    canaries(database, set_id, "edge-c")
+    register_node(database, "edge-1", set_id)
+    policy = client.put(f"/api/v1/deployment-sets/{set_id}/policy", json={"canary_soak_seconds": 5, "max_stale_seconds": 1800},
+                        headers={**roles["admin"], "If-Match": '"0"'})
+    assert policy.status_code == 200, policy.text
+    version = ready_draft(client, roles, set_id, variant(1), 0)
+    body = publish(client, roles["publisher"], set_id, 0, version).json()
+    assert {k: body["rollout"][k] for k in ("mode", "state", "cohort_size", "soak_seconds")} == {
+        "mode": "canary", "state": "canary", "cohort_size": 1, "soak_seconds": 5,
+    }
+    assert body["max_stale_seconds"] == 1800
+    assert rollout_rows(database) == [(1, None, "canary", "canary", ["edge-c"], 5, "pub", None, False, False, 1)]
+    listed = client.get(f"/api/v1/deployment-sets/{set_id}/revisions", headers=roles["editor"]).json()["items"]
+    assert [(r["kind"], r["rollback_of"], r["max_stale_seconds"]) for r in listed] == [("publish", None, 1800)]
+    one = client.get(f"/api/v1/deployment-sets/{set_id}/revisions/1", headers=roles["editor"]).json()
+    assert (one["kind"], one["rollback_of"], one["max_stale_seconds"]) == ("publish", None, 1800)
+
+
+def test_a_newer_publish_supersedes_the_open_rollout_and_keeps_its_cohort(
+    client: TestClient, roles: dict[str, dict[str, str]], database: str
+) -> None:
+    set_id = create_set(client, roles["admin"])
+    canaries(database, set_id, "edge-c")
+    register_node(database, "edge-1", set_id)
+    version = ready_draft(client, roles, set_id, variant(1), 0)
+    first = publish(client, roles["publisher"], set_id, 0, version).json()["rollout"]
+    # Unflagged during the open rollout: still in the next cohort, so it is never sent a lower revision.
+    execute(database, "UPDATE node_identities SET canary = false WHERE node_id = 'edge-c'")
+    version = ready_draft(client, roles, set_id, variant(2), version)
+    second = publish(client, roles["publisher"], set_id, 1, version).json()["rollout"]
+    assert (second["mode"], second["state"], second["cohort_size"]) == ("canary", "canary", 1)
+    version = ready_draft(client, roles, set_id, variant(3), version)
+    third = publish_with(client, roles["admin"], set_id, 2, version, "immediate").json()["rollout"]
+    assert (third["mode"], third["state"]) == ("immediate", "promoted")
+    canaries(database, set_id, "edge-d")
+    version = ready_draft(client, roles, set_id, variant(4), version)
+    fourth = publish(client, roles["publisher"], set_id, 3, version).json()["rollout"]
+    assert (fourth["state"], fourth["cohort_size"]) == ("canary", 1)
+    assert rows(database, "SELECT target_generation, baseline_generation, state, cohort, version, ended_at IS NOT NULL FROM rollouts ORDER BY 1") == [
+        (1, None, "superseded", ["edge-c"], 2, True),
+        (2, None, "superseded", ["edge-c"], 2, True),
+        (3, None, "promoted", [], 1, True),
+        (4, 3, "canary", ["edge-d"], 1, False),
+    ]
+    details = [d for (d,) in rows(database, "SELECT details FROM audit_log WHERE action = 'revision.publish' AND result = 'ok' ORDER BY id")]
+    assert [d.get("superseded_rollout_id") for d in details] == [None, first["id"], second["id"], None]
+    assert [d["rollout_id"] for d in details] == [first["id"], second["id"], third["id"], fourth["id"]]
+    assert [d["rollout_mode"] for d in details] == ["canary", "canary", "immediate", "canary"]
+
+
+def test_immediate_needs_admin(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
+    set_id = create_set(client, roles["admin"])
+    canaries(database, set_id, "edge-c")
+    version = ready_draft(client, roles, set_id, variant(1), 0)
+    denied = publish_with(client, roles["publisher"], set_id, 0, version, "immediate")
+    assert (denied.status_code, denied.json()["code"], denied.json()["required_role"]) == (403, "forbidden", "admin")
+    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'revision.publish'") == [
+        ("pub", "publisher", "denied", {"draft_version": version, "rollout_mode": "immediate", "problem_code": "forbidden"})
+    ]
+    assert nothing_was_published(database)
+    explicit_canary = publish_with(client, roles["publisher"], set_id, 0, version, "canary")
+    assert (explicit_canary.status_code, explicit_canary.json()["rollout"]["mode"]) == (201, "canary")
+    version = ready_draft(client, roles, set_id, variant(2), version)
+    allowed = publish_with(client, roles["admin"], set_id, 1, version, "immediate")
+    assert (allowed.status_code, allowed.json()["rollout"]["mode"], allowed.json()["rollout"]["state"]) == (201, "immediate", "promoted")
+    assert rows(database, "SELECT target_generation, state FROM rollouts ORDER BY 1") == [(1, "superseded"), (2, "promoted")]
+
+
+@pytest.mark.parametrize(
+    ("rollout", "pointer"),
+    [({"mode": "fast"}, "/rollout/mode"), ({"mode": "canary", "percent": 10}, "/rollout/percent"), ("immediate", "/rollout")],
+)
+def test_the_rollout_option_is_strict(client: TestClient, roles: dict[str, dict[str, str]], rollout: Any, pointer: str) -> None:
+    set_id = create_set(client, roles["admin"])
+    version = ready_draft(client, roles, set_id, variant(1), 0)
+    response = client.post(f"/api/v1/deployment-sets/{set_id}/publish", json={"draft_version": version, "rollout": rollout},
+                           headers={**roles["admin"], "If-Match": '"0"'})
+    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
+    assert [e["pointer"] for e in response.json()["errors"]] == [pointer]
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_publication.py)
```

Expected:

```text
FAILED tests/test_publication.py::test_publish_creates_generation_1 - ValueEr...
FAILED tests/test_publication.py::test_refusals_are_audited_with_their_code
FAILED tests/test_publication.py::test_a_revision_is_the_exact_published_bytes
FAILED tests/test_publication.py::test_a_set_with_no_canary_node_rolls_out_at_once
FAILED tests/test_publication.py::test_canary_nodes_open_a_canary_rollout_with_the_policy_soak_and_limit
FAILED tests/test_publication.py::test_a_newer_publish_supersedes_the_open_rollout_and_keeps_its_cohort
FAILED tests/test_publication.py::test_immediate_needs_admin - KeyError: 'req...
FAILED tests/test_publication.py::test_the_rollout_option_is_strict[rollout0-/rollout/mode]
... (1 more)
9 failed, 34 passed
```

- [ ] **Step 3: Implement**

Patch for `python/control-plane/src/gateway_control/logs.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/logs.py b/python/control-plane/src/gateway_control/logs.py
index b1ab818..d512218 100644
--- a/python/control-plane/src/gateway_control/logs.py
+++ b/python/control-plane/src/gateway_control/logs.py
@@ -41,6 +41,15 @@ FIELDS = (
     "error_codes",
     "count",
     "port",
+    # C3 rollouts
+    "rollout_id",
+    "mode",
+    "state",
+    "target_generation",
+    "cohort_size",
+    "from",
+    "to",
+    "open",
 )
 
 
```

Patch for `python/control-plane/src/gateway_control/publish.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/publish.py b/python/control-plane/src/gateway_control/publish.py
index 59b0a56..8190588 100644
--- a/python/control-plane/src/gateway_control/publish.py
+++ b/python/control-plane/src/gateway_control/publish.py
@@ -3,14 +3,15 @@
 `PUT .../draft` is a compare-and-set on the draft version. `POST .../publish` runs in one
 transaction: lock the set row, check the generation (`If-Match`), the draft version, that the exact
 content passed `gatewayd check` with the running gatewayd version, that it differs from the current
-revision, then insert the revision, its audit row and its outbox row (with NOTIFY) and commit.
+revision, then insert the revision, its rollout (C3 §4.2), its audit row and its outbox row (with
+NOTIFY) and commit. `rollout.mode = "immediate"` skips the canary and needs admin (C3 §7.2).
 """
 
 from __future__ import annotations
 
 import json
 from dataclasses import replace
-from typing import Any
+from typing import Any, Literal
 from uuid import UUID
 
 import psycopg
@@ -19,12 +20,15 @@ from fastapi.responses import JSONResponse
 from pydantic import BaseModel, ConfigDict, Field
 
 from gateway_control.audit import audited, write
+from gateway_control.logs import log
 from gateway_control.problems import Problem, if_match_of, parse_if_match, read_json
-from gateway_control.rbac import SetAccess, set_access
+from gateway_control.rbac import SetAccess, forbidden, meets, set_access
 from gateway_control.services import get_services
 from gateway_control.store import drafts as drafts_store
 from gateway_control.store import outbox as outbox_store
 from gateway_control.store import revisions as revisions_store
+from gateway_control.store import rollouts as rollouts_store
+from gateway_control.store import set_policies as policies_store
 from gateway_control.store import sets as sets_store
 from gateway_control.store import validations as validations_store
 from gateway_control.store.drafts import MAX_DOCUMENT_BYTES, canonical_bytes, sha256_hex
@@ -106,10 +110,16 @@ async def put_draft(request: Request, access: SetAccess = Depends(set_access("ed
     return JSONResponse(body_out, headers={"ETag": f'"{draft.version}"'})
 
 
+class RolloutOption(BaseModel):
+    model_config = ConfigDict(extra="forbid")
+    mode: Literal["canary", "immediate"] = "canary"
+
+
 class PublishBody(BaseModel):
     model_config = ConfigDict(extra="forbid")
     # Strict: the version the publisher reviewed is a JSON integer, not "1", 1.0 or true.
     draft_version: int = Field(ge=0, strict=True)
+    rollout: RolloutOption | None = None
 
 
 async def before_commit(conn: Connection, set_id: UUID, generation: int) -> None:
@@ -124,7 +134,12 @@ async def publish(request: Request, access: SetAccess = Depends(set_access("publ
     async with audited(services.db, entry):
         expected_generation = parse_if_match(if_match_of(request))
         body = await read_json(request, PublishBody)
+        requested_mode = body.rollout.mode if body.rollout is not None else "canary"
         entry.details["draft_version"] = body.draft_version
+        if body.rollout is not None:
+            entry.details["rollout_mode"] = requested_mode
+        if requested_mode == "immediate" and not meets(access.role, "admin"):
+            raise forbidden("admin")  # skipping every canary is an admin's call (C3 §2.3 item 2)
         async with services.db.connection() as conn, conn.transaction():
             # Explicit, so a server default of REPEATABLE READ or SERIALIZABLE cannot make the reads
             # below use a snapshot from before the set lock was granted.
@@ -152,22 +167,57 @@ async def publish(request: Request, access: SetAccess = Depends(set_access("publ
             latest = await revisions_store.latest(conn, set_id)
             if latest is not None and latest.content_sha256.hex() == sha:
                 raise Problem(409, "no_changes", "The draft equals the current revision.")
+            policy = await policies_store.get(conn, set_id)
             revision = await revisions_store.insert(
-                conn, set_id, generation + 1, bytes.fromhex(sha), draft.document, access.caller.subject, draft.version
+                conn, set_id, generation + 1, bytes.fromhex(sha), draft.document, access.caller.subject, draft.version,
+                max_stale_seconds=policy.max_stale_seconds,
+            )
+            rollout, superseded = await rollouts_store.create(
+                conn, set_id, revision.generation, requested_mode=requested_mode, actor=access.caller.subject,
+                soak_seconds=policy.canary_soak_seconds,
             )
-            # The generation goes only on the row committed with the revision; if the commit fails,
-            # the `error` row written by `audited` does not name a generation that does not exist.
-            await write(conn, replace(entry, details={**entry.details, "generation": revision.generation}), "ok")
+            # The generation and the rollout go only on the row committed with them; if the commit
+            # fails, the `error` row written by `audited` does not name what does not exist.
+            committed = {**entry.details, **rollout_details(revision.generation, rollout, superseded)}
+            await write(conn, replace(entry, details=committed), "ok")
             await outbox_store.insert(conn, set_id, revision.generation)
             await before_commit(conn, set_id, revision.generation)
+    log_rollout_created(rollout)
     location = f"/api/v1/deployment-sets/{set_id}/revisions/{revision.generation}"
+    summary = {**rollout_summary(rollout), "cohort_size": len(rollout.cohort), "soak_seconds": rollout.soak_seconds}
     return JSONResponse(
-        revision_json(revision),
+        {**revision_json(revision), "rollout": summary},
         status_code=201,
         headers={"Location": location, "ETag": f'"{revision.generation}"'},
     )
 
 
+def rollout_details(generation: int, rollout: rollouts_store.Rollout, superseded: UUID | None) -> dict[str, Any]:
+    """Audit details of a publish or rollback committed with its rollout (C3 §7.4)."""
+    return {
+        "generation": generation,
+        "rollout_id": str(rollout.id),
+        "rollout_mode": rollout.mode,
+        "superseded_rollout_id": str(superseded) if superseded is not None else None,
+    }
+
+
+def rollout_summary(rollout: rollouts_store.Rollout) -> dict[str, Any]:
+    return {"id": str(rollout.id), "mode": rollout.mode, "state": rollout.state}
+
+
+def log_rollout_created(rollout: rollouts_store.Rollout) -> None:
+    log(
+        "rollout_created",
+        set_id=rollout.set_id,
+        rollout_id=rollout.id,
+        mode=rollout.mode,
+        state=rollout.state,
+        target_generation=rollout.target_generation,
+        cohort_size=len(rollout.cohort),
+    )
+
+
 def revision_json(revision: revisions_store.Revision) -> dict[str, Any]:
     body: dict[str, Any] = {
         "set_id": str(revision.set_id),
@@ -176,6 +226,9 @@ def revision_json(revision: revisions_store.Revision) -> dict[str, Any]:
         "draft_version": revision.draft_version,
         "published_by": revision.published_by,
         "published_at": utc_iso(revision.published_at),
+        "kind": revision.kind,
+        "rollback_of": revision.rollback_of,
+        "max_stale_seconds": revision.max_stale_seconds,
     }
     if revision.document is not None:
         body["document"] = json.loads(revision.document)
```

Patch for `python/control-plane/src/gateway_control/store/revisions.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/store/revisions.py b/python/control-plane/src/gateway_control/store/revisions.py
index 97f4039..270ed1e 100644
--- a/python/control-plane/src/gateway_control/store/revisions.py
+++ b/python/control-plane/src/gateway_control/store/revisions.py
@@ -1,4 +1,7 @@
-"""`revisions` (spec §5.1): immutable, gapless generations per set (the trigger enforces both)."""
+"""`revisions` (spec §5.1): immutable, gapless generations per set (the trigger enforces both).
+
+C3 (§6): `kind` is `publish` or `rollback` (with `rollback_of`, the generation whose content it
+republishes); `max_stale_seconds` is the set policy's limit when the revision was inserted."""
 
 from __future__ import annotations
 
@@ -17,10 +20,13 @@ class Revision:
     published_by: str
     published_at: datetime
     draft_version: int
+    kind: str = "publish"
+    rollback_of: int | None = None
+    max_stale_seconds: int | None = None
     document: bytes | None = None
 
 
-_META = "set_id, generation, content_sha256, published_by, published_at, draft_version"
+_META = "set_id, generation, content_sha256, published_by, published_at, draft_version, kind, rollback_of, max_stale_seconds"
 
 
 async def current_generation(conn: Connection, set_id: UUID) -> int:
@@ -39,12 +45,24 @@ async def latest(conn: Connection, set_id: UUID) -> Revision | None:
 
 
 async def insert(
-    conn: Connection, set_id: UUID, generation: int, sha: bytes, document: bytes, actor: str, draft_version: int
+    conn: Connection,
+    set_id: UUID,
+    generation: int,
+    sha: bytes,
+    document: bytes,
+    actor: str,
+    draft_version: int,
+    *,
+    max_stale_seconds: int | None,
+    rollback_of: int | None = None,
 ) -> Revision:
+    """A `publish` revision, or a `rollback` one when `rollback_of` is given."""
     cursor = await conn.execute(
-        f"""INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
-            VALUES (%s, %s, %s, %s, %s, %s) RETURNING {_META}""",
-        (set_id, generation, sha, document, actor, draft_version),
+        f"""INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version, kind,
+                                   rollback_of, max_stale_seconds)
+            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING {_META}""",
+        (set_id, generation, sha, document, actor, draft_version, "publish" if rollback_of is None else "rollback",
+         rollback_of, max_stale_seconds),
     )
     row = await cursor.fetchone()
     assert row is not None
```

Create `python/control-plane/src/gateway_control/store/rollouts.py`:

```python
"""`rollouts` (C3 spec §4, §6): one per revision, created in the publish or rollback transaction.

At most one rollout per set is open (`canary`, `blocked`, `halted`); the 0003 trigger enforces the
legal transitions and moves `version` (the ETag) by one on every state change. Lock order: publish
and rollback lock the set row, then the open rollout row (`create`); promote, halt and the
distributor lock only the rollout row (`lock`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from gateway_control import plan
from gateway_control.store.pool import Connection


@dataclass(frozen=True)
class Rollout:
    id: UUID
    set_id: UUID
    target_generation: int
    baseline_generation: int | None
    mode: str
    state: str
    cohort: list[str]
    soak_seconds: int
    gate_since: datetime | None
    version: int
    halt_reason: list[dict[str, Any]] | None
    created_by: str
    created_at: datetime
    promoted_by: str | None
    promoted_at: datetime | None
    halted_by: str | None
    ended_at: datetime | None

    def view(self) -> plan.RolloutView:
        return plan.RolloutView(self.state, self.target_generation, self.baseline_generation, frozenset(self.cohort))


_COLUMNS = """id, set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, gate_since, version,
              halt_reason, created_by, created_at, promoted_by, promoted_at, halted_by, ended_at"""
_OPEN = "('canary', 'blocked', 'halted')"


async def get(conn: Connection, set_id: UUID, rollout_id: UUID) -> Rollout | None:
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM rollouts WHERE id = %s AND set_id = %s", (rollout_id, set_id))
    row = await cursor.fetchone()
    return Rollout(**row) if row else None


async def lock(conn: Connection, set_id: UUID, rollout_id: UUID) -> Rollout | None:
    """The rollout row, locked for the rest of the transaction (promote, halt, the distributor)."""
    cursor = await conn.execute(
        f"SELECT {_COLUMNS} FROM rollouts WHERE id = %s AND set_id = %s FOR UPDATE", (rollout_id, set_id)
    )
    row = await cursor.fetchone()
    return Rollout(**row) if row else None


async def newest(conn: Connection, set_id: UUID) -> Rollout | None:
    """The rollout of the set's newest revision: what decides each node's desired revision."""
    cursor = await conn.execute(
        f"SELECT {_COLUMNS} FROM rollouts WHERE set_id = %s ORDER BY target_generation DESC LIMIT 1", (set_id,)
    )
    row = await cursor.fetchone()
    return Rollout(**row) if row else None


async def page(conn: Connection, set_id: UUID, before: int | None, limit: int) -> list[Rollout]:
    """Newest first by target generation."""
    cursor = await conn.execute(
        f"""SELECT {_COLUMNS} FROM rollouts WHERE set_id = %s AND (%s::bigint IS NULL OR target_generation < %s)
            ORDER BY target_generation DESC LIMIT %s""",
        (set_id, before, before, limit),
    )
    return [Rollout(**row) for row in await cursor.fetchall()]


async def open_ids(conn: Connection, states: tuple[str, ...]) -> list[tuple[UUID, UUID]]:
    """(set id, rollout id) of every rollout in one of `states`."""
    cursor = await conn.execute("SELECT set_id, id FROM rollouts WHERE state = ANY(%s) ORDER BY set_id", (list(states),))
    return [(row["set_id"], row["id"]) for row in await cursor.fetchall()]


async def create(
    conn: Connection, set_id: UUID, target_generation: int, *, requested_mode: str, actor: str, soak_seconds: int
) -> tuple[Rollout, UUID | None]:
    """§4.2, inside the publish or rollback transaction after the set lock. Returns the new rollout
    and the id of the open rollout it superseded (None when there was none)."""
    cursor = await conn.execute(f"SELECT {_COLUMNS} FROM rollouts WHERE set_id = %s AND state IN {_OPEN} FOR UPDATE", (set_id,))
    row = await cursor.fetchone()
    open_rollout = Rollout(**row) if row else None
    cursor = await conn.execute(
        "SELECT max(target_generation) AS baseline FROM rollouts WHERE set_id = %s AND state = 'promoted'", (set_id,)
    )
    baseline_row = await cursor.fetchone()
    baseline = baseline_row["baseline"] if baseline_row else None
    cursor = await conn.execute("SELECT node_id, canary FROM node_identities WHERE set_id = %s", (set_id,))
    nodes = await cursor.fetchall()
    created = plan.create(
        requested_mode,
        [n["node_id"] for n in nodes if n["canary"]],
        open_rollout.cohort if open_rollout is not None else (),
        [n["node_id"] for n in nodes],
    )
    if open_rollout is not None:
        await conn.execute(
            "UPDATE rollouts SET state = 'superseded', ended_at = now(), version = version + 1 WHERE id = %s",
            (open_rollout.id,),
        )
    promoted = created.state == "promoted"
    cursor = await conn.execute(
        f"""INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by,
                                  promoted_by, promoted_at, ended_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END)
            RETURNING {_COLUMNS}""",
        (set_id, target_generation, baseline, created.mode, created.state, list(created.cohort), soak_seconds, actor,
         actor if promoted else None, promoted, promoted),
    )
    inserted = await cursor.fetchone()
    assert inserted is not None
    return Rollout(**inserted), open_rollout.id if open_rollout is not None else None


async def promote(conn: Connection, rollout_id: UUID, actor: str) -> Rollout:
    cursor = await conn.execute(
        f"""UPDATE rollouts SET state = 'promoted', version = version + 1, promoted_by = %s, promoted_at = now(), ended_at = now()
            WHERE id = %s RETURNING {_COLUMNS}""",
        (actor, rollout_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return Rollout(**row)


async def halt(conn: Connection, rollout_id: UUID, actor: str, reasons: list[dict[str, Any]]) -> Rollout:
    cursor = await conn.execute(
        f"""UPDATE rollouts SET state = 'halted', version = version + 1, halted_by = %s, halt_reason = %s, gate_since = NULL
            WHERE id = %s RETURNING {_COLUMNS}""",
        (actor, Jsonb(reasons[: plan.MAX_HALT_REASONS]), rollout_id),
    )
    row = await cursor.fetchone()
    assert row is not None
    return Rollout(**row)


async def set_state(conn: Connection, rollout_id: UUID, state: str) -> None:
    """`canary` <-> `blocked`; the gate restarts from closed."""
    await conn.execute(
        "UPDATE rollouts SET state = %s, version = version + 1, gate_since = NULL WHERE id = %s", (state, rollout_id)
    )


async def set_gate(conn: Connection, rollout_id: UUID, gate_since: datetime | None) -> None:
    """The gate opened (a time) or closed (None); the version does not move."""
    await conn.execute("UPDATE rollouts SET gate_since = %s WHERE id = %s", (gate_since, rollout_id))


async def reset_gates(conn: Connection) -> None:
    """At distributor startup: every node is marked disconnected, so every soak restarts (§4.4)."""
    await conn.execute("UPDATE rollouts SET gate_since = NULL WHERE state IN ('canary', 'blocked') AND gate_since IS NOT NULL")
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_publication.py)
```

Expected:

```text
43 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
774 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/logs.py \
  python/control-plane/src/gateway_control/publish.py \
  python/control-plane/src/gateway_control/store/revisions.py \
  python/control-plane/src/gateway_control/store/rollouts.py \
  python/control-plane/tests/test_publication.py
git commit -m "feat(control-plane): every publish opens a rollout (cohort, supersede, immediate needs admin, staleness limit on the revision)"
```

---

### Task 5: Rollback republishes an old revision as a new generation

Spec §5. `POST /deployment-sets/{id}/rollback` (admin: it skips the canary, as `immediate` does; owner decision 2026-12-16) in `publish.py` (K10): re-validate with the running `gatewayd`, then one transaction as publish, `kind = 'rollback'`, an `immediate` promoted rollout that supersedes any open one, optional `reset_draft`.

**Files:**
- Create: `python/control-plane/tests/test_rollback.py`
- Modify: `python/control-plane/src/gateway_control/publish.py`

**Interfaces:**
- Consumes: Task 4's `rollouts_store.create`, `revisions_store.insert(..., rollback_of=)`, `rollout_details`; C1's validator (`validate.py`, imported lazily because it imports `publish`).
- Produces:
  - `RollbackBody(generation: int ≥ 1 strict, reset_draft: StrictBool = False, draft_version: int | None ≥ 0 strict)`; 422 `request_invalid` code `draft_version_rule` pointer `/draft_version` when `draft_version` is present without `reset_draft` or missing with it.
  - Route `POST /api/v1/deployment-sets/{set_id}/rollback` → 201 with `Location`, `ETag`, `revision_json + rollout{id, mode, state} + draft_differs`; 404 `revision_not_found`, 422 `revision_invalid` (audited `invalid`), 412 `generation_conflict`, 409 `not_validated`/`no_changes`, 412 `version_conflict` (draft), 503 `set_busy`. Audit `revision.rollback` with `generation`, `rollback_of`, `content_sha256`, `rollout_id`, `superseded_rollout_id`, `reset_draft`, `draft_version` (when reset).

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_rollback.py`:

```python
"""Rollback (C3 spec §5, §16.4): old content republished as a new generation, re-validated with the
running gatewayd, to every node at once; the draft untouched unless `reset_draft` is asked."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, validate
from fastapi.testclient import TestClient

from gateway_control.store.drafts import canonical_bytes
from gateway_control.validate import GatewaydRunner


@pytest.fixture
def roles(token_for: Callable[..., dict[str, str]]) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
    }


def variant(n: int) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"variant-{n}"
    return document


def sha_of(document: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(document)).hexdigest()


def rollback(client: TestClient, headers: dict[str, str], set_id: str, generation: int, body: dict[str, Any]) -> httpx2.Response:
    return client.post(f"/api/v1/deployment-sets/{set_id}/rollback", json=body, headers={**headers, "If-Match": f'"{generation}"'})


def set_limit(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, limit: int | None) -> None:
    current = client.get(f"/api/v1/deployment-sets/{set_id}/policy", headers=roles["admin"])
    response = client.put(f"/api/v1/deployment-sets/{set_id}/policy", json={"canary_soak_seconds": 0, "max_stale_seconds": limit},
                          headers={**roles["admin"], "If-Match": current.headers["ETag"]})
    assert response.status_code == 200, response.text


def published(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, count: int) -> int:
    """Publishes variant(1) .. variant(count) as generations 1 .. count; returns the draft version."""
    version = 0
    for n in range(1, count + 1):
        response = put_draft(client, roles["editor"], set_id, variant(n), version)
        version = response.json()["version"]
        assert validate(client, roles["editor"], set_id).json()["valid"] is True
        assert publish(client, roles["publisher"], set_id, n - 1, version).status_code == 201
    return version


def nothing_changed(database: str, generations: int) -> bool:
    return rows(database, """SELECT (SELECT max(generation) FROM revisions), (SELECT count(*) FROM outbox),
                                    (SELECT count(*) FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok')""") == [
        (generations, generations, 0)
    ]


def test_rollback_republishes_old_content_as_a_new_generation_to_every_node(
    client: TestClient, roles: dict[str, dict[str, str]], database: str
) -> None:
    set_id = create_set(client, roles["admin"])
    set_limit(client, roles, set_id, 1800)
    published(client, roles, set_id, 2)
    register_node(database, "edge-c", set_id)
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-c'")
    draft_version = published_third(client, roles, set_id)
    # The canary of g3 was halted; a rollback supersedes it.
    execute(database, "UPDATE rollouts SET state = 'halted', version = version + 1 WHERE target_generation = 3")
    [(halted_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE target_generation = 3")
    set_limit(client, roles, set_id, 3600)

    response = rollback(client, roles["admin"], set_id, 3, {"generation": 1})
    assert response.status_code == 201, response.text
    assert (response.headers["Location"], response.headers["ETag"]) == (f"/api/v1/deployment-sets/{set_id}/revisions/4", '"4"')
    body = response.json()
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE target_generation = 4")
    assert {k: body[k] for k in ("generation", "content_sha256", "kind", "rollback_of", "max_stale_seconds", "draft_version", "published_by")} == {
        "generation": 4, "content_sha256": sha_of(variant(1)), "kind": "rollback", "rollback_of": 1,
        "max_stale_seconds": 3600, "draft_version": 1, "published_by": "root",
    }
    assert body["rollout"] == {"id": rollout_id, "mode": "immediate", "state": "promoted"}
    assert body["draft_differs"] is True
    assert rows(database, "SELECT generation, kind, rollback_of, max_stale_seconds FROM revisions ORDER BY generation") == [
        (1, "publish", None, 1800), (2, "publish", None, 1800), (3, "publish", None, 1800), (4, "rollback", 1, 3600),
    ]
    assert rows(database, "SELECT target_generation, baseline_generation, mode, state, cohort, promoted_by FROM rollouts ORDER BY 1") == [
        (1, None, "immediate", "promoted", [], "pub"),
        (2, 1, "immediate", "promoted", [], "pub"),
        (3, 2, "canary", "superseded", ["edge-c"], None),
        (4, 2, "immediate", "promoted", [], "root"),
    ]
    assert rows(database, "SELECT version, document IS NOT NULL FROM drafts WHERE set_id = %s", (set_id,)) == [(draft_version, True)]
    assert rows(database, "SELECT generation FROM outbox ORDER BY id") == [(1,), (2,), (3,), (4,)]
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'revision.rollback'") == [
        ("root", "admin", "ok", {
            "generation": 4, "rollback_of": 1, "content_sha256": sha_of(variant(1)), "reset_draft": False,
            "rollout_id": rollout_id, "superseded_rollout_id": halted_id,
        })
    ]
    listed = client.get(f"/api/v1/deployment-sets/{set_id}/revisions", headers=roles["editor"]).json()["items"]
    assert [(r["generation"], r["kind"], r["rollback_of"]) for r in listed] == [(4, "rollback", 1), (3, "publish", None), (2, "publish", None), (1, "publish", None)]


def published_third(client: TestClient, roles: dict[str, dict[str, str]], set_id: str) -> int:
    response = put_draft(client, roles["editor"], set_id, variant(3), 2)
    version = response.json()["version"]
    assert validate(client, roles["editor"], set_id).json()["valid"] is True
    assert publish(client, roles["publisher"], set_id, 2, version).json()["rollout"]["state"] == "canary"
    return version


def test_reset_draft_sets_the_draft_to_the_rolled_back_content(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    version = published(client, roles, set_id, 2)
    stale = rollback(client, roles["admin"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version - 1})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", f'"{version}"')
    assert nothing_changed(database, 2)
    assert rows(database, "SELECT result, details FROM audit_log WHERE action = 'revision.rollback'") == [
        ("conflict", {"rollback_of": 1, "reset_draft": True, "draft_version": version - 1, "content_sha256": sha_of(variant(1)),
                      "problem_code": "version_conflict"})
    ]

    response = rollback(client, roles["admin"], set_id, 2, {"generation": 1, "reset_draft": True, "draft_version": version})
    assert response.status_code == 201, response.text
    assert response.json()["draft_differs"] is False
    draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=roles["editor"])
    assert (draft.json()["version"], draft.json()["document"], draft.json()["content_sha256"]) == (version + 1, variant(1), sha_of(variant(1)))
    assert draft.json()["updated_by"] == "root"
    [(details,)] = rows(database, "SELECT details FROM audit_log WHERE action = 'revision.rollback' AND result = 'ok'")
    assert (details["reset_draft"], details["draft_version"], details["generation"]) == (True, version, 3)


def test_rollback_refusals(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    same = rollback(client, roles["admin"], set_id, 2, {"generation": 2})
    assert (same.status_code, same.json()["code"]) == (409, "no_changes")
    stale = rollback(client, roles["admin"], set_id, 1, {"generation": 1})
    assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "generation_conflict", '"2"')
    missing = client.post(f"/api/v1/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers=roles["admin"])
    assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
    publisher = rollback(client, roles["publisher"], set_id, 2, {"generation": 1})
    assert (publisher.status_code, publisher.json()["code"], publisher.json()["required_role"]) == (403, "forbidden", "admin")
    editor = rollback(client, roles["editor"], set_id, 2, {"generation": 1})
    assert (editor.status_code, editor.json()["code"], editor.json()["required_role"]) == (403, "forbidden", "admin")
    unknown = rollback(client, roles["admin"], set_id, 2, {"generation": 9})
    assert (unknown.status_code, unknown.json()["code"]) == (404, "revision_not_found")
    assert nothing_changed(database, 2)
    assert rows(database, "SELECT actor, result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("root", "conflict", "no_changes"), ("root", "conflict", "generation_conflict"), ("root", "conflict", "precondition_required"),
        ("pub", "denied", "forbidden"), ("ed", "denied", "forbidden"),
    ]


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({}, "/generation"),
        ({"generation": 0}, "/generation"),
        ({"generation": "1"}, "/generation"),
        ({"generation": 1, "reset_draft": "true"}, "/reset_draft"),
        ({"generation": 1, "reset_draft": True}, "/draft_version"),
        ({"generation": 1, "draft_version": 2}, "/draft_version"),
        ({"generation": 1, "reset_draft": False, "draft_version": 2}, "/draft_version"),
        ({"generation": 1, "rollout": {"mode": "canary"}}, "/rollout"),
    ],
)
def test_the_body_is_strict(client: TestClient, roles: dict[str, dict[str, str]], body: dict[str, Any], pointer: str) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 1)
    response = rollback(client, roles["admin"], set_id, 1, body)
    assert (response.status_code, response.json()["code"]) == (422, "request_invalid")
    assert [e["pointer"] for e in response.json()["errors"]] == [pointer]


def counting_gatewayd(fake_gatewayd: Callable[[str], Path], calls: Path, *, valid: bool) -> GatewaydRunner:
    """A fake gatewayd that appends a line to `calls` per check and answers valid or invalid."""
    verdict = "print(json.dumps({'valid': True}))" if valid else (
        "print(json.dumps({'valid': False, 'errors': [{'code': 'ROUTE_INVALID', 'pointer': '/spec/routes/0', 'message': 'bad route'}]}))\n"
        "sys.exit(1)"
    )
    return GatewaydRunner(fake_gatewayd(f"open({str(calls)!r}, 'a').write('check\\n')\n{verdict}"))


def test_content_the_running_gatewayd_rejects_is_revision_invalid(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str, tmp_path: Path,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    calls = tmp_path / "calls"
    upgraded = make_client(runner=counting_gatewayd(fake_gatewayd, calls, valid=False))
    for _ in range(2):  # the second answer comes from the stored result
        response = rollback(upgraded, roles["admin"], set_id, 2, {"generation": 1})
        assert (response.status_code, response.json()["code"]) == (422, "revision_invalid")
        assert response.json()["errors"] == [{"code": "ROUTE_INVALID", "pointer": "/spec/routes/0", "message": "bad route"}]
    assert calls.read_text() == "check\n"
    assert rows(database, "SELECT valid FROM validations WHERE content_sha256 = %s AND gatewayd_version = 'gatewayd fake'",
                (bytes.fromhex(sha_of(variant(1))),)) == [(False,)]
    assert nothing_changed(database, 2)
    assert rows(database, "SELECT actor, result, details FROM audit_log WHERE action = 'revision.rollback' ORDER BY id") == [
        ("root", "invalid", {"rollback_of": 1, "reset_draft": False, "content_sha256": sha_of(variant(1)), "valid": False,
                            "error_count": 1, "error_codes": ["ROUTE_INVALID"]}),
    ] * 2


def test_content_never_validated_with_the_running_gatewayd_is_checked_once(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str, tmp_path: Path,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    calls = tmp_path / "calls"
    upgraded = make_client(runner=counting_gatewayd(fake_gatewayd, calls, valid=True))
    assert rollback(upgraded, roles["admin"], set_id, 2, {"generation": 1}).status_code == 201
    assert calls.read_text() == "check\n"
    assert rows(database, "SELECT valid FROM validations WHERE content_sha256 = %s AND gatewayd_version = 'gatewayd fake'",
                (bytes.fromhex(sha_of(variant(1))),)) == [(True,)]
    assert rollback(upgraded, roles["admin"], set_id, 3, {"generation": 2}).status_code == 201
    assert rollback(upgraded, roles["admin"], set_id, 4, {"generation": 3}).status_code == 201  # g3 holds g1's content
    assert calls.read_text() == "check\ncheck\n"
    assert rows(database, "SELECT generation, rollback_of FROM revisions ORDER BY generation") == [(1, None), (2, None), (3, 1), (4, 2), (5, 3)]


def test_a_gatewayd_failure_is_audited(
    client: TestClient, make_client: Callable[..., TestClient], fake_gatewayd: Callable[[str], Path],
    roles: dict[str, dict[str, str]], database: str,
) -> None:
    set_id = create_set(client, roles["admin"])
    published(client, roles, set_id, 2)
    broken = make_client(runner=GatewaydRunner(fake_gatewayd("sys.exit(3)")))
    response = rollback(broken, roles["admin"], set_id, 2, {"generation": 1})
    assert (response.status_code, response.json()["code"]) == (502, "gatewayd_failed")
    assert rows(database, "SELECT result, details->>'problem_code' FROM audit_log WHERE action = 'revision.rollback'") == [("error", "gatewayd_failed")]
    assert nothing_changed(database, 2)
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_rollback.py)
```

Expected:

```text
FAILED tests/test_rollback.py::test_rollback_republishes_old_content_as_a_new_generation_to_every_node
FAILED tests/test_rollback.py::test_reset_draft_sets_the_draft_to_the_rolled_back_content
FAILED tests/test_rollback.py::test_rollback_refusals - AssertionError: asser...
FAILED tests/test_rollback.py::test_the_body_is_strict[body0-/generation] - A...
FAILED tests/test_rollback.py::test_the_body_is_strict[body1-/generation] - A...
FAILED tests/test_rollback.py::test_the_body_is_strict[body2-/generation] - A...
FAILED tests/test_rollback.py::test_the_body_is_strict[body3-/reset_draft] - ...
FAILED tests/test_rollback.py::test_the_body_is_strict[body4-/draft_version]
... (6 more)
14 failed
```

- [ ] **Step 3: Implement**

Patch for `python/control-plane/src/gateway_control/publish.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/publish.py b/python/control-plane/src/gateway_control/publish.py
index 8190588..97bb094 100644
--- a/python/control-plane/src/gateway_control/publish.py
+++ b/python/control-plane/src/gateway_control/publish.py
@@ -5,6 +5,9 @@ transaction: lock the set row, check the generation (`If-Match`), the draft vers
 content passed `gatewayd check` with the running gatewayd version, that it differs from the current
 revision, then insert the revision, its rollout (C3 §4.2), its audit row and its outbox row (with
 NOTIFY) and commit. `rollout.mode = "immediate"` skips the canary and needs admin (C3 §7.2).
+
+`POST .../rollback` (C3 §5) republishes an older revision's content as a new generation: re-validated
+with the running gatewayd, then committed as publish is, with an `immediate` rollout to every node.
 """
 
 from __future__ import annotations
@@ -17,13 +20,13 @@ from uuid import UUID
 import psycopg
 from fastapi import APIRouter, Depends, Request
 from fastapi.responses import JSONResponse
-from pydantic import BaseModel, ConfigDict, Field
+from pydantic import BaseModel, ConfigDict, Field, StrictBool
 
-from gateway_control.audit import audited, write
+from gateway_control.audit import AuditEntry, audited, write
 from gateway_control.logs import log
-from gateway_control.problems import Problem, if_match_of, parse_if_match, read_json
+from gateway_control.problems import BIGINT_MAX, Problem, if_match_of, parse_if_match, read_json
 from gateway_control.rbac import SetAccess, forbidden, meets, set_access
-from gateway_control.services import get_services
+from gateway_control.services import Services, get_services
 from gateway_control.store import drafts as drafts_store
 from gateway_control.store import outbox as outbox_store
 from gateway_control.store import revisions as revisions_store
@@ -192,6 +195,119 @@ async def publish(request: Request, access: SetAccess = Depends(set_access("publ
     )
 
 
+class RollbackBody(BaseModel):
+    model_config = ConfigDict(extra="forbid")
+    generation: int = Field(ge=1, le=BIGINT_MAX, strict=True)
+    reset_draft: StrictBool = False
+    draft_version: int | None = Field(default=None, ge=0, le=BIGINT_MAX, strict=True)
+
+
+async def _validation_for(
+    services: Services, entry: AuditEntry, set_id: UUID, revision: revisions_store.Revision
+) -> validations_store.Validation:
+    """The validation of `revision`'s content with the running gatewayd: the stored row, or a new
+    check whose result is stored (C3 §5 step 2). An invalid result is audited `invalid` and refused."""
+    # validate.py imports this module (validation_json), so its names are imported here, not at the top.
+    from gateway_control.validate import RUNNER_PROBLEMS, GatewaydError, ValidatorBusy, result_errors
+
+    sha = revision.content_sha256
+    async with services.db.connection() as conn, conn.transaction():
+        validation = await validations_store.get(conn, set_id, sha, services.gatewayd_version)
+    if validation is None:
+        assert revision.document is not None
+        try:
+            result = await services.validator.check(revision.document)
+            errors = result_errors(result)
+        except ValidatorBusy:
+            raise Problem(503, "validator_busy", "Too many validations are running.", headers={"Retry-After": "2"}) from None
+        except GatewaydError as error:
+            log("gatewayd_failed", level="warn", request_id=entry.request_id, reason=error.kind, exit_status=error.exit_status)
+            status, code, title = RUNNER_PROBLEMS[error.kind]
+            raise Problem(status, code, title) from None
+        async with services.db.connection() as conn, conn.transaction():
+            validation = await validations_store.upsert(conn, set_id, sha, services.gatewayd_version, result.exit_code == 0, errors)
+    if not validation.valid:
+        verdict = {"valid": False, "error_count": len(validation.errors), "error_codes": [e["code"] for e in validation.errors]}
+        async with services.db.connection() as conn, conn.transaction():
+            await write(conn, replace(entry, details={**entry.details, **verdict}), "invalid")
+        raise Problem(422, "revision_invalid", "The revision's content does not pass validation with the running gatewayd.",
+                      errors=validation.errors)
+    return validation
+
+
+@router.post("/deployment-sets/{set_id}/rollback")
+async def rollback(request: Request, access: SetAccess = Depends(set_access("admin", "revision.rollback"))) -> JSONResponse:
+    services = get_services(request)
+    set_id = access.deployment_set.id
+    entry = access.audit_entry(request, "revision.rollback")
+    async with audited(services.db, entry):
+        expected_generation = parse_if_match(if_match_of(request))
+        body = await read_json(request, RollbackBody)
+        if body.reset_draft != (body.draft_version is not None):
+            message = "required when reset_draft is true" if body.reset_draft else "allowed only when reset_draft is true"
+            raise Problem(422, "request_invalid", "The request body is not valid.",
+                          errors=[{"code": "draft_version_rule", "pointer": "/draft_version", "message": message}])
+        entry.details.update(rollback_of=body.generation, reset_draft=body.reset_draft, draft_version=body.draft_version)
+        async with services.db.connection() as conn, conn.transaction():
+            source = await revisions_store.get(conn, set_id, body.generation)
+        if source is None:
+            raise Problem(404, "revision_not_found", "Revision not found.")
+        sha = source.content_sha256
+        entry.details["content_sha256"] = sha.hex()
+        await _validation_for(services, entry, set_id, source)
+        assert source.document is not None
+        async with services.db.connection() as conn, conn.transaction():
+            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
+            await conn.execute("SET LOCAL lock_timeout = '5s'")
+            await conn.execute("SET LOCAL statement_timeout = '10s'")
+            try:
+                await sets_store.lock(conn, set_id)
+            except psycopg.errors.LockNotAvailable:
+                raise Problem(503, "set_busy", "Another publish holds this deployment set.", headers={"Retry-After": "1"}) from None
+            generation = await revisions_store.current_generation(conn, set_id)
+            etag = {"ETag": f'"{generation}"'}
+            if generation != expected_generation:
+                raise Problem(412, "generation_conflict", "The deployment set was published meanwhile.", headers=etag)
+            validation = await validations_store.get(conn, set_id, sha, services.gatewayd_version)
+            if validation is None or not validation.valid:
+                raise Problem(409, "not_validated", "The revision's content is no longer validated with the running gatewayd.")
+            latest = await revisions_store.latest(conn, set_id)
+            if latest is not None and latest.content_sha256 == sha:
+                raise Problem(409, "no_changes", "The revision's content equals the current revision.")
+            if body.draft_version is not None:
+                draft = await drafts_store.update(conn, set_id, body.draft_version, source.document, access.caller.subject)
+                if draft is None:
+                    current = await drafts_store.get(conn, set_id)
+                    raise Problem(412, "version_conflict", "The draft changed.", headers={"ETag": f'"{current.version}"'})
+            else:
+                draft = await drafts_store.get(conn, set_id)
+            policy = await policies_store.get(conn, set_id)
+            revision = await revisions_store.insert(
+                conn, set_id, generation + 1, sha, source.document, access.caller.subject, source.draft_version,
+                max_stale_seconds=policy.max_stale_seconds, rollback_of=source.generation,
+            )
+            rollout, superseded = await rollouts_store.create(
+                conn, set_id, revision.generation, requested_mode="immediate", actor=access.caller.subject,
+                soak_seconds=policy.canary_soak_seconds,
+            )
+            committed = {
+                **entry.details,
+                "generation": revision.generation,
+                "rollout_id": str(rollout.id),
+                "superseded_rollout_id": str(superseded) if superseded is not None else None,
+            }
+            await write(conn, replace(entry, details=committed), "ok")
+            await outbox_store.insert(conn, set_id, revision.generation)
+    log_rollout_created(rollout)
+    draft_differs = draft.document is None or sha256_hex(draft.document) != sha.hex()
+    location = f"/api/v1/deployment-sets/{set_id}/revisions/{revision.generation}"
+    return JSONResponse(
+        {**revision_json(revision), "rollout": rollout_summary(rollout), "draft_differs": draft_differs},
+        status_code=201,
+        headers={"Location": location, "ETag": f'"{revision.generation}"'},
+    )
+
+
 def rollout_details(generation: int, rollout: rollouts_store.Rollout, superseded: UUID | None) -> dict[str, Any]:
     """Audit details of a publish or rollback committed with its rollout (C3 §7.4)."""
     return {
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_rollback.py)
```

Expected:

```text
14 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
788 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/publish.py \
  python/control-plane/tests/test_rollback.py
git commit -m "feat(control-plane): rollback republishes an old revision as a new generation to every node"
```

---

### Task 6: Rollouts API: list, detail, forced promotion, manual halt

Spec §7.1, §7.3, §7.4. Reads of the rollout history and the §7.3 detail (one `REPEATABLE READ READ ONLY` snapshot), and the two manual transitions, which lock only the rollout row.

**Files:**
- Create: `python/control-plane/src/gateway_control/rollouts.py`, `python/control-plane/tests/test_rollouts.py`
- Modify: `python/control-plane/src/gateway_control/app.py`, `python/control-plane/src/gateway_control/nodes.py`, `python/control-plane/src/gateway_control/store/node_status.py`, `python/control-plane/src/gateway_control/store/revisions.py`

**Interfaces:**
- Consumes: Task 4's `rollouts_store`; Task 2's `PROMOTABLE_STATES`, `HALTABLE_STATES`, `MANUAL_HALT`; C2's `node_status` and `epochs_store`.
- Produces:
  - `rollouts.py`: `PAGE_DEFAULT = 50`, `PAGE_MAX = 200`, `not_found() -> Problem` (404 `rollout_not_found`), `parse_rollout_id(value) -> UUID` (a malformed id is a 404), `summary_json(rollout)`, `detail_json(conn, rollout)`; routes `GET …/rollouts`, `GET …/rollouts/{rollout_id}` (`ETag`), `POST …/promote` (admin, audit `forced: true`), `POST …/halt` (publisher, `halt_reason` `[{node_id: null, code: "MANUAL_HALT", pointer: ""}]`); check order 428/400 → 404 → 412 `version_conflict` → 409 `rollout_not_open` (with `state`); log `rollout_state{set_id, rollout_id, from, to}`.
  - `store/node_status.py`: `CohortRow`, `cohort(conn, set_id, node_ids) -> list[CohortRow]`, `rollout_counts(conn, set_id, target, baseline) -> {on_target, on_baseline, other, none}`; `store/revisions.meta(conn, set_id, generation) -> Revision | None`.
  - `nodes.py`: `revision_ref_json(epoch, generation, sha)` (renamed from `_revision_json`) and `last_result_json(row)`, shared with the detail.

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_rollouts.py`:

```python
"""The rollouts API (C3 spec §7.1, §7.3): list and detail for viewers, forced promotion (admin) and
manual halt (publisher) with If-Match on the rollout version, audit and NOTIFY."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

import psycopg
import pytest
from conftest import create_set, example_document, execute, publish, put_draft, register_node, rows, validate
from fastapi.testclient import TestClient

from gateway_control.store.drafts import canonical_bytes

Headers = Callable[..., dict[str, str]]


@pytest.fixture
def roles(token_for: Headers) -> dict[str, dict[str, str]]:
    return {
        "admin": token_for("root", "gc-admins"),
        "editor": token_for("ed", "gc-editors"),
        "publisher": token_for("pub", "gc-publishers"),
        "viewer": token_for("vic", "pay-viewers"),
    }


def variant(n: int) -> dict[str, Any]:
    document = example_document()
    document["metadata"]["name"] = f"variant-{n}"
    return document


def sha_of(n: int) -> bytes:
    return hashlib.sha256(canonical_bytes(variant(n))).digest()


def publish_variants(client: TestClient, roles: dict[str, dict[str, str]], set_id: str, numbers: range) -> list[dict[str, Any]]:
    """Publishes variant(n) for each n as the next generation; returns each response's `rollout`."""
    created = []
    for n in numbers:
        draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=roles["editor"]).json()["version"]
        version = put_draft(client, roles["editor"], set_id, variant(n), draft).json()["version"]
        assert validate(client, roles["editor"], set_id).json()["valid"] is True
        response = publish(client, roles["publisher"], set_id, n - 1, version)
        assert response.status_code == 201, response.text
        created.append(response.json()["rollout"])
    return created


@pytest.fixture
def payments(client: TestClient, roles: dict[str, dict[str, str]], database: str) -> str:
    """The set `payments` with soak 300, canary node edge-a and default node edge-b; generation 1 promoted
    (no canary yet), generation 2 in canary."""
    set_id = create_set(client, roles["admin"], "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_variants(client, roles, set_id, range(1, 2))
    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-a'")
    publish_variants(client, roles, set_id, range(2, 3))
    return set_id


def node_status(database: str, node_id: str, *, connected: bool, active: tuple[int, int, bytes] | None,
                result: tuple[str, int, int, list[dict[str, str]]] | None = None) -> None:
    epoch, generation, sha = active if active else (None, None, None)
    status, r_epoch, r_generation, errors = result if result else (None, None, None, [])
    execute(
        database,
        """INSERT INTO node_status (node_id, connected, connected_at, last_seen_at, active_epoch, active_generation, active_sha256,
                                    last_result, last_result_epoch, last_result_generation, last_result_at, last_errors)
           VALUES (%s, %s, now(), now(), %s, %s, %s, %s, %s, %s, CASE WHEN %s::text IS NULL THEN NULL ELSE now() END, %s)""",
        (node_id, connected, epoch, generation, sha, status, r_epoch, r_generation, status, json.dumps(errors)),
    )


def rollout_url(set_id: str, rollout_id: str, action: str = "") -> str:
    return f"/api/v1/deployment-sets/{set_id}/rollouts/{rollout_id}" + (f"/{action}" if action else "")


def open_rollout(database: str, set_id: str) -> str:
    [(rollout_id,)] = rows(database, "SELECT id::text FROM rollouts WHERE set_id = %s AND state IN ('canary', 'blocked', 'halted')", (set_id,))
    return str(rollout_id)


def test_the_list_is_newest_first_with_paging(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    publish_variants(client, roles, payments, range(3, 4))
    url = f"/api/v1/deployment-sets/{payments}/rollouts"
    listed = client.get(url, headers=roles["viewer"]).json()
    assert [(i["target_generation"], i["state"], i["mode"], i["baseline_generation"], i["cohort_size"]) for i in listed["items"]] == [
        (3, "canary", "canary", 1, 1), (2, "superseded", "canary", 1, 1), (1, "promoted", "immediate", None, 0),
    ]
    assert listed["next_before"] is None
    first = listed["items"][2]
    assert set(first) == {"id", "state", "mode", "target_generation", "baseline_generation", "cohort_size", "created_by", "created_at",
                          "promoted_at", "ended_at"}
    assert (first["created_by"], first["promoted_at"] is not None, first["ended_at"] is not None) == ("pub", True, True)
    page = client.get(url, params={"limit": 2}, headers=roles["viewer"]).json()
    assert ([i["target_generation"] for i in page["items"]], page["next_before"]) == ([3, 2], 2)
    rest = client.get(url, params={"limit": 2, "before": 2}, headers=roles["viewer"]).json()
    assert ([i["target_generation"] for i in rest["items"]], rest["next_before"]) == ([1], None)
    assert client.get(url, params={"limit": 201}, headers=roles["viewer"]).status_code == 422
    assert client.get(url, params={"before": 0}, headers=roles["viewer"]).status_code == 422
    assert client.get(url, headers=roles["editor"]).status_code == 200


def test_the_detail_shows_target_baseline_cohort_and_counts(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    rollout_id = open_rollout(database, payments)
    node_status(database, "edge-a", connected=True, active=(1, 2, sha_of(2)), result=("ack", 1, 2, []))
    node_status(database, "edge-b", connected=False, active=(1, 1, sha_of(1)))
    register_node(database, "edge-c", payments)
    response = client.get(rollout_url(payments, rollout_id), headers=roles["viewer"])
    assert (response.status_code, response.headers["ETag"]) == (200, '"1"')
    body = response.json()
    assert {k: body[k] for k in ("id", "set_id", "state", "mode", "version", "soak_seconds", "gate_since", "promote_after",
                                  "created_by", "promoted_by", "promoted_at", "halted_by", "ended_at", "halt_reason")} == {
        "id": rollout_id, "set_id": payments, "state": "canary", "mode": "canary", "version": 1, "soak_seconds": 300,
        "gate_since": None, "promote_after": None, "created_by": "pub", "promoted_by": None, "promoted_at": None,
        "halted_by": None, "ended_at": None, "halt_reason": [],
    }
    assert body["target"] == {"generation": 2, "content_sha256": sha_of(2).hex(), "kind": "publish", "rollback_of": None}
    assert body["baseline"] == {"generation": 1, "content_sha256": sha_of(1).hex()}
    [member] = body["cohort"]
    assert {k: member[k] for k in ("node_id", "registered", "connected", "active", "on_target")} == {
        "node_id": "edge-a", "registered": True, "connected": True,
        "active": {"epoch": 1, "generation": 2, "content_sha256": sha_of(2).hex()}, "on_target": True,
    }
    assert {k: member["last_result"][k] for k in ("status", "epoch", "generation", "errors")} == {"status": "ack", "epoch": 1, "generation": 2, "errors": []}
    assert body["counts"] == {"on_target": 1, "on_baseline": 1, "other": 0, "none": 1}

    execute(database, "UPDATE rollouts SET gate_since = '2026-12-15T10:00:00Z' WHERE id = %s", (rollout_id,))
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-a'")
    body = client.get(rollout_url(payments, rollout_id), headers=roles["viewer"]).json()
    assert (body["gate_since"], body["promote_after"]) == ("2026-12-15T10:00:00Z", "2026-12-15T10:05:00Z")
    assert body["cohort"] == [{"node_id": "edge-a", "registered": False, "connected": False, "active": None, "on_target": False, "last_result": None}]
    assert body["counts"] == {"on_target": 0, "on_baseline": 1, "other": 0, "none": 1}


def test_an_unknown_rollout_or_one_of_another_set_is_not_found(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    other = create_set(client, roles["admin"], "other")
    rollout_id = open_rollout(database, payments)
    for set_id, rid in ((other, rollout_id), (payments, "00000000-0000-0000-0000-000000000000"), (payments, "not-a-uuid")):
        response = client.get(rollout_url(set_id, rid), headers=roles["admin"])
        assert (response.status_code, response.json()["code"]) == (404, "rollout_not_found")
        promoted = client.post(rollout_url(set_id, rid, "promote"), headers={**roles["admin"], "If-Match": '"1"'})
        assert (promoted.status_code, promoted.json()["code"]) == (404, "rollout_not_found")


def test_a_forced_promotion_by_an_admin(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, capsys: pytest.CaptureFixture[str]) -> None:
    rollout_id = open_rollout(database, payments)
    with psycopg.connect(database, autocommit=True) as listener:
        listener.execute("LISTEN gateway_control_outbox")
        publisher = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["publisher"], "If-Match": '"1"'})
        assert (publisher.status_code, publisher.json()["required_role"]) == (403, "admin")
        missing = client.post(rollout_url(payments, rollout_id, "promote"), headers=roles["admin"])
        assert (missing.status_code, missing.json()["code"]) == (428, "precondition_required")
        stale = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"0"'})
        assert (stale.status_code, stale.json()["code"], stale.headers["ETag"]) == (412, "version_conflict", '"1"')
        response = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"1"'})
        assert response.status_code == 200, response.text
        payloads = [n.payload for n in listener.notifies(timeout=1.0, stop_after=1)]
    assert payloads == [payments]
    assert response.headers["ETag"] == '"2"'
    body = response.json()
    assert (body["state"], body["version"], body["promoted_by"], body["promoted_at"] is not None, body["ended_at"] is not None) == (
        "promoted", 2, "root", True, True,
    )
    again = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"2"'})
    assert (again.status_code, again.json()["code"]) == (409, "rollout_not_open")
    assert rows(database, "SELECT actor, role, result, details FROM audit_log WHERE action = 'rollout.promote' ORDER BY id") == [
        ("pub", "publisher", "denied", {"problem_code": "forbidden"}),
        ("root", "admin", "conflict", {"problem_code": "precondition_required"}),
        ("root", "admin", "conflict", {"rollout_id": rollout_id, "problem_code": "version_conflict"}),
        ("root", "admin", "ok", {"rollout_id": rollout_id, "generation": 2, "forced": True, "previous_state": "canary", "state": "promoted"}),
        ("root", "admin", "conflict", {"rollout_id": rollout_id, "problem_code": "rollout_not_open"}),
    ]
    [line] = [json.loads(x) for x in capsys.readouterr().err.splitlines() if '"rollout_state"' in x]
    assert {k: line[k] for k in ("set_id", "rollout_id", "from", "to")} == {"set_id": payments, "rollout_id": rollout_id, "from": "canary", "to": "promoted"}


@pytest.mark.parametrize("state", ["blocked", "halted"])
def test_promote_works_from_every_open_state(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str, state: str) -> None:
    rollout_id = open_rollout(database, payments)
    execute(database, "UPDATE rollouts SET state = %s, version = 2 WHERE id = %s", (state, rollout_id))
    response = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"2"'})
    assert (response.status_code, response.json()["state"], response.json()["version"]) == (200, "promoted", 3)


def test_a_manual_halt_by_a_publisher(client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str) -> None:
    rollout_id = open_rollout(database, payments)
    execute(database, "UPDATE rollouts SET gate_since = now() WHERE id = %s", (rollout_id,))
    editor = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["editor"], "If-Match": '"1"'})
    assert (editor.status_code, editor.json()["required_role"]) == (403, "publisher")
    response = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"1"'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["version"], body["halted_by"], body["gate_since"], body["ended_at"]) == ("halted", 2, "pub", None, None)
    assert body["halt_reason"] == [{"node_id": None, "code": "MANUAL_HALT", "pointer": ""}]
    again = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"2"'})
    assert (again.status_code, again.json()["code"]) == (409, "rollout_not_open")
    assert rows(database, "SELECT actor, result, details FROM audit_log WHERE action = 'rollout.halt' AND result = 'ok'") == [
        ("pub", "ok", {"rollout_id": rollout_id, "generation": 2, "previous_state": "canary", "state": "halted"}),
    ]
    # Held: only a newer publish, a rollback or a forced promotion ends it.
    forced = client.post(rollout_url(payments, rollout_id, "promote"), headers={**roles["admin"], "If-Match": '"2"'})
    assert (forced.status_code, forced.json()["state"]) == (200, "promoted")


def test_promote_and_halt_answer_set_busy_while_the_rollout_row_is_locked(
    client: TestClient, roles: dict[str, dict[str, str]], payments: str, database: str
) -> None:
    rollout_id = open_rollout(database, payments)
    with psycopg.connect(database) as holder:
        holder.execute("SELECT 1 FROM rollouts WHERE id = %s FOR UPDATE", (rollout_id,))
        response = client.post(rollout_url(payments, rollout_id, "halt"), headers={**roles["publisher"], "If-Match": '"1"'})
        holder.rollback()
    assert (response.status_code, response.json()["code"], response.headers["Retry-After"]) == (503, "set_busy", "1")
    assert rows(database, "SELECT state FROM rollouts WHERE id = %s", (rollout_id,)) == [("canary",)]
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_rollouts.py)
```

Expected:

```text
FAILED tests/test_rollouts.py::test_the_list_is_newest_first_with_paging - Ke...
FAILED tests/test_rollouts.py::test_the_detail_shows_target_baseline_cohort_and_counts
FAILED tests/test_rollouts.py::test_an_unknown_rollout_or_one_of_another_set_is_not_found
FAILED tests/test_rollouts.py::test_a_forced_promotion_by_an_admin - KeyError...
FAILED tests/test_rollouts.py::test_promote_works_from_every_open_state[blocked]
FAILED tests/test_rollouts.py::test_promote_works_from_every_open_state[halted]
FAILED tests/test_rollouts.py::test_a_manual_halt_by_a_publisher - KeyError: ...
FAILED tests/test_rollouts.py::test_promote_and_halt_answer_set_busy_while_the_rollout_row_is_locked
8 failed
```

- [ ] **Step 3: Implement**

Patch for `python/control-plane/src/gateway_control/app.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/app.py b/python/control-plane/src/gateway_control/app.py
index fe3c2e5..42c0c1c 100644
--- a/python/control-plane/src/gateway_control/app.py
+++ b/python/control-plane/src/gateway_control/app.py
@@ -22,7 +22,7 @@ from pydantic import BaseModel, ConfigDict, Field
 from starlette.datastructures import MutableHeaders
 from starlette.types import ASGIApp, Message, Receive, Scope, Send
 
-from gateway_control import nodes, publish, rbac, set_policy, validate
+from gateway_control import nodes, publish, rbac, rollouts, set_policy, validate
 from gateway_control.audit import AuditEntry, audited, write
 from gateway_control.auth import KeyCache, TokenVerifier
 from gateway_control.logs import log
@@ -137,6 +137,7 @@ def create_app(
     app.include_router(validate.router)
     app.include_router(nodes.router)
     app.include_router(set_policy.router)
+    app.include_router(rollouts.router)
     return app
 
 
```

Patch for `python/control-plane/src/gateway_control/nodes.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/nodes.py b/python/control-plane/src/gateway_control/nodes.py
index 9b62e23..dd2663f 100644
--- a/python/control-plane/src/gateway_control/nodes.py
+++ b/python/control-plane/src/gateway_control/nodes.py
@@ -215,24 +215,29 @@ def _reporters_json(reporters: list[epochs_store.Reporter]) -> list[dict[str, An
     return [{"node_id": r.node_id, "reported_epoch": r.reported_epoch} for r in reporters]
 
 
-def _revision_json(epoch: int | None, generation: int | None, sha: bytes | None) -> dict[str, Any] | None:
+def revision_ref_json(epoch: int | None, generation: int | None, sha: bytes | None) -> dict[str, Any] | None:
     if epoch is None or generation is None or sha is None:
         return None
     return {"epoch": epoch, "generation": generation, "content_sha256": sha.hex()}
 
 
+def last_result_json(row: status_store.NodeRow | status_store.CohortRow) -> dict[str, Any] | None:
+    """C2's `last_result{status, epoch, generation, at, errors[]}`, null before the first result."""
+    if row.last_result is None:
+        return None
+    return {
+        "status": row.last_result,
+        "epoch": row.last_result_epoch,
+        "generation": row.last_result_generation,
+        "at": utc_iso(row.last_result_at) if row.last_result_at else None,
+        "errors": row.last_errors,
+    }
+
+
 def node_json(row: status_store.NodeRow, desired: dict[str, Any]) -> dict[str, Any]:
-    active = _revision_json(row.active_epoch, row.active_generation, row.active_sha256)
+    active = revision_ref_json(row.active_epoch, row.active_generation, row.active_sha256)
     converged = active is not None and active == {k: desired[k] for k in ("epoch", "generation", "content_sha256")}
-    last_result = None
-    if row.last_result is not None:
-        last_result = {
-            "status": row.last_result,
-            "epoch": row.last_result_epoch,
-            "generation": row.last_result_generation,
-            "at": utc_iso(row.last_result_at) if row.last_result_at else None,
-            "errors": row.last_errors,
-        }
+    last_result = last_result_json(row)
     return {
         "node_id": row.node_id,
         "description": row.description,
```

Create `python/control-plane/src/gateway_control/rollouts.py`:

```python
"""Rollouts (C3 spec §4, §7): list and detail (viewer), forced promotion (admin) and manual halt
(publisher) of `/api/v1/deployment-sets/{id}/rollouts`.

Promote and halt lock only the rollout row (`lock_timeout` 5 s, 503 `set_busy`), check `If-Match`
against the rollout version, then the state; each writes its audit row and
`pg_notify('gateway_control_outbox', set_id)` in its transaction, so the distributor sends every
node its new desired revision.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from gateway_control import plan
from gateway_control.audit import audited, write
from gateway_control.logs import log
from gateway_control.nodes import last_result_json, revision_ref_json
from gateway_control.problems import BIGINT_MAX, Problem, if_match_of, parse_if_match
from gateway_control.rbac import SetAccess, set_access
from gateway_control.services import get_services
from gateway_control.store import epochs as epochs_store
from gateway_control.store import node_status as status_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.pool import Connection, utc_iso

PAGE_DEFAULT = 50
PAGE_MAX = 200

router = APIRouter(prefix="/api/v1")


def not_found() -> Problem:
    return Problem(404, "rollout_not_found", "Rollout not found.")


def parse_rollout_id(value: str) -> UUID:
    """A malformed id names no rollout: 404, as an unknown one."""
    try:
        return UUID(value)
    except ValueError:
        raise not_found() from None


def _iso(value: Any) -> str | None:
    return utc_iso(value) if value is not None else None


def summary_json(rollout: rollouts_store.Rollout) -> dict[str, Any]:
    return {
        "id": str(rollout.id),
        "state": rollout.state,
        "mode": rollout.mode,
        "target_generation": rollout.target_generation,
        "baseline_generation": rollout.baseline_generation,
        "cohort_size": len(rollout.cohort),
        "created_by": rollout.created_by,
        "created_at": utc_iso(rollout.created_at),
        "promoted_at": _iso(rollout.promoted_at),
        "ended_at": _iso(rollout.ended_at),
    }


async def detail_json(conn: Connection, rollout: rollouts_store.Rollout) -> dict[str, Any]:
    """§7.3, read in the caller's transaction."""
    set_id = rollout.set_id
    epoch = await epochs_store.get(conn, set_id)
    target = await revisions_store.meta(conn, set_id, rollout.target_generation)
    assert target is not None
    baseline = None
    if rollout.baseline_generation is not None:
        baseline = await revisions_store.meta(conn, set_id, rollout.baseline_generation)
        assert baseline is not None
    target_ref = {"epoch": epoch, "generation": target.generation, "content_sha256": target.content_sha256.hex()}
    cohort = []
    for row in await status_store.cohort(conn, set_id, rollout.cohort):
        active = revision_ref_json(row.active_epoch, row.active_generation, row.active_sha256)
        cohort.append({
            "node_id": row.node_id,
            "registered": row.registered,
            "connected": row.connected,
            "active": active,
            "on_target": active == target_ref,
            "last_result": last_result_json(row),
        })
    counts = await status_store.rollout_counts(
        conn, set_id, (epoch, target.generation, target.content_sha256),
        (epoch, baseline.generation, baseline.content_sha256) if baseline else (None, None, None),
    )
    promote_after = rollout.gate_since + timedelta(seconds=rollout.soak_seconds) if rollout.gate_since else None
    return {
        "id": str(rollout.id),
        "set_id": str(set_id),
        "state": rollout.state,
        "mode": rollout.mode,
        "version": rollout.version,
        "target": {"generation": target.generation, "content_sha256": target.content_sha256.hex(), "kind": target.kind,
                   "rollback_of": target.rollback_of},
        "baseline": {"generation": baseline.generation, "content_sha256": baseline.content_sha256.hex()} if baseline else None,
        "soak_seconds": rollout.soak_seconds,
        "gate_since": _iso(rollout.gate_since),
        "promote_after": _iso(promote_after),
        "created_by": rollout.created_by,
        "created_at": utc_iso(rollout.created_at),
        "promoted_by": rollout.promoted_by,
        "promoted_at": _iso(rollout.promoted_at),
        "halted_by": rollout.halted_by,
        "ended_at": _iso(rollout.ended_at),
        "halt_reason": rollout.halt_reason or [],
        "cohort": cohort,
        "counts": counts,
    }


@router.get("/deployment-sets/{set_id}/rollouts")
async def list_rollouts(
    request: Request,
    access: SetAccess = Depends(set_access("viewer")),
    before: int | None = Query(None, ge=1, le=BIGINT_MAX),
    limit: int = Query(PAGE_DEFAULT, ge=1, le=PAGE_MAX),
) -> dict[str, Any]:
    async with get_services(request).db.connection() as conn, conn.transaction():
        rollouts = await rollouts_store.page(conn, access.deployment_set.id, before, limit)
    return {
        "items": [summary_json(r) for r in rollouts],
        "next_before": rollouts[-1].target_generation if len(rollouts) == limit else None,
    }


@router.get("/deployment-sets/{set_id}/rollouts/{rollout_id}")
async def get_rollout(request: Request, rollout_id: str, access: SetAccess = Depends(set_access("viewer"))) -> JSONResponse:
    parsed = parse_rollout_id(rollout_id)
    async with get_services(request).db.connection() as conn, conn.transaction():
        # One snapshot, so the cohort and the counts agree with the rollout row.
        await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        rollout = await rollouts_store.get(conn, access.deployment_set.id, parsed)
        if rollout is None:
            raise not_found()
        body = await detail_json(conn, rollout)
    return JSONResponse(body, headers={"ETag": f'"{rollout.version}"'})


async def _transition(request: Request, access: SetAccess, rollout_id: str, action: str) -> JSONResponse:
    """`rollout.promote` (forced, admin) or `rollout.halt` (manual, publisher)."""
    services = get_services(request)
    set_id = access.deployment_set.id
    entry = access.audit_entry(request, action)
    async with audited(services.db, entry):
        expected = parse_if_match(if_match_of(request))
        parsed = parse_rollout_id(rollout_id)
        entry.details["rollout_id"] = str(parsed)
        async with services.db.connection() as conn, conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute("SET LOCAL statement_timeout = '10s'")
            try:
                rollout = await rollouts_store.lock(conn, set_id, parsed)
            except psycopg.errors.LockNotAvailable:
                raise Problem(503, "set_busy", "Another change holds this rollout.", headers={"Retry-After": "1"}) from None
            if rollout is None:
                raise not_found()
            if rollout.version != expected:
                raise Problem(412, "version_conflict", "The rollout changed.", headers={"ETag": f'"{rollout.version}"'})
            allowed = plan.PROMOTABLE_STATES if action == "rollout.promote" else plan.HALTABLE_STATES
            if rollout.state not in allowed:
                raise Problem(409, "rollout_not_open", f"A {rollout.state} rollout cannot be changed this way.",
                              state=rollout.state)
            previous = rollout.state
            if action == "rollout.promote":
                rollout = await rollouts_store.promote(conn, rollout.id, access.caller.subject)
                entry.details["forced"] = True
            else:
                reason = {"node_id": None, "code": plan.MANUAL_HALT, "pointer": ""}
                rollout = await rollouts_store.halt(conn, rollout.id, access.caller.subject, [reason])
            entry.details.update(generation=rollout.target_generation, previous_state=previous, state=rollout.state)
            await write(conn, entry, "ok")
            await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(set_id)))
            body = await detail_json(conn, rollout)
    log("rollout_state", set_id=set_id, rollout_id=rollout.id, **{"from": previous, "to": rollout.state})
    return JSONResponse(body, headers={"ETag": f'"{rollout.version}"'})


@router.post("/deployment-sets/{set_id}/rollouts/{rollout_id}/promote")
async def promote(request: Request, rollout_id: str, access: SetAccess = Depends(set_access("admin", "rollout.promote"))) -> JSONResponse:
    return await _transition(request, access, rollout_id, "rollout.promote")


@router.post("/deployment-sets/{set_id}/rollouts/{rollout_id}/halt")
async def halt(request: Request, rollout_id: str, access: SetAccess = Depends(set_access("publisher", "rollout.halt"))) -> JSONResponse:
    return await _transition(request, access, rollout_id, "rollout.halt")
```

Patch for `python/control-plane/src/gateway_control/store/node_status.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/store/node_status.py b/python/control-plane/src/gateway_control/store/node_status.py
index a7cb8ec..b27eda0 100644
--- a/python/control-plane/src/gateway_control/store/node_status.py
+++ b/python/control-plane/src/gateway_control/store/node_status.py
@@ -175,3 +175,56 @@ async def summary(conn: Connection, set_id: UUID, desired: Revision) -> dict[str
     row = await cursor.fetchone()
     assert row is not None
     return {key: int(row[key]) for key in ("registered", "connected", "converged", "nacked")}
+
+
+# --- C3: rollout detail (spec §7.3) --------------------------------------------------------------
+
+
+@dataclass(frozen=True)
+class CohortRow:
+    """A frozen cohort node, registered in the set or not (a deleted registration drops its status)."""
+
+    node_id: str
+    registered: bool
+    connected: bool
+    active_epoch: int | None
+    active_generation: int | None
+    active_sha256: bytes | None
+    last_result: str | None
+    last_result_epoch: int | None
+    last_result_generation: int | None
+    last_result_at: datetime | None
+    last_errors: list[dict[str, Any]]
+
+
+async def cohort(conn: Connection, set_id: UUID, node_ids: list[str]) -> list[CohortRow]:
+    cursor = await conn.execute(
+        f"""SELECT c.node_id, n.node_id IS NOT NULL AS registered,
+                   coalesce(s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds', false) AS connected,
+                   s.active_epoch, s.active_generation, s.active_sha256, s.last_result, s.last_result_epoch,
+                   s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors
+            FROM unnest(%s::text[]) AS c(node_id)
+            LEFT JOIN node_identities n ON n.node_id = c.node_id AND n.set_id = %s
+            LEFT JOIN node_status s ON s.node_id = n.node_id
+            ORDER BY c.node_id""",
+        (node_ids, set_id),
+    )
+    return [CohortRow(**row) for row in await cursor.fetchall()]
+
+
+async def rollout_counts(conn: Connection, set_id: UUID, target: Revision, baseline: Revision) -> dict[str, int]:
+    """Over the set's registered nodes, by active revision: on the target, on the baseline (both at
+    the current epoch), on another revision, or on none."""
+    cursor = await conn.execute(
+        """SELECT count(*) AS registered,
+                  count(*) FILTER (WHERE s.active_generation IS NULL) AS none,
+                  count(*) FILTER (WHERE s.active_epoch = %s AND s.active_generation = %s AND s.active_sha256 = %s) AS on_target,
+                  count(*) FILTER (WHERE s.active_epoch = %s AND s.active_generation = %s AND s.active_sha256 = %s) AS on_baseline
+           FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
+           WHERE n.set_id = %s""",
+        (*target, *baseline, set_id),
+    )
+    row = await cursor.fetchone()
+    assert row is not None
+    on_target, on_baseline, none = int(row["on_target"]), int(row["on_baseline"]), int(row["none"])
+    return {"on_target": on_target, "on_baseline": on_baseline, "other": int(row["registered"]) - on_target - on_baseline - none, "none": none}
```

Patch for `python/control-plane/src/gateway_control/store/revisions.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/store/revisions.py b/python/control-plane/src/gateway_control/store/revisions.py
index 270ed1e..aa6e8b6 100644
--- a/python/control-plane/src/gateway_control/store/revisions.py
+++ b/python/control-plane/src/gateway_control/store/revisions.py
@@ -85,3 +85,10 @@ async def get(conn: Connection, set_id: UUID, generation: int) -> Revision | Non
     )
     row = await cursor.fetchone()
     return Revision(**row) if row else None
+
+
+async def meta(conn: Connection, set_id: UUID, generation: int) -> Revision | None:
+    """Revision `generation` without its document."""
+    cursor = await conn.execute(f"SELECT {_META} FROM revisions WHERE set_id = %s AND generation = %s", (set_id, generation))
+    row = await cursor.fetchone()
+    return Revision(**row) if row else None
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_rollouts.py)
```

Expected:

```text
8 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
796 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/app.py \
  python/control-plane/src/gateway_control/nodes.py \
  python/control-plane/src/gateway_control/rollouts.py \
  python/control-plane/src/gateway_control/store/node_status.py \
  python/control-plane/src/gateway_control/store/revisions.py \
  python/control-plane/tests/test_rollouts.py
git commit -m "feat(control-plane): rollouts API (list, detail, forced promotion, manual halt)"
```

---

### Task 7: Canary flag on registrations and the rollout view in `/nodes`

Spec §7.1 (node identities), §11. `canary` on `POST`/`PUT /node-identities` (audited), and `/nodes` gains `rollout`, per-node `canary`, `cohort`, `desired`, `stale_after`, the per-node `converged` rule and `summary.{cohort, generations[]}`.

**Files:**
- Modify: `python/control-plane/src/gateway_control/nodes.py`, `python/control-plane/src/gateway_control/store/node_identities.py`, `python/control-plane/src/gateway_control/store/node_status.py`, `python/control-plane/tests/test_nodes.py`

**Interfaces:**
- Consumes: Task 2's `plan.desired_generation`; Task 4's `rollouts_store.newest`; Task 6's `revision_ref_json`, `last_result_json`.
- Produces:
  - `store/node_identities.create(conn, node_id, set_id, description, actor, *, canary=False)`, `update(conn, node_id, description, actor, *, set_id=None, canary: bool | None = None)`; `NodeIdentity.canary`.
  - `store/node_status.py`: `NodeRow` gains `canary`, `disconnected_at`, `active_max_stale_seconds`; `summary(conn, set_id, epoch, *, target, baseline, everyone, cohort) -> {registered, connected, converged, nacked, cohort, generations[]}`.
  - `nodes.py`: `UpdateIdentityBody.canary` (omitted: unchanged; `null`: 422) with `canary_change() -> bool | None`, `stale_after(row) -> str | None`, `node_json(row, desired, *, in_cohort)`.

- [ ] **Step 1: Write the failing tests**

Patch for `python/control-plane/tests/test_nodes.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_nodes.py b/python/control-plane/tests/test_nodes.py
index 8215d59..01deac5 100644
--- a/python/control-plane/tests/test_nodes.py
+++ b/python/control-plane/tests/test_nodes.py
@@ -55,7 +55,7 @@ def test_a_global_admin_registers_and_a_set_admin_reads_updates_and_deletes_a_no
     assert client.delete("/api/v1/node-identities/edge-1", headers=pam).status_code == 204
     missing = client.get("/api/v1/node-identities/edge-1", headers=pam)
     assert (missing.status_code, missing.json()["code"]) == (404, "node_identity_not_found")
-    assert audit(database, "node_identity.create") == [("root", "admin", "ok", {"node_id": "edge-1"})]
+    assert audit(database, "node_identity.create") == [("root", "admin", "ok", {"node_id": "edge-1", "canary": False})]
     for action in ("node_identity.update", "node_identity.delete"):
         assert audit(database, action) == [("pam", "admin", "ok", {"node_id": "edge-1"})]
 
@@ -71,7 +71,7 @@ def test_a_set_admin_cannot_register_a_node_even_in_its_own_set(
         refused = register(client, pam, "edge-7", target)
         assert (refused.status_code, refused.json()["code"], refused.json()["required_role"]) == (403, "forbidden", "admin")
     assert audit(database, "node_identity.create") == [
-        ("pam", None, "denied", {"node_id": "edge-7", "problem_code": "forbidden"}),
+        ("pam", None, "denied", {"node_id": "edge-7", "canary": False, "problem_code": "forbidden"}),
     ] * 2
     assert rows(database, "SELECT count(*) FROM node_identities") == [(0,)]
     # A global admin's role on a set comes from the global claim, so the same call goes through.
@@ -274,11 +274,14 @@ def test_nodes_before_any_publish_and_for_a_node_that_never_connected(client: Te
     register_node(database, "edge-1", payments, "rack 4")
     body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("v", "pay-viewers")).json()
     assert body["desired"] == {"set_id": payments, "epoch": 1, "generation": 0, "content_sha256": None}
-    assert body["summary"] == {"registered": 1, "connected": 0, "converged": 0, "nacked": 0}
+    assert body["rollout"] is None
+    assert body["summary"] == {"registered": 1, "connected": 0, "converged": 0, "nacked": 0, "cohort": 0,
+                               "generations": [{"epoch": None, "generation": None, "nodes": 1}]}
     [item] = body["items"]
-    assert {k: item[k] for k in ("node_id", "description", "connected", "active", "converged", "last_result", "compatibility")} == {
+    assert {k: item[k] for k in ("node_id", "description", "connected", "active", "converged", "last_result", "compatibility",
+                                  "canary", "cohort", "desired", "stale_after")} == {
         "node_id": "edge-1", "description": "rack 4", "connected": False, "active": None, "converged": False,
-        "last_result": None, "compatibility": "unknown",
+        "last_result": None, "compatibility": "unknown", "canary": False, "cohort": False, "desired": None, "stale_after": None,
     }
     assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=token_for("n")).status_code == 403
 
@@ -303,7 +306,9 @@ def test_nodes_show_convergence_results_and_the_90_second_connected_rule(
     )
     execute(database, """UPDATE node_status SET last_errors = '[{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "m"}]' WHERE node_id = 'edge-2'""")
     body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", params={"limit": 2}, headers=admin).json()
-    assert body["summary"] == {"registered": 3, "connected": 1, "converged": 1, "nacked": 1}
+    assert body["summary"] == {"registered": 3, "connected": 1, "converged": 1, "nacked": 1, "cohort": 0, "generations": [
+        {"epoch": 1, "generation": 1, "nodes": 1}, {"epoch": None, "generation": None, "nodes": 2},
+    ]}
     one, two = body["items"]
     assert (one["connected"], one["converged"], one["active"], one["certificate"]["serial"]) == (
         True, True, {"epoch": 1, "generation": 1, "content_sha256": sha.hex()}, "ab12",
@@ -403,3 +408,118 @@ def test_nodes_paging_limits_and_unknown_sets(client: TestClient, database: str,
     other = create_set(client, admin, "orders")
     register_node(database, "edge-1", other)
     assert client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"] == []
+
+
+# --- C3: canary flag and the rollout view (spec §7.1, §11) ---------------------------------------
+
+
+def test_the_canary_flag_on_a_registration(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
+    created = register(client, admin, "edge-1", payments, canary=True)
+    assert (created.status_code, created.json()["canary"]) == (201, True)
+    assert register(client, admin, "edge-2", payments).json()["canary"] is False
+    pam = token_for("pam", "pay-admins")
+    kept = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": "rack 4"}, headers=pam)
+    assert (kept.status_code, kept.json()["canary"]) == (200, True)
+    cleared = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": None, "canary": False}, headers=pam)
+    assert (cleared.status_code, cleared.json()["canary"]) == (200, False)
+    for bad in (None, "true", 1):
+        refused = client.put("/api/v1/node-identities/edge-1", json={"set_id": payments, "description": None, "canary": bad}, headers=pam)
+        assert (refused.status_code, [e["pointer"] for e in refused.json()["errors"]]) == (422, ["/canary"])
+    assert register(client, admin, "edge-3", payments, canary="yes").status_code == 422
+    listed = client.get("/api/v1/node-identities", params={"set_id": payments}, headers=pam).json()["items"]
+    assert [(i["node_id"], i["canary"]) for i in listed] == [("edge-1", False), ("edge-2", False)]
+    assert client.get("/api/v1/node-identities/edge-1", headers=pam).json()["canary"] is False
+    assert audit(database, "node_identity.create") == [
+        ("root", "admin", "ok", {"node_id": "edge-1", "canary": True}),
+        ("root", "admin", "ok", {"node_id": "edge-2", "canary": False}),
+    ]
+    assert audit(database, "node_identity.update") == [
+        ("pam", "admin", "ok", {"node_id": "edge-1"}),
+        ("pam", "admin", "ok", {"node_id": "edge-1", "canary": False}),
+    ]
+
+
+def publish_variant(client: TestClient, headers: dict[str, str], set_id: str, n: int) -> dict[str, Any]:
+    document = example_document()
+    document["metadata"]["name"] = f"variant-{n}"
+    draft = client.get(f"/api/v1/deployment-sets/{set_id}/draft", headers=headers).json()["version"]
+    version = put_draft(client, headers, set_id, document, draft).json()["version"]
+    assert validate(client, headers, set_id).json()["valid"] is True
+    response = publish(client, headers, set_id, n - 1, version)
+    assert response.status_code == 201, response.text
+    body: dict[str, Any] = response.json()
+    return body
+
+
+def status_row(database: str, node_id: str, *, connected: bool, active: tuple[int, int, bytes] | None,
+               last_seen: str = "now()", disconnected: str = "NULL") -> None:
+    epoch, generation, sha = active if active else (None, None, None)
+    execute(
+        database,
+        f"""INSERT INTO node_status (node_id, connected, last_seen_at, disconnected_at, active_epoch, active_generation, active_sha256)
+            VALUES (%s, %s, {last_seen}, {disconnected}, %s, %s, %s)""",
+        (node_id, connected, epoch, generation, sha),
+    )
+
+
+def test_nodes_during_a_canary_and_after_promotion(client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers) -> None:
+    publisher = token_for("pub", "gc-publishers", "gc-editors")
+    for node_id in ("edge-a", "edge-b", "edge-c"):
+        register_node(database, node_id, payments)
+    one = publish_variant(client, publisher, payments, 1)
+    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-a'")
+    two = publish_variant(client, publisher, payments, 2)
+    sha1, sha2 = bytes.fromhex(one["content_sha256"]), bytes.fromhex(two["content_sha256"])
+    status_row(database, "edge-a", connected=True, active=(1, 2, sha2))
+    status_row(database, "edge-b", connected=True, active=(1, 1, sha1))
+    url = f"/api/v1/deployment-sets/{payments}/nodes"
+    body = client.get(url, headers=token_for("v", "pay-viewers")).json()
+    assert body["desired"]["generation"] == 2
+    assert body["rollout"] == {"id": two["rollout"]["id"], "state": "canary", "mode": "canary", "target_generation": 2, "baseline_generation": 1}
+    assert body["summary"] == {"registered": 3, "connected": 2, "converged": 2, "nacked": 0, "cohort": 1, "generations": [
+        {"epoch": 1, "generation": 2, "nodes": 1}, {"epoch": 1, "generation": 1, "nodes": 1}, {"epoch": None, "generation": None, "nodes": 1},
+    ]}
+    view = {i["node_id"]: (i["canary"], i["cohort"], i["desired"], i["converged"]) for i in body["items"]}
+    ref1 = {"epoch": 1, "generation": 1, "content_sha256": sha1.hex()}
+    ref2 = {"epoch": 1, "generation": 2, "content_sha256": sha2.hex()}
+    assert view == {"edge-a": (True, True, ref2, True), "edge-b": (False, False, ref1, True), "edge-c": (False, False, ref1, False)}
+
+    promoted = client.post(f"/api/v1/deployment-sets/{payments}/rollouts/{two['rollout']['id']}/promote", headers={**admin, "If-Match": '"1"'})
+    assert promoted.status_code == 200, promoted.text
+    body = client.get(url, headers=admin).json()
+    assert (body["rollout"]["state"], body["summary"]["converged"], body["summary"]["cohort"]) == ("promoted", 1, 0)
+    view = {i["node_id"]: (i["cohort"], i["desired"], i["converged"]) for i in body["items"]}
+    assert view == {"edge-a": (False, ref2, True), "edge-b": (False, ref2, False), "edge-c": (False, ref2, False)}
+
+
+def test_a_first_publish_with_canaries_leaves_the_other_nodes_without_a_desired_revision(
+    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
+) -> None:
+    register_node(database, "edge-a", payments)
+    register_node(database, "edge-b", payments)
+    execute(database, "UPDATE node_identities SET canary = true WHERE node_id = 'edge-a'")
+    publish_variant(client, token_for("pub", "gc-publishers", "gc-editors"), payments, 1)
+    body = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()
+    assert body["rollout"]["baseline_generation"] is None
+    assert [(i["node_id"], i["desired"] is not None) for i in body["items"]] == [("edge-a", True), ("edge-b", False)]
+
+
+def test_stale_after_estimates_when_a_disconnected_node_runs_out(
+    client: TestClient, database: str, payments: str, admin: dict[str, str], token_for: Headers
+) -> None:
+    policy = client.put(f"/api/v1/deployment-sets/{payments}/policy", json={"canary_soak_seconds": 300, "max_stale_seconds": 1800},
+                        headers={**admin, "If-Match": '"0"'})
+    assert policy.status_code == 200, policy.text
+    for node_id in ("edge-1", "edge-2", "edge-3"):
+        register_node(database, node_id, payments)
+    sha = bytes.fromhex(publish_variant(client, token_for("pub", "gc-publishers", "gc-editors"), payments, 1)["content_sha256"])
+    status_row(database, "edge-1", connected=False, active=(1, 1, sha),
+               last_seen="'2026-01-01T10:00:00Z'", disconnected="'2026-01-01T10:01:00Z'")
+    status_row(database, "edge-2", connected=True, active=(1, 1, sha))
+    status_row(database, "edge-3", connected=False, active=None, last_seen="'2026-01-01T10:00:00Z'")
+    items = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"]
+    assert [(i["node_id"], i["stale_after"]) for i in items] == [("edge-1", "2026-01-01T10:31:00Z"), ("edge-2", None), ("edge-3", None)]
+    # A connected flag whose heartbeat is older than 90 s counts as disconnected.
+    execute(database, "UPDATE node_status SET last_seen_at = '2026-01-01T11:00:00Z', disconnected_at = NULL WHERE node_id = 'edge-2'")
+    items = client.get(f"/api/v1/deployment-sets/{payments}/nodes", headers=admin).json()["items"]
+    assert items[1]["stale_after"] == "2026-01-01T11:30:00Z"
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_nodes.py)
```

Expected:

```text
FAILED tests/test_nodes.py::test_a_global_admin_registers_and_a_set_admin_reads_updates_and_deletes_a_node
FAILED tests/test_nodes.py::test_a_set_admin_cannot_register_a_node_even_in_its_own_set
FAILED tests/test_nodes.py::test_nodes_before_any_publish_and_for_a_node_that_never_connected
FAILED tests/test_nodes.py::test_nodes_show_convergence_results_and_the_90_second_connected_rule
FAILED tests/test_nodes.py::test_the_canary_flag_on_a_registration - KeyError...
FAILED tests/test_nodes.py::test_nodes_during_a_canary_and_after_promotion - ...
FAILED tests/test_nodes.py::test_a_first_publish_with_canaries_leaves_the_other_nodes_without_a_desired_revision
FAILED tests/test_nodes.py::test_stale_after_estimates_when_a_disconnected_node_runs_out
8 failed, 16 passed
```

- [ ] **Step 3: Implement**

Patch for `python/control-plane/src/gateway_control/nodes.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/nodes.py b/python/control-plane/src/gateway_control/nodes.py
index dd2663f..62eeb15 100644
--- a/python/control-plane/src/gateway_control/nodes.py
+++ b/python/control-plane/src/gateway_control/nodes.py
@@ -4,18 +4,24 @@
 Only a global admin registers a node; admins of its set read, describe and delete it. Every change
 is audited. `POST .../fence` raises a set's
 epoch so restored history wins over what nodes run. `GET .../nodes` shows per-node convergence.
+
+C3 (§7.1, §11): a registration carries a `canary` flag, which applies from the next rollout. `/nodes`
+shows the newest rollout, each node's own desired revision (`plan.desired_generation`), whether it is
+in the open rollout's cohort, and when a disconnected node's limit runs out (`stale_after`).
 """
 
 from __future__ import annotations
 
+from datetime import timedelta
 from typing import Any
 from uuid import UUID
 
 import psycopg
 from fastapi import APIRouter, Depends, Path, Query, Request
 from fastapi.responses import JSONResponse, Response
-from pydantic import BaseModel, ConfigDict, Field
+from pydantic import BaseModel, ConfigDict, Field, StrictBool
 
+from gateway_control import plan
 from gateway_control.audit import AuditEntry, audited, write
 from gateway_control.problems import Problem, read_json
 from gateway_control.rbac import Caller, SetAccess, current_caller, forbidden, load_set, set_access
@@ -25,6 +31,7 @@ from gateway_control.store import node_identities as identities_store
 from gateway_control.store import node_status as status_store
 from gateway_control.store import outbox as outbox_store
 from gateway_control.store import revisions as revisions_store
+from gateway_control.store import rollouts as rollouts_store
 from gateway_control.store import sets as sets_store
 from gateway_control.store.pool import utc_iso
 
@@ -42,12 +49,17 @@ class CreateIdentityBody(BaseModel):
     node_id: str = Field(pattern=NODE_ID_PATTERN)
     set_id: UUID
     description: str | None = Field(None, max_length=256, pattern=DESCRIPTION_PATTERN)
+    canary: StrictBool = False
 
 
 class UpdateIdentityBody(BaseModel):
     model_config = ConfigDict(extra="forbid")
     set_id: UUID
     description: str | None = Field(max_length=256, pattern=DESCRIPTION_PATTERN)
+    canary: StrictBool = False  # omitted keeps the flag (`model_fields_set`); null is refused
+
+    def canary_change(self) -> bool | None:
+        return self.canary if "canary" in self.model_fields_set else None
 
 
 def identity_json(identity: identities_store.NodeIdentity) -> dict[str, Any]:
@@ -55,6 +67,7 @@ def identity_json(identity: identities_store.NodeIdentity) -> dict[str, Any]:
         "node_id": identity.node_id,
         "set_id": str(identity.set_id),
         "description": identity.description,
+        "canary": identity.canary,
         "created_by": identity.created_by,
         "created_at": utc_iso(identity.created_at),
         "updated_by": identity.updated_by,
@@ -112,13 +125,16 @@ async def create_identity(request: Request, caller: Caller = Depends(current_cal
     # sets, so binding one to a set decides which set's config that node runs, another team's node
     # included. Set admins keep GET, PUT and DELETE inside their own set.
     role = caller.global_role()
-    entry = AuditEntry(caller.subject, role, "node_identity.create", deployment_set.id, request.state.request_id, {"node_id": body.node_id})
+    details = {"node_id": body.node_id, "canary": body.canary}
+    entry = AuditEntry(caller.subject, role, "node_identity.create", deployment_set.id, request.state.request_id, details)
     async with audited(services.db, entry):
         if role != "admin":
             raise forbidden("admin")
         try:
             async with services.db.connection() as conn, conn.transaction():
-                created = await identities_store.create(conn, body.node_id, body.set_id, body.description, caller.subject)
+                created = await identities_store.create(
+                    conn, body.node_id, body.set_id, body.description, caller.subject, canary=body.canary
+                )
                 await write(conn, entry, "ok")
         except psycopg.errors.UniqueViolation:
             raise Problem(409, "node_identity_exists", "This node id is already registered.") from None
@@ -143,14 +159,17 @@ async def update_identity(
     services = get_services(request)
     body = await read_json(request, UpdateIdentityBody)
     identity, role = await _identity_and_role(request, caller, node_id)
-    entry = AuditEntry(caller.subject, role, "node_identity.update", identity.set_id, request.state.request_id, {"node_id": node_id})
+    details = {"node_id": node_id, "canary": body.canary_change()}
+    entry = AuditEntry(caller.subject, role, "node_identity.update", identity.set_id, request.state.request_id, details)
     async with audited(services.db, entry):
         if role != "admin":
             raise forbidden("admin")
         if body.set_id != identity.set_id:
             raise Problem(409, "node_identity_set_immutable", "A node's set cannot change; delete and register it again.")
         async with services.db.connection() as conn, conn.transaction():
-            updated = await identities_store.update(conn, node_id, body.description, caller.subject, set_id=identity.set_id)
+            updated = await identities_store.update(
+                conn, node_id, body.description, caller.subject, set_id=identity.set_id, canary=body.canary_change()
+            )
             if updated is None:
                 raise not_found()
             await write(conn, entry, "ok")
@@ -234,13 +253,25 @@ def last_result_json(row: status_store.NodeRow | status_store.CohortRow) -> dict
     }
 
 
-def node_json(row: status_store.NodeRow, desired: dict[str, Any]) -> dict[str, Any]:
+def stale_after(row: status_store.NodeRow) -> str | None:
+    """For a disconnected node whose active revision has a limit: max(last_seen_at, disconnected_at)
+    + the limit. An estimate; the node's own `stale_at_ms` is authoritative (C3 §11)."""
+    if row.connected or row.active_max_stale_seconds is None:
+        return None
+    last = max((t for t in (row.last_seen_at, row.disconnected_at) if t is not None), default=None)
+    if last is None:
+        return None
+    return utc_iso(last + timedelta(seconds=row.active_max_stale_seconds))
+
+
+def node_json(row: status_store.NodeRow, desired: dict[str, Any] | None, *, in_cohort: bool) -> dict[str, Any]:
+    """`desired` is the node's own desired revision (null when it has none)."""
     active = revision_ref_json(row.active_epoch, row.active_generation, row.active_sha256)
-    converged = active is not None and active == {k: desired[k] for k in ("epoch", "generation", "content_sha256")}
-    last_result = last_result_json(row)
     return {
         "node_id": row.node_id,
         "description": row.description,
+        "canary": row.canary,
+        "cohort": in_cohort,
         "connected": row.connected,
         "connected_at": utc_iso(row.connected_at) if row.connected_at else None,
         "last_seen_at": utc_iso(row.last_seen_at) if row.last_seen_at else None,
@@ -250,8 +281,10 @@ def node_json(row: status_store.NodeRow, desired: dict[str, Any]) -> dict[str, A
         "missing_capabilities": row.missing_capabilities,
         "certificate": {"serial": row.cert_serial, "not_after": utc_iso(row.cert_not_after) if row.cert_not_after else None},
         "active": active,
-        "converged": converged,
-        "last_result": last_result,
+        "desired": desired,
+        "converged": active is not None and active == desired,
+        "stale_after": stale_after(row),
+        "last_result": last_result_json(row),
     }
 
 
@@ -264,7 +297,8 @@ async def list_nodes(
 ) -> dict[str, Any]:
     set_id = access.deployment_set.id
     async with get_services(request).db.connection() as conn, conn.transaction():
-        # One snapshot for desired, summary and items, so they agree while a publish or fence commits.
+        # One snapshot for desired, rollout, summary and items, so they agree while a publish, a
+        # rollout transition or a fence commits.
         await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
         epoch = await epochs_store.get(conn, set_id)
         latest = await revisions_store.latest(conn, set_id)
@@ -275,11 +309,38 @@ async def list_nodes(
             "generation": latest.generation if latest else 0,
             "content_sha256": sha.hex() if sha else None,
         }
-        summary = await status_store.summary(conn, set_id, (epoch, desired["generation"], sha))
+        rollout = await rollouts_store.newest(conn, set_id)
+        baseline = None
+        if rollout is not None and rollout.baseline_generation is not None:
+            baseline = await revisions_store.meta(conn, set_id, rollout.baseline_generation)
+        cohort = list(rollout.cohort) if rollout is not None and rollout.state in plan.OPEN_STATES else []
+        summary = await status_store.summary(
+            conn, set_id, epoch,
+            target=(latest.generation, sha) if latest else (None, None),
+            baseline=(baseline.generation, baseline.content_sha256) if baseline else (None, None),
+            everyone=rollout is not None and rollout.state == "promoted",
+            cohort=cohort,
+        )
         rows = await status_store.page(conn, set_id, after, limit)
+    # The desired revision of every node is the rollout's target or its baseline, at the current epoch.
+    refs: dict[int, dict[str, Any] | None] = {}
+    if latest is not None:
+        refs[latest.generation] = revision_ref_json(epoch, latest.generation, sha)
+    if baseline is not None:
+        refs[baseline.generation] = revision_ref_json(epoch, baseline.generation, baseline.content_sha256)
+    view = rollout.view() if rollout is not None else None
+    items = []
+    for row in rows:
+        generation = plan.desired_generation(view, row.node_id)
+        own = refs.get(generation) if generation is not None else None
+        items.append(node_json(row, own, in_cohort=row.node_id in cohort))
     return {
         "desired": desired,
+        "rollout": {
+            "id": str(rollout.id), "state": rollout.state, "mode": rollout.mode,
+            "target_generation": rollout.target_generation, "baseline_generation": rollout.baseline_generation,
+        } if rollout is not None else None,
         "summary": summary,
-        "items": [node_json(row, desired) for row in rows],
+        "items": items,
         "next_after": rows[-1].node_id if len(rows) == limit else None,
     }
```

Patch for `python/control-plane/src/gateway_control/store/node_identities.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/store/node_identities.py b/python/control-plane/src/gateway_control/store/node_identities.py
index 6abde4b..50e60bb 100644
--- a/python/control-plane/src/gateway_control/store/node_identities.py
+++ b/python/control-plane/src/gateway_control/store/node_identities.py
@@ -15,13 +15,14 @@ class NodeIdentity:
     node_id: str
     set_id: UUID
     description: str | None
+    canary: bool
     created_by: str
     created_at: datetime
     updated_by: str
     updated_at: datetime
 
 
-_COLUMNS = "node_id, set_id, description, created_by, created_at, updated_by, updated_at"
+_COLUMNS = "node_id, set_id, description, canary, created_by, created_at, updated_by, updated_at"
 
 
 async def get(conn: Connection, node_id: str) -> NodeIdentity | None:
@@ -30,12 +31,14 @@ async def get(conn: Connection, node_id: str) -> NodeIdentity | None:
     return NodeIdentity(**row) if row else None
 
 
-async def create(conn: Connection, node_id: str, set_id: UUID, description: str | None, actor: str) -> NodeIdentity:
+async def create(
+    conn: Connection, node_id: str, set_id: UUID, description: str | None, actor: str, *, canary: bool = False
+) -> NodeIdentity:
     """Raises psycopg.errors.UniqueViolation when the node id is registered."""
     cursor = await conn.execute(
-        f"""INSERT INTO node_identities (node_id, set_id, description, created_by, updated_by)
-            VALUES (%s, %s, %s, %s, %s) RETURNING {_COLUMNS}""",
-        (node_id, set_id, description, actor, actor),
+        f"""INSERT INTO node_identities (node_id, set_id, description, canary, created_by, updated_by)
+            VALUES (%s, %s, %s, %s, %s, %s) RETURNING {_COLUMNS}""",
+        (node_id, set_id, description, canary, actor, actor),
     )
     row = await cursor.fetchone()
     assert row is not None
@@ -43,14 +46,21 @@ async def create(conn: Connection, node_id: str, set_id: UUID, description: str
 
 
 async def update(
-    conn: Connection, node_id: str, description: str | None, actor: str, *, set_id: UUID | None = None
+    conn: Connection,
+    node_id: str,
+    description: str | None,
+    actor: str,
+    *,
+    set_id: UUID | None = None,
+    canary: bool | None = None,
 ) -> NodeIdentity | None:
     """With `set_id`, only a registration still in that set is updated (the caller's role was checked
-    on it), so a delete and re-register in another set meanwhile gives None, not a foreign update."""
+    on it), so a delete and re-register in another set meanwhile gives None, not a foreign update.
+    `canary` None keeps the flag; it applies from the next rollout (C3 §4.2)."""
     cursor = await conn.execute(
-        f"""UPDATE node_identities SET description = %s, updated_by = %s, updated_at = now()
+        f"""UPDATE node_identities SET description = %s, canary = coalesce(%s, canary), updated_by = %s, updated_at = now()
             WHERE node_id = %s AND (%s::uuid IS NULL OR set_id = %s) RETURNING {_COLUMNS}""",
-        (description, actor, node_id, set_id, set_id),
+        (description, canary, actor, node_id, set_id, set_id),
     )
     row = await cursor.fetchone()
     return NodeIdentity(**row) if row else None
```

Patch for `python/control-plane/src/gateway_control/store/node_status.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/store/node_status.py b/python/control-plane/src/gateway_control/store/node_status.py
index b27eda0..70da145 100644
--- a/python/control-plane/src/gateway_control/store/node_status.py
+++ b/python/control-plane/src/gateway_control/store/node_status.py
@@ -120,8 +120,10 @@ async def seen(conn: Connection, node_ids: list[str]) -> None:
 class NodeRow:
     node_id: str
     description: str | None
+    canary: bool
     connected: bool
     connected_at: datetime | None
+    disconnected_at: datetime | None
     last_seen_at: datetime | None
     runtime_version: str | None
     capabilities: list[str]
@@ -132,6 +134,7 @@ class NodeRow:
     active_epoch: int | None
     active_generation: int | None
     active_sha256: bytes | None
+    active_max_stale_seconds: int | None  # the limit stored on the node's active revision (C3 §11)
     last_result: str | None
     last_result_epoch: int | None
     last_result_generation: int | None
@@ -139,15 +142,17 @@ class NodeRow:
     last_errors: list[dict[str, Any]]
 
 
+_CONNECTED = f"coalesce(s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds', false)"
+
 _ROWS = f"""
-SELECT n.node_id, n.description,
-       coalesce(s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds', false) AS connected,
-       s.connected_at, s.last_seen_at, s.runtime_version, coalesce(s.capabilities, '{{}}') AS capabilities,
+SELECT n.node_id, n.description, n.canary, {_CONNECTED} AS connected,
+       s.connected_at, s.disconnected_at, s.last_seen_at, s.runtime_version, coalesce(s.capabilities, '{{}}') AS capabilities,
        coalesce(s.compatibility, 'unknown') AS compatibility,
        coalesce(s.missing_capabilities, '{{}}') AS missing_capabilities, s.cert_serial, s.cert_not_after,
-       s.active_epoch, s.active_generation, s.active_sha256, s.last_result, s.last_result_epoch,
-       s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors
+       s.active_epoch, s.active_generation, s.active_sha256, r.max_stale_seconds AS active_max_stale_seconds,
+       s.last_result, s.last_result_epoch, s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors
 FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
+LEFT JOIN revisions r ON r.set_id = n.set_id AND r.generation = s.active_generation
 """
 
 
@@ -159,22 +164,47 @@ async def page(conn: Connection, set_id: UUID, after: str | None, limit: int) ->
     return [NodeRow(**row) for row in await cursor.fetchall()]
 
 
-async def summary(conn: Connection, set_id: UUID, desired: Revision) -> dict[str, int]:
+Target = tuple[int | None, bytes | None]
+"""(generation, content sha256) of a desired revision; (None, None) when there is none."""
+
+
+async def summary(
+    conn: Connection, set_id: UUID, epoch: int, *, target: Target, baseline: Target, everyone: bool, cohort: list[str]
+) -> dict[str, Any]:
     """Counts over every registered node of the set: registered, connected, converged (active equals
-    `desired`), nacked (last result was a NACK)."""
-    epoch, generation, sha = desired
+    the node's own desired revision: `target` for every node when `everyone`, else for the nodes in
+    `cohort`, `baseline` for the others), nacked (last result was a NACK), cohort (registered
+    members of `cohort`), and `generations[]` by active revision (C3 §11)."""
     cursor = await conn.execute(
         f"""SELECT count(*) AS registered,
-                   count(*) FILTER (WHERE s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds') AS connected,
-                   count(*) FILTER (WHERE s.active_epoch = %s AND s.active_generation = %s AND s.active_sha256 = %s) AS converged,
-                   count(*) FILTER (WHERE s.last_result = 'nack') AS nacked
+                   count(*) FILTER (WHERE {_CONNECTED}) AS connected,
+                   count(*) FILTER (WHERE s.active_epoch = %(epoch)s AND (
+                       ((%(everyone)s OR n.node_id = ANY(%(cohort)s))
+                            AND s.active_generation = %(t_gen)s AND s.active_sha256 = %(t_sha)s)
+                       OR (NOT (%(everyone)s OR n.node_id = ANY(%(cohort)s))
+                            AND s.active_generation = %(b_gen)s AND s.active_sha256 = %(b_sha)s))) AS converged,
+                   count(*) FILTER (WHERE s.last_result = 'nack') AS nacked,
+                   count(*) FILTER (WHERE n.node_id = ANY(%(cohort)s)) AS cohort
             FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
-            WHERE n.set_id = %s""",
-        (epoch, generation, sha, set_id),
+            WHERE n.set_id = %(set_id)s""",
+        {"epoch": epoch, "everyone": everyone, "cohort": cohort, "t_gen": target[0], "t_sha": target[1],
+         "b_gen": baseline[0], "b_sha": baseline[1], "set_id": set_id},
     )
     row = await cursor.fetchone()
     assert row is not None
-    return {key: int(row[key]) for key in ("registered", "connected", "converged", "nacked")}
+    counts: dict[str, Any] = {key: int(row[key]) for key in ("registered", "connected", "converged", "nacked", "cohort")}
+    cursor = await conn.execute(
+        """SELECT s.active_epoch AS epoch, s.active_generation AS generation, count(*) AS nodes
+           FROM node_identities n LEFT JOIN node_status s ON s.node_id = n.node_id
+           WHERE n.set_id = %s
+           GROUP BY s.active_epoch, s.active_generation
+           ORDER BY s.active_generation DESC NULLS LAST, s.active_epoch DESC NULLS LAST""",
+        (set_id,),
+    )
+    counts["generations"] = [
+        {"epoch": r["epoch"], "generation": r["generation"], "nodes": int(r["nodes"])} for r in await cursor.fetchall()
+    ]
+    return counts
 
 
 # --- C3: rollout detail (spec §7.3) --------------------------------------------------------------
@@ -199,8 +229,7 @@ class CohortRow:
 
 async def cohort(conn: Connection, set_id: UUID, node_ids: list[str]) -> list[CohortRow]:
     cursor = await conn.execute(
-        f"""SELECT c.node_id, n.node_id IS NOT NULL AS registered,
-                   coalesce(s.connected AND s.last_seen_at >= now() - interval '{CONNECTED_WITHIN_SECONDS} seconds', false) AS connected,
+        f"""SELECT c.node_id, n.node_id IS NOT NULL AS registered, {_CONNECTED} AS connected,
                    s.active_epoch, s.active_generation, s.active_sha256, s.last_result, s.last_result_epoch,
                    s.last_result_generation, s.last_result_at, coalesce(s.last_errors, '[]') AS last_errors
             FROM unnest(%s::text[]) AS c(node_id)
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_nodes.py)
```

Expected:

```text
24 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
800 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/nodes.py \
  python/control-plane/src/gateway_control/store/node_identities.py \
  python/control-plane/src/gateway_control/store/node_status.py \
  python/control-plane/tests/test_nodes.py
git commit -m "feat(control-plane): canary flag on node registrations and the rollout view in /nodes"
```

---

### Task 8: Staleness limit on snapshots, `managed_staleness`, proto comments and the descriptor pin

Spec §8. `Snapshot.max_stale_seconds` carries the revision's limit (0 when NULL) and `required_capabilities` adds `managed_staleness` when it is above 0. `control.proto` changes comments only; `test_proto.py` pins the descriptor so a field change fails CI. The regenerated Rust file changes in doc comments only; the generated Python does not change (the serialized descriptor holds no comments).

**Files:**
- Modify: `contracts/proto/gateway/control/v1/control.proto`, `crates/gateway-distribution/src/proto/gateway.control.v1.rs`, `python/control-plane/src/gateway_control/distributor/capabilities.py`, `python/control-plane/src/gateway_control/distributor/snapshots.py`, `python/control-plane/tests/conftest.py`, `python/control-plane/tests/test_distributor.py`, `python/control-plane/tests/test_outbox_consumer.py`, `python/control-plane/tests/test_proto.py`, `tests/integration/test_distribution.py`

**Interfaces:**
- Consumes: Task 1's `revisions.max_stale_seconds`; C2's `distributor/snapshots.py` and `capabilities.py`.
- Produces:
  - `capabilities.NAMES` ends with `"managed_staleness"`; `required_capabilities(document, *, max_stale_seconds: int | None = None) -> list[str]`.
  - `SetSnapshot.max_stale_seconds: int | None = None`; `SetSnapshot.message()` sets `Snapshot.max_stale_seconds = max_stale_seconds or 0`.
  - `tests/test_proto.py`: `DESCRIPTOR_SHA256 = "c98d6f2fb1c8d829e9625d16bf7014b40c6652e838454a02ffc8166208873568"`; `tests/conftest.py`: `publish_document(..., *, max_stale_seconds=None)`.

- [ ] **Step 1: Write the failing tests**

Patch for `python/control-plane/tests/conftest.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/conftest.py b/python/control-plane/tests/conftest.py
index 6316522..47796dd 100644
--- a/python/control-plane/tests/conftest.py
+++ b/python/control-plane/tests/conftest.py
@@ -294,7 +294,7 @@ def register_node(dsn: str, node_id: str, set_id: str, description: str | None =
     )
 
 
-def publish_document(dsn: str, set_id: str, document: dict[str, Any]) -> int:
+def publish_document(dsn: str, set_id: str, document: dict[str, Any], *, max_stale_seconds: int | None = None) -> int:
     """What C1's publish commits for `document` (revision, outbox row, NOTIFY), without the API and
     without `gatewayd check`, so distributor tests can publish anything. Returns the generation."""
     from gateway_control.store.drafts import canonical_bytes
@@ -306,9 +306,9 @@ def publish_document(dsn: str, set_id: str, document: dict[str, Any]) -> int:
         assert row is not None
         generation = int(row[0])
         conn.execute(
-            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version)
-               VALUES (%s, %s, %s, %s, 'test', 0)""",
-            (set_id, generation, hashlib.sha256(data).digest(), data),
+            """INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version, max_stale_seconds)
+               VALUES (%s, %s, %s, %s, 'test', 0, %s)""",
+            (set_id, generation, hashlib.sha256(data).digest(), data, max_stale_seconds),
         )
         conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
         conn.execute("SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))
```

Patch for `python/control-plane/tests/test_distributor.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_distributor.py b/python/control-plane/tests/test_distributor.py
index 9fa909b..f7e9937 100644
--- a/python/control-plane/tests/test_distributor.py
+++ b/python/control-plane/tests/test_distributor.py
@@ -300,6 +300,24 @@ def test_a_node_without_upstream_health_is_incompatible_with_a_backend_health_bl
     ]
 
 
+def test_a_staleness_limit_is_sent_and_requires_managed_staleness(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str
+) -> None:
+    """C3 §8: `max_stale_seconds` is the revision's limit; a node without `managed_staleness` is
+    shown incompatible instead of being sent a limit it would ignore."""
+    publish_document(database, payments, doc(1), max_stale_seconds=1800)
+    register_node(database, "edge-2", payments)
+    running = start_distributor()
+    node = connect_node(running, capabilities=(*fake_gatewayd_capabilities(), "managed_staleness"))
+    snapshot = node.snapshot()
+    assert (snapshot.max_stale_seconds, list(snapshot.required_capabilities)) == (1800, ["routing", "managed", "managed_staleness"])
+    older = connect_node(running, "edge-2", capabilities=fake_gatewayd_capabilities())
+    older.no_snapshot(1.0)
+    assert rows(database, "SELECT compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-2'") == [
+        ("incompatible", ["managed_staleness"])
+    ]
+
+
 def test_health_reports_live_and_ready(start_distributor: Start) -> None:
     running = start_distributor()
 
```

Patch for `python/control-plane/tests/test_outbox_consumer.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_outbox_consumer.py b/python/control-plane/tests/test_outbox_consumer.py
index 44a57d5..4d8a6f4 100644
--- a/python/control-plane/tests/test_outbox_consumer.py
+++ b/python/control-plane/tests/test_outbox_consumer.py
@@ -56,7 +56,9 @@ def test_required_capabilities_follow_the_document() -> None:
             "plugins": [{"id": "p"}],
         }
     }
-    assert capabilities.required_capabilities(full) == list(capabilities.NAMES)
+    assert capabilities.required_capabilities(full, max_stale_seconds=1800) == list(capabilities.NAMES)
+    assert "managed_staleness" not in capabilities.required_capabilities(full, max_stale_seconds=None)
+    assert capabilities.required_capabilities(DOCUMENT, max_stale_seconds=0) == ["routing", "managed"]
 
 
 def test_a_backend_health_block_requires_upstream_health() -> None:
```

Patch for `python/control-plane/tests/test_proto.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_proto.py b/python/control-plane/tests/test_proto.py
index e91b6a2..aa21c6b 100644
--- a/python/control-plane/tests/test_proto.py
+++ b/python/control-plane/tests/test_proto.py
@@ -3,6 +3,8 @@ the package and round-trips the messages the distributor sends."""
 
 from __future__ import annotations
 
+import hashlib
+
 from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
 from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc
 
@@ -22,3 +24,17 @@ def test_the_generated_code_round_trips_a_snapshot() -> None:
     assert parsed.snapshot.revision.generation == 2
     assert pb.ApplyStatus.Name(pb.APPLY_STATUS_NACK) == "APPLY_STATUS_NACK"
     assert hasattr(rpc, "ConfigurationServiceServicer") and hasattr(rpc, "add_ConfigurationServiceServicer_to_server")
+
+
+# The SHA-256 of the serialized descriptor, which excludes comments (C3 §8, C2 review A14). A field,
+# number, name or type change fails here until this constant is updated on purpose.
+DESCRIPTOR_SHA256 = "c98d6f2fb1c8d829e9625d16bf7014b40c6652e838454a02ffc8166208873568"
+
+
+def test_the_descriptor_is_pinned() -> None:
+    assert hashlib.sha256(pb.DESCRIPTOR.serialized_pb).hexdigest() == DESCRIPTOR_SHA256
+
+
+def test_the_staleness_limit_is_field_7() -> None:
+    field = pb.Snapshot.DESCRIPTOR.fields_by_name["max_stale_seconds"]
+    assert (field.number, field.type) == (7, field.TYPE_UINT64)
```

Patch for `tests/integration/test_distribution.py` (apply with `git apply`):

```diff
diff --git a/tests/integration/test_distribution.py b/tests/integration/test_distribution.py
index d9a1136..1e38298 100644
--- a/tests/integration/test_distribution.py
+++ b/tests/integration/test_distribution.py
@@ -228,7 +228,8 @@ def test_mixed_capabilities(
     node = start_node()
     lacking = fake_nodes("edge-2", capabilities=("routing", "managed", "reload"))
     wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
-    assert set(NAMES) <= set(node.status()["capabilities"])
+    # `managed_staleness` comes with the node side of C3 (C3b); until then gatewayd does not list it.
+    assert set(NAMES) - {"managed_staleness"} <= set(node.status()["capabilities"])
     port = free_port()
     lua = json.loads((REPO / "examples" / "standalone" / "gateway-lua.json").read_text())
     config = document(port, node.socket, [backend("echo-a", echo("echo-a").address)])
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_proto.py tests/test_distributor.py tests/test_outbox_consumer.py)
```

Expected:

```text
FAILED tests/test_distributor.py::test_a_staleness_limit_is_sent_and_requires_managed_staleness
FAILED tests/test_outbox_consumer.py::test_required_capabilities_follow_the_document
2 failed, 91 passed
```

- [ ] **Step 3: Implement**

Patch for `contracts/proto/gateway/control/v1/control.proto` (apply with `git apply`):

```diff
diff --git a/contracts/proto/gateway/control/v1/control.proto b/contracts/proto/gateway/control/v1/control.proto
index e86c6f3..fb37dba 100644
--- a/contracts/proto/gateway/control/v1/control.proto
+++ b/contracts/proto/gateway/control/v1/control.proto
@@ -57,12 +57,20 @@ message Snapshot {
   string payload_format = 3;
   bytes runtime_config_json = 4;
   repeated string required_capabilities = 5;
+  // Unused until E2 (control-plane secret bundles). Nodes NACK a non-empty
+  // list with SECRETS_UNSUPPORTED. Listener and upstream TLS material is
+  // operator-mounted files named in the payload.
   repeated SecretMaterial secrets = 6;
-  // Zero means no route-snapshot TTL only if an operator explicitly allows it.
+  // Staleness limit of this revision, stored with it at publish time and
+  // outside payload_sha256. 0 (the default): no limit, a disconnected node
+  // keeps serving its active config. N > 0 (at least 1800): N seconds after
+  // the last message the node received from the control plane, it answers
+  // 503 config_stale and reports not ready, until a message arrives.
   uint64 max_stale_seconds = 7;
   string minimum_runtime_version = 8;
 }
 
+// Reserved for E2; never sent before it.
 message SecretMaterial {
   string secret_id = 1;
   string version = 2;
```

Patch for `crates/gateway-distribution/src/proto/gateway.control.v1.rs` (apply with `git apply`):

```diff
diff --git a/crates/gateway-distribution/src/proto/gateway.control.v1.rs b/crates/gateway-distribution/src/proto/gateway.control.v1.rs
index 1332998..0ae2261 100644
--- a/crates/gateway-distribution/src/proto/gateway.control.v1.rs
+++ b/crates/gateway-distribution/src/proto/gateway.control.v1.rs
@@ -78,14 +78,22 @@ pub struct Snapshot {
     pub runtime_config_json: ::prost::alloc::vec::Vec<u8>,
     #[prost(string, repeated, tag = "5")]
     pub required_capabilities: ::prost::alloc::vec::Vec<::prost::alloc::string::String>,
+    /// Unused until E2 (control-plane secret bundles). Nodes NACK a non-empty
+    /// list with SECRETS_UNSUPPORTED. Listener and upstream TLS material is
+    /// operator-mounted files named in the payload.
     #[prost(message, repeated, tag = "6")]
     pub secrets: ::prost::alloc::vec::Vec<SecretMaterial>,
-    /// Zero means no route-snapshot TTL only if an operator explicitly allows it.
+    /// Staleness limit of this revision, stored with it at publish time and
+    /// outside payload_sha256. 0 (the default): no limit, a disconnected node
+    /// keeps serving its active config. N > 0 (at least 1800): N seconds after
+    /// the last message the node received from the control plane, it answers
+    /// 503 config_stale and reports not ready, until a message arrives.
     #[prost(uint64, tag = "7")]
     pub max_stale_seconds: u64,
     #[prost(string, tag = "8")]
     pub minimum_runtime_version: ::prost::alloc::string::String,
 }
+/// Reserved for E2; never sent before it.
 #[derive(Clone, PartialEq, Eq, Hash, ::prost::Message)]
 pub struct SecretMaterial {
     #[prost(string, tag = "1")]
```

Patch for `python/control-plane/src/gateway_control/distributor/capabilities.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/capabilities.py b/python/control-plane/src/gateway_control/distributor/capabilities.py
index 88eff9b..b6b4e91 100644
--- a/python/control-plane/src/gateway_control/distributor/capabilities.py
+++ b/python/control-plane/src/gateway_control/distributor/capabilities.py
@@ -1,6 +1,8 @@
 """`Snapshot.required_capabilities` derived from the document (C2 spec §7.4). The names match what
 `gatewayd` lists in `/v1/status`; the node's own check stays the final authority, so a document of
-an unexpected shape requires only `ALWAYS` and never raises."""
+an unexpected shape requires only `ALWAYS` and never raises. A revision with a staleness limit also
+requires `managed_staleness` (C3 §8), so a node that would ignore the limit is shown incompatible
+instead of being sent it."""
 
 from __future__ import annotations
 
@@ -8,7 +10,7 @@ from typing import Any
 
 ALWAYS = ("routing", "managed")
 # Every name this module can require; each must be one gatewayd lists (checked end to end).
-NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health")
+NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "managed_staleness")
 
 
 def _objects(value: Any) -> list[dict[str, Any]]:
@@ -16,7 +18,7 @@ def _objects(value: Any) -> list[dict[str, Any]]:
     return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
 
 
-def required_capabilities(document: Any) -> list[str]:
+def required_capabilities(document: Any, *, max_stale_seconds: int | None = None) -> list[str]:
     spec = document.get("spec") if isinstance(document, dict) else None
     if not isinstance(spec, dict):
         spec = {}
@@ -35,4 +37,6 @@ def required_capabilities(document: Any) -> list[str]:
     # A node without E3 does not know the field: shown as incompatible rather than NACKed.
     if any(isinstance(b.get("health"), dict) for b in _objects(spec.get("backends"))):
         required.append("upstream_health")
+    if max_stale_seconds:
+        required.append("managed_staleness")
     return required
```

Patch for `python/control-plane/src/gateway_control/distributor/snapshots.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/snapshots.py b/python/control-plane/src/gateway_control/distributor/snapshots.py
index da40b5b..4255708 100644
--- a/python/control-plane/src/gateway_control/distributor/snapshots.py
+++ b/python/control-plane/src/gateway_control/distributor/snapshots.py
@@ -1,4 +1,7 @@
-"""A set's newest snapshot, built from `revisions` and `set_epochs` (C2 spec §5.1, §7.3)."""
+"""A set's newest snapshot, built from `revisions` and `set_epochs` (C2 spec §5.1, §7.3).
+
+C3 (§8): `Snapshot.max_stale_seconds` is the revision's limit (0 when it has none), and a limit adds
+`managed_staleness` to `required_capabilities`."""
 
 from __future__ import annotations
 
@@ -28,6 +31,7 @@ class SetSnapshot:
     sha256: bytes
     document: bytes
     required: tuple[str, ...]
+    max_stale_seconds: int | None = None
 
     @property
     def snapshot_id(self) -> str:
@@ -39,7 +43,7 @@ class SetSnapshot:
         return (self.epoch, self.generation, self.sha256)
 
     def message(self) -> pb.ControlMessage:
-        """The C1 canonical bytes, byte for byte. No secrets, no TTL, no minimum version in C2."""
+        """The C1 canonical bytes, byte for byte. No secrets and no minimum version (C3 §8)."""
         revision = pb.Revision(
             source_id=f"control-plane:{self.set_id}",
             epoch=str(self.epoch),
@@ -54,6 +58,7 @@ class SetSnapshot:
                 payload_format=PAYLOAD_FORMAT,
                 runtime_config_json=self.document,
                 required_capabilities=list(self.required),
+                max_stale_seconds=self.max_stale_seconds or 0,
             )
         )
 
@@ -62,9 +67,9 @@ async def load_current(conn: Connection, set_id: UUID) -> SetSnapshot | None:
     """The newest revision with the current epoch; None before the first publish. Raises
     DigestMismatch when the stored document does not hash to `content_sha256`."""
     cursor = await conn.execute(
-        """SELECT e.epoch, r.generation, r.content_sha256, r.document
+        """SELECT e.epoch, r.generation, r.content_sha256, r.document, r.max_stale_seconds
            FROM set_epochs e
-           LEFT JOIN LATERAL (SELECT generation, content_sha256, document FROM revisions
+           LEFT JOIN LATERAL (SELECT generation, content_sha256, document, max_stale_seconds FROM revisions
                               WHERE set_id = e.set_id ORDER BY generation DESC LIMIT 1) r ON true
            WHERE e.set_id = %s""",
         (set_id,),
@@ -88,7 +93,8 @@ async def load_current(conn: Connection, set_id: UUID) -> SetSnapshot | None:
         generation=int(row["generation"]),
         sha256=sha,
         document=document,
-        required=tuple(required_capabilities(parsed)),
+        required=tuple(required_capabilities(parsed, max_stale_seconds=row["max_stale_seconds"])),
+        max_stale_seconds=row["max_stale_seconds"],
     )
 
 
```

Regenerate both proto outputs. `proto-gen` rewrites the Rust file byte for byte as the patch above left it, so it stays listed as modified (`git diff` shows only the patch's doc comments); the generated Python must not change:

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo run --locked -p proto-gen && git status --porcelain -- crates/gateway-distribution/src/proto
(cd python/control-plane && scripts/gen_proto.sh .venv/bin/python) && git status --porcelain -- python/control-plane/src/gateway_control/proto
```

Expected:

```text
$ cargo run --locked -p proto-gen ...
 M crates/gateway-distribution/src/proto/gateway.control.v1.rs
$ (cd python/control-plane ...
(no changed file)
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_proto.py tests/test_distributor.py tests/test_outbox_consumer.py)
```

Expected:

```text
93 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
803 passed
```

```bash
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked 2>&1 | grep -E "^test result|FAILED" | grep -v " 0 failed" || echo "all green"
```

Expected:

```text
$ cargo fmt --all -- --check
(no output)
$ cargo clippy ...
Finished `dev` profile [unoptimized + debuginfo] target(s) ...
$ cargo test ...
all green
```

The distributor changed: C2's end-to-end files must still pass (they run the editable install, so do not edit `src/` while they run):

```bash
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
```

Expected:

```text
25 passed
```

- [ ] **Step 5: Commit**

```bash
git add contracts/proto/gateway/control/v1/control.proto \
  crates/gateway-distribution/src/proto/gateway.control.v1.rs \
  python/control-plane/src/gateway_control/distributor/capabilities.py \
  python/control-plane/src/gateway_control/distributor/snapshots.py \
  python/control-plane/tests/conftest.py \
  python/control-plane/tests/test_distributor.py \
  python/control-plane/tests/test_outbox_consumer.py \
  python/control-plane/tests/test_proto.py \
  tests/integration/test_distribution.py
git commit -m "feat(control-plane): staleness limit on snapshots, managed_staleness capability, proto comments and descriptor pin"
```

---

### Task 9: The distributor sends each node its desired revision; conditional accept (L1) and compatibility reset (N-6)

Spec §9 (plan and per-node offers, status writes), §14 (L1, N-6), §15. `plan_cache.py` replaces `snapshots.py`: a `SetPlan` holds the newest rollout with its target and baseline snapshots; the consumer reconciles on the plan key `(epoch, rollout id, rollout version, target generation, target sha)`; each stream is offered `plan.desired(node_id)`. `node_status.accepted` inserts only while `(node_id, set_id)` is registered and resets the compatibility columns.

**Files:**
- Create: `python/control-plane/src/gateway_control/distributor/plan_cache.py`
- Modify: `python/control-plane/src/gateway_control/distributor/outbox_consumer.py`, `python/control-plane/src/gateway_control/distributor/server.py`, `python/control-plane/src/gateway_control/distributor/sessions.py`, `python/control-plane/src/gateway_control/distributor/status.py`, `python/control-plane/src/gateway_control/store/node_status.py`, `python/control-plane/tests/conftest.py`, `python/control-plane/tests/test_distributor.py`, `python/control-plane/tests/test_outbox_consumer.py`
- Delete: `python/control-plane/src/gateway_control/distributor/snapshots.py`

**Interfaces:**
- Consumes: Task 2's `plan.desired_generation`, `RolloutView`; Task 4's rollouts; Task 8's `SetSnapshot`.
- Produces:
  - `distributor/plan_cache.py`: `PlanKey = tuple[int, UUID, int, int, bytes]`, `DigestMismatch`, `SetSnapshot` (moved), `SetPlan(set_id, epoch, rollout_id, rollout_version, state, cohort: frozenset[str], target: SetSnapshot, baseline: SetSnapshot | None)` with `.key`, `.view()`, `.desired(node_id) -> SetSnapshot | None`; `load_plan(conn, set_id) -> SetPlan | None`; `plan_keys(conn, set_ids) -> dict[UUID, PlanKey]`.
  - `OutboxConsumer(db, dsn, publish: Callable[[SetPlan], None], *, retract: Callable[[UUID, SetPlan | None], None], ...)`, `cache: dict[UUID, SetPlan]`, `plan_for(set_id) -> SetPlan | None` (replaces `snapshot_for`).
  - `SessionRegistry.offer(plan: SetPlan)`, `SessionRegistry.retract(set_id, current: SetPlan | None)`.
  - `node_status.accepted(conn, node_id, set_id, *, ...) -> datetime | None` (None: not registered to that set; the stream is refused `PERMISSION_DENIED node_not_registered`).
  - `tests/conftest.py`: `add_rollout(conn, set_id, generation, *, cohort=(), soak_seconds=300) -> UUID`; `publish_document(..., cohort=(), soak_seconds=300)`.

- [ ] **Step 1: Write the failing tests**

Patch for `python/control-plane/tests/conftest.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/conftest.py b/python/control-plane/tests/conftest.py
index 47796dd..a2dd462 100644
--- a/python/control-plane/tests/conftest.py
+++ b/python/control-plane/tests/conftest.py
@@ -294,9 +294,36 @@ def register_node(dsn: str, node_id: str, set_id: str, description: str | None =
     )
 
 
-def publish_document(dsn: str, set_id: str, document: dict[str, Any], *, max_stale_seconds: int | None = None) -> int:
-    """What C1's publish commits for `document` (revision, outbox row, NOTIFY), without the API and
-    without `gatewayd check`, so distributor tests can publish anything. Returns the generation."""
+def add_rollout(conn: psycopg.Connection[Any], set_id: str, generation: int, *, cohort: tuple[str, ...] = (), soak_seconds: int = 300) -> str:
+    """The rollout C3's publish creates for `generation` (C3 spec §4.2): it supersedes the open one;
+    with a `cohort` it is a canary in state `canary`, without one an immediate, promoted rollout.
+    Returns its id."""
+    conn.execute(
+        """UPDATE rollouts SET state = 'superseded', ended_at = now(), version = version + 1
+           WHERE set_id = %s AND state IN ('canary', 'blocked', 'halted')""",
+        (set_id,),
+    )
+    promoted = not cohort
+    row = conn.execute(
+        """INSERT INTO rollouts (set_id, target_generation, baseline_generation, mode, state, cohort, soak_seconds, created_by,
+                                 promoted_by, promoted_at, ended_at)
+           SELECT %s, %s, (SELECT max(target_generation) FROM rollouts WHERE set_id = %s AND state = 'promoted'), %s, %s, %s, %s, 'test',
+                  CASE WHEN %s THEN 'test' END, CASE WHEN %s THEN now() END, CASE WHEN %s THEN now() END
+           RETURNING id""",
+        (set_id, generation, set_id, "immediate" if promoted else "canary", "promoted" if promoted else "canary", list(cohort),
+         soak_seconds, promoted, promoted, promoted),
+    ).fetchone()
+    assert row is not None
+    return str(row[0])
+
+
+def publish_document(
+    dsn: str, set_id: str, document: dict[str, Any], *, max_stale_seconds: int | None = None, cohort: tuple[str, ...] = (),
+    soak_seconds: int = 300,
+) -> int:
+    """What publish commits for `document` (revision, its rollout, outbox row, NOTIFY), without the
+    API and without `gatewayd check`, so distributor tests can publish anything. Returns the
+    generation."""
     from gateway_control.store.drafts import canonical_bytes
 
     data = canonical_bytes(document)
@@ -310,17 +337,20 @@ def publish_document(dsn: str, set_id: str, document: dict[str, Any], *, max_sta
                VALUES (%s, %s, %s, %s, 'test', 0, %s)""",
             (set_id, generation, hashlib.sha256(data).digest(), data, max_stale_seconds),
         )
+        add_rollout(conn, set_id, generation, cohort=cohort, soak_seconds=soak_seconds)
         conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, %s)", (set_id, generation))
         conn.execute("SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))
     return generation
 
 
 def restore_losing(dsn: str, set_id: str, from_generation: int) -> None:
-    """A database restore that lost the set's revisions (and outbox rows) from `from_generation` on,
-    while the distributor keeps running. As superuser, with the append-only triggers off."""
+    """A database restore that lost the set's revisions (with their rollouts and outbox rows) from
+    `from_generation` on, while the distributor keeps running. As superuser, with the append-only
+    triggers off."""
     with psycopg.connect(dsn, autocommit=True) as conn, conn.transaction():
         conn.execute("SET LOCAL session_replication_role = replica")
         conn.execute("DELETE FROM outbox WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
+        conn.execute("DELETE FROM rollouts WHERE set_id = %s AND target_generation >= %s", (set_id, from_generation))
         conn.execute("DELETE FROM revisions WHERE set_id = %s AND generation >= %s", (set_id, from_generation))
 
 
```

Patch for `python/control-plane/tests/test_distributor.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_distributor.py b/python/control-plane/tests/test_distributor.py
index f7e9937..5b7006a 100644
--- a/python/control-plane/tests/test_distributor.py
+++ b/python/control-plane/tests/test_distributor.py
@@ -2,6 +2,7 @@
 
 from __future__ import annotations
 
+import asyncio
 import datetime as dt
 import hashlib
 import json
@@ -895,7 +896,7 @@ def test_a_restore_cancels_a_pending_retry_of_a_lost_revision(
 
     def reconciled() -> bool:
         cached = consumer.cache.get(UUID(payments))
-        return (cached.key if cached is not None else None) == expected
+        return (cached.target.key if cached is not None else None) == expected
 
     wait_until(reconciled)
     node.no_snapshot(3.5)  # past the retry's due time: the lost generation 3 is never sent again
@@ -1124,3 +1125,138 @@ def test_the_rpc_cap_and_the_connection_age_apply(
     assert time.monotonic() - started < 4
     connect_node(running, "edge-1")
     running.wait_open("edge-1")
+
+
+# --- C3: per-node desired revision (spec §4.5, §9) and the accept fixes (review L1, N-6) ----------
+
+
+def transition(database: str, set_id: str, generation: int, state: str) -> None:
+    """A rollout state change as the Admin API or the monitor commits it (version + 1, NOTIFY)."""
+    promoted = state == "promoted"
+    execute(
+        database,
+        """UPDATE rollouts SET state = %s, version = version + 1, promoted_by = CASE WHEN %s THEN 't' END,
+                              promoted_at = CASE WHEN %s THEN now() END, ended_at = CASE WHEN %s THEN now() END
+           WHERE set_id = %s AND target_generation = %s""",
+        (state, promoted, promoted, promoted, set_id, generation),
+    )
+    execute(database, "SELECT pg_notify('gateway_control_outbox', %s)", (set_id,))
+
+
+def test_a_canary_sends_the_target_to_the_cohort_and_the_baseline_to_the_others(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str
+) -> None:
+    register_node(database, "edge-2", payments)
+    publish_document(database, payments, doc(1))
+    publish_document(database, payments, doc(2), cohort=("edge-1",))
+    running = start_distributor()
+    canary, other = connect_node(running), connect_node(running, "edge-2")
+
+    def applied(node: FakeNode, node_id: str) -> tuple[int, int]:
+        """The next snapshot, ACKed (one is in flight at a time); returns (epoch, generation)."""
+        snapshot = node.snapshot()
+        node.send(apply_result(node_id, snapshot))
+        return (int(snapshot.revision.epoch), snapshot.revision.generation)
+
+    assert (applied(canary, "edge-1"), applied(other, "edge-2")) == ((1, 2), (1, 1))
+    rows_sent = rows(database, "SELECT node_id, last_sent_generation FROM node_status ORDER BY node_id")
+    assert rows_sent == [("edge-1", 2), ("edge-2", 1)], "last_sent_* records each node's own desired revision"
+
+    transition(database, payments, 2, "halted")
+    other.no_snapshot(1.0)  # a halt holds: the others stay on the baseline
+    canary.no_snapshot(0.1)
+    transition(database, payments, 2, "promoted")
+    assert applied(other, "edge-2") == (1, 2)
+    canary.no_snapshot(1.0)  # it already runs the target
+
+    publish_document(database, payments, doc(3), cohort=("edge-1",))
+    assert applied(canary, "edge-1") == (1, 3)
+    other.no_snapshot(1.0)
+    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (payments,))
+    execute(database, "SELECT pg_notify('gateway_control_outbox', %s)", (payments,))
+    assert (applied(canary, "edge-1"), applied(other, "edge-2")) == ((2, 3), (2, 2)), "a fence resends each node its own revision"
+
+
+def test_a_first_publish_with_canaries_sends_nothing_to_the_others(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str
+) -> None:
+    register_node(database, "edge-2", payments)
+    publish_document(database, payments, doc(1), cohort=("edge-1",))
+    running = start_distributor()
+    canary, other = connect_node(running), connect_node(running, "edge-2")
+    assert canary.snapshot().revision.generation == 1
+    other.no_snapshot(1.0)
+    assert rows(database, "SELECT compatibility FROM node_status WHERE node_id = 'edge-2'") == [("unknown",)]
+    transition(database, payments, 1, "promoted")
+    assert other.snapshot().revision.generation == 1
+
+
+def test_a_rollback_reaches_every_node_at_once_even_with_a_halted_canary(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str
+) -> None:
+    register_node(database, "edge-2", payments)
+    publish_document(database, payments, doc(1))
+    publish_document(database, payments, doc(2), cohort=("edge-1",))
+    transition(database, payments, 2, "halted")
+    running = start_distributor()
+    canary, other = connect_node(running), connect_node(running, "edge-2")
+    first = (canary.snapshot(), other.snapshot())
+    assert [s.revision.generation for s in first] == [2, 1]
+    canary.send(nack("edge-1", first[0], "ROUTE_INVALID"))
+    other.send(apply_result("edge-2", first[1]))
+    publish_document(database, payments, doc(1))  # what a rollback to 1 commits: generation 3, immediate
+    assert (canary.snapshot().revision.generation, other.snapshot().revision.generation) == (3, 3)
+    assert rows(database, "SELECT target_generation, state FROM rollouts ORDER BY 1") == [(1, "promoted"), (2, "superseded"), (3, "promoted")]
+
+
+def test_accept_writes_only_for_a_node_still_registered_to_the_set_and_resets_compatibility(
+    start_distributor: Start, database: str, payments: str
+) -> None:
+    from gateway_control.store import node_status as status_store
+
+    running = start_distributor()
+    other = UUID(insert_set(database, "orders"))
+    execute(database, "INSERT INTO node_status (node_id, compatibility, missing_capabilities) VALUES ('edge-1', 'incompatible', '{lua_plugins}')")
+    now = dt.datetime.now(dt.UTC)
+    fields: dict[str, Any] = {
+        "runtime_version": "0.2.0", "capabilities": ["routing"], "payload_formats": [], "cert_serial": "ab",
+        "cert_not_after": now, "reported": (None, None, None),
+    }
+
+    async def accept(set_id: UUID) -> dt.datetime | None:
+        async with running.distributor.db.connection() as conn, conn.transaction():
+            result: dt.datetime | None = await status_store.accepted(conn, "edge-1", set_id, **fields)
+            return result
+
+    assert running.call(accept(other)) is None, "registered to another set: nothing is written"
+    assert rows(database, "SELECT connected, compatibility FROM node_status WHERE node_id = 'edge-1'") == [(False, "incompatible")]
+    assert running.call(accept(UUID(payments))) is not None
+    assert rows(database, "SELECT connected, compatibility, missing_capabilities FROM node_status WHERE node_id = 'edge-1'") == [
+        (True, "unknown", [])
+    ]
+    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-1'")
+    assert running.call(accept(UUID(payments))) is None
+    assert rows(database, "SELECT count(*) FROM node_status") == [(0,)]
+
+
+def test_a_node_moved_to_another_set_between_lookup_and_accept_is_refused(
+    start_distributor: Start, connect_node: Connect, database: str, payments: str, monkeypatch: pytest.MonkeyPatch
+) -> None:
+    """Review L1: the registration is read before Hello; a move committed before the accept write
+    refuses the stream instead of writing a status row for the old set."""
+    from gateway_control.distributor import server
+
+    running = start_distributor()
+    other = insert_set(database, "orders")
+    real = server.Distributor.registered_set
+
+    async def then_moved(self: Any, node_id: str) -> UUID | None:
+        found = await real(self, node_id)
+        await asyncio.to_thread(execute, database, "DELETE FROM node_identities WHERE node_id = %s", (node_id,))
+        await asyncio.to_thread(register_node, database, node_id, other)
+        return found
+
+    monkeypatch.setattr(server.Distributor, "registered_set", then_moved)
+    node = connect_node(running)
+    assert node.ended() == (grpc.StatusCode.PERMISSION_DENIED, "node_not_registered")
+    assert rows(database, "SELECT count(*) FROM node_status") == [(0,)]
```

Patch for `python/control-plane/tests/test_outbox_consumer.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_outbox_consumer.py b/python/control-plane/tests/test_outbox_consumer.py
index 4d8a6f4..2b5881f 100644
--- a/python/control-plane/tests/test_outbox_consumer.py
+++ b/python/control-plane/tests/test_outbox_consumer.py
@@ -1,5 +1,5 @@
-"""The distributor's data path (C2 spec §7.2–§7.4): peer identity, required capabilities, snapshot
-building and the outbox consumer, against real PostgreSQL 17 without gRPC."""
+"""The distributor's data path (C2 spec §7.2–§7.4, C3 spec §9): peer identity, required
+capabilities, plan building and the outbox consumer, against real PostgreSQL 17 without gRPC."""
 
 from __future__ import annotations
 
@@ -12,12 +12,12 @@ from uuid import UUID
 
 import psycopg
 import pytest
-from conftest import execute, insert_set, publish_document, register_node, restore_losing, rows
+from conftest import add_rollout, execute, insert_set, publish_document, register_node, restore_losing, rows
 from pki import TestCa
 
-from gateway_control.distributor import capabilities, identity, outbox_consumer, snapshots
+from gateway_control.distributor import capabilities, identity, outbox_consumer, plan_cache
 from gateway_control.distributor.outbox_consumer import OutboxConsumer
-from gateway_control.distributor.snapshots import SetSnapshot
+from gateway_control.distributor.plan_cache import SetPlan, SetSnapshot
 from gateway_control.store import outbox as outbox_store
 from gateway_control.store.drafts import canonical_bytes
 from gateway_control.store.pool import Database
@@ -73,8 +73,8 @@ def test_a_backend_health_block_requires_upstream_health() -> None:
 
 
 class Consumer:
-    """An `OutboxConsumer` on a private event loop; `published` records the fan-out, and
-    `stamped` whether every outbox row of the set was delivered at that moment."""
+    """An `OutboxConsumer` on a private event loop; `published` records the fan-out (each plan's
+    target snapshot), and `stamped` whether every outbox row of the set was delivered at that moment."""
 
     def __init__(self, dsn: str, *, listen: bool = True) -> None:
         self.dsn = dsn
@@ -82,16 +82,24 @@ class Consumer:
         self.db = Database(dsn, min_size=1, max_size=2)
         self.loop.run_until_complete(self.db.open())
         self.published: list[tuple[SetSnapshot, bool]] = []
-        # (set id, key of the cached snapshot) for each `retract` report; None: the set was dropped.
+        # (set id, key of the cached plan's target) for each `retract` report; None: the set was dropped.
         self.retracted: list[tuple[UUID, tuple[int, int, bytes] | None]] = []
         self.consumer = OutboxConsumer(self.db, dsn, self._publish, retract=self._retract, listen=listen)
 
-    def _retract(self, set_id: UUID, current: SetSnapshot | None) -> None:
-        self.retracted.append((set_id, current.key if current is not None else None))
+    def _retract(self, set_id: UUID, current: SetPlan | None) -> None:
+        self.retracted.append((set_id, current.target.key if current is not None else None))
 
-    def _publish(self, snapshot: SetSnapshot) -> None:
-        undelivered = rows(self.dsn, "SELECT count(*) FROM outbox WHERE set_id = %s AND delivered_at IS NULL", (snapshot.set_id,))
-        self.published.append((snapshot, undelivered == [(0,)]))
+    def _publish(self, built: SetPlan) -> None:
+        undelivered = rows(self.dsn, "SELECT count(*) FROM outbox WHERE set_id = %s AND delivered_at IS NULL", (built.set_id,))
+        self.published.append((built.target, undelivered == [(0,)]))
+
+    def plan_for(self, set_id: UUID) -> SetPlan | None:
+        return self.loop.run_until_complete(self.consumer.plan_for(set_id))
+
+    def target_for(self, set_id: UUID) -> SetSnapshot | None:
+        """What a new stream of a node on the target gets: the plan's target snapshot."""
+        found = self.plan_for(set_id)
+        return found.target if found is not None else None
 
     def run_pass(self) -> list[tuple[int, int]]:
         self.loop.run_until_complete(self.consumer.run_pass())
@@ -157,6 +165,7 @@ def test_a_digest_mismatch_leaves_the_row_and_sends_nothing(
             "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
             (corrupt, hashlib.sha256(b"other").digest(), canonical_bytes(doc(1))),
         )
+        add_rollout(conn, corrupt, 1)
         conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (corrupt,))
     publish_document(database, healthy, doc(1))
     consumer = make_consumer()
@@ -164,7 +173,7 @@ def test_a_digest_mismatch_leaves_the_row_and_sends_nothing(
     assert str(consumer.published[0][0].set_id) == healthy
     assert rows(database, "SELECT set_id::text FROM outbox WHERE delivered_at IS NULL") == [(corrupt,)]
     assert '"event":"revision_digest_mismatch"' in capsys.readouterr().err
-    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(corrupt))) is None
+    assert consumer.target_for(UUID(corrupt)) is None
 
 
 def test_a_new_epoch_is_picked_up_without_an_outbox_row(database: str, make_consumer: Callable[..., Consumer]) -> None:
@@ -176,12 +185,12 @@ def test_a_new_epoch_is_picked_up_without_an_outbox_row(database: str, make_cons
     assert consumer.run_pass() == [(1, 1), (2, 1)]
 
 
-def test_a_set_never_published_has_no_snapshot(database: str, make_consumer: Callable[..., Consumer]) -> None:
+def test_a_set_never_published_has_no_plan(database: str, make_consumer: Callable[..., Consumer]) -> None:
     set_id = insert_set(database, "payments")
     consumer = make_consumer()
-    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id))) is None
+    assert consumer.plan_for(UUID(set_id)) is None
     publish_document(database, set_id, doc(1))
-    rebuilt = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
+    rebuilt = consumer.target_for(UUID(set_id))
     assert rebuilt is not None and rebuilt.generation == 1
 
 
@@ -289,10 +298,9 @@ def test_claim_after_steps_past_rows(database: str, make_consumer: Callable[...,
 def test_a_stream_lookup_before_the_pass_does_not_swallow_the_fan_out(database: str, make_consumer: Callable[..., Consumer]) -> None:
     set_id = insert_set(database, "payments")
     consumer = make_consumer()
-    lookup = consumer.consumer.snapshot_for
-    assert consumer.loop.run_until_complete(lookup(UUID(set_id))) is None, "stream A opens before the first publish"
+    assert consumer.plan_for(UUID(set_id)) is None, "stream A opens before the first publish"
     publish_document(database, set_id, doc(1))
-    found = consumer.loop.run_until_complete(lookup(UUID(set_id)))
+    found = consumer.target_for(UUID(set_id))
     assert found is not None and found.generation == 1, "stream B opens before the pass and caches generation 1"
     assert consumer.run_pass() == [(1, 1)], "stream A still gets generation 1"
     assert consumer.run_pass() == [(1, 1)]
@@ -306,18 +314,18 @@ def test_a_fence_during_a_pass_keeps_the_newest_generation(
     consumer = make_consumer()
     consumer.run_pass()
     publish_document(database, set_id, doc(2))
-    real = snapshots.current_keys
+    real = plan_cache.plan_keys
 
-    async def fenced_first(conn: Any, set_ids: list[UUID]) -> dict[UUID, tuple[int, int, bytes]]:
+    async def fenced_first(conn: Any, set_ids: list[UUID]) -> dict[UUID, plan_cache.PlanKey]:
         # The fence commits after the outbox transaction and before the cache is reconciled.
         await asyncio.to_thread(execute, database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
         return await real(conn, set_ids)
 
-    monkeypatch.setattr(snapshots, "current_keys", fenced_first)
+    monkeypatch.setattr(plan_cache, "plan_keys", fenced_first)
     published = consumer.run_pass()
     assert published[-1] == (2, 2)
     cached = consumer.consumer.cache[UUID(set_id)]
-    assert (cached.epoch, cached.generation) == (2, 2)
+    assert (cached.epoch, cached.target.generation) == (2, 2)
 
 
 def test_a_document_that_is_not_json_does_not_block_other_sets(database: str, make_consumer: Callable[..., Consumer]) -> None:
@@ -328,6 +336,7 @@ def test_a_document_that_is_not_json_does_not_block_other_sets(database: str, ma
             "INSERT INTO revisions (set_id, generation, content_sha256, document, published_by, draft_version) VALUES (%s, 1, %s, %s, 't', 0)",
             (odd, hashlib.sha256(data).digest(), data),
         )
+        add_rollout(conn, odd, 1)
         conn.execute("INSERT INTO outbox (set_id, generation) VALUES (%s, 1)", (odd,))
     publish_document(database, healthy, doc(1))
     consumer = make_consumer()
@@ -346,10 +355,10 @@ def test_a_failing_fan_out_does_not_stop_the_others(
     consumer = make_consumer()
     delivered: list[str] = []
 
-    def publish(snapshot: SetSnapshot) -> None:
-        if str(snapshot.set_id) == first:
+    def publish(built: SetPlan) -> None:
+        if str(built.set_id) == first:
             raise RuntimeError("boom")
-        delivered.append(str(snapshot.set_id))
+        delivered.append(str(built.set_id))
 
     consumer.consumer.publish = publish
     consumer.run_pass()
@@ -467,9 +476,9 @@ def test_after_a_restore_the_restored_history_is_sent_and_a_fence_makes_it_win(
     execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (set_id,))
     consumer.run_pass()
     assert sent(consumer)[2:] == [(2, 2, canonical_bytes(restored))], "the fence re-stamps the restored history"
-    cached = consumer.consumer.cache[UUID(set_id)]
+    cached = consumer.consumer.cache[UUID(set_id)].target
     assert (cached.epoch, cached.generation, cached.document) == (2, 2, canonical_bytes(restored))
-    found = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
+    found = consumer.target_for(UUID(set_id))
     assert found is not None and (found.snapshot_id, found.document) == (f"{set_id}/2/2", canonical_bytes(restored))
     assert consumer.run_pass() == [(1, 3), (1, 2), (2, 2)], "reconciled: nothing more to send"
 
@@ -483,7 +492,7 @@ def test_a_restore_without_a_publish_is_reconciled_on_the_next_hello_and_pass(
     consumer = make_consumer()
     consumer.run_pass()
     restore_losing(database, set_id, 2)
-    found = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id)))
+    found = consumer.target_for(UUID(set_id))
     assert found is not None and (found.epoch, found.generation, found.document) == (1, 1, canonical_bytes(doc(1))), (
         "a new stream gets what revisions holds, not the cached generation 3"
     )
@@ -495,7 +504,7 @@ def test_a_restore_without_a_publish_is_reconciled_on_the_next_hello_and_pass(
     restore_losing(database, set_id, 1)
     consumer.run_pass()
     assert UUID(set_id) not in consumer.consumer.cache, "no revision left: nothing is cached or sent"
-    assert consumer.loop.run_until_complete(consumer.consumer.snapshot_for(UUID(set_id))) is None
+    assert consumer.plan_for(UUID(set_id)) is None
     assert len(consumer.published) == 3
 
 
@@ -519,18 +528,20 @@ def test_a_pass_reports_each_replaced_or_dropped_set_once_with_its_final_snapsho
 
     # A claim that read generation 2 while a stream's lookup already cached generation 3.
     publish_document(database, set_id, doc(2))
-    stale = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(sid))
+    stale = consumer.plan_for(sid)
     publish_document(database, set_id, doc(3))
-    consumer.consumer.cache[sid] = consumer.loop.run_until_complete(consumer.consumer.snapshot_for(sid))  # the lookup's gen 3
-    real = outbox_consumer.load_current
+    lookup = consumer.plan_for(sid)  # the lookup's gen 3
+    assert lookup is not None
+    consumer.consumer.cache[sid] = lookup
+    real = outbox_consumer.load_plan
     calls = 0
 
-    async def claim_reads_stale(conn: Any, wanted: UUID) -> SetSnapshot | None:
+    async def claim_reads_stale(conn: Any, wanted: UUID) -> SetPlan | None:
         nonlocal calls
         calls += 1
         return stale if calls == 1 else await real(conn, wanted)
 
-    monkeypatch.setattr(outbox_consumer, "load_current", claim_reads_stale)
+    monkeypatch.setattr(outbox_consumer, "load_plan", claim_reads_stale)
     consumer.run_pass()
     assert [s.generation for s, _ in consumer.published][-2:] == [2, 3], "the stale claim, then the reconcile"
     assert consumer.retracted[1:] == [(sid, key(3))], "one report, with what the database holds"
@@ -543,8 +554,8 @@ def test_a_pass_reports_each_replaced_or_dropped_set_once_with_its_final_snapsho
 def test_a_lookup_reads_the_document_only_when_the_cached_key_is_stale(
     database: str, make_consumer: Callable[..., Consumer], monkeypatch: pytest.MonkeyPatch
 ) -> None:
-    """Review N2: a Hello for a cached set reads only (epoch, generation, sha) and reuses the cached
-    snapshot when it matches, so a reconnect storm does not read and hash every document again.
+    """Review N2: a Hello for a cached set reads only the plan key and reuses the cached plan when it
+    matches, so a reconnect storm does not read and hash every document again.
     A changed key (a publish the pass has not seen, a restore, a fence) still reads `revisions`."""
     set_id = insert_set(database, "payments")
     sid = UUID(set_id)
@@ -552,21 +563,20 @@ def test_a_lookup_reads_the_document_only_when_the_cached_key_is_stale(
     consumer = make_consumer()
     consumer.run_pass()
     loads: list[UUID] = []
-    real = outbox_consumer.load_current
+    real = outbox_consumer.load_plan
 
-    async def counted(conn: Any, wanted: UUID) -> SetSnapshot | None:
+    async def counted(conn: Any, wanted: UUID) -> SetPlan | None:
         loads.append(wanted)
         return await real(conn, wanted)
 
-    monkeypatch.setattr(outbox_consumer, "load_current", counted)
-    lookup = consumer.consumer.snapshot_for
+    monkeypatch.setattr(outbox_consumer, "load_plan", counted)
     cached = consumer.consumer.cache[sid]
-    assert consumer.loop.run_until_complete(lookup(sid)) is cached
+    assert consumer.plan_for(sid) is cached
     assert loads == [], "the key matched: no document read"
     publish_document(database, set_id, doc(2))
-    found = consumer.loop.run_until_complete(lookup(sid))
+    found = consumer.target_for(sid)
     assert found is not None and found.generation == 2 and loads == [sid], "a newer key: read from revisions"
     assert consumer.consumer.cache[sid] is cached, "replacing an entry stays the pass's job"
     restore_losing(database, set_id, 1)
-    assert consumer.loop.run_until_complete(lookup(sid)) is None
+    assert consumer.plan_for(sid) is None
     assert loads == [sid], "no revision left: nothing to read"
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_distributor.py tests/test_outbox_consumer.py)
```

Expected:

```text
E   ImportError: cannot import name 'plan_cache' from 'gateway_control.distributor' (.../src/gateway_control/distributor/__init__.py)
ERROR tests/test_outbox_consumer.py
1 error
```

- [ ] **Step 3: Implement**

Patch for `python/control-plane/src/gateway_control/distributor/outbox_consumer.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/outbox_consumer.py b/python/control-plane/src/gateway_control/distributor/outbox_consumer.py
index 2512f68..072f8ea 100644
--- a/python/control-plane/src/gateway_control/distributor/outbox_consumer.py
+++ b/python/control-plane/src/gateway_control/distributor/outbox_consumer.py
@@ -1,23 +1,26 @@
-"""Outbox consumer and wake-up (C2 spec §7.3).
+"""Outbox consumer and wake-up (C2 spec §7.3, C3 spec §9).
 
-Wakes on `NOTIFY gateway_control_outbox` (sent by publish and by fence) and every 5 s; a poll also
-runs right after every (re)connect of the LISTEN connection, so a notification lost while it was down
-costs at most one reconnect. Each pass claims undelivered rows in transactions of up to
-`CLAIM_LIMIT`; per set it builds and verifies the newest snapshot, installs it in memory, stamps
+Wakes on `NOTIFY gateway_control_outbox` (sent by publish, rollback, fence and every rollout
+transition) and every 5 s; a poll also runs right after every (re)connect of the LISTEN connection,
+so a notification lost while it was down costs at most one reconnect. Each pass claims undelivered
+rows in transactions of up to `CLAIM_LIMIT`; per set it builds and verifies the set's plan (the
+newest rollout with its target and baseline snapshots), installs it in memory, stamps
 `delivered_at` and commits; only then does fan-out of that transaction's sets start. `delivered_at`
 means the distributor took responsibility, not that a node acknowledged. Rows it cannot deliver
 (digest mismatch) stay undelivered; `claim(after=...)` steps past them so they never hide other sets.
 
-The database, not `cache`, decides what is sent (spec §6, §7.3). A pass installs the snapshot it
-just read from `revisions` whatever the cache held, and every pass reconciles each cached set against
-`(epoch, newest generation, sha)` in the database: a fence, and a restore that removed revisions,
-both reach the cache and are fanned out. A new stream always gets a snapshot read from the database.
-So after a restore the restored history is what nodes are offered, and a fence makes it win.
-At the end of every pass, each set whose cached snapshot the pass replaced or dropped is reported
-through `retract`, so a stream's pending D3 retry of any other revision is cancelled: a retry
-never resends a revision a restore removed (review N1).
-
-Memory: `cache` holds one snapshot per deployment set, nothing else grows with the outbox.
+The database, not `cache`, decides what is sent (spec §6, §7.3). A pass installs the plan it just
+read whatever the cache held, and every pass reconciles each cached set against its plan key
+`(epoch, rollout id, rollout version, target generation, target sha)` in the database: a fence, a
+rollout state change (NOTIFY without an outbox row) and a restore that removed revisions all reach
+the cache and are fanned out. A new stream always gets a plan read from the database. So after a
+restore the restored history is what nodes are offered, and a fence makes it win. At the end of
+every pass, each set whose cached plan the pass replaced or dropped is reported through `retract`,
+so a stream's pending D3 retry of any revision other than its node's desired one is cancelled: a
+retry never resends a revision a restore removed (review N1).
+
+Memory: `cache` holds one plan (at most two documents) per deployment set, nothing else grows with
+the outbox.
 """
 
 from __future__ import annotations
@@ -28,8 +31,8 @@ from uuid import UUID
 
 import psycopg
 
-from gateway_control.distributor import snapshots
-from gateway_control.distributor.snapshots import DigestMismatch, SetSnapshot, load_current
+from gateway_control.distributor import plan_cache
+from gateway_control.distributor.plan_cache import DigestMismatch, SetPlan, load_plan
 from gateway_control.logs import log
 from gateway_control.store import outbox as outbox_store
 from gateway_control.store.pool import Database
@@ -42,18 +45,19 @@ LISTEN_CONNECT_TIMEOUT_SECONDS = 10
 
 
 class OutboxConsumer:
-    """`publish(snapshot)` fans a new snapshot out to the set's streams. `retract(set_id, current)`
-    reports, once per pass, a set whose cached snapshot the pass replaced or dropped, with what the
-    cache now holds (None: dropped). `on_registry(node_id)` hears registry changes. `listen=False`
-    (a test hook) drops the LISTEN connection, leaving the poll."""
+    """`publish(plan)` fans a new plan out to the set's streams (each gets its node's desired
+    snapshot). `retract(set_id, current)` reports, once per pass, a set whose cached plan the pass
+    replaced or dropped, with what the cache now holds (None: dropped). `on_registry(node_id)` hears
+    registry changes.
+    `listen=False` (a test hook) drops the LISTEN connection, leaving the poll."""
 
     def __init__(
         self,
         db: Database,
         dsn: str,
-        publish: Callable[[SetSnapshot], None],
+        publish: Callable[[SetPlan], None],
         *,
-        retract: Callable[[UUID, SetSnapshot | None], None] = lambda _set_id, _current: None,
+        retract: Callable[[UUID, SetPlan | None], None] = lambda _set_id, _current: None,
         on_registry: Callable[[str], None] = lambda _node_id: None,
         listen: bool = True,
     ) -> None:
@@ -63,54 +67,54 @@ class OutboxConsumer:
         self.retract = retract
         self.on_registry = on_registry
         self.listen = listen
-        self.cache: dict[UUID, SetSnapshot] = {}
+        self.cache: dict[UUID, SetPlan] = {}
         self.listening = False
         self._wake = asyncio.Event()
 
     def wake(self) -> None:
         self._wake.set()
 
-    def _fan_out(self, built: Iterable[SetSnapshot]) -> None:
-        """Offers each set's snapshot just read from the database. One failing set does not stop the others."""
-        for snapshot in built:
+    def _fan_out(self, built: Iterable[SetPlan]) -> None:
+        """Offers each set's plan just read from the database. One failing set does not stop the others."""
+        for built_plan in built:
             try:
-                self.publish(snapshot)
+                self.publish(built_plan)
             except Exception as error:  # noqa: BLE001 - its rows are delivered; the next change resends
-                log("fanout_failed", level="error", set_id=snapshot.set_id, reason=type(error).__name__)
-
-    async def snapshot_for(self, set_id: UUID) -> SetSnapshot | None:
-        """The set's newest snapshot for a new stream, as the database holds it now (spec §7.3), so
-        a restore is seen at once. It first reads only (epoch, generation, sha) and returns the
-        cached snapshot when that matches; only a miss reads, hashes and parses the document (review
-        N2: a reconnect storm must not do that once per Hello). It fills the cache only for a set not
-        cached yet: replacing an entry is the pass's job, so a lookup that read before a pass can
-        never put its older read back."""
+                log("fanout_failed", level="error", set_id=built_plan.set_id, reason=type(error).__name__)
+
+    async def plan_for(self, set_id: UUID) -> SetPlan | None:
+        """The set's plan for a new stream, as the database holds it now (spec §7.3), so a restore
+        is seen at once. It first reads only the plan key and returns the cached plan when that
+        matches; only a miss reads, hashes and parses the documents (review N2: a reconnect storm
+        must not do that once per Hello). It fills the cache only for a set not cached yet:
+        replacing an entry is the pass's job, so a lookup that read before a pass can never put its
+        older read back."""
         cached = self.cache.get(set_id)
         try:
             async with self.db.connection() as conn, conn.transaction():
-                key = (await snapshots.current_keys(conn, [set_id])).get(set_id)
+                key = (await plan_cache.plan_keys(conn, [set_id])).get(set_id)
                 if key is None:
                     return None
                 if cached is not None and cached.key == key:
                     return cached
-                snapshot = await load_current(conn, set_id)
+                loaded = await load_plan(conn, set_id)
         except DigestMismatch as error:
             log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
             return None
-        if snapshot is not None:
-            self.cache.setdefault(set_id, snapshot)
-        return snapshot
+        if loaded is not None:
+            self.cache.setdefault(set_id, loaded)
+        return loaded
 
     async def run_pass(self) -> None:
-        # Sets whose cached snapshot this pass replaced or dropped. They are reported once, at the end,
+        # Sets whose cached plan this pass replaced or dropped. They are reported once, at the end,
         # against what the cache then holds: a claim that read before a stream's own lookup can put an
-        # older snapshot in the cache, and the reconcile below puts the newer one back before then.
+        # older plan in the cache, and the reconcile below puts the newer one back before then.
         changed: set[UUID] = set()
         try:
             await self._claim_all(changed)
-            # A fence changes no outbox row, and a restore can remove revisions: reconcile every
-            # cached set against the database. The cache already holds this pass's snapshots, so a
-            # fence committed meanwhile keeps the newest generation.
+            # A fence and a rollout transition change no outbox row, and a restore can remove
+            # revisions: reconcile every cached set against the database. The cache already holds
+            # this pass's plans, so a fence committed meanwhile keeps the newest generation.
             await self._reconcile(changed)
         finally:
             self._retract(changed)
@@ -122,66 +126,66 @@ class OutboxConsumer:
             except Exception as error:  # noqa: BLE001 - one set must not stop the others
                 log("retract_failed", level="error", set_id=set_id, reason=type(error).__name__)
 
-    def _install(self, set_id: UUID, snapshot: SetSnapshot | None, changed: set[UUID]) -> None:
+    def _install(self, set_id: UUID, new: SetPlan | None, changed: set[UUID]) -> None:
         previous = self.cache.get(set_id)
-        if snapshot is None:
+        if new is None:
             self.cache.pop(set_id, None)
         else:
-            self.cache[set_id] = snapshot
-        if (previous.key if previous is not None else None) != (snapshot.key if snapshot is not None else None):
+            self.cache[set_id] = new
+        if (previous.key if previous is not None else None) != (new.key if new is not None else None):
             changed.add(set_id)
 
     async def _claim_all(self, changed: set[UUID]) -> None:
         after = 0
         while True:
             # Every set built in this transaction is fanned out, even when a stream lookup already
-            # cached the same snapshot: a stream that opened before it existed still needs it.
-            built: list[SetSnapshot] = []
+            # cached the same plan: a stream that opened before it existed still needs it.
+            built: list[SetPlan] = []
             async with self.db.connection() as conn, conn.transaction():
                 items = await outbox_store.claim(conn, CLAIM_LIMIT, after=after)
                 if not items:
                     break
                 after = items[-1].id
-                # The newest revision of each set covers every claimed generation of it.
+                # The plan of the newest rollout covers every claimed generation of the set.
                 for set_id in dict.fromkeys(item.set_id for item in items):
                     try:
-                        snapshot = await load_current(conn, set_id)
+                        loaded = await load_plan(conn, set_id)
                     except DigestMismatch as error:
                         # The rows stay undelivered; nothing is sent for this set.
                         log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
                         continue
-                    if snapshot is None:
+                    if loaded is None:
                         continue
                     # The database wins, even over a cached higher generation (a restore).
-                    self._install(set_id, snapshot, changed)
-                    count = await outbox_store.mark_delivered(conn, set_id, snapshot.generation)
-                    log("outbox_processed", set_id=set_id, generation=snapshot.generation, count=count)
-                    built.append(snapshot)
+                    self._install(set_id, loaded, changed)
+                    count = await outbox_store.mark_delivered(conn, set_id, loaded.target.generation)
+                    log("outbox_processed", set_id=set_id, generation=loaded.target.generation, count=count)
+                    built.append(loaded)
             # Committed: these rows are delivered, so fan out now, before a later transaction can fail.
             self._fan_out(built)
 
     async def _reconcile(self, changed: set[UUID]) -> None:
-        """Replaces each cached snapshot whose (epoch, generation, sha) is no longer the database's,
-        and fans the replacement out; drops a set with no revision left, or whose newest fails the
-        digest check (nothing is sent for it)."""
+        """Replaces each cached plan whose key is no longer the database's, and fans the replacement
+        out; drops a set with no rollout left, or whose target or baseline fails the digest check
+        (nothing is sent for it)."""
         cached = list(self.cache)
         if not cached:
             return
-        replaced: list[SetSnapshot] = []
+        replaced: list[SetPlan] = []
         async with self.db.connection() as conn, conn.transaction():
-            keys = await snapshots.current_keys(conn, cached)
+            keys = await plan_cache.plan_keys(conn, cached)
             for set_id in cached:
                 key = keys.get(set_id)
                 if key is not None and key == self.cache[set_id].key:
                     continue
                 try:
-                    snapshot = None if key is None else await load_current(conn, set_id)
+                    loaded = None if key is None else await load_plan(conn, set_id)
                 except DigestMismatch as error:
                     log("revision_digest_mismatch", level="error", set_id=error.set_id, generation=error.generation)
-                    snapshot = None
-                self._install(set_id, snapshot, changed)
-                if snapshot is not None:
-                    replaced.append(snapshot)
+                    loaded = None
+                self._install(set_id, loaded, changed)
+                if loaded is not None:
+                    replaced.append(loaded)
         self._fan_out(replaced)
 
     async def _idle(self, stop: asyncio.Event) -> None:
```

Create `python/control-plane/src/gateway_control/distributor/plan_cache.py`:

```python
"""A set's rollout plan, built from `rollouts`, `revisions` and `set_epochs` (C3 spec §9; replaces
C2's `snapshots.py`).

A `SetPlan` holds the set's epoch, its newest rollout (id, version, state, cohort) and that rollout's
target and baseline snapshots, each read from `revisions` and digest-checked as in C2: at most two
documents per set. `SetPlan.desired(node_id)` is the snapshot that node should run (`plan.py`
§4.5). The plan key `(epoch, rollout id, rollout version, target generation, target sha256)` changes
on a publish, a rollback, a fence, a restore and every rollout state change, never on a gate update.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from gateway_control import plan
from gateway_control.distributor import PAYLOAD_FORMAT
from gateway_control.distributor.capabilities import required_capabilities
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store.pool import Connection

PlanKey = tuple[int, UUID, int, int, bytes]


class DigestMismatch(Exception):
    def __init__(self, set_id: UUID, generation: int) -> None:
        super().__init__(f"revision {generation} of {set_id} does not match its content_sha256")
        self.set_id = set_id
        self.generation = generation


@dataclass(frozen=True)
class SetSnapshot:
    set_id: UUID
    epoch: int
    generation: int
    sha256: bytes
    document: bytes
    required: tuple[str, ...]
    max_stale_seconds: int | None = None

    @property
    def snapshot_id(self) -> str:
        return f"{self.set_id}/{self.epoch}/{self.generation}"

    @property
    def key(self) -> tuple[int, int, bytes]:
        """What identifies the snapshot in the database: (epoch, generation, content sha256)."""
        return (self.epoch, self.generation, self.sha256)

    def message(self) -> pb.ControlMessage:
        """The C1 canonical bytes, byte for byte. No secrets and no minimum version (C3 §8)."""
        revision = pb.Revision(
            source_id=f"control-plane:{self.set_id}",
            epoch=str(self.epoch),
            generation=self.generation,
            snapshot_id=self.snapshot_id,
            payload_sha256=self.sha256,
        )
        return pb.ControlMessage(
            snapshot=pb.Snapshot(
                deployment_set_id=str(self.set_id),
                revision=revision,
                payload_format=PAYLOAD_FORMAT,
                runtime_config_json=self.document,
                required_capabilities=list(self.required),
                max_stale_seconds=self.max_stale_seconds or 0,
            )
        )


@dataclass(frozen=True)
class SetPlan:
    set_id: UUID
    epoch: int
    rollout_id: UUID
    rollout_version: int
    state: str
    cohort: frozenset[str]
    target: SetSnapshot
    baseline: SetSnapshot | None

    @property
    def key(self) -> PlanKey:
        return (self.epoch, self.rollout_id, self.rollout_version, self.target.generation, self.target.sha256)

    def view(self) -> plan.RolloutView:
        baseline = self.baseline.generation if self.baseline is not None else None
        return plan.RolloutView(self.state, self.target.generation, baseline, self.cohort)

    def desired(self, node_id: str) -> SetSnapshot | None:
        generation = plan.desired_generation(self.view(), node_id)
        if generation == self.target.generation:
            return self.target
        if self.baseline is not None and generation == self.baseline.generation:
            return self.baseline
        return None


def _snapshot(set_id: UUID, epoch: int, row: dict[str, Any]) -> SetSnapshot:
    document = bytes(row["document"])
    sha = bytes(row["content_sha256"])
    if hashlib.sha256(document).digest() != sha:
        raise DigestMismatch(set_id, int(row["generation"]))
    try:
        parsed = json.loads(document)
    except (ValueError, RecursionError):
        # C1 stores canonical JSON; bytes that are not are still sent as published, and the node's
        # own checks NACK them. Raising here would stop every pass at this set.
        parsed = None
    return SetSnapshot(
        set_id=set_id,
        epoch=epoch,
        generation=int(row["generation"]),
        sha256=sha,
        document=document,
        required=tuple(required_capabilities(parsed, max_stale_seconds=row["max_stale_seconds"])),
        max_stale_seconds=row["max_stale_seconds"],
    )


async def load_plan(conn: Connection, set_id: UUID) -> SetPlan | None:
    """The plan of the set's newest rollout; None before the first publish (or when a restore left
    no rollout). Raises DigestMismatch when the target or the baseline document does not hash to its
    `content_sha256`."""
    cursor = await conn.execute(
        """SELECT e.epoch, r.id, r.version, r.state, r.cohort, r.target_generation, r.baseline_generation
           FROM set_epochs e
           JOIN LATERAL (SELECT id, version, state, cohort, target_generation, baseline_generation FROM rollouts
                         WHERE set_id = e.set_id ORDER BY target_generation DESC LIMIT 1) r ON true
           WHERE e.set_id = %s""",
        (set_id,),
    )
    head = await cursor.fetchone()
    if head is None:
        return None
    generations = [head["target_generation"]]
    if head["baseline_generation"] is not None:
        generations.append(head["baseline_generation"])
    cursor = await conn.execute(
        """SELECT generation, content_sha256, document, max_stale_seconds FROM revisions
           WHERE set_id = %s AND generation = ANY(%s)""",
        (set_id, generations),
    )
    revisions = {int(row["generation"]): row for row in await cursor.fetchall()}
    epoch = int(head["epoch"])
    target = _snapshot(set_id, epoch, revisions[head["target_generation"]])
    baseline = None
    if head["baseline_generation"] is not None:
        baseline = _snapshot(set_id, epoch, revisions[head["baseline_generation"]])
    return SetPlan(
        set_id=set_id,
        epoch=epoch,
        rollout_id=head["id"],
        rollout_version=int(head["version"]),
        state=head["state"],
        cohort=frozenset(head["cohort"]),
        target=target,
        baseline=baseline,
    )


async def plan_keys(conn: Connection, set_ids: list[UUID]) -> dict[UUID, PlanKey]:
    """The plan key of each set, read without the documents. A set with no rollout (never
    published, or a restore removed them all) is absent."""
    cursor = await conn.execute(
        """SELECT e.set_id, e.epoch, r.id, r.version, r.target_generation, v.content_sha256
           FROM set_epochs e
           JOIN LATERAL (SELECT id, version, target_generation FROM rollouts
                         WHERE set_id = e.set_id ORDER BY target_generation DESC LIMIT 1) r ON true
           JOIN revisions v ON v.set_id = e.set_id AND v.generation = r.target_generation
           WHERE e.set_id = ANY(%s)""",
        (set_ids,),
    )
    return {
        row["set_id"]: (int(row["epoch"]), row["id"], int(row["version"]), int(row["target_generation"]), bytes(row["content_sha256"]))
        for row in await cursor.fetchall()
    }
```

Patch for `python/control-plane/src/gateway_control/distributor/server.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/server.py b/python/control-plane/src/gateway_control/distributor/server.py
index 0450abe..3105e9a 100644
--- a/python/control-plane/src/gateway_control/distributor/server.py
+++ b/python/control-plane/src/gateway_control/distributor/server.py
@@ -26,7 +26,7 @@ from gateway_control.distributor.health import start as start_health
 from gateway_control.distributor.identity import IdentityInvalid, PeerIdentity, peer_identity
 from gateway_control.distributor.outbox_consumer import OutboxConsumer
 from gateway_control.distributor.sessions import Close, Session, SessionRegistry, missing_for
-from gateway_control.distributor.snapshots import SetSnapshot
+from gateway_control.distributor.plan_cache import SetSnapshot
 from gateway_control.distributor.status import StatusWriter
 from gateway_control.logs import log
 from gateway_control.problems import Problem
@@ -460,7 +460,9 @@ async def _run(d: Distributor, session: Session, messages: AsyncIterator[pb.Node
     waiting: asyncio.Task[tuple[str, Any]] | None = None
     try:
         apply_deadline: float | None = None
-        snapshot = await d.consumer.snapshot_for(session.set_id)
+        # The node's own desired snapshot from the set's plan (C3 §9); none offers nothing.
+        current = await d.consumer.plan_for(session.set_id)
+        snapshot = current.desired(session.node_id) if current is not None else None
         if snapshot is not None:
             apply_deadline = await _offer(d, session, snapshot, context)
         now = loop.time()
```

Patch for `python/control-plane/src/gateway_control/distributor/sessions.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/sessions.py b/python/control-plane/src/gateway_control/distributor/sessions.py
index 4472525..49a5ca9 100644
--- a/python/control-plane/src/gateway_control/distributor/sessions.py
+++ b/python/control-plane/src/gateway_control/distributor/sessions.py
@@ -1,6 +1,6 @@
 """One `Connect` stream (C2 spec §5.2, §5.3, §7.4).
 
-The handler runs one loop per stream: messages from the node, new snapshots for the set, close
+The handler runs one loop per stream: messages from the node, new snapshots for the node, close
 requests (superseded, unregistered, shutdown) and timers (heartbeat every 10 s, 30 s idle, 120 s
 per unacknowledged snapshot, certificate `notAfter`). At most one snapshot is unacknowledged; a
 newer one waits, and only the newest waiting one is sent. An offer that is not newer than what the
@@ -8,6 +8,10 @@ stream already sent or holds is dropped, so a repeated fan-out never resends a s
 exception is owner decision D3: a snapshot NACKed only for temporary reasons is sent again on the
 same stream with a doubling backoff, driven by the same loop (no task, no sleep in the handler).
 
+C3 (§9): a stream is offered its own node's desired snapshot from the set's plan (`SetPlan.desired`),
+not the set's newest revision; a node with none (outside the cohort of a first canary) is offered
+nothing.
+
 The constants are module attributes read at use time, so tests can shorten them.
 """
 
@@ -23,7 +27,7 @@ import grpc
 
 from gateway_control.distributor import PAYLOAD_FORMAT
 from gateway_control.distributor.identity import PeerIdentity
-from gateway_control.distributor.snapshots import SetSnapshot
+from gateway_control.distributor.plan_cache import SetPlan, SetSnapshot
 from gateway_control.problems import storable_text
 from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
 
@@ -139,8 +143,8 @@ class Session:
         self.retry, self.retry_delay = None, None
 
     def retract(self, current: SetSnapshot | None) -> None:
-        """A pass replaced or dropped the set's cached snapshot; `current` is the database's now. A
-        pending retry of any other revision is cancelled (review N1): after a restore, the lost
+        """A pass replaced or dropped the set's cached plan; `current` is this node's desired snapshot
+        now. A pending retry of any other revision is cancelled (review N1): after a restore, the lost
         revision is never sent again. A newer `current` reaches the stream as an offer."""
         if self.retry is not None and (current is None or self.retry.key != current.key):
             self.reset_retry()
@@ -197,15 +201,18 @@ class SessionRegistry:
         if self.by_node.get(session.node_id) is session:
             del self.by_node[session.node_id]
 
-    def offer(self, snapshot: SetSnapshot) -> None:
+    def offer(self, plan: SetPlan) -> None:
+        """Each stream of the set gets its node's desired snapshot; a node with none gets nothing."""
         for session in list(self.by_node.values()):
-            if session.set_id == snapshot.set_id:
-                session.offer(snapshot)
+            if session.set_id == plan.set_id:
+                desired = plan.desired(session.node_id)
+                if desired is not None:
+                    session.offer(desired)
 
-    def retract(self, set_id: UUID, current: SetSnapshot | None) -> None:
+    def retract(self, set_id: UUID, current: SetPlan | None) -> None:
         for session in list(self.by_node.values()):
             if session.set_id == set_id:
-                session.retract(current)
+                session.retract(current.desired(session.node_id) if current is not None else None)
 
     def close_all(self, code: grpc.StatusCode, details: str) -> None:
         for session in list(self.by_node.values()):
```

Delete `python/control-plane/src/gateway_control/distributor/snapshots.py` (its content moved to `plan_cache.py`):

```bash
git rm -q python/control-plane/src/gateway_control/distributor/snapshots.py
```

Patch for `python/control-plane/src/gateway_control/distributor/status.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/status.py b/python/control-plane/src/gateway_control/distributor/status.py
index a2b748d..23e0680 100644
--- a/python/control-plane/src/gateway_control/distributor/status.py
+++ b/python/control-plane/src/gateway_control/distributor/status.py
@@ -1,5 +1,6 @@
 """`node_status` writes (C2 spec §7.4): on accept, on send, on ApplyResult, on close, and one
-`last_seen_at` statement for every open stream every 30 s.
+`last_seen_at` statement for every open stream every 30 s. C3 (§9): accept writes only while the
+node is still registered to the stream's set (review L1) and resets the compatibility (review N-6).
 
 `SEEN_FLUSH_SECONDS` is read at use time, so tests can shorten it."""
 
@@ -8,7 +9,7 @@ from __future__ import annotations
 import psycopg
 
 from gateway_control.distributor.sessions import Session, errors_of, revision_of
-from gateway_control.distributor.snapshots import SetSnapshot
+from gateway_control.distributor.plan_cache import SetSnapshot
 from gateway_control.problems import storable_text
 from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
 from gateway_control.store import node_status as status_store
@@ -22,14 +23,16 @@ class StatusWriter:
         self.db = db
 
     async def accepted(self, session: Session) -> bool:
-        """False when the registration was deleted meanwhile (the row's foreign key). Records the
-        row's `connected_at` on the session, so `closed` never marks a newer stream disconnected."""
+        """False when the node is no longer registered to the stream's set: deleted, or moved to
+        another set, meanwhile. Records the row's `connected_at` on the session, so `closed` never
+        marks a newer stream disconnected."""
         hello = session.hello
         try:
             async with self.db.connection() as conn, conn.transaction():
-                session.connected_at = await status_store.accepted(
+                connected_at = await status_store.accepted(
                     conn,
                     session.node_id,
+                    session.set_id,
                     runtime_version=storable_text(hello.runtime_version[:64]),
                     capabilities=[storable_text(name[:64]) for name in list(hello.capabilities)[:64]],
                     payload_formats=[storable_text(name[:128]) for name in list(hello.supported_payload_formats)[:16]],
@@ -39,6 +42,9 @@ class StatusWriter:
                 )
         except psycopg.errors.ForeignKeyViolation:
             return False
+        if connected_at is None:
+            return False
+        session.connected_at = connected_at
         return True
 
     async def sent(self, session: Session, snapshot: SetSnapshot) -> None:
```

Patch for `python/control-plane/src/gateway_control/store/node_status.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/store/node_status.py b/python/control-plane/src/gateway_control/store/node_status.py
index 70da145..aab6836 100644
--- a/python/control-plane/src/gateway_control/store/node_status.py
+++ b/python/control-plane/src/gateway_control/store/node_status.py
@@ -30,6 +30,7 @@ async def disconnect_all(conn: Connection) -> None:
 async def accepted(
     conn: Connection,
     node_id: str,
+    set_id: UUID,
     *,
     runtime_version: str,
     capabilities: list[str],
@@ -37,16 +38,20 @@ async def accepted(
     cert_serial: str,
     cert_not_after: datetime,
     reported: Revision,
-) -> datetime:
-    """Returns the row's new `connected_at`, which identifies this stream to `closed`.
-
-    `active_*` restarts from what the Hello reports as active: a node that restarted (no disk cache
-    in C2) runs nothing until its next ApplyResult, so the revision from before is no longer active."""
+) -> datetime | None:
+    """Returns the row's new `connected_at`, which identifies this stream to `closed`; None when
+    `node_id` is no longer registered to `set_id` (deleted or moved meanwhile, C3 review L1), and
+    then nothing is written.
+
+    `active_*` restarts from what the Hello reports as active: a node that restarted runs nothing
+    from before until it reports it. `compatibility` restarts at `unknown` (C3 review N-6): it is
+    written again on the stream's first offer, against the capabilities of this Hello."""
     cursor = await conn.execute(
         """INSERT INTO node_status (node_id, connected, connected_at, last_seen_at, runtime_version, capabilities,
                                     payload_formats, cert_serial, cert_not_after, reported_epoch, reported_generation,
                                     reported_sha256, active_epoch, active_generation, active_sha256)
-           VALUES (%s, true, now(), now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
+           SELECT %s, true, now(), now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
+           WHERE EXISTS (SELECT 1 FROM node_identities WHERE node_id = %s AND set_id = %s)
            ON CONFLICT (node_id) DO UPDATE SET
                connected = true, connected_at = now(), last_seen_at = now(),
                runtime_version = EXCLUDED.runtime_version, capabilities = EXCLUDED.capabilities,
@@ -54,12 +59,14 @@ async def accepted(
                cert_not_after = EXCLUDED.cert_not_after, reported_epoch = EXCLUDED.reported_epoch,
                reported_generation = EXCLUDED.reported_generation, reported_sha256 = EXCLUDED.reported_sha256,
                active_epoch = EXCLUDED.active_epoch, active_generation = EXCLUDED.active_generation,
-               active_sha256 = EXCLUDED.active_sha256
+               active_sha256 = EXCLUDED.active_sha256, compatibility = 'unknown', missing_capabilities = '{}'
            RETURNING connected_at""",
-        (node_id, runtime_version, capabilities, payload_formats, cert_serial, cert_not_after, *reported, *reported),
+        (node_id, runtime_version, capabilities, payload_formats, cert_serial, cert_not_after, *reported, *reported,
+         node_id, set_id),
     )
     row = await cursor.fetchone()
-    assert row is not None
+    if row is None:
+        return None
     connected_at: datetime = row["connected_at"]
     return connected_at
 
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_distributor.py tests/test_outbox_consumer.py)
```

Expected:

```text
95 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
808 passed
```

The distributor changed: C2's end-to-end files must still pass (they run the editable install, so do not edit `src/` while they run):

```bash
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
```

Expected:

```text
25 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/distributor/outbox_consumer.py \
  python/control-plane/src/gateway_control/distributor/plan_cache.py \
  python/control-plane/src/gateway_control/distributor/server.py \
  python/control-plane/src/gateway_control/distributor/sessions.py \
  python/control-plane/src/gateway_control/distributor/status.py \
  python/control-plane/src/gateway_control/store/node_status.py \
  python/control-plane/tests/conftest.py \
  python/control-plane/tests/test_distributor.py \
  python/control-plane/tests/test_outbox_consumer.py
git commit -m "feat(control-plane): the distributor sends each node its desired revision from the rollout plan; conditional accept (L1) and compatibility reset (N-6)"
```

`python/control-plane/src/gateway_control/distributor/snapshots.py` is already staged by `git rm`.

---

### Task 10: The rollout monitor: automatic promotion, halt and block

Spec §4.3, §4.4, §9. One transaction per rollout: lock the row (5 s `lock_timeout`; a locked row is skipped), read the cohort, `plan.evaluate`, write state or gate, audit (`system:distributor`, role NULL, uuid4 request id) and NOTIFY. It runs on pokes (a cohort node's accept, close or ApplyResult; each outbox pass that changed the set's plan) and on a 5 s tick for every `canary`/`blocked` rollout. Distributor startup clears every `gate_since`. The API's manual transitions log `reason` too.

**Files:**
- Create: `python/control-plane/src/gateway_control/distributor/rollout_monitor.py`, `python/control-plane/tests/test_rollout_monitor.py`
- Modify: `python/control-plane/src/gateway_control/distributor/server.py`, `python/control-plane/src/gateway_control/rollouts.py`, `python/control-plane/tests/test_rollouts.py`

**Interfaces:**
- Consumes: Task 2's `plan.evaluate`, `Member`, `EVALUATED_STATES`; Task 4's `rollouts_store.{lock, open_ids, halt, promote, set_state, set_gate, reset_gates}`; Task 6's `node_status.cohort`; Task 9's `SetPlan`, consumer `cache` and `wake`, `sessions.missing_for`.
- Produces:
  - `distributor/rollout_monitor.py`: `ACTOR = "system:distributor"`, `TICK_SECONDS = 5.0`, `MAX_ERROR_CODES = 20`, `utc_now() -> datetime`, `RolloutMonitor(db, sessions, plans: Mapping[UUID, SetPlan], wake: Callable[[], None], *, clock=utc_now)` with `poke(set_id)`, `run(stop)`, `evaluate_set(set_id)`, `evaluate(set_id, rollout_id)`.
  - `Distributor(settings, *, listen=True, clock=utc_now)` with `monitor`, `poke_if_cohort(session)`; logs `rollout_state{set_id, rollout_id, from, to, reason}` with reason `soak_elapsed`, `nack`, `capability_missing`, `restart_required`, `restart_done` (distributor) or `forced`, `manual` (API), and `rollout_gate{set_id, rollout_id, open}`.

- [ ] **Step 1: Write the failing tests**

Create `python/control-plane/tests/test_rollout_monitor.py`:

```python
"""The rollout monitor (C3 spec §4.3, §4.4, §9): the gate and the soak on an injected clock, automatic
halt, block and promotion with their audit rows, against real PostgreSQL 17; then end to end through
a running distributor with fake nodes."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import time
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

import psycopg
import pytest
from conftest import RunningDistributor, execute, insert_set, publish_document, register_node, rows
from fake_node import FakeNode, apply_result, hello

from gateway_control.distributor.identity import PeerIdentity
from gateway_control.distributor.plan_cache import SetPlan, load_plan
from gateway_control.distributor.rollout_monitor import RolloutMonitor
from gateway_control.distributor.sessions import Session, SessionRegistry
from gateway_control.proto.gateway.control.v1 import control_pb2 as pb
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.drafts import canonical_bytes
from gateway_control.store.pool import Database

DOCUMENT: dict[str, Any] = {"apiVersion": "gateway.example.org/v1alpha1", "kind": "GatewayConfig", "spec": {"routes": []}}
T0 = dt.datetime(2026, 12, 15, 10, 0, tzinfo=dt.UTC)


def doc(n: int) -> dict[str, Any]:
    return {**DOCUMENT, "metadata": {"name": f"gen-{n}"}}


def sha(n: int) -> bytes:
    return hashlib.sha256(canonical_bytes(doc(n))).digest()


class Harness:
    """A `RolloutMonitor` on a private event loop, with a clock the test sets."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.now = T0
        self.wakes = 0
        self.loop = asyncio.new_event_loop()
        self.db = Database(dsn, min_size=1, max_size=2)
        self.loop.run_until_complete(self.db.open())
        self.sessions = SessionRegistry()
        self.plans: dict[UUID, SetPlan] = {}
        self.monitor = RolloutMonitor(self.db, self.sessions, self.plans, self._wake, clock=lambda: self.now)

    def _wake(self) -> None:
        self.wakes += 1

    def at(self, seconds: float, set_id: str) -> None:
        """Evaluates the set at T0 + `seconds`."""
        self.now = T0 + dt.timedelta(seconds=seconds)
        self.loop.run_until_complete(self.monitor.evaluate_set(UUID(set_id)))

    def load_plan(self, set_id: str) -> None:
        async def load() -> SetPlan | None:
            async with self.db.connection() as conn, conn.transaction():
                return await load_plan(conn, UUID(set_id))

        found = self.loop.run_until_complete(load())
        assert found is not None
        self.plans[UUID(set_id)] = found

    def close(self) -> None:
        self.loop.run_until_complete(self.db.close())
        self.loop.close()


@pytest.fixture
def harness(database: str) -> Iterator[Harness]:
    made = Harness(database)
    yield made
    made.close()


@pytest.fixture
def payments(database: str) -> str:
    """Canary edge-a and default edge-b; generation 1 promoted, generation 2 in canary (soak 300)."""
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",))
    return set_id


def status(database: str, node_id: str, *, active: int | None, result: str | None = None, errors: list[dict[str, str]] | None = None,
           connected: bool = True, epoch: int = 1, seen_seconds_ago: int = 0) -> None:
    execute(
        database,
        """INSERT INTO node_status (node_id, connected, last_seen_at, active_epoch, active_generation, active_sha256,
                                    last_result, last_result_epoch, last_result_generation, last_result_at, last_errors)
           VALUES (%s, %s, now() - make_interval(secs => %s), %s, %s, %s, %s, %s, %s, now(), %s)
           ON CONFLICT (node_id) DO UPDATE SET connected = EXCLUDED.connected, last_seen_at = EXCLUDED.last_seen_at,
               active_epoch = EXCLUDED.active_epoch, active_generation = EXCLUDED.active_generation,
               active_sha256 = EXCLUDED.active_sha256, last_result = EXCLUDED.last_result,
               last_result_epoch = EXCLUDED.last_result_epoch, last_result_generation = EXCLUDED.last_result_generation,
               last_errors = EXCLUDED.last_errors""",
        (node_id, connected, seen_seconds_ago, epoch if active else None, active, sha(active) if active else None, result,
         epoch if result else None, 2 if result else None, json.dumps(errors or [])),
    )


def rollout(database: str, generation: int = 2) -> tuple[Any, ...]:
    [row] = rows(database, "SELECT state, gate_since, version, halt_reason, promoted_by, halted_by FROM rollouts WHERE target_generation = %s",
                 (generation,))
    return tuple(row)


def audit(database: str) -> list[tuple[Any, ...]]:
    return rows(database, "SELECT actor, role, action, result, details FROM audit_log WHERE action LIKE 'rollout.%%' ORDER BY id")


def test_the_soak_promotes_after_the_gate_held_300_seconds(harness: Harness, database: str, payments: str) -> None:
    harness.at(0, payments)
    assert rollout(database)[:2] == ("canary", None), "edge-a has not applied the target"
    status(database, "edge-a", active=2, result="ack")
    harness.at(10, payments)
    assert rollout(database)[:3] == ("canary", T0 + dt.timedelta(seconds=10), 1), "the gate opened; the ETag does not move"
    harness.at(309, payments)
    assert rollout(database)[:2] == ("canary", T0 + dt.timedelta(seconds=10))
    assert harness.wakes == 0
    harness.at(310, payments)
    state, _, version, _, promoted_by, _ = rollout(database)
    assert (state, version, promoted_by) == ("promoted", 2, "system:distributor")
    assert harness.wakes == 1
    [(actor, role, action, result, details)] = audit(database)
    assert (actor, role, action, result) == ("system:distributor", None, "rollout.promote", "ok")
    assert details == {"rollout_id": details["rollout_id"], "generation": 2, "automatic": True, "previous_state": "canary", "state": "promoted"}
    [(request_id,)] = rows(database, "SELECT request_id FROM audit_log WHERE action = 'rollout.promote'")
    assert request_id.version == 4


def test_a_disconnect_a_stale_heartbeat_or_a_fence_restarts_the_soak(harness: Harness, database: str, payments: str) -> None:
    status(database, "edge-a", active=2, result="ack")
    harness.at(0, payments)
    status(database, "edge-a", active=2, result="ack", connected=False)
    harness.at(100, payments)
    assert rollout(database)[:2] == ("canary", None)
    status(database, "edge-a", active=2, result="ack")
    harness.at(200, payments)
    assert rollout(database)[1] == T0 + dt.timedelta(seconds=200)
    status(database, "edge-a", active=2, result="ack", seen_seconds_ago=91)  # the 90 s rule
    harness.at(250, payments)
    assert rollout(database)[1] is None
    status(database, "edge-a", active=2, result="ack")
    harness.at(260, payments)
    execute(database, "UPDATE set_epochs SET epoch = 2 WHERE set_id = %s", (payments,))
    harness.at(270, payments)
    assert rollout(database)[1] is None, "the node runs the target at the old epoch"
    status(database, "edge-a", active=2, result="ack", epoch=2)
    harness.at(280, payments)
    harness.at(579, payments)
    assert rollout(database)[0] == "canary"
    harness.at(580, payments)
    assert rollout(database)[0] == "promoted"


def test_a_permanent_nack_halts_and_is_audited(harness: Harness, database: str, payments: str) -> None:
    errors = [{"code": "ROUTE_INVALID", "pointer": "/spec/routes/0", "message": "m"}, {"code": "TLS_FILE", "pointer": "/spec/listeners/0", "message": "m"}]
    status(database, "edge-a", active=1, result="nack", errors=errors)
    harness.at(0, payments)
    state, gate_since, version, halt_reason, _, halted_by = rollout(database)
    assert (state, gate_since, version, halted_by) == ("halted", None, 2, "system:distributor")
    assert halt_reason == [
        {"node_id": "edge-a", "code": "ROUTE_INVALID", "pointer": "/spec/routes/0"},
        {"node_id": "edge-a", "code": "TLS_FILE", "pointer": "/spec/listeners/0"},
    ]
    [(actor, _, action, _, details)] = audit(database)
    assert (actor, action) == ("system:distributor", "rollout.halt")
    assert {k: details[k] for k in ("automatic", "node_id", "error_codes", "previous_state", "state")} == {
        "automatic": True, "node_id": "edge-a", "error_codes": ["ROUTE_INVALID", "TLS_FILE"], "previous_state": "canary", "state": "halted",
    }
    harness.at(1000, payments)
    assert rollout(database)[0] == "halted", "a halted rollout waits for a person"


def test_temporary_nacks_change_nothing_and_restart_required_blocks(harness: Harness, database: str, payments: str) -> None:
    status(database, "edge-a", active=1, result="nack", errors=[{"code": "RELOAD_BUSY", "pointer": "", "message": "m"}])
    harness.at(0, payments)
    assert rollout(database)[:3] == ("canary", None, 1)
    status(database, "edge-a", active=1, result="nack",
           errors=[{"code": "RESTART_REQUIRED", "pointer": "/spec/listeners/0/address", "message": "m"}, {"code": "NOT_READY", "pointer": "", "message": "m"}])
    harness.at(10, payments)
    assert rollout(database)[:3] == ("blocked", None, 2)
    assert audit(database) == [], "blocked is logged, not audited"
    status(database, "edge-a", active=2, result="ack")  # the restarted node applied it
    harness.at(20, payments)
    assert rollout(database)[:3] == ("canary", T0 + dt.timedelta(seconds=20), 3)
    status(database, "edge-a", active=1, result="nack",
           errors=[{"code": "RESTART_REQUIRED", "pointer": "", "message": "m"}, {"code": "ROUTE_INVALID", "pointer": "/r", "message": "m"}])
    harness.at(30, payments)
    assert rollout(database)[0] == "halted", "RESTART_REQUIRED with a permanent code is permanent"


def test_an_incompatible_cohort_node_halts_with_capability_missing(harness: Harness, database: str) -> None:
    set_id = insert_set(database, "orders")
    register_node(database, "edge-a", set_id)
    publish_document(database, set_id, doc(1), max_stale_seconds=1800, cohort=("edge-a",))
    harness.load_plan(set_id)
    peer = PeerIdentity(node_id="edge-a", serial="ab", not_after=T0 + dt.timedelta(days=1))
    harness.sessions.add(Session("edge-a", UUID(set_id), peer, hello("edge-a").hello, "ipv4:127.0.0.1:1"))
    harness.at(0, set_id)
    [(state, halt_reason)] = rows(database, "SELECT state, halt_reason FROM rollouts")
    assert (state, halt_reason) == ("halted", [{"node_id": "edge-a", "code": "CAPABILITY_MISSING", "pointer": ""}])
    [(_, _, _, _, details)] = audit(database)
    assert (details["node_id"], details["error_codes"]) == ("edge-a", ["CAPABILITY_MISSING"])


def test_a_cohort_without_registered_members_holds_the_gate(harness: Harness, database: str, payments: str) -> None:
    execute(database, "DELETE FROM node_identities WHERE node_id = 'edge-a'")
    harness.at(0, payments)
    harness.at(300, payments)
    assert rollout(database)[0] == "promoted"


def test_a_locked_rollout_is_skipped(harness: Harness, database: str, payments: str, monkeypatch: pytest.MonkeyPatch) -> None:
    status(database, "edge-a", active=2, result="ack")
    with psycopg.connect(database) as holder:
        holder.execute("SELECT 1 FROM rollouts WHERE target_generation = 2 FOR UPDATE")
        monkeypatch.setattr(rollouts_store, "lock", _lock_with_short_timeout)
        harness.at(0, payments)
        holder.rollback()
    assert rollout(database)[:2] == ("canary", None)


async def _lock_with_short_timeout(conn: Any, set_id: UUID, rollout_id: UUID) -> Any:
    await conn.execute("SET LOCAL lock_timeout = '100ms'")
    cursor = await conn.execute("SELECT id FROM rollouts WHERE id = %s FOR UPDATE", (rollout_id,))
    return await cursor.fetchone()


# --- through a running distributor ---------------------------------------------------------------

Start = Callable[..., RunningDistributor]
Connect = Callable[..., FakeNode]


def wait_until(check: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


def test_an_ack_from_the_canary_promotes_and_reaches_the_others(
    start_distributor: Start, connect_node: Connect, database: str
) -> None:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), soak_seconds=0)
    running = start_distributor()
    canary, other = connect_node(running, "edge-a"), connect_node(running, "edge-b")
    target, baseline = canary.snapshot(), other.snapshot()
    assert (target.revision.generation, baseline.revision.generation) == (2, 1)
    other.send(apply_result("edge-b", baseline))
    canary.send(apply_result("edge-a", target))
    started = time.monotonic()
    assert other.snapshot().revision.generation == 2, "promoted after the ACK, then sent to the others"
    assert time.monotonic() - started < 3
    assert rows(database, "SELECT state, promoted_by FROM rollouts WHERE target_generation = 2") == [("promoted", "system:distributor")]


def test_a_permanent_nack_from_the_canary_holds_the_others_on_the_baseline(
    start_distributor: Start, connect_node: Connect, database: str
) -> None:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    register_node(database, "edge-b", set_id)
    publish_document(database, set_id, doc(1))
    publish_document(database, set_id, doc(2), cohort=("edge-a",), soak_seconds=0)
    running = start_distributor()
    canary, other = connect_node(running, "edge-a"), connect_node(running, "edge-b")
    target = canary.snapshot()
    other.send(apply_result("edge-b", other.snapshot()))
    canary.send(apply_result("edge-a", target, ack=False, errors=(pb.ApplyError(code="ROUTE_INVALID", pointer="/spec/routes/0", message="m"),)))
    wait_until(lambda: rows(database, "SELECT state FROM rollouts WHERE target_generation = 2") == [("halted",)])
    other.no_snapshot(1.0)
    assert rows(database, "SELECT details->>'node_id', details->'error_codes' FROM audit_log WHERE action = 'rollout.halt'") == [
        ("edge-a", ["ROUTE_INVALID"])
    ]


def test_a_distributor_restart_restarts_every_soak(start_distributor: Start, database: str) -> None:
    set_id = insert_set(database, "payments")
    register_node(database, "edge-a", set_id)
    publish_document(database, set_id, doc(1), cohort=("edge-a",))
    status(database, "edge-a", active=None)
    execute(database, "UPDATE node_status SET active_epoch = 1, active_generation = 1, active_sha256 = %s", (sha(1),))
    execute(database, "UPDATE rollouts SET gate_since = now() - interval '200 seconds'")
    start_distributor()
    assert rows(database, "SELECT state, gate_since FROM rollouts") == [("canary", None)]
```

Patch for `python/control-plane/tests/test_rollouts.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/tests/test_rollouts.py b/python/control-plane/tests/test_rollouts.py
index e6417e5..d37660a 100644
--- a/python/control-plane/tests/test_rollouts.py
+++ b/python/control-plane/tests/test_rollouts.py
@@ -178,7 +178,9 @@ def test_a_forced_promotion_by_an_admin(client: TestClient, roles: dict[str, dic
         ("root", "admin", "conflict", {"rollout_id": rollout_id, "problem_code": "rollout_not_open"}),
     ]
     [line] = [json.loads(x) for x in capsys.readouterr().err.splitlines() if '"rollout_state"' in x]
-    assert {k: line[k] for k in ("set_id", "rollout_id", "from", "to")} == {"set_id": payments, "rollout_id": rollout_id, "from": "canary", "to": "promoted"}
+    assert {k: line[k] for k in ("set_id", "rollout_id", "from", "to", "reason")} == {
+        "set_id": payments, "rollout_id": rollout_id, "from": "canary", "to": "promoted", "reason": "forced",
+    }
 
 
 @pytest.mark.parametrize("state", ["blocked", "halted"])
```

- [ ] **Step 2: Run them and watch them fail**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_rollout_monitor.py tests/test_rollouts.py)
```

Expected:

```text
E   ModuleNotFoundError: No module named 'gateway_control.distributor.rollout_monitor'
ERROR tests/test_rollout_monitor.py
1 error
```

- [ ] **Step 3: Implement**

Create `python/control-plane/src/gateway_control/distributor/rollout_monitor.py`:

```python
"""The rollout monitor (C3 spec §4.3, §4.4, §9): gate evaluation, automatic halt, block and promotion.

Each evaluation runs in one transaction per rollout: lock the rollout row (only that row, so it never
deadlocks with publish, rollback, promote or halt), read the cohort's status, call `plan.evaluate`,
write the new state or gate, the audit row (actor `system:distributor`) and NOTIFY. It runs for a
set when `poke(set_id)` is called (after a cohort node's ApplyResult, stream accept and close, and
after each outbox pass that changed the set's plan) and for every rollout in `canary` or `blocked`
every `TICK_SECONDS`. Pokes coalesce: one worker evaluates the pending sets in turn.

Incompatibility comes from the node's current Hello against the target's required capabilities in
the consumer's cached plan, not from `node_status.compatibility`, which a node outside the target
never gets written. The time comes from an injected clock, so tests drive the soak without waiting.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg

from gateway_control import plan
from gateway_control.audit import AuditEntry, write
from gateway_control.distributor.plan_cache import SetPlan
from gateway_control.distributor.sessions import SessionRegistry, missing_for
from gateway_control.logs import log
from gateway_control.store import epochs as epochs_store
from gateway_control.store import node_status as status_store
from gateway_control.store import outbox as outbox_store
from gateway_control.store import revisions as revisions_store
from gateway_control.store import rollouts as rollouts_store
from gateway_control.store.pool import Connection, Database

ACTOR = "system:distributor"
TICK_SECONDS = 5.0
MAX_ERROR_CODES = 20


def utc_now() -> datetime:
    return datetime.now(UTC)


class RolloutMonitor:
    """`plans` is the consumer's cache (read for the target's required capabilities); `wake` makes
    the consumer pass at once after a transition."""

    def __init__(
        self,
        db: Database,
        sessions: SessionRegistry,
        plans: Mapping[UUID, SetPlan],
        wake: Callable[[], None],
        *,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self.db = db
        self.sessions = sessions
        self.plans = plans
        self.wake = wake
        self.clock = clock
        self._pending: set[UUID] = set()
        self._event = asyncio.Event()

    def poke(self, set_id: UUID) -> None:
        self._pending.add(set_id)
        self._event.set()

    async def run(self, stop: asyncio.Event) -> None:
        """Evaluates poked sets as they come and every open rollout every `TICK_SECONDS` (read at use
        time), until `stop` is set."""
        loop = asyncio.get_running_loop()
        next_tick = loop.time() + TICK_SECONDS
        while not stop.is_set():
            waits = [asyncio.ensure_future(self._event.wait()), asyncio.ensure_future(stop.wait())]
            try:
                await asyncio.wait(waits, timeout=max(0.0, next_tick - loop.time()), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
            if stop.is_set():
                return
            if loop.time() >= next_tick:
                next_tick = loop.time() + TICK_SECONDS
                with contextlib.suppress(Exception):  # a database outage: the next tick tries again
                    async with self.db.connection() as conn, conn.transaction():
                        for set_id, _ in await rollouts_store.open_ids(conn, tuple(plan.EVALUATED_STATES)):
                            self._pending.add(set_id)
            self._event.clear()
            pending, self._pending = self._pending, set()
            for set_id in sorted(pending):
                try:
                    await self.evaluate_set(set_id)
                except Exception as error:  # noqa: BLE001 - one set must not stop the others; the tick retries
                    log("rollout_evaluation_failed", level="error", set_id=set_id, reason=type(error).__name__)

    async def evaluate_set(self, set_id: UUID) -> None:
        async with self.db.connection() as conn, conn.transaction():
            ids = [rid for sid, rid in await rollouts_store.open_ids(conn, tuple(plan.EVALUATED_STATES)) if sid == set_id]
        for rollout_id in ids:
            await self.evaluate(set_id, rollout_id)

    async def evaluate(self, set_id: UUID, rollout_id: UUID) -> None:
        """One rollout, in one transaction. A rollout row held by another transaction (a promote, a
        halt, a publish superseding it) is skipped: that change pokes or the next tick re-evaluates."""
        changed: tuple[str, str, str] | None = None
        gate: bool | None = None
        async with self.db.connection() as conn, conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            try:
                rollout = await rollouts_store.lock(conn, set_id, rollout_id)
            except psycopg.errors.LockNotAvailable:
                return
            if rollout is None or rollout.state not in plan.EVALUATED_STATES:
                return
            epoch = await epochs_store.get(conn, set_id)
            target = await revisions_store.meta(conn, set_id, rollout.target_generation)
            assert target is not None
            key = (epoch, target.generation, target.content_sha256)
            members = await self._members(conn, set_id, rollout.cohort, key)
            result = plan.evaluate(rollout.state, rollout.gate_since, rollout.soak_seconds, key, members, self.clock())
            if result.state != rollout.state:
                changed = (rollout.state, result.state, await self._transition(conn, rollout, result))
            elif result.gate_since != rollout.gate_since:
                await rollouts_store.set_gate(conn, rollout.id, result.gate_since)
                gate = result.gate_since is not None
        if changed is not None:
            previous, state, reason = changed
            log("rollout_state", set_id=set_id, rollout_id=rollout_id, reason=reason, **{"from": previous, "to": state})
            self.wake()
        elif gate is not None:
            log("rollout_gate", set_id=set_id, rollout_id=rollout_id, open=gate)

    async def _members(self, conn: Connection, set_id: UUID, cohort: list[str], key: plan.Key) -> list[plan.Member]:
        """The frozen cohort's nodes still registered in the set (§4.4), as `plan.Member`s."""
        cached = self.plans.get(set_id)
        target = cached.target if cached is not None and cached.target.key == key else None
        members = []
        for row in await status_store.cohort(conn, set_id, cohort):
            if not row.registered:
                continue
            session = self.sessions.by_node.get(row.node_id)
            missing: tuple[str, ...] = ()
            if target is not None and session is not None and session.set_id == set_id:
                missing = tuple(missing_for(target, session.hello))
            active: plan.Key | None = None
            if row.active_epoch is not None and row.active_generation is not None and row.active_sha256 is not None:
                active = (row.active_epoch, row.active_generation, row.active_sha256)
            for_target = (row.last_result_epoch, row.last_result_generation) == key[:2]
            members.append(plan.Member(
                node_id=row.node_id,
                connected=row.connected,
                active=active,
                missing=missing,
                result=row.last_result if for_target else None,
                errors=tuple((e.get("code", ""), e.get("pointer", "")) for e in row.last_errors) if for_target else (),
            ))
        return members

    async def _transition(self, conn: Connection, rollout: rollouts_store.Rollout, result: plan.Evaluation) -> str:
        """Writes the new state (and its audit row for a halt or a promotion) and NOTIFYs; returns the
        log reason."""
        details: dict[str, Any] = {
            "rollout_id": str(rollout.id), "generation": rollout.target_generation, "automatic": True,
            "previous_state": rollout.state, "state": result.state,
        }
        if result.state == "halted":
            await rollouts_store.halt(conn, rollout.id, ACTOR, list(result.halt_reason))
            details.update(node_id=result.offender, error_codes=list(result.error_codes[:MAX_ERROR_CODES]))
            await write(conn, AuditEntry(ACTOR, None, "rollout.halt", rollout.set_id, str(uuid.uuid4()), details), "ok")
            reason = "capability_missing" if plan.CAPABILITY_MISSING in result.error_codes else "nack"
        elif result.state == "promoted":
            await rollouts_store.promote(conn, rollout.id, ACTOR)
            await write(conn, AuditEntry(ACTOR, None, "rollout.promote", rollout.set_id, str(uuid.uuid4()), details), "ok")
            reason = "soak_elapsed"
        else:
            # `canary` <-> `blocked`: logged, not audited (§7.4).
            await rollouts_store.set_state(conn, rollout.id, result.state)
            if result.gate_since is not None:
                await rollouts_store.set_gate(conn, rollout.id, result.gate_since)
            reason = "restart_required" if result.state == "blocked" else "restart_done"
        await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(rollout.set_id)))
        return reason
```

Patch for `python/control-plane/src/gateway_control/distributor/server.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/distributor/server.py b/python/control-plane/src/gateway_control/distributor/server.py
index 3105e9a..fd124ce 100644
--- a/python/control-plane/src/gateway_control/distributor/server.py
+++ b/python/control-plane/src/gateway_control/distributor/server.py
@@ -14,19 +14,22 @@ from __future__ import annotations
 import asyncio
 import contextlib
 import signal
-from collections.abc import AsyncIterator
+from collections.abc import AsyncIterator, Callable
+from datetime import datetime
 from typing import Any
 from uuid import UUID
 
 import grpc
 
+from gateway_control import plan
 from gateway_control.distributor import sessions
 from gateway_control.distributor import status as status_writes
 from gateway_control.distributor.health import start as start_health
 from gateway_control.distributor.identity import IdentityInvalid, PeerIdentity, peer_identity
 from gateway_control.distributor.outbox_consumer import OutboxConsumer
+from gateway_control.distributor.plan_cache import SetPlan, SetSnapshot
+from gateway_control.distributor.rollout_monitor import RolloutMonitor, utc_now
 from gateway_control.distributor.sessions import Close, Session, SessionRegistry, missing_for
-from gateway_control.distributor.plan_cache import SetSnapshot
 from gateway_control.distributor.status import StatusWriter
 from gateway_control.logs import log
 from gateway_control.problems import Problem
@@ -35,6 +38,7 @@ from gateway_control.proto.gateway.control.v1 import control_pb2_grpc as rpc
 from gateway_control.settings import Settings
 from gateway_control.store import node_identities as identities_store
 from gateway_control.store import node_status as status_store
+from gateway_control.store import rollouts as rollouts_store
 from gateway_control.store.pool import Database
 
 POOL_MIN = 2
@@ -106,9 +110,10 @@ def grpc_address(host: str, port: int) -> str:
 
 
 class Distributor:
-    """`listen=False` is the consumer's test hook: no LISTEN connection, only the 5 s poll."""
+    """`listen=False` is the consumer's test hook: no LISTEN connection, only the 5 s poll. `clock`
+    is the rollout monitor's (tests drive the soak with it)."""
 
-    def __init__(self, settings: Settings, *, listen: bool = True) -> None:
+    def __init__(self, settings: Settings, *, listen: bool = True, clock: Callable[[], datetime] = utc_now) -> None:
         assert settings.distributor is not None
         self.settings = settings
         self.config = settings.distributor
@@ -116,8 +121,9 @@ class Distributor:
         self.sessions = SessionRegistry()
         self.status = StatusWriter(self.db)
         self.consumer = OutboxConsumer(
-            self.db, settings.dsn, self.sessions.offer, retract=self.sessions.retract, on_registry=self._registry_changed, listen=listen
+            self.db, settings.dsn, self.sessions.offer, retract=self._retract, on_registry=self._registry_changed, listen=listen
         )
+        self.monitor = RolloutMonitor(self.db, self.sessions, self.consumer.cache, self.consumer.wake, clock=clock)
         self.port: int | None = None
         self.health_port: int | None = None
         self.stopping = False
@@ -136,9 +142,12 @@ class Distributor:
         try:
             async with self.db.connection() as conn, conn.transaction():
                 await status_store.disconnect_all(conn)
+                # Every node is disconnected now, so every soak restarts (C3 §4.4).
+                await rollouts_store.reset_gates(conn)
             await self.consumer.run_pass()
             self._tasks = [
                 asyncio.create_task(self.consumer.run(self._stop)),
+                asyncio.create_task(self.monitor.run(self._stop)),
                 asyncio.create_task(self._maintenance()),
             ]
             if self.consumer.listen:
@@ -199,6 +208,18 @@ class Distributor:
             await self._health.wait_closed()
         await self.db.close()
 
+    def _retract(self, set_id: UUID, current: SetPlan | None) -> None:
+        """An outbox pass replaced or dropped the set's plan: cancel stale retries, then evaluate the
+        set's rollout (a new rollout, a fence, a restore)."""
+        self.sessions.retract(set_id, current)
+        self.monitor.poke(set_id)
+
+    def poke_if_cohort(self, session: Session) -> None:
+        """A cohort node's accept, close or ApplyResult while its set's rollout is evaluated."""
+        cached = self.consumer.cache.get(session.set_id)
+        if cached is not None and cached.state in plan.EVALUATED_STATES and session.node_id in cached.cohort:
+            self.monitor.poke(session.set_id)
+
     async def registered_set(self, node_id: str) -> UUID | None:
         async with self.db.connection() as conn, conn.transaction():
             return (await identities_store.sets_of(conn, [node_id])).get(node_id)
@@ -316,6 +337,7 @@ async def _connect(d: Distributor, request_iterator: AsyncIterator[pb.NodeMessag
         if not registered:
             return await _refuse(context, grpc.StatusCode.PERMISSION_DENIED, "node_not_registered", peer)
         opened = True
+        d.poke_if_cohort(session)
         log("stream_opened", node_id=peer.node_id, set_id=set_id, serial=peer.serial, peer=context.peer())
         await context.send_initial_metadata(())
         await _run(d, session, messages, context)
@@ -349,6 +371,7 @@ async def _connect(d: Distributor, request_iterator: AsyncIterator[pb.NodeMessag
         except Exception as error:  # noqa: BLE001 - startup marks every node disconnected again
             log("status_write_failed", level="error", node_id=session.node_id, reason=type(error).__name__)
         if opened:
+            d.poke_if_cohort(session)
             log("stream_closed", node_id=peer.node_id, code=code)
         if handler is not None:
             d._streams.discard(handler)
@@ -420,6 +443,7 @@ async def _result(d: Distributor, session: Session, result: pb.ApplyResult, cont
         log("apply_result_unexpected", level="warn", node_id=session.node_id, snapshot_id=result.attempted_snapshot_id[:128])
         return (False, None)
     await d.status.result(session, in_flight, result)
+    d.poke_if_cohort(session)
     ack = result.status == pb.APPLY_STATUS_ACK
     log(
         "apply_result",
```

Patch for `python/control-plane/src/gateway_control/rollouts.py` (apply with `git apply`):

```diff
diff --git a/python/control-plane/src/gateway_control/rollouts.py b/python/control-plane/src/gateway_control/rollouts.py
index bda355e..219d187 100644
--- a/python/control-plane/src/gateway_control/rollouts.py
+++ b/python/control-plane/src/gateway_control/rollouts.py
@@ -177,13 +177,14 @@ async def _transition(request: Request, access: SetAccess, rollout_id: str, acti
                 rollout = await rollouts_store.promote(conn, rollout.id, access.caller.subject)
                 entry.details["forced"] = True
             else:
-                reason = {"node_id": None, "code": plan.MANUAL_HALT, "pointer": ""}
-                rollout = await rollouts_store.halt(conn, rollout.id, access.caller.subject, [reason])
+                manual = {"node_id": None, "code": plan.MANUAL_HALT, "pointer": ""}
+                rollout = await rollouts_store.halt(conn, rollout.id, access.caller.subject, [manual])
             entry.details.update(generation=rollout.target_generation, previous_state=previous, state=rollout.state)
             await write(conn, entry, "ok")
             await conn.execute("SELECT pg_notify(%s, %s)", (outbox_store.CHANNEL, str(set_id)))
             body = await detail_json(conn, rollout)
-    log("rollout_state", set_id=set_id, rollout_id=rollout.id, **{"from": previous, "to": rollout.state})
+    reason = "forced" if action == "rollout.promote" else "manual"
+    log("rollout_state", set_id=set_id, rollout_id=rollout.id, reason=reason, **{"from": previous, "to": rollout.state})
     return JSONResponse(body, headers={"ETag": f'"{rollout.version}"'})
 
 
```

- [ ] **Step 4: Run the tests and the whole suite**

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error tests/test_rollout_monitor.py tests/test_rollouts.py)
```

Expected:

```text
18 passed
```

```bash
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
```

Expected:

```text
818 passed
```

The distributor changed: C2's end-to-end files must still pass (they run the editable install, so do not edit `src/` while they run):

```bash
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
```

Expected:

```text
25 passed
```

- [ ] **Step 5: Commit**

```bash
git add python/control-plane/src/gateway_control/distributor/rollout_monitor.py \
  python/control-plane/src/gateway_control/distributor/server.py \
  python/control-plane/src/gateway_control/rollouts.py \
  python/control-plane/tests/test_rollout_monitor.py \
  python/control-plane/tests/test_rollouts.py
git commit -m "feat(control-plane): rollout monitor promotes after the soak, halts on a permanent NACK or a missing capability, and blocks on RESTART_REQUIRED"
```

---

### Task 11: End-to-end rollout and rollback (`test_rollout.py`) and CI

Spec §16.1 (all but the readiness-endpoint assertions, which C3b adds), §16.4 and the no-secrets proof of §16.5, against a real `gatewayd --managed`, the real Admin API and distributor and PostgreSQL 17. One document has one listener port, so each test runs one real node and stands fake nodes (`python/control-plane/tests/fake_node.py`) in for the others. This task adds coverage for Tasks 1–10 and needs no new production code, so its first run passes. `control-plane.yml` runs the file; `rust.yml` and `package.yml` ignore it.

**Files:**
- Create: `tests/integration/test_rollout.py`
- Modify: `.github/workflows/control-plane.yml`, `.github/workflows/package.yml`, `.github/workflows/rust.yml`

**Interfaces:**
- Consumes: Tasks 1–10 through the Admin API and the distributor; C2's harness (`tests/integration/control_plane.py`: `ControlPlane`, `ManagedNode`, `document`, `wait_for`, `private_dir`, `keep_logs_on_failure`; `pgcluster.postgres_17`; `fake_node`).
- Produces:
  - `tests/integration/test_rollout.py` with fixtures `pg` (module), `cp`, `start_node`, `fake_nodes` exactly as in `test_distribution.py` (C3b Task 15 appends a test that uses `cp`, `ca` and `echo`), and helpers `register(cp, node_id, set_id, *, canary=False)`, `set_policy(cp, set_id, soak, limit=None)`, `token(cp, subject, set_id, role)`, `publish(...)`, `published(...)`, `rollout(...)`, `state(...)`.
  - CI: `control-plane.yml` runs `test_rollout.py` after C2's two files; `rust.yml` and `package.yml` add `--ignore=tests/integration/test_rollout.py`.

- [ ] **Step 1: Write the end-to-end tests**

Create `tests/integration/test_rollout.py`:

```python
"""C3a end to end (C3 spec §16.1 without the readiness-endpoint assertions, §16.4 and the no-secrets
proof): the real Admin API and distributor against PostgreSQL 17, one real `gatewayd --managed` and
fake nodes. One document has one listener port, so a test runs at most one real node on this host;
fake nodes stand in for the others and answer as the test tells them.

Runs in the control-plane venv (control-plane.yml); rust.yml and package.yml ignore it."""

from __future__ import annotations

import json
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from conftest import backend
from control_plane import ControlPlane, ManagedNode, document, keep_logs_on_failure, private_dir, wait_for
from fake_node import FakeNode, apply_result, hello, pb
from pgcluster import PgServer, postgres_17
from pki import TestCa
from upstreams import free_port

__all__ = ["keep_logs_on_failure"]  # autouse: logs of a failed test are kept (control_plane.py)


@pytest.fixture(scope="module")
def pg() -> Iterator[PgServer]:
    with postgres_17() as server:
        yield server


@pytest.fixture
def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
    control_plane = ControlPlane(pg, tmp_path, ca)
    yield control_plane
    control_plane.stop()


@pytest.fixture
def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
    started: list[ManagedNode] = []

    def start(node_id: str = "edge-1") -> ManagedNode:
        node = ManagedNode(ca, node_id, cp.port)
        started.append(node)
        return node

    yield start
    for node in started:
        node.stop()


@pytest.fixture
def fake_nodes(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
    opened: list[FakeNode] = []

    def connect(node_id: str, **hello_fields: Any) -> FakeNode:
        cert = ca.issue_client(f"{node_id}-{time.monotonic_ns()}", [f"zaaf://node/{node_id}"])
        node = FakeNode(cp.port, ca.ca_file, cert.cert_file, cert.key_file, hello(node_id, **hello_fields))
        opened.append(node)
        return node

    yield connect
    for node in opened:
        node.close()


# --- helpers -------------------------------------------------------------------------------------


def register(cp: ControlPlane, node_id: str, set_id: str, *, canary: bool = False) -> None:
    response = cp.call("POST", "/node-identities", json={"node_id": node_id, "set_id": set_id, "canary": canary})
    assert response.status_code == 201, response.text


def set_policy(cp: ControlPlane, set_id: str, soak: int, limit: int | None = None) -> None:
    current = cp.call("GET", f"/deployment-sets/{set_id}/policy")
    response = cp.call("PUT", f"/deployment-sets/{set_id}/policy", json={"canary_soak_seconds": soak, "max_stale_seconds": limit},
                       headers={"If-Match": current.headers["ETag"]})
    assert response.status_code == 200, response.text


def token(cp: ControlPlane, subject: str, set_id: str, role: str) -> dict[str, str]:
    """Headers for `subject`, granted `role` on the set through the role-assignment API."""
    granted = cp.call("PUT", "/role-assignments", json={"subject": subject, "set_id": set_id, "role": role})
    assert granted.status_code == 200, granted.text
    assert cp.issuer is not None
    return {"Authorization": f"Bearer {cp.issuer.token(cp.key, subject, groups=[])}"}


def publish(cp: ControlPlane, set_id: str, config: dict[str, Any], *, mode: str | None = None,
            headers: dict[str, str] | None = None) -> httpx.Response:
    """Draft and validate as the admin; publish with `headers` (default: the admin), `rollout.mode`
    when `mode` is given."""
    draft = cp.call("GET", f"/deployment-sets/{set_id}/draft").json()
    put = cp.call("PUT", f"/deployment-sets/{set_id}/draft", json={"document": config}, headers={"If-Match": f'"{draft["version"]}"'})
    assert put.status_code == 200, put.text
    checked = cp.call("POST", f"/deployment-sets/{set_id}/draft/validate")
    assert checked.status_code == 200 and checked.json()["valid"], checked.text
    generation = cp.call("GET", f"/deployment-sets/{set_id}").json()["generation"]
    body: dict[str, Any] = {"draft_version": put.json()["version"]}
    if mode is not None:
        body["rollout"] = {"mode": mode}
    return cp.call("POST", f"/deployment-sets/{set_id}/publish", json=body, headers={"If-Match": f'"{generation}"', **(headers or {})})


def published(cp: ControlPlane, set_id: str, config: dict[str, Any], **options: Any) -> dict[str, Any]:
    response = publish(cp, set_id, config, **options)
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def rollout(cp: ControlPlane, set_id: str, rollout_id: str) -> dict[str, Any]:
    response = cp.call("GET", f"/deployment-sets/{set_id}/rollouts/{rollout_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def state(cp: ControlPlane, set_id: str, rollout_id: str) -> str:
    return str(rollout(cp, set_id, rollout_id)["state"])


def upstream(port: int) -> str:
    response = httpx.get(f"http://127.0.0.1:{port}/api/x", headers={"host": "api.localhost"}, timeout=5)
    assert response.status_code == 200, response.text
    return response.headers["x-upstream"]


def refuses(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except ConnectionRefusedError:
        return True
    return False


def converged(cp: ControlPlane, set_id: str, node_id: str, generation: int) -> bool:
    item = cp.node(set_id, node_id)
    return bool(item["converged"]) and item["active"]["generation"] == generation


def ack(node: FakeNode, node_id: str) -> pb.Snapshot:
    """The next snapshot, ACKed."""
    snapshot = node.snapshot(timeout=10)
    node.send(apply_result(node_id, snapshot))
    return snapshot


def nack(node: FakeNode, node_id: str, code: str, pointer: str = "") -> pb.Snapshot:
    snapshot = node.snapshot(timeout=10)
    node.send(apply_result(node_id, snapshot, ack=False, errors=(pb.ApplyError(code=code, pointer=pointer, message="m"),)))
    return snapshot


def audit(cp: ControlPlane, action: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        return conn.execute("SELECT actor, role, result, details FROM audit_log WHERE action = %s ORDER BY id", (action,)).fetchall()


def last_sent(cp: ControlPlane, node_id: str) -> int | None:
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        row = conn.execute("SELECT last_sent_generation FROM node_status WHERE node_id = %s", (node_id,)).fetchone()
    return row[0] if row else None


def fake_socket() -> str:
    return str(private_dir("zgr-") / "admin.sock")


# --- §16.1 ---------------------------------------------------------------------------------------


def test_a_canary_promotes_after_the_soak_and_the_defaults_follow(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 3)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    port = free_port()
    a, b = echo("echo-a"), echo("echo-b")

    # A first publish with a canary: the default gets nothing until promotion.
    first = published(cp, set_id, document(port, node.socket, [backend("echo-a", a.address)]))["rollout"]
    assert (first["mode"], first["state"], first["cohort_size"], first["soak_seconds"]) == ("canary", "canary", 1, 3)
    snapshot = canary.snapshot(timeout=5)
    assert snapshot.revision.generation == 1
    time.sleep(1.0)
    assert refuses(port), "no listener before the first snapshot"
    assert node.request("GET", "/health/ready") == (503, {"ready": False, "reasons": ["no_snapshot"]})
    view = cp.nodes(set_id)
    items = {i["node_id"]: i for i in view["items"]}
    assert view["rollout"]["state"] == "canary" and view["summary"]["cohort"] == 1
    assert (items["edge-c"]["canary"], items["edge-c"]["cohort"], items["edge-c"]["desired"]["generation"]) == (True, True, 1)
    assert (items["edge-1"]["canary"], items["edge-1"]["cohort"], items["edge-1"]["desired"], items["edge-1"]["converged"]) == (False, False, None, False)
    canary.send(apply_result("edge-c", snapshot))
    acked = time.monotonic()
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 3 + 5 + 2 + 5, "the promotion to reach the default")
    assert time.monotonic() - acked >= 3, "not before the soak"
    assert upstream(port) == "echo-a"
    assert node.request("GET", "/health/ready")[0] == 200

    # A second publish: the default keeps serving the baseline during the soak.
    second = published(cp, set_id, document(port, node.socket, [backend("echo-b", b.address)]))["rollout"]
    snapshot = canary.snapshot(timeout=5)
    canary.send(apply_result("edge-c", snapshot))
    acked = time.monotonic()
    wait_for(lambda: rollout(cp, set_id, second["id"])["gate_since"] is not None, 5, "the gate")
    detail = rollout(cp, set_id, second["id"])
    assert [(m["node_id"], m["on_target"], m["last_result"]["status"]) for m in detail["cohort"]] == [("edge-c", True, "ack")]
    assert detail["counts"] == {"on_target": 1, "on_baseline": 1, "other": 0, "none": 0}
    assert detail["baseline"]["generation"] == 1 and detail["promote_after"] is not None
    assert cp.nodes(set_id)["summary"]["generations"] == [
        {"epoch": 1, "generation": 2, "nodes": 1}, {"epoch": 1, "generation": 1, "nodes": 1},
    ]
    assert upstream(port) == "echo-a"
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 3 + 5 + 2 + 5, "the promotion")
    assert 3 <= time.monotonic() - acked <= 3 + 5 + 2 + 1
    assert upstream(port) == "echo-b"
    view = cp.nodes(set_id)
    assert (view["rollout"]["state"], view["summary"]["converged"], view["summary"]["cohort"]) == ("promoted", 2, 0)
    promotions = audit(cp, "rollout.promote")
    assert [(actor, role, result, d["automatic"], d["generation"]) for actor, role, result, d in promotions] == [
        ("system:distributor", None, "ok", True, 1), ("system:distributor", None, "ok", True, 2),
    ]


def test_a_canary_disconnect_during_the_soak_restarts_it(cp: ControlPlane, fake_nodes: Callable[..., FakeNode]) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-c", set_id, canary=True)
    register(cp, "edge-d", set_id)
    set_policy(cp, set_id, 10)
    canary, default = fake_nodes("edge-c"), fake_nodes("edge-d")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    rollout_id = published(cp, set_id, document(free_port(), fake_socket(), [backend("echo-a", "127.0.0.1:9")]))["rollout"]["id"]
    ack(canary, "edge-c")
    time.sleep(4)
    canary.close()
    wait_for(lambda: rollout(cp, set_id, rollout_id)["gate_since"] is None, 10, "the gate to close")
    again = fake_nodes("edge-c")
    ack(again, "edge-c")
    reacked = time.monotonic()
    assert default.snapshot(timeout=30).revision.generation == 1
    assert time.monotonic() - reacked >= 10, "a full soak after the new ACK"
    assert state(cp, set_id, rollout_id) == "promoted"


def test_a_permanent_canary_nack_halts_and_a_forced_promotion_releases_it(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 0)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    port = free_port()
    a, b = echo("echo-a"), echo("echo-b")
    published(cp, set_id, document(port, node.socket, [backend("echo-a", a.address)]))
    ack(canary, "edge-c")
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "generation 1 everywhere")

    set_policy(cp, set_id, 3)
    rollout_id = published(cp, set_id, document(port, node.socket, [backend("echo-b", b.address)]))["rollout"]["id"]
    nack(canary, "edge-c", "ROUTE_INVALID", "/spec/routes/0")
    wait_for(lambda: state(cp, set_id, rollout_id) == "halted", 10, "the halt")
    time.sleep(4)  # past the soak: nothing is promoted
    assert last_sent(cp, "edge-1") == 1
    assert upstream(port) == "echo-a"
    detail = rollout(cp, set_id, rollout_id)
    assert (detail["halted_by"], detail["halt_reason"]) == ("system:distributor", [{"node_id": "edge-c", "code": "ROUTE_INVALID", "pointer": "/spec/routes/0"}])
    [(actor, role, result, details)] = audit(cp, "rollout.halt")
    assert (actor, role, result, details["automatic"], details["node_id"], details["error_codes"]) == (
        "system:distributor", None, "ok", True, "edge-c", ["ROUTE_INVALID"],
    )

    url = f"/deployment-sets/{set_id}/rollouts/{rollout_id}/promote"
    publisher = token(cp, "pub", set_id, "publisher")
    denied = cp.call("POST", url, headers={**publisher, "If-Match": '"2"'})
    assert (denied.status_code, denied.json()["required_role"]) == (403, "admin")
    stale = cp.call("POST", url, headers={"If-Match": '"1"'})
    assert (stale.status_code, stale.json()["code"]) == (412, "version_conflict")
    forced = cp.call("POST", url, headers={"If-Match": '"2"'})
    assert (forced.status_code, forced.json()["state"]) == (200, "promoted")
    wait_for(lambda: converged(cp, set_id, "edge-1", 2), 15, "the forced promotion")
    assert upstream(port) == "echo-b"
    assert [(r[0], r[2], r[3].get("forced")) for r in audit(cp, "rollout.promote")] == [
        ("system:distributor", "ok", None), ("pub", "denied", None), ("root", "conflict", None), ("root", "ok", True),
    ]


def test_temporary_nacks_retry_and_restart_required_blocks_until_the_canary_restarts(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 1)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    a = echo("echo-a")
    first_port, second_port = free_port(), free_port()

    first = published(cp, set_id, document(first_port, node.socket, [backend("echo-a", a.address)]))["rollout"]["id"]
    nack(canary, "edge-c", "RELOAD_BUSY")
    started = time.monotonic()
    nack(canary, "edge-c", "RELOAD_BUSY")
    assert 0.9 <= time.monotonic() - started <= 2.0
    started = time.monotonic()
    ack(canary, "edge-c")
    assert 1.9 <= time.monotonic() - started <= 3.0
    assert state(cp, set_id, first) in ("canary", "promoted"), "temporary NACKs change no state"
    wait_for(lambda: converged(cp, set_id, "edge-1", 1), 15, "the promotion")

    # A listener change: the canary needs a restart.
    second = published(cp, set_id, document(second_port, node.socket, [backend("echo-a", a.address)]))["rollout"]["id"]
    nack(canary, "edge-c", "RESTART_REQUIRED", "/spec/listeners/0/address")
    wait_for(lambda: state(cp, set_id, second) == "blocked", 10, "blocked")
    assert audit(cp, "rollout.halt") == []
    time.sleep(2)
    assert state(cp, set_id, second) == "blocked" and last_sent(cp, "edge-1") == 1
    canary.close()
    restarted = fake_nodes("edge-c")  # the restarted canary applies it
    ack(restarted, "edge-c")
    wait_for(lambda: state(cp, set_id, second) == "promoted", 15, "canary, then promoted")
    # The default now gets the listener change and NACKs it as in C2.
    wait_for(lambda: (cp.node(set_id, "edge-1")["last_result"] or {}).get("generation") == 2, 15, "the default's NACK")
    errors = cp.node(set_id, "edge-1")["last_result"]["errors"]
    assert [(e["code"], e["pointer"]) for e in errors] == [("RESTART_REQUIRED", "/spec/listeners/0/address")]
    assert upstream(first_port) == "echo-a"


def test_manual_halt_immediate_supersede_and_late_registration(cp: ControlPlane, fake_nodes: Callable[..., FakeNode]) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-c", set_id, canary=True)
    register(cp, "edge-d", set_id)
    set_policy(cp, set_id, 0)
    canary, default = fake_nodes("edge-c"), fake_nodes("edge-d")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    socket_path = fake_socket()

    def config(n: int) -> dict[str, Any]:
        return document(free_port(), socket_path, [backend(f"echo-{n}", "127.0.0.1:9")])

    published(cp, set_id, config(1))
    ack(canary, "edge-c")
    assert ack(default, "edge-d").revision.generation == 1

    # A manual halt during the soak: no promotion.
    set_policy(cp, set_id, 3)
    publisher = token(cp, "pub", set_id, "publisher")
    second = published(cp, set_id, config(2))["rollout"]["id"]
    ack(canary, "edge-c")
    halted = cp.call("POST", f"/deployment-sets/{set_id}/rollouts/{second}/halt", headers={**publisher, "If-Match": '"1"'})
    assert (halted.status_code, halted.json()["state"], halted.json()["halt_reason"][0]["code"]) == (200, "halted", "MANUAL_HALT")
    default.no_snapshot(5.0)
    assert state(cp, set_id, second) == "halted"

    # `immediate`: an admin's call; every node gets it at once.
    refused = publish(cp, set_id, config(3), mode="immediate", headers=publisher)
    assert (refused.status_code, refused.json()["required_role"]) == (403, "admin")
    third = published(cp, set_id, config(3), mode="immediate")["rollout"]
    assert (third["mode"], third["state"]) == ("immediate", "promoted")
    assert (ack(canary, "edge-c").revision.generation, ack(default, "edge-d").revision.generation) == (3, 3)
    assert state(cp, set_id, second) == "superseded"

    # Supersede: the cohort is inherited, so an unflagged former canary still gets the new target.
    set_policy(cp, set_id, 300)
    fourth = published(cp, set_id, config(4))["rollout"]["id"]
    assert ack(canary, "edge-c").revision.generation == 4
    unflagged = cp.call("PUT", "/node-identities/edge-c", json={"set_id": set_id, "description": None, "canary": False})
    assert (unflagged.status_code, unflagged.json()["canary"]) == (200, False)
    fifth = published(cp, set_id, config(5))["rollout"]
    assert (fifth["state"], fifth["cohort_size"]) == ("canary", 1)
    assert ack(canary, "edge-c").revision.generation == 5
    assert state(cp, set_id, fourth) == "superseded"
    default.no_snapshot(1.0)
    assert last_sent(cp, "edge-d") == 3, "the defaults never get a superseded generation"

    # A node registered during the canary gets the baseline.
    register(cp, "edge-e", set_id)
    late = fake_nodes("edge-e")
    assert late.snapshot(timeout=10).revision.generation == 3

    # A set with no canary node rolls out at once.
    orders = cp.create_set("orders")
    register(cp, "edge-o", orders)
    lone = fake_nodes("edge-o")
    wait_for(lambda: cp.node(orders, "edge-o")["connected"], 15, "the node of orders")
    assert published(cp, orders, config(6))["rollout"]["state"] == "promoted"
    assert lone.snapshot(timeout=5).revision.generation == 1


# --- §16.4 and the no-secrets proof --------------------------------------------------------------


def test_a_rollback_reaches_every_node_at_once_and_no_secret_leaks(
    cp: ControlPlane, start_node: Callable[..., ManagedNode], fake_nodes: Callable[..., FakeNode], echo: Any
) -> None:
    set_id = cp.create_set("payments")
    register(cp, "edge-1", set_id)
    register(cp, "edge-c", set_id, canary=True)
    set_policy(cp, set_id, 0)
    node = start_node()
    canary = fake_nodes("edge-c")
    wait_for(lambda: cp.nodes(set_id)["summary"]["connected"] == 2, 15, "two connected nodes")
    port = free_port()
    servers = {name: echo(name) for name in ("echo-a", "echo-b", "echo-c")}
    secret = "zcanary" + format(time.monotonic_ns(), "x")
    configs = []
    for n, name in enumerate(("echo-a", "echo-b"), start=1):
        config = document(port, node.socket, [backend(name, servers[name].address)])
        if n == 1:
            config["metadata"]["name"] = secret
        configs.append(config)
        published(cp, set_id, config)
        ack(canary, "edge-c")
        wait_for(lambda g=n: converged(cp, set_id, "edge-1", g), 15, f"generation {n} everywhere")
    set_policy(cp, set_id, 300)
    third = published(cp, set_id, document(port, node.socket, [backend("echo-c", servers["echo-c"].address)]))["rollout"]["id"]
    nack(canary, "edge-c", "ROUTE_INVALID")
    wait_for(lambda: state(cp, set_id, third) == "halted", 10, "the halted canary")
    draft_before = cp.call("GET", f"/deployment-sets/{set_id}/draft").json()

    admin = token(cp, "rb", set_id, "admin")  # a rollback skips the canary: admin only
    rolled = cp.call("POST", f"/deployment-sets/{set_id}/rollback", json={"generation": 1}, headers={**admin, "If-Match": '"3"'})
    assert rolled.status_code == 201, rolled.text
    body = rolled.json()
    first_sha = cp.call("GET", f"/deployment-sets/{set_id}/revisions/1").json()["content_sha256"]
    assert (body["generation"], body["kind"], body["rollback_of"], body["content_sha256"]) == (4, "rollback", 1, first_sha)
    assert (body["rollout"]["mode"], body["rollout"]["state"], body["draft_differs"]) == ("immediate", "promoted", True)
    assert ack(canary, "edge-c").revision.generation == 4
    wait_for(lambda: converged(cp, set_id, "edge-1", 4), 15, "the rollback everywhere")
    assert upstream(port) == "echo-a"
    assert state(cp, set_id, third) == "superseded"
    assert [r["generation"] for r in cp.call("GET", f"/deployment-sets/{set_id}/revisions").json()["items"]] == [4, 3, 2, 1]
    [(actor, _, result, details)] = audit(cp, "revision.rollback")
    assert (actor, result, details["rollback_of"], details["rollout_id"], details["superseded_rollout_id"]) == (
        "pub", "ok", 1, body["rollout"]["id"], third,
    )
    assert cp.call("GET", f"/deployment-sets/{set_id}/draft").json()["version"] == draft_before["version"], "the draft is untouched"

    # No secret: the canary string of generation 1 and the node's private key, anywhere.
    key_pem = node.key_file.read_text().strip().splitlines()[1]
    with psycopg.connect(cp.dsn, autocommit=True) as conn:
        tables = json.dumps(
            [conn.execute(f"SELECT * FROM {table}").fetchall() for table in ("node_status", "rollouts", "audit_log")], default=str
        )
    places = {
        "distributor log": cp.distributor_log(),
        "api log": (cp.workdir / "api.stderr").read_text(),
        "node stderr": node.log_path.read_text(),
        "/v1/status": json.dumps(node.status()),
        "/nodes": json.dumps(cp.nodes(set_id)),
        "/rollouts": json.dumps([rollout(cp, set_id, r["id"]) for r in cp.call("GET", f"/deployment-sets/{set_id}/rollouts").json()["items"]]),
        "node_status, rollouts and audit_log": tables,
    }
    for place, text in places.items():
        assert secret not in text, place
        assert key_pem not in text and "PRIVATE KEY" not in text, place
```

- [ ] **Step 2: Run them**

Tasks 1–10 already implement everything these tests exercise, so this run passes at once; a failure here is a defect in an earlier task, to be fixed there.

```bash
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_rollout.py
```

Expected:

```text
6 passed
```

- [ ] **Step 3: Run the file in CI**

Patch for `.github/workflows/control-plane.yml` (apply with `git apply`):

```diff
diff --git a/.github/workflows/control-plane.yml b/.github/workflows/control-plane.yml
index 86c878e..d2a0b02 100644
--- a/.github/workflows/control-plane.yml
+++ b/.github/workflows/control-plane.yml
@@ -122,7 +122,8 @@ jobs:
           ZAAF_E2E_LOGS: ${{ runner.temp }}/e2e-logs
         run: |
           python/control-plane/.venv/bin/python -m pip install --disable-pip-version-check -r tests/integration/requirements.txt
-          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
+          python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
+            tests/integration/test_rollout.py
       - name: Upload end-to-end logs
         if: failure()
         uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2
```

Patch for `.github/workflows/package.yml` (apply with `git apply`):

```diff
diff --git a/.github/workflows/package.yml b/.github/workflows/package.yml
index 59d2d95..7083365 100644
--- a/.github/workflows/package.yml
+++ b/.github/workflows/package.yml
@@ -109,9 +109,10 @@ jobs:
         run: |
           python3 -m venv .venv-e2e
           .venv-e2e/bin/pip install -r tests/integration/requirements.txt
-          # The two distribution files need PostgreSQL and run in control-plane.yml.
+          # The managed-mode files need PostgreSQL and run in control-plane.yml.
           .venv-e2e/bin/python -m pytest tests/integration -q \
-            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
+            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py \
+            --ignore=tests/integration/test_rollout.py
       - name: Short soak
         id: soak
         env:
```

Patch for `.github/workflows/rust.yml` (apply with `git apply`):

```diff
diff --git a/.github/workflows/rust.yml b/.github/workflows/rust.yml
index 32c3912..06d6ed5 100644
--- a/.github/workflows/rust.yml
+++ b/.github/workflows/rust.yml
@@ -97,6 +97,7 @@ jobs:
           python3 -m venv .venv-e2e
           .venv-e2e/bin/pip install -r tests/integration/requirements.txt
           ZAAF_INTEROP_PYTHON="$PWD/.venv-e2e/bin/python" cargo "+$RUST_TOOLCHAIN" test --locked -p gateway-distribution --test interop -- --ignored
-          # The two distribution files need PostgreSQL and run in control-plane.yml.
+          # The managed-mode files need PostgreSQL and run in control-plane.yml.
           .venv-e2e/bin/python -m pytest tests/integration -q \
-            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py
+            --ignore=tests/integration/test_distribution.py --ignore=tests/integration/test_fencing.py \
+            --ignore=tests/integration/test_rollout.py
```

- [ ] **Step 4: Check the workflow files**

```bash
uvx --from pyyaml python -c "import sys, yaml; [yaml.safe_load(open(f)) for f in sys.argv[1:]]" .github/workflows/control-plane.yml .github/workflows/rust.yml .github/workflows/package.yml && echo ok
grep -n 'test_rollout' .github/workflows/*.yml
```

Expected:

```text
ok
.github/workflows/control-plane.yml:126:            tests/integration/test_rollout.py
.github/workflows/package.yml:115:            --ignore=tests/integration/test_rollout.py
.github/workflows/rust.yml:103:            --ignore=tests/integration/test_rollout.py
```

- [ ] **Step 5: Commit**

```bash
git add .github/workflows/control-plane.yml \
  .github/workflows/package.yml \
  .github/workflows/rust.yml \
  tests/integration/test_rollout.py
git commit -m "test: end-to-end managed rollout and rollback with a real gatewayd, the Admin API and the distributor; CI runs it in control-plane.yml"
```

---

### Task 12: Documentation, full verification and the C3a breakpoint

Spec §19 (C3a's part), §20, §22. `python/control-plane/README.md` documents rollouts, rollback, the set policy and the nodes view; TD §10 and the plan's C3 `Files` line (K10) and E9 (K11) are reworded. Then every check runs on the finished branch. C3b owns the rest of §19 (OPERATIONS, TD §8/§11/§22, the runbook, PROJECT_STRUCTURE, DOCUMENTATION_CHANGELOG, README) and the C3 breakpoint commit.

**Files:**
- Modify: `docs/IMPLEMENTATION_PLAN.md`, `docs/TECHNICAL_DESIGN.md`, `python/control-plane/README.md`

**Interfaces:**
- Consumes: Everything above.
- Produces:
  - The documentation commit; a branch ready for review and merge before C3b (spec §20).

- [ ] **Step 1: Update the documentation**

Patch for `docs/IMPLEMENTATION_PLAN.md` (apply with `git apply`):

```diff
diff --git a/docs/IMPLEMENTATION_PLAN.md b/docs/IMPLEMENTATION_PLAN.md
index 07db671..3f71add 100644
--- a/docs/IMPLEMENTATION_PLAN.md
+++ b/docs/IMPLEMENTATION_PLAN.md
@@ -207,7 +207,7 @@ fn path_prefix_obeys_segment_boundary() {
 
 ### C3 — rollout, outage, rollback dan secrets
 
-**Files:** `python/control-plane/src/gateway_control/publication.py`, `tests/integration/{test_rollout,test_cp_outage,test_secret_bootstrap}.py`, `docs/runbooks/managed.md`.
+**Files:** `python/control-plane/src/gateway_control/publish.py`, `tests/integration/{test_rollout,test_cp_outage,test_secret_bootstrap}.py`, `docs/runbooks/managed.md`.
 
 **Consumes:** C2. **Produces:** canary rollout, node generation inventory, rollback generation baru dan policy staleness.
 
@@ -413,7 +413,7 @@ Task baru menambahkan source/kontrak hanya saat implementasi, tanpa melonggarkan
 
 ### E9 — HA, safe rollout dan autoscaling VM/Kubernetes
 
-**Target:** Operations+; VM sesudah C2/C3, K8s sesudah K3. **Depends:** V3/V6/V7+C1–C3; E8 untuk strict-quota profile. **Files target:** HA runbooks, LB health config, K8s HPA/PDB/topology/termination manifests, leader/fencing code dan chaos/load suites.
+**Target:** Operations+; VM sesudah C2/C3, K8s sesudah K3. **Depends:** V3/V6/V7+C1–C3; E8 untuk strict-quota profile. **Safe rollout di E9** adalah rolling update binary di belakang LB; config canary adalah C3. **Files target:** HA runbooks, LB health config, K8s HPA/PDB/topology/termination manifests, leader/fencing code dan chaos/load suites.
 
 - [ ] Minimal dua DP lintas available failure domains, survivor capacity headroom, external LB/service, bootstrap/prepare/warm-up/readiness; remove-from-LB lalu drain bounded; WebSocket/SSE/gRPC tidak diasumsikan bermigrasi.
 - [ ] CP API replica, publisher transaksi/outbox dan distributor single lease per set/epoch; controller Lease election, DB failover/recovery, secret bootstrap dan revocation fencing. DB/lease split-brain tidak memublikasikan state stale.
```

Patch for `docs/TECHNICAL_DESIGN.md` (apply with `git apply`):

```diff
diff --git a/docs/TECHNICAL_DESIGN.md b/docs/TECHNICAL_DESIGN.md
index 96b47a2..59f8c59 100644
--- a/docs/TECHNICAL_DESIGN.md
+++ b/docs/TECHNICAL_DESIGN.md
@@ -139,8 +139,8 @@ API target:
 
 - `POST /v1/sets/{set_id}/drafts` menyimpan candidate config, returns 201 + draft_id.
 - `POST /v1/drafts/{draft_id}/validate` menjalankan validator Rust yang sama melalui proses helper JSON stdin/stdout dengan ukuran/deadline terbatas.
-- `POST /v1/drafts/{draft_id}/publish` membutuhkan publisher, validation hash cocok dan `If-Match` active revision; returns 202 + rollout_id.
-- `GET /v1/sets/{set_id}/nodes` melaporkan desired/active generation dan staleness.
+- `POST /v1/drafts/{draft_id}/publish` membutuhkan publisher, validation hash cocok dan `If-Match` active revision; returns 201 + revision dan objek rollout.
+- `GET /api/v1/deployment-sets/{id}/nodes` melaporkan desired/active generation per node, cohort rollout dan staleness.
 - `POST /v1/sets/{set_id}/rollback` memilih konten revision terdahulu dan menerbitkannya sebagai generation baru.
 
 Entity tag dan If-Match memakai precondition HTTP: kegagalan If-Match menghasilkan 412. Error 409 untuk konflik domain generation/source ownership yang bukan failed HTTP precondition, 422 untuk config invalid secara semantik, 400 untuk malformed input, 403 untuk role/scope salah. Audit publish dan rollback wajib transaksional; log analytics tidak menggantikan audit.
```

Patch for `python/control-plane/README.md` (apply with `git apply`):

````diff
diff --git a/python/control-plane/README.md b/python/control-plane/README.md
index 2aa2c4b..f8bb093 100644
--- a/python/control-plane/README.md
+++ b/python/control-plane/README.md
@@ -2,9 +2,11 @@
 
 `gateway-control` is the managed-mode admin service: authenticated, role-checked draft, validate
 and publish of native gateway configuration per **deployment set**, an immutable revision store with
-an audit log, and a transactional outbox (C1). Its distributor (C2) sends the newest published
-revision to the registered nodes of the set over mTLS gRPC (revisions published while a node is
-busy or away coalesce into the newest); see [Distributor (C2)](#distributor-c2).
+an audit log, and a transactional outbox (C1). Its distributor (C2) sends each registered node of
+the set its desired revision over mTLS gRPC (revisions published while a node is busy or away
+coalesce into the newest); see [Distributor (C2)](#distributor-c2). Every publish opens a rollout
+(C3): the set's canary nodes get it first and the others follow after a soak; see
+[Rollouts](#rollouts-c3), [Rollback](#rollback) and [Set policy](#set-policy).
 
 - Storage: PostgreSQL 17. Validation: the real `gatewayd check`, run as a bounded subprocess.
 - Admin authentication: Bearer tokens from any standard OIDC identity provider (RS256 or ES256).
@@ -141,8 +143,14 @@ All under `/api/v1`, Bearer token required. Errors are `application/problem+json
 | `POST /deployment-sets` `{name}` | global admin |
 | `GET`, `PUT /deployment-sets/{id}/draft` | editor (`PUT` needs `If-Match: "<draft version>"`) |
 | `POST /deployment-sets/{id}/draft/validate` | editor |
-| `POST /deployment-sets/{id}/publish` `{draft_version}` | publisher (`If-Match: "<current generation>"`, `"0"` first) |
+| `POST /deployment-sets/{id}/publish` `{draft_version, rollout?: {mode}}` | publisher (`If-Match: "<current generation>"`, `"0"` first); `mode: "immediate"` needs admin |
+| `POST /deployment-sets/{id}/rollback` `{generation, reset_draft?, draft_version?}` | admin (`If-Match: "<current generation>"`) |
 | `GET /deployment-sets/{id}/revisions[/{generation}]` | viewer |
+| `GET /deployment-sets/{id}/rollouts[/{rollout_id}]` | viewer |
+| `POST /deployment-sets/{id}/rollouts/{rollout_id}/promote` | admin (`If-Match: "<rollout version>"`) |
+| `POST /deployment-sets/{id}/rollouts/{rollout_id}/halt` | publisher (`If-Match: "<rollout version>"`) |
+| `GET /deployment-sets/{id}/policy` | viewer |
+| `PUT /deployment-sets/{id}/policy` `{canary_soak_seconds, max_stale_seconds}` | admin (`If-Match: "<policy version>"`) |
 | `GET /audit` | viewer on at least one set (or global); a caller sees the rows of the sets they can see, a global role sees all |
 | `GET`, `PUT`, `DELETE /role-assignments` | admin of the scope (global rows need a global admin) |
 
@@ -184,13 +192,13 @@ plus `errors[]` of `{code, pointer, message}` for 422. The `code` is stable; the
 | 400 | `if_match_invalid` |
 | 401 | `authentication_required`, `invalid_token` (both with `WWW-Authenticate: Bearer`) |
 | 403 | `forbidden` (names `required_role`) |
-| 404 | `not_found`, `deployment_set_not_found`, `revision_not_found`, `role_assignment_not_found` |
+| 404 | `not_found`, `deployment_set_not_found`, `revision_not_found`, `role_assignment_not_found`, `rollout_not_found` |
 | 405 | `method_not_allowed` (`OPTIONS` too: there is no CORS) |
-| 409 | `deployment_set_exists`, `draft_empty`, `not_validated`, `no_changes` |
-| 412 | `version_conflict` (draft), `generation_conflict` (publish) |
+| 409 | `deployment_set_exists`, `draft_empty`, `not_validated`, `no_changes`, `rollout_not_open` |
+| 412 | `version_conflict` (draft, rollout, policy), `generation_conflict` (publish, rollback) |
 | 413 | `payload_too_large`, `document_too_large` |
 | 415 | `unsupported_media_type` |
-| 422 | `request_invalid` |
+| 422 | `request_invalid`, `revision_invalid` (rollback content fails validation, with `errors[]`) |
 | 428 | `precondition_required` |
 | 500 | `internal` (details only in the log) |
 | 502 | `gatewayd_failed`, `gatewayd_output_too_large` |
@@ -199,8 +207,8 @@ plus `errors[]` of `{code, pointer, message}` for 422. The `code` is stable; the
 
 The four 503 codes you will retry:
 
-- `set_busy`: **only** another publish held the deployment set longer than the 5 s lock timeout.
-  `Retry-After: 1`.
+- `set_busy`: **only** another publish or rollback held the deployment set, or another change held
+  the rollout (promote, halt), longer than the 5 s lock timeout. `Retry-After: 1`.
 - `database_timeout`: a statement ran past the 10 s `statement_timeout`, or a lock wait anywhere
   other than the publish set lock passed the 5 s `lock_timeout` (for example two writes to the same
   role assignment, or a concurrent creation of the same set name). `Retry-After: 1`.
@@ -229,10 +237,12 @@ no-store` and `X-Content-Type-Options: nosniff`.
 
 ## Audit and outbox
 
-Every create, draft update, validation, publish and role-assignment change writes an audit row in the
-same transaction as the change, and a refused or failed attempt is audited separately when the caller
-was authenticated (results `ok`, `invalid`, `denied`, `conflict`, `error`). Reads, 400, 404, 413, 415,
-422 and 401 are not audited. Rows hold an allow-listed set of detail fields and never a document, a
+Every create, draft update, validation, publish, rollback, rollout promote or halt, policy update
+and role-assignment change writes an audit row in the same transaction as the change, and a refused
+or failed attempt is audited separately when the caller was authenticated (results `ok`, `invalid`,
+`denied`, `conflict`, `error`). Reads, 400, 404, 413, 415, 422 (except a rollback's
+`revision_invalid`, audited `invalid`) and 401 are not audited. The distributor's automatic halts and
+promotions are rows by `system:distributor` with no role and `automatic: true`. Rows hold an allow-listed set of detail fields and never a document, a
 token or a DSN; the table rejects `UPDATE` and `DELETE`.
 
 Each publish also inserts one `outbox` row and sends `NOTIFY gateway_control_outbox` with the set
@@ -242,8 +252,10 @@ notification is only a wake-up. No outbox row is ever deleted.
 
 ## Out of scope
 
-- Rollout and rollback, secret bundles and a node disk cache (C3), distributor high availability
-  (E9), the Python plugin (C4), the managed console UI, and packaging or deploying the control plane.
+- Secret bundles sent by the control plane (E2: TLS material is operator-mounted files), the node
+  disk cache, offline restart and staleness enforcement on the node (C3b), metric-based rollout
+  gates, distributor high availability (E9), the Python plugin (C4), the managed console UI, and
+  packaging or deploying the control plane.
 - Environment promotion, multi-tenancy (one organisation, many deployment sets).
 - Deleting deployment sets, an idempotency key for publish, purging `validations` or `outbox`, and a
   browser OIDC login flow: tokens come from your IdP, the control plane only verifies them.
@@ -269,7 +281,7 @@ notification is only a wake-up. No outbox row is ever deleted.
 ## Distributor (C2)
 
 `gateway-control distributor --config FILE` runs beside `serve`, with the same config file and
-database (schema version 2: run `gateway-control migrate` first). Run exactly one distributor per
+database (schema version 3: run `gateway-control migrate` first). Run exactly one distributor per
 installation. Exit codes:
 
 | Code | Meaning |
@@ -374,12 +386,14 @@ delete it. Every change is audited (`node_identity.create`, `node_identity.updat
 | Method and path | Notes |
 |---|---|
 | `GET /api/v1/node-identities?set_id=&after=&limit=` | nodes of the sets where you are admin; `limit` ≤ 500 (default 100), `next_after` |
-| `POST /api/v1/node-identities` | global admin; `{node_id, set_id, description?}` → 201; 409 `node_identity_exists` |
+| `POST /api/v1/node-identities` | global admin; `{node_id, set_id, description?, canary?}` → 201; 409 `node_identity_exists` |
 | `GET /api/v1/node-identities/{node_id}` | 404 `node_identity_not_found` |
-| `PUT /api/v1/node-identities/{node_id}` | `{set_id, description}`; another `set_id` is 409 `node_identity_set_immutable` |
+| `PUT /api/v1/node-identities/{node_id}` | `{set_id, description, canary?}` (`canary` omitted: unchanged); another `set_id` is 409 `node_identity_set_immutable` |
 | `DELETE /api/v1/node-identities/{node_id}` | 204; the node's live stream is closed, and it keeps serving its active config |
 
-An invalid `node_id` is 422 `request_invalid`. To move a node to another set: `DELETE` it, `POST`
+`canary` (default `false`) marks a canary node: it gets each publish first (see
+[Rollouts](#rollouts-c3)). A change applies to the next rollout, never to an open one. Choose one
+canary per failure domain. An invalid `node_id` is 422 `request_invalid`. To move a node to another set: `DELETE` it, `POST`
 it with the new set, then restart the node, which otherwise refuses the new set's snapshots as
 `SOURCE_CHANGED`.
 
@@ -404,16 +418,92 @@ bounded:
 The audit row's `reported_epochs` lists the nodes (at most 20) whose reported epoch was above the
 current one, with their epochs.
 
+## Rollouts (C3)
+
+Every publish and every rollback creates exactly one rollout in its transaction; at most one per set
+is open (`canary`, `blocked` or `halted`).
+
+- **Cohort.** A publish takes the set's nodes with `canary: true`, plus the open rollout's cohort
+  (a node that may already run a target stays in every later cohort), restricted to nodes registered
+  in the set. The cohort is frozen. An empty cohort, `rollout.mode: "immediate"` (admin only) and a
+  rollback give `immediate`: state `promoted` at once, every node gets it. So a set with no canary
+  node rolls out at once.
+- **Desired revision per node.** Promoted: the target. Open: the target for cohort nodes, the
+  baseline (the newest promoted target) for the others. On a set's first publish with canaries the
+  other nodes have no baseline and run nothing (no listener) until promotion.
+- **Gate and soak.** The gate holds while every cohort node still registered in the set is
+  connected (a heartbeat within 90 s) and runs the target at the current epoch. After it has held
+  for the rollout's `soak_seconds` (the set policy's `canary_soak_seconds` when it was created), the
+  distributor promotes it, at most 5 s late. A disconnect, a NACK, a fence or a distributor restart
+  closes the gate; the next ACK of the target starts a full soak again.
+- **Halt and block.** A permanent NACK from a cohort node, or a cohort node that lacks a required
+  capability, halts the rollout (`halt_reason[]` of `{node_id, code, pointer}`, never a message;
+  audited as `rollout.halt` by `system:distributor`). A NACK with `RESTART_REQUIRED` and only
+  temporary codes blocks it until the node restarts and ACKs; temporary NACKs are resent (C2) and
+  change nothing. A publisher halts with `POST …/halt`; an admin forces a promotion with
+  `POST …/promote` from `canary`, `blocked` or `halted`. Nothing is reverted automatically.
+- **Supersede.** A publish or rollback while a rollout is open marks it `superseded`; the other
+  nodes never receive a superseded generation.
+
+`GET …/rollouts?before=&limit=` lists the newest first (`limit` ≤ 200, default 50, `next_before`).
+`GET …/rollouts/{id}` adds `target`, `baseline`, `gate_since`, `promote_after`, `halt_reason[]`,
+`cohort[]` (per cohort node: `registered`, `connected`, `active`, `on_target`, `last_result`) and
+`counts{on_target, on_baseline, other, none}`, with `ETag: "<version>"`. Promote and halt need that
+ETag in `If-Match`; another state gives 409 `rollout_not_open` with `state`.
+
+```sh
+curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'If-Match: "2"' \
+  "$CP/api/v1/deployment-sets/$SET/rollouts/$ROLLOUT/promote"
+```
+
+The publish response (201) adds `kind`, `rollback_of`, `max_stale_seconds` and
+`rollout{id, mode, state, cohort_size, soak_seconds}`.
+
+## Rollback
+
+`POST /api/v1/deployment-sets/{id}/rollback` `{generation}` (admin, `If-Match: "<current
+generation>"`) republishes revision `generation`'s content as a new generation (`kind: "rollback"`,
+`rollback_of`) to every node at once, superseding an open rollout. Generations stay gapless. The
+content is validated with the running `gatewayd` first; failing content is 422 `revision_invalid`
+with `errors[]` and an `invalid` audit row. Content equal to the current revision is 409
+`no_changes`. The new revision takes the current policy's staleness limit, not the old one's.
+
+The draft is untouched unless `reset_draft: true` with the `draft_version` you reviewed (required
+then, refused otherwise), which replaces the draft with that content (412 `version_conflict` when the
+draft moved). The 201 response adds `rollout{id, mode, state}` and `draft_differs`.
+
+## Set policy
+
+`GET /api/v1/deployment-sets/{id}/policy` (viewer) returns `{set_id, canary_soak_seconds,
+max_stale_seconds, version, updated_by, updated_at}` with `ETag: "<version>"`. `PUT` (admin of the
+set, `If-Match`) takes both fields, audited as `deployment_set.policy_update`:
+
+- `canary_soak_seconds`: 0 to 86400, default 300.
+- `max_stale_seconds`: `null` (default, no limit) or 1800 to 31536000. The limit is copied onto each
+  new revision and sent with its snapshots (`Snapshot.max_stale_seconds`, with the
+  `managed_staleness` capability required); a node that has heard nothing from the control plane for
+  that long stops serving the revision (C3b).
+
+A change applies from the next publish or rollback.
+
 ## The nodes view
 
 `GET /api/v1/deployment-sets/{id}/nodes?after=&limit=` (viewer) returns:
 
-- `desired`: `set_id`, `epoch`, `generation` and `content_sha256` of the current revision;
-- `summary`: `registered`, `connected`, `converged` and `nacked`;
+- `desired`: `set_id`, `epoch`, `generation` and `content_sha256` of the current revision (the
+  newest rollout's target);
+- `rollout`: `id`, `state`, `mode`, `target_generation` and `baseline_generation` of the newest
+  rollout, or `null`;
+- `summary`: `registered`, `connected`, `converged`, `nacked`, `cohort` (registered members of the
+  open rollout's cohort) and `generations[]` (`{epoch, generation, nodes}` by active revision,
+  newest first, `null` for nodes running none);
 - per node: `connected` (a heartbeat within 90 s), `runtime_version`, `capabilities`,
-  `compatibility` and `missing_capabilities`, `certificate{serial, not_after}`, `active`,
-  `converged` and `last_result{status, epoch, generation, at, errors[]}`.
+  `compatibility` and `missing_capabilities`, `certificate{serial, not_after}`, `active`, `canary`,
+  `cohort`, its own `desired` (or `null`), `converged` (`active` equals that `desired`),
+  `stale_after` (for a disconnected node whose active revision has a limit: when it should stop
+  serving, an estimate; else `null`) and `last_result{status, epoch, generation, at, errors[]}`.
 
+During a canary a node on the baseline is converged; `converged == registered` only after promotion.
 A `RESTART_REQUIRED` error means the node must be restarted to apply a listener change.
 
 ## Development and tests
@@ -439,5 +529,6 @@ end-to-end tests run a real `gatewayd --managed`, `gateway-control serve` and `d
 ```sh
 .venv/bin/python -m pip install -r ../../tests/integration/requirements.txt
 cd ../.. && GATEWAYD_BIN=$PWD/target/release/gatewayd \
-  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py
+  python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
+    tests/integration/test_rollout.py
 ```
````

- [ ] **Step 2: Run every check on the finished branch**

```bash
export OPENSSL_DIR="$(brew --prefix openssl@3)" OPENSSL_NO_VENDOR=1 CMAKE=/opt/homebrew/share/android-commandlinetools/cmake/3.22.1/bin/cmake
cargo fmt --all -- --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked 2>&1 | grep -E "^test result|FAILED" | grep -v " 0 failed" || echo "all green"
(cd python/control-plane && .venv/bin/python -m pytest -q -W error)
python/control-plane/.venv/bin/python -m pytest -q tests/integration/test_distribution.py tests/integration/test_fencing.py \
  tests/integration/test_rollout.py
git diff "$(git merge-base HEAD main)" -- contracts/proto | grep -E '^[+-] ' | grep -vE '^[+-] *//' || echo "proto: comments only"
```

Expected:

```text
$ cargo fmt --all -- --check
(no output)
$ cargo clippy ...
Finished `dev` profile [unoptimized + debuginfo] target(s) ...
$ cargo test ...
all green
$ (cd python/control-plane && .venv/bin/python -m pytest -q -W error)
818 passed
$ python/control-plane/.venv/bin/python -m pytest -q tests/integration/... (3 files)
31 passed
proto: comments only
```

`actionlint` is not installed on the planning machine; CI runs the workflows themselves. Run `actionlint .github/workflows/*.yml` if you have it.

- [ ] **Step 3: Check the C3b interface (spec §20)**

```bash
grep -n '"managed_staleness"' python/control-plane/src/gateway_control/distributor/capabilities.py
grep -n 'max_stale_seconds' python/control-plane/src/gateway_control/distributor/plan_cache.py | head -3
grep -n '/policy"' python/control-plane/src/gateway_control/set_policy.py
grep -n 'canary: StrictBool' python/control-plane/src/gateway_control/nodes.py
grep -n '^def cp\|^def fake_nodes\|^def start_node' tests/integration/test_rollout.py
```

Expected:

```text
13:NAMES = (*ALWAYS, "https_listeners", "upstream_tls", "jwt", "local_rate_limit", "lua_plugins", "upstream_health", "managed_staleness")
41:        required.append("managed_staleness")
43:    max_stale_seconds: int | None = None
70:                max_stale_seconds=self.max_stale_seconds or 0,
120:        required=tuple(required_capabilities(parsed, max_stale_seconds=row["max_stale_seconds"])),
49:@router.get("/deployment-sets/{set_id}/policy")
56:@router.put("/deployment-sets/{set_id}/policy")
52:    canary: StrictBool = False
59:    canary: StrictBool = False  # omitted keeps the flag (`model_fields_set`); null is refused
38:def cp(pg: PgServer, tmp_path: Path, ca: TestCa) -> Iterator[ControlPlane]:
45:def start_node(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., ManagedNode]]:
59:def fake_nodes(cp: ControlPlane, ca: TestCa) -> Iterator[Callable[..., FakeNode]]:
```

- [ ] **Step 4: Commit (the C3a breakpoint)**

```bash
git add docs/IMPLEMENTATION_PLAN.md \
  docs/TECHNICAL_DESIGN.md \
  python/control-plane/README.md
git commit -m "docs: rollouts, rollback, set policy and the nodes view in the control-plane README; TD §10 and the plan's C3 and E9 wording"
```

C3a ends here (spec §20): open the PR for review; C3b merges after it.

---

## Spec coverage

| Spec | Where |
|---|---|
| §4.1 states, §4.3 transitions (Python and trigger) | Task 1 (`rollouts_guard`, `test_migrations.py`), Task 2 (`TRANSITIONS`, `can_transition`), Tasks 6 and 10 |
| §4.2 creation, cohort, inheritance, supersede, immediate | Task 2 (`plan.create`), Task 4 (`rollouts_store.create`, `test_publication.py`), Task 11 (supersede and inheritance end to end) |
| §4.4 gate and soak, resets, startup reset, bounds | Task 2 (`evaluate`), Task 10 (`test_rollout_monitor.py`: 309 s / 310 s, disconnect, 90 s rule, fence, restart), Task 11 (timing) |
| §4.5 desired revision per node | Task 2 (`desired_generation`), Task 7 (`/nodes`), Task 9 (per-node offers), Task 11 (late registration, first publish with canaries) |
| §5 rollback | Task 5 (`test_rollback.py`), Task 11 (with a halted canary) |
| §6 migration 0003 | Task 1 |
| §7.1–§7.4 API, RBAC, audit | Tasks 3–7, 10 |
| §8 proto comments, `max_stale_seconds`, `managed_staleness`, descriptor pin | Task 8 |
| §9 plan cache, per-node offers, monitor, startup, L1, N-6, logs | Tasks 9 and 10 |
| §11 `/nodes` | Task 7 (Task 6 for the shared JSON helpers) |
| §12 error codes (Admin API, `halt_reason`) | Tasks 5, 6, 10 |
| §14 L1, N-6 (A1, A35) | Task 9 |
| §15 C2 changes (control-plane rows) | Tasks 4, 7, 8, 9, 10 |
| §16.1 (without the readiness endpoint) | Task 11; C3b Task 15 adds the readiness-endpoint test |
| §16.1 unit list, §16.4 | Tasks 1–10, Task 11 |
| §16.5 no secrets | Task 11 (`test_a_rollback_reaches_every_node_at_once_and_no_secret_leaks`) |
| §17 CI (C3a part) | Task 11 |
| §19 C3a part (README, TD §10, K10, K11) | Task 12 |
| §20, §22 (C3a part) | Task 12 |
