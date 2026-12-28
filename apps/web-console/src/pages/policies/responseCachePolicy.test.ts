import { describe, expect, it } from 'vitest';
import type { GatewayConfig, Policy } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { draftReducer, initialDraftState } from '../../draft/reducer';
import { checkSchema } from '../../schema/schemaCheck';
import { fromForm, toForm } from './policyForm';
import { policyKindLabel } from './policyKind';

const cache: Policy = {
  id: 'catalog-cache',
  kind: 'response_cache',
  ttl: { default_seconds: 60, max_seconds: 300, negative_max_seconds: 30 },
  max_body_bytes: 2097152,
  max_head_bytes: 8192,
  max_bytes: 33554432,
  vary: ['accept-language'],
  ignore_request_headers: ['x-trace-flags'],
  bypass_request_headers: ['x-debug'],
  bypass_query_params: ['session'],
  revision: 7,
  partition: 'none',
};

function withCache(): GatewayConfig {
  const config = loadExampleConfig();
  config.spec.response_cache_store = { max_total_bytes: 134217728, max_entries: 20000 };
  config.spec.policies = [...config.spec.policies, cache];
  return config;
}

describe('the response cache policy in the console', () => {
  it('is a known kind with a label', () => {
    expect(policyKindLabel('response_cache')).toBe('Response cache');
  });

  it('passes the schema check with the store and every field set', () => {
    expect(checkSchema(withCache())).toEqual([]);
  });

  it('keeps every field when only the id is edited', () => {
    const form = toForm(cache);
    expect(form).toEqual({ id: 'catalog-cache' });
    expect(fromForm({ ...form, id: 'renamed' }, cache)).toEqual({ ...cache, id: 'renamed' });
    expect(fromForm(form, cache)).toEqual(cache);
  });

  it('keeps the store, the revision, max_bytes and the header lists through load, edit and save', () => {
    const state = initialDraftState(withCache());
    const original = state.draft.spec.policies.find((p) => p.id === 'catalog-cache')!;
    const edited = fromForm({ ...toForm(original), id: 'catalog-cache' }, original);
    const next = draftReducer(state, { type: 'upsertPolicy', previousId: 'catalog-cache', policy: edited });
    const saved = JSON.parse(JSON.stringify(next.draft)) as GatewayConfig;
    expect(saved.spec.response_cache_store).toEqual({ max_total_bytes: 134217728, max_entries: 20000 });
    expect(saved.spec.policies.find((p) => p.id === 'catalog-cache')).toEqual(cache);
  });

  it('keeps a key the console does not know through load, edit and save, and the schema check names it', () => {
    const odd = { ...cache, future_field: { keep: true }, ttl: { ...cache.ttl, future_ttl: 1 } } as Policy;
    const config = withCache();
    config.spec.policies = [...config.spec.policies.filter((p) => p.id !== 'catalog-cache'), odd];
    const state = initialDraftState(config);
    const original = state.draft.spec.policies.find((p) => p.id === 'catalog-cache')!;
    const next = draftReducer(state, {
      type: 'upsertPolicy',
      previousId: 'catalog-cache',
      policy: fromForm({ ...toForm(original), id: 'renamed' }, original),
    });
    const saved = JSON.parse(JSON.stringify(next.draft)) as GatewayConfig;
    expect(saved.spec.policies.find((p) => p.id === 'renamed')).toEqual({ ...odd, id: 'renamed' });
    const pointers = checkSchema(saved).map((issue) => issue.pointer);
    const index = saved.spec.policies.findIndex((p) => p.id === 'renamed');
    expect(pointers).toContain(`/spec/policies/${index}/ttl/future_ttl`);
    expect(pointers.some((p) => p.startsWith(`/spec/policies/${index}`) && p.endsWith('future_field'))).toBe(true);
  });

  it('propagates a rename to the routes that bind the policy', () => {
    const config = withCache();
    config.spec.routes[0]!.policy_ids = ['catalog-cache'];
    const state = initialDraftState(config);
    const next = draftReducer(state, { type: 'upsertPolicy', previousId: 'catalog-cache', policy: { ...cache, id: 'renamed' } });
    expect(next.draft.spec.routes[0]!.policy_ids).toEqual(['renamed']);
  });

  it('refuses an unknown field of the store and of the policy', () => {
    const config = withCache();
    (config.spec.response_cache_store as Record<string, unknown>).nope = 1;
    (config.spec.policies[config.spec.policies.length - 1] as Record<string, unknown>).extra = 1;
    const pointers = checkSchema(config).map((issue) => issue.pointer);
    expect(pointers.some((p) => p.startsWith('/spec/response_cache_store'))).toBe(true);
    expect(pointers.some((p) => p.startsWith(`/spec/policies/${config.spec.policies.length - 1}`))).toBe(true);
  });
});
