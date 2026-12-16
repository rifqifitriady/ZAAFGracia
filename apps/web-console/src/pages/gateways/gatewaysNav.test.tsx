import { act, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { strings } from '../../i18n/strings';
import { navigation, plannedItems, isGroup } from '../../shell/nav';
import { fakeApi } from '../../test/fakeApi';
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

  it('has no planned child: every Gateways page is built (sample pages are tagged Sample instead)', () => {
    const group = navigation.find((e) => isGroup(e) && e.label === GROUP);
    const children = group && isGroup(group) ? group.children : [];
    expect(children).toHaveLength(CHILDREN.length);
    expect(children.some((c) => c.planned)).toBe(false);
    expect(plannedItems().some((c) => c.path.startsWith('/gateways'))).toBe(false);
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
    ['/gateways/event-gateway/virtual-clusters/5b8e2f14-3c70-4d96-8a1e-c4f7d02a9b35', 'sample_virtual_cluster'],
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
    '/gateways/event-gateway/virtual-clusters/5b8e2f14-3c70-4d96-8a1e-c4f7d02a9b35',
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

  it.each(sample)('%s makes no network request, even when every control is pressed', async (path) => {
    const fetchSpy = vi.fn(async () => new Response('{}'));
    const xhrOpen = vi.fn();
    class SpyXhr {
      open = xhrOpen;
      send = vi.fn();
      setRequestHeader = vi.fn();
      addEventListener = vi.fn();
    }
    vi.stubGlobal('fetch', fetchSpy);
    vi.stubGlobal('XMLHttpRequest', SpyXhr);
    try {
      const api = fakeApi();
      const { user } = renderApp(path, api);
      await screen.findByRole('heading', { level: 1 });
      // Let the shell finish its own start-up calls; only what the page does after this point counts.
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 50));
      });
      const calls = () => Object.values(api).reduce((n, method) => n + (vi.isMockFunction(method) ? method.mock.calls.length : 0), 0);
      const before = calls();
      const fetchBefore = fetchSpy.mock.calls.length;

      const dismiss = async () => {
        for (let guard = 0; guard < 3; guard += 1) {
          const dialog = screen.queryByRole('dialog');
          if (!dialog) return;
          const close = within(dialog).queryByRole('button', { name: /^(Close|Cancel)$/ });
          if (close) await user.click(close);
          else await user.keyboard('{Escape}');
          await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
        }
      };
      // Menu entries are menuitem, or menuitemcheckbox in the column chooser.
      const menuItems = () =>
        waitFor(() => {
          const found = Array.from(document.querySelectorAll<HTMLElement>('[role^="menuitem"]'));
          expect(found.length).toBeGreaterThan(0);
          return found;
        });
      const mainButtons = () => within(screen.getByRole('main')).queryAllByRole('button');
      const total = mainButtons().length;
      for (let index = 0; index < total; index += 1) {
        const button = mainButtons()[index];
        if (!button || (button as HTMLButtonElement).disabled) continue;
        if (button.hasAttribute('aria-haspopup')) {
          // Open the menu once to count its items, then press each one in turn.
          await user.click(button);
          const items = await menuItems();
          await user.keyboard('{Escape}');
          for (let item = 0; item < items.length; item += 1) {
            await user.click(mainButtons()[index]!);
            await user.click((await menuItems())[item]!);
            await user.keyboard('{Escape}');
            await dismiss();
          }
        } else {
          await user.click(button);
          await dismiss();
        }
      }
      expect(calls()).toBe(before);
      expect(fetchSpy.mock.calls.length).toBe(fetchBefore);
      expect(xhrOpen).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
