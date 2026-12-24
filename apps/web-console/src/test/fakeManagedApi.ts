import { vi } from 'vitest';
import type { ManagedApi } from '../managed/ManagedApi';
import type { AuditItem, DraftRead, FleetNode, ManagedRole, ManagedSession, Me, NodesResponse, PublishedRevision, RevisionSummary, RollbackResult, RolloutDetail, RolloutPolicy, RolloutSummary, SetSummary, ValidationRead } from '../managed/types';

export const SET_ID = '11111111-1111-4111-8111-111111111111';
export const OTHER_SET_ID = '22222222-2222-4222-8222-222222222222';
export const SHA = 'ab'.repeat(32);

export const session = (over: Partial<ManagedSession> = {}): ManagedSession => ({
  subject: 'user-1',
  display: 'Vera Viewer',
  csrf_token: 'csrf-1',
  expires_at: '2026-12-16T20:00:00Z',
  idle_expires_at: '2026-12-16T12:30:00Z',
  step_up_until: '2026-12-16T12:10:00Z',
  ...over,
});

export const setSummary = (over: Partial<SetSummary> = {}): SetSummary => ({
  id: SET_ID,
  name: 'payments',
  created_at: '2026-12-01T09:00:00Z',
  generation: 5,
  draft_version: 3,
  ...over,
});

export const meWith = (role: ManagedRole | null, over: Partial<Me> = {}): Me => ({
  issuer: 'https://idp.example',
  subject: 'user-1',
  global_role: null,
  set_roles: [
    { set_id: SET_ID, name: 'payments', role },
    { set_id: OTHER_SET_ID, name: 'search', role: 'viewer' },
  ],
  ...over,
});

export const node = (id: string, over: Partial<FleetNode> = {}): FleetNode => ({
  node_id: id,
  description: null,
  canary: false,
  cohort: false,
  connected: true,
  connected_at: '2026-12-16T10:00:00Z',
  last_seen_at: '2026-12-16T11:59:30Z',
  runtime_version: '1.0.0',
  capabilities: ['managed_staleness'],
  compatibility: 'compatible',
  missing_capabilities: [],
  certificate: { serial: '01', not_after: '2027-12-16T00:00:00Z' },
  active: { epoch: 1, generation: 5, content_sha256: SHA },
  desired: { epoch: 1, generation: 5, content_sha256: SHA },
  converged: true,
  stale_after: null,
  last_result: { status: 'ack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [] },
  ...over,
});

export const nodesResponse = (items: FleetNode[] = [node('a'), node('b')], over: Partial<NodesResponse> = {}): NodesResponse => ({
  desired: { set_id: SET_ID, epoch: 1, generation: 5, content_sha256: SHA },
  // The newest rollout, as the control plane gives it: a publish always creates one, so a set at generation 5 has one for 5.
  rollout: { id: 'r1', state: 'promoted', mode: 'canary', target_generation: 5, baseline_generation: 4 },
  summary: {
    registered: items.length,
    connected: items.filter((n) => n.connected).length,
    converged: items.filter((n) => n.converged).length,
    nacked: items.filter((n) => n.last_result?.status === 'nack').length,
    cohort: items.filter((n) => n.cohort).length,
    generations: [{ epoch: 1, generation: 5, nodes: items.filter((n) => n.active?.generation === 5).length }],
  },
  items,
  next_after: null,
  ...over,
});

export const revision = (generation: number, over: Partial<RevisionSummary> = {}): RevisionSummary => ({
  set_id: SET_ID,
  generation,
  content_sha256: `${generation}`.padStart(2, '0').repeat(32),
  draft_version: generation,
  published_by: 'pat-publisher',
  published_at: `2026-12-1${generation}T10:00:00Z`,
  kind: 'publish',
  rollback_of: null,
  max_stale_seconds: null,
  ...over,
});

export const rolloutSummary = (over: Partial<RolloutSummary> = {}): RolloutSummary => ({
  id: '33333333-3333-4333-8333-333333333333',
  state: 'promoted',
  mode: 'canary',
  target_generation: 5,
  baseline_generation: 4,
  cohort_size: 1,
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_at: '2026-12-16T09:30:00Z',
  ended_at: null,
  ...over,
});

export const rolloutDetail = (over: Partial<RolloutDetail> = {}): RolloutDetail => ({
  id: '33333333-3333-4333-8333-333333333333',
  set_id: SET_ID,
  state: 'promoted',
  mode: 'canary',
  version: 4,
  target: { generation: 5, content_sha256: SHA, kind: 'publish', rollback_of: null },
  baseline: { generation: 4, content_sha256: 'cd'.repeat(32) },
  soak_seconds: 600,
  gate_since: '2026-12-16T09:10:00Z',
  promote_after: '2026-12-16T09:20:00Z',
  created_by: 'pat-publisher',
  created_at: '2026-12-16T09:00:00Z',
  promoted_by: 'system:distributor',
  promoted_at: '2026-12-16T09:30:00Z',
  halted_by: null,
  ended_at: null,
  halt_reason: [],
  cohort: [],
  counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 },
  ...over,
});

export const policy = (over: Partial<RolloutPolicy> = {}): RolloutPolicy => ({
  set_id: SET_ID,
  canary_soak_seconds: 600,
  max_stale_seconds: null,
  version: 2,
  updated_by: 'ada-admin',
  updated_at: '2026-12-10T08:00:00Z',
  ...over,
});

export const draftRead = (over: Partial<DraftRead> = {}): DraftRead => ({
  set_id: SET_ID,
  version: 3,
  document: { version: 1 },
  content_sha256: SHA,
  updated_by: 'ed-editor',
  updated_at: '2026-12-16T11:00:00Z',
  validation: { valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-16T11:05:00Z' },
  ...over,
});

export const validationRead = (over: Partial<ValidationRead> = {}): ValidationRead => ({
  draft_version: 3,
  content_sha256: SHA,
  valid: true,
  validation_scope: 'static',
  errors: [],
  checked_at: '2026-12-16T11:05:00Z',
  ...over,
});

export const publishedRevision = (over: Partial<PublishedRevision> = {}): PublishedRevision => ({
  ...revision(6, { content_sha256: SHA, draft_version: 3, published_by: 'user-1' }),
  rollout: { id: '55555555-5555-4555-8555-555555555555', mode: 'canary', state: 'canary', cohort_size: 1, soak_seconds: 600 },
  ...over,
});

export const auditItem = (id: number, over: Partial<AuditItem> = {}): AuditItem => ({
  id,
  ts: '2026-12-16T09:00:00Z',
  actor: 'pat-publisher',
  role: 'publisher',
  action: 'revision.publish',
  set_id: SET_ID,
  result: 'ok',
  request_id: '44444444-4444-4444-8444-444444444444',
  details: { generation: 5 },
  ...over,
});

/** A ManagedApi of `vi.fn`s with the data above; a test overrides what it cares about. */
export function fakeManagedApi(over: Partial<ManagedApi> = {}, role: ManagedRole | null = 'viewer'): { [K in keyof ManagedApi]: ReturnType<typeof vi.fn> & ManagedApi[K] } {
  const api: ManagedApi = {
    getSession: async () => session(),
    logout: async () => null,
    getMe: async () => meWith(role),
    listSets: async () => ({ items: [setSummary(), setSummary({ id: OTHER_SET_ID, name: 'search', generation: 0, draft_version: 0 })] }),
    getSet: async () => setSummary(),
    listRevisions: async () => ({ items: [revision(5), revision(4)], next_before: null }),
    getRevision: async (_id, generation) => ({ ...revision(generation), document: { version: 1 } }),
    listRollouts: async () => ({ items: [rolloutSummary()], next_before: null }),
    getRollout: async () => ({ rollout: rolloutDetail(), etag: '"4"', serverNow: Date.parse('2026-12-16T12:00:00Z') }),
    getPolicy: async () => policy(),
    listNodes: async () => nodesResponse(),
    listAudit: async () => ({ items: [auditItem(2), auditItem(1, { action: 'draft.update' })], next_before: null }),
    getDraft: async () => draftRead(),
    putDraft: async (_csrf, _setId, _document, version) => ({ version: version + 1, content_sha256: SHA, updated_by: 'user-1', updated_at: '2026-12-16T11:10:00Z' }),
    validateDraft: async () => validationRead(),
    publish: async () => publishedRevision(),
    rollback: async (_csrf, _setId, { generation }) =>
      ({ ...revision(6, { kind: 'rollback', rollback_of: generation, published_by: 'user-1' }), rollout: { id: '66666666-6666-4666-8666-666666666666', mode: 'immediate', state: 'promoted' }, draft_differs: false }) satisfies RollbackResult,
    haltRollout: async () => ({ rollout: rolloutDetail({ state: 'halted', version: 5, halted_by: 'user-1', halt_reason: [{ node_id: null, code: 'MANUAL_HALT', pointer: '' }] }), etag: '"5"', serverNow: null }),
    promoteRollout: async () => ({ rollout: rolloutDetail({ state: 'promoted', version: 5, promoted_by: 'user-1' }), etag: '"5"', serverNow: null }),
    putPolicy: async (_csrf, _setId, { canarySoakSeconds, maxStaleSeconds, version }) =>
      policy({ canary_soak_seconds: canarySoakSeconds, max_stale_seconds: maxStaleSeconds, version: version + 1, updated_by: 'user-1' }),
    createSet: async (_csrf, name) => setSummary({ id: OTHER_SET_ID, name, generation: 0, draft_version: 0 }),
    ...over,
  };
  return Object.fromEntries(Object.entries(api).map(([k, fn]) => [k, vi.fn(fn as (...a: never[]) => unknown)])) as never;
}
