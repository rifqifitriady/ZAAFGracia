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

const ONCE = 60 * 60_000;

/**
 * Everything the boundary needs, read together and once. Polling is off after the first answer (`done`): the editors own
 * the draft from then on, and a second read would only compete with them. A failure is retried with the usual backoff.
 */
export function useBoundaryData(api: ManagedApi, setId: string, wantDraft: boolean): Polled<BoundaryData> {
  return usePolled(
    async (read) => {
      const [draft, set] = await Promise.all([wantDraft ? api.getDraft(setId, read) : Promise.resolve(null), api.getSet(setId, read)]);
      const revision = set.generation > 0 ? await api.getRevision(setId, set.generation, read) : null;
      return { draft, set, revision };
    },
    `boundary:${setId}:${wantDraft ? 'draft' : 'revision'}`,
    { intervalMs: ONCE, done: () => true },
  );
}
