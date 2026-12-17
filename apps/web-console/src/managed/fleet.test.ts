import { describe, expect, it } from 'vitest';
import { deriveFleetState, type FleetInput, type FleetStateKey } from './fleet';
import type { FleetNode, NodesResponse } from './types';

const SHA = 'a'.repeat(64);
const NOW = Date.parse('2026-12-16T12:00:00Z');

function node(id: string, over: Partial<FleetNode> = {}): FleetNode {
  return {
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
  };
}

function histogram(items: FleetNode[]): NodesResponse['summary']['generations'] {
  const counts = new Map<string, { epoch: number | null; generation: number | null; nodes: number }>();
  for (const n of items) {
    const key = `${n.active?.epoch}/${n.active?.generation}`;
    const entry = counts.get(key) ?? { epoch: n.active?.epoch ?? null, generation: n.active?.generation ?? null, nodes: 0 };
    entry.nodes += 1;
    counts.set(key, entry);
  }
  return [...counts.values()];
}

function nodes(items: FleetNode[], over: Partial<NodesResponse['summary']> = {}): NodesResponse {
  return {
    desired: { set_id: 's', epoch: 1, generation: 5, content_sha256: SHA },
    rollout: null,
    summary: {
      registered: items.length,
      connected: items.filter((n) => n.connected).length,
      converged: items.filter((n) => n.converged).length,
      nacked: items.filter((n) => n.last_result?.status === 'nack').length,
      cohort: items.filter((n) => n.cohort).length,
      generations: histogram(items),
      ...over,
    },
    items,
    next_after: null,
  };
}

const promoted = { state: 'promoted', mode: 'canary', target_generation: 5 } as const;
const base = (over: Partial<FleetInput>): FleetInput => ({ generation: 5, rollout: promoted, nodes: nodes([node('a'), node('b')]), now: NOW, ...over });

const nack = (code: string, generation = 5): Partial<FleetNode> => ({
  active: { epoch: 1, generation: 4, content_sha256: SHA },
  converged: false,
  last_result: { status: 'nack', epoch: 1, generation, at: null, errors: [{ code, pointer: '', message: '' }] },
});

const CASES: [string, FleetStateKey, FleetInput][] = [
  ['1 the last fetch failed and nothing was loaded', 'unknown', base({ nodes: null, failed: true })],
  ['2 generation 0', 'unpublished', base({ generation: 0, rollout: null, nodes: nodes([]) })],
  ['3 newest rollout halted', 'halted', base({ rollout: { ...promoted, state: 'halted' } })],
  ['4 newest rollout blocked', 'blocked', base({ rollout: { ...promoted, state: 'blocked' } })],
  ['5 a node refused its desired revision permanently', 'refused', base({ nodes: nodes([node('a'), node('b', nack('SCHEMA_INVALID'))]) })],
  ['6 a node is incompatible', 'incompatible', base({ nodes: nodes([node('a'), node('b', { compatibility: 'incompatible', missing_capabilities: ['managed_staleness'], active: null, converged: false })]) })],
  ['7 no node is registered', 'noNodes', base({ nodes: nodes([]) })],
  ['8 canary with the gate open', 'canarySoak', base({ rollout: { ...promoted, state: 'canary' }, gateSince: '2026-12-16T11:50:00Z', nodes: nodes([node('a', { canary: true, cohort: true }), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA } })]) })],
  ['9 canary with the gate closed', 'canaryGateClosed', base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([node('a', { canary: true, cohort: true, connected: false })]) })],
  ['10 promoted, some nodes on the target', 'partial', base({ nodes: nodes([node('a'), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })]) })],
  ['11 promoted, no node on the target yet', 'pending', base({ nodes: nodes([node('a', { active: null, converged: false }), node('b', { active: null, converged: false })]) })],
  ['12 everyone on the target but one node is not connected', 'stale', base({ nodes: nodes([node('a'), node('b', { connected: false })]) })],
  ['13 promoted, all connected, on target, no refusal', 'active', base({})],
];

describe('deriveFleetState (spec section 10)', () => {
  it.each(CASES)('row %s', (_name, key, input) => {
    const state = deriveFleetState(input);
    expect(state.key).toBe(key);
    expect(state.label.length).toBeGreaterThan(0);
    expect(state.detail.length).toBeGreaterThan(0);
  });

  it('covers all thirteen states exactly once', () => {
    expect(new Set(CASES.map((c) => c[1])).size).toBe(13);
  });

  it('is success only for Active, and Active says the nodes reported it', () => {
    for (const [, key, input] of CASES) expect(deriveFleetState(input).success).toBe(key === 'active');
    expect(deriveFleetState(base({})).detail).toBe('Active on 2 of 2 nodes (reported by the nodes).');
  });

  it('never shows Active when a node is not connected, one is behind, or one refused', () => {
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', { connected: false })]) })).success).toBe(false);
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', nack('X'))]) })).success).toBe(false);
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', { active: null })]) })).success).toBe(false);
  });

  it('shows a refusal whose codes are all temporary as Pending with retrying, not as Refused', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a', nack('RELOAD_BUSY')), node('b', nack('NOT_READY'))]) }));
    expect(state).toMatchObject({ key: 'pending', retrying: true, tone: 'primary' });
    const mixed = deriveFleetState(base({ nodes: nodes([node('a', nack('RELOAD_BUSY')), node('b', nack('SCHEMA_INVALID'))]) }));
    expect(mixed.key).toBe('refused');
    expect(mixed.detail).toBe('Refused by 1 node: RELOAD_BUSY, SCHEMA_INVALID.');
  });

  it('ignores a refusal of an older revision', () => {
    const old = node('b', { last_result: { status: 'nack', epoch: 1, generation: 4, at: null, errors: [{ code: 'X', pointer: '', message: '' }] } });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), old]) })).key).toBe('active');
  });

  it('falls back to the summary when the page of nodes shows no refusal', () => {
    expect(deriveFleetState(base({ nodes: nodes([node('a')], { nacked: 2, registered: 3 }) })).key).toBe('refused');
  });

  it('uses the generations histogram for the whole set when the page is partial', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a')], { registered: 4, connected: 4, generations: [{ epoch: 1, generation: 5, nodes: 3 }, { epoch: 1, generation: 4, nodes: 1 }] }) }));
    expect(state).toMatchObject({ key: 'partial', detail: '3 of 4 nodes run generation 5.' });
  });

  it('turns a promoted set stale when a node passed its stale_after estimate', () => {
    const lapsed = node('b', { stale_after: '2026-12-16T11:00:00Z' });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), lapsed]) })).key).toBe('stale');
  });

  it('treats a set with no rollout as promoted at the desired generation', () => {
    expect(deriveFleetState(base({ rollout: null })).key).toBe('active');
  });

  it('words the canary rows with the gate time and the nodes it waits for', () => {
    const soak = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: '2026-12-16T11:50:00Z', promoteAfter: '2026-12-16T12:20:00Z', nodes: nodes([node('a', { cohort: true })]) }));
    expect(soak.detail).toBe('Canary gate open since 2026-12-16T11:50:00Z; promotes after 2026-12-16T12:20:00Z if it holds.');
    const closed = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([node('a', { cohort: true })], { cohort: 2 }) }));
    expect(closed.detail).toBe('Waiting for 2 canary nodes to be connected and on generation 5.');
  });

  it('derives the gate from the nodes when the rollout detail is not known', () => {
    const canary = { ...promoted, state: 'canary' } as const;
    expect(deriveFleetState(base({ rollout: canary, nodes: nodes([node('a', { cohort: true })]) })).key).toBe('canarySoak');
    expect(deriveFleetState(base({ rollout: canary, nodes: nodes([node('a', { cohort: true, connected: false })]) })).key).toBe('canaryGateClosed');
  });

  it('cleans node-supplied codes and capability names', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a', { compatibility: 'incompatible', missing_capabilities: ['x‮y'] })]) }));
    expect(state.detail).toBe('1 node cannot run this revision; missing x�y.');
  });

  it('does not call a node active when its epoch or content differs from the target, even at the same generation', () => {
    const otherEpoch = node('b', { active: { epoch: 2, generation: 5, content_sha256: SHA } });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), otherEpoch]) })).key).toBe('partial');
    const otherContent = node('b', { active: { epoch: 1, generation: 5, content_sha256: 'b'.repeat(64) } });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), otherContent]) })).key).toBe('partial');
  });

  it('counts refusals the page of nodes does not show from the summary, and ignores an old one on a complete page', () => {
    const partialPage = nodes([node('a')], { registered: 3, connected: 3, nacked: 1 });
    expect(deriveFleetState(base({ nodes: partialPage })).detail).toBe('Refused by 1 node.');
    const old = node('b', { last_result: { status: 'nack', epoch: 1, generation: 4, at: null, errors: [] } });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), old]) })).key).toBe('active');
  });

  it('cleans node-supplied refusal codes', () => {
    const state = deriveFleetState(base({ nodes: nodes([node('a', nack('A‮B'))]) }));
    expect(state.detail).toBe('Refused by 1 node: A\ufffdB.');
  });
});