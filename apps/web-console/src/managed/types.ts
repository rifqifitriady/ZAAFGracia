/**
 * Shapes of the managed console server and, through its allow-list, of the control plane (C1 to C3).
 *
 * Every shape below was read from the control plane's own response builders
 * (`python/control-plane/src/gateway_control`: `app.py`, `publish.revision_json`, `rollouts.summary_json` and
 * `detail_json`, `nodes.node_json` and `list_nodes`, `set_policy.policy_json`, `store/node_status.py`), not
 * from the spec. Timestamps are UTC ISO 8601 with a `Z`. Anything a node, an administrator or an identity
 * provider wrote (descriptions, versions, error messages, actors, `display`) is untrusted text: render it
 * with `UntrustedText`.
 */

export type ManagedRole = 'viewer' | 'editor' | 'publisher' | 'admin';

/**
 * `GET /api/auth/session` (200). `csrf_token` is the only secret-like value the browser ever holds.
 * `idle_expires_at` is always a full idle window from the last user call (a background poll does not move
 * it), so it is not a countdown and must not be shown as one.
 */
export interface ManagedSession {
  subject: string;
  display: string;
  csrf_token: string;
  expires_at: string;
  idle_expires_at: string;
  step_up_until: string;
}

/** `GET /api/managed/me`. `role` is already folded from the global role, claim mappings and overrides. */
export interface Me {
  issuer: string;
  subject: string;
  global_role: ManagedRole | null;
  set_roles: { set_id: string; name: string; role: ManagedRole | null }[];
}

export interface SetSummary {
  id: string;
  name: string;
  created_at: string;
  generation: number;
  draft_version: number;
}

/** Newest first. `next_before` is the cursor of the next page (a generation or an audit row id), null at the end. */
export interface Page<T> {
  items: T[];
  next_before: number | null;
}

export type RevisionKind = 'publish' | 'rollback';

/** A revision's metadata (the list). The control plane always sends `kind`, `rollback_of` and `max_stale_seconds`. */
export interface RevisionSummary {
  set_id: string;
  generation: number;
  /** Lowercase hex, 64 characters. */
  content_sha256: string;
  draft_version: number;
  published_by: string;
  published_at: string;
  kind: RevisionKind;
  /** The generation whose content a rollback republished; null for a publish. */
  rollback_of: number | null;
  /** The staleness limit stored on this revision; null means no limit. */
  max_stale_seconds: number | null;
}

/** `GET .../revisions/{generation}`: the metadata and the document, which is the native configuration. */
export interface Revision extends RevisionSummary {
  document: unknown;
}

export type RolloutState = 'canary' | 'blocked' | 'halted' | 'promoted' | 'superseded';
export type RolloutMode = 'canary' | 'immediate';

export interface RolloutSummary {
  id: string;
  state: RolloutState;
  mode: RolloutMode;
  target_generation: number;
  baseline_generation: number | null;
  cohort_size: number;
  created_by: string;
  created_at: string;
  promoted_at: string | null;
  ended_at: string | null;
}

/** What a node reported for one refused or accepted configuration. All three fields are always strings. */
export interface NodeError {
  code: string;
  /** An RFC 6901 pointer into the configuration; may be empty. */
  pointer: string;
  message: string;
}

/** A node's active revision as it reports it. */
export interface ActiveRevision {
  epoch: number;
  generation: number;
  content_sha256: string;
}

/** The last answer a node gave to a configuration. `epoch` is present in both `FleetNode` and `CohortEntry`. */
export interface NodeResult {
  status: 'ack' | 'nack';
  epoch: number | null;
  generation: number | null;
  at: string | null;
  errors: NodeError[];
}

export interface CohortEntry {
  node_id: string;
  /** False when the node's registration was deleted after the cohort was frozen. */
  registered: boolean;
  connected: boolean;
  active: ActiveRevision | null;
  on_target: boolean;
  last_result: NodeResult | null;
}

/** Why a rollout halted. `node_id` is null for a manual halt or a lost cohort; `pointer` is a string, empty when none. */
export interface HaltReason {
  node_id: string | null;
  /** A node's error code, or `MANUAL_HALT`, `COHORT_LOST`, `CAPABILITY_MISSING`. */
  code: string;
  pointer: string;
}

export interface RolloutDetail {
  id: string;
  set_id: string;
  state: RolloutState;
  mode: RolloutMode;
  /** The ETag value: every action sends it back in If-Match. */
  version: number;
  target: { generation: number; content_sha256: string; kind: RevisionKind; rollback_of: number | null };
  baseline: { generation: number; content_sha256: string } | null;
  soak_seconds: number;
  gate_since: string | null;
  promote_after: string | null;
  created_by: string;
  created_at: string;
  promoted_by: string | null;
  promoted_at: string | null;
  halted_by: string | null;
  ended_at: string | null;
  halt_reason: HaltReason[];
  cohort: CohortEntry[];
  /** Over every registered node of the set, by active revision. */
  counts: { on_target: number; on_baseline: number; other: number; none: number };
}

export interface RolloutPolicy {
  set_id: string;
  /** 0 to 86 400. */
  canary_soak_seconds: number;
  /** null (no limit) or 1 800 to 31 536 000. */
  max_stale_seconds: number | null;
  /** The ETag value of `GET` and the `If-Match` of `PUT`. */
  version: number;
  updated_by: string | null;
  updated_at: string;
}

export type NodeCompatibility = 'compatible' | 'incompatible' | 'unknown';

export interface FleetNode {
  node_id: string;
  description: string | null;
  canary: boolean;
  /** In the open rollout's cohort. */
  cohort: boolean;
  connected: boolean;
  connected_at: string | null;
  last_seen_at: string | null;
  runtime_version: string | null;
  capabilities: string[];
  compatibility: NodeCompatibility;
  missing_capabilities: string[];
  certificate: { serial: string | null; not_after: string | null };
  active: ActiveRevision | null;
  /** The revision this node should run: the rollout's target or baseline, at the current epoch. */
  desired: ActiveRevision | null;
  converged: boolean;
  stale_after: string | null;
  last_result: NodeResult | null;
}

export interface NodesSummary {
  registered: number;
  connected: number;
  converged: number;
  /** Nodes whose last result was a NACK. */
  nacked: number;
  /** Registered members of the open rollout's cohort. */
  cohort: number;
  /** By active revision, newest first; `generation` is null for nodes that run nothing. */
  generations: { epoch: number | null; generation: number | null; nodes: number }[];
}

export interface NodesResponse {
  /** `generation` is 0 and `content_sha256` null before the first publish. */
  desired: { set_id: string; epoch: number; generation: number; content_sha256: string | null };
  /** The set's newest rollout, open or not; null before the first publish. */
  rollout: { id: string; state: RolloutState; mode: RolloutMode; target_generation: number; baseline_generation: number | null } | null;
  summary: NodesSummary;
  items: FleetNode[];
  /** A node id to pass as `after`, null at the end. */
  next_after: string | null;
}

export type AuditResult = 'ok' | 'invalid' | 'denied' | 'conflict' | 'error';

export interface AuditItem {
  id: number;
  ts: string;
  /** The token `sub`, or `system:distributor`. */
  actor: string;
  role: string | null;
  action: string;
  set_id: string | null;
  result: AuditResult;
  request_id: string;
  /** Only the control plane's allow-listed keys (generation, rollout_id, forced, error_codes, ...). */
  details: Record<string, unknown>;
}

export interface AuditQuery {
  set_id?: string;
  action?: string;
  actor?: string;
  result?: string;
  before?: number;
  limit?: number;
}

/** One of the `errors[]` of a 422 `request_invalid` problem. */
export interface ProblemError {
  code: string;
  pointer: string;
  message: string;
}

/** One finding of `gatewayd check`: the same three strings as a node's error. At most 200 per result. */
export interface ValidationError {
  code: string;
  /** An RFC 6901 pointer into the document; may be empty. */
  pointer: string;
  message: string;
}

/**
 * The control plane's validation of one exact content with the running `gatewayd`. `validation_scope` is always
 * `static`: it says the document is well formed, not that every node can run it.
 */
export interface DraftValidation {
  valid: boolean;
  validation_scope: 'static';
  errors: ValidationError[];
  checked_at: string;
}

/**
 * `GET .../draft`. `document` is null while the set has no draft (version 0). `validation` is the stored result for
 * this exact content and the running `gatewayd`, or null when there is none (the content was never validated, or
 * `gatewayd` was upgraded since).
 */
export interface DraftRead {
  set_id: string;
  version: number;
  document: unknown | null;
  content_sha256: string | null;
  updated_by: string | null;
  updated_at: string;
  validation: DraftValidation | null;
}

/** `PUT .../draft` (200). */
export interface DraftSaved {
  version: number;
  content_sha256: string;
  updated_by: string;
  updated_at: string;
}

/** `POST .../draft/validate` (200): the result and the exact draft it is about. */
export interface ValidationRead extends DraftValidation {
  draft_version: number;
  content_sha256: string;
}

/** `POST .../publish` (201): the new revision and the rollout it opened. */
export interface PublishedRevision extends RevisionSummary {
  rollout: { id: string; mode: RolloutMode; state: RolloutState; cohort_size: number; soak_seconds: number } | null;
}

/** `POST .../rollback` (201): the new revision (`kind: "rollback"`), the rollout it opened, and whether the draft differs from what was rolled back to. */
export interface RollbackResult extends RevisionSummary {
  rollout: { id: string; mode: RolloutMode; state: RolloutState };
  draft_differs: boolean;
}
