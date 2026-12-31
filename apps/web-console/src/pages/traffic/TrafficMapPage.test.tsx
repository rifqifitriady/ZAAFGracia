import { readFileSync } from 'node:fs';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { loadDemoConfig } from '../../draft/demo';
import { useDraft } from '../../draft/DraftProvider';
import type { DraftAction } from '../../draft/reducer';
import { loadExampleConfig } from '../../draft/example';
import { RuntimeProvider } from '../../local/Runtime';
import { fakeApi, liveTraffic } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { trafficFixture } from '../../traffic/fixture';
import type { TrafficFeed } from '../../traffic/topology';
import TrafficMapPage from './TrafficMapPage';

/** Renders nothing; hands the draft's dispatch to the test so it can change the draft while the pointer stays put. */
function DraftHandle({ onReady }: { onReady: (dispatch: (action: DraftAction) => void) => void }) {
  onReady(useDraft().dispatch);
  return null;
}

const NOTICE = 'Live traffic appears when the console is connected to a running gateway with telemetry (V7 + U3)';

describe('Traffic map', () => {
  it('is in the navigation and the overview links to it', async () => {
    const { user } = renderApp('/');
    await user.click(await screen.findByRole('link', { name: 'Open the traffic map' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Traffic map' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Traffic map' })).toHaveAttribute('aria-current', 'page');
  });

  it('says live traffic is not available and draws no numbers without a feed', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    expect(screen.getByRole('note')).toHaveTextContent(NOTICE);
    expect(screen.queryByText(/req\/s|errors|p95/)).toBeNull();
  });

  it('writes the feed’s numbers on the edges and drops the notice when a feed is given', () => {
    const feed: TrafficFeed = {
      observedAt: '2026-12-13T12:00:00Z',
      windowSeconds: 60,
      routes: { orders: { requestsPerSecond: 120, errorRate: 0.02, p95LatencyMs: 41 } },
      backends: { web: { requestsPerSecond: 90 } },
    };
    renderWithDraft(<TrafficMapPage feed={feed} />, trafficFixture());
    expect(screen.queryByText(NOTICE)).toBeNull();
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).getByText('120 req/s · 2% errors · p95 41 ms')).toBeInTheDocument();
    expect(within(diagram).getAllByText('90 req/s')).toHaveLength(2);
  });

  it('draws the running gateway’s numbers in local mode and repeats them in the list', async () => {
    // Local mode's draft is the example: route echo-route sends to upstream echo.
    const api = fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) });
    renderApp('/traffic', api);
    const diagram = await screen.findByRole('region', { name: 'Traffic map diagram' });
    expect(await within(diagram).findByText('20 req/s · 4% errors · 6% 4xx · p95 19.4 ms')).toBeInTheDocument();
    expect(within(diagram).getByText('19.2 req/s · 2% errors · 5% 4xx · 10% upstream failures · p95 9.7 ms')).toBeInTheDocument();
    expect(api.getTraffic).toHaveBeenLastCalledWith('5m');
    expect(screen.queryByText(NOTICE)).toBeNull();
    expect(screen.getByText('Live · last 5 min')).toBeInTheDocument();
    const list = screen.getByRole('region', { name: 'Topology' });
    const row = list.querySelector('tr[data-route="echo-route"] td[data-label="Live"]')!;
    expect(row).toHaveTextContent('20 req/s');
    expect(row).toHaveTextContent('4% 5xx');
    expect(row).toHaveTextContent('p95 19.4 ms');
    expect(within(list).getByText('Live: 19.2 req/s · 2% errors · 5% 4xx · 10% upstream failures · p95 9.7 ms')).toBeInTheDocument();
  });

  it('keeps the notice in local mode and says why live traffic is missing', async () => {
    renderApp('/traffic', fakeApi());
    expect(await screen.findByText('Traffic needs telemetry.metrics_address in the configuration the gateway runs.')).toBeInTheDocument();
    expect(screen.getByRole('note')).toHaveTextContent(NOTICE);
    expect(screen.queryByText(/req\/s/)).toBeNull();
  });

  it('links routes to the inspector and upstreams to the editor, skipping a missing upstream', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).getByRole('link', { name: 'Route orders' })).toHaveAttribute('href', '/routes/orders');
    expect(within(diagram).getByRole('link', { name: 'Service grpc-orders' })).toHaveAttribute('href', '/upstreams/grpc-orders/edit');
    expect(within(diagram).queryByRole('link', { name: 'Service ghost' })).toBeNull();
    expect(within(diagram).getByText('Not in the draft')).toBeInTheDocument();
  });

  it('labels the listener group boxes on the map', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).getByText('HTTPS')).toBeInTheDocument();
    expect(within(diagram).getByText('gRPC / HTTP/2')).toBeInTheDocument();
    expect(within(diagram).queryByText('HTTP')).toBeNull();
  });

  it('gives the same topology as a table', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    const list = screen.getByRole('region', { name: 'Topology' });
    expect(within(list).getByText('gRPC, WebSocket, SSE')).toBeInTheDocument();
    expect(within(list).getByTitle('JWT: login')).toBeInTheDocument();
    expect(within(list).getByTitle('Lua: add-header')).toBeInTheDocument();
    expect(within(list).getByText('Unknown listener gone')).toBeInTheDocument();
    expect(within(within(list).getByRole('table')).getByRole('link', { name: 'legacy' })).toHaveAttribute('href', '/routes/legacy');
    expect(within(list).getByText('Not used by any route')).toBeInTheDocument();
  });

  it('names Lua and Python plugins in the pipeline chips', () => {
    const draft = loadDemoConfig();
    renderWithDraft(<TrafficMapPage />, draft);
    const list = screen.getByRole('region', { name: 'Topology' });
    expect(within(list).getByTitle('Python: py-tier')).toBeInTheDocument();
    // Five steps (JWT, client certificate, rate limit, Lua, Python): three chips and "+2", whose tooltip names the rest.
    expect(within(list).getByTitle('Lua: lua-partner-tag; Python: py-partner-tier')).toHaveTextContent('+2');
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).getAllByText('Python').length).toBeGreaterThanOrEqual(2);
    // A route node holds few chips; the authentication steps now take their room and a long pipeline folds into "+N".
    expect(within(diagram).getAllByText('Lua').length).toBeGreaterThanOrEqual(2);
  });

  it.each([
    ['api_key', 'API key'],
    ['introspection', 'Introspection'],
    ['client_cert', 'Client certificate'],
  ] as const)('draws a chip in the diagram for a %s policy', (kind, label) => {
    const draft = trafficFixture();
    draft.spec.policies.push(
      kind === 'api_key'
        ? { id: 'auth', kind, credential_set: 'partner-keys' }
        : kind === 'client_cert'
          ? { id: 'auth', kind, mappings: [{ san_dns: 'client.example.org', consumer: 'acme' }] }
          : {
              id: 'auth',
              kind,
              endpoint: 'https://idp.example.org/introspect',
              issuer: 'https://idp.example.org/',
              audience: 'orders',
              client_auth: { type: 'bearer', token_ref: 'introspection-token' },
            },
    );
    draft.spec.routes.find((r) => r.id === 'site')!.policy_ids = ['auth'];
    renderWithDraft(<TrafficMapPage />, draft);
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).getByText(label)).toBeInTheDocument();
    expect(within(screen.getByRole('region', { name: 'Topology' })).getByTitle(`${label}: auth`)).toBeInTheDocument();
  });

  it('draws the demonstration configuration: every route and upstream with a link, every listener in the list', () => {
    const draft = loadDemoConfig();
    renderWithDraft(<TrafficMapPage />, draft);
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    for (const route of draft.spec.routes) {
      expect(within(diagram).getByRole('link', { name: `Route ${route.id}` })).toHaveAttribute('href', `/routes/${route.id}`);
    }
    for (const backend of draft.spec.backends) {
      expect(within(diagram).getByRole('link', { name: `Service ${backend.id}` })).toHaveAttribute('href', `/upstreams/${backend.id}/edit`);
    }
    const list = screen.getByRole('region', { name: 'Topology' });
    for (const listener of draft.spec.listeners) expect(within(list).getAllByText(listener.id).length).toBeGreaterThanOrEqual(1);
    expect(within(list).getAllByText('Not used by any route')).toHaveLength(1);
    expect(diagram).toHaveAttribute('tabindex', '0');
  });

  it('keeps planned capabilities out of the diagram, in a collapsed legend', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    const legend = screen.getByText('Planned capabilities').closest('details')!;
    expect(legend).not.toHaveAttribute('open');
    expect(within(legend).getByText('HTTP/3 (QUIC)')).toBeInTheDocument();
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).queryByText(/HTTP\/3|ACME|OpenTelemetry|Canary|discovery/)).toBeNull();
  });

  it('says there is nothing to draw for a draft without listeners and routes', () => {
    const draft = loadExampleConfig();
    draft.spec.listeners = [];
    draft.spec.routes = [];
    renderWithDraft(<TrafficMapPage />, draft);
    expect(screen.getByText('The draft has no listeners or routes yet, so there is nothing to draw.')).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Traffic map diagram' })).toBeNull();
  });

  describe('zoom', () => {
    const level = () => screen.getByRole('group', { name: 'Zoom' }).querySelector('span[aria-hidden="true"]')!.textContent;

    it('zooms in and out in steps, stops at the limits without dropping focus, and resets', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      const zoomIn = screen.getByRole('button', { name: 'Zoom in' });
      const zoomOut = screen.getByRole('button', { name: 'Zoom out' });
      const reset = screen.getByRole('button', { name: 'Reset zoom' });
      expect(level()).toBe('100%');
      expect(reset).toHaveAttribute('aria-disabled', 'true');
      await user.click(zoomIn);
      expect(level()).toBe('125%');
      for (let i = 0; i < 10; i++) await user.click(zoomIn);
      expect(level()).toBe('250%');
      expect(zoomIn).toHaveAttribute('aria-disabled', 'true');
      expect(zoomIn).toHaveFocus();
      await user.click(reset);
      expect(level()).toBe('100%');
      for (let i = 0; i < 4; i++) await user.click(zoomOut);
      expect(level()).toBe('50%');
      expect(zoomOut).toHaveAttribute('aria-disabled', 'true');
    });

    it('answers +, - and 0 while the map has focus, and announces the settled level politely', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      screen.getByRole('region', { name: 'Traffic map diagram' }).focus();
      await user.keyboard('++');
      expect(level()).toBe('150%');
      const status = within(screen.getByRole('group', { name: 'Zoom' })).getByRole('status');
      await waitFor(() => expect(status).toHaveTextContent('Zoom 150%'));
      await user.keyboard('-');
      expect(level()).toBe('125%');
      await user.keyboard('0');
      expect(level()).toBe('100%');
      await waitFor(() => expect(status).toHaveTextContent('Zoom 100%'));
    });

    it('re-centres on 0 even at 100%, and leaves no pending re-centre behind to jump the map later', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
      diagram.focus();
      expect(level()).toBe('100%');
      diagram.scrollLeft = 40;
      diagram.scrollTop = 1;
      await user.keyboard('0');
      expect(level()).toBe('100%');
      expect(diagram.scrollLeft).toBe(0);
      expect(diagram.scrollTop).toBe(0); // jsdom has no layout, so the centred position is 0 here
      // The next zoom must not re-centre because of that earlier key press.
      diagram.scrollLeft = 40;
      await user.keyboard('+');
      expect(level()).toBe('125%');
      expect(diagram.scrollLeft).toBe(40);
    });

    it('keeps Tab moving: from the map region to its nodes, then on to the zoom buttons', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
      diagram.focus();
      await user.tab();
      expect(diagram).toContainElement(document.activeElement as HTMLElement);
      const links = within(diagram).getAllByRole('link');
      for (let i = 1; i < links.length; i++) await user.tab();
      await user.tab();
      expect(screen.getByRole('button', { name: 'Zoom out' })).toHaveFocus();
    });
  });

  describe('motion on live edges (WCAG 2.2.2)', () => {
    const css = readFileSync('src/pages/traffic/TrafficMap.module.css', 'utf8');
    const rule = (selector: string) => {
      const found = css.match(new RegExp(`${selector.replace(/[.()[\]]/g, '\\$&')}\\s*\\{([^}]*)\\}`));
      return found?.[1] ?? '';
    };

    it('marks only edges with live numbers, and none in example mode', async () => {
      const { container } = renderWithDraft(<TrafficMapPage />, loadExampleConfig());
      expect(container.querySelectorAll('path.live')).toHaveLength(0);
      const api = fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) });
      const live = renderApp('/traffic', api);
      await screen.findByText('Live · last 5 min');
      expect(live.container.querySelectorAll('path.live').length).toBeGreaterThan(0);
    });

    it('never animates forever: a bounded run, and none with reduced motion', () => {
      const live = rule('.live');
      expect(live).toMatch(/animation:/);
      expect(live).not.toMatch(/infinite/);
      const run = live.match(/animation:\s*\w+\s+([\d.]+)s\s+linear\s+(\d+)\s*;/);
      expect(run).not.toBeNull();
      expect(Number(run![1]) * Number(run![2])).toBeLessThanOrEqual(5);
      expect(css).toMatch(/@media \(prefers-reduced-motion: reduce\)\s*\{\s*\.live\s*\{[^}]*animation:\s*none/);
    });
  });

  describe('the traffic load card', () => {
    const card = () => screen.getByRole('region', { name: 'Traffic load' });
    const row = (id: string) => screen.getByRole('region', { name: 'Topology' }).querySelector(`tr[data-route="${id}"]`) as HTMLElement;

    it('sits between the map and the topology table and shows the example history in example mode', () => {
      renderWithDraft(<TrafficMapPage />, trafficFixture());
      const map = screen.getByRole('region', { name: 'Traffic map diagram' });
      const table = screen.getByRole('region', { name: 'Topology' });
      const load = card();
      expect(map.compareDocumentPosition(load) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(load.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(within(load).getAllByRole('gridcell')).toHaveLength(168);
      expect(within(load).getByRole('combobox', { name: 'Route' })).toHaveValue('');
    });

    it('is not drawn in the managed console, which has no measured numbers', () => {
      renderWithDraft(<TrafficMapPage managed />, trafficFixture());
      expect(screen.queryByRole('region', { name: 'Traffic load' })).toBeNull();
    });

    it('asks for no history at all when managed, even with a console behind it', async () => {
      const api = fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) });
      renderWithDraft(
        <RuntimeProvider api={api}>
          <TrafficMapPage managed />
        </RuntimeProvider>,
        trafficFixture(),
      );
      await waitFor(() => expect(api.getTraffic).toHaveBeenCalled());
      expect(screen.queryByRole('region', { name: 'Traffic load' })).toBeNull();
      expect(api.getTrafficHistory).not.toHaveBeenCalled();
    });

    it('asks the console for the history in local mode, and again for a route chosen in the select', async () => {
      const api = fakeApi({
        getTraffic: vi.fn(async () => liveTraffic()),
        getTrafficHistory: vi.fn(async () => ({ available: true as const, days: 35, now_ms: Date.now(), hours: [], routes: ['echo-route', 'old-route'] })),
      });
      const { user } = renderApp('/traffic', api);
      await within(await screen.findByRole('region', { name: 'Traffic load' })).findByRole('combobox', { name: 'Route' });
      expect(api.getTrafficHistory).toHaveBeenCalledWith(undefined);
      expect(api.getTrafficHistory).toHaveBeenCalledTimes(1);
      const select = within(card()).getByRole('combobox', { name: 'Route' });
      await user.selectOptions(select, 'old-route');
      await waitFor(() => expect(api.getTrafficHistory).toHaveBeenLastCalledWith('old-route'));
      expect(api.getTrafficHistory).toHaveBeenCalledTimes(2);
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('old-route');
      // A route the draft does not have selects no row.
      expect(screen.getByRole('region', { name: 'Topology' }).querySelector('[aria-current="true"]')).toBeNull();
    });

    it('asks once for the route of a clicked table row, and once more when the row is cleared', async () => {
      const api = fakeApi({
        getTraffic: vi.fn(async () => liveTraffic()),
        getTrafficHistory: vi.fn(async () => ({ available: true as const, days: 35, now_ms: Date.now(), hours: [], routes: ['echo-route'] })),
      });
      const { user } = renderApp('/traffic', api);
      await within(await screen.findByRole('region', { name: 'Traffic load' })).findByRole('gridcell', { name: /^Mon 00:00/ });
      expect(api.getTrafficHistory).toHaveBeenCalledTimes(1);
      await user.click(row('echo-route'));
      await waitFor(() => expect(api.getTrafficHistory).toHaveBeenLastCalledWith('echo-route'));
      expect(api.getTrafficHistory).toHaveBeenCalledTimes(2);
      await user.click(row('echo-route'));
      await waitFor(() => expect(api.getTrafficHistory).toHaveBeenLastCalledWith(undefined));
      expect(api.getTrafficHistory).toHaveBeenCalledTimes(3);
    });

    it('keeps keyboard focus in the grid when Esc clears the route and the answer for the next one is still out', async () => {
      const day = { available: true as const, days: 35, now_ms: Date.now(), hours: [], routes: ['echo-route'] };
      let release: (value: typeof day) => void = () => undefined;
      const api = fakeApi({
        getTraffic: vi.fn(async () => liveTraffic()),
        getTrafficHistory: vi.fn(async () => day),
      });
      const { user } = renderApp('/traffic', api);
      await within(await screen.findByRole('region', { name: 'Traffic load' })).findByRole('gridcell', { name: /^Mon 00:00/ });
      await user.click(row('echo-route'));
      await waitFor(() => expect(api.getTrafficHistory).toHaveBeenLastCalledWith('echo-route'));
      const target = await within(card()).findByRole('gridcell', { name: /^Mon 00:00/ });
      act(() => target.focus());
      expect(target).toHaveFocus();
      api.getTrafficHistory.mockImplementation(() => new Promise((resolve) => (release = resolve)));
      await user.keyboard('{Escape}');
      await waitFor(() => expect(api.getTrafficHistory).toHaveBeenLastCalledWith(undefined));
      // The numbers of the old route are gone, the grid and the focus are not.
      expect(card()).toHaveAttribute('aria-busy', 'true');
      expect(document.activeElement).toBe(target);
      expect(within(card()).getAllByRole('gridcell')).toHaveLength(168);
      await act(async () => release(day));
      expect(card()).not.toHaveAttribute('aria-busy');
      expect(document.activeElement).toBe(target);
      expect(within(card()).getByTestId('load-readout')).toHaveTextContent(/^Mon 00:00–01:00 · no data/);
    });

    it('follows the table: selecting a row sets the select, a second click or Esc sets it back', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(row('orders'));
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('orders');
      await user.click(row('orders'));
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('');
      await user.click(row('site'));
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('site');
      await user.keyboard('{Escape}');
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('');
    });

    it('ignores an Esc that something else already handled', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(row('orders'));
      const handled = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
      handled.preventDefault();
      expect(handled.defaultPrevented).toBe(true);
      act(() => {
        document.dispatchEvent(handled);
      });
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('orders');
      await user.keyboard('{Escape}');
      expect(row('orders')).not.toHaveAttribute('aria-current');
      expect(within(card()).getByRole('combobox', { name: 'Route' })).toHaveValue('');
    });

    it('is followed by the table: choosing a draft route in the select selects its row', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.selectOptions(within(card()).getByRole('combobox', { name: 'Route' }), 'orders');
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
      await user.selectOptions(within(card()).getByRole('combobox', { name: 'Route' }), 'All routes');
      expect(row('orders')).not.toHaveAttribute('aria-current');
    });

    it('keeps the live-traffic notice and the card’s own reason apart', async () => {
      renderApp('/traffic', fakeApi());
      expect(await screen.findByText('Traffic needs telemetry.metrics_address in the configuration the gateway runs.')).toBeInTheDocument();
      expect(await screen.findByText('The traffic load needs telemetry.metrics_address in the configuration the gateway runs.')).toBeInTheDocument();
      expect(screen.getByRole('note')).toHaveTextContent(NOTICE);
    });
  });

  describe('following a route from the table', () => {
    const diagram = () => screen.getByRole('region', { name: 'Traffic map diagram' });
    const row = (id: string) => screen.getByRole('region', { name: 'Topology' }).querySelector(`tr[data-route="${id}"]`) as HTMLElement;
    const lit = (id: string) => diagram().querySelector(`[data-node="route:${id}"]`)?.getAttribute('data-lit') ?? null;

    it('lights the route, its listener and its upstreams while a row is hovered, and dims the rest', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      expect(lit('orders')).toBeNull();
      await user.hover(row('orders'));
      expect(lit('orders')).toBe('true');
      expect(lit('site')).toBe('false');
      expect(diagram().querySelector('[data-node="listener:edge"]')).toHaveAttribute('data-lit', 'true');
      expect(diagram().querySelector('[data-node="listener:secure"]')).toHaveAttribute('data-lit', 'false');
      expect(diagram().querySelector('[data-node="service:web"]')).toHaveAttribute('data-lit', 'true');
      expect(diagram().querySelector('[data-node="service:spare"]')).toHaveAttribute('data-lit', 'false');
      expect(diagram().querySelector('[data-edge="route:orders"]')).toHaveAttribute('data-lit', 'true');
      expect(diagram().querySelector('[data-edge="route:site"]')).toHaveAttribute('data-lit', 'false');
      expect(diagram().querySelector('[data-edge="ingress:edge"]')).toHaveAttribute('data-lit', 'true');
      await user.unhover(row('orders'));
      expect(lit('orders')).toBeNull();
    });

    it('lights the route while its row has keyboard focus', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.tab();
      act(() => row('orders').focus());
      expect(lit('orders')).toBe('true');
      act(() => row('orders').blur());
      expect(lit('orders')).toBeNull();
    });

    it('selects a route on click, keeps the highlight after the pointer leaves, and clears on a second click', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(row('orders'));
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
      await user.unhover(row('orders'));
      expect(lit('orders')).toBe('true');
      expect(lit('site')).toBe('false');
      await user.click(row('orders'));
      expect(row('orders')).not.toHaveAttribute('aria-current');
      expect(lit('orders')).toBeNull();
    });

    it('moves the selection to another route and clears it on Escape', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(row('orders'));
      await user.click(row('site'));
      expect(row('orders')).not.toHaveAttribute('aria-current');
      expect(row('site')).toHaveAttribute('aria-current', 'true');
      await user.unhover(row('site'));
      expect(lit('site')).toBe('true');
      await user.keyboard('{Escape}');
      expect(row('site')).not.toHaveAttribute('aria-current');
      expect(lit('site')).toBeNull();
    });

    it('selects with Enter or Space on a focused row', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      act(() => row('orders').focus());
      await user.keyboard('{Enter}');
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
      await user.keyboard(' ');
      expect(row('orders')).not.toHaveAttribute('aria-current');
    });

    it('keeps the route lit by keyboard focus after Enter or Space deselects it', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      act(() => row('orders').focus());
      await user.keyboard('{Enter}');
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
      await user.keyboard(' ');
      expect(row('orders')).not.toHaveAttribute('aria-current');
      expect(row('orders')).toHaveFocus();
      expect(lit('orders')).toBe('true');
      expect(lit('site')).toBe('false');
      act(() => row('orders').blur());
      expect(lit('orders')).toBeNull();
    });

    it('keeps the focused route lit while the pointer passes over and leaves another row', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      act(() => row('orders').focus());
      await user.hover(row('site'));
      expect(lit('site')).toBe('true');
      expect(lit('orders')).toBe('false');
      await user.unhover(row('site'));
      expect(lit('orders')).toBe('true');
      expect(lit('site')).toBe('false');
    });

    it('shows a hovered row over the selection, and returns to the selection when the pointer leaves', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(row('orders'));
      await user.hover(row('site'));
      expect(lit('site')).toBe('true');
      expect(lit('orders')).toBe('false');
      await user.unhover(row('site'));
      expect(lit('orders')).toBe('true');
      expect(lit('site')).toBe('false');
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
    });

    it('shows the focused row over the selection, and returns to the selection when the focus leaves', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(row('orders'));
      await user.unhover(row('orders'));
      expect(lit('orders')).toBe('true');
      act(() => row('site').focus());
      expect(lit('site')).toBe('true');
      expect(lit('orders')).toBe('false');
      act(() => row('site').blur());
      expect(lit('orders')).toBe('true');
      expect(lit('site')).toBe('false');
      expect(row('orders')).toHaveAttribute('aria-current', 'true');
    });

    it('lights nothing, and dims nothing, once the selected route has left the draft', async () => {
      let dispatch: ((action: DraftAction) => void) | undefined;
      const { user } = renderWithDraft(
        <>
          <TrafficMapPage />
          <DraftHandle onReady={(d) => (dispatch = d)} />
        </>,
        trafficFixture(),
      );
      await user.click(row('orders'));
      await user.unhover(row('orders'));
      expect(lit('orders')).toBe('true');
      act(() => dispatch!({ type: 'deleteRoute', id: 'orders' }));
      expect(screen.queryByRole('link', { name: 'orders' })).toBeNull();
      expect(diagram().querySelectorAll('[data-lit]')).toHaveLength(0);
    });

    it('lights nothing, and dims nothing, once the focused route has left the draft', async () => {
      let dispatch: ((action: DraftAction) => void) | undefined;
      renderWithDraft(
        <>
          <TrafficMapPage />
          <DraftHandle onReady={(d) => (dispatch = d)} />
        </>,
        trafficFixture(),
      );
      act(() => row('orders').focus());
      expect(lit('orders')).toBe('true');
      act(() => dispatch!({ type: 'deleteRoute', id: 'orders' }));
      expect(screen.queryByRole('link', { name: 'orders' })).toBeNull();
      expect(diagram().querySelectorAll('[data-lit]')).toHaveLength(0);
    });

    it('lights nothing, and dims nothing, once the hovered route has left the draft', async () => {
      let dispatch: ((action: DraftAction) => void) | undefined;
      const { user } = renderWithDraft(
        <>
          <TrafficMapPage />
          <DraftHandle onReady={(d) => (dispatch = d)} />
        </>,
        trafficFixture(),
      );
      await user.hover(row('orders'));
      expect(lit('orders')).toBe('true');
      act(() => dispatch!({ type: 'deleteRoute', id: 'orders' }));
      expect(screen.queryByRole('link', { name: 'orders' })).toBeNull();
      expect(diagram().querySelectorAll('[data-lit]')).toHaveLength(0);
    });

    it('lights nothing once the search has hidden the hovered row, and nothing once it has hidden the focused row', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      const search = screen.getByRole('searchbox', { name: 'Search routes' });
      await user.hover(row('orders'));
      expect(lit('orders')).toBe('true');
      fireEvent.change(search, { target: { value: 'site' } });
      expect(screen.getByRole('region', { name: 'Topology' }).querySelector('tr[data-route="orders"]')).toBeNull();
      expect(diagram().querySelectorAll('[data-lit]')).toHaveLength(0);

      fireEvent.change(search, { target: { value: '' } });
      await user.unhover(row('orders'));
      act(() => row('orders').focus());
      expect(lit('orders')).toBe('true');
      fireEvent.change(search, { target: { value: 'site' } });
      expect(diagram().querySelectorAll('[data-lit]')).toHaveLength(0);
    });

    it('does not dim a map node that holds keyboard focus', () => {
      const css = readFileSync('src/pages/traffic/TrafficMap.module.css', 'utf8');
      expect(css).toMatch(/g\[data-lit='false'\]:not\(:focus-within\)\s*\{\s*opacity:\s*0\.3;/);
      expect(css).not.toMatch(/g\[data-lit='false'\]\s*\{/);
    });

    it('does not select a route when its link is clicked', async () => {
      const { user } = renderWithDraft(<TrafficMapPage />, trafficFixture());
      await user.click(within(row('orders')).getByRole('link', { name: 'orders' }));
      expect(row('orders')).not.toHaveAttribute('aria-current');
    });
  });
});
