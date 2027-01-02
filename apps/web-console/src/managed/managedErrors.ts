import { ApiError, BackendUnavailable, NoAnswer } from '../api/client';
import { managedStrings } from '../i18n/managed';
import { writeProblems } from '../i18n/managedPublish';
import { isRecord } from './shape';
import { cleanShort, cleanText } from './untrusted';

const p = managedStrings.problems;

export interface ProblemView {
  code: string;
  /** Our own sentence for the code; a server `title` is never relied on. */
  text: string;
  requestId: string | null;
  status: number | null;
  requiredRole: string | null;
  /** Seconds the server asked to wait (Retry-After); null when it did not. */
  retryAfter: number | null;
}

/** One entry of a 422's `errors` list, cleaned and cut. */
export interface ProblemItem {
  code: string;
  pointer: string;
  message: string;
}

/** At most 50 entries of a server's `errors` list; anything that is not an object is skipped. */
export const itemsOf = (value: unknown): ProblemItem[] =>
  Array.isArray(value)
    ? value
        .filter(isRecord)
        .slice(0, 50)
        .map((entry) => ({ code: cleanShort(entry.code, 64), pointer: cleanShort(entry.pointer, 200), message: cleanShort(entry.message, 300) }))
    : [];

const requiredRoleOf = (body: Record<string, unknown>) =>
  typeof body.required_role === 'string' ? cleanText(body.required_role) : null;

const requestIdOf = (body: Record<string, unknown>) =>
  typeof body.request_id === 'string' ? cleanText(body.request_id) : null;

/** Copy for a problem code; an unknown code gets a neutral sentence that names the code. */
export function problemText(code: string, requiredRole: string | null = null): string {
  switch (code) {
    case 'forbidden':
      return p.forbidden(requiredRole);
    case 'unauthenticated':
    case 'session_expired':
    case 'not_found':
    case 'deployment_set_not_found':
    case 'revision_not_found':
    case 'rollout_not_found':
    case 'request_invalid':
    case 'control_plane_unreachable':
    case 'control_plane_timeout':
    case 'control_plane_bad_response':
    case 'console_busy':
    case 'idp_unavailable':
    case 'database_unavailable':
    case 'database_timeout':
    case 'internal':
    case 'csrf_invalid':
    case 'forbidden_origin':
    case 'forbidden_host':
    case 'method_not_allowed':
      return p[code];
    default:
      return Object.hasOwn(writeProblems, code) ? writeProblems[code]! : p.unknown(cleanText(code));
  }
}

/** What an error card shows: our text, the code and the request id (the same id the audit view lists). */
export function describeProblem(error: unknown): ProblemView {
  if (error instanceof ApiError) {
    const requiredRole = requiredRoleOf(error.body);
    return {
      code: cleanText(error.code),
      text: problemText(error.code, requiredRole),
      requestId: requestIdOf(error.body),
      status: error.status,
      requiredRole,
      retryAfter: error.retryAfter,
    };
  }
  if (error instanceof NoAnswer) {
    return { code: 'no_answer', text: p.noAnswer, requestId: null, status: null, requiredRole: null, retryAfter: null };
  }
  if (error instanceof BackendUnavailable) {
    return { code: 'bad_answer', text: p.badAnswer, requestId: null, status: null, requiredRole: null, retryAfter: null };
  }
  return { code: 'unexpected', text: p.unknown('unexpected'), requestId: null, status: null, requiredRole: null, retryAfter: null };
}

/**
 * The console server ended this session (401), as opposed to a 403 from the control plane, which never does.
 * Both 401 codes (`unauthenticated`, `session_expired`) mean sign in again; 503 `idp_unavailable` does not.
 */
export function isSessionEnded(error: unknown): boolean {
  return error instanceof ApiError && error.status === 401;
}

const UNREACHABLE_CODES = ['control_plane_unreachable', 'control_plane_timeout', 'control_plane_bad_response'];

/**
 * The control plane (or the console server) could not be reached or did not answer, or a proxy in front answered
 * with a page that is not JSON: the view is stale, not wrong.
 */
export function isUnreachable(error: unknown): boolean {
  if (error instanceof NoAnswer || error instanceof BackendUnavailable) return true;
  if (!(error instanceof ApiError)) return false;
  return UNREACHABLE_CODES.includes(error.code) || (error.code === 'http_error' && error.status >= 500);
}

const RETRY_STATUSES = [408, 429, 502, 503, 504];

/**
 * Waiting and trying again can help: no answer, a busy console (429), a request body that did not arrive in time
 * (408), a control plane or database that is down (502, 503, 504) and, above all, 503 `idp_unavailable`, which the
 * guard treats as "retry" and never as signed out. A refusal (400, 403, 404, 422) is not retryable.
 */
export function isRetryable(error: unknown): boolean {
  if (isUnreachable(error)) return true;
  return error instanceof ApiError && RETRY_STATUSES.includes(error.status);
}
