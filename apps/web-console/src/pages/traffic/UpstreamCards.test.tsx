import { render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { describe, expect, it } from 'vitest';
import { trafficFixture } from '../../traffic/fixture';
import { buildTopology, type TrafficFeed } from '../../traffic/topology';
import { UpstreamCards } from './UpstreamCards';

function show(feed?: TrafficFeed) {
  const { services } = buildTopology(trafficFixture());
  render(
    <MemoryRouter>
      <UpstreamCards services={services} feed={feed} />
    </MemoryRouter>,
  );
}

const card = (id: string) => screen.getByTestId(`upstream-${id}`);

describe('UpstreamCards', () => {
  it('has one card per upstream, in the order the topology lists them', () => {
    show();
    expect(screen.getByRole('heading', { level: 3, name: 'Upstreams' })).toBeInTheDocument();
    expect(screen.getAllByRole('listitem', { name: /^Service / }).map((li) => li.getAttribute('data-testid'))).toEqual([
      'upstream-grpc-orders',
      'upstream-web',
      'upstream-ghost',
      'upstream-spare',
    ]);
  });

  it('links the id, names the transport and the SNI, and lists instances with weight bars', () => {
    show();
    const grpc = within(card('grpc-orders'));
    expect(grpc.getByRole('link', { name: 'grpc-orders' })).toHaveAttribute('href', '/upstreams/grpc-orders/edit');
    expect(grpc.getByText('HTTP/2 over TLS')).toBeInTheDocument();
    expect(grpc.getByText('SNI orders.internal')).toBeInTheDocument();
    expect(grpc.getByText('10.0.0.11:50051')).toBeInTheDocument();
    expect(grpc.getByText('25%')).toBeInTheDocument();
    expect(grpc.getByText('75%')).toBeInTheDocument();
    expect(card('grpc-orders').querySelectorAll('[data-bar]')).toHaveLength(2);
  });

  it('shows a missing upstream in the danger tone, without a link', () => {
    show();
    const ghost = within(card('ghost'));
    expect(ghost.getByText('Not in the draft')).toBeInTheDocument();
    expect(ghost.queryByRole('link', { name: 'ghost' })).toBeNull();
    expect(card('ghost').className).toMatch(/missing/);
  });

  it('names the routes that use an upstream as links, and says so when none does', () => {
    show();
    expect(within(card('web')).getByRole('link', { name: 'orders' })).toHaveAttribute('href', '/routes/orders');
    expect(within(card('web')).getByRole('link', { name: 'site' })).toHaveAttribute('href', '/routes/site');
    expect(within(card('spare')).getByText('Not used by any route')).toBeInTheDocument();
  });

  it('writes a live line only for an upstream the feed knows', () => {
    show({
      observedAt: '2026-12-13T12:00:00Z',
      windowSeconds: 300,
      backends: { web: { requestsPerSecond: 90, errorRate: 0.01, clientErrorRate: 0.02, upstreamFailureRate: 0.1, p95LatencyMs: 12 } },
    });
    expect(within(card('web')).getByText('Live: 90 req/s · 1% errors · 2% 4xx · 10% upstream failures · p95 12 ms')).toBeInTheDocument();
    expect(within(card('spare')).queryByText(/^Live:/)).toBeNull();
  });
});
