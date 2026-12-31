import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer, TimedOut } from '../api/client';
import type { ManagedApi } from './ManagedApi';
import { fakeManagedApi, policy, rolloutDetail, revision } from '../test/fakeManagedApi';
import { classifyWriteFailure, haltRollout, promoteRollout, rollBack, savePolicy, type Ctx } from './opsFlow';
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
    [problem(503, 'secret_busy'), 'not_done'],
    [problem(503, 'validator_busy'), 'not_done'],
    [problem(503, 'idp_unavailable'), 'not_done'],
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

  it('keeps the wait the console asked for when the identity provider is down, and the problem code', () => {
    const failure = classifyWriteFailure(new ApiError(503, 'idp_unavailable', '', { code: 'idp_unavailable' }, 5));
    expect(failure.kind).toBe('not_done');
    expect(failure.problem).toMatchObject({ code: 'idp_unavailable', retryAfter: 5 });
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

  it.each([
    ['superseded by a publish', { state: 'superseded' as const, halted_by: 'user-1', version: 7 }],
    ['promoted by an administrator', { state: 'promoted' as const, halted_by: 'user-1', promoted_by: 'ada-admin', version: 7 }],
  ])('with no answer, still finds its own halt after the rollout was %s', async (_name, over) => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read(over) });
    const outcome = await haltRollout(ctx(api), target);
    expect(outcome).toMatchObject({ kind: 'done', recovered: true });
    if (outcome.kind === 'done') expect(outcome.value.rollout.state).toBe(over.state);
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('does not take a rollout superseded or promoted without a halt by this person for its own', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => read({ state: 'superseded', halted_by: null, version: 7 }) });
    expect(await haltRollout(ctx(api), target)).toMatchObject({ kind: 'changed_by_other', state: 'superseded' });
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

  it('cannot tell when the policy moved two versions: its own save may have landed and been overwritten', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 4, updated_by: 'ada-admin' }) });
    expect((await savePolicy(ctx(api), target)).kind).toBe('cannot_tell');
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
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

// --- every flow, the same safety properties ---------------------------------------------------------------

const rolloutTarget = { setId: 'set-1', rolloutId: 'r-1', version: 4, subject: 'user-1' };
const rollbackTarget = { setId: 'set-1', targetGeneration: 3, currentGeneration: 6, contentSha256: 'cd'.repeat(32), draftVersion: null, subject: 'user-1' };
const policyTarget = { setId: 'set-1', version: 2, canarySoakSeconds: 90, maxStaleSeconds: null, subject: 'user-1' };

type Reply<T> = T | Error;
/** Answers the reads in turn (an Error is thrown); the last one repeats. */
const seq = <T>(...replies: Array<Reply<T>>) => {
  let i = 0;
  return async (): Promise<T> => {
    const reply = replies[Math.min(i++, replies.length - 1)]!;
    if (reply instanceof Error) throw reply;
    return reply;
  };
};

interface FlowCase {
  name: string;
  write: 'haltRollout' | 'promoteRollout' | 'rollback' | 'putPolicy';
  readName: 'getRollout' | 'listRevisions' | 'getPolicy';
  run: (c: Ctx) => Promise<{ kind: string; recovered?: boolean; next?: string }>;
  /** What a read shows when the write did not happen. */
  unchanged: () => unknown;
  /** What a read shows when the write happened and was this person's. */
  ours: () => unknown;
}

const flowCases: FlowCase[] = [
  {
    name: 'haltRollout',
    write: 'haltRollout',
    readName: 'getRollout',
    run: (c) => haltRollout(c, rolloutTarget),
    unchanged: () => read({ state: 'canary', version: 4 }),
    ours: () => read({ state: 'halted', halted_by: 'user-1', version: 5 }),
  },
  {
    name: 'promoteRollout',
    write: 'promoteRollout',
    readName: 'getRollout',
    run: (c) => promoteRollout(c, rolloutTarget),
    unchanged: () => read({ state: 'canary', version: 4 }),
    ours: () => read({ state: 'promoted', promoted_by: 'user-1', version: 5 }),
  },
  {
    name: 'rollBack',
    write: 'rollback',
    readName: 'listRevisions',
    run: (c) => rollBack(c, rollbackTarget),
    unchanged: () => ({ items: [revision(6)], next_before: null }),
    ours: () => ({ items: [revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1', content_sha256: 'cd'.repeat(32) })], next_before: null }),
  },
  {
    name: 'savePolicy',
    write: 'putPolicy',
    readName: 'getPolicy',
    run: (c) => savePolicy(c, policyTarget),
    unchanged: () => policy({ version: 2 }),
    ours: () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 90, max_stale_seconds: null }),
  },
];

/** An api whose write throws `failure` and whose read answers from `reads`. */
const apiFor = (flow: FlowCase, failure: Error, reads?: () => Promise<unknown>) =>
  fakeManagedApi({ [flow.write]: async () => { throw failure; }, ...(reads ? { [flow.readName]: reads } : {}) } as Partial<ManagedApi>);

describe.each(flowCases)('$name', (flow) => {
  afterEach(() => vi.useRealTimers());

  it('sends the write once and reads nothing when the answer is a refusal', async () => {
    for (const [status, code] of [[412, 'version_conflict'], [403, 'forbidden'], [422, 'revision_invalid'], [409, 'rollout_not_open']] as const) {
      const api = apiFor(flow, problem(status, code));
      expect((await flow.run(ctx(api))).kind).toBe('refused');
      expect(api[flow.write]).toHaveBeenCalledTimes(1);
      expect(api[flow.readName]).not.toHaveBeenCalled();
    }
  });

  it('says to sign in again when the step-up is missing, and reads nothing', async () => {
    const api = apiFor(flow, problem(403, 'step_up_required'));
    expect(await flow.run(ctx(api))).toMatchObject({ kind: 'refused', next: 'step_up' });
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
    expect(api[flow.readName]).not.toHaveBeenCalled();
  });

  it.each(['set_busy', 'validator_busy', 'idp_unavailable', 'secret_busy'])('says not done for %s, reads nothing and sends the write once', async (code) => {
    const api = apiFor(flow, problem(503, code));
    expect((await flow.run(ctx(api))).kind).toBe('not_done');
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
    expect(api[flow.readName]).not.toHaveBeenCalled();
  });

  it('with no answer, finds its own change in the first read, stops, and sends the write once', async () => {
    const api = apiFor(flow, new NoAnswer(), seq(flow.ours()));
    expect(await flow.run(ctx(api))).toMatchObject({ kind: 'done', recovered: true });
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
    expect(api[flow.readName]).toHaveBeenCalledTimes(1);
    expect(wait).not.toHaveBeenCalled();
  });

  it('with no answer, reads, waits the delay, reads again and finds its own change in the second read', async () => {
    const events: string[] = [];
    const api = apiFor(flow, new TimedOut(), async () => { events.push('read'); return events.filter((e) => e === 'read').length === 1 ? flow.unchanged() : flow.ours(); });
    const waiting = async (ms: number) => { events.push(`wait ${ms}`); };
    expect(await flow.run({ api, csrfToken: 'csrf-1', wait: waiting })).toMatchObject({ kind: 'done', recovered: true });
    expect(events).toEqual(['read', `wait ${RECHECK_DELAY_MS}`, 'read']);
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
  });

  it('with no answer and two reads that show nothing happened, says so, in that order, and sends the write once', async () => {
    const events: string[] = [];
    const api = apiFor(flow, new NoAnswer(), async () => { events.push('read'); return flow.unchanged(); });
    const waiting = async (ms: number) => { events.push(`wait ${ms}`); };
    expect((await flow.run({ api, csrfToken: 'csrf-1', wait: waiting })).kind).toBe('not_applied');
    expect(events).toEqual(['read', `wait ${RECHECK_DELAY_MS}`, 'read']);
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
  });

  it('cannot tell when the first read fails, and does not wait or read again', async () => {
    const api = apiFor(flow, new NoAnswer(), seq(new NoAnswer()));
    expect((await flow.run(ctx(api))).kind).toBe('cannot_tell');
    expect(api[flow.readName]).toHaveBeenCalledTimes(1);
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
    expect(wait).not.toHaveBeenCalled();
  });

  it('cannot tell when the second read fails after a first read that showed nothing', async () => {
    const api = apiFor(flow, new NoAnswer(), seq(flow.unchanged(), new NoAnswer()));
    expect((await flow.run(ctx(api))).kind).toBe('cannot_tell');
    expect(api[flow.readName]).toHaveBeenCalledTimes(2);
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
  });

  it('cannot tell when the wait itself fails', async () => {
    const api = apiFor(flow, new NoAnswer(), seq(flow.unchanged()));
    const broken = async () => { throw new Error('timer'); };
    expect((await flow.run({ api, csrfToken: 'csrf-1', wait: broken })).kind).toBe('cannot_tell');
    expect(api[flow.readName]).toHaveBeenCalledTimes(1);
    expect(api[flow.write]).toHaveBeenCalledTimes(1);
  });

  describe('with the real wait and fake timers', () => {
    it('issues the second read after RECHECK_DELAY_MS and not before', async () => {
      vi.useFakeTimers();
      const api = apiFor(flow, new NoAnswer(), seq(flow.unchanged()));
      const outcome = flow.run({ api, csrfToken: 'csrf-1' });
      await vi.advanceTimersByTimeAsync(0);
      expect(api[flow.readName]).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS - 1);
      expect(api[flow.readName]).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(api[flow.readName]).toHaveBeenCalledTimes(2);
      expect((await outcome).kind).toBe('not_applied');
      expect(api[flow.write]).toHaveBeenCalledTimes(1);
      expect(vi.getTimerCount()).toBe(0);
    });

    it('never waits and never reads again when the first read is conclusive', async () => {
      vi.useFakeTimers();
      const api = apiFor(flow, new NoAnswer(), seq(flow.ours()));
      const outcome = flow.run({ api, csrfToken: 'csrf-1' });
      await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS * 3);
      expect(await outcome).toMatchObject({ kind: 'done', recovered: true });
      expect(api[flow.readName]).toHaveBeenCalledTimes(1);
      expect(api[flow.write]).toHaveBeenCalledTimes(1);
    });

    it('starts no timer when the write is answered or refused', async () => {
      vi.useFakeTimers();
      const answered = fakeManagedApi();
      expect((await flow.run({ api: answered, csrfToken: 'csrf-1' })).kind).toBe('done');
      const refused = apiFor(flow, problem(412, 'version_conflict'));
      expect((await flow.run({ api: refused, csrfToken: 'csrf-1' })).kind).toBe('refused');
      expect(vi.getTimerCount()).toBe(0);
    });
  });
});

describe('reads that disagree', () => {
  const target = { setId: 'set-1', rolloutId: 'r-1', version: 4, subject: 'user-1' };

  it('halt: cannot tell when the first read is unclear and the second shows nothing', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: seq(read({ state: 'canary', version: 9 }), read({ state: 'canary', version: 4 })) });
    expect((await haltRollout(ctx(api), target)).kind).toBe('cannot_tell');
    expect(api.getRollout).toHaveBeenCalledTimes(2);
  });

  it('halt: says someone else changed it when the second read shows another person halted it', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: seq(read({ state: 'canary', version: 4 }), read({ state: 'halted', halted_by: 'pat-publisher', version: 5 })) });
    expect(await haltRollout(ctx(api), target)).toMatchObject({ kind: 'changed_by_other', state: 'halted' });
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('policy: someone else saved version + 1 in the second read', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: seq(policy({ version: 2 }), policy({ version: 3, updated_by: 'ada-admin' })) });
    expect((await savePolicy(ctx(api), policyTarget)).kind).toBe('changed_by_other');
  });
});
