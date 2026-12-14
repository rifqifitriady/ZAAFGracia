import { screen, within } from '@testing-library/react';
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
