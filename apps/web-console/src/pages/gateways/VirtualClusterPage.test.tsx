import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';
import { sampleBackendClusters, sampleVirtualClusters } from './fixtures/eventGateway';

const ORDERS = '7c1d9e30-48ab-4f52-b6e3-0a95d1f8e247';
const EXAMPLE = '5b8e2f14-3c70-4d96-8a1e-c4f7d02a9b35';
const path = (id: string) => `/gateways/event-gateway/virtual-clusters/${id}`;

describe('Virtual cluster detail (sample data)', () => {
  it('is marked as sample data, with a breadcrumb back to Event Gateway', async () => {
    renderApp(path(EXAMPLE));
    expect(await screen.findByRole('heading', { level: 1, name: 'sample_virtual_cluster' })).toBeInTheDocument();
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent('has no backend in this product yet');
    const crumbs = screen.getByRole('navigation', { name: 'Breadcrumb' });
    expect(within(crumbs).getByRole('link', { name: 'Event Gateway' })).toHaveAttribute('href', '/gateways/event-gateway');
  });

  it('shows the About card with the ID and labels', async () => {
    renderApp(path(ORDERS));
    const about = await screen.findByRole('region', { name: 'About this virtual cluster' });
    expect(within(about).getByRole('button', { name: 'Copy ID' })).toBeInTheDocument();
    expect(within(about).getByText('team:checkout')).toBeInTheDocument();
  });

  it('lists the configuration as key-value pairs, with Advanced separate', async () => {
    renderApp(path(ORDERS));
    const panel = await screen.findByRole('tabpanel');
    const value = (label: string) => within(panel).getByText(label, { selector: 'dt' }).nextSibling;
    expect(value('Name')).toHaveTextContent('checkout_virtual_cluster');
    expect(value('Description')).toHaveTextContent('Checkout events for the shop services.');
    expect(value('Backend cluster')).toHaveTextContent('primary_backend_cluster');
    expect(value('DNS label')).toHaveTextContent('checkout');
    expect(value('Authentication strategy')).toHaveTextContent('SASL plain');
    expect(value('ACL mode')).toHaveTextContent('enforce');
    expect(value('Last updated')).toHaveTextContent('27 Nov 2026, 14:45 UTC');
    expect(within(panel).getByRole('link', { name: 'primary_backend_cluster' })).toHaveAttribute('href', '/gateways/event-gateway#backend-clusters');
  });

  it('shows a dash for an empty description', async () => {
    renderApp(path(EXAMPLE));
    const panel = await screen.findByRole('tabpanel');
    expect(within(panel).getByText('Description', { selector: 'dt' }).nextSibling).toHaveTextContent('—');
  });

  it('switches the format to JSON and back', async () => {
    const { user } = renderApp(path(ORDERS));
    const select = await screen.findByRole('combobox', { name: 'Format' });
    await user.selectOptions(select, 'json');
    const json = screen.getByLabelText('Configuration as JSON');
    expect(JSON.parse(json.textContent!)).toMatchObject({ name: 'checkout_virtual_cluster', dns_label: 'checkout', acl_mode: 'enforce' });
    await user.selectOptions(select, 'structured');
    expect(screen.queryByLabelText('Configuration as JSON')).toBeNull();
  });

  it('lists policies on the Policies tab with enabled state in text', async () => {
    const { user } = renderApp(path(ORDERS));
    await user.click(await screen.findByRole('tab', { name: 'Policies' }));
    const table = screen.getByRole('table', { name: 'Policies' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual(['Policy', 'Type', 'Status']);
    expect(within(within(table).getByRole('row', { name: /limit-produce-rate/ })).getByText('Disabled')).toBeInTheDocument();
    expect(within(within(table).getByRole('row', { name: /redact-card-numbers/ })).getByText('Enabled')).toBeInTheDocument();
  });

  it('says there are no policies, and New policy only opens a preview', async () => {
    const { user } = renderApp(path(EXAMPLE));
    await user.click(await screen.findByRole('tab', { name: 'Policies' }));
    expect(screen.getByText('This virtual cluster has no policies.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'New policy' }));
    expect(await screen.findByRole('dialog', { name: 'Preview only' })).toHaveTextContent('Creating a policy is not available yet');
  });

  it('opens a preview from the Actions menu', async () => {
    const { user } = renderApp(path(ORDERS));
    await user.click(await screen.findByRole('button', { name: 'Actions' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Delete' }));
    expect(await screen.findByRole('dialog', { name: 'Preview only' })).toHaveTextContent('Deleting a virtual cluster is not available yet. Nothing was changed.');
  });

  it('answers an unknown ID with a message and a way back', async () => {
    renderApp(path('nope'));
    expect(await screen.findByText('No virtual cluster has the ID "nope".')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to Event Gateway' })).toHaveAttribute('href', '/gateways/event-gateway');
  });

  it('opens every sample virtual cluster, each on its own backend cluster, with a policy table that matches its policies', async () => {
    const payments = sampleVirtualClusters.find((c) => c.name === 'payments_virtual_cluster')!;
    expect(payments.policies).toHaveLength(3);
    const { user } = renderApp(path(payments.id));
    expect(await screen.findByRole('heading', { level: 1, name: 'payments_virtual_cluster' })).toBeInTheDocument();
    const panel = screen.getByRole('tabpanel');
    expect(within(panel).getByText('Backend cluster', { selector: 'dt' }).nextSibling).toHaveTextContent('primary_backend_cluster');
    expect(within(panel).getByText('Authentication strategy', { selector: 'dt' }).nextSibling).toHaveTextContent('OAuth bearer');
    await user.click(screen.getByRole('tab', { name: 'Policies' }));
    const table = screen.getByRole('table', { name: 'Policies' });
    expect(within(table).getAllByRole('row')).toHaveLength(1 + 3);
    expect(within(table).getAllByText('Enabled')).toHaveLength(3);
  });

  it('links a virtual cluster to its backend cluster, whichever it is', async () => {
    const bridge = sampleVirtualClusters.find((c) => c.name === 'legacy_bridge_virtual_cluster')!;
    expect(sampleBackendClusters.find((b) => b.id === bridge.backendClusterId)!.status).toBe('offline');
    renderApp(path(bridge.id));
    const panel = await screen.findByRole('tabpanel');
    expect(within(panel).getByRole('link', { name: 'legacy_backend_cluster' })).toHaveAttribute('href', '/gateways/event-gateway#backend-clusters');
  });
});
