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
   * gateway_not_ready, live_config_drift, live_file_mismatch, restart_pending, inconsistent; newer servers
   * also apply_in_progress and applied_state_invalid. Any other reason gets neutral copy. */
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

/**
 * One plugin the matched route binds, in `plugin_ids` order (`gatewayd explain`, C4a). A Python plugin
 * is shown with its defaults resolved; nothing here calls a plugin.
 */
export type ExplainPlugin =
  | { id: string; kind: 'lua'; bundle: string }
  | {
      id: string;
      kind: 'python';
      server: string;
      plugin: string;
      failure_mode: 'closed' | 'open';
      deadline_ms: number;
      allow_reject: boolean;
    };

/** The header changes of a route, as gatewayd resolved them (names are lowercase). */
export interface ExplainOperations {
  set: ExplainHeader[];
  add: ExplainHeader[];
  remove: string[];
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
  /** One entry per bound plugin (always present from gatewayd C4a on; absent in older answers). */
  plugins?: ExplainPlugin[];
  /**
   * Present when the request is a CORS preflight for a route that binds a `cors` policy (E1a): the
   * route was selected with Access-Control-Request-Method, and the gateway answers it locally.
   */
  cors_preflight?:
    | { policy_id: string; status: 204; reason: null }
    | {
        policy_id: string;
        status: 403;
        reason: 'origin_not_allowed' | 'method_not_allowed' | 'headers_not_allowed';
      };
  /**
   * Present when the route has `filters` (E1b), the request is not a CORS preflight and the proxy
   * would not refuse it (a dot segment, or a target it cannot forward): what the upstream would receive. Targets include the query; `effective_host` is null when the Host is kept.
   */
  rewrite?: {
    original_target: string;
    effective_target: string;
    effective_host: string | null;
    request_headers: ExplainOperations | null;
    response_headers: ExplainOperations | null;
  };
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

/** One gatewayd listener in `/v1/status` (V6 `admin.rs`: `[{ id, address }]`). */
export interface RuntimeListener {
  id: string;
  address: string;
}

/**
 * gatewayd `GET /v1/status` as relayed by the console (V6 `admin.rs` `status()`). When gatewayd answers
 * with a non-200 the console still sends the object, with all ten fields null: never read `status !==
 * null` as "there is data".
 */
export interface RuntimeStatus {
  version: string | null;
  generation: number | null;
  config_sha256: string | null;
  activated_at_ms: number | null;
  ready: boolean | null;
  shutting_down: boolean | null;
  listeners: RuntimeListener[] | null;
  retained_generations: Array<{ generation: number; pinned: number; draining: boolean }> | null;
  last_reload: { at_ms: number; trigger: string; result: string; problems: Problem[] } | null;
  capabilities: string[] | null;
}

export interface RuntimeFlags {
  drift: boolean;
  file_ahead_of_runtime: boolean;
  /** Clears itself once the restarted gateway serves the written file; key on this, never on `applied.status`. */
  restart_pending: boolean;
  inconsistent: boolean;
  /** Can be true together with `inconsistent` (file restored by hand, not adopted yet): `inconsistent` wins. */
  in_sync: boolean;
  /** Newer servers: an apply, rollback or adopt is running, so drift and file-ahead are not reported. */
  apply_in_progress?: boolean;
}

/** What the console last applied (`STATE_DIR/applied.json`). */
export interface AppliedState {
  seq: number;
  sha256: string;
  /** `ok | restart_pending | inconsistent`. */
  status: string;
  applied_at_ms: number;
  /** Null when the revision is not in history. While `inconsistent`, the revision to restore. */
  history_id: string | null;
}

export interface RuntimeSnapshot {
  reachable: boolean;
  reason: string | null;
  ready: boolean;
  reasons: string[];
  status: RuntimeStatus | null;
  live_sha256: string | null;
  /**
   * Null when nothing was applied yet, and also when `applied.json` cannot be read; the second case
   * comes with `flags.drift` true and Adopt cannot work (it answers 500 `applied_state_invalid`).
   */
  applied: AppliedState | null;
  flags: RuntimeFlags;
  /** True in the one snapshot that noticed a gatewayd restart; the browser keeps showing it for 15 s. */
  restarted: boolean;
}

/** GET /api/console/runtime. `runtime` is null when the console runs without --admin-socket. */
export interface RuntimeResponse {
  apply: ApplyCapability;
  runtime: RuntimeSnapshot | null;
}

export type ApplyState = 'active' | 'rejected' | 'restart_pending' | 'unverified' | 'unknown' | 'inconsistent';

/**
 * POST /api/console/apply and /rollback (always 200 once the file was written; `state` is the truth).
 * A result rebuilt from the audit log (after a console restart) has empty `warnings`, problems with an
 * empty `message`, `changed: null` and `restore_history_id: null`.
 */
export interface ApplyResult {
  operation_id: string;
  kind: 'apply' | 'rollback';
  state: ApplyState;
  /** Contract §5 codes, plus `interrupted` (the console stopped mid-operation and settled it on restart). */
  code: string | null;
  draft_version: number | null;
  sha256: string;
  previous_sha256: string;
  generation: { before: number | null; after: number | null };
  changed: boolean | null;
  /** Console codes (live_write_not_durable, audit_write_failed, applied_state_not_saved) or gatewayd's. */
  warnings: Problem[];
  problems: Problem[];
  file_reverted: boolean;
  /** Null when the outcome could not be written to the audit log (with the warning audit_write_failed). */
  audit_id: number | null;
  /** On `inconsistent`: the revision to restore to the live file. Null otherwise, or when rebuilt. */
  restore_history_id: string | null;
}

/** POST /api/console/adopt-live: the live file became the applied revision. */
export interface AdoptResult {
  operation_id: string;
  kind: 'adopt';
  sha256: string;
  audit_id: number | null;
  warnings: Problem[];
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

/** An audit record's state: a terminal ApplyState, or `refused` (a write-time refusal, newer servers). */
export type ActivityState = ApplyState | 'refused';

/** One line of `STATE_DIR/audit.jsonl` (spec §3.5); fields depend on `kind` and `phase`. */
export interface ActivityRecord {
  seq: number;
  ts_ms: number;
  /** apply, rollback, adopt_base, apply_refused, reauth_failed. */
  kind: string;
  /** `started` / `finished` for apply and rollback; `single` for adopt_base, apply_refused, reauth_failed. */
  phase?: string;
  state?: ActivityState;
  /** A §5 code, a refusal code, or `interrupted` on records the console settled after a restart. */
  code?: string | null;
  user?: string;
  /** Absent on reauth_failed. */
  operation_id?: string;
  draft_version?: number | null;
  /** Rollback: the revision restored. */
  history_id?: string | null;
  sha_before?: string | null;
  sha_after?: string | null;
  generation_before?: number | null;
  generation_after?: number | null;
  file_reverted?: boolean;
  durable?: boolean | null;
  problems?: Array<{ code: string; pointer: string }>;
  problem_count?: number;
  /** Non-200 on refusals (`refused`, apply_refused, reauth_failed). */
  http_status?: number;
  duration_ms?: number;
  /** The operation asked for "write file, restart pending" (contract §7). */
  acknowledge_restart?: boolean;
  prev_hash?: string;
  hash?: string;
}

/**
 * Per-step values from two real scrapes of gatewayd's `/metrics`; null where the step had no usable
 * pair of scrapes or no requests. Never smoothed and never interpolated: draw a null as a gap.
 */
export interface TrafficSeries {
  t: number[];
  rps: Array<number | null>;
  p95_ms: Array<number | null>;
  /** Aligned with `t`: true when that step's p95 is above the largest finite bucket bound (30 s) and `p95_ms` is that bound, a lower bound; null for a gap. */
  p95_capped: Array<boolean | null>;
  ratio_4xx: Array<number | null>;
  ratio_5xx: Array<number | null>;
}

/** A backend's series also carries the share of upstream failures. */
export interface BackendTrafficSeries extends TrafficSeries {
  ratio_error: Array<number | null>;
}

interface TrafficRowBase {
  /** Null for a backend with latency samples but no outcome counters (nothing is invented). */
  rps: number | null;
  /** Share of responses that were 4xx / 5xx over the window; null only when there were no responses. */
  ratio_4xx: number | null;
  ratio_5xx: number | null;
  p95_ms: number | null;
  /** True when p95 is above the largest finite histogram bound (30 s) and that bound is shown instead. */
  p95_capped: boolean;
}

/** gatewayd labels unmatched requests `_none` and routes over its label limit `_other`. */
export interface RouteTrafficRow extends TrafficRowBase {
  route_id: string;
  series: TrafficSeries;
}

export interface BackendTrafficRow extends TrafficRowBase {
  backend_id: string;
  /**
   * Upstream failures: attempts that got no response at all (connect, TLS, timeout or protocol failure,
   * or the total deadline). Kept apart from `ratio_5xx`, which counts only real HTTP 5xx answers.
   */
  ratio_error: number | null;
  series: BackendTrafficSeries;
}

/**
 * GET /api/runtime/traffic. `reason` when unavailable: telemetry_disabled, metrics_not_loopback,
 * metrics_port_unknown, metrics_unreachable, metrics_invalid, metrics_too_large or warming_up, and in apply
 * mode gateway_unreachable or running_config_unknown (the configuration gatewayd runs is not known).
 */
export type TrafficResponse =
  | { available: false; reason: string }
  | {
      available: true;
      reason: null;
      window_s: number;
      step_s: number;
      from_ms: number;
      to_ms: number;
      routes: RouteTrafficRow[];
      backends: BackendTrafficRow[];
    };

export type TrafficWindow = '1m' | '5m' | '15m';

/** One hour of the history the local console keeps: counts only, no addresses, paths or User-Agents. */
export interface TrafficHistoryHour {
  /** Start of the UTC hour, in epoch milliseconds. */
  t_ms: number;
  requests: number;
  r4xx: number;
  r5xx: number;
  /** Seconds of this hour the recorder actually observed; 0 never appears (such hours are left out). */
  covered_s: number;
}

/**
 * GET /api/runtime/traffic/history. `reason` when unavailable: history_unavailable (the file cannot be used),
 * or one of the traffic reasons when no history exists yet and the gateway cannot be scraped.
 */
export type TrafficHistoryResponse =
  | { available: false; reason: string }
  | { available: true; days: number; now_ms: number; hours: TrafficHistoryHour[]; routes: string[] };
