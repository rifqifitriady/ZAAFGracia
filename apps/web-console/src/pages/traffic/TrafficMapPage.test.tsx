import { readFileSync } from 'node:fs';
import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { loadDemoConfig } from '../../draft/demo';
import { loadExampleConfig } from '../../draft/example';
import { fakeApi, liveTraffic } from '../../test/fakeApi';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { trafficFixture } from '../../traffic/fixture';
import type { TrafficFeed } from '../../traffic/topology';
import TrafficMapPage from './TrafficMapPage';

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
    const list = screen.getByRole('region', { name: 'Topology as a list' });
    expect(within(list).getByText('Live: 20 req/s · 4% errors · 6% 4xx · p95 19.4 ms')).toBeInTheDocument();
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

  it('gives the same topology as nested lists', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    const list = screen.getByRole('region', { name: 'Topology as a list' });
    expect(within(list).getByText('Streams: gRPC, WebSocket, SSE')).toBeInTheDocument();
    expect(within(list).getByText('Pipeline: JWT (login) → Rate limit (per-user) → Lua (add-header)')).toBeInTheDocument();
    expect(within(list).getByText('Listener gone (not in the draft)')).toBeInTheDocument();
    expect(within(list).getByRole('link', { name: 'legacy' })).toHaveAttribute('href', '/routes/legacy');
    expect(within(list).getByText('Not used by any route')).toBeInTheDocument();
  });

  it('names Lua and Python plugins in the pipeline, and counts several of one kind', () => {
    const draft = loadDemoConfig();
    renderWithDraft(<TrafficMapPage />, draft);
    const list = screen.getByRole('region', { name: 'Topology as a list' });
    expect(within(list).getByText('Pipeline: JWT (shop-jwt) → Rate limit (per-user-strict) → Python (py-tier)')).toBeInTheDocument();
    expect(
      within(list).getByText('Pipeline: JWT (partner-jwt) → Rate limit (per-user-partner) → Lua (lua-partner-tag) → Python (py-partner-tier)'),
    ).toBeInTheDocument();
    const diagram = screen.getByRole('region', { name: 'Traffic map diagram' });
    expect(within(diagram).getAllByText('Python').length).toBeGreaterThanOrEqual(3);
    expect(within(diagram).getAllByText('Lua').length).toBeGreaterThanOrEqual(3);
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
    const list = screen.getByRole('region', { name: 'Topology as a list' });
    for (const listener of draft.spec.listeners) expect(within(list).getByText(listener.id)).toBeInTheDocument();
    // The listeners without a route are still drawn, and the unused upstream says so.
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
});
