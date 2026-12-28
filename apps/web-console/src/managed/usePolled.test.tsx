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

/** The options each call got, without the abort signal every call now carries (abort.test.tsx covers that). */
const marks = (fetcher: { mock: { calls: ReadOptions[][] } }) => fetcher.mock.calls.map(([options]) => ({ ...options, signal: undefined }));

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
    expect(marks(fetcher)).toEqual([{}, { poll: true }, {}, { poll: true }]);
  });

  it('marks the refresh on a tab that becomes visible as a poll', async () => {
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(marks(fetcher)[1]).toEqual({ poll: true });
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
  it('is not stale after the first miss, only after the second', async () => {
    let fail = false;
    const fetcher = vi.fn(async () => {
      if (fail) throw new ApiError(500, 'internal', 'x', {});
      return 'ok';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    fail = true;
    await tick(5000);
    expect(result.current).toMatchObject({ failures: 1, stale: false });
    await tick(10_000);
    expect(result.current).toMatchObject({ failures: 2, stale: true });
  });

  it('waits exactly 60 s once the backoff has reached the cap', async () => {
    const fetcher = vi.fn(async () => {
      throw new NoAnswer();
    });
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    await tick(10_000);
    await tick(20_000);
    await tick(40_000);
    expect(fetcher).toHaveBeenCalledTimes(4);
    for (let round = 1; round <= 3; round++) {
      await tick(59_999);
      expect(fetcher).toHaveBeenCalledTimes(3 + round);
      await tick(1);
      expect(fetcher).toHaveBeenCalledTimes(4 + round);
    }
  });

  it('does not shorten an interval the caller set above 60 s', async () => {
    const fetcher = vi.fn(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 90_000 }));
    await tick(0);
    await tick(89_999);
    expect(fetcher).toHaveBeenCalledTimes(1);
    await tick(1);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('keeps the data and stops polling when a later poll gets a 401', async () => {
    let ended = false;
    const fetcher = vi.fn(async () => {
      if (ended) throw new ApiError(401, 'session_expired', 'x', {});
      return 'good';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    ended = true;
    await tick(5000);
    expect(result.current).toMatchObject({ data: 'good', ended: true });
    await tick(120_000);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  describe('overlapping requests', () => {
    const deferred = <T,>() => {
      let resolve!: (value: T) => void;
      let reject!: (error: unknown) => void;
      const promise = new Promise<T>((res, rej) => {
        resolve = res;
        reject = rej;
      });
      return { promise, resolve, reject };
    };

    it('starts a refresh even while a poll is in flight, and the refresh answer wins', async () => {
      const pending: ReturnType<typeof deferred<string>>[] = [];
      const fetcher = vi.fn(() => {
        const d = deferred<string>();
        pending.push(d);
        return d.promise;
      });
      const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      pending[0]?.resolve('first');
      await tick(0);
      await tick(5000); // a poll is now in flight
      expect(fetcher).toHaveBeenCalledTimes(2);
      let refreshed = false;
      act(() => void result.current.refresh().then(() => (refreshed = true)));
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(marks(fetcher)[2]).toEqual({});
      pending[2]?.resolve('after the change');
      await tick(0);
      expect(refreshed).toBe(true);
      expect(result.current.data).toBe('after the change');
      pending[1]?.resolve('older');
      await tick(0);
      expect(result.current.data).toBe('after the change');
    });

    it('does not let an older failure replace newer data', async () => {
      const pending: ReturnType<typeof deferred<string>>[] = [];
      const fetcher = vi.fn(() => {
        const d = deferred<string>();
        pending.push(d);
        return d.promise;
      });
      const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      act(() => void result.current.refresh());
      pending[1]?.resolve('new');
      await tick(0);
      pending[0]?.reject(new NoAnswer());
      await tick(0);
      expect(result.current).toMatchObject({ data: 'new', failures: 0, error: null });
    });

    it('does not start a second poll while one is in flight, not even when the tab is shown again', async () => {
      const fetcher = vi.fn(() => new Promise<string>(() => undefined));
      renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      await tick(60_000);
      await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
      expect(fetcher).toHaveBeenCalledTimes(1);
    });
  });

  describe('unmount', () => {
    it('stops the timer and the visibility listener', async () => {
      const remove = vi.spyOn(document, 'removeEventListener');
      const fetcher = vi.fn(async () => 1);
      const { unmount } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      expect(vi.getTimerCount()).toBe(1);
      unmount();
      expect(vi.getTimerCount()).toBe(0);
      expect(remove).toHaveBeenCalledWith('visibilitychange', expect.any(Function));
      await tick(60_000);
      await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
      expect(fetcher).toHaveBeenCalledTimes(1);
    });

    it('ignores an answer that arrives after unmount, and a refresh after unmount does nothing', async () => {
      const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
      let resolve!: (value: number) => void;
      const fetcher = vi.fn(() => new Promise<number>((res) => (resolve = res)));
      const { result, unmount } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      const refresh = result.current.refresh;
      unmount();
      resolve(7);
      await tick(10_000);
      await act(async () => void (await refresh()));
      expect(fetcher).toHaveBeenCalledTimes(1);
      expect(vi.getTimerCount()).toBe(0);
      expect(error).not.toHaveBeenCalled();
    });
  });

  it('never renders the old data under a new key, not even for one render', async () => {
    const fetcher = vi.fn(async () => 1);
    const seen: [string, number | null][] = [];
    const { rerender } = renderHook(
      ({ k }) => {
        const polled = usePolled(fetcher, k, { intervalMs: 5000 });
        seen.push([k, polled.data]);
        return polled;
      },
      { initialProps: { k: 'a' } },
    );
    await tick(0);
    seen.length = 0;
    rerender({ k: 'b' });
    await tick(0);
    expect(seen.filter(([k]) => k === 'b')[0]).toEqual(['b', null]);
    expect(seen.some(([k, data]) => k === 'b' && data === null)).toBe(true);
    expect(seen.at(-1)).toEqual(['b', 1]);
    const firstWithData = seen.findIndex(([, data]) => data === 1);
    expect(seen.slice(0, firstWithData).every(([, data]) => data === null)).toBe(true);
  });

  it('marks a restart on the same key (a changed interval) as a poll, and a new key as a user call', async () => {
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    const { rerender } = renderHook(({ ms, k }) => usePolled(fetcher, k, { intervalMs: ms }), { initialProps: { ms: 5000, k: 'a' } });
    await tick(0);
    rerender({ ms: 8000, k: 'a' });
    await tick(0);
    rerender({ ms: 8000, k: 'b' });
    await tick(0);
    expect(marks(fetcher)).toEqual([{}, { poll: true }, {}]);
  });
  describe('the timer survives a refresh that overtook a slow poll', () => {
    const deferred = <T,>() => {
      let resolve!: (value: T) => void;
      const promise = new Promise<T>((res) => (resolve = res));
      return { promise, resolve };
    };

    it('keeps polling after the superseded poll settles', async () => {
      const pending: ReturnType<typeof deferred<string>>[] = [];
      const fetcher = vi.fn(() => {
        const d = deferred<string>();
        pending.push(d);
        return d.promise;
      });
      const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      pending[0]?.resolve('first');
      await tick(5000); // poll 2 starts and stays out
      expect(fetcher).toHaveBeenCalledTimes(2);
      act(() => void result.current.refresh());
      pending[2]?.resolve('refreshed');
      await tick(0);
      await tick(5000); // the timer fires while poll 2 is still out
      expect(fetcher).toHaveBeenCalledTimes(3);
      pending[1]?.resolve('late');
      await tick(0);
      expect(result.current.data).toBe('refreshed');
      await tick(5000);
      expect(fetcher).toHaveBeenCalledTimes(4);
      pending[3]?.resolve('again');
      await tick(0);
      await tick(5000);
      expect(fetcher).toHaveBeenCalledTimes(5);
      expect(vi.getTimerCount()).toBe(0);
      pending[4]?.resolve('more');
      await tick(0);
      expect(vi.getTimerCount()).toBe(1);
    });

    it('arms no timer after unmount while a superseded poll is out', async () => {
      const pending: ReturnType<typeof deferred<string>>[] = [];
      const fetcher = vi.fn(() => {
        const d = deferred<string>();
        pending.push(d);
        return d.promise;
      });
      const { result, unmount } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      pending[0]?.resolve('first');
      await tick(5000);
      act(() => void result.current.refresh());
      unmount();
      pending[1]?.resolve('late');
      pending[2]?.resolve('refreshed');
      await tick(0);
      expect(vi.getTimerCount()).toBe(0);
    });

    it('resolves a superseded refresh when the newest request settles', async () => {
      const pending: ReturnType<typeof deferred<string>>[] = [];
      const fetcher = vi.fn(() => {
        const d = deferred<string>();
        pending.push(d);
        return d.promise;
      });
      const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      pending[0]?.resolve('first');
      await tick(0);
      let firstDone = false;
      act(() => void result.current.refresh().then(() => (firstDone = true)));
      act(() => void result.current.refresh());
      pending[1]?.resolve('older');
      await tick(0);
      expect(firstDone).toBe(false);
      pending[2]?.resolve('newest');
      await tick(0);
      expect(firstDone).toBe(true);
      expect(result.current.data).toBe('newest');
    });
  });

  it('does not clear the failure count when a refresh fails, so a stale view stays stale', async () => {
    let fail = false;
    const fetcher = vi.fn(async () => {
      if (fail) throw new ApiError(500, 'internal', 'x', {});
      return 'ok';
    });
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    fail = true;
    await tick(5000);
    await tick(10_000);
    expect(result.current).toMatchObject({ failures: 2, stale: true });
    await act(async () => void (await result.current.refresh()));
    expect(result.current).toMatchObject({ data: 'ok', failures: 3, stale: true });
    fail = false;
    await act(async () => void (await result.current.refresh()));
    expect(result.current).toMatchObject({ failures: 0, stale: false });
  });

  it('loads the moment a tab that was hidden at mount is shown, as the user\'s own call', async () => {
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(30_000);
    expect(fetcher).not.toHaveBeenCalled();
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(marks(fetcher)).toEqual([{}]);
  });

  it('sends the first load as the user\'s own even when the effect runs twice on mount', async () => {
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }), { reactStrictMode: true });
    await tick(0);
    expect(fetcher.mock.calls.length).toBeGreaterThan(0);
    expect(fetcher.mock.calls.every(([o]) => o.poll === undefined)).toBe(true);
  });

  describe('a restart on the same key', () => {
    it('keeps counting the missed polls, so a changed interval does not clear the stale mark', async () => {
      const fetcher = vi.fn(async () => {
        throw new NoAnswer();
      });
      const { result, rerender } = renderHook(({ ms }) => usePolled(fetcher, 'k', { intervalMs: ms }), { initialProps: { ms: 5000 } });
      await tick(0);
      await tick(10_000);
      expect(result.current).toMatchObject({ failures: 2, stale: true });
      rerender({ ms: 8000 });
      await tick(0);
      // The first failing poll after the restart is the third miss, not the first one.
      expect(result.current).toMatchObject({ failures: 3, stale: true });
    });

    it('keeps counting across a pause and a resume of the same key', async () => {
      const fetcher = vi.fn(async () => {
        throw new NoAnswer();
      });
      const { result, rerender } = renderHook(({ enabled }) => usePolled(fetcher, 'k', { intervalMs: 5000, enabled }), { initialProps: { enabled: true } });
      await tick(0);
      await tick(10_000);
      expect(result.current.stale).toBe(true);
      rerender({ enabled: false });
      rerender({ enabled: true });
      await tick(0);
      expect(result.current).toMatchObject({ failures: 3, stale: true });
    });

    it('starts from zero for a new key, and clears the count with the first answer', async () => {
      let fail = true;
      const fetcher = vi.fn(async () => {
        if (fail) throw new ApiError(500, 'internal', 'x', {});
        return 'ok';
      });
      const { result, rerender } = renderHook(({ k }) => usePolled(fetcher, k, { intervalMs: 5000 }), { initialProps: { k: 'a' } });
      await tick(0);
      await tick(10_000);
      expect(result.current.failures).toBe(2);
      rerender({ k: 'b' });
      await tick(0);
      expect(result.current).toMatchObject({ failures: 1, stale: false });
      fail = false;
      await tick(10_000);
      expect(result.current).toMatchObject({ data: 'ok', failures: 0, stale: false });
    });
  });

  it('leaves no timer armed after a 401 that arrives while a read found the request still out', async () => {
    let reject!: (error: unknown) => void;
    const fetcher = vi.fn(
      () =>
        new Promise<number>((_, rej) => {
          reject = rej;
        }),
    );
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
    await tick(0);
    // The tab is shown again while the first request is still out: that read finds the line busy and arms a timer.
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    expect(vi.getTimerCount()).toBe(1);
    await act(async () => reject(new ApiError(401, 'session_expired', 'x', {})));
    expect(result.current.ended).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  describe('while the tab is hidden', () => {
    it('a refresh is the user\'s own and goes out at once, without waiting for the tab', async () => {
      let calls = 0;
      const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => ++calls);
      const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000 }));
      await tick(0);
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
      await act(async () => void (await result.current.refresh()));
      expect(marks(fetcher)).toEqual([{}, {}]);
      expect(result.current.data).toBe(2);
      // The ticks that follow still wait for the tab.
      await tick(60_000);
      expect(fetcher).toHaveBeenCalledTimes(2);
      vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
      await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
      expect(fetcher).toHaveBeenCalledTimes(3);
    });
  });
});

describe('usePolled: a new version of the same subject', () => {
  it('restarts in the background (marked as a poll), but a new subject and the first load are the user\'s own', async () => {
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    const { rerender } = renderHook(({ key, subject }) => usePolled(fetcher, key, { intervalMs: 5000, subject }), { initialProps: { key: 'fleet:s:1', subject: 'fleet:s' } });
    await tick(0);
    expect(marks(fetcher)).toEqual([{}]);
    rerender({ key: 'fleet:s:2', subject: 'fleet:s' });
    await tick(0);
    expect(marks(fetcher)).toEqual([{}, { poll: true }]);
    rerender({ key: 'fleet:t:1', subject: 'fleet:t' });
    await tick(0);
    expect(marks(fetcher)).toEqual([{}, { poll: true }, {}]);
  });

  it('is for background restarts only: a key change of the user\'s own is sent unmarked unless the caller names a subject', async () => {
    // The same two keys, as a user choosing another version or page would make them.
    const withoutSubject = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    const a = renderHook(({ key }) => usePolled(withoutSubject, key, { intervalMs: 5000 }), { initialProps: { key: 'revision:s:4' } });
    await tick(0);
    a.rerender({ key: 'revision:s:5' });
    await tick(0);
    expect(marks(withoutSubject)).toEqual([{}, {}]);
    a.unmount();
    const withSubject = vi.fn<(options: ReadOptions) => Promise<number>>(async () => 1);
    const b = renderHook(({ key }) => usePolled(withSubject, key, { intervalMs: 5000, subject: 'revision:s' }), { initialProps: { key: 'revision:s:4' } });
    await tick(0);
    b.rerender({ key: 'revision:s:5' });
    await tick(0);
    expect(marks(withSubject)).toEqual([{}, { poll: true }]);
  });
});

describe('usePolled: stopOnError', () => {
  it('stops after a failure it calls definitive, keeps the error, and reads again on refresh; other failures are retried', async () => {
    let error: unknown = new ApiError(404, 'revision_not_found', 'x', {});
    const fetcher = vi.fn<(options: ReadOptions) => Promise<number>>(async () => {
      throw error;
    });
    const stopOnError = (e: unknown) => e instanceof ApiError && e.status === 404;
    const { result } = renderHook(() => usePolled(fetcher, 'k', { intervalMs: 5000, stopOnError }));
    await tick(0);
    await tick(600_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(result.current.error).toBe(error);
    await act(async () => void (await result.current.refresh()));
    expect(marks(fetcher)).toEqual([{}, {}]);
    await tick(600_000);
    expect(fetcher).toHaveBeenCalledTimes(2);
    // A failure that is not definitive keeps being retried, as background reads.
    error = new ApiError(503, 'control_plane_unreachable', 'x', {});
    await act(async () => void (await result.current.refresh()));
    await tick(60_000);
    expect(fetcher.mock.calls.length).toBeGreaterThan(3);
    expect(flagOf(fetcher.mock.calls.at(-1)![0])).toBe(true);
  });
});
const flagOf = (options: ReadOptions) => options.poll === true;
