import type {
  ConsoleContext,
  DraftResponse,
  ExplainRequest,
  ExplainResponse,
  SessionInfo,
  ValidationResult,
} from './types';

/** An RFC 9457 Problem Details answer from the local console API. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly body: Record<string, unknown>,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

/** No local console API answered (for example `pnpm dev` alone): the app stays in example mode. */
export class BackendUnavailable extends Error {
  constructor() {
    super('The local console API is not available.');
    this.name = 'BackendUnavailable';
  }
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
}

const JSON_TYPE = /^application\/(problem\+)?json\b/i;

type Fetch = typeof fetch;

export function createHttpConsoleApi(fetchImpl: Fetch = (...args) => fetch(...args)): ConsoleApi {
  async function call<T>(method: string, path: string, body?: string, headers: Record<string, string> = {}) {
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
      });
    } catch {
      throw new BackendUnavailable();
    }
    if (response.status === 204) return undefined as T;
    if (!JSON_TYPE.test(response.headers.get('content-type') ?? '')) throw new BackendUnavailable();
    const data = (await response.json()) as Record<string, unknown>;
    if (!response.ok) {
      const message = String(data.detail ?? data.title ?? `HTTP ${response.status}`);
      throw new ApiError(response.status, String(data.code ?? 'http_error'), message, data);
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
  };
}
