import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import type { TrafficResponse, TrafficWindow } from '../api/types';
import { DraftProvider } from '../draft/DraftProvider';
import { RuntimeProvider } from '../local/Runtime';
import { fakeApi, liveTraffic, runtimeResponse } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';
import { niceMax, segments, TimeSeriesChart } from './TimeSeriesChart';
import { formatMs, formatRate, formatShare, seriesPoints, totalRps } from './TrafficCard';
import { toTrafficMetrics } from './trafficMetrics';
import { TRAFFIC_POLL_MS, useTraffic, type TrafficView } from './useTraffic';

describe('TimeSeriesChart', () => {
  it('never draws a line across a gap', () => {
    expect(segments([{ t: 1, v: 1 }, { t: 2, v: null }, { t: 3, v: 2 }, { t: 4, v: 3 }])).toEqual([
      [{ t: 1, v: 1 }],
      [{ t: 3, v: 2 }, { t: 4, v: 3 }],
    ]);
    expect(segments([{ t: 1, v: null }])).toEqual([]);
  });

  it('rounds the axis up to 1, 2 or 5 and starts at 0', () => {
    expect([niceMax(0), niceMax(0.7), niceMax(19.4), niceMax(201), niceMax(0.06), niceMax(2)]).toEqual([1, 1, 20, 500, 0.1, 2]);
  });

  it('draws one mark per run of measured points and labels the axis from 0', () => {
    const { container } = render(
      <TimeSeriesChart
        title="Requests per second"
        points={[{ t: 1_000, v: 1 }, { t: 6_000, v: null }, { t: 11_000, v: 2 }, { t: 16_000, v: 3.5 }]}
        format={(v) => `${v}/s`}
      />,
    );
    const marks = container.querySelectorAll('[data-run]');
    expect(marks).toHaveLength(2);
    // A lone point is a dot (a zero-length segment), never joined to its neighbours.
    expect(marks[0]!.getAttribute('d')).toMatch(/^M [\d.]+ [\d.]+ L [\d.]+ [\d.]+$/);
    expect(marks[1]!.getAttribute('d')!.split('L')).toHaveLength(2);
    expect(screen.getByText('0/s')).toBeInTheDocument();
    expect(screen.getByText('5/s')).toBeInTheDocument();
  });

  it('offers the chart data as a table and says where nothing was measured', async () => {
    const user = userEvent.setup();
    render(<TimeSeriesChart title="Requests per second" points={[{ t: 6_000, v: 20 }, { t: 11_000, v: null }]} format={(v) => `${v}/s`} />);
    const chart = screen.getByRole('img', { name: /latest 20\/s/ });
    expect(chart).toHaveAccessibleName(expect.stringContaining('gaps where nothing was measured'));
    // The newest step has no measurement, so "latest" is not current: it says when it was measured.
    expect(chart).toHaveAccessibleName(expect.stringMatching(/latest 20\/s \(measured at [\d:\sAPM.apm]+; the newest step has no measurement\)/));
    const toggle = screen.getByRole('button', { name: 'Show data table' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('table')).toBeNull();
    await user.click(toggle);
    expect(screen.getByRole('button', { name: 'Hide data table' })).toHaveAttribute('aria-expanded', 'true');
    const table = screen.getByRole('table', { name: 'Requests per second' });
    expect(within(table).getByText('20/s')).toBeInTheDocument();
    expect(within(table).getByText('not measured')).toBeInTheDocument();
  });

  it('calls a step without requests "no requests", in the summary and the table, and a real gap "not measured"', async () => {
    const user = userEvent.setup();
    // One request a minute: most steps measured zero requests, so their ratio is null for that reason.
    render(
      <TimeSeriesChart
        title="4xx share"
        points={[{ t: 6_000, v: 0.5 }, { t: 11_000, v: null, idle: true }, { t: 16_000, v: null, idle: true }]}
        format={(v) => `${v}%`}
      />,
    );
    const chart = screen.getByRole('img', { name: /latest 0\.5%/ });
    expect(chart).toHaveAccessibleName(expect.stringContaining('steps without requests'));
    expect(chart).toHaveAccessibleName(expect.stringMatching(/\(measured at [\d:\sAPM.apm]+; the newest step had no requests\)/));
    expect(chart).not.toHaveAccessibleName(expect.stringMatching(/nothing was measured|no measurement|gaps/));
    await user.click(screen.getByRole('button', { name: 'Show data table' }));
    const table = screen.getByRole('table', { name: '4xx share' });
    expect(within(table).getAllByText('no requests')).toHaveLength(2);
    expect(within(table).queryByText('not measured')).toBeNull();
  });

  it('says both when a series has idle steps and real gaps', async () => {
    const user = userEvent.setup();
    render(
      <TimeSeriesChart title="4xx share" points={[{ t: 6_000, v: 0 }, { t: 11_000, v: null, idle: true }, { t: 16_000, v: null }, { t: 21_000, v: 0.1 }]} format={(v) => `${v}%`} />,
    );
    const name = screen.getByRole('img').getAttribute('aria-label')!;
    expect(name).toContain('with gaps where nothing was measured');
    expect(name).toContain('steps without requests');
    await user.click(screen.getByRole('button', { name: 'Show data table' }));
    const table = screen.getByRole('table', { name: '4xx share' });
    expect(within(table).getAllByText('no requests')).toHaveLength(1);
    expect(within(table).getAllByText('not measured')).toHaveLength(1);
  });

  it('reads "no requests in this window" when every step was idle, and keeps "nothing was measured" for gaps', () => {
    const { rerender } = render(<TimeSeriesChart title="4xx share" points={[{ t: 1, v: null, idle: true }, { t: 2, v: null, idle: true }]} format={String} />);
    expect(screen.getByRole('img', { name: '4xx share: no requests in this window.' })).toBeInTheDocument();
    rerender(<TimeSeriesChart title="4xx share" points={[{ t: 1, v: null, idle: true }, { t: 2, v: null }]} format={String} />);
    expect(screen.getByRole('img', { name: '4xx share: nothing was measured in this window.' })).toBeInTheDocument();
  });

  it('marks a capped point with its own shape, a lower-bound label, and says so in the table', async () => {
    const user = userEvent.setup();
    const { container } = render(
      <TimeSeriesChart
        title="p95 latency"
        points={[{ t: 1_000, v: 4 }, { t: 6_000, v: 30_000, capped: true }, { t: 11_000, v: 12 }]}
        format={(v) => `${v} ms`}
      />,
    );
    const marks = container.querySelectorAll('[data-capped]');
    expect(marks).toHaveLength(1);
    expect(marks[0]).toHaveAttribute('title', '≥ 30000 ms');
    expect(marks[0]).toHaveAttribute('aria-hidden', 'true');
    // The accessible name does not hide it: the maximum is a lower bound, and the count is said.
    const chart = screen.getByRole('img', { name: /maximum ≥ 30000 ms/ });
    expect(chart).toHaveAccessibleName(expect.stringContaining('1 step is above the largest latency bucket'));
    await user.click(screen.getByRole('button', { name: 'Show data table' }));
    const table = screen.getByRole('table', { name: 'p95 latency' });
    expect(within(table).getByText('≥ 30000 ms')).toBeInTheDocument();
    expect(within(table).getByText('4 ms')).toBeInTheDocument();
    expect(within(table).getByText('12 ms')).toBeInTheDocument();
  });

  it('does not call a value the latest without saying so only when the newest step is measured', () => {
    render(<TimeSeriesChart title="Requests per second" points={[{ t: 6_000, v: null }, { t: 11_000, v: 20 }]} format={(v) => `${v}/s`} />);
    expect(screen.getByRole('img')).not.toHaveAccessibleName(expect.stringContaining('newest step'));
  });

  it('draws no capped marker and adds no capped words when nothing is capped', () => {
    const { container } = render(<TimeSeriesChart title="p95 latency" points={[{ t: 1, v: 4 }, { t: 2, v: 12, capped: false }]} format={(v) => `${v} ms`} />);
    expect(container.querySelector('[data-capped]')).toBeNull();
    expect(screen.getByRole('img')).not.toHaveAccessibleName(expect.stringContaining('≥'));
  });

  it('says so when a window has no points or nothing measured', () => {
    const { rerender } = render(<TimeSeriesChart title="p95 latency" points={[]} format={String} />);
    expect(screen.getByText('No requests in this window.')).toBeInTheDocument();
    expect(screen.queryByRole('img')).toBeNull();
    rerender(<TimeSeriesChart title="p95 latency" points={[{ t: 1, v: null }]} format={String} />);
    expect(screen.getByRole('img', { name: 'p95 latency: nothing was measured in this window.' })).toBeInTheDocument();
  });
});

describe('number formats', () => {
  it('never prints a small non-zero share or rate as zero, and keeps exact zero as zero', () => {
    expect([0, 0.0003, 0.000999, 0.001, 0.0456, 1].map(formatShare)).toEqual(['0.0%', '< 0.1%', '< 0.1%', '0.1%', '4.6%', '100.0%']);
    expect([0, 0.0011, 0.00999, 0.01, 4.567, 45.67, 456.7].map(formatRate)).toEqual(['0.00/s', '< 0.01/s', '< 0.01/s', '0.01/s', '4.57/s', '45.7/s', '457/s']);
    expect([0, 0.04, 0.4, 19.4, 812.3].map(formatMs)).toEqual(['0 ms', '< 0.1 ms', '0.4 ms', '19 ms', '812 ms']);
  });
});

describe('traffic data', () => {
  it('sums req/s only where a route was measured and keeps an unmeasured step as a gap', () => {
    expect(totalRps(liveTraffic())).toEqual([{ t: 6_000, v: 25 }, { t: 11_000, v: 5 }]);
    const gap = liveTraffic();
    gap.routes[1]!.series.rps = [5, null];
    expect(totalRps(gap)).toEqual([{ t: 6_000, v: 25 }, { t: 11_000, v: null }]);
  });

  it('carries the per-point capped flag onto the p95 points and nothing else', () => {
    const other = liveTraffic().routes[1]!;
    expect(seriesPoints(other.series, 'p95_ms')).toEqual([{ t: 6_000, v: 4, capped: false }, { t: 11_000, v: 30_000, capped: true }]);
    expect(seriesPoints(other.series, 'rps')).toEqual([{ t: 6_000, v: 5 }, { t: 11_000, v: 5 }]);
    // A gap is a gap, whatever the flag says.
    expect(seriesPoints(liveTraffic().routes[0]!.series, 'p95_ms')).toEqual([{ t: 6_000, v: 19.4, capped: false }, { t: 11_000, v: null }]);
  });

  it('marks a null ratio or p95 as idle only when the step measured zero requests', () => {
    const series = {
      t: [1, 2, 3, 4],
      rps: [0, null, 3, 0],
      p95_ms: [null, null, null, null],
      p95_capped: [null, null, null, null],
      ratio_4xx: [null, null, null, 0],
      ratio_5xx: [null, null, 0.1, null],
    } as unknown as Parameters<typeof seriesPoints>[0];
    expect(seriesPoints(series, 'ratio_4xx')).toEqual([{ t: 1, v: null, idle: true }, { t: 2, v: null }, { t: 3, v: null }, { t: 4, v: 0 }]);
    expect(seriesPoints(series, 'p95_ms')).toEqual([{ t: 1, v: null, idle: true }, { t: 2, v: null }, { t: 3, v: null }, { t: 4, v: null, idle: true }]);
    // The req/s series itself is never idle: a null there is a gap.
    expect(seriesPoints(series, 'rps')).toEqual([{ t: 1, v: 0 }, { t: 2, v: null }, { t: 3, v: 3 }, { t: 4, v: 0 }]);
  });

  it('reads one series by key, upstream failures included', () => {
    const backend = liveTraffic().backends[0]!;
    expect(seriesPoints(backend.series, 'ratio_error')).toEqual([{ t: 6_000, v: 0.1 }, { t: 11_000, v: null }]);
  });

  it('adapts the response to the traffic map feed and leaves unknown numbers out', () => {
    const feed = toTrafficMetrics(liveTraffic())!;
    expect(feed.observedAt).toBe(new Date(11_000).toISOString());
    expect(feed.windowSeconds).toBe(300);
    expect(feed.routes!['echo-route']).toEqual({ requestsPerSecond: 20, errorRate: 0.04, clientErrorRate: 0.06, p95LatencyMs: 19.4 });
    expect(feed.routes!.other).toEqual({ requestsPerSecond: 5, errorRate: 0, clientErrorRate: 0, p95LatencyMs: 30_000, p95Capped: true });
    expect(feed.backends!.echo).toEqual({
      requestsPerSecond: 19.2,
      errorRate: 0.02,
      clientErrorRate: 0.05,
      upstreamFailureRate: 0.1,
      p95LatencyMs: 9.7,
    });
    expect(feed.backends!['timing-only']).toEqual({ p95LatencyMs: 3 });
    expect(toTrafficMetrics({ available: false, reason: 'telemetry_disabled' })).toBeNull();
    expect(toTrafficMetrics(null)).toBeNull();
  });
});

describe('useTraffic', () => {
  let seen: TrafficView = null;
  function Probe({ window }: { window: TrafficWindow }) {
    const traffic = useTraffic(window);
    useEffect(() => {
      seen = traffic;
    });
    return null;
  }
  const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  function setup(api = fakeApi(), window: TrafficWindow = '5m') {
    const tree = (w: TrafficWindow, shown = true) => (
      <DraftProvider>
        <RuntimeProvider api={api}>{shown && <Probe window={w} />}</RuntimeProvider>
      </DraftProvider>
    );
    const utils = render(tree(window));
    return { api, rerender: (w: TrafficWindow, shown = true) => utils.rerender(tree(w, shown)) };
  }

  beforeEach(() => {
    vi.useFakeTimers();
    seen = null;
  });
  afterEach(() => vi.useRealTimers());

  it('asks at once, then every 5 s while mounted, and stops on unmount', async () => {
    const { api, rerender } = setup(fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) }));
    await wait(0);
    expect(api.getTraffic).toHaveBeenCalledTimes(1);
    expect(api.getTraffic).toHaveBeenLastCalledWith('5m');
    expect(seen).toEqual(liveTraffic());
    await wait(TRAFFIC_POLL_MS);
    expect(api.getTraffic).toHaveBeenCalledTimes(2);
    rerender('5m', false);
    await wait(TRAFFIC_POLL_MS * 4);
    expect(api.getTraffic).toHaveBeenCalledTimes(2);
  });

  it('does not show one window’s numbers as another’s', async () => {
    let answer: (value: TrafficResponse) => void = () => undefined;
    const api = fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) });
    const { rerender } = setup(api);
    await wait(0);
    expect(seen).not.toBeNull();
    api.getTraffic.mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    rerender('15m');
    await wait(0);
    expect(api.getTraffic).toHaveBeenLastCalledWith('15m');
    expect(seen).toBeNull();
    await act(async () => answer({ available: false, reason: 'warming_up' }));
    expect(seen).toEqual({ available: false, reason: 'warming_up' });
  });

  it('asks again at once when the tab becomes visible, without waiting for the next tick', async () => {
    const { api } = setup(fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) }));
    await wait(0);
    expect(api.getTraffic).toHaveBeenCalledTimes(1);
    await wait(TRAFFIC_POLL_MS * 0.4);
    Object.defineProperty(document, 'hidden', { configurable: true, value: true });
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(0);
    expect(api.getTraffic).toHaveBeenCalledTimes(1); // hidden: nothing is asked
    Object.defineProperty(document, 'hidden', { configurable: true, value: false });
    document.dispatchEvent(new Event('visibilitychange'));
    await wait(0);
    expect(api.getTraffic).toHaveBeenCalledTimes(2);
    Reflect.deleteProperty(document, 'hidden');
  });

  it('never starts a second request while one is still out', async () => {
    const api = fakeApi({ getTraffic: vi.fn(() => new Promise<TrafficResponse>(() => undefined)) });
    setup(api);
    await wait(TRAFFIC_POLL_MS * 3);
    expect(api.getTraffic).toHaveBeenCalledTimes(1);
  });

  it('reports a console that did not answer, not a gateway problem', async () => {
    setup(fakeApi({ getTraffic: vi.fn(async () => Promise.reject(new NoAnswer())) }));
    await wait(0);
    expect(seen).toEqual({ available: false, reason: 'request_failed' });
  });
});

describe('traffic on the overview and the route detail', () => {
  it('shows why traffic is unavailable instead of empty charts', async () => {
    renderApp('/', fakeApi({ getRuntime: vi.fn(async () => runtimeResponse()) }));
    expect(await screen.findByText('Traffic needs telemetry.metrics_address in the configuration the gateway runs.')).toBeInTheDocument();
    expect(screen.queryByRole('img', { name: /Requests per second/ })).not.toBeInTheDocument();
    expect(screen.queryByText('No gateway is connected. Configuration changes are not live.')).toBeNull();
  });

  it('says when the configuration the gateway runs is not known, in apply mode', async () => {
    renderApp('/', fakeApi({
      getRuntime: vi.fn(async () => runtimeResponse()),
      getTraffic: vi.fn(async () => ({ available: false as const, reason: 'running_config_unknown' })),
    }));
    expect(await screen.findByText(/The gateway runs a configuration the console does not have/)).toBeInTheDocument();
    expect(screen.queryByRole('img', { name: /Requests per second/ })).not.toBeInTheDocument();
  });

  it('says it is collecting the first samples while the console warms up', async () => {
    renderApp('/', fakeApi({ getTraffic: vi.fn(async () => ({ available: false as const, reason: 'warming_up' })) }));
    expect(await screen.findByText('Collecting the first samples…')).toBeInTheDocument();
  });

  it('names an unknown reason instead of hiding it', async () => {
    renderApp('/', fakeApi({ getTraffic: vi.fn(async () => ({ available: false as const, reason: 'something_new' })) }));
    expect(await screen.findByText('Traffic is not available (something_new).')).toBeInTheDocument();
  });

  it('shows the overview chart, the per-route table and upstream failures apart from 5xx', async () => {
    renderApp('/', fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) }));
    expect(await screen.findByRole('img', { name: /Requests per second: latest 5\.00\/s/ })).toBeInTheDocument();
    const routes = screen.getByRole('table', { name: 'Routes' });
    const echoRow = within(routes).getByRole('rowheader', { name: 'echo-route' }).closest('tr')!;
    expect(within(echoRow).getAllByRole('cell').map((c) => c.textContent)).toEqual(['20.0/s', '19 ms', '6.0%', '4.0%']);
    const otherRow = within(routes).getByRole('rowheader', { name: 'other' }).closest('tr')!;
    expect(within(otherRow).getByText('≥ 30000 ms')).toBeInTheDocument();

    const upstreams = screen.getByRole('table', { name: 'Upstreams' });
    expect(within(upstreams).getByRole('columnheader', { name: 'Upstream failures' })).toBeInTheDocument();
    const echo = within(upstreams).getByRole('rowheader', { name: 'echo' }).closest('tr')!;
    expect(within(echo).getAllByRole('cell').map((c) => c.textContent)).toEqual(['19.2/s', '9.7 ms', '5.0%', '2.0%', '10.0%']);
    const timingOnly = within(upstreams).getByRole('rowheader', { name: 'timing-only' }).closest('tr')!;
    expect(within(timingOnly).getAllByText('not measured')).toHaveLength(4);
    expect(screen.getByText(/Upstream failures are requests that got no answer from the upstream/)).toBeInTheDocument();
    // The route 5xx share is what clients got, so it also holds the gateway's own 502 and 504.
    expect(screen.getByText(/includes the 502 and 504 the gateway answered itself when an upstream failed/)).toBeInTheDocument();
  });

  it('asks for another window when one is chosen', async () => {
    const api = fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) });
    const { user } = renderApp('/', api);
    await screen.findByRole('img', { name: /Requests per second/ });
    expect(api.getTraffic).toHaveBeenLastCalledWith('5m');
    await user.click(screen.getByRole('radio', { name: '15 min' }));
    expect(api.getTraffic).toHaveBeenLastCalledWith('15m');
  });

  it('names gatewayd’s unmatched and overflow buckets in words', async () => {
    const traffic = liveTraffic();
    traffic.routes[0]!.route_id = '_none';
    traffic.routes[1]!.route_id = '_other';
    renderApp('/', fakeApi({ getTraffic: vi.fn(async () => traffic) }));
    const routes = await screen.findByRole('table', { name: 'Routes' });
    expect(within(routes).getByRole('rowheader', { name: 'No route matched' })).toBeInTheDocument();
    expect(within(routes).getByRole('rowheader', { name: 'Other routes' })).toBeInTheDocument();
  });

  it('a 401 while polling traffic returns to sign-in', async () => {
    renderApp('/', fakeApi({ getTraffic: vi.fn(async () => Promise.reject(new ApiError(401, 'unauthenticated', 'Sign in', {}))) }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
  });

  it('shows one route’s charts on its detail', async () => {
    const api = fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) });
    renderApp('/routes/echo-route', api);
    const section = await screen.findByRole('region', { name: 'Traffic: echo-route' });
    // The section is there before the first answer (it says it is loading); wait for the charts.
    await within(section).findByRole('img', { name: /^Requests per second:/ });
    expect(api.getTraffic).toHaveBeenLastCalledWith('15m');
    for (const name of ['Requests per second', 'p95 latency', '4xx share', '5xx share']) {
      expect(within(section).getByRole('img', { name: new RegExp(`^${name}:`) })).toBeInTheDocument();
    }
  });

  it('does not call an idle step "not measured" on a route detail', async () => {
    const traffic = liveTraffic();
    // One request in the first step, then the gateway measured zero requests: ratios and p95 are null for that reason.
    Object.assign(traffic.routes[0]!.series, { rps: [1, 0], p95_ms: [19.4, null], p95_capped: [false, null], ratio_4xx: [0, null], ratio_5xx: [0, null] });
    const api = fakeApi({ getTraffic: vi.fn(async () => traffic) });
    renderApp('/routes/echo-route', api);
    const section = await screen.findByRole('region', { name: 'Traffic: echo-route' });
    for (const name of ['p95 latency', '4xx share', '5xx share']) {
      const chart = await within(section).findByRole('img', { name: new RegExp(`^${name}:`) });
      expect(chart).toHaveAccessibleName(expect.stringContaining('steps without requests'));
      expect(chart).not.toHaveAccessibleName(expect.stringMatching(/nothing was measured|no measurement|gaps/));
    }
  });

  it('notes a capped step in the route p95 chart even when the window total is not capped', async () => {
    const traffic = liveTraffic();
    const echo = traffic.routes[0]!;
    echo.series.p95_ms = [19.4, 30_000];
    echo.series.p95_capped = [false, true];
    expect(echo.p95_capped).toBe(false);
    renderApp('/routes/echo-route', fakeApi({ getTraffic: vi.fn(async () => traffic) }));
    const section = await screen.findByRole('region', { name: 'Traffic: echo-route' });
    const chart = await within(section).findByRole('img', { name: /^p95 latency:/ });
    expect(chart).toHaveAccessibleName(expect.stringContaining('maximum ≥ 30000 ms'));
    expect(within(section).getByText(/above the largest latency bucket the gateway measures/)).toBeInTheDocument();
  });

  it('has no capped note on a route with no capped step', async () => {
    renderApp('/routes/echo-route', fakeApi({ getTraffic: vi.fn(async () => liveTraffic()) }));
    const section = await screen.findByRole('region', { name: 'Traffic: echo-route' });
    await within(section).findByRole('img', { name: /^p95 latency:/ });
    expect(within(section).queryByText(/above the largest latency bucket/)).toBeNull();
  });

  it('reads an unmeasured number as a dash with an accessible label, and says why a ratio is empty', async () => {
    const traffic = liveTraffic();
    Object.assign(traffic.routes[0]!, { rps: 0, ratio_4xx: null, ratio_5xx: null });
    renderApp('/', fakeApi({ getTraffic: vi.fn(async () => traffic) }));
    const upstreams = await screen.findByRole('table', { name: 'Upstreams' });
    const row = within(upstreams).getByRole('rowheader', { name: 'timing-only' }).closest('tr')!;
    const cells = within(row).getAllByRole('cell');
    // No outcome counters at all: nothing was measured, and p95 was.
    expect(cells.map((c) => c.textContent)).toEqual(['—not measured', '3.0 ms', '—not measured', '—not measured', '—not measured']);
    expect(within(cells[0]!).getByText('—')).toHaveAttribute('aria-hidden', 'true');
    expect(within(cells[0]!).getByText('not measured')).toHaveClass('visually-hidden');
    // A measured route with no requests: the ratio has nothing to divide, which is not the same thing.
    const routes = screen.getByRole('table', { name: 'Routes' });
    const idle = within(routes).getByRole('rowheader', { name: 'echo-route' }).closest('tr')!;
    expect(within(idle).getAllByRole('cell').map((c) => c.textContent)).toEqual(['0.00/s', '19 ms', '—no requests', '—no requests']);
  });

  it('says a route without measured traffic has none', async () => {
    const traffic = liveTraffic();
    traffic.routes = traffic.routes.filter((r) => r.route_id !== 'echo-route');
    renderApp('/routes/echo-route', fakeApi({ getTraffic: vi.fn(async () => traffic) }));
    const section = await screen.findByRole('region', { name: 'Traffic: echo-route' });
    expect(await within(section).findByText('No requests in this window.')).toBeInTheDocument();
  });

  it('shows no traffic in example mode', async () => {
    renderApp('/routes/echo-route');
    expect(await screen.findByRole('heading', { level: 2, name: 'echo-route' })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: /^Traffic/ })).toBeNull();
  });
});
