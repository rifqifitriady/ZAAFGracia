import { vi } from 'vitest';
import { ApiError, type ConsoleApi } from '../api/client';
import type { ApplyResult, ConsoleContext, DraftResponse, RuntimeResponse } from '../api/types';
import { loadExampleConfig } from '../draft/example';

export const LOCAL_CONTEXT: ConsoleContext = {
  mode: 'local',
  source: 'file',
  runtime_connected: false,
  capabilities: { validate: true, explain: true, apply: { enabled: false, reason: 'not_configured' } },
  user: 'admin',
};

/** An apply-mode runtime: reachable, ready, in sync, Apply enabled (or the given capability). */
export function runtimeResponse(
  overrides: Partial<RuntimeResponse['runtime'] & object> = {},
  apply: RuntimeResponse['apply'] = { enabled: true, reason: null },
): RuntimeResponse {
  return {
    apply,
    runtime: {
      reachable: true,
      reason: null,
      ready: true,
      reasons: [],
      status: {
        version: '0.1.0',
        generation: 4,
        config_sha256: 'a'.repeat(64),
        activated_at_ms: 1_700_000_000_000,
        ready: true,
        shutting_down: false,
        listeners: [{ id: 'http', address: '0.0.0.0:8080' }],
        retained_generations: [{ generation: 3, pinned: 0, draining: false }],
        last_reload: { at_ms: 1_700_000_000_000, trigger: 'admin', result: 'ok', problems: [] },
        capabilities: ['reload'],
      },
      live_sha256: 'a'.repeat(64),
      applied: { seq: 2, sha256: 'a'.repeat(64), status: 'ok', applied_at_ms: 1_700_000_000_000, history_id: '1700000000000-aaaaaaaaaaaa' },
      flags: { drift: false, file_ahead_of_runtime: false, restart_pending: false, inconsistent: false, in_sync: true },
      restarted: false,
      ...overrides,
    },
  };
}

export function applyResult(overrides: Partial<ApplyResult> = {}): ApplyResult {
  return {
    operation_id: '00000000-0000-4000-8000-000000000001',
    kind: 'apply',
    state: 'active',
    code: null,
    draft_version: 2,
    sha256: 'b'.repeat(64),
    previous_sha256: 'a'.repeat(64),
    generation: { before: 4, after: 5 },
    changed: true,
    warnings: [],
    problems: [],
    file_reverted: false,
    audit_id: 7,
    restore_history_id: null,
    ...overrides,
  };
}

export function draftResponse(version = 1): DraftResponse {
  return { version, draft: loadExampleConfig(), base: loadExampleConfig() };
}

/** What the real server answers on the apply routes when it runs without --admin-socket. */
export const notConfigured = () =>
  new ApiError(409, 'apply_not_configured', 'Start zaaf-console with --admin-socket to enable Apply.', {});

/**
 * A ConsoleApi whose methods are vi.fn() mocks: signed in, password changed, draft = example. Like
 * the real server without --admin-socket: no runtime, and History and Activity answer 409
 * apply_not_configured. Apply-mode tests override getRuntime, getHistory and getActivity.
 */
export function fakeApi(overrides: Partial<ConsoleApi> = {}) {
  let version = 1;
  const api = {
    getSession: vi.fn<ConsoleApi['getSession']>(async () => ({ user: 'admin', must_change_password: false })),
    login: vi.fn<ConsoleApi['login']>(async () => ({ user: 'admin', must_change_password: false })),
    logout: vi.fn<ConsoleApi['logout']>(async () => undefined),
    changePassword: vi.fn<ConsoleApi['changePassword']>(async () => ({ user: 'admin', must_change_password: false })),
    getContext: vi.fn<ConsoleApi['getContext']>(async () => LOCAL_CONTEXT),
    getDraft: vi.fn<ConsoleApi['getDraft']>(async () => draftResponse(version)),
    // Like the server: a save with If-Match N stores version N + 1.
    putDraft: vi.fn<ConsoleApi['putDraft']>(async (_json, ifMatch) => ({ version: (version = ifMatch + 1) })),
    validate: vi.fn<ConsoleApi['validate']>(async () => ({ version, valid: true, errors: [] })),
    explain: vi.fn<ConsoleApi['explain']>(async () => ({
      version,
      valid: true as const,
      matched: true,
      evaluation_scope: 'static-routing-only',
      listener_id: 'http',
      route_id: 'echo-route',
      action: { type: 'forward' as const, backend_refs: [{ backend_id: 'echo', weight: 1 }] },
      policy_ids: ['ip-limit'],
      plugin_ids: [],
    })),
    getDiff: vi.fn<ConsoleApi['getDiff']>(async () => ({ version, changes: [] })),
    // Example-like default: no --admin-socket, so no runtime and Apply off.
    getRuntime: vi.fn<ConsoleApi['getRuntime']>(async () => ({ apply: { enabled: false, reason: 'not_configured' }, runtime: null })),
    apply: vi.fn<ConsoleApi['apply']>(async () => applyResult()),
    getApplyOperation: vi.fn<ConsoleApi['getApplyOperation']>(async () => applyResult()),
    rollback: vi.fn<ConsoleApi['rollback']>(async () => applyResult({ kind: 'rollback' })),
    getHistory: vi.fn<ConsoleApi['getHistory']>(async () => Promise.reject(notConfigured())),
    getActivity: vi.fn<ConsoleApi['getActivity']>(async () => Promise.reject(notConfigured())),
    adoptLive: vi.fn<ConsoleApi['adoptLive']>(async (_seq, operationId) => ({
      operation_id: operationId,
      kind: 'adopt' as const,
      sha256: 'c'.repeat(64),
      audit_id: 8,
      warnings: [],
    })),
  };
  return Object.assign(api, overrides);
}

/** fakeApi in apply mode (--admin-socket): a ready runtime, an empty history and an empty activity log. */
export function applyModeApi(overrides: Partial<ConsoleApi> = {}) {
  return fakeApi({
    getRuntime: vi.fn<ConsoleApi['getRuntime']>(async () => runtimeResponse()),
    getHistory: vi.fn<ConsoleApi['getHistory']>(async () => ({ applied_seq: 2, entries: [] })),
    getActivity: vi.fn<ConsoleApi['getActivity']>(async () => ({ records: [] })),
    ...overrides,
  });
}
