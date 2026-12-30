import { strings } from '../i18n/strings';
import type {
  ActivityRecord,
  AdoptResult,
  ApplyOptions,
  ApplyResult,
  ConsoleContext,
  DiffResponse,
  DraftResponse,
  ExplainRequest,
  ExplainResponse,
  HistoryResponse,
  RuntimeResponse,
  SessionInfo,
  TrafficHistoryResponse,
  TrafficResponse,
  TrafficWindow,
  ValidationResult,
} from './types';

/**
 * An error answer from the local console API: RFC 9457 Problem Details, or (code `http_error`) a
 * server error that is not JSON, such as a proxy's 502 page.
 */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly body: Record<string, unknown>,
    /** Seconds from the Retry-After header; null when absent or not a number of seconds. */
    readonly retryAfter: number | null = null,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

/**
 * Something that is not the local console API answered: a non-JSON answer below 500, which is what
 * `pnpm dev` alone gives (its 200 HTML page). Only the first session check turns this into example mode.
 */
export class BackendUnavailable extends Error {
  constructor() {
    super(strings.api.unavailable);
    this.name = 'BackendUnavailable';
  }
}

/** The request got no answer at all (server stopped, connection refused). Never example mode. */
export class NoAnswer extends Error {
  constructor() {
    super(strings.api.noAnswer);
    this.name = 'NoAnswer';
  }
}

/**
 * No answer within the call's deadline. A kind of NoAnswer: for Apply and Rollback the outcome is
 * unknown, never failed (contract §6).
 */
export class TimedOut extends NoAnswer {
  constructor() {
    super();
    this.name = 'TimedOut';
  }
}

/** Every call gets a deadline: a black-holed connection would otherwise wait for minutes. */
export const REQUEST_TIMEOUT_MS = 30_000;
/** The runtime poll and the outcome look-up are small and frequent; one hung answer must not block the next. */
export const RUNTIME_REQUEST_TIMEOUT_MS = 10_000;
/**
 * Apply and Rollback: above the server's worst case (`gatewayd check`, then a reload that alone may take
 * 45 s). Reaching it means the outcome is unknown (contract §6), never that the operation failed.
 */
export const APPLY_REQUEST_TIMEOUT_MS = 60_000;
/**
 * Live traffic is polled every 5 s; the server answers within its 2 s scrape budget. A hung answer is
 * dropped after 10 s so the next poll can start.
 */
export const TRAFFIC_REQUEST_TIMEOUT_MS = 10_000;

/** Retry-After in delay-seconds form; an HTTP date or garbage gives null. */
function retryAfterSeconds(header: string | null): number | null {
  if (header === null || !/^\s*\d+\s*$/.test(header)) return null;
  return Number(header);
}

/** True when the answer means this browser's session is gone (expired, or the password must change). */
export function endsSession(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 401 || error.code === 'password_change_required');
}

/** Everything the browser asks the local console for. Tests pass a fake implementation. */
export interface ConsoleApi {
  getSession(): Promise<SessionInfo>;
  login(username: string, password: string): Promise<SessionInfo>;
  logout(): Promise<void>;
  changePassword(currentPassword: string, newPassword: string): Promise<SessionInfo>;
  getContext(): Promise<ConsoleContext>;
  getDraft(): Promise<DraftResponse>;
  /** `json` is the serialised draft; `version` goes in If-Match. Resolves with the new version. */
  putDraft(json: string, version: number): Promise<{ version: number }>;
  validate(): Promise<ValidationResult>;
  explain(request: ExplainRequest): Promise<ExplainResponse>;
  getDiff(): Promise<DiffResponse>;
  getRuntime(): Promise<RuntimeResponse>;
  /** `draftVersion` goes in If-Match and the body; `operationId` makes a retried request idempotent. */
  apply(draftVersion: number, operationId: string, options?: ApplyOptions): Promise<ApplyResult>;
  getApplyOperation(operationId: string): Promise<ApplyResult>;
  /** `appliedSeq` (from getHistory) goes in If-Match so two tabs cannot roll back twice. */
  rollback(historyId: string, appliedSeq: number, operationId: string, options?: ApplyOptions): Promise<ApplyResult>;
  getHistory(): Promise<HistoryResponse>;
  /** Newest first; `before` is an exclusive seq, `limit` 1–200 (server default 50). */
  getActivity(query?: ActivityQuery): Promise<{ records: ActivityRecord[] }>;
  adoptLive(appliedSeq: number, operationId: string): Promise<AdoptResult>;
  /** Live rates, error shares and p95 from the gateway's loopback `/metrics` (U3c). */
  getTraffic(window: TrafficWindow): Promise<TrafficResponse>;
  /** Hourly request counts of the last 35 days for the weekday x hour chart; `route` narrows to one route id. */
  getTrafficHistory(route?: string): Promise<TrafficHistoryResponse>;
}

export interface ActivityQuery {
  kind?: string;
  state?: string;
  before?: number;
  limit?: number;
}

function applyBody(operationId: string, options: ApplyOptions, extra: Record<string, unknown>): string {
  return JSON.stringify({
    operation_id: operationId,
    ...extra,
    ...(options.password === undefined ? {} : { password: options.password }),
    ...(options.acknowledgeRestart ? { acknowledge: 'restart_pending' } : {}),
  });
}

const JSON_TYPE = /^application\/(problem\+)?json\b/i;

type Fetch = typeof fetch;

export function createHttpConsoleApi(fetchImpl: Fetch = (...args) => fetch(...args)): ConsoleApi {
  /**
   * One request with a deadline over the whole exchange (headers and body). On the deadline the fetch
   * is aborted and TimedOut is thrown, even when the fetch implementation ignores the signal.
   */
  async function call<T>(
    method: string,
    path: string,
    body?: string,
    headers: Record<string, string> = {},
    timeoutMs = REQUEST_TIMEOUT_MS,
  ): Promise<T> {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new TimedOut());
      }, timeoutMs);
    });
    try {
      return await Promise.race([exchange<T>(method, path, body, headers, controller.signal), deadline]);
    } finally {
      clearTimeout(timer);
    }
  }

  async function exchange<T>(method: string, path: string, body: string | undefined, headers: Record<string, string>, signal: AbortSignal) {
    let response: Response;
    try {
      response = await fetchImpl(path, {
        method,
        credentials: 'same-origin',
        headers: {
          ...(method === 'GET' ? {} : { 'X-ZAAF-Console': '1' }),
          ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
          ...headers,
        },
        body,
        signal,
      });
    } catch {
      throw new NoAnswer();
    }
    if (response.status === 204) return undefined as T;
    const retryAfter = retryAfterSeconds(response.headers.get('retry-after'));
    if (!JSON_TYPE.test(response.headers.get('content-type') ?? '')) {
      if (response.status >= 500) {
        throw new ApiError(response.status, 'http_error', strings.api.httpError(response.status), {}, retryAfter);
      }
      throw new BackendUnavailable();
    }
    let data: Record<string, unknown>;
    try {
      data = (await response.json()) as Record<string, unknown>;
    } catch {
      // The body broke off (or was aborted) after the headers: nothing usable came back.
      throw new NoAnswer();
    }
    if (!response.ok) {
      const message = String(data.detail ?? data.title ?? strings.api.httpError(response.status));
      throw new ApiError(response.status, String(data.code ?? 'http_error'), message, data, retryAfter);
    }
    return data as T;
  }

  return {
    getSession: () => call<SessionInfo>('GET', '/api/auth/session'),
    login: (username, password) =>
      call<SessionInfo>('POST', '/api/auth/login', JSON.stringify({ username, password })),
    logout: () => call<void>('POST', '/api/auth/logout'),
    changePassword: (currentPassword, newPassword) =>
      call<SessionInfo>(
        'POST',
        '/api/auth/password',
        JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
      ),
    getContext: () => call<ConsoleContext>('GET', '/api/console/context'),
    getDraft: () => call<DraftResponse>('GET', '/api/console/draft'),
    putDraft: (json, version) =>
      call<{ version: number }>('PUT', '/api/console/draft', json, { 'If-Match': `"${version}"` }),
    validate: () => call<ValidationResult>('POST', '/api/console/validate'),
    explain: (request) => call<ExplainResponse>('POST', '/api/console/explain', JSON.stringify(request)),
    getDiff: () => call<DiffResponse>('GET', '/api/console/diff'),
    getRuntime: () => call<RuntimeResponse>('GET', '/api/console/runtime', undefined, {}, RUNTIME_REQUEST_TIMEOUT_MS),
    apply: (draftVersion, operationId, options = {}) =>
      call<ApplyResult>(
        'POST',
        '/api/console/apply',
        applyBody(operationId, options, { draft_version: draftVersion }),
        { 'If-Match': `"${draftVersion}"` },
        APPLY_REQUEST_TIMEOUT_MS,
      ),
    getApplyOperation: (operationId) =>
      call<ApplyResult>('GET', `/api/console/apply/${encodeURIComponent(operationId)}`, undefined, {}, RUNTIME_REQUEST_TIMEOUT_MS),
    rollback: (historyId, appliedSeq, operationId, options = {}) =>
      call<ApplyResult>(
        'POST',
        '/api/console/rollback',
        applyBody(operationId, options, { history_id: historyId }),
        { 'If-Match': `"${appliedSeq}"` },
        APPLY_REQUEST_TIMEOUT_MS,
      ),
    getHistory: () => call<HistoryResponse>('GET', '/api/console/history'),
    getActivity: (query = {}) => {
      const params = new URLSearchParams();
      if (query.kind) params.set('kind', query.kind);
      if (query.state) params.set('state', query.state);
      if (query.before !== undefined) params.set('before', String(query.before));
      if (query.limit !== undefined) params.set('limit', String(query.limit));
      // Not `params.size`: Safari before 17 and Chrome before 113 lack it, and the filters would be lost.
      const search = params.toString();
      const suffix = search ? `?${search}` : '';
      return call<{ records: ActivityRecord[] }>('GET', `/api/console/activity${suffix}`);
    },
    adoptLive: (appliedSeq, operationId) =>
      call<AdoptResult>(
        'POST',
        '/api/console/adopt-live',
        JSON.stringify({ operation_id: operationId }),
        { 'If-Match': `"${appliedSeq}"` },
      ),
    getTraffic: (window) =>
      call<TrafficResponse>('GET', `/api/runtime/traffic?window=${encodeURIComponent(window)}`, undefined, {}, TRAFFIC_REQUEST_TIMEOUT_MS),
    getTrafficHistory: (route) =>
      call<TrafficHistoryResponse>(
        'GET',
        route === undefined ? '/api/runtime/traffic/history' : `/api/runtime/traffic/history?route=${encodeURIComponent(route)}`,
        undefined,
        {},
        TRAFFIC_REQUEST_TIMEOUT_MS,
      ),
  };
}
