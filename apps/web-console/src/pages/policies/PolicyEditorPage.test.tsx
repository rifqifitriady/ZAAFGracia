import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

/** The facts (dt/dd pairs) of one policy card on the policies page. */
function facts(policyId: string): Record<string, string> {
  const card = screen.getByRole('heading', { name: policyId }).closest('li')!;
  return Object.fromEntries(
    Array.from(card.querySelectorAll('dl > div')).map((row) => [
      row.querySelector('dt')!.textContent,
      row.querySelector('dd')!.textContent,
    ]),
  );
}

describe('IP access editor', () => {
  it('creates a policy from one range per line', async () => {
    const { user, router } = renderApp('/policies/new/ip_access');
    await screen.findByRole('heading', { level: 1, name: 'New IP access' });
    await user.type(screen.getByLabelText('Policy ID'), 'office');
    const allow = screen.getByLabelText('Allow');
    expect(allow).toHaveAccessibleDescription(
      'One address or range per line. Leave empty to allow everyone who is not denied.',
    );
    expect(screen.getByLabelText('Deny')).toHaveAccessibleDescription('Deny always wins over Allow.');
    await user.type(allow, '203.0.113.0/24{Enter}{Enter}2001:db8:ff::/48');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'office' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/policies');
    expect(facts('office')).toMatchObject({ Allow: '2 ranges', Deny: 'None' });
  });

  it('shows an entry issue under the list with the line it is on', async () => {
    const { user, router } = renderApp('/policies/new/ip_access');
    await user.type(await screen.findByLabelText('Policy ID'), 'office');
    await user.type(screen.getByLabelText('Allow'), '10.0.0.0/8{Enter}192.0.2.0/24');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: 'office' });
    await act(() => router.navigate('/policies/office/edit'));
    const allow = await screen.findByLabelText('Allow');
    expect(allow).toHaveAttribute('aria-invalid', 'false');
    // The blank third line is not an entry: the bad entry is the third one, on line 4.
    await user.type(allow, '{Enter}{Enter}not-an-ip');
    expect(allow).toHaveAttribute('aria-invalid', 'true');
    expect(allow).toHaveAccessibleDescription(
      /Line 4: Must be an IPv4 or IPv6 address or CIDR range, such as 10\.0\.0\.0\/8 or 2001:db8::\/32\./,
    );
  });

  it('asks for at least one range in Allow or Deny', async () => {
    const { user, router } = renderApp('/policies/new/ip_access');
    await user.type(await screen.findByLabelText('Policy ID'), 'nobody');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('heading', { name: 'nobody' });
    expect(facts('nobody')).toMatchObject({ Allow: 'Everyone not denied', Deny: 'None' });
    await act(() => router.navigate('/policies/nobody/edit'));
    expect(await screen.findByText('Add at least one range to Allow or Deny.')).toBeInTheDocument();
  });
});

describe('CORS editor', () => {
  it('flags a wildcard origin with credentials at once, without blocking', async () => {
    const { user } = renderApp('/policies/new/cors');
    expect(
      await screen.findByText(
        "Preflight requests are answered by the gateway; the actual request still needs this route's authentication.",
      ),
    ).toBeInTheDocument();
    const origins = screen.getByLabelText('Origins');
    await user.type(origins, '*');
    const credentials = screen.getByLabelText('Allow credentials');
    expect(credentials).toHaveAccessibleDescription(
      'Lets browsers send cookies and Authorization. Not possible with *.',
    );
    await user.click(credentials);
    expect(origins).toHaveAccessibleDescription(
      /A wildcard origin cannot be used with credentials\. List the origins instead\./,
    );
    await user.click(credentials);
    expect(origins).not.toHaveAccessibleDescription(/wildcard origin/);
  });

  it('creates a policy with methods, lowercased headers and a max age', async () => {
    const { user, router } = renderApp('/policies/new/cors');
    await user.type(await screen.findByLabelText('Policy ID'), 'web');
    expect(screen.getByRole('checkbox', { name: 'GET' })).toBeChecked();
    await user.click(screen.getByRole('checkbox', { name: 'POST' }));
    await user.type(screen.getByLabelText('Origins'), 'https://app.example.com{Enter}http://localhost:5173');
    await user.type(screen.getByLabelText('Allowed request headers'), 'Content-Type{Enter}Authorization');
    await user.type(screen.getByLabelText('Preflight cache (seconds)'), '600');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('heading', { name: 'web' })).toBeInTheDocument();
    expect(facts('web')).toMatchObject({
      Origins: 'https://app.example.com, http://localhost:5173',
      Methods: 'GET, POST',
      Credentials: 'No',
    });
    expect(screen.getByRole('status')).toHaveTextContent('No structural issues');
    await act(() => router.navigate('/policies/web/edit'));
    expect(await screen.findByLabelText('Allowed request headers')).toHaveValue('content-type\nauthorization');
    expect(screen.getByLabelText('Preflight cache (seconds)')).toHaveValue('600');
  });

  it('blocks a max age that is not a whole number', async () => {
    const { user, router } = renderApp('/policies/new/cors');
    await user.type(await screen.findByLabelText('Policy ID'), 'web');
    const maxAge = screen.getByLabelText('Preflight cache (seconds)');
    await user.type(maxAge, '1.5');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/policies/new/cors');
    expect(maxAge).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Preflight cache (seconds) must be a whole number');
  });
});
