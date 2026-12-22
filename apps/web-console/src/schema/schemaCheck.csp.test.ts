import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { loadExampleConfig } from '../draft/example';

/**
 * The managed console server's Content-Security-Policy has no 'unsafe-eval': `new Function(...)`, `Function(...)` and
 * `eval(...)` throw. Importing the schema check and running it, on a good draft and on a bad one, must not call any
 * of them (spec 17.2, D18).
 */
describe('the schema check under a policy that forbids code generation', () => {
  const original = { Function: globalThis.Function, eval: globalThis.eval };
  const refuse = () => {
    throw new EvalError('Code generation from strings disallowed for this context');
  };

  beforeEach(() => {
    vi.resetModules();
    globalThis.Function = new Proxy(original.Function, { construct: refuse, apply: refuse });
    globalThis.eval = refuse as typeof eval;
  });
  afterEach(() => {
    globalThis.Function = original.Function;
    globalThis.eval = original.eval;
  });

  it('loads the module and the validator chunk', async () => {
    const { loadSchemaValidator } = await import('./schemaCheck');
    await expect(loadSchemaValidator()).resolves.toBeUndefined();
  });

  it('refuses to check before the validator is loaded', async () => {
    const { checkSchema } = await import('./schemaCheck');
    expect(() => checkSchema({})).toThrow(/not loaded/);
  });

  it('accepts the bundled example and reports a missing field and an unknown one', async () => {
    const { checkSchema, loadSchemaValidator } = await import('./schemaCheck');
    await loadSchemaValidator();
    expect(checkSchema(loadExampleConfig())).toEqual([]);
    const broken = loadExampleConfig() as unknown as { spec: { routes: Record<string, unknown>[]; backends: Record<string, unknown>[] } };
    delete broken.spec.routes[0]!.listener_id;
    broken.spec.backends[0]!.colour = 'purple';
    const found = checkSchema(broken);
    expect(found).toContainEqual({ code: 'schema.required', pointer: '/spec/routes/0/listener_id', message: 'This field is required.' });
    expect(found).toContainEqual({ code: 'schema.unknown_field', pointer: '/spec/backends/0/colour', message: 'Unknown field "colour".' });
  });

  it('still refuses code generation (the test is not vacuous)', () => {
    expect(() => new Function('return 1')).toThrow(EvalError);
    expect(() => eval('1')).toThrow(EvalError);
  });
});
