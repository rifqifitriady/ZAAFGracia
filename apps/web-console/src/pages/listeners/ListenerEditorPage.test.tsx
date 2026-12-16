import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

const clientIpFact = () =>
  within(screen.getByRole('heading', { name: 'http' }).closest('li')!)
    .getByText('Client IP')
    .closest('div')!
    .querySelector('dd')!.textContent;

describe('listener editor', () => {
  it('shows the bind settings read-only with the restart note', async () => {
    renderApp('/reverse-proxy/entrypoints/http/edit');
    expect(await screen.findByRole('heading', { level: 1, name: 'Edit listener http' })).toBeInTheDocument();
    expect(
      screen.getByText('Address, protocol, HTTP/2 and TLS need a restart; change them in the configuration file.'),
    ).toBeInTheDocument();
    expect(screen.getByText('127.0.0.1:8080')).toBeInTheDocument();
    expect(screen.queryByLabelText('Trusted proxies')).toBeNull();
  });

  it('writes client_ip when trust is turned on and removes it when turned off', async () => {
    const { user, router } = renderApp('/reverse-proxy/entrypoints/http/edit');
    await user.click(await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' }));
    const proxies = screen.getByLabelText('Trusted proxies');
    // An empty list is reported at once, as in every editor's edit mode.
    expect(proxies).toHaveAccessibleDescription(
      "Only connections from these ranges may report the client address. Forwarding headers from anyone else are removed. List only proxies that append to the header: a proxy that passes the client's header on lets the client choose its address. Add at least 1 item.",
    );
    await user.type(proxies, '10.0.0.0/8{Enter}2001:db8:10::/48');
    expect(proxies).toHaveAttribute('aria-invalid', 'false');
    const header = screen.getByLabelText('Header');
    expect(header).toHaveAccessibleDescription(
      "Pick the header your proxy rewrites. The client's copy of the other header gets through and is ignored here.",
    );
    await user.selectOptions(header, 'forwarded');
    const hops = screen.getByLabelText('Maximum hops');
    expect(hops).toHaveValue('1');
    expect(hops).toHaveAccessibleDescription(
      'How many proxies, besides the one connecting, a request may pass. If the chain cannot be read or is longer than this, the client is taken to be the connecting proxy and every IP access policy refuses it. Forwarded lines are read from the last line back.',
    );
    await user.clear(hops);
    await user.type(hops, '2');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints');
    expect(clientIpFact()).toBe('From Forwarded via 2 trusted ranges, up to 2 hops');

    await act(() => router.navigate('/reverse-proxy/entrypoints/http/edit'));
    const trust = await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' });
    expect(trust).toBeChecked();
    expect(screen.getByLabelText('Trusted proxies')).toHaveValue('10.0.0.0/8\n2001:db8:10::/48');
    await user.click(trust);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' });
    expect(clientIpFact()).toBe('Connection address');
  });

  it('shows a bad range with its line and allows saving; a bad hop count blocks saving', async () => {
    const { user, router } = renderApp('/reverse-proxy/entrypoints/http/edit');
    await user.click(await screen.findByRole('checkbox', { name: 'Trust forwarding headers from these proxies' }));
    const proxies = screen.getByLabelText('Trusted proxies');
    await user.type(proxies, '10.0.0.0/8{Enter}{Enter}proxy.internal');
    expect(proxies).toHaveAccessibleDescription(/Line 3: Must be an IPv4 or IPv6 address or CIDR range/);
    const hops = screen.getByLabelText('Maximum hops');
    await user.clear(hops);
    await user.type(hops, 'two');
    expect(hops).toHaveAccessibleDescription(/Maximum hops must be a whole number such as 2\./);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints/http/edit');
    expect(hops).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Maximum hops must be a whole number such as 2.');
    await user.clear(hops);
    await user.type(hops, '11');
    expect(hops).toHaveAccessibleDescription(/Value must be <= 10\./);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
  });

  it('returns to the list for a listener that is not in the draft', async () => {
    const { router } = renderApp('/reverse-proxy/entrypoints/nope/edit');
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/reverse-proxy/entrypoints');
  });
});
