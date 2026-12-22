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
