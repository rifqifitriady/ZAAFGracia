import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { GatewayConfig } from '../contract/native-config';
import { loadExampleConfig } from '../draft/example';
import { fakeApi } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';
import { renderWithDraft } from '../test/renderWithDraft';
import { OverviewPage } from './OverviewPage';

const changesCard = () => screen.getByRole('region', { name: 'Draft changes' });
const coverageCard = () => screen.getByRole('region', { name: 'Coverage' });
const quickActions = () => screen.getByRole('region', { name: 'Quick actions' });

/** The example with `count` extra upstreams, upstream-1 … upstream-N. */
function withUpstreams(count: number): GatewayConfig {
  const draft = loadExampleConfig();
  for (let n = 1; n <= count; n++) {
    draft.spec.backends.push({ ...structuredClone(draft.spec.backends[0]!), id: `upstream-${n}` });
  }
  return draft;
}

describe('Overview', () => {
  it('shows configuration counts and the disconnected banner, no traffic metrics', async () => {
    renderApp('/');
    expect(await screen.findByText('No gateway is connected. Configuration changes are not live.')).toBeInTheDocument();
    const main = screen.getByRole('main');
    const count = (label: string) => within(main).getByText(label).nextElementSibling?.textContent;
    expect(count('Listeners')).toBe('1');
    expect(count('Routes')).toBe('1');
    expect(count('Upstreams')).toBe('1');
    expect(count('Policies')).toBe('1');
    expect(count('Plugins')).toBe('0');
    expect(within(main).queryByText(/req\/s|latency|error rate/i)).toBeNull();
  });

  describe('Draft changes', () => {
    it('compares with the example in example mode and with the base file in local mode', async () => {
      renderApp('/');
      expect(await screen.findByText('Compared with the example configuration')).toBeInTheDocument();
      expect(within(changesCard()).getByText('No changes yet. The draft matches its starting point.')).toBeInTheDocument();
    });

    it('compares with the base file in local mode', async () => {
      renderApp('/', fakeApi());
      expect(await screen.findByText('Compared with the base file')).toBeInTheDocument();
    });

    it('lists changed and added items with links to them', () => {
      const draft = withUpstreams(1);
      draft.spec.routes[0]!.hostnames = ['changed.localhost'];
      renderWithDraft(<OverviewPage />, draft);
      const items = within(changesCard()).getAllByRole('listitem');
      expect(items.map((item) => item.textContent)).toEqual(['ChangedRouteecho-route', 'AddedUpstreamupstream-1']);
      expect(within(items[0]!).getByRole('link', { name: 'echo-route' })).toHaveAttribute('href', '/routes/echo-route');
      expect(within(items[1]!).getByRole('link', { name: 'upstream-1' })).toHaveAttribute('href', '/upstreams/upstream-1/edit');
    });

    it('shows a removed item without a link', () => {
      const draft = loadExampleConfig();
      draft.spec.routes = [];
      renderWithDraft(<OverviewPage />, draft);
      const [item] = within(changesCard()).getAllByRole('listitem');
      expect(item).toHaveTextContent('RemovedRouteecho-route');
      expect(within(item!).queryByRole('link')).toBeNull();
    });

    it('shows at most eight changes and counts the rest', () => {
      renderWithDraft(<OverviewPage />, withUpstreams(10));
      const card = changesCard();
      expect(within(card).getAllByRole('link')).toHaveLength(8);
      expect(within(card).getByText('2 more changes')).toBeInTheDocument();
      expect(within(card).queryByText('upstream-9')).toBeNull();
    });
  });

  describe('Coverage', () => {
    it('writes each ratio as text', () => {
      const draft = withUpstreams(1);
      draft.spec.routes.push({ ...structuredClone(draft.spec.routes[0]!), id: 'open-route', policy_ids: [] });
      renderWithDraft(<OverviewPage />, draft);
      const card = coverageCard();
      expect(within(card).getByText('Routes with a policy').nextElementSibling).toHaveTextContent('1 of 2');
      expect(within(card).getByText('Upstreams in use').nextElementSibling).toHaveTextContent('1 of 2');
      expect(within(card).getByText('Policies in use').nextElementSibling).toHaveTextContent('1 of 1');
    });

    it('says when there is nothing to count', () => {
      const draft = loadExampleConfig();
      draft.spec.routes = [];
      draft.spec.backends = [];
      draft.spec.policies = [];
      renderWithDraft(<OverviewPage />, draft);
      const card = coverageCard();
      expect(within(card).getByText('No routes in the draft')).toBeInTheDocument();
      expect(within(card).getByText('No upstreams in the draft')).toBeInTheDocument();
      expect(within(card).getByText('No policies in the draft')).toBeInTheDocument();
    });
  });

  describe('Quick actions', () => {
    it('offers only actions that work in example mode', async () => {
      renderApp('/');
      await screen.findByText('Compared with the example configuration');
      const tiles = quickActions();
      expect(within(tiles).queryByRole('button', { name: 'Validate draft' })).toBeNull();
      expect(within(tiles).queryByRole('link', { name: 'Explain a request' })).toBeNull();
      expect(within(tiles).getByRole('button', { name: 'Export draft' })).toBeEnabled();
      expect(within(tiles).getByRole('link', { name: 'Add route' })).toHaveAttribute('href', '/routes/new');
      expect(within(tiles).getByRole('link', { name: 'Add upstream' })).toHaveAttribute('href', '/upstreams/new');
      expect(within(tiles).getByRole('link', { name: 'Add rate limit' })).toHaveAttribute('href', '/policies/new/local_rate_limit');
    });

    it('validates the draft and opens Explain in local mode', async () => {
      const api = fakeApi();
      const { user } = renderApp('/', api);
      await screen.findByText('Compared with the base file');
      const tiles = quickActions();
      expect(within(tiles).getByRole('link', { name: 'Explain a request' })).toHaveAttribute('href', '/explain');
      await user.click(within(tiles).getByRole('button', { name: 'Validate draft' }));
      expect(api.validate).toHaveBeenCalledTimes(1);
      await waitFor(() =>
        expect(screen.getAllByRole('status').find((s) => s.textContent?.startsWith('Rust compiler'))).toHaveTextContent('No errors'),
      );
    });
  });
});
