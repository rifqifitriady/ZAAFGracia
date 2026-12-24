import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

const vcTable = () => screen.getByRole('table', { name: 'Virtual clusters' });
const vcNames = () => within(vcTable()).getAllByRole('rowheader').map((h) => h.textContent);

describe('Event Gateway page (sample data)', () => {
  it('says it is sample data and what the page will do', async () => {
    renderApp('/gateways/event-gateway');
    expect(await screen.findByRole('heading', { level: 1, name: 'Event Gateway' })).toBeInTheDocument();
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent('Event Gateway has no backend in this product yet');
    expect(screen.getByRole('region', { name: 'What this page will do' })).toBeInTheDocument();
  });

  it('shows the About card with a copyable ID and labels', async () => {
    renderApp('/gateways/event-gateway');
    const about = await screen.findByRole('region', { name: 'About this event gateway' });
    expect(within(about).getByRole('button', { name: 'Copy Event gateway ID' })).toBeInTheDocument();
    expect(within(about).getByText('env:demo')).toBeInTheDocument();
    expect(within(about).getByText('Created').nextSibling).toHaveTextContent('14 Oct 2026, 09:20 UTC');
  });

  it('shows health counters that match the tables', async () => {
    renderApp('/gateways/event-gateway');
    const health = await screen.findByRole('region', { name: 'Event gateway health' });
    expect(within(health).getByText('Virtual clusters').nextSibling).toHaveTextContent(/^27$/);
    expect(within(health).getByText('Backend clusters').nextSibling).toHaveTextContent(/^8$/);
    expect(within(health).getByText('Listeners').nextSibling).toHaveTextContent(/^4$/);
    expect(within(health).getByText('Policies').nextSibling).toHaveTextContent(/^34$/);
  });

  it('lists the backend clusters with a status in text', async () => {
    renderApp('/gateways/event-gateway');
    const table = await screen.findByRole('table', { name: 'Backend clusters' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual(['Name', 'Status', 'Brokers']);
    expect(within(within(table).getByRole('row', { name: /reporting_backend_cluster/ })).getByText('Degraded')).toBeInTheDocument();
    expect(within(within(table).getByRole('row', { name: /legacy_backend_cluster/ })).getByText('Offline')).toBeInTheDocument();
    expect(within(within(table).getByRole('row', { name: /primary_backend_cluster/ })).getByText('Online')).toBeInTheDocument();
    expect(within(table).getAllByRole('row')).toHaveLength(1 + 8);
  });

  it('lists the virtual clusters and links each to its detail', async () => {
    renderApp('/gateways/event-gateway');
    await screen.findByRole('table', { name: 'Virtual clusters' });
    expect(within(vcTable()).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Name',
      'DNS label',
      'Backend cluster',
      'Authentication',
    ]);
    expect(vcNames()).toHaveLength(27);
    expect(vcNames().slice(0, 4)).toEqual(['sample_virtual_cluster', 'checkout_virtual_cluster', 'telemetry_virtual_cluster', 'orders_virtual_cluster']);
    expect(vcNames().at(-1)).toBe('legacy_bridge_virtual_cluster');
    expect(within(vcTable()).getByRole('link', { name: 'checkout_virtual_cluster' })).toHaveAttribute(
      'href',
      '/gateways/event-gateway/virtual-clusters/7c1d9e30-48ab-4f52-b6e3-0a95d1f8e247',
    );
  });

  it('filters virtual clusters by text and by authentication, and says so when nothing matches', async () => {
    const { user } = renderApp('/gateways/event-gateway');
    const filter = await screen.findByRole('searchbox', { name: 'Filter virtual clusters' });
    await user.type(filter, 'team:data');
    expect(vcNames()).toEqual(['telemetry_virtual_cluster', 'recommendations_virtual_cluster', 'clickstream_virtual_cluster', 'etl_staging_virtual_cluster']);
    await user.clear(filter);
    await user.selectOptions(screen.getByRole('combobox', { name: 'Authentication' }), 'sasl-plain');
    expect(vcNames()).toHaveLength(13);
    expect(vcNames()[0]).toBe('checkout_virtual_cluster');
    await user.type(filter, 'team:data');
    expect(vcNames()).toEqual(['recommendations_virtual_cluster', 'etl_staging_virtual_cluster']);
    await user.clear(filter);
    await user.type(filter, 'telemetry');
    expect(screen.queryByRole('table', { name: 'Virtual clusters' })).toBeNull();
    expect(screen.getByText('No virtual cluster matches the filter.')).toBeInTheDocument();
  });

  it('opens a preview dialog from the New buttons and changes nothing', async () => {
    const { user } = renderApp('/gateways/event-gateway');
    await user.click(await screen.findByRole('button', { name: 'New virtual cluster' }));
    const dialog = await screen.findByRole('dialog', { name: 'Preview only' });
    expect(dialog).toHaveTextContent('Creating a virtual cluster is not available yet. Nothing was changed.');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(vcNames()).toHaveLength(27);
    await user.click(screen.getByRole('button', { name: 'New backend cluster' }));
    expect(await screen.findByRole('dialog', { name: 'Preview only' })).toHaveTextContent('Creating a backend cluster');
  });

  it('keeps the tables in their own focusable scroll regions', async () => {
    renderApp('/gateways/event-gateway');
    expect(await screen.findByRole('region', { name: 'Virtual clusters table' })).toHaveAttribute('tabindex', '0');
    expect(screen.getByRole('region', { name: 'Backend clusters table' })).toHaveAttribute('tabindex', '0');
  });
});
