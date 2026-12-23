import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { draftRead, fakeManagedApi } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { loadExampleConfig } from '../draft/example';

const example = loadExampleConfig();
const apiFor = (role: 'viewer' | 'editor' | 'publisher' | 'admin') =>
  fakeManagedApi({ getDraft: async () => draftRead({ document: example }), getRevision: async (_s, g) => ({ set_id: 's', generation: g, content_sha256: 'ab'.repeat(32), draft_version: 1, published_by: 'p', published_at: '2026-12-16T10:00:00Z', kind: 'publish', rollback_of: null, max_stale_seconds: null, document: example }) }, role);

describe('direct links to the editors', () => {
  it.each(['/sets/payments/routes', '/sets/payments/routes/new', '/sets/payments/upstreams', '/sets/payments/policies', '/sets/payments/reverse-proxy/entrypoints'])(
    'show a viewer the permission notice for %s, not "Page not found"',
    async (path) => {
      renderManaged(path, apiFor('viewer'));
      expect(await screen.findByRole('heading', { name: 'You cannot edit this deployment set' })).toBeInTheDocument();
      // The sidebar says the same thing as the description of each disabled entry: the page's own copy is in the main region.
      expect(within(screen.getByRole('main')).getByText('Requires editor role. Your role on this set: viewer.')).toBeInTheDocument();
      expect(screen.queryByText(/page not found/i)).toBeNull();
      expect(screen.getByRole('link', { name: 'Back to the overview' })).toHaveAttribute('href', '/sets/payments');
    },
  );

  it('opens the route list for an editor', async () => {
    renderManaged('/sets/payments/routes', apiFor('editor'));
    expect(await screen.findByRole('heading', { name: 'API Routes', level: 1 })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'You cannot edit this deployment set' })).toBeNull();
  });

  it.each(['publisher', 'admin'] as const)('opens the route list for a %s too, with no notice', async (role) => {
    renderManaged('/sets/payments/routes', apiFor(role));
    expect(await screen.findByRole('heading', { name: 'API Routes', level: 1 })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'You cannot edit this deployment set' })).toBeNull();
  });

  it('opens the new route form for an editor', async () => {
    renderManaged('/sets/payments/routes/new', apiFor('editor'));
    expect(await screen.findByRole('heading', { name: 'New route' })).toBeInTheDocument();
  });
});
