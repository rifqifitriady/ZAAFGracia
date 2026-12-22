import { ApiError, BackendUnavailable, NoAnswer } from '../api/client';
import type { GatewayConfig } from '../contract/native-config';
import { publishStrings } from '../i18n/managedPublish';
import { ServerDraftUnreadable, type DraftSyncApi } from '../local/LocalSync';
import type { ManagedApi } from './ManagedApi';
import { describeProblem } from './managedErrors';

const LISTS = ['listeners', 'routes', 'backends', 'policies', 'plugins'] as const;
const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);

/**
 * The document as the editors need it, or null. The schema requires the five lists, so a draft that passed the
 * control plane's check always has them; one that did not (the control plane accepts any JSON object as a draft)
 * is not opened, and the page offers to start again from the current revision. Nothing is filled in: a draft the
 * editors "repaired" on opening would differ from the server's and be saved without the user having edited it.
 */
export function editableConfig(document: unknown): GatewayConfig | null {
  if (!isRecord(document) || !isRecord(document.spec)) return null;
  const spec = document.spec;
  for (const key of LISTS) {
    const list = spec[key];
    if (!Array.isArray(list) || !list.every(isRecord)) return null;
  }
  return document as unknown as GatewayConfig;
}

/** The server holds no document, or one the editors cannot open. It carries the version, so a conflict can still be resolved. */
export class DraftNotEditable extends ServerDraftUnreadable {
  constructor(
    readonly reason: 'empty' | 'shape',
    version: number,
  ) {
    super(version, publishStrings.draft.notEditable(reason));
    this.name = 'DraftNotEditable';
  }
}

/**
 * Our own text for an error, and nothing else changed: an ApiError stays an ApiError with its status and code
 * (the sync reads 412 and 401), so only the message the page may show is replaced. The text the local client puts
 * on a missing answer talks about the local console; the managed pages never show it.
 */
function plain(error: unknown): unknown {
  if (error instanceof ApiError) return new ApiError(error.status, error.code, describeProblem(error).text, error.body, error.retryAfter);
  if (error instanceof NoAnswer || error instanceof BackendUnavailable) return new Error(describeProblem(error).text);
  return error;
}

const translated =
  <A extends unknown[], R>(call: (...args: A) => Promise<R>) =>
  async (...args: A): Promise<R> => {
    try {
      return await call(...args);
    } catch (error) {
      throw plain(error);
    }
  };

/**
 * The managed console's draft behind the interface `LocalSyncProvider` already speaks. `base` is what Reset and the
 * "changed" markers compare with: the current revision, or the bundled example for a set that was never published.
 */
export function managedDraftApi({ api, csrfToken, setId, base }: { api: ManagedApi; csrfToken: string; setId: string; base: GatewayConfig }): DraftSyncApi {
  return {
    getDraft: translated(async () => {
      const read = await api.getDraft(setId);
      if (read.document === null) throw new DraftNotEditable('empty', read.version);
      const draft = editableConfig(read.document);
      if (!draft) throw new DraftNotEditable('shape', read.version);
      return { version: read.version, draft, base };
    }),
    putDraft: translated(async (json: string, version: number) => {
      const saved = await api.putDraft(csrfToken, setId, JSON.parse(json) as unknown, version);
      return { version: saved.version };
    }),
    // No `If-Match`: a draft that moved on is reported through the version in the answer (`serverMovedOn`).
    validate: translated(async () => {
      const result = await api.validateDraft(csrfToken, setId);
      return { version: result.draft_version, valid: result.valid, errors: result.errors };
    }),
    explain: async () => {
      throw new Error(publishStrings.draft.explainUnavailable);
    },
  };
}
