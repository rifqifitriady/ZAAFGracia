import { useCallback, useEffect, useRef, useState } from 'react';
import { isSessionEnded, isUnreachable } from './managedErrors';
import { Aborted, type ReadOptions } from './ManagedApi';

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
  /**
   * The subject the key belongs to, when the key is the subject plus a version (`fleet:<set>:<generation>`).
   * A change of key inside the same subject, after that subject has answered, is a restart the user did not
   * ask for: it is made as a background read (marked as a poll). A new subject, and the first load of a page,
   * stay the user's own. Without it every key is its own subject.
   *
   * Only for a key that changes by itself (the version of a set that someone else published). Never name a
   * `subject` for a key the user can change (a revision they pick, a filter, a page): that key change would be
   * sent as a poll, and the console server would not count it as activity.
   */
  subject?: string;
  /** False pauses everything (a page that is not shown). */
  enabled?: boolean;
  /** Stop polling once the answer satisfies this (a terminal rollout). */
  done?: (data: T) => boolean;
  /**
   * Stop polling when a failure satisfies this (a definitive answer such as "not found": asking again every
   * minute cannot change it). The error stays on screen; `refresh()` reads again. A 401 always stops.
   */
  stopOnError?: (error: unknown) => boolean;
  now?: () => number;
}

type CoreState<T> = Omit<Polled<T>, 'refresh' | 'stale'> & { key: string };

function fresh<T>(key: string): CoreState<T> {
  return { key, data: null, error: null, loading: true, updatedAt: null, failures: 0, ended: false };
}

/** The wait before the next attempt: the interval while healthy, then x2 per failure, never past 60 s. */
const delayAfter = (intervalMs: number, failures: number) =>
  failures === 0 ? intervalMs : Math.max(intervalMs, Math.min(intervalMs * 2 ** failures, MAX_BACKOFF_MS));

/**
 * Loads `fetcher` now and then every `intervalMs`. It pauses while the tab is hidden, backs off by x2 up to
 * 60 s after a failure (an interval the caller sets above 60 s is kept), keeps the last good data on screen,
 * never moves focus, and stops on a 401 only: a 503 (the identity provider is down, the control plane is
 * unreachable) is an ordinary failure that is retried.
 *
 * The fetcher is called with `{ poll: true }` for every background read (a timer tick, a tab shown again,
 * a restart caused by a changed interval, `enabled` or a new version of the same `subject`) and with `{}` for
 * the first load of a key of a new subject and for `refresh()`, which are the user's own: pass the options on to the API call so the console server does not
 * count a poll as activity and restart the idle timer. The options also carry an `AbortSignal`: pass them on, and the read stops when it is superseded or the page goes away.
 *
 * The newest request wins: `refresh()` always starts a new request, even when a poll is in flight, and the
 * answer of an older request never replaces a newer one, and the promise of `refresh()` resolves when the newest
 * request settles. A failed `refresh()` counts as a missed poll; only an answer clears the count, and the count survives
 * a restart on the same key (a changed interval, `enabled` switched off and on). Nothing is applied
 * after unmount or a key change.
 * `fetcher` is read through a ref: pass a new function when its inputs change and use `key` to restart.
 */
export function usePolled<T>(fetcher: (options: ReadOptions) => Promise<T>, key: string, options: PolledOptions<T>): Polled<T> {
  const { intervalMs, enabled = true } = options;
  const [state, setState] = useState<CoreState<T>>(() => fresh<T>(key));
  const latest = useRef({ fetcher, done: options.done, stopOnError: options.stopOnError, now: options.now });
  useEffect(() => {
    latest.current = { fetcher, done: options.done, stopOnError: options.stopOnError, now: options.now };
  });
  const runner = useRef<() => Promise<void>>(() => Promise.resolve());
  const startedKey = useRef<string | null>(null);
  // The subject that last answered or failed: a key of the same subject is a restart, not a navigation.
  const startedSubject = useRef<string | null>(null);
  const subject = options.subject ?? key;
  // The missed polls of the current key. It lives here and not in the effect, so a restart caused by a changed
  // interval or `enabled` continues the count that the state (and its stale mark) already shows.
  const missed = useRef<{ key: string; count: number }>({ key, count: 0 });

  useEffect(() => {
    // A new key is a new subject: forget the old data instead of showing it under the new heading.
    setState(fresh<T>(key));
  }, [key]);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    if (missed.current.key !== key) missed.current = { key, count: 0 };
    let failures = missed.current.count;
    const setFailures = (count: number) => {
      failures = count;
      missed.current = { key, count };
    };
    let finished = false;
    let sequence = 0;
    let inFlight = 0;
    // The first load found the tab hidden: it is made as soon as the tab is shown, not one interval later.
    let loadWhenShown: 'initial' | 'restart' | null = null;
    // The newest request started, so a superseded `refresh()` can wait for the answer that replaced it.
    let newest: Promise<void> = Promise.resolve();
    const outstanding = new Set<AbortController>();

    // Exactly one timer is armed whenever polling is live and no request is the newest one in flight:
    // the newest request arms it when it settles, a tick that finds a request out arms it again.
    const schedule = () => {
      clearTimeout(timer);
      if (!alive || finished) return;
      timer = setTimeout(() => void run('poll'), delayAfter(intervalMs, failures));
    };

    // `initial` and `poll` wait for a visible tab and for a free line; `refresh` is the user's and never waits.
    // `restart` is a first load of a new version of a subject that already answered: it waits like `initial`
    // and is sent like a `poll`.
    const execute = async (mode: 'initial' | 'restart' | 'poll' | 'refresh'): Promise<void> => {
      if (!alive || (finished && mode !== 'refresh')) return;
      if (mode !== 'refresh') {
        if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
          if (mode === 'initial' || mode === 'restart') loadWhenShown = mode;
          else schedule();
          return;
        }
        // A request is out: look again after another interval rather than overlap it.
        if (inFlight > 0) {
          schedule();
          return;
        }
      }
      loadWhenShown = null;
      // Only a refresh can get here after the polling finished (a terminal answer or a 401): it starts again.
      // `failures` is not reset: a failed refresh counts like a failed poll, only an answer clears the count.
      finished = false;
      clearTimeout(timer);
      const mine = ++sequence;
      // The answer of an older request is ignored anyway: stop it instead of letting it finish.
      for (const older of outstanding) older.abort();
      const controller = new AbortController();
      outstanding.add(controller);
      inFlight += 1;
      try {
        const data = await latest.current.fetcher(mode === 'poll' || mode === 'restart' ? { poll: true, signal: controller.signal } : { signal: controller.signal });
        if (!alive || mine !== sequence) return;
        startedKey.current = key;
        startedSubject.current = subject;
        setFailures(0);
        const at = (latest.current.now ?? Date.now)();
        setState({ key, data, error: null, loading: false, updatedAt: at, failures: 0, ended: false });
        if (latest.current.done?.(data)) finished = true;
      } catch (error) {
        if (!alive || mine !== sequence) return;
        // A read that ended as cancelled, while this is still the newest request of a mounted hook, is neither an
        // answer nor a missed poll: nothing is shown or counted, and the next poll is still scheduled below.
        if (!(error instanceof Aborted)) {
          startedKey.current = key;
          startedSubject.current = subject;
          if (isSessionEnded(error)) {
            finished = true;
            // A tick that found this request out may have armed a timer: nothing is polled after a 401.
            clearTimeout(timer);
            setState((s) => (s.key === key ? { ...s, error, loading: false, ended: true } : s));
            return;
          }
          const count = failures + 1;
          setFailures(count);
          setState((s) => (s.key === key ? { ...s, error, loading: false, failures: count } : s));
          if (latest.current.stopOnError?.(error)) {
            finished = true;
            return;
          }
        }
      } finally {
        inFlight -= 1;
        outstanding.delete(controller);
      }
      // Every path that reaches this line is the newest request: the others returned above.
      schedule();
    };

    const run = (mode: 'initial' | 'restart' | 'poll' | 'refresh'): Promise<void> => {
      const before = sequence;
      const request = execute(mode);
      if (sequence !== before) newest = request;
      return request;
    };

    runner.current = async () => {
      let waiting = run('refresh');
      await waiting;
      // A newer request may have replaced this one: the caller wants the answer that is shown.
      while (newest !== waiting) {
        waiting = newest;
        await waiting;
      }
    };
    const onVisible = () => {
      if (document.visibilityState === 'visible') void run(loadWhenShown ?? 'poll');
    };
    document.addEventListener('visibilitychange', onVisible);
    // The first load of a key is the user's own (they navigated); a restart on the same key is a background read.
    void run(startedKey.current === key ? 'poll' : startedSubject.current === subject ? 'restart' : 'initial');
    return () => {
      alive = false;
      for (const request of outstanding) request.abort();
      clearTimeout(timer);
      document.removeEventListener('visibilitychange', onVisible);
      runner.current = () => Promise.resolve();
    };
  }, [key, subject, intervalMs, enabled]);

  const refresh = useCallback(() => runner.current(), []);
  const view = state.key === key ? state : fresh<T>(key);
  const stale = view.failures >= STALE_AFTER_FAILURES || (view.error !== null && isUnreachable(view.error));
  return { data: view.data, error: view.error, loading: view.loading, updatedAt: view.updatedAt, failures: view.failures, ended: view.ended, stale, refresh };
}
