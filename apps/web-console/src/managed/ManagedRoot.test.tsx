import { act, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { fakeManagedApi, meWith, session } from '../test/fakeManagedApi';
import { noticeStatuses } from '../test/notices';
import { exampleDraftReads } from '../test/exampleDraft';
import { renderManaged } from '../test/renderManaged';
import { holdDraft } from './heldDraft';
import { ACCESS_REFETCH_AFTER_MS, loginHref } from './ManagedRoot';

const unauthenticated = () => new ApiError(401, 'unauthenticated', 'x', { mode: 'managed', login_url: '/auth/login' });

afterEach(() => {
  window.history.pushState({}, '', '/');
  vi.restoreAllMocks();
});

describe('loginHref', () => {
  it('sends the user back to the page they were on, without a previous error', () => {
    expect(loginHref('/auth/login', { pathname: '/sets/pay/configuration', search: '?tab=x&error=access_denied' })).toBe(
      '/auth/login?return=%2Fsets%2Fpay%2Fconfiguration%3Ftab%3Dx',
    );
    expect(loginHref('/auth/login', { pathname: '/', search: '' })).toBe('/auth/login?return=%2F');
  });
});

describe('sign-in', () => {
  it('shows a sign-in page for a 401 and links to the console server login with the current path', async () => {
    window.history.pushState({}, '', '/sets/payments/');
    renderManaged('/sets/payments/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated()) }));
    expect(screen.getByRole('status')).toHaveTextContent('Loading the console…');
    const link = await screen.findByRole('link', { name: 'Sign in with your organisation account' });
    expect(link).toHaveAttribute('href', '/auth/login?return=%2Fsets%2Fpayments%2F');
    expect(screen.getByRole('heading', { name: 'Sign in' })).toBeInTheDocument();
  });

  it.each([
    ['state_invalid', 'The sign-in attempt expired or did not match this browser. Try again.'],
    ['idp_unavailable', 'Your identity provider is not reachable. Try again in a moment.'],
    ['login_cancelled', 'Sign-in was cancelled.'],
    ['access_denied', 'Your identity provider did not grant access.'],
  ])('shows fixed text for the callback error %s', async (code, text) => {
    window.history.pushState({}, '', `/?error=${code}`);
    renderManaged('/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated()) }));
    expect(await screen.findByRole('alert')).toHaveTextContent(text);
  });

  it('never echoes an unknown error code', async () => {
    window.history.pushState({}, '', '/?error=%3Cimg%20src%3Dx%3E');
    const { container } = renderManaged('/', fakeManagedApi({ getSession: async () => Promise.reject(unauthenticated()) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Sign-in failed. Try again.');
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.textContent).not.toContain('<img');
  });

  it('shows a failure with Try again that loads the console once the server answers', async () => {
    let down = true;
    const api = fakeManagedApi({
      getSession: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return session();
      },
    });
    const { user } = renderManaged('/', api);
    expect(await screen.findByRole('alert')).toHaveTextContent('The console could not load: The control plane is not reachable.');
    down = false;
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('heading', { name: 'Deployment sets' })).toBeInTheDocument();
  });
});

describe('signed in', () => {
  it('shows who is signed in, the role on the set and the set switcher', async () => {
    const assign = vi.fn();
    const { user } = renderManaged('/sets/payments/', fakeManagedApi({ ...exampleDraftReads }, 'editor'), assign);
    expect(await screen.findByRole('heading', { name: 'payments' })).toBeInTheDocument();
    expect(screen.getByText('Your role: Editor')).toBeInTheDocument();
    expect(within(screen.getByRole('banner')).getByText('Vera Viewer')).toBeInTheDocument();
    const switcher = screen.getByRole('combobox', { name: 'Deployment set' });
    expect(switcher).toHaveValue('payments');
    await user.selectOptions(switcher, 'search');
    expect(assign).toHaveBeenCalledWith('/sets/search/');
  });

  it('shows a page for a set that is not visible, without leaking whether it exists', async () => {
    renderManaged('/sets/nope/', fakeManagedApi());
    expect(await screen.findByRole('heading', { name: 'Deployment set not found' })).toBeInTheDocument();
    expect(screen.getByText('There is no deployment set named "nope" that you can see.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to deployment sets' })).toHaveAttribute('href', '/');
  });

  it('shows the global role at the root', async () => {
    const api = fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }) });
    renderManaged('/', api);
    expect(await screen.findByText('Your role: Admin')).toBeInTheDocument();
  });

  it('always shows Publish disabled with a reason that names the role it needs', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ ...exampleDraftReads }, 'editor'));
    const publish = await screen.findByRole('button', { name: 'Publish' });
    expect(publish).toHaveAttribute('aria-disabled', 'true');
    expect(publish).toHaveAccessibleDescription('Requires publisher role. Your role on this set: editor.');
  });

  it('signs out with the CSRF token and goes to the identity provider logout page', async () => {
    const assign = vi.fn();
    const api = fakeManagedApi({ logout: async () => 'https://idp.example/logout?x=1' });
    const { user } = renderManaged('/', api, assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://idp.example/logout?x=1'));
    expect(api.logout).toHaveBeenCalledWith('csrf-1');
  });

  it('removes the edits kept for the next sign-in when the user signs out', async () => {
    window.sessionStorage.clear();
    expect(holdDraft({ setId: 'S1', subject: 'user-1', baseVersion: 1, savedAt: Date.now(), draft: { a: 1 } })).toBe('held');
    const assign = vi.fn();
    const { user } = renderManaged('/', fakeManagedApi({ logout: async () => 'https://idp.example/logout?x=1' }), assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await waitFor(() => expect(assign).toHaveBeenCalled());
    expect(window.sessionStorage.length).toBe(0);
  });

  it('purges edits kept for another person, and expired ones, as soon as the session is ready, and keeps the signed-in persons own', async () => {
    window.sessionStorage.clear();
    expect(holdDraft({ setId: 'S1', subject: 'someone-else', baseVersion: 1, savedAt: Date.now(), draft: { a: 1 } })).toBe('held');
    const first = renderManaged('/', fakeManagedApi());
    await screen.findByRole('button', { name: /Vera Viewer/ });
    await waitFor(() => expect(window.sessionStorage.length).toBe(0));
    first.unmount();

    expect(holdDraft({ setId: 'S1', subject: 'user-1', baseVersion: 1, savedAt: Date.now(), draft: { a: 1 } })).toBe('held');
    const second = renderManaged('/', fakeManagedApi());
    await screen.findByRole('button', { name: /Vera Viewer/ });
    expect(window.sessionStorage.length).toBe(1);
    second.unmount();
    window.sessionStorage.clear();

    expect(holdDraft({ setId: 'S1', subject: 'user-1', baseVersion: 1, savedAt: Date.now() - 9 * 60 * 60 * 1000, draft: { a: 1 } })).toBe('held');
    renderManaged('/', fakeManagedApi());
    await waitFor(() => expect(window.sessionStorage.length).toBe(0));
  });

  it('goes to the sign-in page when sign-out fails because the session is already gone', async () => {
    const assign = vi.fn();
    const api = fakeManagedApi({ logout: async () => Promise.reject(new ApiError(401, 'session_expired', 'x', {})) });
    const { user } = renderManaged('/', api, assign);
    await user.click(await screen.findByRole('button', { name: /Vera Viewer/ }));
    await user.click(await screen.findByRole('menuitem', { name: 'Sign out' }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith('/'));
  });
});

describe('session lifecycle', () => {
  const blurAndFocusAfter = async (ms: number) => {
    // See the helper of ManagedRoot.safety.test.tsx: the page's passive effects must have run before the focus.
    await act(async () => undefined);
    const now = Date.now();
    const clock = vi.spyOn(Date, 'now');
    clock.mockReturnValue(now);
    act(() => void window.dispatchEvent(new Event('blur')));
    clock.mockReturnValue(now + ms);
    act(() => void window.dispatchEvent(new Event('focus')));
  };

  it('keeps the loaded page mounted behind a session-ended panel when the session ends', async () => {
    let expired = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (expired) throw new ApiError(401, 'session_expired', 'x', { code: 'session_expired' });
        return meWith('viewer');
      },
    });
    renderManaged('/', api);
    const heading = await screen.findByRole('heading', { name: 'Deployment sets' });
    expired = true;
    await blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    expect(await screen.findByRole('heading', { name: 'Your session ended' })).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('Your session ended. Sign in again.');
    expect(screen.getByRole('link', { name: 'Sign in again' })).toHaveAttribute('href', '/auth/login?return=%2F');
    // Still mounted, only hidden: nothing the user has open is lost.
    expect(heading).toBeInTheDocument();
    expect(heading.closest('[style*="display: none"]')).not.toBeNull();
  });

  it('keeps the page when the roles refresh fails for another reason', async () => {
    let down = false;
    const api = fakeManagedApi({
      getMe: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return meWith('viewer');
      },
    });
    renderManaged('/', api);
    await screen.findByRole('heading', { name: 'Deployment sets' });
    down = true;
    await blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    await waitFor(() => expect(api.getMe).toHaveBeenCalledTimes(2));
    // The refresh has failed and its state is applied before "nothing happened" is asserted.
    await waitFor(() => expect(noticeStatuses()).toHaveLength(1));
    expect(screen.queryByRole('heading', { name: 'Your session ended' })).toBeNull();
    expect(screen.getByRole('heading', { name: 'Deployment sets' })).toBeVisible();
  });

  it('refetches the roles when the window regains focus after five minutes, not before', async () => {
    const api = fakeManagedApi();
    renderManaged('/', api);
    await screen.findByRole('heading', { name: 'Deployment sets' });
    await blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS - 1);
    expect(api.getMe).toHaveBeenCalledTimes(1);
    await blurAndFocusAfter(ACCESS_REFETCH_AFTER_MS);
    await waitFor(() => expect(api.getMe).toHaveBeenCalledTimes(2));
    expect(within(document.body).getByRole('heading', { name: 'Deployment sets' })).toBeInTheDocument();
  });
});
