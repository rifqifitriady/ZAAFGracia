import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { describe, expect, it } from 'vitest';
import { ApiProvider } from '../api/ApiContext';
import { loadDemoConfig } from '../draft/demo';
import { ExampleSeedProvider } from '../draft/exampleSeed';
import { strings } from '../i18n/strings';
import { appRoutes } from '../routes';

/** The whole app in example mode over the demonstration configuration, at `path`. */
function renderDemo(path: string) {
  const router = createMemoryRouter(appRoutes, { initialEntries: [path] });
  const user = userEvent.setup();
  return {
    user,
    router,
    ...render(
      <ApiProvider api={null}>
        <ExampleSeedProvider seed={async () => loadDemoConfig()}>
          <RouterProvider router={router} />
        </ExampleSeedProvider>
      </ApiProvider>,
    ),
  };
}

const demo = loadDemoConfig();
const rowNames = () => within(screen.getByRole('table')).getAllByRole('rowheader').map((h) => h.textContent);

describe('the pages of example mode over the demonstration configuration', () => {
  it('lists all 30 routes, searches them by ID, host and path, and filters them by method', async () => {
    const { user } = renderDemo('/routes');
    await screen.findByRole('table');
    expect(rowNames()).toHaveLength(30);
    expect(rowNames()[0]).toBe('storefront-home');
    expect(screen.getByText('30 routes')).toBeInTheDocument();

    const search = screen.getByRole('searchbox', { name: 'Search routes' });
    await user.type(search, 'payments');
    expect(rowNames()).toEqual(['payments-charge', 'payments-refunds']);
    expect(screen.getByText('2 of 30 routes')).toBeInTheDocument();
    await user.clear(search);
    await user.type(search, '/v2/');
    expect(rowNames()).toEqual(['orders-v2']);
    await user.clear(search);
    await user.type(search, 'grpc.example.org');
    expect(rowNames()).toEqual(['inventory-grpc', 'recommend-grpc']);
    await user.clear(search);

    await user.selectOptions(screen.getByRole('combobox', { name: 'Method' }), 'DELETE');
    const withDelete = demo.spec.routes.filter((r) => r.matches.some((m) => m.methods.includes('DELETE'))).map((r) => r.id);
    expect(withDelete).toHaveLength(9);
    expect(rowNames()).toEqual(withDelete);
    await user.type(search, 'legacy');
    expect(rowNames()).toEqual(['legacy-v1', 'legacy-v2']);
  });

  it('opens a route in the inspector: a weighted split and its policies', async () => {
    renderDemo('/routes/payments-charge');
    const inspector = await screen.findByRole('complementary', { name: 'payments-charge' });
    expect(within(inspector).getByText(/payments-svc/)).toBeInTheDocument();
    expect(within(inspector).getByText(/payments-canary/)).toBeInTheDocument();
    expect(within(inspector).getByText('payments-jwt')).toBeInTheDocument();
    expect(within(inspector).getByText('per-user-strict')).toBeInTheDocument();
    expect(within(inspector).getByText('payments-ip-allow')).toBeInTheDocument();
  });

  it('shows 26 upstreams in the tabs All, In use and Unused, and refuses to delete one a route uses', async () => {
    const { user } = renderDemo('/upstreams');
    expect(await screen.findByRole('radio', { name: /^All 26/ })).toBeChecked();
    expect(screen.getByRole('radio', { name: /^In use 25/ })).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: /^Unused 1/ }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['spare-svc']);
    await user.click(screen.getByRole('radio', { name: /^All 26/ }));
    await user.click(screen.getByRole('button', { name: 'Delete storefront-web' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Cannot delete: used by storefront-home, storefront-http.');
    await user.click(screen.getByRole('button', { name: 'Delete spare-svc' }));
    expect(await screen.findByRole('radio', { name: /^All 25/ })).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'spare-svc' })).toBeNull();
  });

  it('shows 37 policies grouped by kind, each kind with its own tab', async () => {
    const { user } = renderDemo('/policies');
    expect(await screen.findByRole('radio', { name: /^All 37/ })).toBeChecked();
    const titles = () => screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent);
    expect(titles()).toHaveLength(37);
    for (const [name, count] of [['Rate limit', 9], ['JWT', 7], ['IP access', 7], ['CORS', 4]] as const) {
      await user.click(screen.getByRole('radio', { name: new RegExp(`^${name} ${count}`) }));
      expect(titles()).toHaveLength(count);
    }
    expect(titles()).toEqual(['shop-cors', 'api-cors', 'search-cors', 'auth-cors']);
    // An authorization policy is listed with the fields each side sets and cannot be edited here.
    await user.click(screen.getByRole('radio', { name: /^Authorization 2/ }));
    expect(titles()).toEqual(['orders-read', 'suspended-deny']);
    expect(screen.queryByRole('link', { name: /^Edit orders-read/ })).toBeNull();
    expect(screen.getAllByText(strings.policies.authorizationNote)).toHaveLength(2);
    const facts = (id: string) => screen.getByRole('heading', { level: 2, name: id }).closest('li')?.textContent ?? '';
    expect(facts('orders-read')).toContain(`${strings.policies.requireConditions}scopes_any (2)`);
    expect(facts('orders-read')).toContain(`${strings.policies.denyConditions}${strings.policies.none}`);
    expect(facts('suspended-deny')).toContain(`${strings.policies.requireConditions}${strings.policies.none}`);
    expect(facts('suspended-deny')).toContain(`${strings.policies.denyConditions}roles_any (1)`);

    // An API key policy shows its key set and header and cannot be edited here either.
    await user.click(screen.getByRole('radio', { name: /^API key 2/ }));
    expect(titles()).toEqual(['partner-key', 'internal-key']);
    expect(screen.queryByRole('link', { name: /^Edit partner-key/ })).toBeNull();
    expect(screen.getAllByText(strings.policies.apiKeyNote)).toHaveLength(2);
    await user.click(screen.getByRole('radio', { name: /^Response cache 2/ }));
    expect(titles()).toEqual(['storefront-cache', 'media-cache']);
    // A client certificate policy is listed with its counts and cannot be edited here either.
    await user.click(screen.getByRole('radio', { name: /^Client certificate 2/ }));
    expect(titles()).toEqual(['partner-mtls', 'payments-mtls']);
    expect(screen.queryByRole('link', { name: /^Edit partner-mtls/ })).toBeNull();
    expect(screen.getAllByText(strings.policies.clientCertNote)).toHaveLength(2);
    expect(facts('payments-mtls')).toContain(`${strings.policies.certMappings}2 entries`);
    expect(facts('payments-mtls')).toContain(`${strings.policies.certRevoked}1 entry`);
    // A token introspection policy is listed with its issuer, audience and endpoint and cannot be edited here either.
    await user.click(screen.getByRole('radio', { name: /^Introspection 2/ }));
    expect(titles()).toEqual(['legacy-idp', 'internal-idp']);
    expect(screen.queryByRole('link', { name: /^Edit legacy-idp/ })).toBeNull();
    expect(screen.getAllByText(strings.policies.introspectionNote)).toHaveLength(2);
    expect(facts('legacy-idp')).toContain(`${strings.policies.introspectionEndpoint}https://idp.example.org/oauth2/introspect`);
    expect(facts('internal-idp')).toContain(`${strings.policies.audience}notifications`);
  });

  it('lists all 21 listeners, with TLS, client IP and HTTP/2 shown per listener', async () => {
    renderDemo('/reverse-proxy/entrypoints');
    await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' });
    const titles = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent);
    expect(titles).toEqual(demo.spec.listeners.map((l) => l.id));
    expect(titles).toHaveLength(21);
    const main = within(screen.getByRole('main'));
    expect(main.getAllByText('Certificate and key files set').length).toBe(demo.spec.listeners.filter((l) => l.tls).length);
    expect(main.getAllByText(/From X-Forwarded-For via/).length).toBeGreaterThanOrEqual(3);
    expect(main.getAllByText(/From Forwarded via/).length).toBeGreaterThanOrEqual(1);
  });
});
