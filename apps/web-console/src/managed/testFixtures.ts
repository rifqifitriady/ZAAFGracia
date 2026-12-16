/**
 * Answers shaped exactly like the real control plane's (see `types.ts`), for the tests of the managed
 * pages. The `satisfies` clauses make `tsc` check each one against the TypeScript types, so a type that
 * drifts from the wire shape breaks the build, not a page at run time. Test code only: nothing in the
 * application imports this file.
 */
import type {
  AuditItem,
  FleetNode,
  Me,
  NodesResponse,
  Page,
  Revision,
  RevisionSummary,
  RolloutDetail,
  RolloutPolicy,
  RolloutSummary,
  SetSummary,
} from './types';

export const SET_ID = '3f0c2d0e-8c58-4b8e-9d56-0d1d6a5f7a10';
export const ROLLOUT_ID = '7b1f1d62-2f0a-4d0b-8a52-6a0f2f0b8c11';
export const SHA = 'a'.repeat(64);

export const me = {
  issuer: 'https://idp.example',
  subject: 'alice',
  global_role: null,
  set_roles: [{ set_id: SET_ID, name: 'payments', role: 'publisher' }],
} satisfies Me;

export const setSummary = {
  id: SET_ID,
  name: 'payments',
  created_at: '2026-12-01T00:00:00.000Z',
  generation: 3,
  draft_version: 4,
} satisfies SetSummary;

export const revisionSummary = {
  set_id: SET_ID,
  generation: 3,
  content_sha256: SHA,
  draft_version: 4,
  published_by: 'alice',
  published_at: '2026-12-16T01:02:03.004Z',
  kind: 'publish',
  rollback_of: null,
  max_stale_seconds: null,
} satisfies RevisionSummary;

export const revision = { ...revisionSummary, generation: 12, document: { listeners: [] } } satisfies Revision;

export const revisionPage = { items: [revisionSummary], next_before: null } satisfies Page<RevisionSummary>;

export const rolloutSummary = {
  id: ROLLOUT_ID,
  state: 'promoted',
  mode: 'canary',
  target_generation: 3,
  baseline_generation: 2,
  cohort_size: 1,
  created_by: 'alice',
  created_at: '2026-12-16T01:00:00.000Z',
  promoted_at: '2026-12-16T01:10:00.000Z',
  ended_at: null,
} satisfies RolloutSummary;

export const rolloutPage = { items: [rolloutSummary], next_before: null } satisfies Page<RolloutSummary>;

export const rolloutDetail = {
  id: ROLLOUT_ID,
  set_id: SET_ID,
  state: 'halted',
  mode: 'canary',
  version: 7,
  target: { generation: 3, content_sha256: SHA, kind: 'publish', rollback_of: null },
  baseline: { generation: 2, content_sha256: 'b'.repeat(64) },
  soak_seconds: 600,
  gate_since: null,
  promote_after: null,
  created_by: 'alice',
  created_at: '2026-12-16T01:00:00.000Z',
  promoted_by: null,
  promoted_at: null,
  halted_by: 'alice',
  ended_at: null,
  halt_reason: [
    { node_id: null, code: 'MANUAL_HALT', pointer: '' },
    { node_id: 'node-1', code: 'INVALID_ROUTE', pointer: '/spec/routes/0' },
  ],
  cohort: [
    {
      node_id: 'node-1',
      registered: true,
      connected: true,
      active: { epoch: 1, generation: 2, content_sha256: 'b'.repeat(64) },
      on_target: false,
      last_result: {
        status: 'nack',
        epoch: 1,
        generation: 3,
        at: '2026-12-16T01:05:00.000Z',
        errors: [{ code: 'INVALID_ROUTE', pointer: '/spec/routes/0', message: 'bad route' }],
      },
    },
    { node_id: 'gone', registered: false, connected: false, active: null, on_target: false, last_result: null },
  ],
  counts: { on_target: 0, on_baseline: 1, other: 0, none: 0 },
} satisfies RolloutDetail;

export const policy = {
  set_id: SET_ID,
  canary_soak_seconds: 600,
  max_stale_seconds: null,
  version: 2,
  updated_by: null,
  updated_at: '2026-12-16T01:00:00.000Z',
} satisfies RolloutPolicy;

export const fleetNode = {
  node_id: 'node-1',
  description: 'edge',
  canary: true,
  cohort: true,
  connected: true,
  connected_at: '2026-12-16T01:00:00.000Z',
  last_seen_at: '2026-12-16T01:02:00.000Z',
  runtime_version: '0.3.0',
  capabilities: ['http'],
  compatibility: 'compatible',
  missing_capabilities: [],
  certificate: { serial: '01', not_after: '2027-01-01T00:00:00.000Z' },
  active: { epoch: 1, generation: 3, content_sha256: SHA },
  desired: { epoch: 1, generation: 3, content_sha256: SHA },
  converged: true,
  stale_after: null,
  last_result: null,
} satisfies FleetNode;

export const nodesResponse = {
  desired: { set_id: SET_ID, epoch: 1, generation: 3, content_sha256: SHA },
  rollout: { id: ROLLOUT_ID, state: 'promoted', mode: 'canary', target_generation: 3, baseline_generation: 2 },
  summary: { registered: 1, connected: 1, converged: 1, nacked: 0, cohort: 0, generations: [{ epoch: 1, generation: 3, nodes: 1 }] },
  items: [fleetNode],
  next_after: null,
} satisfies NodesResponse;

export const auditItem = {
  id: 41,
  ts: '2026-12-16T01:02:03.004Z',
  actor: 'alice',
  role: 'publisher',
  action: 'revision.publish',
  set_id: SET_ID,
  result: 'ok',
  request_id: '6f1d4a44-3f43-4b57-a2d6-6b5a49d9b0aa',
  details: { generation: 3, rollout_id: ROLLOUT_ID },
} satisfies AuditItem;

export const auditPage = { items: [auditItem], next_before: null } satisfies Page<AuditItem>;
