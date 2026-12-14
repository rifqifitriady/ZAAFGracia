import { act, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import type { RuntimeResponse } from '../api/types';
import { DraftProvider } from '../draft/DraftProvider';
import { fakeApi, runtimeResponse } from '../test/fakeApi';
import { RUNTIME_POLL_MS, RuntimeProvider, RUNTIME_STALE_MS, useRuntime, useRuntimePolling } from './Runtime';

let current: ReturnType<typeof useRuntime> = null;

function Probe() {
  const runtime = useRuntime();
  useEffect(() => {
    current = runtime;
  });
  return null;
}
function Page() {
  useRuntimePolling();
  return null;
}

function setup(api = fakeApi(), pages = 0) {
  const tree = (count: number) => (
    <DraftProvider>
      <RuntimeProvider api={api}>
        <Probe />
        {Array.from({ length: count }, (_, i) => (
          <Page key={i} />
        ))}
      </RuntimeProvider>
    </DraftProvider>
  );
  const utils = render(tree(pages));
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  return { api, wait, show: (count: number) => utils.rerender(tree(count)) };
}

beforeEach(() => {
  vi.useFakeTimers();
  current = null;
});
afterEach(() => vi.useRealTimers());

describe('runtime provider', () => {
  it('asks once on start and then not at all while no page needs it', async () => {
    const { api, wait } = setup();
    await wait(0);
    expect(api.getRuntime).toHaveBeenCalledTimes(1);
    await wait(RUNTIME_POLL_MS * 6);
    expect(api.getRuntime).toHaveBeenCalledTimes(1);
  });

  it('polls every 5 s while a page is mounted and stops when it leaves', async () => {
    const { api, wait, show } = setup();
    await wait(0);
    show(1);
    await wait(0);
    // The answer from start is fresh, so mounting does not ask again at once.
    expect(api.getRuntime).toHaveBeenCalledTimes(1);
    await wait(RUNTIME_POLL_MS);
    expect(api.getRuntime).toHaveBeenCalledTimes(2);
    await wait(RUNTIME_POLL_MS);
    expect(api.getRuntime).toHaveBeenCalledTimes(3);
    show(0);
    await wait(RUNTIME_POLL_MS * 4);
    expect(api.getRuntime).toHaveBeenCalledTimes(3);
  });

  it('never stacks intervals: two pages, or a page that remounts, still poll once per tick', async () => {
    const { api, wait, show } = setup();
    await wait(0);
    show(2);
    await wait(RUNTIME_POLL_MS);
    expect(api.getRuntime).toHaveBeenCalledTimes(2);
    show(0);
    show(1);
    show(3);
    await wait(RUNTIME_POLL_MS);
    expect(api.getRuntime).toHaveBeenCalledTimes(3);
    await wait(RUNTIME_POLL_MS);
    expect(api.getRuntime).toHaveBeenCalledTimes(4);
  });

  it('does not ask while the tab is hidden and asks again when it is shown', async () => {
    const { api, wait, show } = setup();
    await wait(0);
    show(1);
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    await wait(RUNTIME_POLL_MS * 3);
    expect(api.getRuntime).toHaveBeenCalledTimes(1);
    hidden.mockReturnValue(false);
    await act(async () => void document.dispatchEvent(new Event('visibilitychange')));
    await wait(0);
    expect(api.getRuntime).toHaveBeenCalledTimes(2);
    hidden.mockRestore();
  });

  it('does not start a second request while one is still running', async () => {
    let release: (value: RuntimeResponse) => void = () => undefined;
    const api = fakeApi();
    api.getRuntime.mockImplementationOnce(() => new Promise((resolve) => (release = resolve)));
    const { wait, show } = setup(api);
    show(1);
    await wait(RUNTIME_POLL_MS * 3);
    expect(api.getRuntime).toHaveBeenCalledTimes(1);
    await act(async () => release(runtimeResponse()));
    await wait(RUNTIME_POLL_MS);
    expect(api.getRuntime).toHaveBeenCalledTimes(2);
  });

  it('is stale before the first answer and 15 s after the last one', async () => {
    const api = fakeApi();
    api.getRuntime.mockResolvedValue(runtimeResponse());
    const { wait } = setup(api);
    expect(current?.stale).toBe(true);
    await wait(0);
    expect(current?.stale).toBe(false);
    expect(current?.response?.runtime?.ready).toBe(true);
    api.getRuntime.mockRejectedValue(new Error('offline'));
    await act(async () => void (await current?.refresh()));
    expect(current?.error).toBe('offline');
    expect(current?.response).not.toBeNull();
    await wait(RUNTIME_STALE_MS + RUNTIME_POLL_MS);
    expect(current?.stale).toBe(true);
  });

  it('keeps the last answer and no error when the session ended', async () => {
    const api = fakeApi();
    api.getRuntime.mockResolvedValue(runtimeResponse());
    const { wait } = setup(api);
    await wait(0);
    api.getRuntime.mockRejectedValue(new ApiError(401, 'unauthenticated', 'Sign in', {}));
    await act(async () => void (await current?.refresh()));
    expect(current?.error).toBeNull();
    expect(current?.response).not.toBeNull();
  });

  it('keeps a reported gatewayd restart for 15 s, then drops it (Task 5 D4)', async () => {
    const api = fakeApi();
    api.getRuntime.mockResolvedValueOnce(runtimeResponse({ restarted: true })).mockResolvedValue(runtimeResponse());
    const { wait } = setup(api);
    await wait(0);
    expect(current?.restarted).toBe(true);
    await act(async () => void (await current?.refresh()));
    expect(current?.response?.runtime?.restarted).toBe(false);
    expect(current?.restarted).toBe(true);
    await wait(RUNTIME_STALE_MS);
    expect(current?.restarted).toBe(false);
  });

  it('rebases the draft on the server base', async () => {
    const { api, wait } = setup();
    await wait(0);
    await act(async () => void (await current?.rebaseFromServer()));
    expect(api.getDraft).toHaveBeenCalledTimes(1);
  });
});
