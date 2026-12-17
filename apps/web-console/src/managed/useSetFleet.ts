import { useMemo } from 'react';
import { localTime } from '../pages/managed/format';
import { deriveFleetState, type FleetState } from './fleet';
import type { Limiter } from './limiter';
import type { ManagedApi, ReadOptions } from './ManagedApi';
import type { FleetNode, NodesResponse, RolloutDetail, RolloutSummary } from './types';
import { usePolled, type Polled } from './usePolled';

export const FLEET_POLL_MS = 10_000;
/** The control plane allows up to 500 nodes a page. */
export const NODES_PAGE = 500;
/** At most this many pages are read for one set (5000 nodes). A set with more is shown as Unknown, never as Active. */
export const MAX_NODE_PAGES = 10;

export interface FleetSnapshot {
  /** Every node when the whole list was read (`next_after` null); otherwise the first page, and the state is Unknown. */
  nodes: NodesResponse;
  /** The newest rollout, if the set has one. */
  rollout: RolloutSummary | null;
  /** The newest rollout's detail, read only while it is a canary (for the gate and the promotion time). */
  detail: RolloutDetail | null;
}

const sameDesired = (a: NodesResponse['desired'], b: NodesResponse['desired']) =>
  a.set_id === b.set_id && a.epoch === b.epoch && a.generation === b.generation && a.content_sha256 === b.content_sha256;

/**
 * Reads every page of a set's nodes. The pages are one list only if they agree: when a later page names a
 * different desired revision, repeats a node, or the cursor does not advance, or when the bound is reached,
 * the first page comes back with its `next_after` still set. `deriveFleetState` then cannot confirm that every
 * node runs the target, so the badge says Unknown. A failed page rejects the whole read.
 */
async function loadAllNodes(first: NodesResponse, readPage: (after: string) => Promise<NodesResponse>): Promise<NodesResponse> {
  if (first.next_after === null) return first;
  const items: FleetNode[] = [...first.items];
  const seen = new Set(items.map((node) => node.node_id));
  if (seen.size !== items.length) return first;
  let cursor: string | null = first.next_after;
  for (let pages = 1; cursor !== null && pages < MAX_NODE_PAGES; pages += 1) {
    const page = await readPage(cursor);
    if (!sameDesired(first.desired, page.desired) || page.next_after === cursor) return first;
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
export async function loadFleet(api: ManagedApi, setId: string, options: ReadOptions = {}, limiter?: Limiter): Promise<FleetSnapshot> {
  const queued = <T,>(task: () => Promise<T>) => (limiter ? limiter.run(task) : task());
  const [first, rollouts] = await Promise.all([
    queued(() => api.listNodes(setId, { limit: NODES_PAGE }, options)),
    queued(() => api.listRollouts(setId, { limit: 1 }, options)),
  ]);
  const nodes = await loadAllNodes(first, (after) => queued(() => api.listNodes(setId, { after, limit: NODES_PAGE }, options)));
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
  const polled = usePolled((read) => loadFleet(api, set.id, read, limiter), `fleet:${set.id}:${set.generation}`, { intervalMs: FLEET_POLL_MS, enabled });
  const { data, error, updatedAt } = polled;
  const fleet = useMemo(() => {
    if (!data && error === null) return null;
    return deriveFleetState({
      generation: set.generation,
      rollout: data?.rollout ?? null,
      // The detail only speaks for a canary; for any other state the gate is derived from the nodes.
      gateSince: data?.detail && data.detail.state === 'canary' ? data.detail.gate_since : undefined,
      promoteAfter: data?.detail?.promote_after ?? null,
      nodes: data?.nodes ?? null,
      failed: error !== null,
      now: updatedAt ?? 0,
      formatTime: localTime,
    });
  }, [data, error, set.generation, updatedAt]);
  return { ...polled, fleet };
}
