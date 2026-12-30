import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { checkSchema } from '../schema/schemaCheck';
import { loadDemoConfig } from './demo';
import { loadExampleConfig } from './example';

const demo = loadDemoConfig();
const { spec } = demo;

const ids = (items: Array<{ id: string }>) => items.map((item) => item.id);
const countBy = <T,>(items: T[], key: (item: T) => string) => {
  const counts = new Map<string, number>();
  for (const item of items) counts.set(key(item), (counts.get(key(item)) ?? 0) + 1);
  return counts;
};
const inRange = (n: number, max = 35) => n >= 20 && n <= max;

/** The kinds the contract lists, read from the schema so a new kind makes this test fail until the demo shows it. */
const defs = schema.$defs as unknown as Record<string, { oneOf: Array<{ properties: Record<string, { const?: string }> }> }>;
/** The pattern the schema gives the property `name`, found wherever the property is declared. */
function patternOf(node: unknown, name: string): string | undefined {
  if (node === null || typeof node !== 'object') return undefined;
  const record = node as Record<string, unknown>;
  const own = (record['properties'] as Record<string, { pattern?: string }> | undefined)?.[name]?.pattern;
  if (own !== undefined) return own;
  for (const child of Object.values(record)) {
    const found = patternOf(child, name);
    if (found !== undefined) return found;
  }
  return undefined;
}
const kindsOf = (def: string, field: string) => defs[def]!.oneOf.map((branch) => branch.properties[field]!.const!);

describe('the demonstration configuration of example mode', () => {
  it('passes the console schema check with no issue', () => {
    expect(checkSchema(demo)).toEqual([]);
  });

  it('has 20 to 35 listeners, routes and upstreams, 20 to 37 policies, and a few plugins', () => {
    expect(inRange(spec.listeners.length)).toBe(true);
    expect(inRange(spec.routes.length)).toBe(true);
    expect(inRange(spec.backends.length)).toBe(true);
    // Room for the two token introspection policies on top of the 35 the other kinds need.
    expect(inRange(spec.policies.length, 37)).toBe(true);
    expect(spec.plugins.length).toBeGreaterThanOrEqual(6);
  });

  it('uses unique IDs inside each list and unique, non-overlapping listener addresses', () => {
    for (const list of [spec.listeners, spec.routes, spec.backends, spec.policies, spec.plugins, spec.plugin_servers ?? []]) {
      expect(new Set(ids(list)).size).toBe(list.length);
    }
    const hostPort = spec.listeners.map((l) => l.address);
    expect(new Set(hostPort).size).toBe(hostPort.length);
    // 0.0.0.0:P and a specific host on the same port overlap, which the gateway refuses.
    const ports = hostPort.map((a) => a.slice(a.lastIndexOf(':') + 1));
    expect(new Set(ports).size).toBe(ports.length);
  });

  it('resolves every reference: listeners, upstreams, policies, plugins and plugin servers', () => {
    const listeners = new Set(ids(spec.listeners));
    const backends = new Set(ids(spec.backends));
    const policies = new Set(ids(spec.policies));
    const plugins = new Set(ids(spec.plugins));
    const servers = new Set(ids(spec.plugin_servers ?? []));
    for (const route of spec.routes) {
      expect(listeners.has(route.listener_id), `${route.id} listener`).toBe(true);
      for (const ref of route.action.backend_refs) expect(backends.has(ref.backend_id), `${route.id} → ${ref.backend_id}`).toBe(true);
      for (const id of route.policy_ids) expect(policies.has(id), `${route.id} policy ${id}`).toBe(true);
      for (const id of route.plugin_ids) expect(plugins.has(id), `${route.id} plugin ${id}`).toBe(true);
      expect(new Set(route.policy_ids).size).toBe(route.policy_ids.length);
      expect(new Set(route.plugin_ids).size).toBe(route.plugin_ids.length);
    }
    for (const plugin of spec.plugins) if (plugin.kind === 'python') expect(servers.has(plugin.server), plugin.id).toBe(true);
  });

  it('shows every policy kind and every plugin kind the contract has', () => {
    const policyKinds = kindsOf('policy', 'kind');
    expect(policyKinds).toEqual(['local_rate_limit', 'jwt', 'ip_access', 'cors', 'authorization', 'response_cache', 'api_key', 'client_cert', 'introspection']);
    const used = countBy(spec.policies, (p) => p.kind);
    for (const kind of policyKinds) expect(used.get(kind) ?? 0, kind).toBeGreaterThanOrEqual(2);

    const pluginKinds = kindsOf('plugin', 'kind');
    expect(pluginKinds).toEqual(['lua', 'python']);
    const plugins = countBy(spec.plugins, (p) => p.kind ?? 'lua');
    for (const kind of pluginKinds) expect(plugins.get(kind) ?? 0, kind).toBeGreaterThanOrEqual(2);
    expect(spec.plugin_servers!.length).toBeGreaterThanOrEqual(2);
  });

  it('uses both rate-limit keys, both upstream protocols, both listener protocols and both forwarded-header styles', () => {
    expect(new Set(spec.policies.flatMap((p) => (p.kind === 'local_rate_limit' ? [p.key] : [])))).toEqual(new Set(['client_ip', 'jwt_subject']));
    expect(new Set(spec.backends.map((b) => b.protocol))).toEqual(new Set(['HTTP1', 'HTTP2']));
    expect(new Set(spec.listeners.map((l) => l.protocol))).toEqual(new Set(['HTTP', 'HTTPS']));
    expect(new Set(spec.listeners.flatMap((l) => (l.client_ip?.header ? [l.client_ip.header] : [])))).toEqual(new Set(['x_forwarded_for', 'forwarded']));
    expect(spec.listeners.some((l) => l.http2)).toBe(true);
    expect(spec.listeners.some((l) => !l.http2)).toBe(true);
  });

  it('exercises the upstream features: several endpoints with weights, TLS to the upstream, active and passive health', () => {
    expect(spec.backends.filter((b) => b.endpoints.length >= 3).length).toBeGreaterThanOrEqual(4);
    expect(spec.backends.some((b) => b.endpoints.some((e) => e.weight > 1))).toBe(true);
    expect(spec.backends.filter((b) => b.tls.enabled).length).toBeGreaterThanOrEqual(4);
    expect(spec.backends.some((b) => b.tls.enabled && b.tls.ca_file)).toBe(true);
    expect(spec.backends.some((b) => b.health?.active)).toBe(true);
    expect(spec.backends.some((b) => b.health?.passive)).toBe(true);
    expect(spec.backends.some((b) => !b.health)).toBe(true);
  });

  it('exercises the route features: every filter type, both path types, header and query matches, weighted splits, route limits', () => {
    const filters = new Set(spec.routes.flatMap((r) => (r.filters ?? []).map((f) => f.type)));
    expect(filters).toEqual(new Set(['url_rewrite', 'request_header_modifier', 'response_header_modifier', 'request_query_modifier']));
    const matches = spec.routes.flatMap((r) => r.matches);
    expect(new Set(matches.map((m) => m.path.type))).toEqual(new Set(['Exact', 'PathPrefix']));
    expect(matches.some((m) => (m.headers ?? []).length > 0)).toBe(true);
    expect(matches.some((m) => (m.query_params ?? []).length > 0)).toBe(true);
    expect(spec.routes.some((r) => r.action.backend_refs.length > 1 && new Set(r.action.backend_refs.map((x) => x.weight)).size > 1)).toBe(true);
    expect(spec.routes.some((r) => r.total_timeout_ms !== undefined)).toBe(true);
    expect(spec.routes.some((r) => r.max_body_bytes !== undefined)).toBe(true);
    expect(spec.routes.some((r) => r.hostnames.length > 1)).toBe(true);
    expect(new Set(matches.flatMap((m) => m.methods)).size).toBeGreaterThanOrEqual(5);
  });

  it('keeps one realistic scenario per route: no two routes share a listener, host and match', () => {
    const seen = new Set<string>();
    for (const route of spec.routes) {
      for (const host of route.hostnames) {
        for (const m of route.matches) {
          const key = JSON.stringify([route.listener_id, host, m.path, m.headers ?? [], m.query_params ?? [], [...m.methods].sort()]);
          expect(seen.has(key), `${route.id} repeats ${key}`).toBe(false);
          seen.add(key);
        }
      }
    }
  });

  it('leaves a few things unused on purpose, so the empty states have something to show', () => {
    const usedBackends = new Set(spec.routes.flatMap((r) => r.action.backend_refs.map((x) => x.backend_id)));
    const usedPolicies = new Set(spec.routes.flatMap((r) => r.policy_ids));
    const usedListeners = new Set(spec.routes.map((r) => r.listener_id));
    expect(spec.backends.filter((b) => !usedBackends.has(b.id)).map((b) => b.id)).toEqual(['spare-svc']);
    expect(spec.policies.filter((p) => !usedPolicies.has(p.id)).map((p) => p.id)).toEqual(['blocklist-ip']);
    expect(spec.listeners.filter((l) => !usedListeners.has(l.id)).map((l) => l.id)).toEqual(['canary-http', 'dev-http']);
  });

  it('is neutral and fictional: documentation domains, private addresses, file paths for certificates, no secrets', () => {
    const text = JSON.stringify(demo);
    for (const host of spec.routes.flatMap((r) => r.hostnames)) expect(host).toMatch(/(^|\.)example\.(org|com)$/);
    for (const url of text.match(/https?:\/\/[^"/]+/g) ?? []) expect(url).toMatch(/^https?:\/\/(localhost(:\d+)?|[a-z0-9.-]*example\.org)$/);
    const addresses = [...spec.listeners.map((l) => l.address), ...spec.backends.flatMap((b) => b.endpoints.map((e) => e.address))];
    for (const address of addresses) expect(address, address).toMatch(/^(0\.0\.0\.0|127\.|10\.)/);
    for (const listener of spec.listeners) {
      if (listener.tls) {
        expect(listener.tls.certificate_file).toMatch(/^\/etc\/zaaf\/tls\/[a-z-]+\.crt$/);
        expect(listener.tls.private_key_file).toMatch(/^\/etc\/zaaf\/tls\/[a-z-]+\.key$/);
      }
    }
    // The introspection policies name a secret reference (`client_secret_ref`, `token_ref`), never a value; only the
    // names of those fields and of the `client_secret_basic` method contain the word.
    // Every reference value matches the schema's own pattern for a reference name, so it is a name, never a secret.
    const refs = JSON.stringify(spec.policies).match(/"(?:client_secret_ref|token_ref)":"[^"]*"/g) ?? [];
    expect(refs.length).toBeGreaterThanOrEqual(2);
    for (const field of ['client_secret_ref', 'token_ref']) {
      const pattern = patternOf(schema, field);
      expect(pattern, `${field} has a pattern in the schema`).toBeDefined();
      for (const ref of refs.filter((r) => r.startsWith(`"${field}"`))) expect(JSON.parse(`{${ref}}`)[field]).toMatch(new RegExp(pattern!));
    }
    const withoutFieldNames = text.replace(/client_secret_(basic|ref)/g, '');
    expect(withoutFieldNames).not.toMatch(/BEGIN [A-Z ]*(KEY|CERTIFICATE)|password|passwd|secret|api[_-]?key=|bearer /i);
  });

  it('is a separate document from the small example, which stays as it was', () => {
    const small = loadExampleConfig();
    expect(small.spec.routes.map((r) => r.id)).toEqual(['echo-route']);
    expect(small.spec.listeners).toHaveLength(1);
    expect(loadDemoConfig()).toEqual(demo);
    expect(loadDemoConfig()).not.toBe(loadDemoConfig());
    expect(spec.routes.map((r) => r.id)).not.toContain('echo-route');
  });

  it('is listed in the README of the examples', () => {
    const readme = readFileSync(resolve(__dirname, '../../../../examples/standalone/README.md'), 'utf8');
    expect(readme).toContain('gateway-demo.json');
  });
});
