import { describe, expect, it } from 'vitest';
import type { Backend, Policy, Route } from '../contract/native-config';
import { loadExampleConfig } from './example';
import { draftReducer, initialDraftState } from './reducer';
import { idInUse, referencingRoutes } from './references';

const fresh = () => initialDraftState(loadExampleConfig());

const newBackend: Backend = {
  id: 'orders',
  protocol: 'HTTP1',
  load_balancing: 'round_robin',
  endpoints: [{ address: '127.0.0.1:9100', weight: 1 }],
  tls: { enabled: false },
};

describe('initialDraftState', () => {
  it('starts clean at version 0 with a draft equal to but not the same object as base', () => {
    const state = fresh();
    expect(state.version).toBe(0);
    expect(state.dirty).toBe(false);
    expect(state.draft).toEqual(state.base);
    expect(state.draft).not.toBe(state.base);
  });
});

describe('draftReducer', () => {
  it('adds a backend, bumps the version and marks the draft dirty', () => {
    const next = draftReducer(fresh(), { type: 'upsertBackend', previousId: null, backend: newBackend });
    expect(next.draft.spec.backends.map((b) => b.id)).toEqual(['echo', 'orders']);
    expect(next.version).toBe(1);
    expect(next.dirty).toBe(true);
  });

  it('becomes clean again when a change is undone', () => {
    const added = draftReducer(fresh(), { type: 'upsertBackend', previousId: null, backend: newBackend });
    const removed = draftReducer(added, { type: 'deleteBackend', id: 'orders' });
    expect(removed.dirty).toBe(false);
    expect(removed.version).toBe(2);
  });

  it('refuses a duplicate ID and returns the same state object', () => {
    const state = fresh();
    const duplicate = { ...newBackend, id: 'echo' };
    expect(draftReducer(state, { type: 'upsertBackend', previousId: null, backend: duplicate })).toBe(state);
  });

  it('refuses to delete a backend that a route references', () => {
    const state = fresh();
    expect(referencingRoutes(state.draft, 'backend', 'echo')).toEqual(['echo-route']);
    expect(draftReducer(state, { type: 'deleteBackend', id: 'echo' })).toBe(state);
  });

  it('refuses to delete a policy that a route references', () => {
    const state = fresh();
    expect(referencingRoutes(state.draft, 'policy', 'ip-limit')).toEqual(['echo-route']);
    expect(draftReducer(state, { type: 'deletePolicy', id: 'ip-limit' })).toBe(state);
  });

  it('propagates a backend rename to route backend_refs', () => {
    const state = fresh();
    const echo = state.draft.spec.backends[0]!;
    const next = draftReducer(state, {
      type: 'upsertBackend',
      previousId: 'echo',
      backend: { ...echo, id: 'echo-v2' },
    });
    expect(next.draft.spec.backends.map((b) => b.id)).toEqual(['echo-v2']);
    expect(next.draft.spec.routes[0]!.action.backend_refs[0]!.backend_id).toBe('echo-v2');
  });

  it('propagates a policy rename to route policy_ids', () => {
    const state = fresh();
    const policy = state.draft.spec.policies[0]! as Policy;
    const next = draftReducer(state, {
      type: 'upsertPolicy',
      previousId: 'ip-limit',
      policy: { ...policy, id: 'edge-limit' },
    });
    expect(next.draft.spec.routes[0]!.policy_ids).toEqual(['edge-limit']);
  });

  it('updates a route in place and deletes it', () => {
    const state = fresh();
    const route: Route = { ...state.draft.spec.routes[0]!, hostnames: ['shop.localhost'] };
    const updated = draftReducer(state, { type: 'upsertRoute', previousId: 'echo-route', route });
    expect(updated.draft.spec.routes[0]!.hostnames).toEqual(['shop.localhost']);
    const deleted = draftReducer(updated, { type: 'deleteRoute', id: 'echo-route' });
    expect(deleted.draft.spec.routes).toEqual([]);
  });

  it('ignores an update whose previousId does not exist', () => {
    const state = fresh();
    expect(draftReducer(state, { type: 'upsertBackend', previousId: 'ghost', backend: newBackend })).toBe(state);
  });

  it('reset restores the base and clears dirty while still bumping the version', () => {
    const changed = draftReducer(fresh(), { type: 'deleteRoute', id: 'echo-route' });
    const reset = draftReducer(changed, { type: 'reset' });
    expect(reset.draft).toEqual(reset.base);
    expect(reset.dirty).toBe(false);
    expect(reset.version).toBe(2);
  });

  it('never mutates the previous state', () => {
    const state = fresh();
    const snapshot = JSON.stringify(state);
    draftReducer(state, { type: 'deleteRoute', id: 'echo-route' });
    expect(JSON.stringify(state)).toBe(snapshot);
  });
});

describe('setListenerClientIp', () => {
  const clientIp = { trusted_proxies: ['10.0.0.0/8'], max_hops: 2 };

  it('sets a copy of client_ip on one listener and removes it with null', () => {
    const set = draftReducer(fresh(), { type: 'setListenerClientIp', listenerId: 'http', clientIp });
    expect(set.draft.spec.listeners[0]!.client_ip).toEqual(clientIp);
    expect(set.draft.spec.listeners[0]!.client_ip).not.toBe(clientIp);
    expect(set.dirty).toBe(true);
    const removed = draftReducer(set, { type: 'setListenerClientIp', listenerId: 'http', clientIp: null });
    expect('client_ip' in removed.draft.spec.listeners[0]!).toBe(false);
    expect(removed.dirty).toBe(false);
  });

  it('ignores a listener that is not in the draft', () => {
    const state = fresh();
    expect(draftReducer(state, { type: 'setListenerClientIp', listenerId: 'nope', clientIp })).toBe(state);
  });
});

describe('idInUse', () => {
  it('ignores the resource being edited', () => {
    const { draft } = fresh();
    expect(idInUse(draft, 'route', 'echo-route', null)).toBe(true);
    expect(idInUse(draft, 'route', 'echo-route', 'echo-route')).toBe(false);
  });
});

describe('local console additions', () => {
  it('starts dirty when the server draft differs from the base', () => {
    const base = loadExampleConfig();
    const draft = loadExampleConfig();
    draft.spec.routes[0]!.hostnames = ['other.localhost'];
    const state = initialDraftState(base, draft);
    expect(state.dirty).toBe(true);
    expect(state.draft).not.toBe(draft);
  });

  it('replaces the whole draft with a copy and bumps the version', () => {
    const state = fresh();
    const server = loadExampleConfig();
    server.spec.routes = [];
    const next = draftReducer(state, { type: 'replace', draft: server });
    expect(next.draft.spec.routes).toEqual([]);
    expect(next.draft).not.toBe(server);
    expect(next.version).toBe(1);
    expect(next.dirty).toBe(true);
  });
});

describe('rebase', () => {
  it('makes the given config the base without touching the draft or the version', () => {
    const state = fresh();
    const edited = draftReducer(state, { type: 'upsertBackend', previousId: null, backend: newBackend });
    expect(edited.dirty).toBe(true);
    const next = draftReducer(edited, { type: 'rebase', base: edited.draft });
    expect(next.draft).toBe(edited.draft);
    expect(next.version).toBe(edited.version);
    expect(next.dirty).toBe(false);
    expect(next.base).toEqual(edited.draft);
    expect(next.base).not.toBe(edited.draft);
  });

  it('stays dirty when the draft still differs from the new base, and Reset returns to the new base', () => {
    const state = fresh();
    const other = loadExampleConfig();
    other.spec.backends = [];
    const next = draftReducer(state, { type: 'rebase', base: other });
    expect(next.dirty).toBe(true);
    expect(draftReducer(next, { type: 'reset' }).draft.spec.backends).toEqual([]);
  });
});
