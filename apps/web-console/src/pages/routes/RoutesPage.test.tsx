import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { Route } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { RouteInspector } from './RouteInspector';

describe('API Routes', () => {
  it('lists the example route and filters by search and method', async () => {
    const { user } = renderApp('/routes');
    const table = await screen.findByRole('table');
    expect(within(table).getByRole('link', { name: 'echo-route' })).toBeInTheDocument();

    await user.type(screen.getByRole('searchbox', { name: 'Search routes' }), 'nothing-matches');
    expect(screen.getByText('No routes match the current search and filter.')).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox', { name: 'Search routes' }));

    await user.selectOptions(screen.getByRole('combobox', { name: 'Method' }), 'DELETE');
    expect(screen.getByText('No routes match the current search and filter.')).toBeInTheDocument();
    await user.selectOptions(screen.getByRole('combobox', { name: 'Method' }), 'POST');
    expect(screen.getByRole('table')).toBeInTheDocument();
  });

  it('shows the request path for the selected route in the inspector', async () => {
    renderApp('/routes/echo-route');
    const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
    expect(within(inspector).getByText('Listener')).toBeInTheDocument();
    expect(within(inspector).getByText('GET, POST prefix /api')).toBeInTheDocument();
    expect(within(inspector).getByText('ip-limit')).toBeInTheDocument();
    expect(within(inspector).getByText(/127\.0\.0\.1:9000/)).toBeInTheDocument();
  });

  it('lists the filters of a route in the inspector only when it has some', async () => {
    const { user } = renderApp('/routes/echo-route/edit');
    expect(screen.queryByText('Filters', { selector: 'span' })).not.toBeInTheDocument();
    await user.click(await screen.findByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
    await user.type(screen.getByLabelText('Upstream host'), 'orders.internal');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
    expect(within(inspector).getByText('Filters')).toBeInTheDocument();
    expect(within(inspector).getByText('Rewrites the upstream host to orders.internal')).toBeInTheDocument();
  });

  it('still names a filter it cannot describe, so the Filters step is never empty', async () => {
    const config = loadExampleConfig();
    const route = config.spec.routes[0]!;
    const draft = {
      ...config,
      spec: {
        ...config.spec,
        routes: [
          {
            ...route,
            filters: [{ type: 'url_rewrite' }, { type: 'future_filter' }],
          } as unknown as Route,
          ...config.spec.routes.slice(1),
        ],
      },
    };
    renderWithDraft(<RouteInspector route={draft.spec.routes[0]} />, draft);
    const facts = await screen.findAllByText('Has a filter the console cannot describe');
    expect(facts).toHaveLength(2);
  });

  it('asks before deleting a route and shows the empty state afterwards', async () => {
    const { user } = renderApp('/routes/echo-route');
    await user.click(await screen.findByRole('button', { name: 'Delete route' }));
    const dialog = screen.getByRole('alertdialog', { name: 'Delete route echo-route?' });
    await user.click(within(dialog).getByRole('button', { name: 'Delete route' }));
    expect(await screen.findByText('Create your first route to connect requests to an upstream.')).toBeInTheDocument();
    expect(screen.getByText('Draft modified')).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('1 structural issue');
  });
});
