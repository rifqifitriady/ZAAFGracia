import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import type { ReadOptions } from './ManagedApi';
import { usePolled } from './usePolled';

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('usePolled', () => {
  it('loads at once, then every interval, and reports when it updated', async () => {
    let n = 0;
    const fetcher = vi.fn(async () => ++n);
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000, now: () => 42 }));
    expect(result.current.loading).toBe(true);
    await tick(0);
    expect(result.current).toMatchObject({ data: 1, loading: false, updatedAt: 42, stale: false });
    await tick(5000);
    expect(result.current.data).toBe(2);
    await tick(5000);
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('backs off by two up to 60 s, keeps the last data and turns stale after two misses', async () => {
    let fail = false;
    const fetcher = vi.fn(async () => {
      if (fail) throw new NoAnswer();
      return 'ok';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    fail = true;
    await tick(5000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 1 });
    await tick(10_000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 2, stale: true });
    const calls = fetcher.mock.calls.length;
    await tick(19_999);
    expect(fetcher.mock.calls.length).toBe(calls);
    await tick(1);
    expect(fetcher.mock.calls.length).toBe(calls + 1);
    fail = false;
    for (let i = 0; i < 10; i++) await tick(60_000);
    expect(result.current).toMatchObject({ failures: 0, stale: false });
  });

  it('never waits longer than 60 s between attempts', async () => {
    const fetcher = vi.fn(async () => {
      throw new NoAnswer();
    });
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    await tick(5000 + 10_000 + 20_000 + 40_000);
    const calls = fetcher.mock.calls.length;
    await tick(60_000);
    expect(fetcher.mock.calls.length).toBe(calls + 1);
  });

  it('pauses while the tab is hidden and refreshes when it is shown again', async () => {
    const fetcher = vi.fn(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    await tick(20_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('stops on a 401 and says the session ended', async () => {
    const fetcher = vi.fn(async () => {
      throw new ApiError(401, 'session_expired', 'x', {});
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(result.current.ended).toBe(true);
    await tick(60_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('stops once the answer is done (a terminal rollout) and polls again after refresh', async () => {
    const fetcher = vi.fn(async () => 'promoted');
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000, done: (s) => s === 'promoted' }));
    await tick(0);
    await tick(30_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => void (await result.current.refresh()));
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('does nothing while disabled and forgets old data when the key changes', async () => {
    const fetcher = vi.fn(async () => 1);
    const { result, rerender } = renderHook(({ enabled, k }) => usePolled(fetcher, k, { intervalMs: 5000, enabled }), { initialProps: { enabled: false, k: 'a' } });
    await tick(10_000);
    expect(fetcher).not.toHaveBeenCalled();
    rerender({ enabled: true, k: 'a' });
    await tick(0);
    expect(result.current.data).toBe(1);
    rerender({ enabled: true, k: 'b' });
    expect(result.current.data).toBeNull();
    await tick(0);
    expect(result.current.data).toBe(1);
  });

  it('marks the view stale at once when the control plane says it is unreachable', async () => {
    const fetcher = vi.fn(async () => {
      throw new ApiError(502, 'control_plane_unreachable', 'x', {});
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    expect(result.current.stale).toBe(true);
  });
  it('marks the timed polls as polls, and the first load and a refresh as the user\'s own', async () => {
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    await tick(5000);
    await act(async () => void (await result.current.refresh()));
    await tick(5000);
    expect(fetcher.mock.calls.map(([options]) => options)).toEqual([{}, { poll: true }, {}, { poll: true }]);
  });

  it('marks the refresh on a tab that becomes visible as a poll', async () => {
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(fetcher.mock.calls[1]?.[0]).toEqual({ poll: true });
  });

  it('treats 503 idp_unavailable as an ordinary failure: keeps the data, backs off and keeps polling', async () => {
    let down = false;
    const fetcher = vi.fn(async () => {
      if (down) throw new ApiError(503, 'idp_unavailable', 'x', {}, 5);
      return 'ok';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    down = true;
    await tick(5000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 1, ended: false });
    await tick(10_000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 2, ended: false, stale: true });
    down = false;
    await tick(20_000);
    expect(result.current).toMatchObject({ data: 'ok', failures: 0, ended: false, stale: false });
    expect(fetcher).toHaveBeenCalledTimes(4);
  });
});
