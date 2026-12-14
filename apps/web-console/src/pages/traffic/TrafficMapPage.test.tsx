import { readFileSync } from 'node:fs';
import { screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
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

  it('gives the same topology as nested lists', () => {
    renderWithDraft(<TrafficMapPage />, trafficFixture());
    const list = screen.getByRole('region', { name: 'Topology as a list' });
    expect(within(list).getByText('Streams: gRPC, WebSocket, SSE')).toBeInTheDocument();
    expect(within(list).getByText('Pipeline: JWT (login) → Rate limit (per-user) → Lua (add-header)')).toBeInTheDocument();
    expect(within(list).getByText('Listener gone (not in the draft)')).toBeInTheDocument();
    expect(within(list).getByRole('link', { name: 'legacy' })).toHaveAttribute('href', '/routes/legacy');
    expect(within(list).getByText('Not used by any route')).toBeInTheDocument();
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
