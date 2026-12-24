import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import type { GatewayConfig } from '../../contract/native-config';
import { DraftProvider } from '../../draft/DraftProvider';
import { loadDemoConfig } from '../../draft/demo';
import { loadExampleConfig } from '../../draft/example';
import { renderApp } from '../../test/renderApp';
import { ApiGatewayDetailPage } from './ApiGatewayDetailPage';

function renderDetail(draft: GatewayConfig, id = draft.metadata.name) {
  const router = createMemoryRouter(
    [{ path: '/gateways/api-gateway/:gatewayId', element: <ApiGatewayDetailPage /> }, { path: '*', element: <p>elsewhere</p> }],
    { initialEntries: [`/gateways/api-gateway/${encodeURIComponent(id)}`] },
  );
  const user = userEvent.setup();
  return {
    user,
    router,
    ...render(
      <DraftProvider initialConfig={draft}>
        <RouterProvider router={router} />
      </DraftProvider>,
    ),
  };
}

describe('API Gateway detail', () => {
  it('shows the name, a breadcrumb back to the list, and the About card with a copyable ID', async () => {
    renderApp('/gateways/api-gateway/standalone-demo');
    expect(await screen.findByRole('heading', { level: 1, name: 'standalone-demo' })).toBeInTheDocument();
    const crumbs = screen.getByRole('navigation', { name: 'Breadcrumb' });
    expect(within(crumbs).getByRole('link', { name: 'API Gateway' })).toHaveAttribute('href', '/gateways/api-gateway');
    const about = screen.getByRole('region', { name: 'About this gateway' });
    expect(within(about).getByRole('button', { name: 'Copy Gateway ID' })).toBeInTheDocument();
    expect(within(about).getByText('Listeners').nextSibling).toHaveTextContent('http 127.0.0.1:8080');
    expect(within(about).getByText('Metrics address').nextSibling).toHaveTextContent('127.0.0.1:9090');
    expect(within(about).getByText('Log level').nextSibling).toHaveTextContent('info');
  });

  it('lists many listeners one per line on the whole row, and one listener as a single item in its own cell', async () => {
    const draft = loadDemoConfig();
    renderDetail(draft);
    const about = await screen.findByRole('region', { name: 'About this gateway' });
    const fact = within(about).getByText('Listeners').parentElement!;
    const items = within(fact).getAllByRole('listitem');
    expect(items).toHaveLength(21);
    expect(items[0]).toHaveTextContent('edge-http 0.0.0.0:8080');
    expect(items.at(-1)).toHaveTextContent('dev-http 127.0.0.1:8090');
    expect(fact.className).toContain('factWide');
    // A single listener is a list of one, in its own cell, not on the whole row.
    cleanup();
    renderApp('/gateways/api-gateway/standalone-demo');
    const single = within(await screen.findByRole('region', { name: 'About this gateway' })).getByText('Listeners').parentElement!;
    expect(within(single).getAllByRole('listitem')).toHaveLength(1);
    expect(single.className).not.toContain('factWide');
  });

  it('shows two listeners that share an ID, as the draft allows while it is being edited, without a key warning', async () => {
    const draft = loadExampleConfig();
    const first = draft.spec.listeners[0]!;
    draft.spec.listeners = [
      { ...first, id: 'web', address: '0.0.0.0:8080' },
      { ...first, id: 'web', address: '0.0.0.0:8081' },
    ];
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    renderDetail(draft);
    const about = await screen.findByRole('region', { name: 'About this gateway' });
    const items = within(within(about).getByText('Listeners').parentElement!).getAllByRole('listitem');
    expect(items.map((item) => item.textContent)).toEqual(['web 0.0.0.0:8080', 'web 0.0.0.0:8081']);
    expect(errors.mock.calls.filter((call) => String(call[0]).includes('same key'))).toEqual([]);
    errors.mockRestore();
  });

  it('shows the 8 plugins of the demonstration configuration with their kind and the routes that use them', async () => {
    const { user } = renderDetail(loadDemoConfig());
    await user.click(await screen.findByRole('tab', { name: 'Plugins' }));
    const table = screen.getByRole('table', { name: 'Plugins' });
    expect(within(table).getAllByRole('row')).toHaveLength(1 + 8);
    expect(within(within(table).getByRole('row', { name: /py-partner-tier/ })).getByText('python: partner-enrich/tier')).toBeInTheDocument();
    expect(within(within(table).getByRole('row', { name: /lua-payments-tag/ })).getByText('add-header')).toBeInTheDocument();
    expect(within(within(table).getByRole('row', { name: /py-tier/ })).getByText('checkout')).toBeInTheDocument();
  });

  it('has the Analytics, Routes, Plugins and Configuration tabs, Analytics first', async () => {
    renderApp('/gateways/api-gateway/standalone-demo');
    const tabs = await screen.findAllByRole('tab');
    expect(tabs.map((t) => t.textContent)).toEqual(['Analytics', 'Routes', 'Plugins', 'Configuration']);
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText(/Live traffic appears when the console is connected/)).toBeInTheDocument();
  });

  it('lists the draft routes with links to them', async () => {
    const { user } = renderApp('/gateways/api-gateway/standalone-demo');
    await user.click(await screen.findByRole('tab', { name: 'Routes' }));
    const table = screen.getByRole('table', { name: 'Routes' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual(['Route', 'Hostnames', 'Match', 'Upstream']);
    expect(within(table).getByRole('link', { name: 'echo-route' })).toHaveAttribute('href', '/routes/echo-route');
    expect(within(table).getByText('api.localhost')).toBeInTheDocument();
  });

  it('says there are no routes when the draft has none', async () => {
    const draft = loadExampleConfig();
    draft.spec.routes = [];
    const { user } = renderDetail(draft);
    await user.click(await screen.findByRole('tab', { name: 'Routes' }));
    expect(screen.getByText('This gateway has no routes yet.')).toBeInTheDocument();
  });

  it('lists plugins with the routes that use them, filters them, and keeps New plugin disabled with a reason', async () => {
    const draft = loadExampleConfig();
    draft.spec.plugins = [
      { id: 'rewrite-headers', bundle: 'headers.lua', config: {} },
      { id: 'audit-log', bundle: 'audit.lua', config: {} },
    ];
    draft.spec.routes[0]!.plugin_ids = ['audit-log'];
    const { user } = renderDetail(draft);
    await user.click(await screen.findByRole('tab', { name: 'Plugins' }));
    const table = screen.getByRole('table', { name: 'Plugins' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual(['Plugin', 'Bundle', 'Used by routes']);
    const audit = within(table).getByRole('row', { name: /audit-log/ });
    expect(within(audit).getByText('echo-route')).toBeInTheDocument();
    const button = screen.getByRole('button', { name: 'New plugin' });
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(/Plugins page is planned/);

    const filter = screen.getByRole('searchbox', { name: 'Filter by plugin ID or bundle' });
    await user.type(filter, 'HEADERS');
    expect(within(screen.getByRole('table', { name: 'Plugins' })).getAllByRole('row')).toHaveLength(2);
    expect(screen.queryByText('audit-log')).toBeNull();
    await user.clear(filter);
    await user.type(filter, 'zzz');
    expect(screen.getByText('No plugin matches the filter.')).toBeInTheDocument();
  });

  it('lists a Python plugin by its server and plugin name and filters on them', async () => {
    const draft = loadExampleConfig();
    draft.spec.plugin_servers = [{ id: 'enrich', socket_path: '/run/gateway-plugin/enrich.sock' }];
    draft.spec.plugins = [
      { id: 'audit-log', bundle: 'audit.lua', config: {} },
      { id: 'tier-enrich', kind: 'python', server: 'enrich', plugin: 'tier', config: {}, owned_headers: ['x-tier'] },
    ];
    const { user } = renderDetail(draft);
    await user.click(await screen.findByRole('tab', { name: 'Plugins' }));
    const table = screen.getByRole('table', { name: 'Plugins' });
    const row = within(table).getByRole('row', { name: /tier-enrich/ });
    expect(within(row).getByText('python: enrich/tier')).toBeInTheDocument();
    await user.type(screen.getByRole('searchbox', { name: 'Filter by plugin ID or bundle' }), 'enrich/tier');
    expect(within(screen.getByRole('table', { name: 'Plugins' })).getAllByRole('row')).toHaveLength(2);
    expect(screen.queryByText('audit-log')).toBeNull();
  });

  it('says there are no plugins when the draft has none', async () => {
    const { user } = renderApp('/gateways/api-gateway/standalone-demo');
    await user.click(await screen.findByRole('tab', { name: 'Plugins' }));
    expect(screen.getByText('This gateway has no plugins.')).toBeInTheDocument();
  });

  it('shows limits and timeouts as labelled facts', async () => {
    const { user } = renderApp('/gateways/api-gateway/standalone-demo');
    await user.click(await screen.findByRole('tab', { name: 'Configuration' }));
    const panel = screen.getByRole('tabpanel');
    expect(within(panel).getByText('Max in-flight requests').nextSibling).toHaveTextContent('1024');
    expect(within(panel).getByText('Connect timeout').nextSibling).toHaveTextContent('1000 ms');
    expect(within(panel).getByText('Total timeout').nextSibling).toHaveTextContent('30000 ms');
  });

  it('switches tabs with the arrow keys', async () => {
    const { user } = renderApp('/gateways/api-gateway/standalone-demo');
    const first = await screen.findByRole('tab', { name: 'Analytics' });
    first.focus();
    await user.keyboard('{ArrowRight}');
    expect(screen.getByRole('tab', { name: 'Routes' })).toHaveAttribute('aria-selected', 'true');
  });

  it('answers an unknown gateway ID with a message and a way back', async () => {
    renderApp('/gateways/api-gateway/nope');
    expect(await screen.findByText('No gateway has the ID "nope".')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to API Gateway' })).toHaveAttribute('href', '/gateways/api-gateway');
  });

  it('opens a gateway whose ID contains a slash', async () => {
    const draft = loadExampleConfig();
    draft.metadata.name = 'team/gw';
    renderDetail(draft);
    expect(await screen.findByRole('heading', { level: 1, name: 'team/gw' })).toBeInTheDocument();
  });

  it('opens the detail page of a gateway whose draft has no name, from the same link the table uses', async () => {
    const draft = loadExampleConfig();
    draft.metadata.name = '';
    renderDetail(draft, 'unnamed');
    expect(await screen.findByRole('heading', { level: 1, name: '(unnamed)' })).toBeInTheDocument();
    expect(screen.queryByText(/No gateway has the ID/)).toBeNull();
  });
});
