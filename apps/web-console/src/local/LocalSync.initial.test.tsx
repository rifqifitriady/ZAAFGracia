import { act, render } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { DraftProvider } from '../draft/DraftProvider';
import { loadExampleConfig } from '../draft/example';
import { fakeApi } from '../test/fakeApi';
import { AUTOSAVE_DELAY_MS, LocalSyncProvider, useLocalSync, type DraftSyncApi, type LocalSync } from './LocalSync';

function mount(props: { api?: DraftSyncApi; initialVersion: number; initialServerJson?: string | null; onUnsavedChange?: (unsaved: boolean) => void }) {
  let sync!: LocalSync;
  const Probe = () => {
    const value = useLocalSync()!;
    useEffect(() => {
      sync = value;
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
  return { api: mocks, now: () => sync, wait };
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
