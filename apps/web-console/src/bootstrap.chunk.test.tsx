import { describe, expect, it, vi } from 'vitest';

// The words of the managed console live in the managed chunk. If the start-up code (which every console loads)
// imported them, the build would put all of them into the main chunk again; this fails the moment it does.
vi.mock('./i18n/managed', () => {
  throw new Error('the managed words must not be loaded by the start-up code');
});
// The managed publish and draft copy is managed words too (write-problem sentences, held-draft and publish text);
// the local console's banners, which every console loads, must not import it.
vi.mock('./i18n/managedPublish', () => {
  throw new Error('the managed publish words must not be loaded by the start-up code');
});

describe('start-up code', () => {
  it('does not import the managed words', async () => {
    const module = await import('./bootstrap');
    expect(typeof module.mountConsole).toBe('function');
  });
});
