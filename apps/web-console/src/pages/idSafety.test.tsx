import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { draftResponse, fakeApi } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

const editors = [
  { name: 'route', path: '/routes/new', label: 'Route ID', stay: '/routes/new' },
  { name: 'upstream', path: '/upstreams/new', label: 'Upstream ID', stay: '/upstreams/new' },
  { name: 'policy', path: '/policies/new/jwt', label: 'Policy ID', stay: '/policies/new/jwt' },
] as const;

describe.each(editors)('$name editor: reserved ID', ({ path, label, stay }) => {
  it.each(['new', 'New'])('blocks saving the ID %j with a focused field and a "Not saved" message', async (value) => {
    const { user, router } = renderApp(path);
    const id = await screen.findByLabelText(label);
    await user.type(id, value);
    expect(id).toHaveAccessibleDescription(/reserved/);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe(stay);
    expect(id).toHaveFocus();
    expect(formStatus()).toHaveTextContent(/^Not saved: The ID "new" is reserved/);
  });
});

describe('IDs with URL metacharacters stay reachable', () => {
  it('opens and edits a route whose ID contains a slash', async () => {
    const { user, router } = renderApp('/routes/new');
    await user.type(await screen.findByLabelText('Route ID'), 'orders/v1');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    const inspector = await screen.findByRole('complementary', { name: 'orders/v1' });
    expect(router.state.location.pathname).toBe('/routes/orders%2Fv1');
    await user.click(within(inspector).getByRole('link', { name: 'Edit route' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit route orders/v1' })).toBeInTheDocument();
    expect(screen.getByLabelText('Route ID')).toHaveValue('orders/v1');
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(await screen.findByRole('link', { name: 'API Routes' }));
    await user.click((await screen.findAllByRole('link', { name: 'orders/v1' }))[0]!);
    expect(await screen.findByRole('complementary', { name: 'orders/v1' })).toBeInTheDocument();
  });

  it('opens a route whose ID contains ? # and %', async () => {
    const { user } = renderApp('/routes/new');
    await user.type(await screen.findByLabelText('Route ID'), 'a?b#c%d');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('complementary', { name: 'a?b#c%d' })).toBeInTheDocument();
  });

  it('edits an upstream whose ID contains a slash from the list', async () => {
    const { user } = renderApp('/upstreams/new');
    await user.type(await screen.findByLabelText('Upstream ID'), 'up/1');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await user.click(await screen.findByRole('link', { name: 'Edit up/1' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit upstream up/1' })).toBeInTheDocument();
    expect(screen.getByLabelText('Upstream ID')).toHaveValue('up/1');
  });

  it('edits a policy whose ID contains ? and # from the list', async () => {
    const { user } = renderApp('/policies/new/jwt');
    await user.type(await screen.findByLabelText('Policy ID'), 'p?1#x');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await user.click(await screen.findByRole('link', { name: 'Edit p?1#x' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit policy p?1#x' })).toBeInTheDocument();
    expect(screen.getByLabelText('Policy ID')).toHaveValue('p?1#x');
  });
});

describe('listener URLs', () => {
  it('opens the editor of a listener whose ID contains a slash, and saves it', async () => {
    const api = fakeApi();
    const odd = draftResponse(1);
    odd.draft.spec.listeners[0]!.id = 'edge/1';
    odd.draft.spec.routes[0]!.listener_id = 'edge/1';
    api.getDraft.mockResolvedValue(odd);
    const { user, router } = renderApp('/reverse-proxy/entrypoints', api);
    await user.click(await screen.findByRole('link', { name: 'Edit edge/1' }));
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints/edge%2F1/edit');
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit listener edge/1' })).toBeInTheDocument();
    await user.click(screen.getByRole('checkbox', { name: 'Trust forwarding headers from these proxies' }));
    await user.type(screen.getByLabelText('Trusted proxies'), '10.0.0.0/8');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByText('From X-Forwarded-For via 1 trusted range, up to 1 hop')).toBeInTheDocument();
  });

  it('blocks saving a listener that a reset removed instead of navigating', async () => {
    const api = fakeApi();
    const renamed = draftResponse(1);
    renamed.draft.spec.listeners[0]!.id = 'edge';
    renamed.draft.spec.routes[0]!.listener_id = 'edge';
    api.getDraft.mockResolvedValue(renamed);
    const { user, router } = renderApp('/reverse-proxy/entrypoints/edge/edit', api);
    const trust = await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' });
    await user.click(screen.getByRole('button', { name: 'Reset to base file' }));
    await user.click(await screen.findByRole('button', { name: 'Reset draft' }));
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints/edge/edit');
    expect(trust).toHaveFocus();
    expect(formStatus()).toHaveTextContent(/^Not saved: This listener is no longer in the draft/);
  });
});

describe('Reset while an editor is open', () => {
  const editorsWithItem = [
    { name: 'route', create: '/routes/new', label: 'Route ID', id: 'orders', edit: '/routes/orders/edit', stay: '/routes/orders/edit' },
    { name: 'upstream', create: '/upstreams/new', label: 'Upstream ID', id: 'orders', edit: '/upstreams/orders/edit', stay: '/upstreams/orders/edit' },
    { name: 'policy', create: '/policies/new/jwt', label: 'Policy ID', id: 'orders', edit: '/policies/orders/edit', stay: '/policies/orders/edit' },
  ];

  it.each(editorsWithItem)('blocks saving a $name that the reset removed instead of navigating', async (e) => {
    const { user, router } = renderApp(e.create);
    await user.type(await screen.findByLabelText(e.label), e.id);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: e.id });
    await act(() => router.navigate(e.edit));
    const id = await screen.findByLabelText(e.label);
    expect(router.state.location.pathname).toBe(e.stay);

    await user.click(screen.getByRole('button', { name: 'Reset to example' }));
    await user.click(await screen.findByRole('button', { name: 'Reset draft' }));

    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe(e.stay);
    expect(id).toHaveFocus();
    expect(formStatus()).toHaveTextContent(/^Not saved: .* no longer in the draft/);
  });
});
