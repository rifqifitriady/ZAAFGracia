import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { draftRead, fakeManagedApi, revision, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const example = loadExampleConfig();
const routes = `${example.spec.routes.length} ${example.spec.routes.length === 1 ? 'route' : 'routes'}`;
const base = {
  getDraft: async () => draftRead({ document: example }),
  getRevision: async (_s: string, g: number) => ({ ...revision(g), document: example }),
};

describe('the set overview and the draft', () => {
  it('shows an editor the counts of the draft', async () => {
    renderManaged('/sets/payments/', fakeManagedApi(base, 'editor'));
    const card = await screen.findByRole('region', { name: 'Draft' });
    expect(card).toHaveTextContent(routes);
  });

  it('shows a viewer the counts of the current revision and says so', async () => {
    renderManaged('/sets/payments/', fakeManagedApi(base, 'viewer'));
    const card = await screen.findByRole('region', { name: 'Current revision' });
    expect(card).toHaveTextContent('Generation 5');
    expect(card).toHaveTextContent(routes);
  });

  it('says nothing is published for a viewer of a new set', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ ...base, getSet: async () => setSummary({ generation: 0 }), listSets: async () => ({ items: [setSummary({ generation: 0 })] }) }, 'viewer'));
    expect(await screen.findByText('Nothing is published yet, so there is no configuration to count.')).toBeInTheDocument();
  });
});
