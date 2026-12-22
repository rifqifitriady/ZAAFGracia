import { describe, expect, it } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer } from '../api/client';
import { loadExampleConfig } from '../draft/example';
import { draftRead, fakeManagedApi, SET_ID, validationRead } from '../test/fakeManagedApi';
import { ServerDraftUnreadable } from '../local/LocalSync';
import { describeProblem } from './managedErrors';
import { DraftNotEditable, editableConfig, managedDraftApi } from './managedDraftApi';

const base = loadExampleConfig();
const adapter = (over = {}) => {
  const api = fakeManagedApi(over);
  return { api, sync: managedDraftApi({ api, csrfToken: 'csrf-1', setId: SET_ID, base }) };
};

describe('editableConfig', () => {
  it('accepts a document with the five lists, and nothing else', () => {
    expect(editableConfig(base)).toBe(base);
    expect(editableConfig(null)).toBeNull();
    expect(editableConfig([])).toBeNull();
    expect(editableConfig({ spec: {} })).toBeNull();
    expect(editableConfig({ spec: { ...base.spec, routes: [1] } })).toBeNull();
    expect(editableConfig({ ...base, spec: { ...base.spec, plugins: undefined } })).toBeNull();
  });
});

describe('managedDraftApi', () => {
  it('reads the draft as the version, the document and the base the editors compare with', async () => {
    const { api, sync } = adapter({ getDraft: async () => draftRead({ version: 4, document: base }) });
    const read = await sync.getDraft();
    expect(read).toEqual({ version: 4, draft: base, base });
    expect(api.getDraft).toHaveBeenCalledWith(SET_ID);
  });

  it('refuses a draft with no document, or one that is not shaped like a configuration, with a reason', async () => {
    const empty = adapter({ getDraft: async () => draftRead({ version: 0, document: null, content_sha256: null, validation: null }) });
    await expect(empty.sync.getDraft()).rejects.toMatchObject({ name: 'DraftNotEditable', reason: 'empty' });
    const odd = adapter({ getDraft: async () => draftRead({ document: { spec: [] } }) });
    await expect(odd.sync.getDraft()).rejects.toBeInstanceOf(DraftNotEditable);
    await expect(odd.sync.getDraft()).rejects.toMatchObject({ reason: 'shape' });
  });

  it('saves the parsed JSON with the CSRF token, the set and the version, and resolves with the new version', async () => {
    const { api, sync } = adapter();
    const saved = await sync.putDraft(JSON.stringify(base), 3);
    expect(saved).toEqual({ version: 4 });
    expect(api.putDraft).toHaveBeenCalledWith('csrf-1', SET_ID, base, 3);
  });

  it('validates the saved draft without a version and maps the answer to the local shape', async () => {
    const { api, sync } = adapter({
      validateDraft: async () => validationRead({ draft_version: 5, valid: false, errors: [{ code: 'x', pointer: '/spec', message: 'bad' }] }),
    });
    expect(await sync.validate()).toEqual({ version: 5, valid: false, errors: [{ code: 'x', pointer: '/spec', message: 'bad' }] });
    expect(api.validateDraft).toHaveBeenCalledWith('csrf-1', SET_ID);
  });

  it('has no explain, and says so in plain words', async () => {
    const { sync } = adapter();
    await expect(sync.explain({} as never)).rejects.toThrow(/not available/i);
  });

  it('keeps an ApiError an ApiError (the sync reads 412 and 401) but replaces its text with ours', async () => {
    const { sync } = adapter({ putDraft: async () => Promise.reject(new ApiError(412, 'version_conflict', 'The console server answered with HTTP 412.', { code: 'version_conflict' })) });
    const error = await sync.putDraft('{}', 1).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(412);
    expect((error as ApiError).message).toContain('newer draft');
  });

  it('turns no answer into our own text, not the local console wording of the raw error', async () => {
    const raw = new NoAnswer();
    const { sync } = adapter({ putDraft: async () => Promise.reject(raw) });
    const error = await sync.putDraft('{}', 1).catch((e: unknown) => e);
    expect(error).not.toBeInstanceOf(NoAnswer);
    expect(error).toBeInstanceOf(Error);
    expect((error as Error).message).toBe(describeProblem(new NoAnswer()).text);
    expect((error as Error).message).not.toBe(raw.message);
  });

  it('turns an unreadable answer into our own text too', async () => {
    const raw = new BackendUnavailable();
    const { sync } = adapter({ validateDraft: async () => Promise.reject(raw) });
    const error = await sync.validate().catch((e: unknown) => e);
    expect(error).not.toBeInstanceOf(BackendUnavailable);
    expect((error as Error).message).toBe(describeProblem(new BackendUnavailable()).text);
    expect((error as Error).message).not.toBe(raw.message);
  });

  it('carries the version of a draft it cannot open, so a conflict can still be resolved', async () => {
    const { sync } = adapter({ getDraft: async () => draftRead({ version: 8, document: { spec: [] } }) });
    const error = await sync.getDraft().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ServerDraftUnreadable);
    expect((error as ServerDraftUnreadable).version).toBe(8);
    const empty = adapter({ getDraft: async () => draftRead({ version: 0, document: null }) });
    expect(await empty.sync.getDraft().catch((e: unknown) => e)).toMatchObject({ version: 0, reason: 'empty' });
  });

  it('saves and reads back a secret-looking value exactly as typed, never masked', async () => {
    const secret = { ...base, spec: { ...base.spec, backends: [{ ...base.spec.backends[0]!, auth: { password: 'p-9f3', token: 'tok-1' } }] } };
    let stored: unknown = null;
    const { sync } = adapter({
      putDraft: async (_csrf: string, _set: string, document: unknown, version: number) => {
        stored = document;
        return { version: version + 1 };
      },
      getDraft: async () => draftRead({ document: stored }),
    });
    await sync.putDraft(JSON.stringify(secret), 1);
    expect(stored).toEqual(secret);
    expect((await sync.getDraft()).draft).toEqual(secret);
  });

  it('sends exactly the JSON it was given, parsed, and nothing else', async () => {
    const { api, sync } = adapter();
    await sync.putDraft('{"spec":{"routes":[]}}', 2);
    expect(api.putDraft).toHaveBeenCalledWith('csrf-1', SET_ID, { spec: { routes: [] } }, 2);
  });
});
