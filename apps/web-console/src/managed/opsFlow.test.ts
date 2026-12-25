import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer, TimedOut } from '../api/client';
import { fakeManagedApi, policy, rolloutDetail, revision } from '../test/fakeManagedApi';
import { classifyWriteFailure, haltRollout, promoteRollout, rollBack, savePolicy } from './opsFlow';
import { RECHECK_DELAY_MS } from './publishFlow';

const wait = vi.fn(async () => undefined);
beforeEach(() => wait.mockClear());
const ctx = (api: ReturnType<typeof fakeManagedApi>) => ({ api, csrfToken: 'csrf-1', wait });
const problem = (status: number, code: string, body: Record<string, unknown> = {}) => new ApiError(status, code, '', { code, ...body }, null);
const read = (over = {}) => ({ rollout: rolloutDetail(over), etag: '"4"', serverNow: null });

describe('classifyWriteFailure', () => {
  it.each([
    [problem(412, 'version_conflict'), 'refused'],
    [problem(409, 'rollout_not_open', { state: 'halted' }), 'refused'],
    [problem(403, 'step_up_required'), 'refused'],
    [problem(403, 'forbidden'), 'refused'],
    [problem(422, 'revision_invalid'), 'refused'],
    [problem(503, 'set_busy'), 'not_done'],
    [problem(503, 'validator_busy'), 'not_done'],
    [problem(503, 'database_unavailable'), 'unknown'],
    [problem(504, 'gatewayd_timeout'), 'unknown'],
    [problem(502, 'gatewayd_failed'), 'unknown'],
    [problem(500, 'internal'), 'unknown'],
    [new NoAnswer(), 'unknown'],
    [new TimedOut(), 'unknown'],
  ])('%#: %s', (error, kind) => {
    expect(classifyWriteFailure(error).kind).toBe(kind);
  });

  it('keeps the errors list of a 422, cleaned and cut', () => {
    const failure = classifyWriteFailure(problem(422, 'revision_invalid', { errors: [{ code: 'E1', pointer: '/spec/routes/0', message: 'bad\u202e' }, 'x', 7] }));
    expect(failure.errors).toEqual([{ code: 'E1', pointer: '/spec/routes/0', message: 'bad\ufffd' }]);
    expect(classifyWriteFailure(problem(422, 'revision_invalid')).errors).toEqual([]);
  });

  it('keeps the state a 409 rollout_not_open names, cleaned', () => {
    expect(classifyWriteFailure(problem(409, 'rollout_not_open', { state: 'halted' })).state).toBe('halted');
    expect(classifyWriteFailure(problem(409, 'rollout_not_open', { state: 'a\u202eb' })).state).toBe('a\ufffdb');
    expect(classifyWriteFailure(problem(412, 'version_conflict')).state).toBeNull();
  });

  it('says what the person can do next for a stale version and for a missing step-up', () => {
    expect(classifyWriteFailure(problem(412, 'version_conflict')).next).toBe('read_again');
    expect(classifyWriteFailure(problem(409, 'rollout_not_open')).next).toBe('read_again');
    expect(classifyWriteFailure(problem(403, 'step_up_required')).next).toBe('step_up');
    expect(classifyWriteFailure(problem(422, 'revision_invalid')).next).toBe('none');
  });

  it('never carries a wait-and-retry hint for an unknown outcome', () => {
    expect(classifyWriteFailure(problem(504, 'gatewayd_timeout')).problem.retryAfter).toBeNull();
  });
});

describe('haltRollout', () => {
  const target = { setId: 'set-1', rolloutId: 'r-1', version: 4, subject: 'user-1' };

  it('returns the halted rollout on an answer', async () => {
    const api = fakeManagedApi();
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome.kind).toBe('done');
    expect(api.haltRollout).toHaveBeenCalledWith('csrf-1', 'set-1', 'r-1', 4);
  });

  it('does not read anything after a refusal and never calls the write twice', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw problem(409, 'rollout_not_open', { state: 'promoted' }); } });
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'refused', next: 'read_again' });
    expect(api.getRollout).not.toHaveBeenCalled();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('says not done for a busy set without reading', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw problem(503, 'set_busy'); } });
    expect((await haltRollout(ctx(api), target)).kind).toBe('not_done');
    expect(api.getRollout).not.toHaveBeenCalled();
  });

  it('with no answer, finds the halt by this person in the first read and stops', async () => {
    const api = fakeManagedApi({
      haltRollout: async () => { throw new NoAnswer(); },
      getRollout: async () => read({ state: 'halted', halted_by: 'user-1', version: 5 }),
    });
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: true });
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    expect(wait).not.toHaveBeenCalled();
  });

  it('with no answer and the rollout halted by someone else, says someone else changed it', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new TimedOut(); }, getRollout: async () => read({ state: 'halted', halted_by: 'pat-publisher', version: 5 }) });
    expect(await haltRollout(ctx(api), target)).toMatchObject({ kind: 'changed_by_other', state: 'halted' });
  });

  it('with no answer and the rollout unchanged in two reads 3 s apart, says it did not happen', async () => {
    wait.mockClear();
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'canary', version: 4 }) });
    expect((await haltRollout(ctx(api), target)).kind).toBe('not_applied');
    expect(api.getRollout).toHaveBeenCalledTimes(2);
    expect(wait).toHaveBeenCalledWith(RECHECK_DELAY_MS);
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('cannot tell when the reads fail or the version moved without the state', async () => {
    const failing = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => { throw new NoAnswer(); } });
    expect((await haltRollout(ctx(failing), target)).kind).toBe('cannot_tell');
    const moved = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'canary', version: 9 }) });
    expect((await haltRollout(ctx(moved), target)).kind).toBe('cannot_tell');
  });
});

describe('promoteRollout', () => {
  const target = { setId: 'set-1', rolloutId: 'r-1', version: 4, subject: 'user-1' };

  it('recognises its own forced promotion by the subject, and not the distributor automatic one', async () => {
    const own = fakeManagedApi({ promoteRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'promoted', promoted_by: 'user-1', version: 5 }) });
    expect(await promoteRollout(ctx(own), target)).toMatchObject({ kind: 'done', recovered: true });
    const automatic = fakeManagedApi({ promoteRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'promoted', promoted_by: 'system:distributor', version: 5 }) });
    expect(await promoteRollout(ctx(automatic), target)).toMatchObject({ kind: 'changed_by_other', state: 'promoted' });
  });

  it('shows a halt or a replacement that happened meanwhile as a change by someone else', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'superseded', version: 5 }) });
    expect(await promoteRollout(ctx(api), target)).toMatchObject({ kind: 'changed_by_other', state: 'superseded' });
  });
});

describe('rollBack', () => {
  const target = { setId: 'set-1', targetGeneration: 3, currentGeneration: 6, contentSha256: 'cd'.repeat(32), draftVersion: null, subject: 'user-1' };
  const ours = (over = {}) => revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1', content_sha256: 'cd'.repeat(32), ...over });

  it('returns the new revision on an answer', async () => {
    const api = fakeManagedApi();
    const outcome = await rollBack(ctx(api), target);
    expect(outcome.kind).toBe('done');
    expect(api.rollback).toHaveBeenCalledWith('csrf-1', 'set-1', { generation: 3, currentGeneration: 6, draftVersion: null });
  });

  it('with no answer, finds a rollback revision by this person with the chosen rollback_of and the target content', async () => {
    const api = fakeManagedApi({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [ours()], next_before: null }) });
    const outcome = await rollBack(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: true });
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['another person', { published_by: 'pat-publisher' }],
    ['a publish, not a rollback', { kind: 'publish' as const, rollback_of: null }],
    ['another rollback target', { rollback_of: 2 }],
    ['other content', { content_sha256: 'ee'.repeat(32) }],
    ['the wrong generation', { generation: 8 }],
  ])('does not take a revision by %s for its own', async (_name, over) => {
    const api = fakeManagedApi({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [ours(over)], next_before: null }) });
    const outcome = await rollBack(ctx(api), target);
    expect(outcome.kind).not.toBe('done');
  });

  it('finds its own rollback although another person published after it', async () => {
    const api = fakeManagedApi({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [revision(8, { published_by: 'pat-publisher' }), ours()], next_before: null }) });
    expect(await rollBack(ctx(api), target)).toMatchObject({ kind: 'done', recovered: true });
    expect(api.listRevisions).toHaveBeenCalledWith('set-1', { limit: 3 });
  });

  it('says no generation was created when two reads both show the generation it started from', async () => {
    wait.mockClear();
    const api = fakeManagedApi({ rollback: async () => { throw new TimedOut(); }, listRevisions: async () => ({ items: [revision(6)], next_before: null }) });
    expect((await rollBack(ctx(api), target)).kind).toBe('not_applied');
    expect(api.listRevisions).toHaveBeenCalledTimes(2);
    expect(wait).toHaveBeenCalledWith(RECHECK_DELAY_MS);
  });

  it('cannot tell when a newer generation is not ours, and when a 504 from the validator leaves no proof', async () => {
    const api = fakeManagedApi({ rollback: async () => { throw problem(504, 'gatewayd_timeout'); }, listRevisions: async () => ({ items: [revision(7, { published_by: 'pat-publisher' })], next_before: null }) });
    expect((await rollBack(ctx(api), target)).kind).toBe('cannot_tell');
  });

  it.each([['revision_invalid', 422], ['no_changes', 409], ['not_validated', 409], ['generation_conflict', 412], ['revision_not_found', 404]])('shows %s as a refusal and reads nothing', async (code, status) => {
    const api = fakeManagedApi({ rollback: async () => { throw problem(status, code); } });
    expect(await rollBack(ctx(api), target)).toMatchObject({ kind: 'refused' });
    expect(api.listRevisions).not.toHaveBeenCalled();
  });

  it('passes the draft version on when the draft is to be replaced', async () => {
    const api = fakeManagedApi();
    await rollBack(ctx(api), { ...target, draftVersion: 9 });
    expect(api.rollback).toHaveBeenCalledWith('csrf-1', 'set-1', { generation: 3, currentGeneration: 6, draftVersion: 9 });
  });
});

describe('savePolicy', () => {
  const target = { setId: 'set-1', version: 2, canarySoakSeconds: 90, maxStaleSeconds: null, subject: 'user-1' };

  it('returns the saved policy on an answer', async () => {
    const outcome = await savePolicy(ctx(fakeManagedApi()), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: false });
  });

  it('with no answer, finds version + 1 by this person with the same values', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 90, max_stale_seconds: null }) });
    expect(await savePolicy(ctx(api), target)).toMatchObject({ kind: 'done', recovered: true });
  });

  it('does not take version + 1 with other values or by another person for its own', async () => {
    const other = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'ada-admin', canary_soak_seconds: 90 }) });
    expect((await savePolicy(ctx(other), target)).kind).toBe('changed_by_other');
    const values = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 91 }) });
    expect((await savePolicy(ctx(values), target)).kind).toBe('changed_by_other');
  });

  it('says it was not saved when two reads show the version it started from', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 2 }) });
    expect((await savePolicy(ctx(api), target)).kind).toBe('not_applied');
  });

  it('keeps a 412 as a refusal that says to read again', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw problem(412, 'version_conflict'); } });
    expect(await savePolicy(ctx(api), target)).toMatchObject({ kind: 'refused', next: 'read_again' });
  });
});
