import { act, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import type { TrafficHistoryResponse } from '../api/types';
import { DraftProvider } from '../draft/DraftProvider';
import { RuntimeProvider } from '../local/Runtime';
import { fakeApi } from '../test/fakeApi';
import { HISTORY_POLL_MS, useTrafficHistory, type TrafficHistoryView } from './useTrafficHistory';

const answer = (routes: string[] = ['orders']): TrafficHistoryResponse => ({ available: true, days: 35, now_ms: 1, hours: [], routes });

describe('useTrafficHistory', () => {
  let seen: TrafficHistoryView = null;
  function Probe({ route }: { route?: string }) {
    const history = useTrafficHistory(route, ['orders', 'site']);
    useEffect(() => {
      seen = history;
    });
    return null;
  }
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  function setup(api = fakeApi(), route?: string) {
    const tree = (r?: string, shown = true) => (
      <DraftProvider>
        <RuntimeProvider api={api}>{shown && <Probe route={r} />}</RuntimeProvider>
      </DraftProvider>
    );
    const utils = render(tree(route));
    return { api, rerender: (r?: string, shown = true) => utils.rerender(tree(r, shown)) };
  }

  beforeEach(() => {
    vi.useFakeTimers();
    seen = null;
  });
  afterEach(() => vi.useRealTimers());

  it('asks at once, then every 5 minutes while mounted, and stops on unmount', async () => {
    const { api, rerender } = setup(fakeApi({ getTrafficHistory: vi.fn(async () => answer()) }));
    await wait(0);
    expect(api.getTrafficHistory).toHaveBeenCalledTimes(1);
    expect(api.getTrafficHistory).toHaveBeenLastCalledWith(undefined);
    expect(seen).toEqual(answer());
    await wait(HISTORY_POLL_MS);
    expect(api.getTrafficHistory).toHaveBeenCalledTimes(2);
    rerender(undefined, false);
    await wait(HISTORY_POLL_MS * 3);
    expect(api.getTrafficHistory).toHaveBeenCalledTimes(2);
  });

  it('does not ask while the tab is hidden and asks again at once when it is shown', async () => {
    const { api } = setup(fakeApi({ getTrafficHistory: vi.fn(async () => answer()) }));
    await wait(0);
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    await wait(HISTORY_POLL_MS * 2);
    expect(api.getTrafficHistory).toHaveBeenCalledTimes(1);
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(0);
    expect(api.getTrafficHistory).toHaveBeenCalledTimes(2);
    Reflect.deleteProperty(document, 'hidden');
  });

  it('asks for the chosen route and never shows one route’s numbers as another’s', async () => {
    let resolve: (value: TrafficHistoryResponse) => void = () => undefined;
    const api = fakeApi({ getTrafficHistory: vi.fn(async () => answer(['orders', 'site'])) });
    const { rerender } = setup(api);
    await wait(0);
    expect(seen).not.toBeNull();
    api.getTrafficHistory.mockImplementation(() => new Promise((r) => (resolve = r)));
    rerender('site');
    await wait(0);
    expect(api.getTrafficHistory).toHaveBeenLastCalledWith('site');
    expect(seen).toBeNull();
    await act(async () => resolve(answer(['site'])));
    expect(seen).toEqual(answer(['site']));
  });

  it('ignores a late answer for the route that was left', async () => {
    const pending = new Map<string | undefined, (value: TrafficHistoryResponse) => void>();
    const api = fakeApi({
      getTrafficHistory: vi.fn((route?: string) => new Promise<TrafficHistoryResponse>((resolve) => pending.set(route, resolve))),
    });
    const { rerender } = setup(api);
    await wait(0);
    rerender('site');
    await wait(0);
    expect(api.getTrafficHistory).toHaveBeenLastCalledWith('site');
    await act(async () => pending.get('site')!(answer(['site'])));
    expect(seen).toEqual(answer(['site']));
    await act(async () => pending.get(undefined)!(answer(['orders'])));
    expect(seen).toEqual(answer(['site']));
  });

  it('leaves a 401 to the session guard instead of reporting a failed request', async () => {
    setup(fakeApi({ getTrafficHistory: vi.fn(async () => Promise.reject(new ApiError(401, 'unauthenticated', 'Sign in', {}))) }));
    await wait(0);
    expect(seen).toBeNull();
  });

  it('does nothing with an answer that arrives after the unmount', async () => {
    let resolve: (value: TrafficHistoryResponse) => void = () => undefined;
    const api = fakeApi({ getTrafficHistory: vi.fn(() => new Promise<TrafficHistoryResponse>((r) => (resolve = r))) });
    const problems = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const { rerender } = setup(api);
    await wait(0);
    rerender(undefined, false);
    await act(async () => resolve(answer()));
    expect(seen).toBeNull();
    expect(problems).not.toHaveBeenCalled();
    problems.mockRestore();
  });

  it('never starts a second request while one is still out', async () => {
    const api = fakeApi({ getTrafficHistory: vi.fn(() => new Promise<TrafficHistoryResponse>(() => undefined)) });
    setup(api);
    await wait(HISTORY_POLL_MS * 3);
    expect(api.getTrafficHistory).toHaveBeenCalledTimes(1);
  });

  it('reports a console that did not answer, not a gateway problem', async () => {
    setup(fakeApi({ getTrafficHistory: vi.fn(async () => Promise.reject(new NoAnswer())) }));
    await wait(0);
    expect(seen).toEqual({ available: false, reason: 'request_failed' });
  });
});

describe('useTrafficHistory in example mode', () => {
  it('answers from the fixture at once, with the draft routes, and without asking anyone', () => {
    let seenExample = null as TrafficHistoryView;
    function Probe() {
      seenExample = useTrafficHistory(undefined, ['orders', 'site']);
      return null;
    }
    render(
      <DraftProvider>
        <Probe />
      </DraftProvider>,
    );
    const view = seenExample as TrafficHistoryView;
    expect(view).not.toBeNull();
    expect(view?.available).toBe(true);
    if (view?.available) expect(view.routes).toEqual(['orders', 'site']);
  });
});
