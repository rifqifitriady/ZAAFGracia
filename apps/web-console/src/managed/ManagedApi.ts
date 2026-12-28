import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { managedStrings } from '../i18n/managed';
import type {
  AuditItem,
  AuditQuery,
  DraftRead,
  DraftSaved,
  ManagedSession,
  Me,
  NodesResponse,
  Page,
  PublishedRevision,
  Revision,
  RevisionSummary,
  RollbackResult,
  RolloutDetail,
  RolloutMode,
  RolloutPolicy,
  RolloutSummary,
  SetSummary,
  ValidationRead,
} from './types';

/** Reads get 10 s, as the console server's own deadline. */
export const READ_TIMEOUT_MS = 10_000;
/** Writes (save, validate, publish, create a set) get 20 s: the control plane runs `gatewayd check` and writes under a lock. */
export const WRITE_TIMEOUT_MS = 20_000;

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
  /** The draft of a set (editor and above). `document` is null while the set has no draft. */
  getDraft(setId: string, options?: ReadOptions): Promise<DraftRead>;
  /** Saves the draft; `version` is the version the caller last saw (`If-Match`). A 412 `version_conflict` means it moved. */
  putDraft(csrfToken: string, setId: string, document: unknown, version: number): Promise<DraftSaved>;
  /** Validates the saved draft with the control plane's `gatewayd`. With `version`, a 412 says the draft moved. */
  validateDraft(csrfToken: string, setId: string, version?: number): Promise<ValidationRead>;
  /**
   * Publishes the saved draft as the next generation. `generation` is the generation the caller saw (`If-Match`);
   * `draftVersion` is the draft it reviewed. `mode: 'immediate'` is "Skip canary": the server needs an admin and a step-up for it.
   * Never retried by anything: a failure without an answer has an unknown outcome (see `classifyPublishFailure`).
   */
  publish(csrfToken: string, setId: string, request: { draftVersion: number; generation: number; mode?: RolloutMode }): Promise<PublishedRevision>;
  /**
   * Publishes the content of an earlier revision as a new generation, to every node at once (admin, step-up). `generation` is
   * the revision to go back to, `currentGeneration` the one the caller saw (`If-Match`). A `draftVersion` also replaces the draft
   * (`reset_draft`); `null` leaves it alone. Never retried: see `opsFlow`.
   */
  rollback(csrfToken: string, setId: string, request: { generation: number; currentGeneration: number; draftVersion: number | null }): Promise<RollbackResult>;
  /** Halts an open rollout (publisher). `version` is the rollout version the caller saw (`If-Match`). */
  haltRollout(csrfToken: string, setId: string, rolloutId: string, version: number): Promise<RolloutRead>;
  /** Force-promotes a rollout (admin, step-up). */
  promoteRollout(csrfToken: string, setId: string, rolloutId: string, version: number): Promise<RolloutRead>;
  /** Writes the rollout policy (admin, step-up). `version` is the policy version the caller saw (`If-Match`). */
  putPolicy(csrfToken: string, setId: string, request: { canarySoakSeconds: number; maxStaleSeconds: number | null; version: number }): Promise<RolloutPolicy>;
  /** Creates a deployment set (global admin). A 409 `deployment_set_exists` means the name is taken. */
  createSet(csrfToken: string, name: string): Promise<SetSummary>;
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
  async function exchange(method: string, path: string, headers: Record<string, string>, signal: AbortSignal, body?: string): Promise<Response> {
    try {
      return await fetchImpl(path, {
        method,
        credentials: 'same-origin',
        headers: { ...(method === 'GET' ? {} : { 'X-ZAAF-Console': '1' }), ...headers },
        ...(body === undefined ? {} : { body }),
        signal,
      });
    } catch {
      throw new NoAnswer();
    }
  }

  /** One request with a deadline over the whole exchange; on the deadline, or when `external` aborts, the fetch is aborted. */
  async function call(method: string, path: string, headers: Record<string, string> = {}, external?: AbortSignal, extra: { body?: string; timeoutMs?: number } = {}): Promise<{ data: unknown; response: Response }> {
    if (external?.aborted) throw new Aborted();
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const deadline = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new TimedOut());
      }, extra.timeoutMs ?? READ_TIMEOUT_MS);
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
      return await Promise.race([read(method, path, headers, controller.signal, extra.body), deadline, cancelled]);
    } finally {
      clearTimeout(timer);
      if (onAbort) external?.removeEventListener('abort', onAbort);
    }
  }

  async function read(method: string, path: string, headers: Record<string, string>, signal: AbortSignal, body?: string) {
    const response = await exchange(method, path, headers, signal, body);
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

  const quoted = (value: number) => `"${value}"`;
  const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);
  /** A 2xx answer that does not have the shape of the answer is an unreadable answer, never a success. */
  const shaped = <T>(data: unknown, ok: (record: Record<string, unknown>) => boolean): T => {
    if (!isRecord(data) || !ok(data)) throw new BackendUnavailable();
    return data as T;
  };
  const write = async (method: string, path: string, csrfToken: string, body?: unknown, extraHeaders: Record<string, string> = {}) =>
    (
      await call(
        method,
        path,
        { 'X-CSRF-Token': csrfToken, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }), ...extraHeaders },
        undefined,
        { body: body === undefined ? undefined : JSON.stringify(body), timeoutMs: WRITE_TIMEOUT_MS },
      )
    ).data;

  const rolloutRead = (data: unknown, response: Response): RolloutRead => {
    const rollout = shaped<RolloutDetail>(data, (d) => typeof d.id === 'string' && typeof d.state === 'string' && typeof d.version === 'number');
    const date = Date.parse(response.headers.get('date') ?? '');
    return { rollout, etag: response.headers.get('etag'), serverNow: Number.isNaN(date) ? null : date };
  };
  const rolloutAction = async (action: 'halt' | 'promote', csrfToken: string, id: string, rolloutId: string, version: number) => {
    const { data, response } = await call(
      'POST',
      `${set(id)}/rollouts/${seg(rolloutId)}/${action}`,
      { 'X-CSRF-Token': csrfToken, 'Content-Type': 'application/json', 'If-Match': quoted(version) },
      undefined,
      { body: '{}', timeoutMs: WRITE_TIMEOUT_MS },
    );
    return rolloutRead(data, response);
  };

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
    getDraft: async (id, options) =>
      shaped<DraftRead>(await get<unknown>(`${set(id)}/draft`, options), (d) => typeof d.version === 'number' && 'document' in d),
    putDraft: async (csrfToken, id, document, version) =>
      shaped<DraftSaved>(
        await write('PUT', `${set(id)}/draft`, csrfToken, { document }, { 'If-Match': quoted(version) }),
        (d) => typeof d.version === 'number' && typeof d.content_sha256 === 'string',
      ),
    validateDraft: async (csrfToken, id, version) =>
      shaped<ValidationRead>(
        await write('POST', `${set(id)}/draft/validate`, csrfToken, {}, version === undefined ? {} : { 'If-Match': quoted(version) }),
        (d) => typeof d.valid === 'boolean' && typeof d.draft_version === 'number' && typeof d.content_sha256 === 'string' && Array.isArray(d.errors),
      ),
    publish: async (csrfToken, id, { draftVersion, generation, mode }) =>
      shaped<PublishedRevision>(
        await write('POST', `${set(id)}/publish`, csrfToken, { draft_version: draftVersion, ...(mode === 'immediate' ? { rollout: { mode } } : {}) }, { 'If-Match': quoted(generation) }),
        (d) => typeof d.generation === 'number' && typeof d.content_sha256 === 'string',
      ),
    rollback: async (csrfToken, id, { generation, currentGeneration, draftVersion }) =>
      shaped<RollbackResult>(
        await write('POST', `${set(id)}/rollback`, csrfToken, { generation, reset_draft: draftVersion !== null, draft_version: draftVersion }, { 'If-Match': quoted(currentGeneration) }),
        (d) => typeof d.generation === 'number' && typeof d.content_sha256 === 'string' && isRecord(d.rollout) && typeof d.draft_differs === 'boolean',
      ),
    haltRollout: (csrfToken, id, rolloutId, version) => rolloutAction('halt', csrfToken, id, rolloutId, version),
    promoteRollout: (csrfToken, id, rolloutId, version) => rolloutAction('promote', csrfToken, id, rolloutId, version),
    putPolicy: async (csrfToken, id, { canarySoakSeconds, maxStaleSeconds, version }) =>
      shaped<RolloutPolicy>(
        await write('PUT', `${set(id)}/policy`, csrfToken, { canary_soak_seconds: canarySoakSeconds, max_stale_seconds: maxStaleSeconds }, { 'If-Match': quoted(version) }),
        (d) => typeof d.version === 'number' && typeof d.canary_soak_seconds === 'number',
      ),
    createSet: async (csrfToken, name) =>
      shaped<SetSummary>(
        await write('POST', managed('/sets'), csrfToken, { name }),
        (d) => typeof d.id === 'string' && typeof d.name === 'string' && typeof d.generation === 'number',
      ),
  };
}
