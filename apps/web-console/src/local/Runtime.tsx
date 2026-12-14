import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { endsSession, type ConsoleApi } from '../api/client';
import type { RuntimeResponse } from '../api/types';
import { useDraft } from '../draft/DraftProvider';

/** Poll interval while a page that shows runtime state is open (spec §3.2). */
export const RUNTIME_POLL_MS = 5_000;
/** A runtime answer older than this is shown as stale. */
export const RUNTIME_STALE_MS = 15_000;

export interface RefreshOptions {
  /**
   * Wait for a request already in flight, then ask again. Use it after a write (Adopt, Apply,
   * Rollback): a request that started before the write may answer with the state from before it.
   */
  fresh?: boolean;
}

export interface Runtime {
  response: RuntimeResponse | null;
  error: string | null;
  /** True when the last successful answer is older than 15 s (or there is none yet). */
  stale: boolean;
  /**
   * True for 15 s after an answer reported a gatewayd restart. The server reports it in one cached
   * snapshot only, which a 5 s poll (or another tab) can miss or show for a moment.
   */
  restarted: boolean;
  refresh: (options?: RefreshOptions) => Promise<void>;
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

type Answer = { response: RuntimeResponse | null; error: string | null };

/** Which applied revision an answer reports; undefined without --admin-socket. */
function appliedKey(response: RuntimeResponse): string | null | undefined {
  if (!response.runtime) return undefined;
  const applied = response.runtime.applied;
  return applied ? `${applied.seq}:${applied.sha256}` : null;
}

export function RuntimeProvider({ api, children }: { api: ConsoleApi; children: ReactNode }) {
  const { dispatch } = useDraft();
  const [answer, setAnswer] = useState<Answer>({ response: null, error: null });
  // Wall-clock ms of the last successful answer. Kept out of the context value, so a poll that brings
  // the same answer re-renders nobody (only `stale` flipping does).
  const [fetchedAt, setFetchedAt] = useState<number | null>(null);
  const [stale, setStale] = useState(true);
  const [subscribers, setSubscribers] = useState(0);
  // One request at a time: a slow answer is never overtaken or doubled by the next tick.
  const inflight = useRef<Promise<void> | null>(null);
  const fetchedAtRef = useRef<number | null>(null);
  const [restartedAt, setRestartedAt] = useState<number | null>(null);
  // The applied revision the draft's base was last loaded for; undefined until the first answer.
  const baseFor = useRef<string | null | undefined>(undefined);
  const rebasing = useRef(false);

  const rebaseFromServer = useCallback(async () => {
    const draft = await api.getDraft();
    dispatch({ type: 'rebase', base: draft.base });
  }, [api, dispatch]);

  /**
   * The applied revision moved without this tab's own Apply, Rollback or Adopt: another tab, or a
   * reconcile the server finished on a poll (contract §7, §8). The server's diff base moved with it,
   * so the draft's base follows; the draft itself, unsaved input included, is kept. One at a time; a
   * failure keeps the old mark, so the next poll tries again.
   */
  const followApplied = useCallback(
    (key: string | null | undefined) => {
      if (key === undefined) return;
      if (baseFor.current === undefined) {
        // The first answer: the base came from the same server moments ago.
        baseFor.current = key;
        return;
      }
      if (key === baseFor.current || rebasing.current) return;
      rebasing.current = true;
      rebaseFromServer()
        .then(() => {
          baseFor.current = key;
        })
        .catch(() => undefined)
        .finally(() => {
          rebasing.current = false;
        });
    },
    [rebaseFromServer],
  );

  const fetchOnce = useCallback(async () => {
    try {
      const response = await api.getRuntime();
      followApplied(appliedKey(response));
      const at = Date.now();
      fetchedAtRef.current = at;
      if (response.runtime?.restarted) setRestartedAt(at);
      // The same answer as before keeps its identity: consumers and live regions see no change.
      setAnswer((previous) =>
        previous.error === null && previous.response !== null && JSON.stringify(previous.response) === JSON.stringify(response)
          ? previous
          : { response, error: null },
      );
      setFetchedAt(at);
      setStale(false);
    } catch (error) {
      if (endsSession(error)) return; // the console returns to sign-in; keep the last known state
      const message = error instanceof Error ? error.message : String(error);
      setAnswer((previous) => (previous.error === message ? previous : { ...previous, error: message }));
    }
  }, [api, followApplied]);

  const refresh = useCallback(
    async (options: RefreshOptions = {}): Promise<void> => {
      if (options.fresh && inflight.current) {
        // A request that may have started before the write; its answer is not trusted to be current.
        await inflight.current;
      }
      if (inflight.current) return inflight.current;
      // Started on the next microtask and stored first, so even a call that throws synchronously
      // cannot leave a settled promise behind as "in flight".
      const run: Promise<void> = Promise.resolve()
        .then(fetchOnce)
        .finally(() => {
          if (inflight.current === run) inflight.current = null;
        });
      inflight.current = run;
      return run;
    },
    [fetchOnce],
  );

  const subscribe = useCallback(() => {
    setSubscribers((n) => n + 1);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      setSubscribers((n) => n - 1);
    };
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // An answer turns stale exactly 15 s after it arrived: one timer per answer, no clock ticking.
  useEffect(() => {
    if (fetchedAt === null) return;
    const timer = setTimeout(() => setStale(true), Math.max(0, fetchedAt + RUNTIME_STALE_MS - Date.now()) + 1);
    return () => clearTimeout(timer);
  }, [fetchedAt]);

  // The restart notice ends 15 s after it was seen.
  useEffect(() => {
    if (restartedAt === null) return;
    const timer = setTimeout(() => setRestartedAt(null), Math.max(0, restartedAt + RUNTIME_STALE_MS - Date.now()));
    return () => clearTimeout(timer);
  }, [restartedAt]);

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

  const restarted = restartedAt !== null;
  const value = useMemo<Runtime>(
    () => ({ ...answer, stale, restarted, refresh, subscribe, rebaseFromServer, api }),
    [answer, stale, restarted, refresh, subscribe, rebaseFromServer, api],
  );
  return <RuntimeContext.Provider value={value}>{children}</RuntimeContext.Provider>;
}
