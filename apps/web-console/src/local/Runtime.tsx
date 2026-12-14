import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { endsSession, type ConsoleApi } from '../api/client';
import type { RuntimeResponse } from '../api/types';
import { useDraft } from '../draft/DraftProvider';

/** Poll interval while a page that shows runtime state is open (spec §3.2). */
export const RUNTIME_POLL_MS = 5_000;
/** A runtime answer older than this is shown as stale. */
export const RUNTIME_STALE_MS = 15_000;

export interface Runtime {
  response: RuntimeResponse | null;
  /** Wall-clock ms of the last successful answer. */
  fetchedAt: number | null;
  error: string | null;
  /** True when the last successful answer is older than 15 s (or there is none yet). */
  stale: boolean;
  refresh: () => Promise<void>;
  /** Pages that show runtime state register while mounted; polling runs only while one is registered. */
  subscribe: () => () => void;
  /** Loads the server's diff base again after Apply, Rollback or Adopt and makes it the draft's base. */
  rebaseFromServer: () => Promise<void>;
  api: ConsoleApi;
}

const RuntimeContext = createContext<Runtime | null>(null);

/** Null in example mode. */
export function useRuntime(): Runtime | null {
  return useContext(RuntimeContext);
}

/** Keeps runtime state fresh (every 5 s) while the calling component is mounted. */
export function useRuntimePolling(): void {
  const subscribe = useRuntime()?.subscribe;
  useEffect(() => subscribe?.(), [subscribe]);
}

export function RuntimeProvider({ api, children }: { api: ConsoleApi; children: ReactNode }) {
  const { dispatch } = useDraft();
  const [state, setState] = useState<{ response: RuntimeResponse | null; fetchedAt: number | null; error: string | null }>({
    response: null,
    fetchedAt: null,
    error: null,
  });
  const [subscribers, setSubscribers] = useState(0);
  const [now, setNow] = useState(() => Date.now());
  // One request at a time: a slow answer is never overtaken or doubled by the next tick.
  const inflight = useRef<Promise<void> | null>(null);
  const fetchedAtRef = useRef<number | null>(null);

  const refresh = useCallback((): Promise<void> => {
    if (inflight.current) return inflight.current;
    const run = (async () => {
      try {
        const response = await api.getRuntime();
        const at = Date.now();
        fetchedAtRef.current = at;
        setState({ response, fetchedAt: at, error: null });
        setNow(at);
      } catch (error) {
        if (endsSession(error)) return; // the console returns to sign-in; keep the last known state
        setState((s) => ({ ...s, error: error instanceof Error ? error.message : String(error) }));
      } finally {
        inflight.current = null;
      }
    })();
    inflight.current = run;
    return run;
  }, [api]);

  const subscribe = useCallback(() => {
    setSubscribers((n) => n + 1);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      setSubscribers((n) => n - 1);
    };
  }, []);

  const rebaseFromServer = useCallback(async () => {
    const draft = await api.getDraft();
    dispatch({ type: 'rebase', base: draft.base });
  }, [api, dispatch]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // The clock behind `stale`; it only re-renders this provider, not a request.
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), RUNTIME_POLL_MS);
    return () => clearInterval(timer);
  }, []);

  // Polling runs only while a page that shows runtime state is mounted, and not while the tab is hidden.
  useEffect(() => {
    if (subscribers === 0) return;
    const tick = () => {
      if (!document.hidden) void refresh();
    };
    // A page opened after a quiet spell, or a tab shown again, should not wait for the next tick.
    const old = () => fetchedAtRef.current === null || Date.now() - fetchedAtRef.current >= RUNTIME_POLL_MS;
    if (old()) tick();
    const timer = setInterval(tick, RUNTIME_POLL_MS);
    const onVisible = () => {
      if (!document.hidden && old()) void refresh();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [subscribers, refresh]);

  const stale = state.fetchedAt === null || now - state.fetchedAt > RUNTIME_STALE_MS;
  const value = useMemo<Runtime>(
    () => ({ ...state, stale, refresh, subscribe, rebaseFromServer, api }),
    [state, stale, refresh, subscribe, rebaseFromServer, api],
  );
  return <RuntimeContext.Provider value={value}>{children}</RuntimeContext.Provider>;
}
