import { useCallback, useEffect, useRef, useState } from 'react';
import { Aborted, type ReadOptions } from './ManagedApi';
import type { Page } from './types';

interface State<T> {
  /** The subject (`key`) these items belong to. */
  key: string;
  items: T[];
  next: number | null;
  error: unknown;
  /** The error of the last "Load more": what was loaded stays. */
  moreError: unknown;
  updatedAt: number | null;
}

export interface Paged<T> {
  items: T[];
  /** The `before` cursor of the next page; null when there is none. */
  next: number | null;
  /** First page of this subject not here yet. */
  loading: boolean;
  loadingMore: boolean;
  error: unknown;
  moreError: unknown;
  /** Epoch ms of the last successful first page. */
  updatedAt: number | null;
  /** A refresh failed and the rows of the last good read are still shown: they are "as of" `updatedAt`. */
  stale: boolean;
  loadMore: () => Promise<void>;
  /** Reads the first page again. The rows stay until it answers. */
  refresh: () => void;
}

const empty = <T,>(key: string): State<T> => ({ key, items: [], next: null, error: null, moreError: null, updatedAt: null });

/**
 * Newest-first pages with a `before` cursor and "Load more". `key` names the subject (a set and its
 * filters): a new key drops the old items. A failed refresh or Load more keeps what was loaded.
 * `idOf` removes a row that two overlapping pages both carry. A page that brings the cursor it was asked
 * for (or a larger one) ends the list: a server that repeats itself cannot keep "Load more" alive.
 *
 * Every read here is the user's own (opening the page, Load more, Refresh): `load` is called with the cursor and
 * `{ signal }`, and the caller passes that signal on and sends no poll mark. The signal is aborted when the
 * subject changes, on Refresh and at unmount; a read that ends as `Aborted` is not an error.
 */
export function usePaged<T>(load: (before: number | undefined, read: Required<Pick<ReadOptions, 'signal'>>) => Promise<Page<T>>, key: string, idOf: (item: T) => string | number, cursorOf?: (page: Page<T>) => number | null): Paged<T> {
  const [state, setState] = useState<State<T>>(() => empty<T>(''));
  const [tick, setTick] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const latest = useRef({ load, idOf, nextOf: cursorOf ?? ((page: Page<T>) => page.next_before) });
  useEffect(() => {
    latest.current = { load, idOf, nextOf: cursorOf ?? ((page: Page<T>) => page.next_before) };
  });
  // Counts the first-page reads: a "Load more" that was started before the newest one belongs to a list that
  // is no longer shown, and its page would leave a gap (or repeat rows) if it were added.
  const epoch = useRef(0);
  const moreOut = useRef(false);
  // A first-page read is out: the cursor still belongs to the list that is being replaced, so "Load more" waits.
  const refreshing = useRef(false);
  const controller = useRef<AbortController | null>(null);

  useEffect(() => {
    let alive = true;
    epoch.current += 1;
    // A "Load more" of the list that was shown before is of no concern to this one.
    moreOut.current = false;
    setLoadingMore(false);
    refreshing.current = true;
    controller.current?.abort();
    const mineController = new AbortController();
    controller.current = mineController;
    latest.current.load(undefined, { signal: mineController.signal }).then(
      (page) => {
        if (alive) refreshing.current = false;
        if (alive) setState({ key, items: page.items, next: latest.current.nextOf(page), error: null, moreError: null, updatedAt: Date.now() });
      },
      (error: unknown) => {
        if (alive) refreshing.current = false;
        // A failed refresh of the same subject keeps its rows; another subject starts empty.
        if (alive) setState((s) => ({ ...(s.key === key ? s : empty<T>(key)), error, moreError: null }));
      },
    );
    return () => {
      alive = false;
      mineController.abort();
    };
  }, [key, tick]);

  const cursor = state.key === key ? state.next : null;
  const loadMore = useCallback(async () => {
    if (cursor === null || moreOut.current || refreshing.current) return;
    const mine = epoch.current;
    moreOut.current = true;
    setLoadingMore(true);
    try {
      const page = await latest.current.load(cursor, { signal: controller.current?.signal ?? new AbortController().signal });
      if (epoch.current !== mine) return;
      const { idOf: id, nextOf } = latest.current;
      setState((s) => {
        if (s.key !== key) return s;
        const seen = new Set(s.items.map(id));
        const next = nextOf(page);
        return { ...s, items: [...s.items, ...page.items.filter((item) => !seen.has(id(item)))], next: next !== null && next >= cursor ? null : next, moreError: null };
      });
    } catch (error) {
      if (error instanceof Aborted) return;
      if (epoch.current === mine) setState((s) => (s.key === key ? { ...s, moreError: error } : s));
    } finally {
      // Only the newest list's "Load more" settles the flags: an older one must not free a newer one.
      if (epoch.current === mine) {
        moreOut.current = false;
        setLoadingMore(false);
      }
    }
  }, [key, cursor]);

  const refresh = useCallback(() => setTick((n) => n + 1), []);
  const current = state.key === key;
  return {
    items: current ? state.items : [],
    next: cursor,
    loading: !current,
    loadingMore,
    error: current ? state.error : null,
    moreError: current ? state.moreError : null,
    updatedAt: current ? state.updatedAt : null,
    stale: current && state.error !== null && state.updatedAt !== null,
    loadMore,
    refresh,
  };
}
