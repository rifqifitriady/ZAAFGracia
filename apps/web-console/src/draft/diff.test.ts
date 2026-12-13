import { describe, expect, it } from 'vitest';
import { diffDraft } from './diff';
import { loadExampleConfig } from './example';

describe('diffDraft', () => {
  it('reports nothing for an unchanged draft', () => {
    expect(diffDraft(loadExampleConfig(), loadExampleConfig())).toEqual([]);
  });

  it('reports added, changed and removed resources by ID, in draft then base order', () => {
    const base = loadExampleConfig();
    const draft = loadExampleConfig();
    draft.spec.routes[0]!.hostnames = ['changed.localhost'];
    draft.spec.backends.push({ ...structuredClone(draft.spec.backends[0]!), id: 'second' });
    draft.spec.policies = [];
    expect(diffDraft(base, draft)).toEqual([
      { group: 'route', id: 'echo-route', change: 'changed' },
      { group: 'upstream', id: 'second', change: 'added' },
      { group: 'policy', id: 'ip-limit', change: 'removed' },
    ]);
  });

  it('shows a rename as removed plus added', () => {
    const base = loadExampleConfig();
    const draft = loadExampleConfig();
    draft.spec.backends[0]!.id = 'renamed';
    expect(diffDraft(base, draft)).toEqual([
      { group: 'upstream', id: 'renamed', change: 'added' },
      { group: 'upstream', id: 'echo', change: 'removed' },
    ]);
  });

  it('reports gateway settings and metadata per top-level key', () => {
    const base = loadExampleConfig();
    const draft = loadExampleConfig();
    draft.spec.timeouts.total_ms = 1;
    draft.metadata.name = 'other';
    expect(diffDraft(base, draft)).toEqual([
      { group: 'setting', id: 'timeouts', change: 'changed' },
      { group: 'setting', id: 'metadata', change: 'changed' },
    ]);
  });
});
