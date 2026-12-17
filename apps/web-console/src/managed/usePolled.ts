import { useCallback, useEffect, useRef, useState } from 'react';
import { isSessionEnded, isUnreachable } from './managedErrors';
import type { ReadOptions } from './ManagedApi';

export const MAX_BACKOFF_MS = 60_000;
/** Two missed polls make a view stale (spec section 14). */
export const STALE_AFTER_FAILURES = 2;

export interface Polled<T> {
  data: T | null;
  error: unknown;
  /** True until the first answer or failure. */
  loading: boolean;
  /** Epoch ms of the last successful fetch. */
  updatedAt: number | null;
  failures: number;
  /** Two missed polls, or the control plane said it is unreachable: show the data "as of T" and block actions. */
  stale: boolean;
  /** The console server ended the session: polling stopped. */
  ended: boolean;
  refresh: () => Promise<void>;
}

export interface PolledOptions<T> {
  intervalMs: number;
  /** False pauses everything (a page that is not shown). */
  enabled?: boolean;
  /** Stop polling once the answer satisfies this (a terminal rollout). */
  done?: (data: T) => boolean;
  now?: () => number;
}

/**
 * Loads `fetcher` now and then every `intervalMs`. It pauses while the tab is hidden, backs off by x2 up to
 * 60 s after a failure, keeps the last good data on screen, never moves focus, and stops on a 401 only: a 503
 * (the identity provider is down, the control plane is unreachable) is an ordinary failure that is retried.
 *
 * The fetcher is called with `{ poll: true }` for every background refresh (a timer tick, a tab shown again)
 * and with `{}` for the load on mount and for `refresh()`, which are the user's own: pass the options on to the
 * API call so the console server does not count a poll as activity and restart the idle timer.
 *
 * `fetcher` is read through a ref: pass a new function when its inputs change and use `key` to restart.
 */
export function usePolled<T>(fetcher: (options: ReadOptions) => Promise<T>, key: string, options: PolledOptions<T>): Polled<T> {
  const { intervalMs, enabled = true } = options;
  const [state, setState] = useState<Omit<Polled<T>, 'refresh' | 'stale'>>({
    data: null,
    error: null,
    loading: true,
    updatedAt: null,
    failures: 0,
    ended: false,
  });
  const latest = useRef({ fetcher, done: options.done, now: options.now });
  useEffect(() => {
    latest.current = { fetcher, done: options.done, now: options.now };
  });
  const runner = useRef<() => Promise<void>>(() => Promise.resolve());

  useEffect(() => {
    // A new key is a new subject: forget the old data instead of showing it under the new heading.
    setState({ data: null, error: null, loading: true, updatedAt: null, failures: 0, ended: false });
  }, [key]);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let failures = 0;
    let finished = false;
    let inFlight = false;

    const schedule = () => {
      clearTimeout(timer);
      if (!alive || finished) return;
      const delay = Math.min(intervalMs * 2 ** failures, MAX_BACKOFF_MS);
      timer = setTimeout(() => void run(true), delay);
    };

    const run = async (poll: boolean) => {
      if (!alive || finished || inFlight) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        schedule();
        return;
      }
      inFlight = true;
      try {
        const data = await latest.current.fetcher(poll ? { poll: true } : {});
        if (!alive) return;
        failures = 0;
        const at = (latest.current.now ?? Date.now)();
        setState({ data, error: null, loading: false, updatedAt: at, failures: 0, ended: false });
        if (latest.current.done?.(data)) finished = true;
      } catch (error) {
        if (!alive) return;
        if (isSessionEnded(error)) {
          finished = true;
          setState((s) => ({ ...s, error, loading: false, ended: true }));
          return;
        }
        failures += 1;
        setState((s) => ({ ...s, error, loading: false, failures }));
      } finally {
        inFlight = false;
      }
      schedule();
    };

    runner.current = async () => {
      failures = 0;
      finished = false;
      clearTimeout(timer);
      await run(false);
    };
    const onVisible = () => {
      if (document.visibilityState === 'visible') void run(true);
    };
    document.addEventListener('visibilitychange', onVisible);
    void run(false);
    return () => {
      alive = false;
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [key, intervalMs, enabled]);

  const refresh = useCallback(() => runner.current(), []);
  const stale = state.failures >= STALE_AFTER_FAILURES || (state.error !== null && isUnreachable(state.error));
  return { ...state, stale, refresh };
}
