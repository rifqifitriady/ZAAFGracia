import { vi } from 'vitest';
import type { ConsoleApi } from '../api/client';
import type { ConsoleContext, DraftResponse } from '../api/types';
import { loadExampleConfig } from '../draft/example';

export const LOCAL_CONTEXT: ConsoleContext = {
  mode: 'local',
  source: 'file',
  runtime_connected: false,
  capabilities: { validate: true, explain: true, apply: false },
  user: 'admin',
};

export function draftResponse(version = 1): DraftResponse {
  return { version, draft: loadExampleConfig(), base: loadExampleConfig() };
}

/** A ConsoleApi whose methods are vi.fn() mocks: signed in, password changed, draft = example. */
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
  };
  return Object.assign(api, overrides);
}
