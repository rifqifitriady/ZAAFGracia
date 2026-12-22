import { act, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import type { GatewayConfig } from '../contract/native-config';
import { DraftProvider, useDraft } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { fakeApi } from '../test/fakeApi';
import { AUTOSAVE_DELAY_MS, LocalSyncProvider, ServerDraftUnreadable, useLocalSync, type DraftSyncApi, type LocalSync } from './LocalSync';

function mount(props: { api?: DraftSyncApi; initialVersion: number; initialServerJson?: string | null; onUnsavedChange?: (unsaved: boolean) => void }) {
  let sync!: LocalSync;
  let draft!: GatewayConfig;
  let dispatch!: ReturnType<typeof useDraft>['dispatch'];
  const Probe = () => {
    const value = useLocalSync()!;
    const state = useDraft();
    useEffect(() => {
      sync = value;
      draft = state.draft;
      dispatch = state.dispatch;
    });
    return null;
  };
  // `mocks` is what the assertions read; `props.api` (a narrower object over the same mocks) is what the provider gets.
  const mocks = fakeApi();
  render(
    <DraftProvider initialConfig={loadExampleConfig()} base={loadExampleConfig()}>
      <LocalSyncProvider api={props.api ?? mocks} initialVersion={props.initialVersion} initialServerJson={props.initialServerJson} onUnsavedChange={props.onUnsavedChange}>
        <Probe />
      </LocalSyncProvider>
    </DraftProvider>,
  );
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  const edit = (host: string) =>
    act(() => {
      const route = draft.spec.routes[0]!;
      dispatch({ type: 'upsertRoute', previousId: route.id, route: { ...route, hostnames: [host] } });
    });
  return { api: mocks, now: () => sync, draft: () => draft, edit, wait };
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe('LocalSyncProvider initialServerJson', () => {
  it('does not save anything when the server holds the draft the browser started with (local mode)', async () => {
    const { api, now, wait } = mount({ initialVersion: 1 });
    await wait(AUTOSAVE_DELAY_MS * 3);
    expect(api.putDraft).not.toHaveBeenCalled();
    expect(now().saveStatus).toBe('saved');
  });

  it('writes the browser draft once, with version 0, when the server holds no document', async () => {
    const unsaved = vi.fn();
    const { api, now, wait } = mount({ initialVersion: 0, initialServerJson: null, onUnsavedChange: unsaved });
    expect(now().saveStatus).toBe('pending');
    expect(unsaved).toHaveBeenLastCalledWith(true);
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    const [json, version] = api.putDraft.mock.calls[0]!;
    expect(version).toBe(0);
    expect(JSON.parse(json)).toEqual(loadExampleConfig());
    expect(now().saveStatus).toBe('saved');
    expect(now().serverVersion).toBe(1);
    expect(unsaved).toHaveBeenLastCalledWith(false);
    await wait(AUTOSAVE_DELAY_MS * 3);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
  });

  it('saves when the server holds other JSON than the browser draft, using the version it was given', async () => {
    const { api, wait } = mount({ initialVersion: 7, initialServerJson: '{"older":true}' });
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    expect(api.putDraft.mock.calls[0]![1]).toBe(7);
  });

  it('works with an api that has only the four draft calls', async () => {
    const calls: unknown[][] = [];
    const narrow: DraftSyncApi = {
      getDraft: async () => Promise.reject(new Error('not used')),
      putDraft: async (...args) => {
        calls.push(args);
        return { version: 1 };
      },
      validate: async () => ({ version: 1, valid: true, errors: [] }),
      explain: async () => Promise.reject(new Error('not used')),
    };
    const { now, wait } = mount({ api: narrow, initialVersion: 0, initialServerJson: null });
    await wait(AUTOSAVE_DELAY_MS);
    expect(calls).toHaveLength(1);
    expect(now().saveStatus).toBe('saved');
  });
});

describe('LocalSyncProvider with a server that holds no document', () => {
  it('shows the conflict, keeps the edit and overwrites at the new version when a second writer got in first', async () => {
    const api = fakeApi({
      putDraft: vi
        .fn<DraftSyncApi['putDraft']>()
        .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Someone saved a newer draft.', { code: 'version_conflict' }))
        .mockResolvedValue({ version: 6 }),
      getDraft: async () => ({ version: 5, draft: { ...loadExampleConfig(), metadata: { name: 'written-by-the-other-editor' } }, base: loadExampleConfig() }),
    });
    const { now, draft, wait } = mount({ api, initialVersion: 0, initialServerJson: null });
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().saveStatus).toBe('conflict');
    expect(draft()).toEqual(loadExampleConfig());
    await act(async () => void (await now().overwriteServerDraft()));
    expect(api.putDraft).toHaveBeenLastCalledWith(expect.any(String), 5);
    expect(now().saveStatus).toBe('saved');
    expect(now().serverVersion).toBe(6);
  });

  it('keeps the edit as unsaved after a failed first write and does not retry on its own', async () => {
    const unsaved = vi.fn();
    const api = fakeApi({ putDraft: vi.fn<DraftSyncApi['putDraft']>(async () => Promise.reject(new Error('the control plane is down'))) });
    const { now, wait } = mount({ api, initialVersion: 0, initialServerJson: null, onUnsavedChange: unsaved });
    await wait(AUTOSAVE_DELAY_MS);
    expect(now().saveStatus).toBe('error');
    expect(now().saveError).toContain('the control plane is down');
    expect(unsaved).toHaveBeenLastCalledWith(true);
    await wait(AUTOSAVE_DELAY_MS * 5);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
  });
});

describe('a conflict with a server draft the editors cannot open', () => {
  const unreadable = () => new ServerDraftUnreadable(9, 'The saved draft is not shaped like a gateway configuration.');
  const conflicted = async () => {
    const api = fakeApi({
      putDraft: vi
        .fn<DraftSyncApi['putDraft']>()
        .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Someone saved a newer draft.', { code: 'version_conflict' }))
        .mockResolvedValue({ version: 10 }),
      getDraft: async () => Promise.reject(unreadable()),
    });
    const view = mount({ api, initialVersion: 3, initialServerJson: '{"older":true}' });
    await view.wait(AUTOSAVE_DELAY_MS);
    expect(view.now().saveStatus).toBe('conflict');
    return { ...view, api };
  };

  it('lets the user overwrite it: the edits are saved against the version the server holds now', async () => {
    const { api, now, draft, wait } = await conflicted();
    const mine = JSON.stringify(draft());
    await act(async () => void (await now().overwriteServerDraft()));
    expect(api.putDraft).toHaveBeenCalledTimes(2);
    const [json, version] = api.putDraft.mock.calls[1]!;
    expect(version).toBe(9);
    expect(json).toBe(mine);
    expect(now().saveStatus).toBe('saved');
    expect(now().serverVersion).toBe(10);
    expect(now().unreadableServerDraft).toBeNull();
    await wait(AUTOSAVE_DELAY_MS * 3);
    expect(api.putDraft).toHaveBeenCalledTimes(2);
  });

  it('does not touch the edits on Reload; it says why and offers the starting configuration instead', async () => {
    const { api, now, draft } = await conflicted();
    const mine = JSON.stringify(draft());
    await act(async () => void (await now().reloadServerDraft()));
    expect(now().saveStatus).toBe('conflict');
    expect(now().unreadableServerDraft).toContain('not shaped like a gateway configuration');
    expect(JSON.stringify(draft())).toBe(mine);
    expect(api.putDraft).toHaveBeenCalledTimes(1);
  });

  it('replaces the edits with the starting configuration only when asked, and then saves it over the server draft', async () => {
    const { api, now, draft, edit, wait } = await conflicted();
    await edit('typed.example.test');
    await act(async () => void (await now().reloadServerDraft()));
    expect(draft().spec.routes[0]!.hostnames).toEqual(['typed.example.test']);
    await act(async () => void now().startFromBase());
    expect(draft()).toEqual(loadExampleConfig());
    await wait(AUTOSAVE_DELAY_MS);
    expect(api.putDraft).toHaveBeenCalledTimes(2);
    expect(api.putDraft.mock.calls[1]![1]).toBe(9);
    expect(now().saveStatus).toBe('saved');
  });

  it('refuses to replace the edits when there is no unreadable server draft to start over from', async () => {
    const { now, draft } = mount({ initialVersion: 1 });
    const before = JSON.stringify(draft());
    await act(async () => void now().startFromBase());
    expect(JSON.stringify(draft())).toBe(before);
  });
});
