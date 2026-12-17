import { act, renderHook } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { NoAnswer } from '../api/client';
import type { Page } from './types';
import { usePaged } from './usePaged';

interface Row {
  id: number;
}
const rows = (...ids: number[]): Row[] => ids.map((id) => ({ id }));
const page = (ids: number[], next: number | null): Page<Row> => ({ items: rows(...ids), next_before: next });
const idOf = (row: Row) => row.id;
const ids = (items: Row[]) => items.map((row) => row.id);

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};
const flush = () => act(async () => void (await Promise.resolve()));

describe('usePaged', () => {
  it('loads the first page, then older pages by the cursor of the page before, until there is none', async () => {
    const load = vi.fn(async (before: number | undefined) => (before === undefined ? page([5, 4], 4) : page([3], null)));
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    expect(result.current.loading).toBe(true);
    await flush();
    expect(result.current).toMatchObject({ loading: false, next: 4, error: null, moreError: null });
    expect(ids(result.current.items)).toEqual([5, 4]);
    await act(async () => void (await result.current.loadMore()));
    expect(ids(result.current.items)).toEqual([5, 4, 3]);
    expect(result.current.next).toBeNull();
    expect(load.mock.calls.map((c) => c[0])).toEqual([undefined, 4]);
    // Nothing more to load: a call changes nothing.
    await act(async () => void (await result.current.loadMore()));
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('keeps the rows and says what failed when a page fails, and carries on from the same cursor', async () => {
    let fail = true;
    const load = vi.fn(async (before: number | undefined) => {
      if (before === undefined) return page([5, 4], 4);
      if (fail) throw new NoAnswer();
      return page([3], null);
    });
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    await act(async () => void (await result.current.loadMore()));
    expect(ids(result.current.items)).toEqual([5, 4]);
    expect(result.current.moreError).toBeInstanceOf(NoAnswer);
    expect(result.current.error).toBeNull();
    expect(result.current.next).toBe(4);
    expect(result.current.loadingMore).toBe(false);
    fail = false;
    await act(async () => void (await result.current.loadMore()));
    expect(ids(result.current.items)).toEqual([5, 4, 3]);
    expect(result.current.moreError).toBeNull();
  });

  it('drops a row that two overlapping pages both carry', async () => {
    const load = async (before: number | undefined) => (before === undefined ? page([5, 4], 4) : page([4, 3], null));
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    await act(async () => void (await result.current.loadMore()));
    expect(ids(result.current.items)).toEqual([5, 4, 3]);
  });

  it('stops at once when the cursor does not move on (a server that repeats it would never end)', async () => {
    const load = async (before: number | undefined) => (before === undefined ? page([5, 4], 4) : page([3], before));
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    await act(async () => void (await result.current.loadMore()));
    expect(result.current.next).toBeNull();
    const up = async (before: number | undefined) => (before === undefined ? page([5, 4], 4) : page([3], 9));
    const other = renderHook(() => usePaged(up, 'k2', idOf));
    await flush();
    await act(async () => void (await other.result.current.loadMore()));
    expect(other.result.current.next).toBeNull();
  });

  it('reads one page at a time', async () => {
    const second = deferred<Page<Row>>();
    const load = vi.fn((before: number | undefined) => (before === undefined ? Promise.resolve(page([5, 4], 4)) : second.promise));
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    let first!: Promise<void>;
    act(() => void (first = result.current.loadMore()));
    expect(result.current.loadingMore).toBe(true);
    await act(async () => void (await result.current.loadMore()));
    expect(load).toHaveBeenCalledTimes(2);
    await act(async () => {
      second.resolve(page([3], null));
      await first;
    });
    expect(ids(result.current.items)).toEqual([5, 4, 3]);
    expect(result.current.loadingMore).toBe(false);
  });

  it('ignores Load more while a refresh is in flight, so the old cursor is never joined to the new first page', async () => {
    const refreshed = deferred<Page<Row>>();
    let firstPages = 0;
    const load = vi.fn((before: number | undefined) => {
      if (before !== undefined) return Promise.resolve(page([before - 1], null));
      firstPages += 1;
      return firstPages === 1 ? Promise.resolve(page([5, 4], 4)) : refreshed.promise;
    });
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    act(() => result.current.refresh());
    expect(load).toHaveBeenCalledTimes(2);
    await act(async () => void (await result.current.loadMore()));
    // Nothing was read with the old cursor, and the button is not stuck on "Loading…".
    expect(load).toHaveBeenCalledTimes(2);
    expect(result.current.loadingMore).toBe(false);
    await act(async () => {
      refreshed.resolve(page([8, 7], 7));
      await refreshed.promise;
    });
    expect(ids(result.current.items)).toEqual([8, 7]);
    await act(async () => void (await result.current.loadMore()));
    expect(load.mock.calls.map((c) => c[0])).toEqual([undefined, undefined, 7]);
    expect(ids(result.current.items)).toEqual([8, 7, 6]);
  });

  it('allows Load more again after a refresh that failed', async () => {
    let fail = false;
    const load = vi.fn(async (before: number | undefined) => {
      if (before === undefined) {
        if (fail) throw new NoAnswer();
        return page([5, 4], 4);
      }
      return page([3], null);
    });
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    fail = true;
    act(() => result.current.refresh());
    await flush();
    await act(async () => void (await result.current.loadMore()));
    expect(ids(result.current.items)).toEqual([5, 4, 3]);
  });

  it('ignores an older page that arrives after a refresh, so the list has no gap', async () => {
    const late = deferred<Page<Row>>();
    let calls = 0;
    const load = vi.fn((before: number | undefined) => {
      if (before !== undefined) return late.promise;
      calls += 1;
      return Promise.resolve(calls === 1 ? page([5, 4], 4) : page([6, 5], 5));
    });
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    let more!: Promise<void>;
    act(() => void (more = result.current.loadMore()));
    act(() => result.current.refresh());
    await flush();
    expect(ids(result.current.items)).toEqual([6, 5]);
    await act(async () => {
      late.resolve(page([3], null));
      await more;
    });
    expect(ids(result.current.items)).toEqual([6, 5]);
    expect(result.current.next).toBe(5);
  });

  it('drops the old items under a new key, and shows nothing of the old subject while the new one loads', async () => {
    const second = deferred<Page<Row>>();
    const load = vi.fn((key: string) => (key === 'a' ? Promise.resolve(page([5], null)) : second.promise));
    const { result, rerender } = renderHook(({ key }) => usePaged(() => load(key), key, idOf), { initialProps: { key: 'a' } });
    await flush();
    expect(ids(result.current.items)).toEqual([5]);
    rerender({ key: 'b' });
    expect(result.current.items).toEqual([]);
    expect(result.current.loading).toBe(true);
    await act(async () => {
      second.resolve(page([9], null));
      await second.promise;
    });
    expect(ids(result.current.items)).toEqual([9]);
  });

  it('keeps the rows and says "stale" when a refresh fails, and clears it when one succeeds', async () => {
    let fail = false;
    const load = async () => {
      if (fail) throw new NoAnswer();
      return page([5], null);
    };
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    expect(result.current.stale).toBe(false);
    expect(result.current.updatedAt).not.toBeNull();
    const at = result.current.updatedAt;
    fail = true;
    act(() => result.current.refresh());
    await flush();
    expect(ids(result.current.items)).toEqual([5]);
    expect(result.current.error).toBeInstanceOf(NoAnswer);
    expect(result.current.stale).toBe(true);
    expect(result.current.updatedAt).toBe(at);
    fail = false;
    act(() => result.current.refresh());
    await flush();
    expect(result.current).toMatchObject({ error: null, stale: false });
  });

  it('has no rows and an error when the first page of a subject fails', async () => {
    const load = async () => {
      throw new NoAnswer();
    };
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    expect(result.current).toMatchObject({ items: [], loading: false, stale: false });
    expect(result.current.error).toBeInstanceOf(NoAnswer);
  });

  it('applies nothing after unmount', async () => {
    const first = deferred<Page<Row>>();
    const load = () => first.promise;
    const { result, unmount } = renderHook(() => usePaged(load, 'k', idOf));
    unmount();
    first.resolve(page([5], null));
    await flush();
    expect(result.current.items).toEqual([]);
  });

  it('can take the cursor from somewhere else than next_before', async () => {
    const load = vi.fn(async (before: number | undefined) => (before === undefined ? page([5, 4], null) : page([3], null)));
    const { result } = renderHook(() => usePaged(load, 'k', idOf, (p) => (p.items.length > 0 ? Math.min(...p.items.map(idOf)) : null)));
    await flush();
    expect(result.current.next).toBe(4);
  });

  it('frees the Load more button of a new list from a slow Load more of the old one, and the old one cannot free a newer one', async () => {
    const slow = deferred<Page<Row>>();
    const second = deferred<Page<Row>>();
    let more = 0;
    const load = vi.fn((before: number | undefined) => {
      if (before === undefined) return Promise.resolve(page([5, 4], 4));
      more += 1;
      return more === 1 ? slow.promise : second.promise;
    });
    const { result } = renderHook(() => usePaged(load, 'k', idOf));
    await flush();
    let first!: Promise<void>;
    act(() => void (first = result.current.loadMore()));
    expect(result.current.loadingMore).toBe(true);
    act(() => result.current.refresh());
    await flush();
    expect(result.current.loadingMore).toBe(false);
    // The new list can load more at once, while the old read is still out.
    let newer!: Promise<void>;
    act(() => void (newer = result.current.loadMore()));
    expect(load).toHaveBeenCalledTimes(4);
    expect(result.current.loadingMore).toBe(true);
    // The old read settling does not free the newer one.
    await act(async () => {
      slow.resolve(page([3], null));
      await first;
    });
    expect(result.current.loadingMore).toBe(true);
    await act(async () => {
      second.resolve(page([3], null));
      await newer;
    });
    expect(result.current.loadingMore).toBe(false);
    expect(ids(result.current.items)).toEqual([5, 4, 3]);
  });
});
