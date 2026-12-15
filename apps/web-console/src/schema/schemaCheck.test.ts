import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../draft/example';
import { checkSchema, issuesUnder, unchangedIssues } from './schemaCheck';

describe('checkSchema', () => {
  it('accepts the bundled example', () => {
    expect(checkSchema(loadExampleConfig())).toEqual([]);
  });

  it('reports a missing required field with a JSON pointer to the field', () => {
    const config = loadExampleConfig() as unknown as { spec: { routes: Record<string, unknown>[] } };
    delete config.spec.routes[0]!.listener_id;
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.required',
      pointer: '/spec/routes/0/listener_id',
      message: 'This field is required.',
    });
  });

  it('reports an unknown field', () => {
    const config = loadExampleConfig() as unknown as { spec: { backends: Record<string, unknown>[] } };
    config.spec.backends[0]!.colour = 'purple';
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.unknown_field',
      pointer: '/spec/backends/0/colour',
      message: 'Unknown field "colour".',
    });
  });

  it('reports an invalid ID pattern and a path that does not start with a slash', () => {
    const config = loadExampleConfig();
    config.spec.routes[0]!.id = 'Echo Route';
    config.spec.routes[0]!.matches[0]!.path.value = 'api';
    const pointers = checkSchema(config).map((issue) => `${issue.code} ${issue.pointer}`);
    expect(pointers).toContain('schema.pattern /spec/routes/0/id');
    expect(pointers).toContain('schema.pattern /spec/routes/0/matches/0/path/value');
  });

  it('reports an empty routes list as minItems', () => {
    const config = loadExampleConfig();
    config.spec.routes = [];
    expect(checkSchema(config)).toContainEqual({
      code: 'schema.min_items',
      pointer: '/spec/routes',
      message: 'Add at least 1 item.',
    });
  });

  it('only reports errors from the policy branch that matches its kind', () => {
    const config = loadExampleConfig();
    const policy = config.spec.policies[0]!;
    if (policy.kind !== 'local_rate_limit') throw new Error('example changed');
    policy.burst = 0;
    const issues = checkSchema(config);
    expect(issues).toEqual([
      { code: 'schema.minimum', pointer: '/spec/policies/0/burst', message: 'Value must be >= 1.' },
    ]);
  });

  it('accepts a backend health block and reports its pattern errors', () => {
    const config = loadExampleConfig();
    config.spec.backends[0]!.health = {
      active: { path: '/healthz', host: 'api.internal:8080', expected_status: { min: 200, max: 299 } },
      passive: {},
      max_ejected_percent: 50,
    };
    expect(checkSchema(config)).toEqual([]);
    config.spec.backends[0]!.health = { active: { path: '/a#b' } };
    const pointers = checkSchema(config).map((issue) => `${issue.code} ${issue.pointer}`);
    expect(pointers).toContain('schema.pattern /spec/backends/0/health/active/path');
  });
});

describe('checkSchema: E1a contract', () => {
  it('accepts listener client_ip and the ip_access and cors policy kinds', () => {
    const config = loadExampleConfig();
    config.spec.listeners[0]!.client_ip = {
      trusted_proxies: ['10.0.0.0/8', '2001:db8:10::/48'],
      header: 'forwarded',
      max_hops: 2,
    };
    config.spec.policies.push(
      { id: 'office-only', kind: 'ip_access', allow: ['203.0.113.0/24'], deny: ['203.0.113.66'] },
      { id: 'deny-only', kind: 'ip_access', deny: ['::1'] },
      {
        id: 'web-app',
        kind: 'cors',
        allow_origins: ['https://app.example.com'],
        allow_methods: ['GET', 'POST'],
        allow_headers: ['authorization', 'content-type'],
        expose_headers: ['x-request-id'],
        allow_credentials: true,
        max_age_seconds: 600,
      },
    );
    expect(checkSchema(config)).toEqual([]);
  });

  it('rejects an address that is not CIDR-shaped and an empty ip_access policy', () => {
    const config = loadExampleConfig();
    config.spec.listeners[0]!.client_ip = { trusted_proxies: ['10.0.0.0/8 '] };
    config.spec.policies.push({ id: 'nobody', kind: 'ip_access' });
    const found = checkSchema(config).map((issue) => `${issue.code} ${issue.pointer}`);
    expect(found).toContain('schema.pattern /spec/listeners/0/client_ip/trusted_proxies/0');
    expect(found).toContain('schema.anyOf /spec/policies/1');
  });
});

describe('issuesUnder', () => {
  it('selects issues for one resource without matching sibling prefixes', () => {
    const issues = [
      { code: 'a', pointer: '/spec/routes/1/id', message: '' },
      { code: 'b', pointer: '/spec/routes/10/id', message: '' },
      { code: 'c', pointer: '/spec/routes/1', message: '' },
    ];
    expect(issuesUnder(issues, '/spec/routes/1').map((i) => i.code)).toEqual(['a', 'c']);
  });
});

describe('unchangedIssues', () => {
  it('keeps only issues whose value is the same in the checked and the edited document', () => {
    const checked = { spec: { routes: [{ id: 'a', matches: [{ path: { value: '/x?y' } }] }] } };
    const edited = { spec: { routes: [{ id: 'a', matches: [{ path: { value: '/ok' } }] }] } };
    const path = { code: 'INVALID_MATCH', pointer: '/spec/routes/0/matches/0/path/value', message: 'bad', source: 'rust' as const };
    const id = { code: 'X', pointer: '/spec/routes/0/id', message: 'bad id', source: 'rust' as const };
    const missing = { code: 'Y', pointer: '/spec/routes/1', message: 'gone', source: 'rust' as const };
    expect(unchangedIssues([path, id, missing], checked, edited)).toEqual([id, missing]);
    expect(unchangedIssues([path], checked, checked)).toEqual([path]);
  });
});
