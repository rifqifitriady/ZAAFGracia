import { act, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { strings } from '../../i18n/strings';
import { navigation, plannedItems, isGroup } from '../../shell/nav';
import { renderApp } from '../../test/renderApp';

const GROUP = 'Gateways';
const CHILDREN = ['API Gateway', 'Event Gateway', 'AI Gateway', 'Networks'];

const nav = async () => screen.findByRole('navigation', { name: strings.nav.main });

describe('Gateways navigation group', () => {
  it('is a group (not a flat link) with the four sub-menus in the requested order', () => {
    const group = navigation.find((e) => isGroup(e) && e.label === GROUP);
    expect(group && isGroup(group) ? group.children.map((c) => c.label) : null).toEqual(CHILDREN);
    expect(navigation.some((e) => !isGroup(e) && e.label === GROUP)).toBe(false);
    expect(group && isGroup(group) ? group.children.map((c) => c.path) : null).toEqual([
      '/gateways/api-gateway',
      '/gateways/event-gateway',
      '/gateways/ai-gateway',
      '/gateways/networks',
    ]);
  });

  it('leaves the planned pages and the Reverse Proxy group as they were', () => {
    const rp = navigation.find((e) => isGroup(e) && e.label === 'Reverse Proxy & Ingress Controller');
    expect(rp && isGroup(rp) ? rp.children.length : 0).toBe(12);
    expect(plannedItems().length).toBe(14);
  });

  it('collapses at first on an unrelated page, and expands to the four links in order', async () => {
    const { user } = renderApp('/upstreams');
    const bar = await nav();
    const group = within(bar).getByRole('button', { name: GROUP });
    expect(group).toHaveAttribute('aria-expanded', 'false');
    expect(within(bar).queryByRole('link', { name: /^API Gateway/ })).toBeNull();
    await user.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'true');
    const panel = document.getElementById(group.getAttribute('aria-controls')!)!;
    expect(within(panel).getAllByRole('link').map((l) => l.textContent!.replace(/Sample$/, ''))).toEqual(CHILDREN);
  });

  it.each([
    ['/gateways/api-gateway', 'API Gateway'],
    ['/gateways/api-gateway/standalone-demo', 'API Gateway'],
    ['/gateways/event-gateway', 'Event Gateway'],
    ['/gateways/event-gateway/virtual-clusters/x', 'Event Gateway'],
    ['/gateways/ai-gateway', 'AI Gateway'],
    ['/gateways/ai-gateway/dashboard', 'AI Gateway'],
    ['/gateways/ai-gateway/consumption', 'AI Gateway'],
    ['/gateways/networks', 'Networks'],
  ])('opens the group and marks the item current at %s', async (path, label) => {
    renderApp(path);
    const bar = await nav();
    expect(within(bar).getByRole('button', { name: GROUP })).toHaveAttribute('aria-expanded', 'true');
    const current = within(bar).getAllByRole('link').filter((l) => l.getAttribute('aria-current') === 'page');
    expect(current.map((l) => l.textContent!.replace(/Sample$/, ''))).toEqual([label]);
  });

  it('opens the group for the old /gateways URL after the redirect', async () => {
    renderApp('/gateways');
    const bar = await nav();
    expect(within(bar).getByRole('button', { name: GROUP })).toHaveAttribute('aria-expanded', 'true');
    expect(await within(bar).findByRole('link', { name: /^API Gateway/ })).toHaveAttribute('aria-current', 'page');
  });

  it('expands when a link elsewhere navigates into it, and lets the user collapse it again', async () => {
    const { user, router } = renderApp('/upstreams');
    const bar = await nav();
    const group = within(bar).getByRole('button', { name: GROUP });
    await act(() => router.navigate('/gateways/networks'));
    expect(group).toHaveAttribute('aria-expanded', 'true');
    await user.click(group);
    expect(group).toHaveAttribute('aria-expanded', 'false');
    expect(within(bar).queryByRole('link', { name: /^Networks/ })).toBeNull();
  });

  it('tags the three sample-data items as Sample, and not API Gateway, nothing as Planned', async () => {
    renderApp('/gateways/api-gateway');
    const bar = await nav();
    const link = (name: RegExp) => within(bar).getByRole('link', { name });
    expect(link(/^API Gateway/)).not.toHaveTextContent('Sample');
    for (const name of [/^Event Gateway/, /^AI Gateway/, /^Networks/]) {
      expect(link(name)).toHaveTextContent('Sample');
      expect(link(name)).not.toHaveTextContent(/planned/i);
    }
  });

  it('toggles from the keyboard: focus the group button, Enter opens, Tab reaches the first sub-menu', async () => {
    const { user } = renderApp('/upstreams');
    const bar = await nav();
    const group = within(bar).getByRole('button', { name: GROUP });
    group.focus();
    await user.keyboard('{Enter}');
    expect(group).toHaveAttribute('aria-expanded', 'true');
    await user.tab();
    expect(within(bar).getByRole('link', { name: /^API Gateway/ })).toHaveFocus();
    await user.tab();
    expect(within(bar).getByRole('link', { name: /^Event Gateway/ })).toHaveFocus();
    group.focus();
    await user.keyboard(' ');
    expect(group).toHaveAttribute('aria-expanded', 'false');
  });

  it('exposes the group to assistive technology as a disclosure that controls its list', async () => {
    renderApp('/gateways/networks');
    const group = within(await nav()).getByRole('button', { name: GROUP });
    const panel = document.getElementById(group.getAttribute('aria-controls')!);
    expect(panel?.tagName).toBe('UL');
    expect(panel).not.toHaveAttribute('hidden');
  });
});

describe('every Gateways route renders', () => {
  it.each([
    ['/gateways/api-gateway', 'API Gateway'],
    ['/gateways/api-gateway/standalone-demo', 'standalone-demo'],
    ['/gateways/event-gateway', 'Event Gateway'],
    ['/gateways/event-gateway/virtual-clusters/019a5a05-7935-7240-85e2-e999fe66d066', 'example_virtual_cluster'],
    ['/gateways/ai-gateway', 'AI Gateway'],
    ['/gateways/ai-gateway/dashboard', 'AI Gateway'],
    ['/gateways/ai-gateway/consumption', 'AI Gateway'],
    ['/gateways/networks', 'Networks'],
  ])('%s has the heading %s', async (path, heading) => {
    renderApp(path);
    expect(await screen.findByRole('heading', { level: 1, name: heading })).toBeInTheDocument();
  });
});

describe('sample data pages are marked and offline', () => {
  const sample = [
    '/gateways/event-gateway',
    '/gateways/event-gateway/virtual-clusters/019a5a05-7935-7240-85e2-e999fe66d066',
    '/gateways/ai-gateway',
    '/gateways/ai-gateway/dashboard',
    '/gateways/ai-gateway/consumption',
    '/gateways/networks',
  ];

  it.each(sample)('%s shows the Sample data badge and the note', async (path) => {
    renderApp(path);
    const main = within(await screen.findByRole('main'));
    expect(await main.findByText('Sample data')).toBeInTheDocument();
    expect(main.getByRole('note')).toHaveTextContent(/has no backend in this product yet/);
  });

  it.each(['/gateways/api-gateway', '/gateways/api-gateway/standalone-demo'])('%s, the real page, is not marked as sample data', async (path) => {
    renderApp(path);
    await screen.findByRole('main');
    await screen.findAllByRole('heading', { level: 1 });
    expect(screen.queryByText('Sample data')).toBeNull();
  });

  it.each(sample)('%s makes no network request', async (path) => {
    const fetchSpy = vi.fn(async () => new Response('{}'));
    vi.stubGlobal('fetch', fetchSpy);
    try {
      const { user } = renderApp(path);
      await screen.findByRole('heading', { level: 1 });
      // Press every enabled button on the page that is not a navigation or a menu opener, then look again.
      const main = within(screen.getByRole('main'));
      for (const button of main.queryAllByRole('button')) {
        if (button.hasAttribute('aria-haspopup') || button.getAttribute('aria-expanded') !== null) continue;
        if (!(button as HTMLButtonElement).disabled) await user.click(button);
        const close = screen.queryByRole('button', { name: /^(Close|Cancel)$/ });
        if (close) await user.click(close);
      }
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
