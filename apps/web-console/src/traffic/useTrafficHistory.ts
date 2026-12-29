import { useEffect, useMemo, useState } from 'react';
import { endsSession } from '../api/client';
import type { TrafficHistoryResponse } from '../api/types';
import { useRuntime } from '../local/Runtime';
import { exampleHistory } from './historyFixture';

/** The history changes by the hour; asking more often brings nothing new. */
export const HISTORY_POLL_MS = 5 * 60_000;

/** The server's answer, `{available: false, reason: 'request_failed'}` when the console did not answer, or null while the first answer for this route is on its way. */
export type TrafficHistoryView = TrafficHistoryResponse | null;

export const browserTimeZone = (): string => Intl.DateTimeFormat().resolvedOptions().timeZone;

/**
 * The traffic history for `route` (all routes when undefined): asked at once, then every 5 minutes while mounted
 * and the tab is visible, and again at once when the tab becomes visible. In example mode (no console) it is the
 * deterministic fixture over `exampleRoutes`.
 */
export function useTrafficHistory(route: string | undefined, exampleRoutes: readonly string[]): TrafficHistoryView {
  const api = useRuntime()?.api;
  // Kept with the route it answers, so a route switch never shows the old route's numbers.
  const [state, setState] = useState<{ route: string | undefined; view: TrafficHistoryResponse } | null>(null);
  const [mountedAt] = useState(() => Date.now());
  useEffect(() => {
    if (!api) return;
    let current = true;
    let inflight = false;
    const load = async () => {
      if (inflight) return;
      inflight = true;
      try {
        const view = await api.getTrafficHistory(route);
        if (current) setState({ route, view });
      } catch (error) {
        if (current && !endsSession(error)) setState({ route, view: { available: false, reason: 'request_failed' } });
      } finally {
        inflight = false;
      }
    };
    void load();
    const timer = setInterval(() => {
      if (!document.hidden) void load();
    }, HISTORY_POLL_MS);
    const onVisible = () => {
      if (!document.hidden) void load();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      current = false;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [api, route]);
  const routesKey = exampleRoutes.join('\n');
  // eslint-disable-next-line react-hooks/exhaustive-deps -- `routesKey` stands for the contents of `exampleRoutes`
  const example = useMemo(() => exampleHistory(mountedAt, browserTimeZone(), exampleRoutes, route), [mountedAt, routesKey, route]);
  if (!api) return example;
  return state !== null && state.route === route ? state.view : null;
}
