import Ajv2020 from 'ajv/dist/2020';
import { describe, expect, it } from 'vitest';
import schema from '../../../../contracts/config/native-v1alpha1.schema.json';
import { loadExampleConfig } from '../draft/example';
import validate from './generated/nativeValidator';

/** The same options as `scripts/gen-validator.mjs`; a test may use the Function constructor, the application may not. */
const runtime = new Ajv2020({ allErrors: true, strict: true, strictRequired: false }).compile(schema);

type Doc = { spec: { routes: Record<string, unknown>[]; backends: Record<string, unknown>[]; listeners: Record<string, unknown>[]; policies: Record<string, unknown>[] } };
const variants: [string, (doc: Doc) => unknown][] = [
  ['the example', (doc) => doc],
  ['a missing route field', (doc) => (delete doc.spec.routes[0]!.listener_id, doc)],
  ['an unknown backend field', (doc) => ((doc.spec.backends[0]!.colour = 'purple'), doc)],
  ['a wrong type', (doc) => ((doc.spec.routes[0]!.id as unknown) = 5, doc)],
  ['no listeners', (doc) => ((doc.spec.listeners as unknown[]) = [], doc)],
  ['a bad policy kind', (doc) => ((doc.spec.policies as unknown[]) = [{ id: 'p', kind: 'nope' }], doc)],
  ['a policy without its parts', (doc) => ((doc.spec.policies as unknown[]) = [{ id: 'p', kind: 'jwt' }], doc)],
  ['a duplicate in a unique list', (doc) => ((doc.spec.routes[0]!.matches as unknown) = [{ path: { type: 'Exact', value: '/a' }, methods: ['GET', 'GET'] }], doc)],
  ['a string over its maximum length', (doc) => ((doc.spec.routes[0]!.matches as unknown) = [{ path: { type: 'Exact', value: `/${'x'.repeat(2100)}` } }], doc)],
  ['a non-object document', () => 5],
  ['null', () => null],
  ['an empty object', () => ({})],
];

describe('the generated validator and the runtime-compiled one', () => {
  it.each(variants)('agree on %s: verdict, every error and every schemaPath', (_name, make) => {
    const document = make(loadExampleConfig() as unknown as Doc);
    const a = validate(document);
    const b = runtime(document);
    expect(a).toBe(b);
    expect(validate.errors ?? []).toEqual(runtime.errors ?? []);
  });
});
