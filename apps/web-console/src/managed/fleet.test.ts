import { describe, expect, it } from 'vitest';
import { deriveFleetState, TEMPORARY_CODES, type FleetInput, type FleetStateKey } from './fleet';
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

  it.each([
    ['connected is missing', { connected: undefined }],
    ['connected is null', { connected: null }],
    ['connected is negative', { connected: -1 }],
    ['connected is NaN', { connected: Number.NaN }],
    ['nacked is text', { nacked: 'none' }],
    ['registered is text', { registered: 'many' }],
  ])('is Unknown, never Active, when the summary says it in a way that is not a count (%s)', (_name, over) => {
    const state = deriveFleetState(base({ nodes: nodes([node('a'), node('b')], over as never) }));
    expect(state.key).toBe('unknown');
    expect(state.success).toBe(false);
  });

  it('is Unknown when the summary is not an object', () => {
    const answer = { ...nodes([node('a')]), summary: null } as never;
    expect(deriveFleetState(base({ nodes: answer })).key).toBe('unknown');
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

  it('words the canary rows with the gate time and the nodes it waits for', () => {
    const soak = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: '2026-12-16T11:50:00Z', promoteAfter: '2026-12-16T12:20:00Z', nodes: nodes([node('a', { cohort: true })]) }));
    expect(soak.detail).toBe('Canary gate open since 2026-12-16T11:50:00Z; promotes after 2026-12-16T12:20:00Z if it holds.');
    const closed = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([node('a', { cohort: true })], { cohort: 2 }) }));
    expect(closed.detail).toBe('Waiting for 2 canary nodes to be connected and on generation 5.');
  });

  it.each([{ x: 1 }, 'two', -1, null, Number.NaN])('does not word the closed gate with a cohort count that is not a count (%j)', (bad) => {
    const closed = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([node('a', { cohort: true, connected: false })], { cohort: bad as never }) }));
    expect(closed.key).toBe('unknown');
    expect(closed.detail).not.toMatch(/object|NaN|null|undefined|two/);
    // An open gate does not use the count, so it is still read.
    const open = deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, gateSince: '2026-12-16T11:50:00Z', nodes: nodes([node('a', { cohort: true })], { cohort: bad as never }) }));
    expect(open.key).toBe('canarySoak');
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
  describe('the newest rollout and the set must agree', () => {
    const snapshot = (state: 'promoted' | 'canary' | 'halted' | 'superseded', target = 5) =>
      ({ id: 'r', state, mode: 'canary', target_generation: target, baseline_generation: 4 }) as const;
    const withRollout = (rollout: ReturnType<typeof snapshot>, items = [node('a'), node('b')]) => ({ ...nodes(items), rollout });

    it('is not Active without a rollout: a set with no known rollout is Unknown', () => {
      expect(deriveFleetState(base({ rollout: null })).key).toBe('unknown');
    });

    it('uses the rollout the nodes response carries when the caller has none', () => {
      expect(deriveFleetState(base({ rollout: null, nodes: withRollout(snapshot('promoted')) })).key).toBe('active');
      expect(deriveFleetState(base({ rollout: null, nodes: withRollout(snapshot('halted')) })).key).toBe('halted');
    });

    it('shows the least reassuring state when the two reads disagree, never Active', () => {
      expect(deriveFleetState(base({ nodes: withRollout(snapshot('canary')) })).key).not.toBe('active');
      expect(deriveFleetState(base({ nodes: withRollout(snapshot('halted')) })).key).toBe('halted');
      expect(deriveFleetState(base({ rollout: { ...promoted, state: 'canary' }, nodes: withRollout(snapshot('promoted')) })).key).toBe('canaryGateClosed');
    });

    it('is Unknown when the rollout, the nodes and the set name different generations', () => {
      expect(deriveFleetState(base({ nodes: withRollout(snapshot('promoted', 6)) })).key).toBe('unknown');
      expect(deriveFleetState(base({ generation: 6 })).key).toBe('unknown');
      const skewed = { ...nodes([node('a'), node('b')]), desired: { set_id: 's', epoch: 1, generation: 6, content_sha256: SHA } };
      expect(deriveFleetState(base({ nodes: skewed })).key).toBe('unknown');
    });

    it('is Unknown when the newest rollout is superseded (a newer one exists)', () => {
      expect(deriveFleetState(base({ rollout: { ...promoted, state: 'superseded' } })).key).toBe('unknown');
    });
  });

  describe('Active needs the target revision exactly', () => {
    it('does not count a node whose epoch differs, even at the same generation', () => {
      const otherEpoch = node('b', { active: { epoch: 2, generation: 5, content_sha256: SHA } });
      expect(deriveFleetState(base({ nodes: nodes([node('a'), otherEpoch]) })).detail).toBe('1 of 2 nodes run generation 5.');
    });

    it('is not Active when the desired content is unknown', () => {
      const unknown = { ...nodes([node('a'), node('b')]), desired: { set_id: 's', epoch: 1, generation: 5, content_sha256: null } };
      expect(deriveFleetState(base({ nodes: unknown })).key).toBe('pending');
    });

    it('does not count histogram entries of another epoch on a partial page', () => {
      const page = nodes([node('a')], {
        registered: 4,
        connected: 4,
        generations: [
          { epoch: 2, generation: 5, nodes: 3 },
          { epoch: 1, generation: 5, nodes: 1 },
        ],
      });
      expect(deriveFleetState(base({ nodes: page })).detail).toBe('1 of 4 nodes run generation 5.');
    });

    it('notices a node that is not connected even when the summary says all are', () => {
      const page = nodes([node('a'), node('b', { connected: false })], { connected: 2 });
      expect(deriveFleetState(base({ nodes: page })).key).toBe('stale');
    });

    it('stays Active when a node has a stale_after that has not passed yet', () => {
      expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', { stale_after: '2026-12-16T13:00:00Z' })]) })).key).toBe('active');
    });

    it('does not say Active from a partial page, even when the summary shows every node on the target', () => {
      const partialPage = { ...nodes([node('a')], { registered: 2, connected: 2, generations: [{ epoch: 1, generation: 5, nodes: 2 }] }) };
      const state = deriveFleetState(base({ nodes: partialPage }));
      expect(state.key).toBe('unknown');
      expect(state.success).toBe(false);
      const more = { ...nodes([node('a'), node('b')]), next_after: 'b' };
      expect(deriveFleetState(base({ nodes: more })).success).toBe(false);
    });

    it('uses the summary to count a refusal the page does not show, net of the NACKs the page does show', () => {
      const oldNack = node('a', { last_result: { status: 'nack', epoch: 1, generation: 4, at: null, errors: [] } });
      const page = nodes([oldNack], { registered: 3, connected: 3, nacked: 2 });
      expect(deriveFleetState(base({ nodes: page })).detail).toBe('Refused by 1 node.');
      const covered = nodes([oldNack], { registered: 3, connected: 3, nacked: 1 });
      expect(deriveFleetState(base({ nodes: covered })).key).not.toBe('refused');
    });
  });

  describe('a NACK is never Active', () => {
    const onTarget = (last_result: FleetNode['last_result']) => node('b', { last_result });
    const result = (errors: { code: string }[], generation: number | null = 5): FleetNode['last_result'] => ({
      status: 'nack',
      epoch: 1,
      generation,
      at: null,
      errors: errors.map((e) => ({ ...e, pointer: '', message: '' })),
    });

    it('shows a temporary NACK on a node that is on the target as Pending, retrying', () => {
      const state = deriveFleetState(base({ nodes: nodes([node('a'), onTarget(result([{ code: 'RELOAD_BUSY' }]))]) }));
      expect(state).toMatchObject({ key: 'pending', retrying: true, success: false, tone: 'primary' });
    });

    it('treats a NACK that names no revision as a NACK for the desired one', () => {
      expect(deriveFleetState(base({ nodes: nodes([node('a'), onTarget(result([{ code: 'RELOAD_BUSY' }], null))]) })).key).toBe('pending');
      expect(deriveFleetState(base({ nodes: nodes([node('a'), onTarget(result([{ code: 'SCHEMA_INVALID' }], null))]) })).key).toBe('refused');
    });

    it('treats a NACK with no error as permanent', () => {
      const state = deriveFleetState(base({ nodes: nodes([node('a'), onTarget(result([]))]) }));
      expect(state).toMatchObject({ key: 'refused', retrying: false, success: false });
      expect(state.detail).toBe('Refused by 1 node.');
    });

    it('knows the four temporary codes and no others', () => {
      expect([...TEMPORARY_CODES]).toEqual(['RELOAD_BUSY', 'PREPARE_TIMEOUT', 'NOT_READY', 'CREDENTIALS_PENDING']);
      for (const code of TEMPORARY_CODES) {
        expect(deriveFleetState(base({ nodes: nodes([node('a', nack(code)), node('b', nack(code))]) }))).toMatchObject({ key: 'pending', retrying: true });
      }
      expect(deriveFleetState(base({ nodes: nodes([node('a', nack('RELOAD_BUSY_2'))]) })).key).toBe('refused');
    });
  });

  describe('first match wins (spec section 10)', () => {
    const permanentNack = node('n', nack('SCHEMA_INVALID'));
    const incompatibleNode = node('i', { compatibility: 'incompatible', missing_capabilities: ['c'] });
    const PRECEDENCE: [string, FleetStateKey, FleetInput][] = [
      ['unknown over unpublished', 'unknown', base({ generation: 0, nodes: null })],
      ['unpublished over halted', 'unpublished', base({ generation: 0, rollout: { ...promoted, state: 'halted' }, nodes: nodes([]) })],
      ['halted over refused', 'halted', base({ rollout: { ...promoted, state: 'halted' }, nodes: nodes([permanentNack]) })],
      ['blocked over refused', 'blocked', base({ rollout: { ...promoted, state: 'blocked' }, nodes: nodes([permanentNack]) })],
      ['refused over incompatible', 'refused', base({ nodes: nodes([permanentNack, incompatibleNode]) })],
      ['a temporary NACK (Pending) over incompatible', 'pending', base({ nodes: nodes([node('t', nack('RELOAD_BUSY')), incompatibleNode]) })],
      ['incompatible over no nodes', 'incompatible', base({ nodes: nodes([incompatibleNode], { registered: 0 }) })],
      ['no nodes over the canary rows', 'noNodes', base({ rollout: { ...promoted, state: 'canary' }, gateSince: null, nodes: nodes([]) })],
      ['the canary rows over partial', 'canaryGateClosed', base({ rollout: { ...promoted, state: 'canary' }, nodes: nodes([node('a'), node('b', { active: null })]) })],
      ['partial over stale', 'partial', base({ nodes: nodes([node('a'), node('b', { active: null }), node('c', { connected: false })]) })],
      ['stale over active', 'stale', base({ nodes: nodes([node('a'), node('b', { connected: false })]) })],
    ];
    it.each(PRECEDENCE)('%s', (_name, key, input) => {
      expect(deriveFleetState(input).key).toBe(key);
    });
  });

  describe('tone, retrying and success of every state', () => {
    const EXPECTED: Record<FleetStateKey, string> = {
      unknown: 'neutral',
      unpublished: 'neutral',
      halted: 'danger',
      blocked: 'warning',
      refused: 'danger',
      incompatible: 'warning',
      noNodes: 'warning',
      canarySoak: 'primary',
      canaryGateClosed: 'warning',
      partial: 'warning',
      pending: 'primary',
      stale: 'warning',
      active: 'success',
    };
    it.each(CASES)('row %s', (_name, key, input) => {
      expect(deriveFleetState(input)).toMatchObject({ key, tone: EXPECTED[key], retrying: false, success: key === 'active' });
    });
  });

  describe('text from nodes is bounded', () => {
    it('cuts long codes and lists at most five distinct ones', () => {
      const many = Array.from({ length: 8 }, (_, i) => node(`n${i}`, nack(`CODE_${i}_${'x'.repeat(100)}`)));
      const detail = deriveFleetState(base({ nodes: nodes(many) })).detail;
      expect(detail).toContain('and 3 more');
      expect(detail).toContain(`CODE_0_${'x'.repeat(57)}…`);
      expect(detail.length).toBeLessThan(500);
    });
  });

  it('says "node" for a single node that is Active', () => {
    expect(deriveFleetState(base({ nodes: nodes([node('a')]) })).detail).toBe('Active on 1 of 1 node (reported by the nodes).');
  });
  it('reaches Active when the caller and the nodes response both say promoted', () => {
    const both = { ...nodes([node('a'), node('b')]), rollout: { id: 'r', state: 'promoted', mode: 'canary', target_generation: 5, baseline_generation: 4 } } as const;
    expect(deriveFleetState(base({ nodes: both })).key).toBe('active');
  });

  it('counts the items it was given when they outnumber the summary', () => {
    const page = nodes([node('a'), node('b'), node('c', { active: null })], { registered: 2, connected: 3 });
    expect(deriveFleetState(base({ nodes: page })).detail).toBe('2 of 3 nodes run generation 5.');
  });

  it('counts a stale_after equal to now as passed: the estimate is reached, and a doubt is never health', () => {
    const equal = node('b', { stale_after: new Date(NOW).toISOString() });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), equal]) })).key).toBe('stale');
    const justAfter = node('b', { stale_after: new Date(NOW + 1).toISOString() });
    expect(deriveFleetState(base({ nodes: nodes([node('a'), justAfter]) })).key).toBe('active');
  });

  it('counts the nodes it saw when the summary registered fewer, never fewer than were seen', () => {
    const items = [node('a'), node('b'), node('c')];
    // The summary was read a moment earlier: it knows two registered and two connected, the page has three nodes.
    const state = deriveFleetState(base({ nodes: nodes(items, { registered: 2, connected: 2 }) }));
    expect(state.key).toBe('stale');
    expect(state.detail).toContain('1 node not connected');
  });

  it('counts the larger of the summary and the disconnected rows as not connected', () => {
    const items = [node('a'), node('b', { connected: false }), node('c')];
    // The summary says every node is connected, the rows show one is not: the rows win.
    const state = deriveFleetState(base({ nodes: nodes(items, { connected: 3 }) }));
    expect(state.key).toBe('stale');
    expect(state.detail).toContain('1 node not connected');
    // And the summary wins when it says more nodes are not connected than the page lists.
    const wider = deriveFleetState(base({ nodes: nodes([node('a'), node('b')], { registered: 4, connected: 1 }) }));
    expect(wider.key).toBe('partial');
  });

  it('treats a stale_after it cannot read as passed', () => {
    expect(deriveFleetState(base({ nodes: nodes([node('a'), node('b', { stale_after: 'not a time' })]) })).key).toBe('stale');
  });

  it('counts no node on the target on a partial page when the desired content is unknown', () => {
    const page = {
      ...nodes([node('a')], { registered: 4, connected: 4, generations: [{ epoch: 1, generation: 5, nodes: 4 }] }),
      desired: { set_id: 's', epoch: 1, generation: 5, content_sha256: null },
    };
    expect(deriveFleetState(base({ nodes: page })).key).toBe('pending');
  });
});