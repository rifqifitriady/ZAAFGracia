import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { fakeManagedApi } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { editReason, rootNavigation, setNavigation } from './managedNav';
import { isGroup } from '../shell/nav';

const flat = (role: Parameters<typeof setNavigation>[0]) =>
  setNavigation(role).flatMap((e) => (isGroup(e) ? e.children : [e]));

describe('setNavigation', () => {
  it('disables the editor families for a viewer with the role reason and enables them for an editor', () => {
    for (const path of ['/routes', '/upstreams', '/policies', '/reverse-proxy/entrypoints']) {
      expect(flat('viewer').find((i) => i.path === path)?.disabled).toBe('Requires editor role. Your role on this set: viewer.');
      expect(flat('editor').find((i) => i.path === path)?.disabled).toBeUndefined();
      expect(flat('admin').find((i) => i.path === path)?.disabled).toBeUndefined();
    }
    expect(editReason(null)).toBe('Requires editor role. Your role on this set: none.');
    expect(editReason('viewer')).toBe('Requires editor role. Your role on this set: viewer.');
    expect(editReason('editor')).toBeNull();
  });

  it('enables the traffic map for every role and keeps the rest', () => {
    for (const role of ['viewer', 'editor', 'publisher', 'admin'] as const) {
      expect(flat(role).find((i) => i.path === '/traffic')?.disabled).toBeUndefined();
    }
    const items = flat('admin');
    for (const path of ['/', '/configuration', '/activity', '/gateways/api-gateway', '/gateways/event-gateway', '/gateways/ai-gateway', '/gateways/networks']) {
      expect(items.find((i) => i.path === path)?.disabled).toBeUndefined();
    }
  });

  it('does not call Settings planned: it has a real page', () => {
    const settings = flat('viewer').find((i) => i.path === '/settings');
    expect(settings?.planned).toBeUndefined();
    expect(rootNavigation.map((e) => e.label)).toEqual(['Deployment sets', 'Activity', 'Settings']);
  });
});

describe('the managed sidebar', () => {
  it('shows disabled entries focusable, described by visible text, and never as a link or as planned', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({}, 'viewer'));
    const nav = await screen.findByRole('navigation', { name: 'Main navigation' });
    const routes = within(nav).getByRole('link', { name: /API Routes/ });
    expect(routes).toHaveAttribute('aria-disabled', 'true');
    expect(routes).toHaveAttribute('tabindex', '0');
    expect(routes).not.toHaveAttribute('href');
    expect(routes).toHaveAccessibleDescription('Requires editor role. Your role on this set: viewer.');
    expect(within(nav).getByRole('link', { name: 'Configuration' })).toHaveAttribute('href', '/sets/payments/configuration');
    // Plugins stays planned; the editor entries say permission, not planned.
    expect(within(nav).getAllByText('Planned').length).toBeGreaterThan(0);
    expect(within(routes).queryByText('Planned')).toBeNull();
  });
});
