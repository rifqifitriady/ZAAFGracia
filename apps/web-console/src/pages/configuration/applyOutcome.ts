import { ApiError, endsSession } from '../../api/client';
import type { Problem } from '../../api/types';
import { strings } from '../../i18n/strings';
import { lockSeconds } from '../../local/authErrors';

const o = strings.applyOutcome;

/** How often, and for how long, the dialog asks for the stored result after a dropped answer (contract §6). */
export const RESULT_POLL_MS = 2_000;
export const RESULT_POLL_LIMIT_MS = 60_000;

/**
 * 5xx problem codes the server only sends before anything was written: contract §4, plus the U3a
 * server's validator, audit, applied-state, live-file and history refusals. Any other 5xx (notably
 * `internal_error`, an unhandled exception that can follow the write) leaves the outcome unknown.
 */
const NOTHING_WRITTEN_5XX = new Set([
  'live_dir_unavailable',
  'file_write_failed',
  'gateway_unreachable',
  'socket_permission_denied',
  'gateway_not_ready',
  'apply_not_configured',
  'gatewayd_failed',
  'gatewayd_output_too_large',
  'gatewayd_timeout',
  'audit_unavailable',
  'applied_state_invalid',
  'live_file_unreadable',
  'live_file_not_regular',
  'history_corrupt',
]);

const has = (map: Record<string, string>, key: string) => Object.hasOwn(map, key);

export function isCode(error: unknown, ...codes: string[]): error is ApiError {
  return error instanceof ApiError && codes.includes(error.code);
}

/**
 * True when a POST /apply or /rollback failed in a way that does not prove nothing was written
 * (contract §6): no answer, a non-JSON or unexpected 5xx, an unreadable body. The browser must then
 * look the outcome up by operation id instead of reporting a failure. A lost session is not one.
 */
export function outcomeUnknown(error: unknown): boolean {
  if (endsSession(error)) return false;
  if (!(error instanceof ApiError)) return true;
  return error.status >= 500 && !NOTHING_WRITTEN_5XX.has(error.code);
}

/** The pointers of a 409 "needs a restart" refusal (§4), else an empty list. */
export function restartRefusalPointers(error: unknown): string[] {
  if (!isCode(error, 'RESTART_REQUIRED')) return [];
  return refusalErrors(error).map((problem) => problem.pointer);
}

/**
 * `errors[]` of a problem+json refusal (422 CONFIG_INVALID, 409 RESTART_REQUIRED). Items of a 400
 * `invalid_request` have no `code`; it comes back as "" and is not shown.
 */
export function refusalErrors(error: unknown): Problem[] {
  if (!(error instanceof ApiError) || !Array.isArray(error.body.errors)) return [];
  return (error.body.errors as Array<Record<string, unknown>>).map((e) => ({
    code: String(e.code ?? ''),
    pointer: String(e.pointer ?? ''),
    message: String(e.message ?? ''),
  }));
}

/**
 * What the dialog says for a refusal: a problem answer before anything was written. Never server
 * detail text; an unmapped code is named, with the fact that nothing was written.
 */
export function refusalMessage(error: unknown, kind: 'apply' | 'rollback'): string {
  if (!(error instanceof ApiError)) return o.refused('unexpected');
  const { code } = error;
  if (code === 'login_locked') return strings.auth.locked(lockSeconds(error));
  if (kind === 'rollback' && code === 'CONFIG_INVALID') return o.rollbackInvalid;
  // For Rollback a 412 means the applied seq moved, not the draft.
  if (kind === 'rollback' && (code === 'version_conflict' || error.status === 412)) return o.rollbackConflict;
  if (has(strings.apply.errors, code)) return strings.apply.errors[code]!;
  return o.refused(code);
}

/** The copy for a result's `code` (§5), with a generic fallback. */
export function resultCodeText(code: string): string {
  return has(o.codes, code) ? o.codes[code]! : o.codeFallback(code);
}

/**
 * A problem's text: its message, else (a result rebuilt from the audit log keeps no messages) the
 * copy for its code when there is one, else nothing.
 */
export function problemText(problem: Problem): string {
  if (problem.message) return problem.message;
  return has(o.codes, problem.code) ? o.codes[problem.code]! : '';
}

/** A warning's text: the console's own codes have copy; gatewayd's carry their message. */
export function warningText(warning: Problem): string {
  if (has(o.warningText, warning.code)) return o.warningText[warning.code]!;
  return warning.message || o.codeFallback(warning.code);
}

/** A v4 UUID in lowercase. `crypto.randomUUID` needs a secure context; plain http on a LAN address is not one. */
export function newOperationId(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6]! & 0x0f) | 0x40;
  bytes[8] = (bytes[8]! & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}
