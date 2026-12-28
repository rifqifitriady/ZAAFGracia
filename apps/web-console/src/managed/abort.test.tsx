import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Aborted, createManagedHttpApi, type ReadOptions } from './ManagedApi';
import { usePaged } from './usePaged';
import { usePolled } from './usePolled';

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('abort plumbing', () => {
  it('rejects a read with Aborted when the caller cancels it, and tells fetch to stop', async () => {
    let seen: AbortSignal | undefined;
    const fetchImpl = vi.fn(async (_url: string, init?: RequestInit) => {
      seen = init?.signal ?? undefined;
      return new Promise<Response>((_, reject) => seen?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))));
    });
    const api = createManagedHttpApi(fetchImpl as unknown as typeof fetch);
    const controller = new AbortController();
    const pending = api.getMe({ signal: controller.signal });
    controller.abort();
    await expect(pending).rejects.toBeInstanceOf(Aborted);
    expect(seen?.aborted).toBe(true);
  });

  it('rejects at once with Aborted when the signal is already aborted, without calling fetch', async () => {
    const fetchImpl = vi.fn();
    const api = createManagedHttpApi(fetchImpl as unknown as typeof fetch);
    const controller = new AbortController();
    controller.abort();
    await expect(api.getMe({ signal: controller.signal })).rejects.toBeInstanceOf(Aborted);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it('aborts the request that refresh() supersedes, and ignores its answer', async () => {
    const signals: AbortSignal[] = [];
    const fetcher = vi.fn((read: ReadOptions) => {
      signals.push(read.signal!);
      return new Promise<string>((resolve, reject) => {
        read.signal!.addEventListener('abort', () => reject(new Aborted()));
        if (signals.length > 1) resolve('second');
      });
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(signals).toHaveLength(1);
    await act(async () => void result.current.refresh());
    expect(signals[0]!.aborted).toBe(true);
    expect(result.current).toMatchObject({ data: 'second', failures: 0, stale: false });
  });

  it('aborts what is still out at unmount and counts no missed poll for it', async () => {
    let signal: AbortSignal | undefined;
    const fetcher = vi.fn((read: ReadOptions) => {
      signal = read.signal;
      return new Promise<string>((_, reject) => read.signal!.addEventListener('abort', () => reject(new Aborted())));
    });
    const { unmount } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    unmount();
    expect(signal?.aborted).toBe(true);
  });

  it('never lets a read that ended as cancelled stop the poll of a hook that is still mounted', async () => {
    let calls = 0;
    const fetcher = vi.fn(async () => {
      calls += 1;
      if (calls === 1) throw new Aborted();
      return 'later';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    // A cancelled read is not a missed poll and shows nothing.
    expect(result.current).toMatchObject({ data: null, error: null, failures: 0, stale: false });
    await tick(5000);
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe('later');
  });

  it('stops polling at unmount, even after a read that ended as cancelled', async () => {
    const fetcher = vi.fn(async () => {
      throw new Aborted();
    });
    const { unmount } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(fetcher).toHaveBeenCalledTimes(1);
    unmount();
    await tick(60_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('keeps the poll mark next to the signal', async () => {
    const seen: ReadOptions[] = [];
    const fetcher = vi.fn(async (read: ReadOptions) => {
      seen.push(read);
      return 1;
    });
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    await tick(5000);
    expect(seen[0]!.poll).toBeUndefined();
    expect(seen[1]!.poll).toBe(true);
    expect(seen.every((read) => read.signal instanceof AbortSignal)).toBe(true);
  });

  it('gives usePaged a signal that is aborted when the key changes', async () => {
    const signals: AbortSignal[] = [];
    const load = vi.fn((_before: number | undefined, read: { signal: AbortSignal }) => {
      signals.push(read.signal);
      return new Promise<never>(() => undefined);
    });
    const { rerender } = renderHook(({ key }) => usePaged<{ id: number }>(load, key, (row) => row.id), { initialProps: { key: 'a' } });
    await tick(0);
    rerender({ key: 'b' });
    await tick(0);
    expect(signals[0]!.aborted).toBe(true);
    expect(signals[1]!.aborted).toBe(false);
  });
});

describe('usePaged and its signals', () => {
  const rowsOf = (ids: number[]) => ({ items: ids.map((id) => ({ id })), next_before: null as number | null });

  it('aborts the first page that is still out when the page goes away', async () => {
    const signals: AbortSignal[] = [];
    const load = vi.fn((_before: number | undefined, read: { signal: AbortSignal }) => {
      signals.push(read.signal);
      return new Promise<never>(() => undefined);
    });
    const { unmount } = renderHook(() => usePaged<{ id: number }>(load, 'k', (row) => row.id));
    await tick(0);
    expect(signals[0]!.aborted).toBe(false);
    unmount();
    expect(signals[0]!.aborted).toBe(true);
  });

  it('aborts the read that Refresh replaces, and gives the new read a live signal', async () => {
    const signals: AbortSignal[] = [];
    const load = vi.fn((_before: number | undefined, read: { signal: AbortSignal }) => {
      signals.push(read.signal);
      return new Promise<never>(() => undefined);
    });
    const { result } = renderHook(() => usePaged<{ id: number }>(load, 'k', (row) => row.id));
    await tick(0);
    act(() => result.current.refresh());
    await tick(0);
    expect(signals).toHaveLength(2);
    expect(signals[0]!.aborted).toBe(true);
    expect(signals[1]!.aborted).toBe(false);
  });

  it('gives Load more a signal, and aborts it when the list is replaced', async () => {
    const seen: { before: number | undefined; signal: AbortSignal }[] = [];
    const load = vi.fn((before: number | undefined, read: { signal: AbortSignal }) => {
      seen.push({ before, signal: read.signal });
      return before === undefined ? Promise.resolve({ items: [{ id: 2 }], next_before: 2 as number | null }) : new Promise<never>(() => undefined);
    });
    const { result } = renderHook(() => usePaged<{ id: number }>(load, 'k', (row) => row.id));
    await tick(0);
    act(() => void result.current.loadMore());
    await tick(0);
    expect(seen.map((s) => s.before)).toEqual([undefined, 2]);
    expect(seen[1]!.signal).toBeInstanceOf(AbortSignal);
    expect(seen[1]!.signal.aborted).toBe(false);
    act(() => result.current.refresh());
    await tick(0);
    expect(seen[1]!.signal.aborted).toBe(true);
  });

  it('does not show a cancelled Load more as an error, and a later one still works', async () => {
    let more = 0;
    const load = vi.fn(async (before: number | undefined) => {
      if (before === undefined) return { items: [{ id: 2 }], next_before: 2 as number | null };
      more += 1;
      if (more === 1) throw new Aborted();
      return rowsOf([1]);
    });
    const { result } = renderHook(() => usePaged<{ id: number }>(load, 'k', (row) => row.id));
    await tick(0);
    await act(async () => void (await result.current.loadMore()));
    expect(result.current.moreError).toBeNull();
    expect(result.current.loadingMore).toBe(false);
    expect(result.current.next).toBe(2);
    await act(async () => void (await result.current.loadMore()));
    expect(result.current.items.map((row) => row.id)).toEqual([2, 1]);
  });
});
