import type { GatewayConfig } from '../contract/native-config';

/** GET /api/auth/session, POST /api/auth/login and POST /api/auth/password. */
export interface SessionInfo {
  user: string;
  must_change_password: boolean;
}

/** Whether Apply can run, as far as the server knows; draft-side reasons are added by the browser. */
export interface ApplyCapability {
  enabled: boolean;
  /** Null when enabled. Server reasons: not_configured, gateway_unreachable, socket_permission_denied,
   * gateway_not_ready, live_config_drift, live_file_mismatch, restart_pending, inconsistent. */
  reason: string | null;
}

/** GET /api/console/context. */
export interface ConsoleContext {
  mode: 'local';
  source: 'file';
  runtime_connected: boolean;
  capabilities: { validate: boolean; explain: boolean; apply: ApplyCapability };
  user: string;
}

/** GET /api/console/draft. `version` is also the ETag. */
export interface DraftResponse {
  version: number;
  draft: GatewayConfig;
  base: GatewayConfig;
}

/** One error from the Rust compiler, same shape as the schema check's issues. */
export interface RustError {
  code: string;
  pointer: string;
  message: string;
}

/** POST /api/console/validate. */
export interface ValidationResult {
  version: number;
  valid: boolean;
  errors: RustError[];
}

export interface ExplainHeader {
  name: string;
  value: string;
}

/** POST /api/console/explain body. */
export interface ExplainRequest {
  host: string;
  method: string;
  path: string;
  headers: ExplainHeader[];
  listener?: string;
}

/** POST /api/console/explain on a valid draft: gatewayd's static routing answer. */
export interface ExplainMatch {
  version: number;
  valid: true;
  matched: boolean;
  evaluation_scope: string;
  listener_id: string | null;
  route_id: string | null;
  action: { type: 'forward'; backend_refs: Array<{ backend_id: string; weight: number }> } | null;
  policy_ids?: string[];
  plugin_ids?: string[];
}

/** An invalid draft cannot be explained; the answer is its validation result. */
export type ExplainResponse = ExplainMatch | (ValidationResult & { valid: false });

/** One problem with an RFC 6901 pointer into the configuration (Rust compiler or gatewayd reload). */
export interface Problem {
  code: string;
  pointer: string;
  message: string;
}

/** GET /api/console/diff. `restart_required` is present only when Apply is configured. */
export interface DiffChange {
  op: 'add' | 'remove' | 'replace';
  pointer: string;
  before?: unknown;
  after?: unknown;
}
export interface DiffResponse {
  version: number;
  changes: DiffChange[];
  restart_required?: Problem[];
}

/** gatewayd `GET /v1/status` as relayed by the console (field names: verify against merged V6). */
export interface RuntimeStatus {
  version: string | null;
  generation: number | null;
  config_sha256: string | null;
  activated_at_ms: number | null;
  ready: boolean | null;
  shutting_down: boolean | null;
  listeners: unknown;
  retained_generations: Array<{ generation: number; pinned: number; draining: boolean }> | null;
  last_reload: { at_ms: number; trigger: string; result: string; problems: Problem[] } | null;
  capabilities: string[] | null;
}

export interface RuntimeFlags {
  drift: boolean;
  file_ahead_of_runtime: boolean;
  restart_pending: boolean;
  inconsistent: boolean;
  in_sync: boolean;
}

export interface RuntimeSnapshot {
  reachable: boolean;
  reason: string | null;
  ready: boolean;
  reasons: string[];
  status: RuntimeStatus | null;
  live_sha256: string | null;
  applied: { seq: number; sha256: string; status: string; applied_at_ms: number; history_id: string } | null;
  flags: RuntimeFlags;
  restarted: boolean;
}

/** GET /api/console/runtime. `runtime` is null when the console runs without --admin-socket. */
export interface RuntimeResponse {
  apply: ApplyCapability;
  runtime: RuntimeSnapshot | null;
}

export type ApplyState = 'active' | 'rejected' | 'restart_pending' | 'unverified' | 'unknown' | 'inconsistent';

/** POST /api/console/apply and /rollback (always 200 once the file was written; `state` is the truth). */
export interface ApplyResult {
  operation_id: string;
  kind: 'apply' | 'rollback';
  state: ApplyState;
  code: string | null;
  draft_version: number | null;
  sha256: string;
  previous_sha256: string;
  generation: { before: number | null; after: number | null };
  changed: boolean | null;
  warnings: unknown[];
  problems: Problem[];
  file_reverted: boolean;
  audit_id: number;
}

export interface ApplyOptions {
  /** Needed when the last sign-in or re-auth is older than 10 minutes. */
  password?: string;
  /** "Write file, restart pending" for changes that need a gateway restart. */
  acknowledgeRestart?: boolean;
}

export interface HistoryEntry {
  history_id: string;
  sha256: string;
  saved_at_ms: number;
  current: boolean;
}

/** GET /api/console/history. `applied_seq` goes in If-Match for Rollback and Adopt. */
export interface HistoryResponse {
  applied_seq: number;
  entries: HistoryEntry[];
}

export interface ActivityRecord {
  seq: number;
  ts_ms: number;
  kind: string;
  phase?: string;
  state?: string;
  code?: string | null;
  user?: string;
  operation_id?: string;
  sha_before?: string;
  sha_after?: string;
  generation_before?: number | null;
  generation_after?: number | null;
  file_reverted?: boolean;
  problems?: Array<{ code: string; pointer: string }>;
}
