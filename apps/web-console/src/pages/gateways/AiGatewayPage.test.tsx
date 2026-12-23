import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

const cards = () => within(screen.getByRole('list', { name: 'Models' })).getAllByRole('listitem');

describe('AI Gateway: models (sample data)', () => {
  it('says it is sample data, shows the three views with Models current, and what the page will do', async () => {
    renderApp('/gateways/ai-gateway');
    expect(await screen.findByRole('heading', { level: 1, name: 'AI Gateway' })).toBeInTheDocument();
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent('AI Gateway has no backend in this product yet');
    const views = screen.getByRole('navigation', { name: 'AI Gateway views' });
    expect(within(views).getAllByRole('link').map((l) => l.textContent)).toEqual(['Models', 'Dashboard', 'Consumption']);
    expect(within(views).getByRole('link', { name: 'Models' })).toHaveAttribute('aria-current', 'page');
    expect(screen.getByRole('region', { name: 'What this page will do' })).toBeInTheDocument();
  });

  it('shows how many models are listed and a card for each with its numbers', async () => {
    renderApp('/gateways/ai-gateway');
    const main = within(await screen.findByRole('main'));
    expect(await main.findByRole('status')).toHaveTextContent('Showing 24 models');
    expect(cards()).toHaveLength(24);
    const first = within(cards()[0]!);
    expect(first.getByRole('heading', { level: 2, name: 'Alpha' })).toBeInTheDocument();
    expect(first.getByText('alpha/model-large')).toBeInTheDocument();
    expect(first.getByText('Tokens').nextSibling).toHaveTextContent('1,842,000');
    expect(first.getByText('Error rate').nextSibling).toHaveTextContent('0.4%');
    expect(first.getByText('Average latency').nextSibling).toHaveTextContent('912.40ms');
    expect(first.getByText('3 agents are using this')).toBeInTheDocument();
    expect(first.getByText('ai-gateway-prod')).toBeInTheDocument();
  });

  it('says "1 agent is using this" in the singular', async () => {
    renderApp('/gateways/ai-gateway');
    await screen.findByRole('list', { name: 'Models' });
    expect(within(cards()[3]!).getByText('1 agent is using this')).toBeInTheDocument();
  });

  it('filters by provider or model name, and by gateway, with a live count', async () => {
    const { user } = renderApp('/gateways/ai-gateway');
    const filter = await screen.findByRole('searchbox', { name: 'Filter by provider or model name' });
    await user.type(filter, 'omega');
    expect(cards()).toHaveLength(4);
    expect(within(screen.getByRole('main')).getByRole('status')).toHaveTextContent('Showing 4 models');
    await user.selectOptions(screen.getByRole('combobox', { name: 'Gateway' }), 'gw-staging');
    expect(cards()).toHaveLength(1);
    expect(within(screen.getByRole('main')).getByRole('status')).toHaveTextContent('Showing 1 model');
    await user.clear(filter);
    await user.type(filter, 'zzz');
    expect(screen.queryByRole('list', { name: 'Models' })).toBeNull();
    expect(screen.getByText('No model matches the filter.')).toBeInTheDocument();
  });

  it('opens a preview from Expose model and from a card menu, and changes nothing', async () => {
    const { user } = renderApp('/gateways/ai-gateway');
    await user.click(await screen.findByRole('button', { name: 'Expose model' }));
    const dialog = await screen.findByRole('dialog', { name: 'Preview only' });
    expect(dialog).toHaveTextContent('Exposing a model is not available yet. Nothing was changed.');
    await user.click(within(dialog).getByRole('button', { name: 'Close' }));
    await user.click(screen.getByRole('button', { name: 'Actions for alpha/model-large' }));
    await user.click(await screen.findByRole('menuitem', { name: 'Remove model' }));
    const second = await screen.findByRole('dialog', { name: 'Preview only' });
    expect(second).toHaveTextContent('Removing a model');
    await user.click(within(second).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(cards()).toHaveLength(24));
  });
});

describe('AI Gateway: New gateway dialog (preview)', () => {
  it('offers the four deployment types, with tags, and a form that cannot create anything', async () => {
    const { user } = renderApp('/gateways/ai-gateway');
    await user.click(await screen.findByRole('button', { name: 'New gateway' }));
    const dialog = await screen.findByRole('dialog', { name: 'New gateway' });
    const group = within(dialog).getByRole('radiogroup', { name: 'Deployment type' });
    const radios = within(group).getAllByRole('radio');
    expect(radios.map((r) => r.closest('label')!.textContent)).toEqual([
      expect.stringContaining('Managed node'),
      expect.stringContaining('Standalone node'),
      expect.stringContaining('Event proxy'),
      expect.stringContaining('Hosted node'),
    ]);
    expect(radios[0]).toBeChecked();
    // The options that have no backend at all are marked as preview.
    expect(within(radios[0]!.closest('label')!).queryByText('Preview')).toBeNull();
    expect(within(radios[1]!.closest('label')!).queryByText('Preview')).toBeNull();
    expect(within(radios[2]!.closest('label')!).getByText('Preview')).toBeInTheDocument();
    expect(within(radios[3]!.closest('label')!).getByText('Preview')).toBeInTheDocument();
    await user.click(radios[3]!);
    expect(radios[3]).toBeChecked();
    expect(radios[0]).not.toBeChecked();

    const name = within(dialog).getByRole('textbox', { name: /Name/ });
    expect(name).toBeRequired();
    await user.type(name, 'my-gateway');
    expect(name).toHaveValue('my-gateway');
    await user.type(within(dialog).getByRole('textbox', { name: 'Description' }), 'for tests');

    const create = within(dialog).getByRole('button', { name: 'Create gateway' });
    expect(create).toBeDisabled();
    expect(create).toHaveAccessibleDescription('Preview only: AI Gateway has no backend yet, so nothing can be created.');
    expect(within(dialog).getByText(/Preview only: AI Gateway has no backend yet/)).toBeVisible();
  });

  it('hides Advanced settings until opened, then shows the labels field', async () => {
    const { user } = renderApp('/gateways/ai-gateway');
    await user.click(await screen.findByRole('button', { name: 'New gateway' }));
    const dialog = await screen.findByRole('dialog', { name: 'New gateway' });
    const toggle = within(dialog).getByRole('button', { name: 'Advanced settings' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(within(dialog).queryByRole('textbox', { name: 'Labels' })).toBeNull();
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(within(dialog).getByRole('textbox', { name: 'Labels' })).toBeVisible();
  });

  it('closes with Cancel and with Escape, returning focus to the button', async () => {
    const { user } = renderApp('/gateways/ai-gateway');
    const open = await screen.findByRole('button', { name: 'New gateway' });
    await user.click(open);
    await user.click(within(await screen.findByRole('dialog', { name: 'New gateway' })).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    await user.click(open);
    await screen.findByRole('dialog', { name: 'New gateway' });
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(open).toHaveFocus());
  });
});

describe('AI Gateway: dashboard (sample data)', () => {
  it('is marked as sample data and shows the seven tiles', async () => {
    renderApp('/gateways/ai-gateway/dashboard');
    expect(await screen.findByRole('heading', { level: 1, name: 'AI Gateway' })).toBeInTheDocument();
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    const views = screen.getByRole('navigation', { name: 'AI Gateway views' });
    expect(within(views).getByRole('link', { name: 'Dashboard' })).toHaveAttribute('aria-current', 'page');
    const tiles = [
      'Model usage count',
      'Provider usage count',
      'Status codes',
      'Security report',
      'Token usage by provider',
      'Consumer token usage',
      'Cost per consumer',
    ];
    for (const tile of tiles) expect(screen.getByRole('region', { name: tile })).toBeInTheDocument();
  });

  it('prints the values of each tile as text', async () => {
    renderApp('/gateways/ai-gateway/dashboard');
    const model = await screen.findByRole('region', { name: 'Model usage count' });
    expect(within(model).getByRole('list', { name: 'Model usage count' })).toHaveTextContent('model-large18');
    const cost = screen.getByRole('region', { name: 'Cost per consumer' });
    expect(cost).toHaveTextContent('$48.20');
    const codes = screen.getByRole('region', { name: 'Status codes' });
    expect(within(codes).getByRole('img', { name: /2xx 136 \(78%\)/ })).toBeInTheDocument();
    expect(within(codes).getByRole('img', { name: /4xx 29 \(17%\)/ })).toBeInTheDocument();
    expect(within(model).getByRole('list', { name: 'Model usage count' }).querySelectorAll('li')).toHaveLength(20);
  });

  it('changes the numbers with the time range', async () => {
    const { user } = renderApp('/gateways/ai-gateway/dashboard');
    const range = await screen.findByRole('combobox', { name: 'Time range' });
    expect(within(range).getAllByRole('option').map((o) => o.textContent)).toEqual(['Last hour', 'Last 24 hours', 'Last 7 days']);
    expect(range).toHaveValue('24h');
    await user.selectOptions(range, '7d');
    expect(within(screen.getByRole('region', { name: 'Model usage count' })).getByRole('list')).toHaveTextContent('model-large117');
    await user.selectOptions(range, '1h');
    expect(within(screen.getByRole('region', { name: 'Model usage count' })).getByRole('list')).toHaveTextContent('model-large1');
  });

  it('refresh says it reloaded sample data and fetched nothing', async () => {
    const { user } = renderApp('/gateways/ai-gateway/dashboard');
    await user.click(await screen.findByRole('button', { name: 'Refresh' }));
    expect(within(screen.getByRole('main')).getByRole('status')).toHaveTextContent('Sample data reloaded. Nothing was fetched.');
  });

  it('opens a preview from New tile', async () => {
    const { user } = renderApp('/gateways/ai-gateway/dashboard');
    await user.click(await screen.findByRole('button', { name: 'New tile' }));
    expect(await screen.findByRole('dialog', { name: 'Preview only' })).toHaveTextContent('Adding a tile is not available yet');
  });

  it('gives the token chart a data table', async () => {
    const { user } = renderApp('/gateways/ai-gateway/dashboard');
    const tile = await screen.findByRole('region', { name: 'Token usage by provider' });
    await user.click(within(tile).getByRole('button', { name: 'Show data table' }));
    expect(within(tile).getByRole('table', { name: 'Token usage by provider' })).toBeInTheDocument();
  });
});

describe('AI Gateway: consumption flow (sample data)', () => {
  it('is marked as sample data and says the view does not refresh', async () => {
    renderApp('/gateways/ai-gateway/consumption');
    expect(await screen.findByText('Last 30 days consumption')).toBeInTheDocument();
    expect(screen.getByText('Sample data')).toBeInTheDocument();
    expect(screen.getByText('Sample data: this view does not refresh.')).toBeInTheDocument();
    const views = screen.getByRole('navigation', { name: 'AI Gateway views' });
    expect(within(views).getByRole('link', { name: 'Consumption' })).toHaveAttribute('aria-current', 'page');
  });

  it('draws the flow with a text summary and each provider with its requests and latency', async () => {
    renderApp('/gateways/ai-gateway/consumption');
    const diagram = await screen.findByRole('region', { name: 'Consumption flow diagram' });
    expect(diagram).toHaveAttribute('tabindex', '0');
    expect(
      within(diagram).getByRole('img', { name: /^Flow from 20 agents to 9 providers, 18,667 requests in the last 30 days\./ }),
    ).toBeInTheDocument();
    expect(within(diagram).getByText('3,240 requests · 745.00ms avg latency')).toBeInTheDocument();
    expect(within(diagram).getByText('support-agent')).toBeInTheDocument();
    expect(within(diagram).getByText('admin-agent')).toBeInTheDocument();
    expect(within(diagram).getByText('0 requests · 0.00ms avg latency')).toBeInTheDocument();
    // One box per agent and per provider, and one line per connection that carried requests.
    const lines = diagram.querySelectorAll('path');
    expect(lines).toHaveLength(60);
    expect(diagram.querySelectorAll('rect')).toHaveLength(20 + 9);
  });

  it('offers every connection as a table', async () => {
    const { user } = renderApp('/gateways/ai-gateway/consumption');
    await user.click(await screen.findByRole('button', { name: 'Show data table' }));
    const table = screen.getByRole('table', { name: 'Requests from each agent to each provider' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Agent',
      'omega',
      'cobalt',
      'delta',
      'gamma',
      'epsilon',
      'zeta',
      'alpha',
      'sigma',
      'kappa',
      'Total',
    ]);
    const row = within(table).getByRole('row', { name: /support-agent/ });
    expect(within(row).getAllByRole('cell').map((c) => c.textContent)).toEqual(['1,240', '310', '0', '90', '0', '0', '150', '0', '0', '1,790']);
    expect(within(table).getAllByRole('row')).toHaveLength(1 + 20 + 1);
    const idle = within(table).getByRole('row', { name: /admin-agent/ });
    expect(within(idle).getAllByRole('cell').map((c) => c.textContent)).toEqual(Array(10).fill('0'));
    const total = within(table).getAllByRole('row').at(-1)!;
    expect(within(total).getAllByRole('cell').at(-1)).toHaveTextContent('18,667');
  });
});
