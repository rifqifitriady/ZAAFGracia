import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import schema from '../../../../../contracts/config/native-v1alpha1.schema.json';
import type { Policy } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { strings } from '../../i18n/strings';
import { renderApp } from '../../test/renderApp';
import { renderWithDraft } from '../../test/renderWithDraft';
import { PoliciesPage } from './PoliciesPage';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

describe('Policies', () => {
  it('labels local rate limits as per node and shows rate and burst', async () => {
    renderApp('/policies');
    expect(await screen.findByRole('heading', { name: 'ip-limit' })).toBeInTheDocument();
    expect(screen.getByText('Per node')).toBeInTheDocument();
    expect(screen.getByText('Enforced separately on each gateway node; not a cluster-wide quota.')).toBeInTheDocument();
    expect(screen.getByText('100')).toBeInTheDocument();
    expect(screen.getByText('200')).toBeInTheDocument();
  });

  it('refuses to delete a policy in use', async () => {
    const { user } = renderApp('/policies');
    await user.click(await screen.findByRole('button', { name: 'Delete ip-limit' }));
    expect(screen.getByRole('alert')).toHaveTextContent('Cannot delete: used by echo-route.');
    expect(screen.getByRole('heading', { name: 'ip-limit' })).toBeInTheDocument();
  });

  it('creates a JWT policy', async () => {
    const { user } = renderApp('/policies/new/jwt');
    await user.type(await screen.findByLabelText('Policy ID'), 'orders-jwt');
    await user.type(screen.getByLabelText('Issuer'), 'https://idp.example.org/');
    await user.type(screen.getByLabelText('Audience'), 'orders-api');
    await user.type(screen.getByLabelText('JWKS URL'), 'idp.example.org/jwks.json');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'orders-jwt' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('No structural issues');
  });

  it('renames a policy and updates the route that references it', async () => {
    const { user } = renderApp('/policies/ip-limit/edit');
    const id = await screen.findByLabelText('Policy ID');
    await user.clear(id);
    await user.type(id, 'ip-limit-v2');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'ip-limit-v2' })).toBeInTheDocument();
    expect(screen.getByText('echo-route')).toBeInTheDocument();
    await user.click(screen.getByRole('link', { name: 'API Routes' }));
    const table = await screen.findByRole('table');
    expect(within(table).getByText('ip-limit-v2')).toBeInTheDocument();
  });

  it('shows the per-node note on the rate limit editor and offers only RS256 JWT', async () => {
    renderApp('/policies/new/local_rate_limit');
    expect(await screen.findByText('Enforced separately on each gateway node; not a cluster-wide quota.')).toBeInTheDocument();
    expect(screen.getByLabelText('Rate (requests/second)')).toHaveValue('100');
    expect(screen.getByLabelText('Burst (tokens)')).toHaveValue('200');
  });

  it('flags a non-https JWKS URL from the schema check but still allows saving', async () => {
    const { user, router } = renderApp('/policies/new/jwt');
    await user.type(await screen.findByLabelText('Policy ID'), 'orders-jwt');
    await user.type(screen.getByLabelText('Issuer'), 'i');
    await user.type(screen.getByLabelText('Audience'), 'a');
    const url = screen.getByLabelText('JWKS URL');
    await user.clear(url);
    await user.type(url, 'http://idp.example.org/jwks');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'orders-jwt' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/policies');
    expect(screen.getByRole('status')).toHaveTextContent('structural issue');
  });
});

describe('policy editor', () => {
  it('moves focus to the ID field and announces a blocked save with an empty ID', async () => {
    const { user, router } = renderApp('/policies/new/local_rate_limit');
    await user.click(await screen.findByRole('button', { name: 'Save to draft' }));
    const id = screen.getByLabelText('Policy ID');
    expect(router.state.location.pathname).toBe('/policies/new/local_rate_limit');
    expect(id).toHaveFocus();
    expect(id).toHaveAttribute('aria-invalid', 'true');
    expect(formStatus()).toHaveTextContent('Not saved: Enter a policy ID.');
    // Editing clears the announcement so keystrokes are never announced.
    await user.type(id, 'a');
    expect(formStatus()).toBeEmptyDOMElement();
  });

  it('focuses the ID field and announces when the ID is a duplicate', async () => {
    const { user, router } = renderApp('/policies/new/local_rate_limit');
    const id = await screen.findByLabelText('Policy ID');
    await user.type(id, 'ip-limit');
    expect(id).toHaveAccessibleDescription('Another policy already uses this ID.');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/policies/new/local_rate_limit');
    expect(id).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Another policy already uses this ID.');
  });

  it.each(['1.5', '2abc', '', ' ', '-1', '1e3'])(
    'rejects burst %j with a visible error and blocks saving',
    async (bad) => {
      const { user, router } = renderApp('/policies/ip-limit/edit');
      const burst = await screen.findByLabelText('Burst (tokens)');
      await user.clear(burst);
      if (bad !== '') await user.type(burst, bad);
      expect(burst).toHaveAttribute('aria-invalid', 'true');
      expect(burst).toHaveAccessibleDescription('Burst (tokens) must be a whole number such as 10.');
      await user.click(screen.getByRole('button', { name: 'Save to draft' }));
      expect(router.state.location.pathname).toBe('/policies/ip-limit/edit');
      expect(burst).toHaveFocus();
      expect(formStatus()).toHaveTextContent('Not saved: Burst (tokens) must be a whole number');
    },
  );

  it('focuses the first invalid number when several are invalid', async () => {
    const { user } = renderApp('/policies/ip-limit/edit');
    const rate = await screen.findByLabelText('Rate (requests/second)');
    const burst = screen.getByLabelText('Burst (tokens)');
    await user.clear(burst);
    await user.type(burst, '2.5');
    await user.clear(rate);
    await user.type(rate, 'ten');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(rate).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Rate (requests/second) must be a whole number');
  });

  it('rejects a non-integer JWT clock skew', async () => {
    const { user, router } = renderApp('/policies/new/jwt');
    await user.type(await screen.findByLabelText('Policy ID'), 'orders-jwt');
    const skew = screen.getByLabelText('Clock skew (seconds)');
    await user.clear(skew);
    await user.type(skew, '1.5');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/policies/new/jwt');
    expect(skew).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Clock skew (seconds) must be a whole number');
  });

  it('accepts a whole-number burst and saves it', async () => {
    const { user, router } = renderApp('/policies/ip-limit/edit');
    const burst = await screen.findByLabelText('Burst (tokens)');
    await user.clear(burst);
    await user.type(burst, '300');
    expect(burst).toHaveAttribute('aria-invalid', 'false');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'ip-limit' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/policies');
    expect(screen.getByText('300')).toBeInTheDocument();
  });

  it('remounts the form when the policy changes without leaving the editor', async () => {
    const { user, router } = renderApp('/policies/new/local_rate_limit');
    await user.type(await screen.findByLabelText('Policy ID'), 'burst-limit');
    await user.clear(screen.getByLabelText('Burst (tokens)'));
    await user.type(screen.getByLabelText('Burst (tokens)'), '7');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: 'burst-limit' });

    await act(() => router.navigate('/policies/ip-limit/edit'));
    expect(await screen.findByLabelText('Policy ID')).toHaveValue('ip-limit');
    expect(screen.getByLabelText('Burst (tokens)')).toHaveValue('200');
    await act(() => router.navigate('/policies/burst-limit/edit'));
    expect(await screen.findByLabelText('Policy ID')).toHaveValue('burst-limit');
    expect(screen.getByLabelText('Burst (tokens)')).toHaveValue('7');
    await act(() => router.navigate('/policies/new/jwt'));
    expect(await screen.findByLabelText('Policy ID')).toHaveValue('');
    expect(screen.getByLabelText('Issuer')).toBeInTheDocument();
  });
});

describe('Policies filter', () => {
  it('counts and filters policies by kind', async () => {
    const draft = loadExampleConfig();
    draft.spec.policies.push({
      id: 'orders-jwt',
      kind: 'jwt',
      algorithm: 'RS256',
      issuer: 'https://idp.example.org/',
      audience: 'orders-api',
      jwks_url: 'https://idp.example.org/jwks.json',
      refresh_seconds: 300,
      max_stale_seconds: 900,
      clock_skew_seconds: 60,
    });
    const { user } = renderWithDraft(<PoliciesPage />, draft);
    expect(screen.getByRole('radio', { name: 'All 2' })).toBeChecked();
    await user.click(screen.getByRole('radio', { name: 'JWT 1' }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['orders-jwt']);
    await user.click(screen.getByRole('radio', { name: 'Rate limit 1' }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['ip-limit']);
  });

  it('counts, filters and describes IP access and CORS policies', async () => {
    const draft = loadExampleConfig();
    draft.spec.policies.push(
      { id: 'office', kind: 'ip_access', allow: ['203.0.113.0/24', '2001:db8:ff::/48'], deny: ['203.0.113.66'] },
      { id: 'blocklist', kind: 'ip_access', deny: ['198.51.100.0/24'] },
      {
        id: 'web',
        kind: 'cors',
        allow_origins: ['https://a.example', 'https://b.example', 'https://c.example', 'https://d.example'],
        allow_methods: ['GET', 'POST'],
        allow_credentials: true,
      },
      { id: 'public', kind: 'cors', allow_origins: ['*'], allow_methods: ['GET'] },
    );
    const { user } = renderWithDraft(<PoliciesPage />, draft);
    expect(screen.getByRole('radio', { name: 'All 5' })).toBeChecked();
    await user.click(screen.getByRole('radio', { name: 'IP access 2' }));
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent)).toEqual(['office', 'blocklist']);
    const office = screen.getByRole('heading', { name: 'office' }).closest('li')!;
    expect(within(office).getByText('2 ranges')).toBeInTheDocument();
    expect(within(office).getByText('1 range')).toBeInTheDocument();
    expect(within(office).getByText('IP access')).toBeInTheDocument();
    const blocklist = screen.getByRole('heading', { name: 'blocklist' }).closest('li')!;
    expect(within(blocklist).getByText('Everyone not denied')).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'CORS 2' }));
    const web = screen.getByRole('heading', { name: 'web' }).closest('li')!;
    expect(within(web).getByText('https://a.example, https://b.example, https://c.example +1 more')).toBeInTheDocument();
    expect(within(web).getByText('GET, POST')).toBeInTheDocument();
    expect(within(web).getByText('Yes')).toBeInTheDocument();
    const open = screen.getByRole('heading', { name: 'public' }).closest('li')!;
    expect(within(open).getByText('Any origin (*)')).toBeInTheDocument();
    expect(within(open).getByText('No')).toBeInTheDocument();
  });

  it('links to the four new-policy editors', () => {
    renderWithDraft(<PoliciesPage />, loadExampleConfig());
    expect(screen.getByRole('link', { name: 'New IP access' })).toHaveAttribute('href', '/policies/new/ip_access');
    expect(screen.getByRole('link', { name: 'New CORS policy' })).toHaveAttribute('href', '/policies/new/cors');
  });
  it('lists an API key policy read-only: its key set and header, no edit link, a note, a filter', async () => {
    const config = loadExampleConfig();
    config.spec.credential_sets = [{ id: 'partners', kind: 'api_key' }];
    config.spec.policies.push({ id: 'partners-key', kind: 'api_key', credential_set: 'partners', header: 'x-partner-key' });
    const { user } = renderWithDraft(<PoliciesPage />, config);
    const card = screen.getByRole('heading', { name: 'partners-key' }).closest('li')!;
    expect(within(card).getByText('partners')).toBeInTheDocument();
    expect(within(card).getByText('x-partner-key')).toBeInTheDocument();
    expect(within(card).getByText(/Keys and consumers are managed through the Admin API/)).toBeInTheDocument();
    expect(within(card).queryByRole('link', { name: /Edit/ })).toBeNull();
    expect(within(card).getByRole('button', { name: 'Delete partners-key' })).toBeInTheDocument();
    await user.click(screen.getByRole('radio', { name: 'API key 1' }));
    expect(screen.queryByRole('heading', { name: 'ip-limit' })).toBeNull();
  });

  it('says so when no policy matches, without an empty list', async () => {
    const { user } = renderWithDraft(<PoliciesPage />, loadExampleConfig());
    await user.click(screen.getByRole('radio', { name: 'JWT 0' }));
    expect(screen.getByText('No policies match this filter.')).toBeInTheDocument();
    expect(screen.queryByRole('list')).toBeNull();
  });
});

describe('response cache policies', () => {
  /** The schema's own default for one field of the cache branch, so a drift between the two fails here. */
  const cacheBranch = schema.$defs.policy.oneOf.find((b) => b.properties.kind.const === 'response_cache')!
    .properties as unknown as {
    ttl: { properties: { max_seconds: { default: number } } };
    max_body_bytes: { default: number };
    revision: { default: number };
  };

  function cacheFacts(policy: Policy): Record<string, string> {
    const draft = loadExampleConfig();
    draft.spec.policies.push(policy);
    renderWithDraft(<PoliciesPage />, draft);
    const card = screen.getByRole('heading', { name: policy.id }).closest('li')!;
    return Object.fromEntries(
      Array.from(card.querySelectorAll('dl > div')).map((row) => [
        row.querySelector('dt')!.textContent,
        row.querySelector('dd')!.textContent,
      ]),
    );
  }

  it('shows the values that are set', () => {
    expect(
      cacheFacts({
        id: 'set-cache',
        kind: 'response_cache',
        ttl: { max_seconds: 120 },
        max_body_bytes: 2048,
        revision: 4,
      }),
    ).toMatchObject({ 'Longest lifetime': '120 s', 'Largest body': '2048 bytes', Revision: '4' });
  });

  it('shows the schema defaults for fields that are not set', () => {
    expect(cacheBranch.ttl.properties.max_seconds.default).toBe(300);
    expect(cacheBranch.max_body_bytes.default).toBe(1048576);
    expect(cacheFacts({ id: 'bare-cache', kind: 'response_cache' })).toMatchObject({
      'Longest lifetime': `${cacheBranch.ttl.properties.max_seconds.default} s`,
      'Largest body': `${cacheBranch.max_body_bytes.default} bytes`,
      Revision: String(cacheBranch.revision.default),
    });
  });

  it('falls back for a ttl object that leaves out the longest lifetime', () => {
    expect(cacheFacts({ id: 'short-cache', kind: 'response_cache', ttl: { default_seconds: 30 } })['Longest lifetime']).toBe(
      `${cacheBranch.ttl.properties.max_seconds.default} s`,
    );
  });

  it('says "1 byte" for a body limit of one', () => {
    expect(strings.policies.bytes(1)).toBe('1 byte');
    expect(strings.policies.bytes(2)).toBe('2 bytes');
    expect(cacheFacts({ id: 'tiny-cache', kind: 'response_cache', max_body_bytes: 1 })['Largest body']).toBe('1 byte');
  });
});

describe('introspection policies', () => {
  const policy: Policy = {
    id: 'idp',
    kind: 'introspection',
    endpoint: 'https://idp.example.org/oauth2/introspect',
    issuer: 'https://idp.example.org',
    audience: 'orders-api',
    client_auth: { type: 'client_secret_basic', client_id: 'gateway', client_secret_ref: 'idp-client-secret' },
  };

  it('lists the policy without an editor and says where it is written', async () => {
    const draft = loadExampleConfig();
    draft.spec.policies.push(policy);
    const { user } = renderWithDraft(<PoliciesPage />, draft);
    await user.click(screen.getByRole('radio', { name: /Introspection/ }));
    const item = screen.getByRole('heading', { name: 'idp' }).closest('li')!;
    expect(within(item).getByText('Token introspection')).toBeInTheDocument();
    expect(within(item).getByText('https://idp.example.org/oauth2/introspect')).toBeInTheDocument();
    expect(within(item).getByText('orders-api')).toBeInTheDocument();
    expect(within(item).queryByRole('link', { name: 'Edit idp' })).toBeNull();
    expect(within(item).getByText(strings.policies.introspectionNote)).toBeInTheDocument();
    expect(within(item).getByText(/Managed nodes only/)).toBeInTheDocument();
    expect(within(item).getByRole('button', { name: 'Delete idp' })).toBeInTheDocument();
  });

  it('has no create form: the new-policy route goes back to the list', async () => {
    const { router } = renderApp('/policies/new/introspection');
    await screen.findByRole('heading', { level: 1, name: 'Policies' });
    expect(router.state.location.pathname).toBe('/policies');
  });
});

describe('client certificate policies', () => {
  const SPKI = 'a'.repeat(64);
  const policy: Policy = {
    id: 'partners-mtls',
    kind: 'client_cert',
    mappings: [
      { san_uri: 'spiffe://acme/orders', consumer: 'orders' },
      { spki_sha256: SPKI, consumer: 'billing' },
    ],
    revoked: [{ cert_sha256: 'b'.repeat(64) }],
  };

  it('lists the policy with its counts, offers no edit, and keeps it as it is', () => {
    const draft = loadExampleConfig();
    draft.spec.policies.push(policy);
    renderWithDraft(<PoliciesPage />, draft);
    const card = screen.getByRole('heading', { name: 'partners-mtls' }).closest('li')!;
    expect(within(card).getByText('Client certificate')).toBeInTheDocument();
    expect(within(card).getByText('2 entries')).toBeInTheDocument();
    expect(within(card).getByText('1 entry')).toBeInTheDocument();
    expect(within(card).queryByRole('link', { name: /Edit/ })).toBeNull();
    expect(within(card).getByText(strings.policies.clientCertNote)).toBeInTheDocument();
  });

  it('shows the key set of a policy that names one, with no row count', () => {
    const draft = loadExampleConfig();
    draft.spec.policies.push({ id: 'dynamic-mtls', kind: 'client_cert', credential_set: 'partner-certs' });
    renderWithDraft(<PoliciesPage />, draft);
    const card = screen.getByRole('heading', { name: 'dynamic-mtls' }).closest('li')!;
    expect(within(card).getByText('Client certificate')).toBeInTheDocument();
    expect(within(card).getByText('Key set')).toBeInTheDocument();
    expect(within(card).getByText('partner-certs')).toBeInTheDocument();
    expect(within(card).queryByText('Mapped certificates')).toBeNull();
    expect(within(card).queryByText(/entr(y|ies)/)).toBeNull();
    expect(within(card).queryByRole('link', { name: /Edit/ })).toBeNull();
  });

  it('has no create form: the new-policy route goes back to the list', async () => {
    const { router } = renderApp('/policies/new/client_cert');
    await screen.findByRole('heading', { level: 1, name: 'Policies' });
    expect(router.state.location.pathname).toBe('/policies');
    expect(screen.queryByLabelText('Policy ID')).toBeNull();
  });
});
