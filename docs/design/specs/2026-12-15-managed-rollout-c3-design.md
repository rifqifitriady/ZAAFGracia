# ZAAF Gracia — Control plane C3: managed rollout, control-plane outage, offline restart, rollback and secrets

Date: 2026-12-15. Status: design based on the owner decisions of 2026-12-15, recorded here; to be reviewed by the controller. No code was written.
Builds on: the C1 spec (`2026-12-14-control-plane-c1-design.md`: revisions, outbox, RBAC, audit, problem+json, `publish.py`) and the C2 spec (`2026-12-14-distribution-c2-design.md`: `gatewayd serve --managed`, the distributor, fencing, `node_status`, `GET …/nodes`), as on `feat/distribution-c2` at 60629f5. C3 assumes C2 as merged, including the C2 final review's MF1 (bounded reported epoch) and OD1–OD3 (global-admin node registration, stream write deadline and keepalive, pre-handshake limits). Sources: `docs/IMPLEMENTATION_PLAN.md` §4 C3 (and C2, E2, E7, E9, U4), `docs/PRD.md` FR-15/16/17/18/40/42/46/47 and NFR-05/08/13, `docs/ACCEPTANCE_MATRIX.md`, `docs/TECHNICAL_DESIGN.md` §7, §8, §10, §11, §22, `docs/OPERATIONS.md` §Managed mode, `contracts/proto/gateway/control/v1/control.proto`, the C3 design draft and the C2 security and final reviews.
Scope: C3 makes managed mode safe to operate. A publish goes to the set's canary nodes first and is promoted to every node automatically after a soak, or held when a canary refuses it. Rollback republishes old content as a new generation to every node at once. A node keeps a disk copy of its last ACKed snapshot and its fencing state, so it restarts while the control plane is down. A set may opt into a staleness limit. Secrets stay operator-mounted files, confined to bootstrap-declared directories. The node inventory shows per-node desired state, rollout cohort and staleness.

## 1. Decisions

| Decision | Choice |
|---|---|
| Rollout | Canary with automatic promotion (owner decision 1). A node registration carries a `canary` flag. A publish creates a rollout. Its cohort (the canary nodes) receives the new revision first; the other nodes keep the baseline. When every cohort node has ACKed the target and stayed connected for the set's soak time (default 300 s), the distributor promotes the rollout and every node receives the target. An admin can force a promotion. A set with no canary node rolls out at once. A newer publish supersedes an open rollout. An admin can publish with `rollout.mode = "immediate"` to skip the canary. |
| Canary NACK | A permanent NACK from a cohort node halts and holds the rollout; nothing is reverted automatically (owner decision 2). `RELOAD_BUSY`, `PREPARE_TIMEOUT` and `NOT_READY` keep C2's D3 retry (1 s doubling to 60 s) and change nothing. A NACK whose only non-temporary code is `RESTART_REQUIRED` puts the rollout in `blocked`. |
| Secrets | Mounted files only (owner decision 3). Snapshots carry no secret value; `Snapshot.secrets` stays NACKed `SECRETS_UNSUPPORTED`. Control-plane secret bundles move to E2. The "mounted secret bootstrap" is the node identity plus the listener and upstream TLS files. The bootstrap gains `files.allowed_roots`; a snapshot path outside them is NACKed `PATH_NOT_ALLOWED` (closes C2 security finding L3, review OD4). |
| Offline restart | A disk cache of the last ACKed snapshot plus the fencing state (owner decision 4). On start the node waits up to 15 s for a snapshot from the control plane, then serves the cache. |
| Staleness | Forever by default; a set may opt into a limit of at least 1800 s (owner decision 5). The clock runs from the last message received from the control plane. On expiry the node answers 503 `config_stale` and reports not ready. The limit is stored on the revision. JWKS, certificate expiry and node identity keep their own rules (§10.7). |
| Rollback | Old content published as a new generation, re-validated with the running `gatewayd`, sent to every node at once, audited `revision.rollback` with `rollback_of`; the draft is untouched unless `reset_draft` is asked (owner decision 6). |
| Unready nodes | No traffic listener before a snapshot is active (C2); an optional plain-HTTP readiness endpoint in the bootstrap; a node past its limit answers 503 (owner decision 7). Load-balanced rolling updates of the binary are E9. |
| Inventory | `GET …/nodes` gains per-node desired generation, cohort and `stale_after`, and a count of nodes per generation; new `GET …/rollouts/{rollout_id}`. A fleet-wide `/nodes` is U4 (owner decision 8). |
| Clocks in tests | Clock injection in Rust and Python unit tests; crafted cache timestamps in E2E. No test-clock hook in `gatewayd`. One real 30-minute test runs in a new nightly workflow. |
| Proto | Comment changes only; no field, number, name or type changes (§8). |
| Delivery | Two plans and two PRs: C3a (control plane: rollout, rollback, policy, inventory) then C3b (node: cache, offline restart, staleness, readiness endpoint, allowed roots, runbook). §20. |

## 2. Decisions and conflicts

### 2.1 Owner decisions against the draft

| Draft | Owner decision | Result in this spec |
|---|---|---|
| D1 recommended manual promotion (option A) | Automatic promotion after a soak; admin force; no-canary sets at once; supersede; emergency skip | §4. Option B of the draft, with the soak stored per rollout. |
| D2 files only (A) | Same | §10.8. Wording in TD §8/§11 and the proto changes (§8, §19). |
| D3 CP first, cache after a 15 s grace (C) | Same, plus file format, atomic writes, permissions, sha256 and corruption handling | §10.2–§10.4. |
| D4 opt-in route limit, anchored at the last CP message (A) | Same; floor 30 min; stored on the revision, outside the content hash | §6, §10.6. |
| D5 halt and hold (A) | Same; `blocked` is a separate state | §4.3. |
| D6 rollback as a new generation, default immediate, caller may ask canary | Always all nodes at once; no canary option | §5. The draft's `rollout.mode` on rollback is dropped. |
| D7 structural plus a TCP readiness endpoint (B) | Same | §10.7. |
| D8 extend `/nodes` (A), fleet view later | Same; fleet-wide `/nodes` is U4 | §7, §11. |

### 2.2 Conflicts between sources, resolved

The draft lists these conflicts in its §7 (eleven entries; the brief counted nine). Each is resolved here.

| # | Conflict | Resolution |
|---|---|---|
| K1 | TD §11 sets a 24 h static-route TTL by default; the owner decision says nodes keep serving when disconnected. | No limit by default. A set opts in, floor 1800 s, ceiling 31,536,000 s (one year). TD §11 is reworded (§19). |
| K2 | TD §11 counts the TTL from "snapshot received", which would expire a healthy connected node whose config never changes. | The clock runs from the last message the node received from the control plane on an authenticated stream (§10.6). |
| K3 | The proto comment on `max_stale_seconds` says zero means no TTL "only if an operator explicitly allows it". | Comment rewritten: 0 means no limit and is the default (§8). |
| K4 | TD §8/§11 and the proto describe CP-delivered secret bundles; C2 NACKs them; the plan's C3 title says "secrets". | C3 is files only; bundles move to E2. The plan, TD and proto comments say so (§8, §19). |
| K5 | C2's restart flow ("restart, the newest snapshot is the first") breaks if a cache loads before the control plane answers. | The node waits up to 15 s for a control-plane snapshot first (§10.4). |
| K6 | C2 sends every node the set's newest revision; a canary needs different revisions per node. | The distributor sends each node its desired revision from the rollout plan (§9). A planned C3 change, not a C2 defect. |
| K7 | TD §10: publish returns 202 with a `rollout_id`; C1 returns 201 with the revision. | 201 stays; the body gains a `rollout` object (§7.2). TD §10 is reworded. |
| K8 | TD §22 (E9) lists "source lease freshness" as a readiness input; C2 and the owner say losing the CP does not change readiness. | Freshness affects readiness only when the set opted into a limit (§10.7); TD §22 is reworded. |
| K9 | "Unready nodes take no traffic" assumes something steers traffic; VM managed mode has no load balancer, which is E9. | Structural (no listener without an active snapshot), plus the optional readiness endpoint and the 503 on staleness (§10.7). |
| K10 | The plan names `publication.py`; C1's file is `publish.py`. | `publish.py` (rollback is added there). The plan line is corrected. |
| K11 | E9's title includes "safe rollout". | C3 owns the config canary; E9 owns load-balanced rolling updates of the binary. The plan says so (§19). |

### 2.3 Decisions made in this spec, beyond the owner's list (to confirm)

1. **Cohort is frozen at creation and inherits.** A rollout's cohort is the set's canary nodes plus the cohort of the open rollout it supersedes, limited to nodes registered in the set at that moment. Without inheritance, a node unflagged mid-rollout would be sent the baseline below what it runs and NACK `GENERATION_STALE` (§4.2).
2. **`rollout.mode = "immediate"` on publish requires admin.** Otherwise any publisher could skip every canary. Rollback needs admin too: like `immediate`, it skips the canary, so it is an admin's power (owner decision, 2026-12-16).
3. **Manual halt.** `POST …/rollouts/{id}/halt` (publisher) stops an automatic promotion during the soak, for a problem the ACK cannot see (§4.3).
4. **An incompatible cohort node halts the rollout** (`CAPABILITY_MISSING`): it is the control plane's early form of a permanent NACK.
5. **Soak and limit bounds.** Soak 0–86,400 s, stored on the rollout at creation. The gate clock restarts after a distributor restart.
6. **Startup fencing.** Before anything serves, a snapshot from another source is accepted and discards the cache (a moved node), and the persisted revision itself is applied, not ACKed as a duplicate (§10.3).
7. **Cache layout.** Two files (`snapshot.v1`, `contact.v1`), each a header line with a SHA-256 of its body. Last contact is persisted at most every 60 s. A stale but intact cache still supplies the fencing state. A corrupt file is renamed `*.rejected`. `cache.enabled: false` turns the cache off.
8. **Allowed roots.** Default: the bootstrap file's directory. The identity files, the bootstrap file and the cache directory are refused even inside a root. The check is lexical, then on the canonical path when the file exists.
9. **Capability `managed_staleness`.** Required only for a revision that carries a limit, so a node that would ignore the limit is shown `incompatible` instead of being sent it.
10. **Certificate pinning is deferred to E9; a managed systemd unit is shipped** (`deploy/vm/gatewayd-managed.service`).

## 3. Layout

**Python** (`python/control-plane/src/gateway_control/`):
- `plan.py` (new): pure functions shared by the Admin API and the distributor: desired-revision resolver, cohort computation, gate evaluation, legal transitions. No I/O.
- `rollouts.py` (new): Admin API routes for rollouts.
- `set_policy.py` (new): Admin API routes for the set policy.
- `publish.py`: rollout creation in publish; new `rollback` route.
- `nodes.py`: `canary` on registrations; extended `/nodes`.
- `audit.py`: new detail keys.
- `store/rollouts.py`, `store/set_policies.py` (new); `store/revisions.py` (new columns); `store/node_identities.py`, `store/node_status.py` (canary, per-node summary, accept fix).
- `distributor/plan_cache.py` (replaces `snapshots.py`): loads a set's plan (target and baseline snapshots, cohort, state).
- `distributor/rollout_monitor.py` (new): gate evaluation, automatic halt, block and promotion.
- `distributor/outbox_consumer.py`, `sessions.py`, `server.py`, `status.py`, `capabilities.py`: per-node desired revision (§9).
- `migrations/0003_rollout.sql` (new).

**Rust:**
- `crates/gateway-distribution/src/`: `cache.rs` (format, atomic write, load and checks), `clock.rs` (a `Clock` trait: wall and monotonic time, injectable), `staleness.rs` (deadline computation), `paths.rs` (allowed-roots check), plus changes in `bootstrap.rs`, `fence.rs`, `client.rs`, `envelope.rs`, `status.rs`.
- `crates/gateway-runtime/src/serve_gate.rs` (new): a process-wide gate the proxy checks per request; never closed in standalone mode. `proxy.rs` answers 503 `config_stale` when it is closed.
- `crates/gateway-telemetry/src/server.rs`: the one-thread HTTP/1.1 server is generalised to take a handler, so the readiness endpoint reuses it.
- `apps/gatewayd/src/`: `managed.rs` (startup wait, cache fallback, first-prepare deadline, gate wiring, readiness endpoint), `admin.rs` (readiness reason, status fields), `serve.rs` (capability list, certificate expiry gauge).

**Contracts, deploy, tests, docs:**
- `contracts/config/managed-bootstrap-v1alpha1.schema.json` (additive, §10.1); `control.proto` comments (§8).
- `deploy/vm/gatewayd-managed.service` (new).
- `tests/integration/{test_rollout,test_cp_outage,test_cp_outage_30min,test_secret_bootstrap}.py` and the helper `tests/integration/managed_cache.py`; new files in `python/control-plane/tests/` (§16).
- `.github/workflows/nightly.yml` (new); `docs/runbooks/managed.md` (new).

## 4. Rollout model

### 4.1 States

| State | Meaning | Open |
|---|---|---|
| `canary` | Cohort nodes get the target; the others keep the baseline; the gate is evaluated. | yes |
| `blocked` | A cohort node NACKed the target with `RESTART_REQUIRED` (and no other permanent code). Waits for that node's restart. | yes |
| `halted` | A cohort node NACKed permanently, a cohort node is incompatible, or a publisher halted it. Held until a newer publish, a rollback or a forced promotion. | yes |
| `promoted` | Every node's desired revision is the target. Terminal. | no |
| `superseded` | A newer publish or rollback replaced it while open. Terminal. | no |

At most one rollout per set is open. Every revision has exactly one rollout, created in the publish or rollback transaction.

### 4.2 Creation, cohort and supersede

In the publish or rollback transaction, after the set lock (§7.2):
1. **Open rollout.** Read the set's open rollout `FOR UPDATE`, if any.
2. **Baseline.** The `target_generation` of the newest `promoted` rollout of the set, or `NULL` when none was ever promoted.
3. **Cohort.** For a publish with mode `canary`: (nodes of the set with `canary = true`) ∪ (the open rollout's cohort), restricted to nodes registered in the set now. For mode `immediate` and for a rollback: empty.
4. **Effective mode and state.** A non-empty cohort gives mode `canary`, state `canary`. An empty cohort gives mode `immediate`, state `promoted` with `promoted_by` = the actor. So a set with no canary node rolls out at once.
5. **Supersede.** The open rollout, if any, becomes `superseded` (`ended_at = now()`, version + 1). Its id goes into the new audit row as `superseded_rollout_id`.
6. Insert the rollout with the set policy's `canary_soak_seconds` as its `soak_seconds`.

The cohort never changes after creation. A `canary` flag changed during an open rollout applies to the next rollout. A cohort node whose registration is deleted leaves the gate (§4.4); when none is left, the rollout halts (`COHORT_LOST`, §4.3).

### 4.3 Transitions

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

### 4.4 Gate and soak

**Cohort members** are the frozen cohort ∩ nodes currently registered in the set. **The gate holds** when every member is connected (C2's rule: `node_status.connected` and `last_seen_at` within 90 s) and its active revision equals `(current epoch, target generation, target content_sha256)`. A rollout whose cohort was empty at creation is never evaluated (it is created `promoted`, §4.2). A rollout whose cohort was not empty but has **no member left** (all deleted or replaced under new ids, which are not in the frozen cohort) does not hold the gate trivially: no canary ever ran the target, so the monitor halts it with reason `COHORT_LOST` (an automatic halt by `system:distributor`, audited like the other automatic halts) instead of promoting it after the soak. An operator can force-promote it (§4.3) or publish again. The decision is in `plan.evaluate` (pure: it takes the frozen cohort's size).

`rollouts.gate_since` is the time the gate last became true, `NULL` while it is false. A cohort node that disconnects, NACKs, or changes its active revision (a fence's new epoch included) sets it back to `NULL`; its next ACK of the target restarts the soak. The distributor promotes when `now − gate_since ≥ soak_seconds`. The distributor's own startup sets `gate_since = NULL` on every open rollout, because it marks every node disconnected (C2 §7.1), so the soak restarts after a distributor restart.

**When it is evaluated.** On every `ApplyResult` from a cohort node, on every stream accept and close of a cohort node, after each outbox pass (fences reach the plan there), and every 5 s for every rollout in `canary` or `blocked`. **Bounds:** promotion happens at most 5 s after the soak ended; each transition writes `pg_notify('gateway_control_outbox', set_id)` in its transaction, so nodes receive the new desired revision within C2's bounds (≤ 2 s with NOTIFY, ≤ 7 s without).

The monitor takes the time from an injected clock (`time.time` in production), so unit tests drive the 300 s soak without waiting.

### 4.5 Desired revision per node

`plan.desired(plan, node_id)`, a pure function. With R the set's newest rollout:

1. No rollout (the set was never published) → none.
2. R `promoted` → R's target.
3. R open and `node_id` in R's cohort → R's target.
4. R open, node not in the cohort → R's baseline, or none when the baseline is `NULL` (a first publish with canaries: the node stays without a listener until promotion).

`superseded` is never the newest rollout. The epoch is the set's current epoch for every desired revision; a fence resends each node its own desired revision under the new epoch. A node's desired generation never decreases: the baseline only rises, and a node that may have received a target stays in every later open cohort (§4.2 step 3).

## 5. Rollback

`POST /api/v1/deployment-sets/{id}/rollback`, role admin (it skips the canary, as `immediate` does), `If-Match: "<current generation>"`. Body (strict JSON integers, `extra="forbid"`):

| Field | Rule |
|---|---|
| `generation` | Required; 1 ≤ g. The revision whose content is republished. |
| `reset_draft` | Optional, default `false`. |
| `draft_version` | Required when `reset_draft` is true (the draft version the caller reviewed), forbidden otherwise; 422 `request_invalid` with a pointer when the rule is broken. |

**Steps.**
1. Read revision g (404 `revision_not_found`).
2. **Re-validate.** Look up `validations(set, g's content_sha256, running gatewayd version)`. When there is no row, run C1's validator on g's document (the same 4-slot limit and 5 s deadline; 503 `validator_busy`, 502/504 `gatewayd_*` as in `validate.py`) and upsert the row. When the row, found or new, is invalid, answer 422 `revision_invalid` with its `errors[]` (≤ 200) and write an audit row with result `invalid`.
3. One transaction, as publish: `READ COMMITTED`, `lock_timeout` 5 s (503 `set_busy`), set lock; `If-Match` against the current generation (412 `generation_conflict`); the validation row must still be valid for the running version (409 `not_validated` otherwise, a race with a re-validation); g's content equal to the newest revision's **and** the current set policy's `max_stale_seconds` equal to the newest revision's stored limit gives 409 `no_changes`. The limit lives on the revision outside `content_sha256`, so a changed limit makes the republish a change (owner decision 2026-12-16): the new generation carries the new limit, for rollback exactly as for publish.
4. With `reset_draft`: compare-and-set the draft to g's bytes at `draft_version` (412 `version_conflict` with the draft's ETag when it moved).
5. Insert revision g′ = current + 1 with g's document and sha, `kind = 'rollback'`, `rollback_of = g`, `draft_version` copied from revision g, `max_stale_seconds` from the current set policy (not from g).
6. Create its rollout: mode `immediate`, state `promoted`, empty cohort, superseding any open rollout (§4.2). Every node's desired revision becomes g′ at once; the canary is not used.
7. Audit `revision.rollback` (details `generation` g′, `rollback_of` g, `content_sha256`, `rollout_id`, `superseded_rollout_id`, `reset_draft`, `draft_version` when reset). Outbox row and NOTIFY as publish.

**Response** 201, `Location` and `ETag` of g′, body `revision_json(g′)` plus `rollout{id, mode, state}` and `draft_differs` (true when the draft's content sha differs from g's after the call). Generations stay gapless and increasing (ADR-005, FR-15).

## 6. Data model: `0003_rollout.sql`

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

## 7. Admin API (`/api/v1`), RBAC and audit

### 7.1 Endpoints

| Method and path | Role | Notes |
|---|---|---|
| `POST /deployment-sets/{id}/publish` | publisher; `rollout.mode = "immediate"` needs admin | Body gains optional `rollout: {mode: "canary" \| "immediate"}` (default `canary`). §7.2. |
| `POST /deployment-sets/{id}/rollback` | admin | §5. A publisher or editor gets 403 `forbidden` with `required_role: "admin"`, audited. |
| `GET /deployment-sets/{id}/revisions[/{generation}]` | viewer | Items gain `kind`, `rollback_of`, `max_stale_seconds`. |
| `GET /deployment-sets/{id}/rollouts?before=&limit=` | viewer | Newest first by `target_generation`; `limit` default 50, max 200; `next_before`. Items: `id, state, mode, target_generation, baseline_generation, cohort_size, created_by, created_at, promoted_at, ended_at`. |
| `GET /deployment-sets/{id}/rollouts/{rollout_id}` | viewer | §7.3. `ETag: "<version>"`. Unknown id, or a rollout of another set, 404 `rollout_not_found`. |
| `POST /deployment-sets/{id}/rollouts/{rollout_id}/promote` | admin | Forced promotion. `If-Match` rollout version (412 `version_conflict`, 428 when absent). From `canary`, `blocked` or `halted`; otherwise 409 `rollout_not_open`. 200 with the rollout. |
| `POST /deployment-sets/{id}/rollouts/{rollout_id}/halt` | publisher | `If-Match` rollout version. From `canary` or `blocked`; otherwise 409 `rollout_not_open`. 200 with the rollout. |
| `GET /deployment-sets/{id}/policy` | viewer | `{set_id, canary_soak_seconds, max_stale_seconds, version, updated_by, updated_at}`; `ETag: "<version>"`. |
| `PUT /deployment-sets/{id}/policy` | admin on the set | `If-Match` policy version. Body `{canary_soak_seconds, max_stale_seconds}`, both required (`null` = no limit). Out-of-range values 422 `request_invalid` with a pointer. Takes effect at the next publish or rollback, which succeeds even when the content equals the newest revision's, as long as the limit differs from that revision's (§5 step 3, §7.2). |
| `POST /node-identities` | global admin (C2 OD1) | Body gains optional `canary` (default `false`). |
| `PUT /node-identities/{node_id}` | admin on its set | Body gains optional `canary`; omitted means unchanged. |
| `GET /node-identities[/{node_id}]` | as C2 | Items gain `canary`. |
| `GET /deployment-sets/{id}/nodes` | viewer | Extended, §11. |

Promote and halt lock only the rollout row (`SELECT … FOR UPDATE`, `lock_timeout` 5 s, 503 `set_busy` on timeout); publish and rollback lock the set row, then the open rollout row; the distributor locks only the rollout row. The lock order is fixed, so these never deadlock. Each transition writes `pg_notify('gateway_control_outbox', set_id)` in its transaction.

### 7.2 Publish response

**`no_changes`.** A publish of content equal to the newest revision's is refused with 409 `no_changes` only when the policy's `max_stale_seconds` also equals that revision's stored limit. When the limit differs (set, changed or cleared with `PUT …/policy`), the publish succeeds: a new generation with the same content and the new limit, with the normal rollout, draft and outbox behaviour (owner decision 2026-12-16). This is how an operator applies a limit change, or removes a limit that a cohort node cannot honour (`CAPABILITY_MISSING`), without editing content.

Still 201 with C1's `Location`, `ETag` and `revision_json` (K7). The body adds `kind`, `rollback_of` (`null`), `max_stale_seconds` and `rollout: {id, mode, state, cohort_size, soak_seconds}`. A non-admin asking `immediate` gets 403 `forbidden` with `required_role: "admin"`, audited.

### 7.3 Rollout detail

`{id, set_id, state, mode, version, target{generation, content_sha256, kind, rollback_of}, baseline{generation, content_sha256} | null, soak_seconds, gate_since, promote_after (gate_since + soak, or null), created_by, created_at, promoted_by, promoted_at, halted_by, ended_at, halt_reason[], cohort[], counts}`.
- `cohort[]`: each frozen cohort node ordered by `node_id`: `node_id`, `registered`, `connected`, `active{epoch, generation, content_sha256} | null`, `on_target`, `last_result{status, epoch, generation, at, errors[]} | null` (C2's shape).
- `counts`: over the set's registered nodes: `on_target`, `on_baseline`, `other`, `none` (no active revision).

### 7.4 Audit

New actions: `revision.rollback`, `rollout.promote`, `rollout.halt`, `deployment_set.policy_update`. `revision.publish`, `node_identity.create` and `node_identity.update` gain details. `DETAIL_KEYS` in `audit.py` gains `rollout_id`, `rollout_mode`, `superseded_rollout_id`, `rollback_of`, `reset_draft`, `forced`, `automatic`, `state`, `previous_state`, `canary`, `canary_soak_seconds`, `max_stale_seconds`. Rows written by the distributor use actor `system:distributor`, role `NULL`, a fresh `request_id` (uuid4) and result `ok`. `rollout.halt` written by the distributor carries the first offending `node_id` (in id order) and up to 20 `error_codes`; for `COHORT_LOST` there is no node, so `node_id` is absent and `error_codes` is `["COHORT_LOST"]`. `blocked` and its return to `canary` are logged, not audited.

## 8. Protocol and proto changes

**No field changes.** Rollout is decided in the control plane; a node only ever sees "your snapshot". Field use differs from C2 (§5.1 of C2) in two places:
- `Snapshot.max_stale_seconds`: the revision's `max_stale_seconds`, or 0 when `NULL`.
- `Snapshot.required_capabilities`: also `managed_staleness` when `max_stale_seconds > 0`.

**Comment changes** in `control.proto`:
- `Snapshot.secrets`: "Unused until E2 (control-plane secret bundles). Nodes NACK a non-empty list with SECRETS_UNSUPPORTED. Listener and upstream TLS material is operator-mounted files named in the payload."
- `Snapshot.max_stale_seconds`: "Staleness limit of this revision, stored with it at publish time and outside payload_sha256. 0 (the default): no limit, a disconnected node keeps serving its active config. N > 0 (at least 1800): N seconds after the last message the node received from the control plane, it answers 503 config_stale and reports not ready, until a message arrives."
- `SecretMaterial`: "Reserved for E2; never sent before it."

**Descriptor pin** (C2 review A14): `python/control-plane/tests/test_proto.py` asserts the SHA-256 of `control_pb2.DESCRIPTOR.serialized_pb`, which excludes comments, against a constant. A field change fails CI until the constant is updated on purpose.

## 9. Distributor

**Plan instead of newest snapshot (K6).** `distributor/plan_cache.py` loads a `SetPlan` per set: `epoch`, the newest rollout (`id`, `version`, `state`, `cohort`), its target `SetSnapshot` and its baseline `SetSnapshot` (or none), each read from `revisions` and digest-checked as in C2. At most two documents per set are held. The plan key is `(epoch, rollout_id, rollout_version, target_generation, target_sha256)`; C2's `current_keys` (now `plan_cache.plan_keys`, returning `PlanKey`s; `load_current` is now `load_plan`) and `_reconcile` compare this key instead of `(epoch, newest generation, sha)`. `SetSnapshot.message()` sets `max_stale_seconds` from the revision.

**Per-node offers.** `SessionRegistry.offer(plan)` offers each stream `plan.desired(node_id)`; none offers nothing. Hello uses `plan_for` (C2's `snapshot_for`) → plan → desired. C2's rules stay: one in flight, newest waiting only, `is_new` on `(epoch, generation)`. `retract(plan)` cancels a stream's pending D3 retry when the retry's key differs from that node's new desired key.

**Rollout monitor** (`distributor/rollout_monitor.py`). Runs the evaluation of §4.3–§4.4 in one transaction per rollout (row lock, `plan.py` functions, state write, audit row, NOTIFY). It is called by `server.py` after each `StatusWriter.result`, `accepted` and `closed` for a cohort node, by the consumer after each pass, and by a 5 s ticker. Startup adds `UPDATE rollouts SET gate_since = NULL WHERE state IN ('canary','blocked')` after C2's `disconnect_all`.

**Status writes** (C2 §7.4) are unchanged, plus two fixes C3 picks up: `accepted` resets `compatibility` to `unknown` and `missing_capabilities` to `{}` (review N-6), and it inserts only when `(node_id, set_id)` is still registered, refusing the stream with `PERMISSION_DENIED node_not_registered` otherwise (review L1).

**Logs** (JSON lines, never a payload): `rollout_created{set_id, rollout_id, mode, state, target_generation, cohort_size}`, `rollout_state{rollout_id, from, to, reason}`, `rollout_gate{rollout_id, open}`, and C2's lines.

## 10. Node

### 10.1 Bootstrap additions

All optional; `additionalProperties: false` stays, so a C2 node refuses a bootstrap that uses them.

| Pointer | Rule |
|---|---|
| `/cache/enabled` | Boolean, default `true`. `false`: no cache files, no persisted fencing, C2's offline behaviour. |
| `/cache/directory` | Absolute, ≤ 4096 chars; default `/var/lib/gateway/managed`. |
| `/cache/startup_wait_seconds` | Integer 0–120, default 15. |
| `/files/allowed_roots` | Array of 1–16 absolute directory paths, each ≤ 4096 chars; default `[<directory of the bootstrap file>]`. Each must exist and be a directory at startup, else exit 1 `BOOTSTRAP_INVALID` with its pointer. Stored canonicalised. |
| `/health/address` | IP and port, same rules as `/telemetry/metrics_address`. Absent: no readiness endpoint. |

New startup failures: a cache directory that cannot be created, is not a directory, is owned by another user or has any group or world bit (`mode & 0o077 ≠ 0`) exits 1 `CACHE_DIRECTORY_INVALID` (pointer `/cache/directory`); an unbindable `health.address` exits 3 `HEALTH_ENDPOINT_UNAVAILABLE` (pointer `/health/address`). A missing directory is created with mode 0700 when its parent exists. `gatewayd check --managed` performs the bootstrap, identity and cache-directory checks without binding or creating anything; a `health.address`, admin socket or metrics address that cannot be bound is found only by `serve`. C3 also picks up review L4: the identity certificate, `ca_file` and the bootstrap file must have no group or world write bit (`mode & 0o022 == 0`), else `IDENTITY_INVALID` or `BOOTSTRAP_INVALID`.

### 10.2 Cache files

Two files in the cache directory, written only by the node:

| File | Body (JSON object, exact keys, unknown keys refused) | Cap |
|---|---|---|
| `snapshot.v1` | `kind: "snapshot"`, `node_id`, `deployment_set_id`, `revision{source_id, epoch (decimal string), generation, snapshot_id, payload_sha256 (hex)}`, `payload_format`, `required_capabilities[]`, `max_stale_seconds`, `minimum_runtime_version`, `runtime_version` (the writer's), `stored_at_ms`, `payload_base64` | 6,291,456 bytes |
| `contact.v1` | `kind: "contact"`, `node_id`, `source_id`, `last_contact_at_ms` | 4096 bytes |

**Format.** Line 1 is exactly `zaaf-managed-cache 1 sha256=<64 lower-case hex>\n`, the SHA-256 of every byte after that newline; the rest is the JSON body in UTF-8. The checksum detects truncation and corruption; it is not a signature (§13).

**Atomic write.** Create `<name>.tmp-<pid>` with `O_CREAT | O_EXCL | O_NOFOLLOW`, mode 0600; write; `fsync`; `rename` over `<name>`; `fsync` the directory. Leftover `*.tmp-*` files are removed at startup.

**When.**
- `snapshot.v1`: on the `managed-apply` thread, after an `Applied` outcome and before the outcome goes back to the client, so the ACK follows the write. A duplicate ACK (fencing row 6) writes nothing. A write failure does not turn the ACK into a NACK: it logs `cache_write_failed` (`error`, with the `io` kind; a file over the 6 MiB cap is refused before it is written, `io: "file too large"`, so the loader never renames a good cache away as `too_large`; a failing `contact.v1` write logs `cache_write_failed` at `warn` with `file: "contact.v1"`, once per streak), sets `managed.cache.last_write_error` and counts in `gatewayd_managed_cache_writes_total{result="error"}`.
- `contact.v1`: on a `managed-contact` thread fed with the newest contact time; written when the stored value is at least 60 s older than the newest, and once at clean shutdown. A crash can therefore lose up to 60 s of contact, which only shortens the time left after a restart.

**Load checks**, in order, each failure logging `cache_rejected{file, reason}` at `warn`:

| # | Check | Reason | File afterwards |
|---|---|---|---|
| 1 | Opened with `O_NOFOLLOW`; a regular file owned by the process user; `mode & 0o077 == 0` | `permissions` | renamed `<name>.rejected`, except when the file could not be read at all (an open error other than a symlink or "not found": no descriptors left, an I/O error, no permission on the file): it says nothing about the content, so the file is kept and the next start tries again |
| 2 | Size within the cap | `too_large` | renamed |
| 3 | Header line exact; SHA-256 matches | `checksum` | renamed |
| 4 | JSON body parses with exactly the keys above | `format` | renamed |
| 5 | `node_id` equals the identity's node id | `node_mismatch` | renamed |
| 6 | `payload_base64` decodes; its SHA-256 equals `revision.payload_sha256` | `checksum` | renamed |
| 7 | The rebuilt envelope passes `envelope::verify` (as for a control-plane snapshot) | `envelope` | kept |
| 8 | Staleness allows serving (§10.6) | `stale` | kept |

A rename replaces an earlier `<name>.rejected`. Passing checks 1–6 makes the file **intact**: its revision becomes the persisted fencing state (§10.3). Passing all eight makes it **servable**. A missing or invalid `contact.v1` is replaced by the snapshot's `stored_at_ms`, which is never later than the true last contact; a `contact.v1` whose `source_id` differs from the snapshot's is ignored the same way.

The cache holds the published document only, which C1 already treats as non-secret (§13); no private key or secret value is ever written.

### 10.3 Fencing with persisted state

`fence.rs` gains a floor F (the active revision, or after a restart the intact cache's revision) and a flag `serving` (a revision of this process is active). The C2 §6 table becomes:

| # | Condition | Result |
|---|---|---|
| 1 | No F | Accept. |
| 2a | Source differs, not serving | Accept; log `source_changed` at `warn`. The cache is no longer servable for the rest of the process (the control plane has said the node belongs to another set), and its files are replaced when this snapshot is applied. A moved node converges with one restart while the control plane is up. |
| 2b | Source differs, serving | NACK `SOURCE_CHANGED` (C2). |
| 3 | Lower epoch | NACK `EPOCH_STALE`. |
| 4 | Higher epoch | Accept. |
| 5 | Same epoch, lower generation | NACK `GENERATION_STALE`. |
| 6a | Same epoch and generation, same sha, serving | Duplicate: ACK, no re-apply (C2). |
| 6b | Same, not serving | Accept: the persisted revision is applied, then ACKed. |
| 7 | Same epoch and generation, other sha | NACK `GENERATION_CONFLICT` plus the `generation_conflict` event. |
| 8 | Same epoch, higher generation | Accept. |

So a restore that lost revisions, without a fence, is refused after a node restart as it is while the node runs (closes C2 §13 "in-memory fencing state"). A cache-write failure leaves F at the previous ACKed revision; that only matters for offline restarts.

### 10.4 Startup

C2 §3.3 steps 1–3 are kept. Then:
1. **Load the cache** (§10.2) before the client starts. F fences from the first snapshot on, but `Hello.active_revision` reports only a revision this process serves, so `/nodes` never shows an unserved revision as active.
2. **Wait** up to `startup_wait_seconds` for the first snapshot to **arrive** from the control plane. A snapshot that arrives in time goes through the first-snapshot path (C2 §3.3 step 5) and, when applied, is served, cached and ACKed.
3. **Use the cache** when (a) the wait ends with no snapshot received, or (b) a control-plane snapshot from the cache's own source is NACKed with a permanent code before anything serves (for example `GENERATION_STALE` after a restore). A NACK with only temporary codes keeps the node waiting until the deadline; a snapshot from another source (row 2a) rules the cache out. The servable cached snapshot is applied through the same first-snapshot path on the `managed-apply` thread, so it is serialised with control-plane snapshots. No ACK is sent for it. On success `managed.state` is `active_from_cache` and `serving` is set. If a stream is open, the client then closes it and reconnects at once (as after SIGHUP, backoff reset), so the new Hello reports the revision it serves; the control plane's resend is then ACKed as a duplicate, or a newer revision goes through the V6 reload path, and the state becomes `active`.
4. **Cache failure.** A cache that is absent, not servable, or whose apply fails (for example `TLS_UNAVAILABLE` for a missing key file) leaves the node as C2 left it: no listener, `no_snapshot`, waiting for the control plane. The failure is logged `cache_apply_failed{error_codes}` and shown in `managed.cache.last_load`. SIGHUP, which in managed mode already re-reads the identity and reconnects, also retries the cache while nothing serves.

`startup_wait_seconds: 0` applies the cache at once. The runbook warns that a listener change then needs a second restart while the control plane is up, because the cache binds the old listeners first (K5). The same holds when the control plane answers only after the wait.

### 10.5 First-snapshot prepare deadline (review N-2)

The first-snapshot prepare (`serve::prepare_first` and the steps before it in `ManagedApply::prepare_first`) runs on a `first-prepare` thread with the same 30 s deadline as V6's `prepare_with_deadline`, for control-plane and cached snapshots alike. On timeout the snapshot is NACKed `PREPARE_TIMEOUT` (temporary, so the distributor retries it), or logged `cache_apply_failed{PREPARE_TIMEOUT}` for the cache, and the thread is left to finish. While it still runs, another first snapshot answers `RELOAD_BUSY` (temporary) instead of starting a second prepare that would race for the probe sockets. Worst-case first apply stays 30 s + 5 s JWKS + 35 s listener readiness, inside the distributor's 120 s apply timeout.

### 10.6 Staleness

**Anchor.** Every `ControlMessage` received on a stream whose Hello was answered sets `last_contact` (monotonic in process; wall time to `contact.v1`). After a restart, `last_contact` is `contact.v1` (or the snapshot's `stored_at_ms`); a persisted time in the future is clamped to now and logged `cache_clock_skew`.
**Limit.** L = the serving revision's `max_stale_seconds`; 0 means none. A newly applied revision applies its own L to the current anchor.
**Expiry.** When `now − last_contact ≥ L`: the serve gate closes and every new request gets 503 `{"code":"config_stale","request_id":…}` before route selection (logged like other gateway responses); readiness reports `snapshot_stale`; the event `config_stale` (`warn`, with `last_contact_at_ms`, `max_stale_seconds`) is written once. Upgraded WebSocket and other running streams are not cut. The next control-plane message reopens the gate and logs `config_fresh`.
**At startup**, a cache whose age is already ≥ L is not servable (§10.2 check 8): the node binds no listener and keeps its fencing state.
**Clock.** `clock.rs` gives wall and monotonic time behind a trait; `staleness.rs` computes deadlines from it; `serve_gate.rs` holds the deadline as an atomic on the process monotonic clock, so a per-request check is one load and compare. Unit tests inject the clock. `gatewayd` has no test-clock hook.

**Credentials keep their own rules** (owner decision 5):
- **JWKS.** Each JWT policy's `max_stale_seconds` applies as today; the node fetches its JWKS from the IdP directly, so a control-plane outage alone does not age it.
- **Listener and upstream TLS files.** No enforcement. Expiry is exposed only as `gatewayd_listener_certificate_not_after_seconds{listener}` (Unix seconds, read once from the first generation's listener certificate files when the listeners are bound, standalone too; listener TLS material is read only at startup, so changing it needs a restart).
- **Node identity.** Expiry affects reconnection only (C2 §3.2); traffic is unaffected. Gauge `gatewayd_managed_identity_not_after_seconds`.

### 10.7 Readiness and the readiness endpoint

Readiness reasons, a closed set: `no_snapshot`, `listeners_not_accepting`, `snapshot_stale`, `shutting_down`, in that order. Losing the control plane changes readiness only through `snapshot_stale`, so only for a set that opted into a limit (K8).

With `health.address` set, the node serves plain HTTP/1.1 `GET /health/ready` and `GET /health/live` there, with the same status codes and bodies as the admin socket; other paths 404, other methods 405. It is bound at startup with the admin socket and metrics, so a load balancer or DNS health check sees 503 before the first snapshot. It uses the metrics endpoint's one-thread server and its 2 s per-connection deadline (request and reply) and its bounded drain of up to 2 s. It exposes nothing beyond readiness and reasons.

The guarantees: no traffic listener before a snapshot is active; never a partial listener set; never a placeholder or self-signed certificate (a listener whose key or certificate is missing fails prepare, so no listener at all is bound); a stale node answers 503.

### 10.8 Allowed roots (`paths.rs`, closes L3)

In managed mode, after compiling a snapshot (control plane or cache) and before prepare, each of these paths is checked: `/spec/plugin_root` (resolved against the bootstrap directory when relative), `/spec/listeners/*/tls/certificate_file`, `/spec/listeners/*/tls/private_key_file`, `/spec/backends/*/tls/ca_file`.
1. **Lexical**: normalise `.` and `..` without touching the disk; the result must lie inside a root (component-wise prefix).
2. **Canonical**: if the path exists, its canonical path (symlinks resolved) must also lie inside a root.
3. **Denied always**: the identity certificate, key and CA files, the bootstrap file, and anything inside the cache directory.

A failure NACKs `PATH_NOT_ALLOWED` with the field's pointer (one error per path). A path that does not exist passes here and fails later with its prepare code (`TLS_UNAVAILABLE`, `PLUGIN_UNAVAILABLE`). Swapping a symlink between check and use needs write access inside a root, which already gives control of the node. Standalone mode is unchanged.

### 10.9 Status, metrics and logs

**`/v1/status` `managed`** gains:
- `state`: `waiting_for_snapshot`, `active` or `active_from_cache`;
- `staleness{max_stale_seconds, last_contact_at_ms, stale_at_ms | null, stale}`;
- `cache{enabled, directory, stored{generation, stored_at_ms} | null, last_write_at_ms, last_write_error, last_load{at_ms, result: "servable" | "intact" | "rejected" | "absent", reason}}`;
- `startup{wait_seconds, source: "control_plane" | "cache" | null}`;
- `health_address` (`null` when unset).

The capability list gains `managed_staleness` (18 names: the 17 of E1b, namely C2's 13 plus `client_ip`, `ip_access`, `cors` and `route_filters`, plus `managed_staleness`; the order is `…, managed, client_ip, ip_access, cors, route_filters, managed_staleness`).

**Metrics** (new):
- `gatewayd_managed_stale` (0/1)
- `gatewayd_managed_last_contact_age_seconds`
- `gatewayd_managed_max_stale_seconds` (0 = none)
- `gatewayd_managed_serving_from_cache` (0/1)
- `gatewayd_managed_cache_writes_total{result="ok|error"}`
- `gatewayd_listener_certificate_not_after_seconds{listener}`
- `gatewayd_managed_identity_not_after_seconds`

**Events** (new):
- `cache_written` (`debug`), `cache_write_failed`, `cache_loaded{generation, stored_at_ms}`, `cache_rejected{file, reason}`, `cache_applied`, `cache_apply_failed{error_codes}`, `cache_clock_skew`;
- `startup_wait_expired`, `source_changed`;
- `config_stale`, `config_fresh`;
- `health_listening{address}`.

None carries a payload, a path inside the payload, a key or a certificate.

**Bundled C2 fixes:**
- Review A11/N-7: `attempted_snapshot_id` is cut to 128 characters, and trailing NACK errors are dropped until the encoded `ApplyResult` fits the 256 KiB cap.
- Review A20: `Reloader::reload()` on a managed reloader returns `Internal` instead of running the empty loader.

## 11. `node_status`, `converged` and the inventory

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

## 12. Error codes

| Where | New codes |
|---|---|
| Admin API problems | 404 `rollout_not_found`; 409 `rollout_not_open`; 422 `revision_invalid` (rollback content fails validation, with `errors[]`). Reused: 404 `revision_not_found`, 409 `no_changes`, 409 `not_validated`, 412 `generation_conflict`, 412 `version_conflict` (draft, rollout, policy), 428 `precondition_required`, 403 `forbidden`, 503 `set_busy`, 503 `validator_busy`. |
| NACK (`ApplyError.code`) | `PATH_NOT_ALLOWED`. `CAPABILITY_MISSING` now also covers `managed_staleness`. |
| Traffic response | 503 `config_stale`. |
| Readiness reason | `snapshot_stale`. |
| Startup | exit 1 `CACHE_DIRECTORY_INVALID`; exit 3 `HEALTH_ENDPOINT_UNAVAILABLE`; exit 1 `BOOTSTRAP_INVALID` for new bootstrap fields. |
| Rollout `halt_reason` | Node NACK codes, `CAPABILITY_MISSING` for an incompatible cohort node, `COHORT_LOST` and `MANUAL_HALT` (both with `node_id` null). |

## 13. Threat model

| Threat | Control in C3 | Residual |
|---|---|---|
| A publisher points node-local paths at arbitrary files, including Lua under `plugin_root` (L3). | `files.allowed_roots`, denied identity, bootstrap and cache paths, symlink-aware check (§10.8). | A publisher can still choose any file inside the roots; the operator decides what the roots hold. |
| A publisher skips the canary. | `immediate` needs admin; forced promotion needs admin; both audited. Rollback (admin) only republishes content that was published before and passes current validation. | Rollback to old content with a since-fixed flaw is an admin's power, audited. |
| A compromised or faulty canary node ACKs a bad config so that it auto-promotes, or NACKs to stall rollouts. | The canary is a safety net against mistakes, not a security boundary: ACKs are node-asserted (as in C2). Manual halt, forced promotion and unflagging bound the damage; every transition is audited. | Accepted and documented. |
| A partitioned node serves a route that was removed for security reasons. | Opt-in staleness limit per set (floor 30 min); inventory `stale_after`; runbook guidance. | Default is unbounded by owner decision; running streams are not cut. |
| Cache tampering or corruption. | Files 0600 in a 0700 directory owned by the process user, `O_NOFOLLOW`, ownership and mode checks, SHA-256 integrity, payload digest, envelope re-verification, corrupt files set aside. | The SHA-256 detects accidents, not forgery: anyone who can write the cache directory already controls the node. No snapshot signature (review I1, deferred). |
| Secrets at rest in the cache. | No secret values exist in snapshots (owner decision 3): the native schema has no secret-valued field, and TLS material and JWKS are referenced by path or URL. The no-secrets test covers the cache directory (NFR-08). | Operator-written plugin configuration could embed a token; the cache protects it like the standalone config file (0600). |
| Replay of old revisions after a node restart. | Persisted fencing floor (§10.3). | A failed cache write leaves an older floor. |
| Readiness endpoint abuse. | Read-only, no details beyond reasons, one thread with a 2 s budget for the request and reply plus a drain of up to 2 s, operator-chosen bind. | A flood can make health checks fail and the LB drop the node; the runbook says to restrict it to the LB's network. |
| Clock manipulation on the node. | Monotonic clock in process; future persisted times clamped. | Changing the wall clock across a restart needs root on the node. |
| Registration squatting. | C2 OD1: registration is global-admin only. Certificate pinning is deferred (§14). | A stolen node certificate works until it expires (C2 §13); keep certificates short-lived. |

## 14. C2 review items targeted at C3

| Item | Disposition |
|---|---|
| N-2 (A33): first-snapshot prepare unbounded | **Taken**, §10.5. |
| OD1(c): certificate pinning at registration | **Deferred to E9.** OD1(a) already removes cross-set squatting. Pinning an SPKI hash forces a registry update on every rotation, which, with the ≤ 30-day certificates C2 recommends, doubles operator work without automated enrollment. E9 brings automated enrollment and revocation (plan: "certificate enrollment … revoke"), where pinning, a serial deny-list (I2) and EKU checks (I3) belong together. |
| OD4 / L3: unconfined snapshot paths | **Taken**, §10.8. |
| A1 / L1: moved node gets the old set's snapshot for up to 60 s | **Taken**, §9 (conditional accept). |
| A3 / L4: only the key file's mode is checked | **Taken**, §10.1. |
| A4 / L5: fan-out memory | **Deferred to E9**: it needs E9's 1000-node reconnect load suite; C3 holds at most two documents per set. |
| A5 / L6: unhashed integration requirements in CI | **Taken**, §17. |
| A6 / I1: no snapshot signature; least-privilege distributor DB role | **Deferred**: signing needs a publisher key store (E2); the role split belongs with E9's CP HA. Recorded in §13. |
| A7 / I2: no per-certificate revocation | **Deferred to E9**, with pinning. |
| A8 / I3: no EKU check | Runbook says to use separate CAs for nodes and the distributor (§18); the code check is **deferred to E9** with pinning. |
| A11 / I6, N-7: unbounded `attempted_snapshot_id`, encoded-size overflow | **Taken**, §10.9. |
| A14 / I9: no machine check that proto changes are comment-only | **Taken**, §8. |
| A16: SAN vectors not shared between Rust and Python | **Deferred to E9** (identity hardening batch). |
| A18: `semver()` rejects a pre-release version | **Deferred to H1**: C3 sends no `minimum_runtime_version`; it must be fixed before the first `-rc`. |
| A20: `reload()` on a managed reloader | **Taken**, §10.9. |
| A21: panic after publish reports `INTERNAL` | **Deferred.** In C3 such a NACK on a canary halts the rollout, which is the safe outcome; the runbook covers a halt whose node shows the target active. |
| A23: multi-fault precedence tests | **Taken** with the new fencing rows (§16). |
| A24: untested `NotReady`, `ShuttingDown`, panic outcomes | **Taken for the first-snapshot path** C3 changes; the rest deferred. |
| A25, A26: client restart-step panics, SIGHUP during restart wait | **Deferred to E9** (client robustness); C3 does not touch that path. |
| A35 / N-6: stale compatibility after reconnect | **Taken**, §9. |

## 15. What changes in C2 code

| C2 behaviour or file | C3 change |
|---|---|
| Newest snapshot to every node (C2 §5.2 step 3, §7.3, §10) | Each node's desired revision (§9); `snapshots.py` → `plan_cache.py`; reconcile key. |
| `converged` and `/nodes` (C2 §9) | Per-node desired, new fields (§11). |
| Fencing state in memory (C2 §6) | Persisted floor; rows 2a and 6b (§10.3). |
| Startup (C2 §3.3) | Cache load, wait, cache fallback, first-prepare deadline (§10.4, §10.5). |
| Readiness closed set (C2 §3.6) | Adds `snapshot_stale` (§10.7). |
| `max_stale_seconds` always 0 (C2 §5.1) | The revision's value; enforced (§10.6). |
| Bootstrap schema (C2 §3.1) | `cache`, `files`, `health` (§10.1); stricter file modes (L4). |
| Capability list, 13 names | 18 with `client_ip`, `ip_access` and `cors` (E1a), `route_filters` (E1b) and `managed_staleness`. |
| `node_status.accepted` | Resets compatibility; conditional on registration. |
| Distributor startup (C2 §7.1) | Also clears `gate_since`. |
| `audit.py` `DETAIL_KEYS` | New keys (§7.4). |
| `publish.py` | Rollout creation, `immediate` RBAC, rollback route. |
| `nodes.py` | `canary` on registrations; `/nodes` extensions. |
| `docs/OPERATIONS.md` §Managed mode, READMEs | Cache, wait, staleness, readiness endpoint, rollout and rollback; "no time limit" and "held in memory only" sentences replaced. |

## 16. Testing

Fixtures as C2 §11: PostgreSQL 17 from `initdb` (or `GATEWAY_CONTROL_TEST_DSN`), the fake OIDC issuer, the runtime test CA, a real `gatewayd` (missing binary fails the run), `fake_control_plane.py` for node-side cases. Each route returns a revision marker so traffic shows which generation a node serves. E2E bootstraps set `cache.directory` to a temporary 0700 directory, `startup_wait_seconds: 2` except where the default is the subject, and `health.address` on a free loopback port.

### 16.1 Plan checkbox 1: canary NACK stops; unready nodes take no traffic (`tests/integration/test_rollout.py`)

Three real nodes (one canary, two default), set soak 3 s unless stated.
- Publish valid content: the canary serves the new marker, the defaults the old one; after the soak, all serve it. Promotion arrives no earlier than the soak and no later than soak + 5 s + 2 s after the canary's ACK. Audit `rollout.promote` by `system:distributor`.
- Canary disconnect during the soak (soak 10 s; SIGHUP the canary): the promotion waits for a full soak after its new ACK.
- Permanent canary NACK (a backend `ca_file` present on the defaults but missing on the canary): rollout `halted`; the defaults' `last_sent_generation` never moves and their traffic keeps the old marker; audit `rollout.halt` by `system:distributor` with the code.
- Temporary NACK (a fake node as canary answering `RELOAD_BUSY` twice): resent after 1 s and 2 s; state stays `canary`; promotion follows.
- Listener change: the canary NACKs `RESTART_REQUIRED` → `blocked`; restarting the canary (CP up) → it ACKs → `canary` → promoted; the defaults then NACK `RESTART_REQUIRED` as in C2.
- Forced promotion of a halted rollout: publisher 403, admin 200 with `forced` audited; stale `If-Match` 412.
- Manual halt during the soak: no promotion.
- `immediate`: publisher 403; admin 201, every node receives it at once.
- Supersede: a publish during an open canary supersedes it; the defaults never receive the superseded generation; an unflagged former cohort node still receives the new target (inheritance).
- First publish on a fresh set with a canary: the defaults refuse TCP connections on the traffic port, and their admin socket and readiness endpoint answer 503 `no_snapshot`, until promotion; then both bind and turn ready.
- A node registered during the canary receives the baseline. A set with no canary node rolls out at once.
- `/nodes`: `desired`, `cohort`, `canary`, `converged`, `generations[]` during and after the canary; `/rollouts/{id}` cohort results and counts.

Unit and API tests (`python/control-plane/tests/test_plan.py`, `test_rollouts.py`, `test_set_policy.py`, extended `test_nodes.py`, `test_publication.py`, `test_distributor.py`, `test_outbox_consumer.py`, `test_migrations.py`):
- the resolver and cohort table, including inheritance and registration changes;
- every legal and illegal transition (Python and the trigger);
- gate and soak with an injected clock at 299 s and 300 s, and the reset on disconnect, fence and distributor restart; a cohort with no registered member left halts `COHORT_LOST` instead of promoting (pure `plan.evaluate` test and a monitor test), while a set without canary nodes is unaffected;
- NACK classification (temporary, `RESTART_REQUIRED`-only, mixed, permanent, incompatible);
- RBAC for each endpoint and role; audit rows and the detail allow-list; ETag and 412/428 on promote, halt and policy;
- migration 0003 fresh and over 0002 data (backfill, triggers);
- plan reconcile and per-node offers, including retract of a D3 retry;
- the conditional accept (L1) and the compatibility reset (N-6); the descriptor pin (§8).

### 16.2 Plan checkbox 2: 30-minute outage, routes and credentials separately (`test_cp_outage.py`, `test_cp_outage_30min.py`)

**Routes.**
- Stop the distributor, the Admin API and PostgreSQL. A node with no limit keeps serving; readiness unchanged; `managed_connected` 0; `staleness.stale` false.
- Limit expiry in process: Rust component test with an injected `Clock` over `staleness.rs` and `serve_gate.rs`: serving at L − 1 ms, 503 `config_stale` and `snapshot_stale` at L, reopened by a message.
- Real binary, crafted cache (helper `managed_cache.py` rewrites `contact.v1` with a valid header): a node whose revision has L = 1800 is restarted with the control plane down and `last_contact = now − 1790 s`. It serves from the cache, then within 10–15 s answers 503 `config_stale` and reports `snapshot_stale`. Restarting the control plane makes it fresh again within the reconnect backoff bound. With `last_contact = now − 1801 s` the cache is not servable: no listener, `last_load.reason = "stale"`; its revision still fences (a fake control plane replaying an older generation gets `GENERATION_STALE`).
- A node of a C2-capability fake (no `managed_staleness`) is `incompatible` for a revision with a limit.

**Credentials.**
- Control plane down, JWKS server up, JWT policy `refresh_seconds: 1`, `max_stale_seconds: 3`: JWT routes keep working past 3 s, because refreshes go to the IdP.
- Control plane up, JWKS server down: JWT routes fail closed (503 `jwks_unavailable` per V4) after 3 s while static routes on the same node keep serving.
- Both down: both behaviours at once, independently.
- Node identity expiring during the outage (certificate valid for 20 s): traffic continues; after new files, SIGHUP and the control plane's return the node reconnects.

**Nightly, real time** (`test_cp_outage_30min.py`): node A (no limit) and node B (L = 1800) in two sets, plus a JWT route on A with its JWKS server up. The control plane is stopped for 30 min 30 s; traffic is sampled on every route every 5 s. A: zero gateway errors throughout and ready. B: zero errors until 1790 s after its last contact, 503 `config_stale` from 1800 s + 15 s at the latest. The JWT route keeps working. After the restart both converge. The raw timeline (timestamps, status codes, readiness, events) is uploaded as an artifact, which is C3's part of NFR-13.

### 16.3 Plan checkbox 3: restart with the CP down, with and without mounted secrets (`test_secret_bootstrap.py`)

| Case | Expected |
|---|---|
| Cache present, listener TLS files mounted | Ready from cache after the wait; `active_from_cache`; HTTPS handshake with the real certificate; after the control plane returns, a duplicate ACK with no re-apply (`reload_total` unchanged) and `state: active`. |
| Default wait | With the default 15 s, the cache is applied no earlier than 15 s after start. |
| Cache present, listener key file missing | No socket on the traffic port; readiness 503 `no_snapshot`; `last_load.result = "servable"` and `cache_apply_failed{TLS_UNAVAILABLE}`; no handshake possible. Restore the file, SIGHUP → ready. |
| HTTP-only config, no TLS files | Ready from cache. |
| Upstream `ca_file` missing | No listener; `cache_apply_failed`. |
| No cache | `no_snapshot`, no listener (C2). |
| Corrupt cache: bad header sha, truncated body, wrong `node_id`, mode 0644, a symlink | Not servable, reason as in §10.2, file renamed `.rejected`; not ready. |
| Cache directory mode 0755 | Exit 1 `CACHE_DIRECTORY_INVALID`. |
| Identity files missing | Exit 3 `IDENTITY_UNAVAILABLE` (C2). |
| CP up after restart, listener change pending | The control-plane snapshot is first; the new listeners bind; the cache is not used. |
| Persisted fencing | After a restart with the control plane up, a fake control plane replaying an older generation gets `GENERATION_STALE` and the node serves the cache. |
| Moved node | Restarted with the control plane up and a snapshot from another set: accepted (row 2a) and cached in place of the old set's files. If that snapshot fails, the node does not fall back to the old set's cache. |
| `PATH_NOT_ALLOWED` | A key path outside the roots, a `..` escape, a symlink out of a root, and the identity key as a listener key: each NACKed with its pointer. |
| First-prepare deadline | A FIFO `ca_file` holds the first prepare: `PREPARE_TIMEOUT` after 30 s, `RELOAD_BUSY` while held, ACK after release. |
| No secrets on disk | The cache directory never holds private key bytes or the C1 canary. |

Rust unit tests: every fencing row including 2a/2b/6a/6b and multi-fault precedence (A23); every cache load check, including a leftover temp file and an interrupted write; atomic write; `paths.rs` (lexical, canonical, denied); bootstrap schema; first-prepare deadline with a short injected deadline; status JSON.

### 16.4 Plan checkbox 4: rollback as a new generation (`test_rollout.py`, `python/control-plane/tests/test_rollback.py`)

- Publish g1, g2, g3 (soak 0), roll back to 1: g4 with g1's `content_sha256`, `kind: rollback`, `rollback_of: 1`; every node applies g4 at once, even with a halted canary open (it becomes `superseded`); generations stay gapless.
- Audit `revision.rollback` with `rollback_of: 1`, `rollout_id` and `superseded_rollout_id`.
- The draft is untouched and `draft_differs` is true; with `reset_draft` and the right `draft_version` the draft holds g1's content; a stale `draft_version` gives 412 and nothing changes.
- Rollback or publish of content equal to the current: 409 `no_changes` when the policy limit equals the newest revision's; with a different limit (set, changed, cleared with `PUT policy null`) it succeeds as a new generation with the new limit (a rollback revision with `rollback_of` set; a publish with the normal rollout, draft and outbox behaviour).
- Stale `If-Match`: 412. Publisher and editor: 403 with `required_role: "admin"`, nothing changed. Unknown generation: 404.
- Content that the running validator rejects (a fake validator in the API test): 422 `revision_invalid` with errors and an `invalid` audit row; a rollback whose content was never validated with the running version runs the validator once and records the row.
- The new revision carries the current policy's limit, not g1's.
- Then the full E2E run and the breakpoint commit `feat: harden managed rollout and offline behavior`.

### 16.5 Cross-cutting

- **No secrets (NFR-08)**: the C1 canary and a node private key never appear in distributor logs, node stderr, `/v1/status`, `/nodes`, `/rollouts`, `node_status`, `rollouts`, `audit_log` or the cache directory.
- **Requirement coverage.** The table below maps requirements to tests:

| Requirement | Tests |
|---|---|
| FR-15 (rollout status, rollback) | 16.1, 16.4 |
| FR-16 (structured NACK) | `PATH_NOT_ALLOWED`, `CAPABILITY_MISSING` cases |
| FR-17 (inventory, freshness, restart) | 16.1 `/nodes`, 16.2, 16.3 |
| FR-18 (enrollment, audit) | canary flag RBAC and audit |
| FR-40 (runbook guide) | §18 curl examples |
| FR-42 (canary and partial ACK primitive for E7) | 16.1 |
| FR-46 (not ready before snapshot; stale reject; readiness endpoint) | 16.1, 16.2, 16.3 |
| FR-47 (secret bootstrap tested) | 16.3 |
| NFR-05 | 16.2 |
| NFR-08 | no-secrets |
| NFR-13 (C3 part) | nightly timeline |

## 17. CI

- **`control-plane.yml`**: runs `test_rollout.py`, `test_cp_outage.py` and `test_secret_bootstrap.py` after C2's two files; `deploy/vm/**` joins its paths.
- **`rust.yml` and `package.yml`**: add `--ignore` for those three files and `test_cp_outage_30min.py`. Each test runs in exactly one workflow, none is skipped.
- **`nightly.yml`** (new): `schedule` (daily, 02:00 UTC) and `workflow_dispatch`. It builds `gatewayd` (release), sets up PostgreSQL 17 as `control-plane.yml` does, runs `test_cp_outage_30min.py` with a 45-minute job timeout, and uploads the timeline and logs. Same hardening: pinned actions, `contents: read`, `persist-credentials: false`.
- **Review A5**: `tests/integration/requirements.txt` gains a hash-pinned lock installed with `--require-hashes` in every workflow that installs it.
- The proto descriptor pin runs in the Python suite.

## 18. Runbook outline: `docs/runbooks/managed.md`

1. **Scope and prerequisites**: Admin API, distributor, PostgreSQL 17, operator CA (separate CAs for nodes and the distributor, review I3), node certificates of at most 30 days.
2. **Install a managed node**: `deploy/vm/gatewayd-managed.service` (`ExecStart … serve --managed`, `ExecStartPre … check --managed`, `ExecReload=/bin/kill -HUP $MAINPID`, `StateDirectory=gateway`); bootstrap example with `cache`, `files.allowed_roots`, `health.address`; mounting listener and upstream TLS files inside the roots; directory modes.
3. **Register and mark canaries**: global admin registration, `canary` flag by the set admin, choosing canary nodes (one per failure domain).
4. **Publish and watch a rollout**: policy (soak, limit), publish, `/rollouts/{id}`, `/nodes`, what automatic promotion waits for; manual halt; emergency `immediate` (admin).
5. **Handle a halted or blocked rollout**: read `halt_reason` and the node's `last_result`; fix and republish, roll back, or force-promote; `blocked`: restart cohort nodes one at a time with the control plane up, then the others after promotion.
6. **Roll back**: choose a generation from `/revisions`, `If-Match`, `reset_draft`, `revision_invalid` handling (edit the draft or choose another generation).
7. **Control-plane outage**: what keeps working, the staleness policy, JWKS freshness, metrics and alert examples (`gatewayd_managed_last_contact_age_seconds`, `gatewayd_managed_stale`, certificate expiry gauges).
8. **Restart a node during an outage**: the 15 s wait, `active_from_cache`, the TLS files that must be mounted, a stale cache, SIGHUP to retry the cache; the listener-change caveat.
9. **Rotate certificates**: node identity (replace, SIGHUP); listener certificates (replace files, restart); expiry gauges.
10. **Move a node to another set**: `DELETE`, `POST`, restart with the control plane up (the old cache is discarded automatically).
11. **Database restore and fence**: why nodes refuse lower generations even after a restart, and the fence procedure.
12. **Inspect, clear or recover the cache**: file locations, `.rejected` files, stop–remove–start.
13. **Load balancer and DNS health checks**: `health.address`, restricting it to the LB network, expected codes.
14. **Troubleshooting**: symptom → check → action (no listener, 503 `config_stale`, `PATH_NOT_ALLOWED`, `incompatible`, rollout stuck in `canary` with a disconnected cohort node).
15. **curl examples** for every endpoint above (FR-40).

## 19. Documentation changes made with C3

- **`docs/TECHNICAL_DESIGN.md` §8** (last paragraph), replaced by: "Metadata snapshot disk mencakup schema/generation/hash. Secret lokal memakai file credential yang dibatasi. Managed mode v0.2 (C3) tidak mengirim secret lewat control plane: listener dan upstream TLS memakai file yang di-mount operator, dan path-nya harus berada di `files.allowed_roots` bootstrap; secret bundle dari CP adalah E2. Disk cache node menyimpan snapshot terakhir yang di-ACK beserta state fencing, tanpa private key, untuk offline restart. Cold restart tanpa file TLS yang di-mount tidak ready dan tidak membuka listener apa pun."
- **TD §11**:
  - The TTL sentence becomes: "CP outage secara default tidak membatasi static route: node tetap menyajikan config aktif tanpa batas waktu. Deployment set dapat memilih batas staleness minimal 1800 detik yang disimpan pada revision; jamnya dihitung sejak pesan terakhir yang diterima dari CP, dan sesudah batas node menjawab 503 `config_stale` dan tidak ready. Freshness JWT/secret tetap terpisah."
  - The envelope sentence: secret bundles are "dicadangkan untuk E2".
- **TD §10**: publish "returns 201 + revision dan objek rollout"; the nodes line points to `/api/v1/deployment-sets/{id}/nodes`.
- **TD §22**: "source lease freshness" becomes "freshness snapshot bila deployment set memilih batas staleness".
- **`docs/IMPLEMENTATION_PLAN.md`**:
  - C3 Files: `publish.py` in place of `publication.py`;
  - C3 checkbox 3 reads "mounted secret bootstrap (identity dan file TLS)";
  - E2 gains "CP secret bundle (dipindah dari C3)";
  - E9 states "rolling update binary di belakang LB; config canary adalah C3";
  - U4 gains the fleet-wide nodes view.
- **Proto comments** (§8). **`docs/OPERATIONS.md`** §Managed mode and Known limitations; `README.md`; `python/control-plane/README.md` (rollouts, rollback, policy, nodes view); `docs/PROJECT_STRUCTURE.md` (§3); `docs/DOCUMENTATION_CHANGELOG.md`.

## 20. Delivery

The scope is too large for one plan: a migration, five new API surfaces, a distributor rework, and a node-side cache, fencing, startup, staleness, readiness and path-confinement change, with three E2E files and a nightly workflow. **Recommendation: two plans and two PRs, C3a then C3b**, both started after C2 merges into `main` (another agent is still committing C2 fixes, so this branch is rebased first).

| PR | Content | Tests | Ends with |
|---|---|---|---|
| **C3a: rollout and rollback** (control plane) | Migration 0003; `plan.py`; rollouts, policy, rollback and the `immediate` RBAC; `canary` registrations; `/nodes` and `/rollouts`; distributor plan, per-node offers and the rollout monitor; `max_stale_seconds` on revisions and snapshots with `managed_staleness`; proto comments and descriptor pin; C2 fixes L1, N-6. | Python suite; `test_rollout.py` (all of 16.1 except the readiness-endpoint assertions, and 16.4). | `python/control-plane/README.md`, TD §10, plan wording (K10, K11). |
| **C3b: offline and staleness** (node) | Bootstrap additions; `cache.rs`, `clock.rs`, `staleness.rs`, `paths.rs`, `serve_gate.rs`; persisted fencing; startup wait and cache fallback; first-prepare deadline; readiness endpoint; metrics, status and events; C2 fixes L3, L4, N-7, A20; managed unit; nightly workflow; requirements lock. | Rust units; `test_cp_outage.py`, `test_cp_outage_30min.py`, `test_secret_bootstrap.py`; the readiness-endpoint assertions added to `test_rollout.py`. | `docs/runbooks/managed.md`, OPERATIONS, TD §8/§11/§22, the breakpoint `feat: harden managed rollout and offline behavior`. |

C3b's node work can start in parallel with C3a against `fake_control_plane.py`; its real-control-plane staleness tests need C3a's revision limit, so C3b merges second. Between the two merges a set that turns on a limit shows every node `incompatible` (no `managed_staleness` yet), which is the safe outcome.

**C3a definition-of-done notes (recorded at the C3a breakpoint, 2026-12-16).**
- Verification of C3a is local: GitHub Actions is blocked by billing and nothing is pushed.
- The C3a end-to-end tests (`tests/integration/test_rollout.py`) use fake canary nodes only; a real `gatewayd` is always a default node. A real `gatewayd` as canary (its real missing-`ca_file` NACK, `RESTART_REQUIRED`, a SIGHUP reload) is not covered end to end.
- C3b owns the health endpoint and its test assertions, `snapshot_stale`, the cache-directory check (§16.5), `test_cp_outage.py`, `test_secret_bootstrap.py` and the nightly workflow.
- The exclusion of `managed_staleness` in `tests/integration/test_distribution.py` (the `set(NAMES) - {"managed_staleness"}` assertion, near line 231) was removed in C3b Task 15, once `gatewayd` lists the capability.
- Between the two merges, setting a policy `max_stale_seconds` made every real `gatewayd` node `incompatible` with the next revision (a C2 node does not list `managed_staleness`). With C3b merged every node lists it, and only a C2 (or older) node is `incompatible` for a revision with a limit.
- Rolling upgrade order: apply migration 0003, then restart all API instances before relying on rollouts; an old API instance writing a revision without a rollout row leaves its outbox row undelivered and re-fanned on every pass.

## 21. Out of scope and risks

**Out of scope.**
- Control-plane secret bundles, API credentials and a secret store (E2).
- Load-balancer integration and rolling updates of the binary, distributor HA and leader election, certificate pinning, revocation and EKU checks (E9).
- Fleet-wide `/nodes` (U4); managed console screens (U3-managed, U4); environments and promotion (E7, which reuses this rollout primitive).
- Metric-based canary verdicts and percentage waves (they need a node metrics pipeline).
- Hot listener changes (V6 follow-up); snapshot signing.

**Risks.**

| # | Risk | Mitigation |
|---|---|---|
| R1 | "ACKed and connected" is weak evidence; a valid config that breaks traffic auto-promotes after the soak. | Soak per set (raise it for sensitive sets); manual halt; runbook: watch canary traffic during the soak. Metric-based gates later. |
| R2 | No limit by default: a partitioned node can serve removed routes indefinitely. | Opt-in limit; `stale_after` in the inventory; runbook guidance. |
| R3 | Per-node desired state adds distributor complexity. | `plan.py` is pure and table-tested; node fencing stays the last line. |
| R4 | A halted rollout leaves the fleet mixed for long. | `generations[]`, the open rollout in `/nodes`, runbook section 5. |
| R5 | The startup wait delays an offline restart by 15 s; a control plane slower than the wait re-creates the listener-change trap. | Configurable 0–120 s; documented. |
| R6 | The cache is only as safe as the cache directory's permissions. | Ownership and mode checks, refuse to start on an unsafe directory. |
| R7 | Rollback refused when old content fails current validation, when it is most needed. | Runbook: choose another generation or fix the draft; validation is the same gate as publish. |
| R8 | The single distributor stays a point of failure for rollouts (not traffic). | E9. |
| R9 | No central certificate rotation in v0.2. | File rotation runbook; expiry gauges. |

**Verify before coding:**
- PostgreSQL 17 accepts the partial unique index together with the transition trigger in one migration;
- `ALTER TABLE revisions ADD COLUMN … DEFAULT` does not fire the C1 append-only row trigger (expected: a fast default touches no row);
- grpcio keepalive (C2 OD2) leaves the 10 s heartbeat as the anchor the node sees;
- `O_NOFOLLOW` plus `fstat` ownership checks behave the same on Linux and macOS for the local test runs.

## 22. Definition of done

- Migration 0003 applies on top of 0002. Every §7 endpoint behaves as specified, with RBAC, audit and ETags. Publish still returns 201.
- The distributor sends each node its desired revision. Rollouts are created, held, blocked, halted, promoted automatically or by force, and superseded as in §4.
- `gatewayd serve --managed` caches, persists fencing, waits, falls back, enforces the staleness limit, confines paths and serves the readiness endpoint as in §10. The bootstrap schema is updated.
- Every §16 case passes locally and in CI with no skips; the nightly workflow runs the 30-minute test green once before merge of C3b.
- `control.proto` has comment changes only, guarded by the descriptor pin; the no-secrets test passes for logs, status, APIs, database and cache.
- `docs/runbooks/managed.md` exists with the §18 sections; the §19 wording changes are made; `docs/PROJECT_STRUCTURE.md` matches §3.
- A final whole-branch review is clean.
