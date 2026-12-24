import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { loadExampleConfig } from '../../draft/example';
import { draftRead, fakeManagedApi, revision } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const example = loadExampleConfig();
const withHost = (host: string) => {
  const config = structuredClone(example);
  config.spec.routes[0]!.hostnames = [host];
  return config;
};

const open = (role: 'viewer' | 'editor', draft = withHost('newer.example')) =>
  renderManaged(
    '/sets/payments/configuration/revisions/4',
    fakeManagedApi(
      {
        getDraft: async () => draftRead({ document: draft }),
        getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : withHost('older.example') }),
      },
      role,
    ),
  );

describe('Revision page: compare with the draft', () => {
  it('lets an editor read what the draft changes compared with this revision, masked and grouped like the review', async () => {
    const { user } = open('editor');
    await user.click(await screen.findByRole('button', { name: 'Compare with the draft' }));
    const routes = await screen.findByRole('region', { name: 'Routes' });
    expect(within(routes).getByText('/spec/routes/0/hostnames/0')).toBeInTheDocument();
    expect(within(routes).getByText('"older.example"')).toBeInTheDocument();
    expect(within(routes).getByText('"newer.example"')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Hide the comparison' }));
    expect(screen.queryByRole('region', { name: 'Routes' })).toBeNull();
  });

  it('says there is nothing to show when the draft has this revision as its content', async () => {
    const { user } = open('editor', withHost('older.example'));
    await user.click(await screen.findByRole('button', { name: 'Compare with the draft' }));
    expect(await screen.findByText('There are no changes.')).toBeInTheDocument();
  });

  it('offers a viewer neither the comparison nor the action', async () => {
    open('viewer');
    await screen.findByRole('heading', { name: 'Revision 4' });
    expect(screen.queryByRole('button', { name: 'Compare with the draft' })).toBeNull();
    expect(screen.queryByRole('button', { name: /as the draft/ })).toBeNull();
  });

  it('offers the editor the same replace action on the page of a revision', async () => {
    open('editor');
    expect(await screen.findByRole('button', { name: 'Use generation 4 as the draft' })).toBeInTheDocument();
  });

  it('masks secret values in the comparison exactly as the review does', async () => {
    const withSecret = (value: string) => {
      const config = structuredClone(example) as unknown as { spec: Record<string, unknown> };
      config.spec.clientPassword = value;
      return config;
    };
    const { user } = renderManaged(
      '/sets/payments/configuration/revisions/4',
      fakeManagedApi(
        {
          getDraft: async () => draftRead({ document: withSecret('hunter2-new') }),
          getRevision: async (_set, generation) => ({ ...revision(generation), document: generation === 5 ? example : withSecret('hunter2-old') }),
        },
        'editor',
      ),
    );
    await user.click(await screen.findByRole('button', { name: 'Compare with the draft' }));
    await screen.findByText('/spec/clientPassword');
    expect(screen.queryByText(/hunter2/)).toBeNull();
  });

  it('keeps the page for an editor whose draft cannot be read, and offers neither action nor comparison', async () => {
    renderManaged(
      '/sets/payments/configuration/revisions/4',
      fakeManagedApi(
        {
          getDraft: async () => {
            throw new ApiError(503, 'database_unavailable', 'x', {});
          },
          getRevision: async (_set, generation) => ({ ...revision(generation), document: withHost('older.example') }),
        },
        'editor',
      ),
    );
    expect(await screen.findByText('The draft could not be read.')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Revision 4' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Compare with the draft' })).toBeNull();
    expect(screen.queryByRole('button', { name: /as the draft/ })).toBeNull();
  });
});
