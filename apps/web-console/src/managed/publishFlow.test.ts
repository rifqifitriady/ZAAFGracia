import { describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, NoAnswer, TimedOut } from '../api/client';
import { fakeManagedApi, revision, SET_ID, SHA } from '../test/fakeManagedApi';
import { publishDraft, RECHECK_DELAY_MS, type PublishTarget } from './publishFlow';

const target: PublishTarget = { setId: SET_ID, draftVersion: 3, generation: 5, contentSha256: SHA, subject: 'user-1' };
const mine = (over = {}) => revision(6, { content_sha256: SHA, published_by: 'user-1', kind: 'publish', ...over });
const newest = (item: ReturnType<typeof revision> | null) => async () => ({ items: item ? [item] : [], next_before: null });
const deps = (api: ReturnType<typeof fakeManagedApi>) => ({ api, csrfToken: 'csrf-1', wait: vi.fn(async () => undefined) });

describe('publishDraft', () => {
  it('sends the reviewed draft version and generation, once, and returns the revision', async () => {
    const api = fakeManagedApi();
    const result = await publishDraft(deps(api), target);
    expect(result).toMatchObject({ kind: 'published', recovered: false });
    expect(api.publish).toHaveBeenCalledTimes(1);
    expect(api.publish).toHaveBeenCalledWith('csrf-1', SET_ID, { draftVersion: 3, generation: 5 });
  });

  it.each([
    ['version_conflict', 412, 'review_again'],
    ['generation_conflict', 412, 'review_again'],
    ['not_validated', 409, 'review_again'],
    ['no_changes', 409, 'review_again'],
    ['draft_empty', 409, 'review_again'],
    ['precondition_required', 428, 'reload'],
    ['if_match_invalid', 400, 'reload'],
    ['forbidden', 403, 'none'],
    ['step_up_required', 403, 'none'],
    ['document_too_large', 413, 'none'],
    ['request_invalid', 422, 'none'],
  ] as const)('%s is a refusal: nothing was published, and the next step is %s', async (code, status, next) => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(status, code, 't', { code, request_id: 'r-1' })) });
    const result = await publishDraft(deps(api), target);
    expect(result).toMatchObject({ kind: 'refused', next, problem: { code, requestId: 'r-1' } });
    expect(api.publish).toHaveBeenCalledTimes(1);
    expect(api.listRevisions).not.toHaveBeenCalled();
  });

  it.each(['set_busy', 'validator_busy', 'idp_unavailable'])('503 %s is "not published", and can be tried again by the person', async (code) => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(503, code, 't', { code }, 2)) });
    expect(await publishDraft(deps(api), target)).toMatchObject({ kind: 'not_published', problem: { code, retryAfter: 2 } });
    expect(api.publish).toHaveBeenCalledTimes(1);
  });

  describe('when the answer never came', () => {
    const lost = [new NoAnswer(), new TimedOut(), new BackendUnavailable(), new ApiError(502, 'control_plane_bad_response', 't', {}), new ApiError(500, 'internal_error', 't', {})];

    it.each(lost)('reads the newest revision after a lost answer (case %#) and reports it when it is the reviewed one by this user', async (error) => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(error), listRevisions: newest(mine()) });
      const d = deps(api);
      const result = await publishDraft(d, target);
      expect(result).toMatchObject({ kind: 'published', recovered: true });
      expect(api.publish).toHaveBeenCalledTimes(1);
    });

    it('waits before the second read, and reports a revision that appears in it', async () => {
      const reads = [newest(revision(5))(), newest(mine())()];
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => reads.shift()! });
      const d = deps(api);
      expect(await publishDraft(d, target)).toMatchObject({ kind: 'published', recovered: true });
      expect(d.wait).toHaveBeenCalledWith(RECHECK_DELAY_MS);
    });

    it('says no new generation was created only when two reads agree that none was', async () => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(revision(5)) });
      const d = deps(api);
      expect(await publishDraft(d, target)).toMatchObject({ kind: 'not_created', problem: { code: 'no_answer' } });
      expect(api.listRevisions).toHaveBeenCalledTimes(2);
      expect(d.wait).toHaveBeenCalledWith(3000);
    });

    it.each([
      ['another user published it', mine({ published_by: 'someone-else' })],
      ['another content', mine({ content_sha256: 'ff'.repeat(32) })],
      ['it is a rollback', mine({ kind: 'rollback', rollback_of: 2 })],
      ['it is two generations on', revision(7, { content_sha256: SHA, published_by: 'user-1' })],
    ])('does not claim the revision when %s', async (_name, item) => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(item) });
      expect(await publishDraft(deps(api), target)).toMatchObject({ kind: 'cannot_tell', problem: { code: 'no_answer' } });
    });

    it('cannot tell when the revisions cannot be read, or the two reads disagree about the newest generation', async () => {
      const unreadable = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => Promise.reject(new NoAnswer()) });
      expect(await publishDraft(deps(unreadable), target)).toMatchObject({ kind: 'cannot_tell', problem: { code: 'no_answer' } });
      const reads = [newest(revision(4))(), newest(revision(5))()];
      const odd = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => reads.shift()! });
      expect(await publishDraft(deps(odd), target)).toMatchObject({ kind: 'cannot_tell', problem: { code: 'no_answer' } });
    });

    it('treats a set that has no revision at all (generation 0 expected) as a set where nothing was created', async () => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(null) });
      expect(await publishDraft(deps(api), { ...target, generation: 0 })).toMatchObject({ kind: 'not_created', problem: { code: 'no_answer' } });
    });

    it('carries the problem of the lost answer, with its code and request id, into the outcomes that settle nothing', async () => {
      const lost = new ApiError(500, 'internal_error', 't', { code: 'internal_error', request_id: 'req-9' });
      const none = fakeManagedApi({ publish: async () => Promise.reject(lost), listRevisions: newest(revision(5)) });
      expect(await publishDraft(deps(none), target)).toMatchObject({ kind: 'not_created', problem: { code: 'internal_error', requestId: 'req-9', retryAfter: null } });
      const unreadable = fakeManagedApi({ publish: async () => Promise.reject(lost), listRevisions: async () => Promise.reject(new NoAnswer()) });
      expect(await publishDraft(deps(unreadable), target)).toMatchObject({ kind: 'cannot_tell', problem: { code: 'internal_error', requestId: 'req-9' } });
    });

    it('never calls publish a second time, whatever the reads say', async () => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: newest(revision(5)) });
      await publishDraft(deps(api), target);
      expect(api.publish).toHaveBeenCalledTimes(1);
    });
  });
});

describe('publishDraft with a mode', () => {
  it('sends the mode only when the target has one, and an immediate publish that lost its answer is found by the same read', async () => {
    const api = fakeManagedApi({ publish: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [revision(6, { content_sha256: SHA, published_by: 'user-1' })], next_before: null }) });
    const outcome = await publishDraft({ api, csrfToken: 'c', wait: async () => undefined }, { setId: 's', draftVersion: 3, generation: 5, contentSha256: SHA, subject: 'user-1', mode: 'immediate' });
    expect(api.publish).toHaveBeenCalledWith('c', 's', { draftVersion: 3, generation: 5, mode: 'immediate' });
    expect(outcome).toMatchObject({ kind: 'published', recovered: true });
  });
});
