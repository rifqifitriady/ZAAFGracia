import type { ManagedApi } from './ManagedApi';
import { currentSet } from './shape';
import type { SetSummary } from './types';
import { FLEET_POLL_MS } from './useSetFleet';
import { usePolled, type Polled } from './usePolled';

/**
 * The deployment set a page works with, kept current. The set's own summary is polled (every 10 s), so a newer
 * generation (a publish by someone else) is seen and the page's other readings restart with it. An answer that is
 * not a readable set of at least the generation already known (no text id or name, a generation that is not a
 * number) is ignored: `known` stays. Pages use `set` and never the raw answer.
 */
export function useLiveSet(api: ManagedApi, known: SetSummary, options: { enabled?: boolean } = {}): { set: SetSummary; live: Polled<SetSummary> } {
  const live = usePolled((read) => api.getSet(known.id, read), `set:${known.id}`, { intervalMs: FLEET_POLL_MS, enabled: options.enabled ?? true });
  return { set: currentSet(live.data, known), live };
}
