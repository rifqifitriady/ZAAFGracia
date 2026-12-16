import type { Backend, ClientIp, GatewayConfig, Policy, Route } from '../contract/native-config';
import { idInUse, referencingRoutes } from './references';

export interface DraftState {
  /** What Reset returns to: the bundled example (U1) or the --config base file (U2 local mode). */
  base: GatewayConfig;
  /** The single versioned draft document. Routes, upstreams and policies are views over it. */
  draft: GatewayConfig;
  /** Increments on every change that alters the draft. */
  version: number;
  /** True when the draft differs from `base`. */
  dirty: boolean;
}

export type DraftAction =
  | { type: 'upsertRoute'; previousId: string | null; route: Route }
  | { type: 'deleteRoute'; id: string }
  | { type: 'upsertBackend'; previousId: string | null; backend: Backend }
  | { type: 'deleteBackend'; id: string }
  | { type: 'upsertPolicy'; previousId: string | null; policy: Policy }
  | { type: 'deletePolicy'; id: string }
  /** Sets a listener's `client_ip`, or removes the key with `null`. Bind settings are never edited. */
  | { type: 'setListenerClientIp'; listenerId: string; clientIp: ClientIp | null }
  | { type: 'reset' }
  /** Replace the whole draft, e.g. with the server copy after a save conflict. */
  | { type: 'replace'; draft: GatewayConfig }
  /** Apply, Rollback or Adopt made `base` live: it becomes what Reset returns to and `dirty` compares with. */
  | { type: 'rebase'; base: GatewayConfig };

export function initialDraftState(base: GatewayConfig, draft: GatewayConfig = base): DraftState {
  return { base, draft: structuredClone(draft), version: 0, dirty: !sameConfig(draft, base) };
}

function sameConfig(a: GatewayConfig, b: GatewayConfig): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

function commit(state: DraftState, draft: GatewayConfig): DraftState {
  return { ...state, draft, version: state.version + 1, dirty: !sameConfig(draft, state.base) };
}

function upsert<T extends { id: string }>(list: T[], previousId: string | null, item: T): T[] {
  if (previousId === null) return [...list, item];
  return list.map((existing) => (existing.id === previousId ? item : existing));
}

/**
 * Pure reducer. Changes that would break referential integrity are ignored (state is returned
 * unchanged); the UI checks `idInUse` / `referencingRoutes` first and explains the refusal.
 */
export function draftReducer(state: DraftState, action: DraftAction): DraftState {
  const { draft } = state;
  switch (action.type) {
    case 'reset':
      return { ...state, draft: structuredClone(state.base), version: state.version + 1, dirty: false };

    case 'replace':
      return commit(state, structuredClone(action.draft));

    case 'rebase': {
      const base = structuredClone(action.base);
      return { ...state, base, dirty: !sameConfig(state.draft, base) };
    }

    case 'upsertRoute': {
      if (idInUse(draft, 'route', action.route.id, action.previousId)) return state;
      if (action.previousId !== null && !draft.spec.routes.some((r) => r.id === action.previousId)) {
        return state;
      }
      const routes = upsert(draft.spec.routes, action.previousId, structuredClone(action.route));
      return commit(state, { ...draft, spec: { ...draft.spec, routes } });
    }

    case 'deleteRoute': {
      if (!draft.spec.routes.some((r) => r.id === action.id)) return state;
      const routes = draft.spec.routes.filter((r) => r.id !== action.id);
      return commit(state, { ...draft, spec: { ...draft.spec, routes } });
    }

    case 'upsertBackend': {
      const { previousId, backend } = action;
      if (idInUse(draft, 'backend', backend.id, previousId)) return state;
      if (previousId !== null && !draft.spec.backends.some((b) => b.id === previousId)) return state;
      const backends = upsert(draft.spec.backends, previousId, structuredClone(backend));
      const renamed = previousId !== null && previousId !== backend.id;
      const routes = renamed
        ? draft.spec.routes.map((route) => ({
            ...route,
            action: {
              ...route.action,
              backend_refs: route.action.backend_refs.map((ref) =>
                ref.backend_id === previousId ? { ...ref, backend_id: backend.id } : ref,
              ),
            },
          }))
        : draft.spec.routes;
      return commit(state, { ...draft, spec: { ...draft.spec, backends, routes } });
    }

    case 'deleteBackend': {
      if (!draft.spec.backends.some((b) => b.id === action.id)) return state;
      if (referencingRoutes(draft, 'backend', action.id).length > 0) return state;
      const backends = draft.spec.backends.filter((b) => b.id !== action.id);
      return commit(state, { ...draft, spec: { ...draft.spec, backends } });
    }

    case 'upsertPolicy': {
      const { previousId, policy } = action;
      if (idInUse(draft, 'policy', policy.id, previousId)) return state;
      if (previousId !== null && !draft.spec.policies.some((p) => p.id === previousId)) return state;
      const policies = upsert(draft.spec.policies, previousId, structuredClone(policy));
      const renamed = previousId !== null && previousId !== policy.id;
      const routes = renamed
        ? draft.spec.routes.map((route) => ({
            ...route,
            policy_ids: route.policy_ids.map((id) => (id === previousId ? policy.id : id)),
          }))
        : draft.spec.routes;
      return commit(state, { ...draft, spec: { ...draft.spec, policies, routes } });
    }

    case 'setListenerClientIp': {
      const { listenerId, clientIp } = action;
      if (!draft.spec.listeners.some((l) => l.id === listenerId)) return state;
      const listeners = draft.spec.listeners.map((listener) => {
        if (listener.id !== listenerId) return listener;
        const next = { ...listener };
        if (clientIp === null) delete next.client_ip;
        else next.client_ip = structuredClone(clientIp);
        return next;
      });
      return commit(state, { ...draft, spec: { ...draft.spec, listeners } });
    }

    case 'deletePolicy': {
      if (!draft.spec.policies.some((p) => p.id === action.id)) return state;
      if (referencingRoutes(draft, 'policy', action.id).length > 0) return state;
      const policies = draft.spec.policies.filter((p) => p.id !== action.id);
      return commit(state, { ...draft, spec: { ...draft.spec, policies } });
    }
  }
}
