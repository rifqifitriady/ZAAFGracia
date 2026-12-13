import { act, render } from '@testing-library/react';
import { useEffect, type Dispatch } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import type { GatewayConfig } from '../contract/native-config';
import { DraftProvider, useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import type { DraftAction } from '../draft/reducer';
import { fakeApi } from '../test/fakeApi';
import { AUTOSAVE_DELAY_MS, LocalSyncProvider, useLocalSync, type LocalSync } from './LocalSync';

interface Handles {
  sync: LocalSync;
  draft: GatewayConfig;
  dispatch: Dispatch<DraftAction>;
}

function Probe({ onRender }: { onRender: (handles: Handles) => void }) {
  const sync = useLocalSync()!;
  const { draft, dispatch } = useDraft();
  useEffect(() => {
    onRender({ sync, draft, dispatch });
  });
  return null;
}

function setup(api = fakeApi(), onUnsavedChange?: (unsaved: boolean) => void) {
  let handles!: Handles;
  const example = loadExampleConfig();
  render(
    <DraftProvider initialConfig={example} base={loadExampleConfig()}>
      <LocalSyncProvider api={api} initialVersion={1} onUnsavedChange={onUnsavedChange}>
        <Probe onRender={(h) => (handles = h)} />
      </LocalSyncProvider>
    </DraftProvider>,
  );
  const now = () => handles;
  const setHost = (host: string) =>
    act(() => {
      const route = now().draft.spec.routes[0]!;
      now().dispatch({ type: 'upsertRoute', previousId: route.id, route: { ...route, hostnames: [host] } });
    });
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  return { api, now, setHost, wait };
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe('local draft sync', () => {
  it('saves once, AUTOSAVE_DELAY_MS after the last change, with If-Match', async () => {
    const { api, now, setHost, wait } = setup();
    setHost('a.localhost');
    await wait(AUTOSAVE_DELAY_MS / 2);
    setHost('b.localhost');
    expect(now().sync.saveStatus).toBe('pending');
    await wait(AUTOSAVE_DELAY_MS - 1);
    expect(api.putDraft).not.toHaveBeenCalled();
    await wait(1);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    const [json, version] = api.putDraft.mock.calls[0]!;
    expect(JSON.parse(json).spec.routes[0].hostnames).toEqual(['b.localhost']);
    expect(version).toBe(1);
    expect(now().sync.saveStatus).toBe('saved');
    expect(now().sync.serverVersion).toBe(2);
  });

  it('on 412 keeps local input, stops saving and offers both resolutions', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', { current_version: 5 }));
    const { now, setHost, wait } = setup(api);
    setHost('mine.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().sync.saveStatus).toBe('conflict');
    expect(now().draft.spec.routes[0]!.hostnames).toEqual(['mine.localhost']);

    setHost('mine2.localhost');
    await wait(AUTOSAVE_DELAY_MS * 2);
    expect(api.putDraft).toHaveBeenCalledTimes(1);

    api.getDraft.mockResolvedValueOnce({ version: 5, draft: loadExampleConfig(), base: loadExampleConfig() });
    await act(() => now().sync.overwriteServerDraft());
    expect(api.putDraft).toHaveBeenCalledTimes(2);
    expect(api.putDraft.mock.calls[1]![1]).toBe(5);
    expect(JSON.parse(api.putDraft.mock.calls[1]![0]).spec.routes[0].hostnames).toEqual(['mine2.localhost']);
    expect(now().sync.saveStatus).toBe('saved');
  });

  it('reload replaces the local draft with the server draft', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', {}));
    const { now, setHost, wait } = setup(api);
    setHost('mine.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    const server = loadExampleConfig();
    server.spec.routes[0]!.hostnames = ['theirs.localhost'];
    api.getDraft.mockResolvedValueOnce({ version: 9, draft: server, base: loadExampleConfig() });
    await act(() => now().sync.reloadServerDraft());
    expect(now().draft.spec.routes[0]!.hostnames).toEqual(['theirs.localhost']);
    expect(now().sync.saveStatus).toBe('saved');
    expect(now().sync.serverVersion).toBe(9);
    await wait(AUTOSAVE_DELAY_MS * 2);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
  });

  it('reports a failed save and retries only after the next change', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new Error('network down'));
    const { now, setHost, wait } = setup(api);
    setHost('a.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().sync.saveStatus).toBe('error');
    expect(now().sync.saveError).toBe('network down');
    await wait(AUTOSAVE_DELAY_MS * 3);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    setHost('b.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(2);
    expect(now().sync.saveStatus).toBe('saved');
  });

  it('validate saves first and shows Rust errors only while they match the draft', async () => {
    const api = fakeApi();
    api.validate.mockImplementation(async () => ({
      version: 2,
      valid: false,
      errors: [{ code: 'INVALID_MATCH', pointer: '/spec/routes/0/matches/0/path/value', message: 'bad path' }],
    }));
    const { now, setHost, wait } = setup(api);
    setHost('a.localhost');
    await act(() => now().sync.validate());
    expect(api.putDraft.mock.invocationCallOrder[0]).toBeLessThan(api.validate.mock.invocationCallOrder[0]!);
    expect(now().sync.validationIsCurrent).toBe(true);
    expect(now().sync.rustIssues).toEqual([
      { code: 'INVALID_MATCH', pointer: '/spec/routes/0/matches/0/path/value', message: 'bad path', source: 'rust' },
    ]);
    setHost('b.localhost');
    expect(now().sync.validationIsCurrent).toBe(false);
    expect(now().sync.rustIssues).toEqual([]);
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().sync.rustIssues).toEqual([]); // saved as version 3; the result is for version 2
  });

  it('treats a validation answer for a newer server version as a conflict, then shows it after Reload', async () => {
    const api = fakeApi();
    const issue = { code: 'INVALID_MATCH', pointer: '/spec/routes/0/matches/0/path/value', message: 'bad path' };
    api.validate.mockResolvedValue({ version: 2, valid: false, errors: [issue] });
    const { now } = setup(api); // no local edits: nothing to save, so no 412 can reveal the other tab's write
    await act(() => now().sync.validate());
    expect(api.putDraft).not.toHaveBeenCalled();
    expect(now().sync.saveStatus).toBe('conflict');
    expect(now().sync.validationIsCurrent).toBe(false);
    expect(now().sync.rustIssues).toEqual([]);

    api.getDraft.mockResolvedValueOnce({ version: 2, draft: loadExampleConfig(), base: loadExampleConfig() });
    await act(() => now().sync.reloadServerDraft());
    expect(now().sync.saveStatus).toBe('saved');
    expect(now().sync.serverVersion).toBe(2);
    expect(now().sync.validationIsCurrent).toBe(true);
    expect(now().sync.rustIssues).toEqual([{ ...issue, source: 'rust' }]);
  });

  it('treats an explain answer for a newer server version as a conflict', async () => {
    const api = fakeApi();
    api.explain.mockResolvedValue({ version: 2, valid: false, errors: [] });
    const { now } = setup(api);
    await act(() => now().sync.explain({ host: 'a.localhost', method: 'GET', path: '/api', headers: [] }));
    expect(now().sync.saveStatus).toBe('conflict');
  });

  it('does not report a conflict for answers about the version this tab saved itself', async () => {
    const { now, setHost } = setup();
    setHost('a.localhost');
    await act(() => now().sync.validate());
    expect(now().sync.saveStatus).toBe('saved');
    expect(now().sync.validationIsCurrent).toBe(true);
  });

  it('explain saves first, then asks the server', async () => {
    const { api, now, setHost } = setup();
    setHost('a.localhost');
    const answer = await act(() =>
      now().sync.explain({ host: 'a.localhost', method: 'GET', path: '/api', headers: [] }),
    );
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    expect(api.explain).toHaveBeenCalledWith({ host: 'a.localhost', method: 'GET', path: '/api', headers: [] });
    expect(answer).toMatchObject({ matched: true, route_id: 'echo-route' });
  });

  it('warns before the tab closes while edits are not saved', async () => {
    const api = fakeApi();
    api.putDraft
      .mockImplementationOnce(async () => ({ version: 2 }))
      .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', {}));
    const { setHost, wait } = setup(api);
    const unload = () => {
      const event = new Event('beforeunload', { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    expect(unload()).toBe(false);
    setHost('a.localhost');
    expect(unload()).toBe(true);
    await wait(AUTOSAVE_DELAY_MS);
    expect(unload()).toBe(false);
    setHost('b.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(unload()).toBe(true); // in conflict: never saved
  });

  it('keeps edits unsaved, not failed, when the session ends during a save', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {}));
    const reports: boolean[] = [];
    const { now, setHost, wait } = setup(api, (unsaved) => reports.push(unsaved));
    setHost('a.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    expect(now().sync.saveStatus).toBe('pending');
    expect(now().sync.saveError).toBeNull();
    expect(reports.at(-1)).toBe(true);
    // After sign-in the save is replayed with the same If-Match.
    await act(() => now().sync.flush());
    expect(api.putDraft).toHaveBeenCalledTimes(2);
    expect(api.putDraft.mock.calls[1]![1]).toBe(1);
    expect(now().sync.saveStatus).toBe('saved');
    expect(reports.at(-1)).toBe(false);
  });

  it('reports a failed conflict resolution in place and stays in conflict', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', {}));
    const { now, setHost, wait } = setup(api);
    setHost('mine.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    api.getDraft.mockRejectedValueOnce(new Error('connection refused'));
    expect(await act(() => now().sync.reloadServerDraft())).toBe(false);
    expect(now().sync.resolveError).toBe('connection refused');
    expect(now().sync.saveStatus).toBe('conflict');
    expect(now().sync.resolving).toBe(false);
    expect(now().draft.spec.routes[0]!.hostnames).toEqual(['mine.localhost']);

    expect(await act(() => now().sync.overwriteServerDraft())).toBe(true);
    expect(now().sync.resolveError).toBeNull();
    expect(now().sync.saveStatus).toBe('saved');
  });

  it('runs one conflict resolution at a time and never moves the server version back', async () => {
    const api = fakeApi();
    api.putDraft
      .mockImplementationOnce(async () => ({ version: 6 }))
      .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', {}))
      .mockImplementationOnce(async () => ({ version: 8 }));
    const { now, setHost, wait } = setup(api);
    setHost('a.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().sync.serverVersion).toBe(6);
    setHost('mine.localhost');
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().sync.saveStatus).toBe('conflict');

    // A late answer older than what this browser already saved is ignored, and the conflict stays.
    api.getDraft.mockResolvedValueOnce({ version: 5, draft: loadExampleConfig(), base: loadExampleConfig() });
    expect(await act(() => now().sync.reloadServerDraft())).toBe(false);
    expect(now().sync.serverVersion).toBe(6);
    expect(now().sync.saveStatus).toBe('conflict');
    expect(now().draft.spec.routes[0]!.hostnames).toEqual(['mine.localhost']);

    let answer!: (value: Awaited<ReturnType<typeof api.getDraft>>) => void;
    api.getDraft.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    let first!: Promise<boolean>;
    let second!: Promise<boolean>;
    act(() => {
      first = now().sync.overwriteServerDraft();
      second = now().sync.reloadServerDraft();
    });
    expect(now().sync.resolving).toBe(true);
    expect(await second).toBe(false);
    await act(async () => answer({ version: 7, draft: loadExampleConfig(), base: loadExampleConfig() }));
    expect(await act(() => first)).toBe(true);
    expect(api.getDraft).toHaveBeenCalledTimes(2);
    expect(api.putDraft).toHaveBeenCalledTimes(3);
    expect(api.putDraft.mock.calls[2]![1]).toBe(7);
    expect(now().sync.serverVersion).toBe(8);
    expect(now().sync.saveStatus).toBe('saved');
    expect(now().draft.spec.routes[0]!.hostnames).toEqual(['mine.localhost']);
  });
});
