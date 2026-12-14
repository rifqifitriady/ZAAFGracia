import { useEffect, useState } from 'react';
import { endsSession } from '../api/client';
import type { TrafficResponse, TrafficWindow } from '../api/types';
import { useRuntime } from '../local/Runtime';

/** The console scrapes gatewayd every 5 s; asking more often brings nothing new. */
export const TRAFFIC_POLL_MS = 5_000;

/**
 * What a traffic view shows: the server's answer, `{available: false, reason: 'request_failed'}` when the
 * console itself did not answer, or null while the first answer for this window is on its way (and always
 * in example mode).
 */
export type TrafficView = TrafficResponse | null;

/** Live traffic for `window`, asked at once and then every 5 s while mounted and the tab is visible; again at once when the tab becomes visible. */
export function useTraffic(window: TrafficWindow): TrafficView {
  const api = useRuntime()?.api;
  // Kept with the window it answers, so a window switch never shows the old window's numbers.
  const [state, setState] = useState<{ window: TrafficWindow; view: TrafficResponse } | null>(null);
  useEffect(() => {
    if (!api) return;
    let current = true;
    let inflight = false;
    const load = async () => {
      if (inflight) return; // a slow answer is never overtaken or doubled by the next tick
      inflight = true;
      try {
        const view = await api.getTraffic(window);
        if (current) setState({ window, view });
      } catch (error) {
        // A lost session returns to sign-in through the guard; anything else is the console not answering.
        if (current && !endsSession(error)) setState({ window, view: { available: false, reason: 'request_failed' } });
      } finally {
        inflight = false;
      }
    };
    void load();
    const timer = setInterval(() => {
      if (!document.hidden) void load();
    }, TRAFFIC_POLL_MS);
    // Back in a tab that was hidden: show fresh numbers now, not the old chart until the next tick.
    const onVisible = () => {
      if (!document.hidden) void load();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      current = false;
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [api, window]);
  return state?.window === window ? state.view : null;
}
