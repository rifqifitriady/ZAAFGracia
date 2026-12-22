import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

/** The validator is a chunk of its own; a download that fails must be retried by the next call, not cached. */
describe('loadSchemaValidator', () => {
  beforeEach(() => {
    vi.resetModules();
  });
  afterEach(() => {
    vi.doUnmock('./generated/nativeValidator');
  });

  it('retries after a failed download, and checkSchema refuses to run until a load has succeeded', async () => {
    let attempts = 0;
    vi.doMock('./generated/nativeValidator', () => {
      attempts += 1;
      if (attempts === 1) throw new TypeError('Failed to fetch dynamically imported module');
      return { default: Object.assign(() => true, { errors: null }) };
    });
    const { checkSchema, loadSchemaValidator } = await import('./schemaCheck');

    await expect(loadSchemaValidator()).rejects.toThrow();
    expect(() => checkSchema({})).toThrow(/not loaded/);

    await expect(loadSchemaValidator()).resolves.toBeUndefined();
    expect(attempts).toBe(2);
    expect(checkSchema({})).toEqual([]);
  });

  it('downloads once for any number of callers', async () => {
    let attempts = 0;
    vi.doMock('./generated/nativeValidator', () => {
      attempts += 1;
      return { default: Object.assign(() => true, { errors: null }) };
    });
    const { loadSchemaValidator } = await import('./schemaCheck');
    await Promise.all([loadSchemaValidator(), loadSchemaValidator()]);
    await loadSchemaValidator();
    expect(attempts).toBe(1);
  });
});
