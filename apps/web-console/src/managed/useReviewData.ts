import { publishStrings } from '../i18n/managedPublish';
import { FLEET_NODES_PAGE, loadAllNodes } from './useSetFleet';
import type { ManagedApi, ReadOptions } from './ManagedApi';
import type { DraftRead, Revision, RolloutPolicy, SetSummary } from './types';
import { usePolled, type Polled } from './usePolled';

/** How many registered nodes are canaries. `unknown` when the list could not be read whole: the page then says so. */
export type CanaryCount = { kind: 'known'; count: number } | { kind: 'unknown' };

/** What the review page shows, read together so that its parts describe one moment. */
export interface ReviewSnapshot {
  draft: DraftRead;
  set: SetSummary;
  /** The current revision; null for a set that was never published. */
  revision: Revision | null;
  policy: RolloutPolicy;
  canary: CanaryCount;
  readAt: number;
}

async function countCanary(api: ManagedApi, setId: string, read: ReadOptions): Promise<CanaryCount> {
  try {
    const first = await api.listNodes(setId, { limit: FLEET_NODES_PAGE }, read);
    const all = await loadAllNodes(first, (after) => api.listNodes(setId, { after, limit: FLEET_NODES_PAGE }, read));
    // A list that is not whole (pages that disagree, or more than the reader takes) is not a count.
    return all.next_after === null ? { kind: 'known', count: all.items.filter((n) => n.canary).length } : { kind: 'unknown' };
  } catch {
    return { kind: 'unknown' };
  }
}

/**
 * The burst of spec section 9: the draft, the set summary (current generation), the current revision, the policy and
 * the canary count. The draft, the set, the policy and the revision decide the page, so their failure fails the
 * read; the node list only feeds a sentence, so its failure is "could not count".
 */
export async function readReview(api: ManagedApi, setId: string, read: ReadOptions): Promise<ReviewSnapshot> {
  const [draft, set, policy, canary] = await Promise.all([
    api.getDraft(setId, read),
    api.getSet(setId, read),
    api.getPolicy(setId, read),
    countCanary(api, setId, read),
  ]);
  const revision = set.generation > 0 ? await api.getRevision(setId, set.generation, read) : null;
  return { draft, set, revision, policy, canary, readAt: Date.now() };
}

const ONE_DAY_MS = 24 * 60 * 60_000;

/** Reads the review once when the page opens; `refresh()` reads it again (the dialog does, and so does "Refresh"). */
export function useReviewData(api: ManagedApi, setId: string): Polled<ReviewSnapshot> {
  return usePolled((read) => readReview(api, setId, read), `review:${setId}`, { intervalMs: ONE_DAY_MS, done: () => true });
}

/** What publishing will do, in plain words (spec section 9): which nodes get it first, or that every node gets it at once. */
export function publishEffect(review: ReviewSnapshot): string {
  const t = publishStrings.publish;
  const generation = review.set.generation + 1;
  if (review.canary.kind === 'unknown') return t.effectUnknown(generation);
  return review.canary.count === 0 ? t.effectNone : t.effectCanary(generation, review.canary.count, review.policy.canary_soak_seconds);
}
