import type { ManagedApi } from './ManagedApi';
import type { DraftRead, Revision, SetSummary } from './types';
import { usePolled, type Polled } from './usePolled';

export interface BoundaryData {
  /** Null for a viewer: the draft is an editor's. */
  draft: DraftRead | null;
  /** The set as the control plane reports it now (the generation the base revision is read at). */
  set: SetSummary;
  /** The current revision; null for a set that was never published. */
  revision: Revision | null;
}

/**
 * Until a read answers, it is tried again by itself: `usePolled` doubles the interval after each failure (never past 60 s),
 * so this interval gives 5 s, 10 s, 20 s, 40 s, then every minute. The first answer ends the polling (`done`): the editors
 * own the draft from then on, and a second read would only compete with them.
 */
const BOUNDARY_INTERVAL_MS = 2_500;
/** The wait before the first retry. */
export const BOUNDARY_RETRY_MS = BOUNDARY_INTERVAL_MS * 2;

type Part = 'draft' | 'revision';
const failedAt = new WeakMap<object, Part>();

/** Which read an error of the boundary came from: the current revision, or the draft and the set. Null for an error that did not. */
export function failedPart(error: unknown): Part | null {
  return typeof error === 'object' && error !== null ? (failedAt.get(error) ?? null) : null;
}

async function tagged<T>(part: Part, read: Promise<T>): Promise<T> {
  try {
    return await read;
  } catch (error) {
    // The error itself is kept (its status and code decide what the page says); the part is remembered beside it.
    if (typeof error === 'object' && error !== null) failedAt.set(error, part);
    throw error;
  }
}

/** Everything the boundary needs, read together and once; a failed read is retried soon, and again with a longer wait. */
export function useBoundaryData(api: ManagedApi, setId: string, wantDraft: boolean): Polled<BoundaryData> {
  return usePolled(
    async (read) => {
      const [draft, set] = await Promise.all([wantDraft ? tagged('draft', api.getDraft(setId, read)) : Promise.resolve(null), tagged('draft', api.getSet(setId, read))]);
      const revision = set.generation > 0 ? await tagged('revision', api.getRevision(setId, set.generation, read)) : null;
      return { draft, set, revision };
    },
    `boundary:${setId}:${wantDraft ? 'draft' : 'revision'}`,
    { intervalMs: BOUNDARY_INTERVAL_MS, done: () => true },
  );
}
