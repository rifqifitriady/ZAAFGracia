import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { strings } from '../../i18n/strings';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { ListenersPage } from './ListenersPage';

describe('Listeners page', () => {
  it('is a real page in the Reverse Proxy group, no longer planned', async () => {
    const { user } = renderApp('/');
    const nav = await screen.findByRole('navigation', { name: strings.nav.main });
    await user.click(within(nav).getByRole('button', { name: 'Reverse Proxy & Ingress Controller' }));
    await user.click(within(nav).getByRole('link', { name: /^EntryPoints & Listeners/ }));
    expect(await screen.findByRole('heading', { level: 1, name: 'EntryPoints & Listeners' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 2, name: 'http' })).toBeInTheDocument();
  });

  it('shows one card per listener with its bind settings and client IP source', () => {
    const draft = loadExampleConfig();
    draft.spec.listeners.push({
      id: 'public',
      address: '0.0.0.0:8443',
      protocol: 'HTTPS',
      http2: true,
      tls: { certificate_file: '/etc/gateway/cert.pem', private_key_file: '/etc/gateway/key.pem' },
      client_ip: { trusted_proxies: ['10.0.0.0/8', '2001:db8:10::/48'], header: 'forwarded', max_hops: 2 },
    });
    renderWithDraft(<ListenersPage />, draft);
    const http = screen.getByRole('heading', { name: 'http' }).closest('li')!;
    expect(within(http).getByText('127.0.0.1:8080')).toBeInTheDocument();
    expect(within(http).getByText('Connection address')).toBeInTheDocument();
    const pub = screen.getByRole('heading', { name: 'public' }).closest('li')!;
    expect(within(pub).getByText('HTTPS')).toBeInTheDocument();
    expect(within(pub).getByText('Certificate and key files set')).toBeInTheDocument();
    expect(within(pub).getByText('From Forwarded via 2 trusted ranges, up to 2 hops')).toBeInTheDocument();
    expect(within(pub).getByRole('link', { name: 'Edit public' })).toHaveAttribute(
      'href',
      '/reverse-proxy/entrypoints/public/edit',
    );
  });

  it('says so when the draft has no listeners', () => {
    const draft = loadExampleConfig();
    draft.spec.listeners = [];
    renderWithDraft(<ListenersPage />, draft);
    expect(screen.getByText('No listeners in this draft.')).toBeInTheDocument();
    expect(screen.queryByRole('list')).toBeNull();
  });
});
