import { useEffect, useMemo, useRef } from 'react';
import { localTime } from '../pages/managed/format';
import { deriveFleetState, type FleetState } from './fleet';
import type { Limiter } from './limiter';
import type { ManagedApi, ReadOptions } from './ManagedApi';
import type { FleetNode, NodesResponse, RolloutDetail, RolloutSummary } from './types';
import { usePolled, type Polled } from './usePolled';

export const FLEET_POLL_MS = 10_000;
/** The `limit` of a nodes panel that shows one page of nodes and says "Showing 100 of N" (spec section 12). */
export const NODES_PAGE = 100;
/** The page size of the fleet reader, which reads every page: the most the control plane allows. */
export const FLEET_NODES_PAGE = 500;
/**
 * The fleet reader reads at most this many pages for one set (5000 nodes). Exactly this many pages that end
 * the list are complete (the state can be Active); a set that needs one more is Unknown, never Active.
 */
export const MAX_FLEET_NODE_PAGES = 10;

export interface FleetSnapshot {
  /** Every node when the whole list was read (`next_after` null); otherwise what was read, with `next_after` set, and the state is Unknown. */
  nodes: NodesResponse;
  /** The newest rollout, if the set has one. */
  rollout: RolloutSummary | null;
  /** The newest rollout's detail, read only while it is a canary (for the gate and the promotion time). */
  detail: RolloutDetail | null;
}

const sameDesired = (a: NodesResponse['desired'], b: NodesResponse['desired']) =>
  a.set_id === b.set_id && a.epoch === b.epoch && a.generation === b.generation && a.content_sha256 === b.content_sha256;

/** Two pages of one list agree on the revision, the number of registered nodes and the newest rollout's state. */
const sameSnapshot = (a: NodesResponse, b: NodesResponse) =>
  sameDesired(a.desired, b.desired) && a.summary.registered === b.summary.registered && (a.rollout?.state ?? null) === (b.rollout?.state ?? null);

/**
 * Reads every page of a set's nodes. The pages are one list only if they agree: when a later page names a
 * different desired revision, registered count or rollout state, repeats a node, or the cursor does not
 * advance, the first page comes back as it was, with its `next_after` still set. When the bound is reached the
 * nodes read so far come back, also with `next_after` still set. In both cases `deriveFleetState` cannot
 * confirm that every node runs the target, so the badge says Unknown. A failed page rejects the whole read.
 */
export async function loadAllNodes(first: NodesResponse, readPage: (after: string) => Promise<NodesResponse>): Promise<NodesResponse> {
  if (first.next_after === null) return first;
  const items: FleetNode[] = [...first.items];
  const seen = new Set(items.map((node) => node.node_id));
  if (seen.size !== items.length) return first;
  let cursor: string | null = first.next_after;
  for (let pages = 1; cursor !== null && pages < MAX_FLEET_NODE_PAGES; pages += 1) {
    const page = await readPage(cursor);
    if (!sameSnapshot(first, page) || page.next_after === cursor) return first;
    for (const node of page.items) {
      if (seen.has(node.node_id)) return first;
      seen.add(node.node_id);
      items.push(node);
    }
    cursor = page.next_after;
  }
  return { ...first, items, next_after: cursor };
}

/**
 * One read of everything the fleet state needs: all the nodes (paged), the newest rollout and, for a canary,
 * its detail. `options` goes to every call (a poll is marked on each one), and `limiter` queues each call so a
 * table of rows stays under the console server's limit of calls in flight.
 */
export async function loadFleet(
  api: ManagedApi,
  setId: string,
  options: ReadOptions = {},
  limiter?: Limiter,
  /** Asked when a queued call's turn comes: false skips the call (the row went away or restarted). */
  wanted?: () => boolean,
): Promise<FleetSnapshot> {
  const queued = <T,>(task: () => Promise<T>) => (limiter ? limiter.run(task, wanted) : task());
  const [first, rollouts] = await Promise.all([
    queued(() => api.listNodes(setId, { limit: FLEET_NODES_PAGE }, options)),
    queued(() => api.listRollouts(setId, { limit: 1 }, options)),
  ]);
  const nodes = await loadAllNodes(first, (after) => queued(() => api.listNodes(setId, { after, limit: FLEET_NODES_PAGE }, options)));
  const rollout = rollouts.items[0] ?? null;
  const detail = rollout?.state === 'canary' ? (await queued(() => api.getRollout(setId, rollout.id, options))).rollout : null;
  return { nodes, rollout, detail };
}

export interface SetFleet extends Polled<FleetSnapshot> {
  fleet: FleetState | null;
}

/**
 * The derived fleet state of a set (spec section 10), polled every 10 s. With no data and a failed first
 * fetch it is Unknown; after that the last data stays and `stale` says it is old. `limiter` queues the
 * reads of a table's rows. The poll is keyed by the set's generation: when a newer revision is published the
 * reading restarts at once, so the set and its rollout are never compared across two generations for long.
 */
export function useSetFleet(api: ManagedApi, set: { id: string; generation: number }, options: { limiter?: Limiter; enabled?: boolean } = {}): SetFleet {
  const { limiter, enabled = true } = options;
  const key = `fleet:${set.id}:${set.generation}`;
  // The key whose reads are wanted: a queued call of a row that went away, or of an older generation, is skipped.
  // This effect is declared before `usePolled`'s, so it has run when the first read is queued.
  const wantedKey = useRef<string | null>(null);
  useEffect(() => {
    wantedKey.current = key;
    return () => {
      wantedKey.current = null;
    };
  }, [key]);
  const polled = usePolled((read) => loadFleet(api, set.id, read, limiter, () => wantedKey.current === key), key, {
    intervalMs: FLEET_POLL_MS,
    enabled,
    // A new generation of the same set is a restart in the background, not something the user asked for.
    subject: `fleet:${set.id}`,
  });
  const { data, error, updatedAt } = polled;
  const fleet = useMemo(() => {
    if (!data && error === null) return null;
    const input = {
      generation: set.generation,
      rollout: data?.rollout ?? null,
      // The detail only speaks for a canary; for any other state the gate is derived from the nodes.
      gateSince: data?.detail && data.detail.state === 'canary' ? data.detail.gate_since : undefined,
      promoteAfter: data?.detail?.promote_after ?? null,
      failed: error !== null,
      now: updatedAt ?? 0,
      formatTime: localTime,
    };
    try {
      return deriveFleetState({ ...input, nodes: data?.nodes ?? null });
    } catch {
      // An answer that is not shaped like one (a field missing, a list that is not a list) is not a state to
      // guess at: the badge says Unknown instead of the page failing to render.
      return deriveFleetState({ ...input, nodes: null });
    }
  }, [data, error, set.generation, updatedAt]);
  return { ...polled, fleet };
}
