import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it } from 'vitest';
import { loadDemoConfig } from '../../draft/demo';
import { trafficFixture } from '../../traffic/fixture';
import { buildTopology, type TrafficFeed } from '../../traffic/topology';
import { TopologyTable } from './TopologyTable';

function show(config = trafficFixture(), feed?: TrafficFeed) {
  const user = userEvent.setup();
  render(
    <MemoryRouter>
      <TopologyTable topology={buildTopology(config)} feed={feed} />
    </MemoryRouter>,
  );
  return user;
}

const bodies = () => Array.from(screen.getByRole('table').querySelectorAll('tbody'));
const headerText = (body: Element) => body.querySelector('tr:first-child th')!.textContent ?? '';
const routeRows = (body: Element) => Array.from(body.querySelectorAll('tr[data-route]'));

describe('TopologyTable', () => {
  it('is a real table with a caption, column headers and a row header for each route', () => {
    show();
    const region = screen.getByRole('region', { name: 'Topology' });
    const table = within(region).getByRole('table', { name: 'Routes grouped by listener' });
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual([
      'Route',
      'Match',
      'Pipeline',
      'Upstreams',
      'Live',
    ]);
    const orders = table.querySelector('tr[data-route="orders"]')!;
    expect(orders.querySelector('th[scope="row"]')).toHaveTextContent('orders');
    expect(within(orders as HTMLElement).getByRole('link', { name: 'orders' })).toHaveAttribute('href', '/routes/orders');
  });

  it('groups routes under listener header rows in the order HTTPS, HTTP, gRPC, then unknown listeners', () => {
    show();
    const heads = bodies().map(headerText);
    expect(heads).toHaveLength(3);
    expect(heads[0]).toContain('secure');
    expect(heads[1]).toContain('edge');
    expect(heads[2]).toBe('Unknown listener gone');
    const [secure, edge, gone] = bodies();
    expect(routeRows(secure!).map((r) => r.getAttribute('data-route'))).toEqual(['site']);
    expect(routeRows(edge!).map((r) => r.getAttribute('data-route'))).toEqual(['orders']);
    expect(routeRows(gone!).map((r) => r.getAttribute('data-route'))).toEqual(['legacy']);
  });

  it('writes the protocol chip, the address, the stream kinds and the route count in a listener header', () => {
    show();
    const [secure, edge] = bodies();
    expect(headerText(secure!)).toContain('HTTPS');
    expect(headerText(secure!)).toContain('0.0.0.0:8443');
    expect(headerText(secure!)).toContain('WebSocket, SSE');
    expect(headerText(secure!)).toContain('1 route');
    expect(headerText(edge!)).toContain('gRPC');
    expect(headerText(edge!)).toContain('0.0.0.0:8080');
    expect(headerText(edge!)).toContain('gRPC, WebSocket, SSE');
  });

  it('writes the transport of every listener in its header', () => {
    show();
    const [secure, edge] = bodies();
    expect(headerText(secure!)).toContain('HTTPS · HTTP/1.1');
    expect(headerText(edge!)).toContain('HTTP · h2c');
  });

  it('calls an h2c listener without gRPC a gRPC / HTTP/2 one and still writes its transport', () => {
    const config = trafficFixture();
    config.spec.listeners.push({ id: 'h2c-plain', address: '0.0.0.0:9999', protocol: 'HTTP', http2: true });
    show(config);
    const heads = bodies().map(headerText);
    const plain = heads.find((h) => h.includes('h2c-plain'))!;
    expect(plain).toContain('gRPC / HTTP/2');
    expect(plain).toContain('HTTP · h2c');
    expect(plain).toContain('No streams');
    expect(heads.find((h) => h.startsWith('secure'))).toContain('HTTPS');
    expect(heads.find((h) => h.startsWith('secure'))).not.toContain('gRPC');
  });

  it('shows the warning tone on an unknown listener and one "No routes" row for a listener without routes', () => {
    const config = trafficFixture();
    config.spec.routes = config.spec.routes.filter((r) => r.id !== 'site');
    show(config);
    const [secure, , gone] = bodies();
    expect(secure!.querySelector('tr:nth-child(2)')).toHaveTextContent('No routes');
    expect(routeRows(secure!)).toHaveLength(0);
    expect(gone!.querySelector('tr:first-child')?.className).toMatch(/unknown/);
  });

  it('says there is nothing to list for a draft without listeners and routes', () => {
    const config = trafficFixture();
    config.spec.listeners = [];
    config.spec.routes = [];
    show(config);
    expect(screen.getByText('No listeners or routes in the draft.')).toBeInTheDocument();
    expect(screen.queryByRole('table')).toBeNull();
  });

  it('describes the match: method chips, the host or "Any host", and the path with its full text in the title', () => {
    show();
    const orders = screen.getByRole('table').querySelector('tr[data-route="orders"]')!;
    expect(orders).toHaveTextContent('POST');
    expect(orders).toHaveTextContent('api.example.org');
    expect(within(orders as HTMLElement).getByTitle('prefix /orders')).toHaveTextContent('prefix /orders');
    const legacy = screen.getByRole('table').querySelector('tr[data-route="legacy"]')!;
    expect(legacy).toHaveTextContent('Any host');
  });

  it('shows every method of a route as its own chip, however many there are', () => {
    const config = trafficFixture();
    config.spec.routes.find((r) => r.id === 'orders')!.matches[0]!.methods = ['GET', 'POST', 'PUT', 'DELETE', 'PATCH'];
    show(config);
    const cell = screen.getByRole('table').querySelector('tr[data-route="orders"] td[data-label="Match"]') as HTMLElement;
    for (const method of ['GET', 'POST', 'PUT', 'DELETE', 'PATCH']) expect(within(cell).getByText(method)).toBeInTheDocument();
    expect(within(cell).queryByText(/^\+\d/)).toBeNull();
  });

  it('lists every path of a route with several matches, and finds the route by a later one', async () => {
    const config = trafficFixture();
    config.spec.routes.find((r) => r.id === 'orders')!.matches.push({ path: { type: 'Exact', value: '/v2/health' }, methods: [] });
    const user = show(config);
    const cell = screen.getByRole('table').querySelector('tr[data-route="orders"] td[data-label="Match"]') as HTMLElement;
    expect(cell).toHaveTextContent('prefix /orders');
    expect(within(cell).getByText('/v2/health')).toBeInTheDocument();
    await user.type(screen.getByRole('searchbox', { name: 'Search routes' }), '/v2');
    expect(screen.getByRole('status')).toHaveTextContent('1 of 3 routes');
    expect(Array.from(screen.getByRole('table').querySelectorAll('tr[data-route]')).map((r) => r.getAttribute('data-route'))).toEqual(['orders']);
  });

  it('gives every upstream of a route its id, a weight bar and its share in percent', () => {
    show();
    const orders = screen.getByRole('table').querySelector('tr[data-route="orders"]')!;
    const items = within(orders as HTMLElement).getAllByRole('listitem');
    expect(items.map((li) => li.textContent)).toEqual(['grpc-orders75%', 'web25%']);
    expect(orders.querySelectorAll('[data-bar]')).toHaveLength(2);
  });

  it('shows one chip per pipeline step with the ids in its tooltip, and folds a fourth into "+1"', () => {
    show();
    const orders = screen.getByRole('table').querySelector('tr[data-route="orders"]')! as HTMLElement;
    expect(within(orders).getByTitle('JWT: login')).toHaveTextContent('JWT');
    expect(within(orders).getByTitle('Rate limit: per-user')).toHaveTextContent('Rate limit');
    expect(within(orders).getByTitle('Lua: add-header')).toHaveTextContent('Lua');
    expect(within(orders).queryByText(/^\+\d/)).toBeNull();
    // The ids are text too, not only a tooltip: a keyboard or screen reader user reads them.
    expect(within(orders).getByText(': login')).toHaveClass('visually-hidden');
    expect(within(orders).getByText(': per-user')).toHaveClass('visually-hidden');
    expect(within(orders).getByText(': add-header')).toHaveClass('visually-hidden');

    const config = trafficFixture();
    config.spec.plugins.push({ id: 'enrich', kind: 'python', server: 'enrich', plugin: 'tier', config: {}, owned_headers: ['x-tier'] });
    config.spec.routes.find((r) => r.id === 'orders')!.plugin_ids = ['add-header', 'enrich'];
    document.body.innerHTML = '';
    show(config);
    const wide = screen.getByRole('table').querySelector('tr[data-route="orders"]')! as HTMLElement;
    expect(within(wide).getByText('+1')).toBeInTheDocument();
    expect(within(wide).getByTitle('Python: enrich')).toHaveTextContent('+1');
    // The folded step is named in text, not only in the tooltip.
    expect(within(wide).getByText(': Python: enrich')).toHaveClass('visually-hidden');
    expect(within(wide).getByText('JWT')).toBeInTheDocument();
  });

  it('names the API key, introspection and client certificate steps in the chips and their tooltips', () => {
    const config = trafficFixture();
    config.spec.policies.push(
      { id: 'partner-key', kind: 'api_key', credential_set: 'partner-keys' },
      { id: 'mtls', kind: 'client_cert', mappings: [{ san_dns: 'client.example.org', consumer: 'acme' }] },
      {
        id: 'opaque',
        kind: 'introspection',
        endpoint: 'https://idp.example.org/introspect',
        issuer: 'https://idp.example.org/',
        audience: 'orders',
        client_auth: { type: 'bearer', token_ref: 'introspection-token' },
      },
    );
    config.spec.routes.find((r) => r.id === 'orders')!.policy_ids = ['partner-key', 'mtls', 'opaque'];
    show(config);
    const orders = screen.getByRole('table').querySelector('tr[data-route="orders"]')! as HTMLElement;
    // Four steps: the three authentication steps take the three chips and the Lua step folds into "+1".
    expect(within(orders).getByTitle('Introspection: opaque')).toHaveTextContent('Introspection');
    expect(within(orders).getByTitle('API key: partner-key')).toHaveTextContent('API key');
    expect(within(orders).getByTitle('Client certificate: mtls')).toHaveTextContent('Client certificate');
    expect(within(orders).getByText(': opaque')).toHaveClass('visually-hidden');
  });

  it('says "No policies" for a route without a pipeline', () => {
    show();
    const legacy = screen.getByRole('table').querySelector('tr[data-route="legacy"]')!;
    expect(legacy).toHaveTextContent('No policies');
  });

  it('reads "—" for the live column without a feed, never 0', () => {
    show();
    const orders = screen.getByRole('table').querySelector('tr[data-route="orders"]') as HTMLElement;
    const live = orders.querySelector('td[data-label="Live"]')!;
    expect(live).toHaveTextContent('—');
    expect(live).not.toHaveTextContent('0');
    expect(screen.queryByText(/req\/s/)).toBeNull();
  });

  it('writes req/s, the 5xx share and p95 from a feed, with "≥" when p95 is capped, and totals per listener', () => {
    const feed: TrafficFeed = {
      observedAt: '2026-12-13T12:00:00Z',
      windowSeconds: 300,
      routes: {
        orders: { requestsPerSecond: 120, errorRate: 0.02, p95LatencyMs: 41 },
        site: { requestsPerSecond: 5, errorRate: 0, p95LatencyMs: 30_000, p95Capped: true },
      },
    };
    show(trafficFixture(), feed);
    const orders = screen.getByRole('table').querySelector('tr[data-route="orders"] td[data-label="Live"]')!;
    expect(orders).toHaveTextContent('120 req/s');
    expect(orders).toHaveTextContent('2% 5xx');
    expect(orders).toHaveTextContent('p95 41 ms');
    const site = screen.getByRole('table').querySelector('tr[data-route="site"] td[data-label="Live"]')!;
    expect(site).toHaveTextContent('0% 5xx');
    expect(site).toHaveTextContent('p95 ≥ 30000 ms');
    // A route the feed does not know stays "—".
    expect(screen.getByRole('table').querySelector('tr[data-route="legacy"] td[data-label="Live"]')).toHaveTextContent('—');
    const [secure, edge] = bodies();
    expect(headerText(secure!)).toContain('5 req/s total');
    expect(headerText(edge!)).toContain('120 req/s total');
  });

  it('filters by route id, host, path or upstream id ignoring case, and counts "N of M routes"', async () => {
    const user = show();
    const search = screen.getByRole('searchbox', { name: 'Search routes' });
    expect(screen.getByRole('status')).toHaveTextContent('3 of 3 routes');

    await user.type(search, 'GRPC-ORD');
    expect(screen.getByRole('status')).toHaveTextContent('1 of 3 routes');
    expect(screen.getByRole('table').querySelectorAll('tr[data-route]')).toHaveLength(1);
    // Listeners without a matching route leave the table while searching.
    expect(bodies()).toHaveLength(1);

    await user.clear(search);
    await user.type(search, 'WWW.EXAMPLE');
    expect(Array.from(screen.getByRole('table').querySelectorAll('tr[data-route]')).map((r) => r.getAttribute('data-route'))).toEqual(['site']);

    await user.clear(search);
    await user.type(search, '/old');
    expect(screen.getByRole('status')).toHaveTextContent('1 of 3 routes');

    await user.clear(search);
    await user.type(search, 'zzz');
    expect(screen.getByRole('status')).toHaveTextContent('0 of 3 routes');
    expect(screen.getByText('No route matches this search.')).toBeInTheDocument();
    expect(screen.queryByRole('table')).toBeNull();

    await user.clear(search);
    expect(screen.getByRole('status')).toHaveTextContent('3 of 3 routes');
  });

  it('lists every listener and route of the demonstration configuration', () => {
    const demo = loadDemoConfig();
    show(demo);
    const table = within(screen.getByRole('table'));
    for (const route of demo.spec.routes) {
      expect(table.getByRole('link', { name: route.id })).toHaveAttribute('href', `/routes/${route.id}`);
    }
    expect(screen.getByRole('status')).toHaveTextContent(`${demo.spec.routes.length} of ${demo.spec.routes.length} routes`);
  });
});

describe('TopologyTable on narrow screens', () => {
  const css = readFileSync(resolve(__dirname, 'TopologyTable.module.css'), 'utf8');
  const narrow = css.slice(css.indexOf('@media (max-width: 899px)'));

  it('has a rule below 900 px that stacks each route into a block', () => {
    expect(css).toContain('@media (max-width: 899px)');
    expect(narrow).toMatch(/\.routeRow\s*\{[^}]*display:\s*block/);
    expect(narrow).toMatch(/td::before[\s\S]*content:\s*attr\(data-label\)/);
    // The column headers are hidden visually, not removed: the labels move into each cell.
    expect(narrow).toMatch(/thead[\s\S]*clip/);
  });

  it('lets the path wrap instead of clipping it', () => {
    expect(css).toMatch(/\.path\s*\{[^}]*overflow-wrap:\s*anywhere/);
    expect(css).not.toMatch(/\.path\s*\{[^}]*(text-overflow|white-space:\s*nowrap)/);
  });

  it('gives the upstream id a line of its own in a stacked block, with the bar below it', () => {
    expect(narrow).toMatch(/\.routeRow \.upstreams li\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)\s+4ch/);
    expect(narrow).toMatch(/\.routeRow \.upstreams li > \.bar\s*\{[^}]*grid-column:\s*1 \/ -1/);
  });

  it('keeps the selected, lit and focused states visible in the stacked block', () => {
    // The selected marker is a shadow on the first cell; once the row is a block, on the row itself.
    expect(css).toMatch(/\.selected > :first-child\s*\{[^}]*box-shadow:\s*inset/);
    expect(narrow).toMatch(/\.selected\s*\{[^}]*box-shadow:\s*inset/);
    // Never on the row of the wide table: not every engine paints it there.
    expect(css.slice(0, css.indexOf('@media (max-width: 899px)'))).not.toMatch(/\.selected\s*\{[^}]*box-shadow/);
    // The focus ring is drawn on the row itself, inside its box, so the stacked block keeps it.
    expect(css).toMatch(/\.routeRow:focus-visible\s*\{[^}]*outline:\s*3px[^}]*outline-offset:\s*-3px/);
    expect(narrow).not.toMatch(/\.routeRow:focus-visible/);
    // Forced colours remove shadows and backgrounds: the marker falls back to a border.
    expect(css).toMatch(/@media \(forced-colors: active\)\s*\{\s*\.selected > :first-child\s*\{[^}]*border-inline-start/);
    expect(css).toMatch(/@media \(forced-colors: active\) and \(max-width: 899px\)\s*\{\s*\.selected\s*\{[^}]*border-inline-start/);
  });

  it('labels every cell of a route row, so the stacked block reads label then value', () => {
    show();
    const cells = Array.from(screen.getByRole('table').querySelectorAll('tr[data-route] > :is(th, td)'));
    expect(cells.length).toBeGreaterThan(0);
    for (const cell of cells) expect(cell.getAttribute('data-label')).toMatch(/^(Route|Match|Pipeline|Upstreams|Live)$/);
  });

  it('keeps the table roles in the markup, because a block layout can drop them', () => {
    show();
    const table = screen.getByRole('table');
    expect(table).toHaveAttribute('role', 'table');
    for (const part of table.querySelectorAll('thead, tbody')) expect(part).toHaveAttribute('role', 'rowgroup');
    for (const row of table.querySelectorAll('tr')) expect(row).toHaveAttribute('role', 'row');
    for (const head of table.querySelectorAll('thead th')) expect(head).toHaveAttribute('role', 'columnheader');
    for (const head of table.querySelectorAll('tbody th')) expect(head).toHaveAttribute('role', 'rowheader');
    for (const cell of table.querySelectorAll('td')) expect(cell).toHaveAttribute('role', 'cell');
  });

  it('uses only the existing colour tokens', () => {
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\brgba?\(|\bhsla?\(/);
  });
});

describe('TopologyTable accessible names', () => {
  it('names the search box, announces the count politely and keeps every route link named by its id', () => {
    show();
    expect(screen.getByRole('searchbox', { name: 'Search routes' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('3 of 3 routes');
    for (const id of ['orders', 'site', 'legacy']) {
      // The upstream cards below also link the routes that use them: the table's own link is the one in the row header.
      const row = screen.getByRole('table').querySelector(`tr[data-route="${id}"]`) as HTMLElement;
      expect(within(row).getByRole('link', { name: id })).toBeInTheDocument();
    }
  });

  it('describes how to select a route: the table points at a hint naming the keys', () => {
    show();
    const table = screen.getByRole('table');
    const hint = document.getElementById(table.getAttribute('aria-describedby')!);
    expect(hint).toHaveTextContent('Press Enter or Space on a route row');
    expect(hint).toHaveTextContent('Escape');
    expect(table).toHaveAccessibleDescription(/Enter or Space/);
  });

  it('gives each upstream bar no accessible name of its own: the share is text next to it', () => {
    show();
    for (const bar of document.querySelectorAll('[data-bar]')) expect(bar).toHaveAttribute('aria-hidden', 'true');
  });
});
