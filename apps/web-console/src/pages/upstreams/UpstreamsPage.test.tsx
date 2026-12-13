import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { UpstreamsPage } from './UpstreamsPage';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

describe('Upstreams', () => {
  it('refuses to delete an upstream that a route uses and says which route', async () => {
    const { user } = renderApp('/upstreams');
    await user.click(await screen.findByRole('button', { name: 'Delete echo' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Cannot delete: used by echo-route. Change those routes first.');
    expect(screen.getByRole('heading', { name: 'echo' })).toBeInTheDocument();
  });

  it('renames an upstream and updates the route that references it', async () => {
    const { user } = renderApp('/upstreams/echo/edit');
    const id = await screen.findByLabelText('Upstream ID');
    await user.clear(id);
    await user.type(id, 'echo-v2');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'echo-v2' })).toBeInTheDocument();
    await user.click(screen.getByRole('link', { name: 'API Routes' }));
    const table = await screen.findByRole('table');
    expect(within(table).getByText('echo-v2')).toBeInTheDocument();
  });

  it('adds an endpoint and reports a missing address after saving is attempted', async () => {
    const { user } = renderApp('/upstreams/new');
    await user.type(await screen.findByLabelText('Upstream ID'), 'orders');
    await user.click(screen.getByRole('button', { name: 'Add endpoint' }));
    expect(screen.getByLabelText('Address 2')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'orders' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('structural issue');
  });
});

describe('upstream editor', () => {
  it('moves focus to the ID field and announces a blocked save with an empty ID', async () => {
    const { user, router } = renderApp('/upstreams/new');
    await user.click(await screen.findByRole('button', { name: 'Save to draft' }));
    const id = screen.getByLabelText('Upstream ID');
    expect(router.state.location.pathname).toBe('/upstreams/new');
    expect(id).toHaveFocus();
    expect(id).toHaveAttribute('aria-invalid', 'true');
    expect(formStatus()).toHaveTextContent('Not saved: Enter an upstream ID.');
    // Editing clears the announcement so keystrokes are never announced.
    await user.type(id, 'a');
    expect(formStatus()).toBeEmptyDOMElement();
  });

  it('focuses the ID field and announces when the ID is a duplicate', async () => {
    const { user, router } = renderApp('/upstreams/new');
    const id = await screen.findByLabelText('Upstream ID');
    await user.type(id, 'echo');
    expect(id).toHaveAccessibleDescription('Another upstream already uses this ID.');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/upstreams/new');
    expect(id).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Another upstream already uses this ID.');
  });

  it.each(['1.5', '2abc', '', ' ', '-1', '1e3'])(
    'rejects endpoint weight %j with a visible error and blocks saving',
    async (bad) => {
      const { user, router } = renderApp('/upstreams/echo/edit');
      const weight = await screen.findByLabelText('Weight 1');
      await user.clear(weight);
      if (bad !== '') await user.type(weight, bad);
      expect(weight).toHaveAttribute('aria-invalid', 'true');
      expect(weight).toHaveAccessibleDescription('Weight must be a whole number such as 1 or 10.');
      await user.click(screen.getByRole('button', { name: 'Save to draft' }));
      expect(router.state.location.pathname).toBe('/upstreams/echo/edit');
      expect(weight).toHaveFocus();
      expect(formStatus()).toHaveTextContent('Not saved: Weight must be a whole number');
    },
  );

  it('focuses the first invalid weight when a later endpoint has the bad number', async () => {
    const { user } = renderApp('/upstreams/echo/edit');
    await screen.findByLabelText('Weight 1');
    await user.click(screen.getByRole('button', { name: 'Add endpoint' }));
    const second = screen.getByLabelText('Weight 2');
    await user.clear(second);
    await user.type(second, '2.5');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(second).toHaveFocus();
    expect(screen.getByLabelText('Weight 1')).toHaveAttribute('aria-invalid', 'false');
  });

  it('accepts a whole-number weight and saves it', async () => {
    const { user, router } = renderApp('/upstreams/echo/edit');
    const weight = await screen.findByLabelText('Weight 1');
    await user.clear(weight);
    await user.type(weight, '3');
    expect(weight).toHaveAttribute('aria-invalid', 'false');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'echo' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/upstreams');
    expect(screen.getByText(/\(w3\)/)).toBeInTheDocument();
  });

  it('remounts the form when the upstream changes without leaving the editor', async () => {
    const { user, router } = renderApp('/upstreams/new');
    await user.type(await screen.findByLabelText('Upstream ID'), 'orders');
    await user.type(screen.getByLabelText('Address 1'), '127.0.0.1:9100');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: 'orders' });

    await act(() => router.navigate('/upstreams/echo/edit'));
    expect(await screen.findByLabelText('Upstream ID')).toHaveValue('echo');
    await act(() => router.navigate('/upstreams/orders/edit'));
    expect(await screen.findByLabelText('Upstream ID')).toHaveValue('orders');
    expect(screen.getByLabelText('Address 1')).toHaveValue('127.0.0.1:9100');
  });
});

describe('Upstreams filter', () => {
  it('counts and filters upstreams by whether a route uses them', async () => {
    const draft = loadExampleConfig();
    draft.spec.backends.push({ ...structuredClone(draft.spec.backends[0]!), id: 'spare' });
    const { user } = renderWithDraft(<UpstreamsPage />, draft);
    expect(screen.getByRole('radio', { name: 'All 2' })).toBeChecked();
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['echo', 'spare']);

    await user.click(screen.getByRole('radio', { name: 'Unused 1' }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['spare']);
    await user.click(screen.getByRole('radio', { name: 'In use 1' }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['echo']);
  });

  it('says so when no upstream matches, without an empty list', async () => {
    const { user } = renderWithDraft(<UpstreamsPage />, loadExampleConfig());
    await user.click(screen.getByRole('radio', { name: 'Unused 0' }));
    expect(screen.getByText('No upstreams match this filter.')).toBeInTheDocument();
    expect(screen.queryByRole('list')).toBeNull();
  });
});
