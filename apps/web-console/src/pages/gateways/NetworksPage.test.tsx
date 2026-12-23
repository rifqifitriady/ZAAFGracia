import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

const rowNames = () =>
  within(screen.getByRole('table', { name: 'Available networks' }))
    .getAllByRole('rowheader')
    .map((h) => h.textContent!.replace(/(Ready|Initializing|Terminating)$/, ''));

describe('Networks page (sample data)', () => {
  it('says in the header and in a note that the data is a sample, and what the page will do', async () => {
    renderApp('/gateways/networks');
    expect(await screen.findByRole('heading', { level: 1, name: 'Networks' })).toBeInTheDocument();
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent('Networks has no backend in this product yet');
    expect(screen.getByRole('region', { name: 'What this page will do' })).toBeInTheDocument();
  });

  it('shows the networks in a table with the screenshot columns and a state badge on each name', async () => {
    renderApp('/gateways/networks');
    const table = await screen.findByRole('table', { name: 'Available networks' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Name',
      'Gateways',
      'Provider',
      'Region',
      'CIDR',
      'Zones',
      'Transit gateway',
      'Actions',
    ]);
    const first = within(table).getByRole('row', { name: /default/ });
    expect(within(first).getByRole('rowheader')).toHaveTextContent('Ready');
    expect(within(first).getByText('10.0.0.0/16')).toBeInTheDocument();
    expect(within(first).getByText('No transit gateway')).toBeInTheDocument();
    expect(within(screen.getByRole('main')).getByRole('status')).toHaveTextContent('Showing 24 of 24 networks');
  });

  it('filters by state with the segmented control, with counts', async () => {
    const { user } = renderApp('/gateways/networks');
    expect(await screen.findByRole('radio', { name: /^All 24/ })).toBeChecked();
    await user.click(screen.getByRole('radio', { name: /^Ready 15/ }));
    expect(rowNames()).toHaveLength(15);
    expect(rowNames().slice(0, 3)).toEqual(['default', 'payments-eu', 'analytics-au']);
    expect(rowNames()).not.toContain('legacy-sg');
    await user.click(screen.getByRole('radio', { name: /^Initializing 6/ }));
    expect(rowNames()).toEqual(['staging-us', 'sandbox', 'canary-eu', 'canary-us', 'perf-lab', 'dr-osaka']);
    await user.click(screen.getByRole('radio', { name: /^Terminating 3/ }));
    expect(rowNames()).toEqual(['legacy-sg', 'old-staging', 'poc-london']);
    expect(within(screen.getByRole('main')).getByRole('status')).toHaveTextContent('Showing 3 of 24 networks');
  });

  it('filters by text, combines it with the state, and says so when nothing matches', async () => {
    const { user } = renderApp('/gateways/networks');
    const filter = await screen.findByRole('searchbox', { name: 'Filter networks' });
    await user.type(filter, 'europe');
    expect(rowNames()).toEqual(['payments-eu', 'sandbox', 'edge-frankfurt', 'identity-eu', 'canary-eu', 'poc-london']);
    await user.click(screen.getByRole('radio', { name: /^Initializing/ }));
    expect(rowNames()).toEqual(['sandbox', 'canary-eu']);
    await user.clear(filter);
    await user.type(filter, 'nothing-like-this');
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.getByText('No network matches the filter.')).toBeInTheDocument();
  });

  it('sorts a column both ways and marks the sorted header', async () => {
    const { user } = renderApp('/gateways/networks');
    await screen.findByRole('table', { name: 'Available networks' });
    await user.click(screen.getByRole('button', { name: 'Sort by Gateways' }));
    expect(screen.getByRole('columnheader', { name: /Gateways/ })).toHaveAttribute('aria-sort', 'ascending');
    expect(rowNames()[0]).toBe('staging-us');
    await user.click(screen.getByRole('button', { name: 'Sort by Gateways' }));
    expect(screen.getByRole('columnheader', { name: /Gateways/ })).toHaveAttribute('aria-sort', 'descending');
    expect(rowNames()[0]).toBe('edge-virginia');
    expect(rowNames()).toHaveLength(24);
    expect(screen.getByRole('columnheader', { name: /Region/ })).not.toHaveAttribute('aria-sort');
  });

  it('hides a column from the column chooser', async () => {
    const { user } = renderApp('/gateways/networks');
    await screen.findByRole('table', { name: 'Available networks' });
    await user.click(screen.getByRole('button', { name: 'Choose columns' }));
    await user.click(await screen.findByRole('menuitemcheckbox', { name: 'CIDR' }));
    await user.keyboard('{Escape}');
    expect(within(screen.getByRole('table')).queryByRole('columnheader', { name: /CIDR/ })).toBeNull();
  });

  it('opens a preview dialog for Terminate and for Attach, and changes nothing', async () => {
    const { user } = renderApp('/gateways/networks');
    await user.click(await screen.findByRole('button', { name: 'Actions for default' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Terminate' }));
    const dialog = await screen.findByRole('dialog', { name: 'Preview only' });
    expect(dialog).toHaveTextContent('Terminating a network is not available yet. Nothing was changed.');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(rowNames()).toContain('default');

    await user.click(screen.getByRole('button', { name: 'Actions for default' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Attach transit gateway' }));
    expect(await screen.findByRole('dialog', { name: 'Preview only' })).toHaveTextContent('Attaching a transit gateway is not available');
  });

  it('shows the details of a network read-only', async () => {
    const { user } = renderApp('/gateways/networks');
    await user.click(await screen.findByRole('button', { name: 'Actions for payments-eu' }));
    await user.click(await screen.findByRole('menuitem', { name: 'View details' }));
    const dialog = await screen.findByRole('dialog', { name: 'Network payments-eu' });
    expect(within(dialog).getByText('Transit gateway').nextSibling).toHaveTextContent('tgw-eu-core');
    expect(within(dialog).getByText('Zones').nextSibling).toHaveTextContent('euc1-az1, euc1-az2');
  });

  it('keeps the table in its own focusable scroll region', async () => {
    renderApp('/gateways/networks');
    expect(await screen.findByRole('region', { name: 'Available networks table' })).toHaveAttribute('tabindex', '0');
  });
});
