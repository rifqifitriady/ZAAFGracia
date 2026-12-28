import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import { fakeManagedApi } from '../test/fakeManagedApi';
import { guardManaged } from './guard';

const hooks = () => ({ onSessionEnded: vi.fn(), onForbidden: vi.fn() });

describe('guardManaged', () => {
  it('ends the session only on a 401 and always rethrows', async () => {
    const h = hooks();
    const api = guardManaged(fakeManagedApi({ getMe: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})) }), h);
    await expect(api.getMe()).rejects.toMatchObject({ status: 401 });
    expect(h.onSessionEnded).toHaveBeenCalledTimes(1);
    expect(h.onForbidden).not.toHaveBeenCalled();
  });

  it('refetches the roles on a 403 and keeps the session', async () => {
    const h = hooks();
    const api = guardManaged(fakeManagedApi({ getPolicy: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', {})) }), h);
    await expect(api.getPolicy('s')).rejects.toMatchObject({ status: 403 });
    expect(h.onForbidden).toHaveBeenCalledTimes(1);
    expect(h.onSessionEnded).not.toHaveBeenCalled();
  });

  it('says whether the call that got the 403 was a background read', async () => {
    const h = hooks();
    const api = guardManaged(fakeManagedApi({ getPolicy: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', {})), listAudit: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', {})) }), h);
    await expect(api.getPolicy('s', { poll: true })).rejects.toBeDefined();
    expect(h.onForbidden).toHaveBeenLastCalledWith({ poll: true });
    await expect(api.getPolicy('s')).rejects.toBeDefined();
    expect(h.onForbidden).toHaveBeenLastCalledWith({ poll: false });
    // The paging or query object is not the options: only `poll: true` in the last argument counts.
    await expect(api.listAudit({ limit: 5 })).rejects.toBeDefined();
    expect(h.onForbidden).toHaveBeenLastCalledWith({ poll: false });
    await expect(api.listAudit({ limit: 5 }, { poll: true })).rejects.toBeDefined();
    expect(h.onForbidden).toHaveBeenLastCalledWith({ poll: true });
  });

  it('does nothing for other failures, and passes arguments and results through', async () => {
    const h = hooks();
    const base = fakeManagedApi({ listNodes: async () => Promise.reject(new NoAnswer()) });
    const api = guardManaged(base, h);
    await expect(api.listNodes('s', { after: 'n1' })).rejects.toBeInstanceOf(NoAnswer);
    expect(base.listNodes).toHaveBeenCalledWith('s', { after: 'n1' });
    expect(h).toEqual({ onSessionEnded: expect.any(Function), onForbidden: expect.any(Function) });
    expect(h.onSessionEnded).not.toHaveBeenCalled();
    expect(h.onForbidden).not.toHaveBeenCalled();
    expect((await api.listAudit({ limit: 5 })).items.length).toBe(2);
  });

  it('leaves getSession and logout unguarded: the first is the check, the second ends it on purpose', async () => {
    const h = hooks();
    const api = guardManaged(
      fakeManagedApi({
        getSession: async () => Promise.reject(new ApiError(401, 'unauthenticated', 'x', {})),
        logout: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})),
      }),
      h,
    );
    await expect(api.getSession()).rejects.toBeDefined();
    await expect(api.logout('t')).rejects.toBeDefined();
    expect(h.onSessionEnded).not.toHaveBeenCalled();
  });

  it('passes the read options on, so a background read keeps its poll mark', async () => {
    const h = hooks();
    const base = fakeManagedApi();
    const api = guardManaged(base, h);
    await api.getMe({ poll: true });
    await api.listSets({ poll: true });
    await api.getSet('s', { poll: true });
    await api.listRevisions('s', { limit: 5 }, { poll: true });
    await api.getRevision('s', 3, { poll: true });
    await api.listRollouts('s', undefined, { poll: true });
    await api.getRollout('s', 'r', { poll: true });
    await api.getPolicy('s', { poll: true });
    await api.listNodes('s', undefined, { poll: true });
    await api.listAudit({ limit: 5 }, { poll: true });
    expect(base.getMe).toHaveBeenCalledWith({ poll: true });
    expect(base.listSets).toHaveBeenCalledWith({ poll: true });
    expect(base.getSet).toHaveBeenCalledWith('s', { poll: true });
    expect(base.listRevisions).toHaveBeenCalledWith('s', { limit: 5 }, { poll: true });
    expect(base.getRevision).toHaveBeenCalledWith('s', 3, { poll: true });
    expect(base.listRollouts).toHaveBeenCalledWith('s', undefined, { poll: true });
    expect(base.getRollout).toHaveBeenCalledWith('s', 'r', { poll: true });
    expect(base.getPolicy).toHaveBeenCalledWith('s', { poll: true });
    expect(base.listNodes).toHaveBeenCalledWith('s', undefined, { poll: true });
    expect(base.listAudit).toHaveBeenCalledWith({ limit: 5 }, { poll: true });
  });

  it('adds nothing to a call that had no options: a user call never gets a poll mark', async () => {
    const base = fakeManagedApi();
    const api = guardManaged(base, hooks());
    await api.getMe();
    await api.listNodes('s');
    expect(base.getMe.mock.calls[0]).toEqual([]);
    expect(base.listNodes.mock.calls[0]).toEqual(['s']);
  });

  it('does not end the session for a 503 idp_unavailable, and rethrows it for the page to retry', async () => {
    const h = hooks();
    const api = guardManaged(fakeManagedApi({ getMe: async () => Promise.reject(new ApiError(503, 'idp_unavailable', 'x', {}, 5)) }), h);
    await expect(api.getMe()).rejects.toMatchObject({ status: 503, retryAfter: 5 });
    expect(h.onSessionEnded).not.toHaveBeenCalled();
    expect(h.onForbidden).not.toHaveBeenCalled();
  });

  it('guards the write calls the same way: a 401 ends the session, a 403 refetches the roles, arguments pass through', async () => {
    const h = hooks();
    const base = fakeManagedApi({
      putDraft: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})),
      publish: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', {})),
    });
    const api = guardManaged(base, h);
    await expect(api.putDraft('csrf', 's', { a: 1 }, 2)).rejects.toMatchObject({ status: 401 });
    expect(h.onSessionEnded).toHaveBeenCalledTimes(1);
    expect(base.putDraft).toHaveBeenCalledWith('csrf', 's', { a: 1 }, 2);
    await expect(api.publish('csrf', 's', { draftVersion: 1, generation: 2 })).rejects.toMatchObject({ status: 403 });
    expect(h.onForbidden).toHaveBeenLastCalledWith({ poll: false });
    expect((await api.getDraft('s', { poll: true })).version).toBe(3);
    expect((await api.validateDraft('csrf', 's')).valid).toBe(true);
    expect((await api.createSet('csrf', 'x')).name).toBe('x');
  });
});
