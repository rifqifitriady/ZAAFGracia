import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { managedStrings } from '../i18n/managed';
import type {
  AuditItem,
  AuditQuery,
  ManagedSession,
  Me,
  NodesResponse,
  Page,
  Revision,
  RevisionSummary,
  RolloutDetail,
  RolloutPolicy,
  RolloutSummary,
  SetSummary,
} from './types';

/** Reads get 10 s, as the console server's own deadline (writes, 20 s, arrive with U3m-b). */
export const READ_TIMEOUT_MS = 10_000;

/** The caller cancelled the read (a newer request replaced it, or the page went away). Never shown, never a missed poll. */
export class Aborted extends Error {
  constructor() {
    super('The request was cancelled.');
    this.name = 'Aborted';
  }
}

/**
 * Marks a background GET. The console server does not count a marked GET as activity, so a visible tab
 * that only polls is signed out after the idle limit. Never send it on a call the user made, on a
 * mutation or on a logout.
 */
export const POLL_HEADER = 'X-ZAAF-Poll';

export interface Paging {
  before?: number;
  limit?: number;
}

/** Options of every read. `poll: true` is for a background refresh, never for a user's own call. */
export interface ReadOptions {
  poll?: boolean;
  /** Cancels the read: fetch is told to stop and the call rejects with `Aborted`. */
  signal?: AbortSignal;
}

/** A rollout read with what the page needs besides the body: the ETag value and the server's clock. */
export interface RolloutRead {
  rollout: RolloutDetail;
  /** The ETag header, quotes included (`"7"`), to send back as `If-Match`; null when absent. */
  etag: string | null;
  /** The response's `Date` header in epoch ms, to absorb clock skew in the soak countdown; null when absent. */
  serverNow: number | null;
}

/** Everything the managed pages ask the console server for. Tests pass a fake implementation. */
export interface ManagedApi {
  getSession(options?: ReadOptions): Promise<ManagedSession>;
  /** Ends the session; resolves with the identity provider's logout URL when it gave one. */
  logout(csrfToken: string): Promise<string | null>;
  getMe(options?: ReadOptions): Promise<Me>;
  listSets(options?: ReadOptions): Promise<{ items: SetSummary[] }>;
  getSet(setId: string, options?: ReadOptions): Promise<SetSummary>;
  listRevisions(setId: string, paging?: Paging, options?: ReadOptions): Promise<Page<RevisionSummary>>;
  getRevision(setId: string, generation: number, options?: ReadOptions): Promise<Revision>;
  listRollouts(setId: string, paging?: Paging, options?: ReadOptions): Promise<Page<RolloutSummary>>;
  getRollout(setId: string, rolloutId: string, options?: ReadOptions): Promise<RolloutRead>;
  getPolicy(setId: string, options?: ReadOptions): Promise<RolloutPolicy>;
  /** `limit` is 1..500 (default 100); `after` is the previous page's `next_after`. */
  listNodes(setId: string, paging?: { after?: string; limit?: number }, options?: ReadOptions): Promise<NodesResponse>;
  listAudit(query?: AuditQuery, options?: ReadOptions): Promise<Page<AuditItem>>;
}

const JSON_TYPE = /^application\/(problem\+)?json\b/i;

type Fetch = typeof fetch;

const query = (params: Record<string, string | number | undefined>) => {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== '') search.set(key, String(value));
  // Not `params.size`: older browsers lack it.
  const text = search.toString();
  return text ? `?${text}` : '';
};

const seg = encodeURIComponent;

export function createManagedHttpApi(fetchImpl: Fetch = (...args) => fetch(...args)): ManagedApi {
  async function exchange(method: string, path: string, headers: Record<string, string>, signal: AbortSignal): Promise<Response> {
    try {
      return await fetchImpl(path, {
        method,
        credentials: 'same-origin',
        headers: { ...(method === 'GET' ? {} : { 'X-ZAAF-Console': '1' }), ...headers },
        signal,
      });
    } catch {
      throw new NoAnswer();
    }
  }

  /** One request with a deadline over the whole exchange; on the deadline, or when `external` aborts, the fetch is aborted. */
  async function call(method: string, path: string, headers: Record<string, string> = {}, external?: AbortSignal): Promise<{ data: unknown; response: Response }> {
    if (external?.aborted) throw new Aborted();
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new TimedOut());
      }, READ_TIMEOUT_MS);
    });
    let onAbort: (() => void) | undefined;
    const cancelled = new Promise<never>((_, reject) => {
      onAbort = () => {
        controller.abort();
        reject(new Aborted());
      };
      external?.addEventListener('abort', onAbort, { once: true });
    });
    try {
      return await Promise.race([read(method, path, headers, controller.signal), deadline, cancelled]);
    } finally {
      clearTimeout(timer);
      if (onAbort) external?.removeEventListener('abort', onAbort);
    }
  }

  async function read(method: string, path: string, headers: Record<string, string>, signal: AbortSignal) {
    const response = await exchange(method, path, headers, signal);
    if (response.status === 204) return { data: undefined, response };
    const retryAfter = /^\s*\d+\s*$/.test(response.headers.get('retry-after') ?? '') ? Number(response.headers.get('retry-after')) : null;
    if (!JSON_TYPE.test(response.headers.get('content-type') ?? '')) {
      if (response.status >= 500) throw new ApiError(response.status, 'http_error', managedStrings.problems.httpError(response.status), {}, retryAfter);
      throw new BackendUnavailable();
    }
    let data: Record<string, unknown>;
    try {
      data = (await response.json()) as Record<string, unknown>;
    } catch {
      throw new NoAnswer();
    }
    if (!response.ok) {
      const code = typeof data?.code === 'string' && data.code !== '' ? data.code : 'http_error';
      throw new ApiError(response.status, code, managedStrings.problems.httpError(response.status), data ?? {}, retryAfter);
    }
    return { data, response };
  }

  const pollHeaders = (options?: ReadOptions): Record<string, string> => (options?.poll === true ? { [POLL_HEADER]: '1' } : {});
  const get = async <T>(path: string, options?: ReadOptions): Promise<T> => (await call('GET', path, pollHeaders(options), options?.signal)).data as T;
  const managed = (path: string) => `/api/managed${path}`;
  const set = (id: string) => managed(`/sets/${seg(id)}`);

  return {
    getSession: (options) => get<ManagedSession>('/api/auth/session', options),
    logout: async (csrfToken) => {
      const { data } = await call('POST', '/api/auth/logout', { 'X-CSRF-Token': csrfToken });
      const url = (data as { logout_url?: unknown } | undefined)?.logout_url;
      return typeof url === 'string' ? url : null;
    },
    getMe: (options) => get<Me>(managed('/me'), options),
    listSets: (options) => get<{ items: SetSummary[] }>(managed('/sets'), options),
    getSet: (id, options) => get<SetSummary>(set(id), options),
    listRevisions: (id, paging = {}, options) => get<Page<RevisionSummary>>(`${set(id)}/revisions${query({ ...paging })}`, options),
    getRevision: (id, generation, options) => get<Revision>(`${set(id)}/revisions/${seg(String(generation))}`, options),
    listRollouts: (id, paging = {}, options) => get<Page<RolloutSummary>>(`${set(id)}/rollouts${query({ ...paging })}`, options),
    getRollout: async (id, rolloutId, options) => {
      const { data, response } = await call('GET', `${set(id)}/rollouts/${seg(rolloutId)}`, pollHeaders(options), options?.signal);
      const date = Date.parse(response.headers.get('date') ?? '');
      return { rollout: data as RolloutDetail, etag: response.headers.get('etag'), serverNow: Number.isNaN(date) ? null : date };
    },
    getPolicy: (id, options) => get<RolloutPolicy>(`${set(id)}/policy`, options),
    listNodes: (id, paging = {}, options) => get<NodesResponse>(`${set(id)}/nodes${query({ ...paging })}`, options),
    listAudit: (q = {}, options) => get<Page<AuditItem>>(managed(`/audit${query({ ...q })}`), options),
  };
}
