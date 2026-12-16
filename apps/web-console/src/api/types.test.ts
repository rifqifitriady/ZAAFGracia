import { describe, expect, expectTypeOf, it } from 'vitest';
import type { ExplainMatch, ExplainPlugin } from './types';

// The answer of `gatewayd explain --output json` for a route that binds a Lua and a Python plugin
// (apps/gatewayd/src/explain.rs `plugins_json`). Typed as ExplainMatch: `pnpm typecheck` fails here
// when `plugins` is missing from the type (an object literal may not carry an unknown property).
const answer: ExplainMatch = {
  version: 3,
  valid: true,
  matched: true,
  evaluation_scope: 'static-routing-only',
  listener_id: 'http',
  route_id: 'echo-route',
  action: { type: 'forward', backend_refs: [{ backend_id: 'echo', weight: 1 }] },
  policy_ids: [],
  plugin_ids: ['audit-log', 'tier-enrich'],
  plugins: [
    { id: 'audit-log', kind: 'lua', bundle: 'audit' },
    {
      id: 'tier-enrich',
      kind: 'python',
      server: 'enrich',
      plugin: 'tier',
      failure_mode: 'open',
      deadline_ms: 20,
      allow_reject: false,
    },
  ],
};

describe('ExplainMatch plugins', () => {
  it('is optional and holds Lua and Python entries', () => {
    expectTypeOf<ExplainMatch['plugins']>().toEqualTypeOf<ExplainPlugin[] | undefined>();
    expect(answer.plugins?.map((plugin) => plugin.kind)).toEqual(['lua', 'python']);
  });

  it('narrows an entry by its kind', () => {
    const entry = answer.plugins?.[1];
    if (entry?.kind !== 'python') throw new Error('expected a Python entry');
    expectTypeOf(entry.failure_mode).toEqualTypeOf<'closed' | 'open'>();
    expect(`${entry.server}/${entry.plugin} ${entry.failure_mode} ${entry.deadline_ms}`).toBe('enrich/tier open 20');
    const lua = answer.plugins?.[0];
    if (lua?.kind !== 'lua') throw new Error('expected a Lua entry');
    expect(lua.bundle).toBe('audit');
  });
});
