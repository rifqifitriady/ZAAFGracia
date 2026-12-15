import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { fakeApi, runtimeResponse } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';

describe('Gateways page', () => {
  it('shows readiness, generation and the three configurations in a table with headers', async () => {
    renderApp('/gateways', fakeApi({ getRuntime: vi.fn(async () => runtimeResponse()) }));
    const runtimeCard = await screen.findByRole('region', { name: 'Running gateway' });
    expect(within(runtimeCard).getByText('Generation').nextSibling).toHaveTextContent('4');
    expect(within(runtimeCard).getByText('aaaaaaaaaaaa')).toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'What is edited, written and running' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Draft',
      'Desired (live file)',
      'Active (runtime)',
    ]);
    expect(within(table).getByText('Saved draft v1')).toBeInTheDocument();
  });

  it('lists the listeners and the problems of the last reload (Task 9 M6)', async () => {
    const base = runtimeResponse().runtime!.status!;
    renderApp(
      '/gateways',
      fakeApi({
        getRuntime: vi.fn(async () =>
          runtimeResponse({
            status: {
              ...base,
              listeners: [
                { id: 'http', address: '0.0.0.0:8080' },
                { id: 'https', address: '0.0.0.0:8443' },
              ],
              last_reload: {
                at_ms: 1_700_000_000_000,
                trigger: 'admin',
                result: 'rejected',
                problems: [{ code: 'TLS_UNAVAILABLE', pointer: '/spec/listeners/1/tls', message: 'cannot read the key' }],
              },
            },
          }),
        ),
      }),
    );
    const runtimeCard = await screen.findByRole('region', { name: 'Running gateway' });
    expect(within(runtimeCard).getByText('Listeners').nextSibling).toHaveTextContent('http 0.0.0.0:8080, https 0.0.0.0:8443');
    const problems = within(runtimeCard).getByRole('list', { name: 'Problems in the last reload' });
    expect(problems).toHaveTextContent('/spec/listeners/1/tls cannot read the key (TLS_UNAVAILABLE)');
  });

  it('names the reason when the gateway is unreachable', async () => {
    renderApp(
      '/gateways',
      fakeApi({ getRuntime: vi.fn(async () => runtimeResponse({
          reachable: false,
          reason: 'socket_permission_denied',
          status: null,
          flags: { drift: false, file_ahead_of_runtime: false, restart_pending: false, inconsistent: false, in_sync: false },
        })) }),
    );
    expect(await screen.findAllByText('Gateway unreachable (socket_permission_denied)')).not.toHaveLength(0);
    expect(screen.getByText('Not in sync')).toBeInTheDocument();
  });

  it('shows Inconsistent, not In sync, when both flags are set (Task 5 D7)', async () => {
    const base = runtimeResponse().runtime!.flags;
    renderApp('/gateways', fakeApi({ getRuntime: vi.fn(async () => runtimeResponse({ flags: { ...base, inconsistent: true, in_sync: true } })) }));
    const states = await screen.findByRole('region', { name: 'Draft, desired and active' });
    expect(within(states).getByText('Inconsistent')).toBeInTheDocument();
    expect(within(states).queryByText('In sync')).toBeNull();
  });

  it('reads a status whose fields are all null (gatewayd answered non-200) as no data (Task 5 D3)', async () => {
    const empty = {
      version: null, generation: null, config_sha256: null, activated_at_ms: null, ready: null, shutting_down: null,
      listeners: null, retained_generations: null, last_reload: null, capabilities: null,
    };
    renderApp('/gateways', fakeApi({ getRuntime: vi.fn(async () => runtimeResponse({ ready: false, status: empty })) }));
    const runtimeCard = await screen.findByRole('region', { name: 'Running gateway' });
    expect(within(runtimeCard).getByText('Generation').nextSibling).toHaveTextContent('—');
    expect(within(runtimeCard).getByText('Version').nextSibling).toHaveTextContent('—');
  });

  it('in example mode says how to see the running gateway, not a blank page (Task 8 M8)', async () => {
    renderApp('/gateways');
    expect(await screen.findByText('Start zaaf-console with --admin-socket to see the running gateway.')).toBeInTheDocument();
  });

  it('without --admin-socket says how to enable it', async () => {
    renderApp('/gateways', fakeApi());
    expect(await screen.findByText('Start zaaf-console with --admin-socket to see the running gateway.')).toBeInTheDocument();
  });
});

describe('API Gateway page (the Gateways table over the real draft)', () => {
  it('redirects the old /gateways URL to /gateways/api-gateway', async () => {
    const { router } = renderApp('/gateways');
    expect(await screen.findByRole('heading', { level: 1, name: 'API Gateway' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/gateways/api-gateway');
  });

  it('keeps the query string and the hash of the old /gateways URL when it redirects', async () => {
    const { router } = renderApp('/gateways?x=1&y=two#section');
    expect(await screen.findByRole('heading', { level: 1, name: 'API Gateway' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/gateways/api-gateway');
    expect(router.state.location.search).toBe('?x=1&y=two');
    expect(router.state.location.hash).toBe('#section');
  });

  it('lists the draft gateway in a table with column headers and its real counts', async () => {
    renderApp('/gateways/api-gateway');
    const table = await screen.findByRole('table', { name: 'Gateways' });
    expect(within(table).getAllByRole('columnheader').map((th) => th.textContent)).toEqual([
      'Gateway',
      'Deployment type',
      'Configuration source',
      'Data plane nodes',
      'Services',
      'Analytics',
      'Labels',
      'Actions',
    ]);
    const row = within(table).getByRole('row', { name: /standalone-demo/ });
    expect(within(row).getByRole('rowheader')).toHaveTextContent('standalone-demo');
    expect(within(row).getByText('Self-managed')).toBeInTheDocument();
    // Example mode has no file behind it, so the table says it is the bundled example.
    expect(within(row).getByText('Example draft')).toBeInTheDocument();
    expect(within(row).queryByText('Configuration file')).toBeNull();
    // One upstream in the example, and no runtime to count a node from in example mode.
    const cells = within(row).getAllByRole('cell');
    expect(cells[2]).toHaveTextContent('—');
    expect(cells[3]).toHaveTextContent('1');
    expect(within(row).getByText('Metrics endpoint set')).toBeInTheDocument();
    expect(within(row).getByText('log:info')).toBeInTheDocument();
    expect(within(row).getByText('protocol:HTTP')).toBeInTheDocument();
  });

  it('names the configuration file as the source when the console is connected to one', async () => {
    renderApp('/gateways/api-gateway', fakeApi());
    const table = await screen.findByRole('table', { name: 'Gateways' });
    const row = within(table).getByRole('row', { name: /standalone-demo/ });
    expect(within(row).getByText('Configuration file')).toBeInTheDocument();
    expect(within(row).queryByText('Example draft')).toBeNull();
  });

  it('announces the table once: no region or heading repeats the name of its caption', async () => {
    renderApp('/gateways/api-gateway');
    await screen.findByRole('table', { name: 'Gateways' });
    expect(screen.queryByRole('heading', { name: 'Gateways' })).toBeNull();
    expect(screen.queryByRole('region', { name: 'Gateways' })).toBeNull();
  });

  it('counts one data plane node when the runtime answers', async () => {
    renderApp('/gateways/api-gateway', fakeApi({ getRuntime: vi.fn(async () => runtimeResponse()) }));
    // The table is re-created when the runtime answer arrives, so look the row up again each time.
    await waitFor(() => {
      const row = within(screen.getByRole('table', { name: 'Gateways' })).getByRole('row', { name: /standalone-demo/ });
      expect(within(row).getAllByRole('cell')[2]).toHaveTextContent('1');
    });
    // The running gateway cards are still on the page, below the table.
    expect(await screen.findByRole('region', { name: 'Running gateway' })).toBeInTheDocument();
  });

  it('keeps New disabled and says why in visible text', async () => {
    renderApp('/gateways/api-gateway');
    const button = await screen.findByRole('button', { name: 'New' });
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(/cannot create another one/);
    expect(screen.getByText(/cannot create another one/)).toBeVisible();
  });

  it('searches by name or ID and says so when nothing matches', async () => {
    const { user } = renderApp('/gateways/api-gateway');
    const search = await screen.findByRole('searchbox', { name: 'Search by name or ID' });
    await user.type(search, 'zzz');
    expect(screen.queryByRole('table', { name: 'Gateways' })).toBeNull();
    expect(screen.getByText('No gateway matches the search and filter.')).toBeInTheDocument();
    await user.clear(search);
    await user.type(search, 'STANDALONE');
    expect(screen.getByRole('table', { name: 'Gateways' })).toBeInTheDocument();
  });

  it('filters by deployment type', async () => {
    const { user } = renderApp('/gateways/api-gateway');
    const select = await screen.findByRole('combobox', { name: 'Deployment type' });
    expect(within(select).getAllByRole('option').map((o) => o.textContent)).toEqual(['All', 'Self-managed']);
    await user.selectOptions(select, 'self-managed');
    expect(screen.getByRole('table', { name: 'Gateways' })).toBeInTheDocument();
  });

  it('hides and shows optional columns from the column chooser', async () => {
    const { user } = renderApp('/gateways/api-gateway');
    const table = await screen.findByRole('table', { name: 'Gateways' });
    expect(within(table).getByRole('columnheader', { name: 'Labels' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Choose columns' }));
    await user.click(await screen.findByRole('menuitemcheckbox', { name: 'Labels' }));
    await user.keyboard('{Escape}');
    expect(within(screen.getByRole('table', { name: 'Gateways' })).queryByRole('columnheader', { name: 'Labels' })).toBeNull();
  });

  it('opens the detail from the name link and from the row menu', async () => {
    const { user, router } = renderApp('/gateways/api-gateway');
    await user.click(await screen.findByRole('link', { name: 'standalone-demo' }));
    expect(router.state.location.pathname).toBe('/gateways/api-gateway/standalone-demo');
    await router.navigate('/gateways/api-gateway');
    await user.click(await screen.findByRole('button', { name: 'Actions for standalone-demo' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Open Configuration' }));
    expect(router.state.location.pathname).toBe('/configuration');
  });

  it('keeps a table that scrolls in its own focusable region', async () => {
    renderApp('/gateways/api-gateway');
    expect(await screen.findByRole('region', { name: 'Gateways table' })).toHaveAttribute('tabindex', '0');
  });
});
