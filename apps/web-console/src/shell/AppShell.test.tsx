import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { strings } from '../i18n/strings';
import { renderApp } from '../test/renderApp';
import { navigation, plannedItems } from './nav';

describe('app shell', () => {
  it('shows the workspace context and honest status badges', async () => {
    renderApp('/');
    expect(await screen.findByText('Example workspace · source: file · not connected')).toBeInTheDocument();
    expect(screen.getByText('Configuration example')).toBeInTheDocument();
    expect(screen.getByText('Not connected')).toBeInTheDocument();
    expect(screen.getByText('Draft matches example')).toBeInTheDocument();
  });

  it('says the example workspace is not signed in, with no user menu', async () => {
    renderApp('/');
    expect(await screen.findByText('Example workspace · not signed in')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Signed in as/ })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Log out' })).toBeNull();
  });

  it('renders Validate, Explain and Apply disabled with a written reason', async () => {
    renderApp('/');
    for (const [name, reason] of [
      ['Validate', 'Requires local console (U2)'],
      ['Explain', 'Requires local console (U2)'],
      ['Apply', 'Requires runtime apply (U3)'],
    ] as const) {
      const button = await screen.findByRole('button', { name });
      expect(button).toBeDisabled();
      expect(button).toHaveAccessibleDescription(reason);
    }
  });

  it('announces the structure-only schema check result', async () => {
    renderApp('/');
    const status = await screen.findByRole('status');
    expect(status).toHaveTextContent('Schema check — structure only');
    expect(status).toHaveTextContent('No structural issues');
  });

  it('lists every navigation entry including the Reverse Proxy & Ingress Controller group', async () => {
    const { user } = renderApp('/');
    const nav = await screen.findByRole('navigation', { name: strings.nav.main });
    for (const entry of navigation) {
      if ('children' in entry) continue;
      expect(within(nav).getByRole('link', { name: new RegExp(`^${entry.label}`) })).toBeInTheDocument();
    }
    const group = within(nav).getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
    expect(group).toHaveAttribute('aria-expanded', 'false');
    await user.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'true');
    expect(within(nav).getByRole('link', { name: /^Diagnostics & Topology/ })).toBeInTheDocument();
  });

  it('has twelve Reverse Proxy children and thirteen planned pages', () => {
    const group = navigation.find((e) => 'children' in e);
    expect(group && 'children' in group ? group.children.length : 0).toBe(12);
    // EntryPoints & Listeners became a real page in E1a.
    expect(plannedItems().length).toBe(13);
    expect(plannedItems().map((item) => item.path)).not.toContain('/reverse-proxy/entrypoints');
  });

  it('renders a planned page with no actions and its prerequisites', async () => {
    renderApp('/reverse-proxy/tcp-udp-routers');
    expect(await screen.findByRole('heading', { level: 1, name: 'TCP & UDP Routers' })).toBeInTheDocument();
    expect(screen.getByText('R6 L4 profile; FR-76, FR-77.')).toBeInTheDocument();
    const main = screen.getByRole('main');
    expect(within(main).queryByRole('button')).toBeNull();
    // The group is expanded and the child marked current when a child page is open.
    expect(screen.getByRole('link', { name: /^TCP & UDP Routers/ })).toHaveAttribute('aria-current', 'page');
  });

  it('lets the user collapse the group while a child route is active', async () => {
    const { user } = renderApp('/reverse-proxy/tcp-udp-routers');
    const nav = await screen.findByRole('navigation', { name: strings.nav.main });
    const group = within(nav).getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
    expect(group).toHaveAttribute('aria-expanded', 'true');
    await user.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'false');
    expect(within(nav).queryByRole('link', { name: /^TCP & UDP Routers/ })).toBeNull();
    await user.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'true');
    expect(within(nav).getByRole('link', { name: /^TCP & UDP Routers/ })).toBeInTheDocument();
  });

  it('expands the group when navigating into a child route', async () => {
    const { router } = renderApp('/upstreams');
    const nav = await screen.findByRole('navigation', { name: strings.nav.main });
    const group = within(nav).getByRole('button', { name: 'Reverse Proxy & Ingress Controller' });
    expect(group).toHaveAttribute('aria-expanded', 'false');
    await act(() => router.navigate('/reverse-proxy/tcp-udp-routers'));
    expect(group).toHaveAttribute('aria-expanded', 'true');
    expect(within(nav).getByRole('link', { name: /^TCP & UDP Routers/ })).toBeInTheDocument();
  });

  it('finds a policy from the top bar and opens it with the keyboard', async () => {
    const { user } = renderApp('/');
    const find = await screen.findByRole('combobox', { name: 'Find in draft' });
    await user.type(find, 'ip-l');
    const option = await screen.findByRole('option', { name: /ip-limit/ });
    expect(option).toHaveTextContent('Policy');
    await user.keyboard('{ArrowDown}{Enter}');
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit policy ip-limit' })).toBeInTheDocument();
    expect(find).toHaveValue('');
  });

  it('opens a route picked with the pointer', async () => {
    const { user } = renderApp('/');
    await user.type(await screen.findByRole('combobox', { name: 'Find in draft' }), 'api.local');
    await user.click(await screen.findByRole('option', { name: /echo-route/ }));
    expect(await screen.findByRole('complementary', { name: 'echo-route' })).toBeInTheDocument();
  });

  it('says so when nothing in the draft matches', async () => {
    const { user } = renderApp('/');
    await user.type(await screen.findByRole('combobox', { name: 'Find in draft' }), 'no-such-thing');
    expect(await screen.findByText('Nothing in the draft matches')).toBeInTheDocument();
  });

  it('marks the active top-level item', async () => {
    renderApp('/upstreams');
    expect(await screen.findByRole('link', { name: 'Upstreams' })).toHaveAttribute('aria-current', 'page');
  });
});
