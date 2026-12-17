import { act, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../api/client';
import { fakeManagedApi, meWith } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';
import { ACCESS_REFETCH_AFTER_MS, loginHref } from './ManagedRoot';

const unauthenticated = (body: Record<string, unknown>) => new ApiError(401, 'unauthenticated', 'x', { mode: 'managed', ...body });

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  window.history.pushState({}, '', '/');
});

const blurAndFocusAfter = (ms: number) => {
  const now = Date.now();
  const clock = vi.spyOn(Date, 'now');
  clock.mockReturnValue(now);
  act(() => void window.dispatchEvent(new Event('blur')));
  clock.mockReturnValue(now + ms);
  act(() => void window.dispatchEvent(new Event('focus')));
};

describe('loginHref', () => {
  it('returns to the set list from the sign-in route itself, and never to another site', () => {
    expect(loginHref('/auth/login', { pathname: '/signin', search: '?error=access_denied' })).toBe('/auth/login?return=%2F');
    expect(loginHref('/auth/login', { pathname: '//evil.example/x', search: '' })).toBe('/auth/login?return=%2F');
    expect(loginHref('/auth/login', { pathname: '/a\\b', search: '' })).toBe('/auth/login?return=%2F');
  });
});

describe('the addresses the server names', () => {
  it('refuses a sign-in address that is not the sign-in path: a fixed error, no link, and Try again', async () => {
    const api = fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated({ login_url: 'https://evil.example/auth/login' })) });
    const { container } = renderManaged('/', api);
    expect(await screen.findByRole('alert')).toHaveTextContent('The sign-in address from the console server was not accepted.');
    expect(screen.queryByRole('link', { name: 'Sign in with your organisation account' })).toBeNull();
    expect(container.innerHTML).not.toContain('evil.example');
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it.each(['javascript:alert(1)', '//evil.example/auth/login', '/auth/login?x=1', 7])('refuses the sign-in address %s', async (loginUrl) => {
    const api = fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated({ login_url: loginUrl })) });
    renderManaged('/', api);
    expect(await screen.findByRole('alert')).toHaveTextContent('The sign-in address from the console server was not accepted.');
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('uses the sign-in path when the server names none', async () => {
    renderManaged('/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated({})) }));
    expect(await screen.findByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute('href', '/auth/login?return=%2F');
  });

  it('shows fixed text for a busy sign-in, never what the server wrote', async () => {
    window.history.pushState({}, '', '/signin?error=console_busy');
    renderManaged('/signin', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated({ login_url: '/auth/login' })) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Too many sign-in attempts. Try again in a moment.');
    expect(screen.getByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute('href', '/auth/login?return=%2F');
  });

  it.each(['javascript:alert(1)', 'https://user:secret@idp.example/logout', 'http://idp.example/logout', '//evil.example'])(
    'does not navigate to the sign-out address %s: it says why, and shows the sign-in page',
    async (logoutUrl) => {
      const assign = vi.fn();
      const api = fakeManagedApi({ logout: async () => logoutUrl });
      const { user } = renderManaged('/', api, assign);
      await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
      await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
      expect(await screen.findByRole('alert')).toHaveTextContent('You were signed out, but the identity provider’s sign-out page was not opened because its address was not accepted.');
      expect(assign).not.toHaveBeenCalled();
      expect(screen.getByRole('link', { name: 'Sign in with your organisation account' })).toHaveAttribute('href', '/auth/login?return=%2F');
    },
  );

  it('goes on to a sign-out address of this origin', async () => {
    const assign = vi.fn();
    const { user } = renderManaged('/', fakeManagedApi({ logout: async () => '/signin' }), assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/signin'));
  });

  it('stays signed in and says so when signing out got no answer', async () => {
    const assign = vi.fn();
    const api = fakeManagedApi({ logout: async () => Promise.reject(new NoAnswer()) });
    const { user } = renderManaged('/', api, assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Signing out did not work. Try again.');
    expect(assign).not.toHaveBeenCalled();
    expect(screen.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
  });
});

describe('the sign-in route', () => {
  it('leaves a signed-in user on the set list', async () => {
    window.history.pushState({}, '', '/signin?error=access_denied');
    const { router } = renderManaged('/signin?error=access_denied', fakeManagedApi());
    expect(await screen.findByRole('heading', { name: 'Deployment sets' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/');
  });
});

describe('the header', () => {
  it('offers Publish inside a set only, where it needs a set', async () => {
    renderManaged('/', fakeManagedApi());
    await screen.findByRole('heading', { name: 'Deployment sets' });
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
  });

  it('names the reason when a publisher cannot publish from the console yet', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({}, 'publisher'));
    expect(await screen.findByRole('button', { name: 'Publish' })).toHaveAccessibleDescription('Publishing from the console is not available yet.');
  });

  it('says no role on a set where the account has none', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({}, null));
    expect(await screen.findByText('Your role: No role')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish' })).toHaveAccessibleDescription('Requires publisher role. Your role on this set: none.');
  });

  it('shows no role badge at the root for an account without a global role', async () => {
    renderManaged('/', fakeManagedApi());
    await screen.findByRole('heading', { name: 'Deployment sets' });
    expect(within(screen.getByRole('banner')).queryByText(/Your role/)).toBeNull();
  });
});

describe('an identity provider that is down', () => {
  it('keeps the page, says the access may be out of date, and retries by itself as a background read', async () => {
    let calls = 0;
    const api = fakeManagedApi({
      getMe: async () => {
        calls += 1;
        if (calls === 2) throw new ApiError(503, 'idp_unavailable', 'x', {}, 5);
        return meWith('viewer');
      },
    });
    renderManaged('/', api);
    await screen.findByRole('heading', { name: 'Deployment sets' });
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(api.getMe).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('status')).toHaveTextContent('Your access information may be out of date. Retrying…');
    expect(screen.queryByRole('heading', { name: 'Your session ended' })).toBeNull();
    expect(screen.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();

    await act(async () => void (await vi.advanceTimersByTimeAsync(4999)));
    expect(api.getMe).toHaveBeenCalledTimes(2);
    await act(async () => void (await vi.advanceTimersByTimeAsync(1)));
    expect(api.getMe).toHaveBeenCalledTimes(3);
    // A timer is a poll: it carries the mark; the call the user made on focus did not.
    expect(api.getMe.mock.calls[1]).toEqual([]);
    expect(api.getMe.mock.calls[2]).toEqual([{ poll: true }]);
    expect(api.listSets.mock.calls[2]).toEqual([{ poll: true }]);
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
  });

  it('offers Try again when the first load meets an identity provider that is down', async () => {
    const api = fakeManagedApi({
      getMe: async () => {
        throw new ApiError(503, 'idp_unavailable', 'x', {}, 30);
      },
    });
    renderManaged('/', api);
    // The first load fails: the console could not load, and Try again is offered.
    expect(await screen.findByRole('alert')).toHaveTextContent('Your identity provider is not reachable.');
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('lets the user refresh the access from the banner', async () => {
    let calls = 0;
    const api = fakeManagedApi({
      getMe: async () => {
        calls += 1;
        if (calls === 2) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    const { user } = renderManaged('/', api);
    await screen.findByRole('heading', { name: 'Deployment sets' });
    blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    const status = await screen.findByRole('status');
    await user.click(within(status).getByRole('button', { name: 'Refresh my access' }));
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull());
    expect(api.getMe).toHaveBeenCalledTimes(3);
    expect(api.getMe.mock.calls[2]).toEqual([]);
  });
});
