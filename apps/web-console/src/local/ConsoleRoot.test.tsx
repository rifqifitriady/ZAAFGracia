import { screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, createHttpConsoleApi } from '../api/client';
import type { ConsoleContext } from '../api/types';
import { fakeApi, LOCAL_CONTEXT } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

const unauthenticated = () => new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {});
const serverError = () => new ApiError(500, 'internal_error', 'Internal error.', {});
const mustChange = () => new ApiError(403, 'password_change_required', 'Change the default password first.', {});
const EXAMPLE_CONTEXT = 'Example workspace · source: file · not connected';

async function expectFailedPage(text: string | RegExp) {
  expect(await screen.findByRole('heading', { level: 1, name: 'The local console did not load' })).toBeInTheDocument();
  expect(screen.getByRole('alert')).toHaveTextContent(text);
  expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  expect(screen.queryByText(EXAMPLE_CONTEXT)).not.toBeInTheDocument();
}

async function reachChangePage(api = fakeApi({ getSession: async () => ({ user: 'admin', must_change_password: true }) })) {
  const utils = renderApp('/', api);
  await screen.findByRole('heading', { level: 1, name: 'Change the default password' });
  return { api, ...utils };
}

describe('local console session gate', () => {
  it('falls back to example mode when no API answers', async () => {
    const api = fakeApi({ getSession: async () => Promise.reject(new BackendUnavailable()) });
    renderApp('/', api);
    expect(await screen.findByText('Example workspace · source: file · not connected')).toBeInTheDocument();
  });

  it('shows the sign-in page without a session and signs in', async () => {
    const api = fakeApi({ getSession: async () => Promise.reject(unauthenticated()) });
    const { user } = renderApp('/routes', api);
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    await user.type(screen.getByLabelText('Username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'secret-password');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(api.login).toHaveBeenCalledWith('admin', 'secret-password');
    expect(await screen.findByRole('heading', { level: 1, name: 'API Routes' })).toBeInTheDocument();
  });

  it('explains a wrong password and a lockout without revealing which part was wrong', async () => {
    const api = fakeApi({ getSession: async () => Promise.reject(unauthenticated()) });
    api.login
      .mockRejectedValueOnce(new ApiError(401, 'invalid_credentials', 'Incorrect username or password.', {}))
      .mockRejectedValueOnce(new ApiError(429, 'login_locked', 'Too many', { retry_after: 30 }));
    const { user } = renderApp('/', api);
    await user.type(await screen.findByLabelText('Username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'nope');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Incorrect username or password.');
    expect(screen.getByLabelText('Password')).toHaveValue('');

    await user.type(screen.getByLabelText('Password'), 'nope');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('Too many failed attempts. Try again in 30 seconds.')).toBeInTheDocument();
  });

  it('forces the password change before anything else', async () => {
    const api = fakeApi({ getSession: async () => ({ user: 'admin', must_change_password: true }) });
    const { user } = renderApp('/routes', api);
    expect(await screen.findByRole('heading', { level: 1, name: 'Change the default password' })).toBeInTheDocument();
    expect(api.getDraft).not.toHaveBeenCalled();

    await user.type(screen.getByLabelText('Current password'), 'admin123');
    await user.type(screen.getByLabelText('New password'), 'short');
    await user.type(screen.getByLabelText('Repeat the new password'), 'short');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('at least 12 characters');
    expect(api.changePassword).not.toHaveBeenCalled();

    await user.clear(screen.getByLabelText('New password'));
    await user.clear(screen.getByLabelText('Repeat the new password'));
    await user.type(screen.getByLabelText('New password'), 'correct horse battery');
    await user.type(screen.getByLabelText('Repeat the new password'), 'correct horse battery');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    expect(api.changePassword).toHaveBeenCalledWith('admin123', 'correct horse battery');
    expect(await screen.findByRole('heading', { level: 1, name: 'API Routes' })).toBeInTheDocument();
  });

  it('shows the server password rule when the server refuses the new password', async () => {
    const api = fakeApi({
      getSession: async () => ({ user: 'admin', must_change_password: true }),
      changePassword: async () =>
        Promise.reject(new ApiError(400, 'password_policy', 'The new password cannot be the default password.', {})),
    });
    const { user } = renderApp('/', api);
    await user.type(await screen.findByLabelText('Current password'), 'admin123');
    await user.type(screen.getByLabelText('New password'), 'twelve-chars-x');
    await user.type(screen.getByLabelText('Repeat the new password'), 'twelve-chars-x');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The new password cannot be the default password.');
  });

  it('loads the server draft and base when signed in', async () => {
    const api = fakeApi();
    renderApp('/', api);
    expect(await screen.findByRole('heading', { level: 1, name: 'Overview' })).toBeInTheDocument();
    expect(api.getContext).toHaveBeenCalled();
    expect(api.getDraft).toHaveBeenCalled();
  });

  it('shows a heading and the progress while checking the session', async () => {
    renderApp('/', fakeApi({ getSession: () => new Promise(() => undefined) }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Opening the local console' })).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Checking the session and loading the draft…');
  });

  it('shows a failure with Try again when the session check gets a server error, and retries', async () => {
    const api = fakeApi();
    api.getSession.mockRejectedValueOnce(serverError());
    const { user } = renderApp('/', api);
    await expectFailedPage('The local console could not be loaded: Internal error.');
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Overview' })).toBeInTheDocument();
    expect(api.getSession).toHaveBeenCalledTimes(2);
  });

  it('treats a non-JSON 502 at the session check as a failure, not as example mode', async () => {
    const fetchMock = vi.fn<typeof fetch>(async () =>
      new Response('<h1>502 Bad Gateway</h1>', { status: 502, headers: { 'content-type': 'text/html' } }),
    );
    renderApp('/', createHttpConsoleApi(fetchMock));
    await expectFailedPage('The local console answered with HTTP 502.');
  });

  it('treats no answer at the session check as a failure, not as example mode', async () => {
    renderApp('/', createHttpConsoleApi(vi.fn<typeof fetch>(async () => Promise.reject(new TypeError('fetch failed')))));
    await expectFailedPage(/did not answer/);
  });

  it('never falls back to example mode on Try again', async () => {
    const api = fakeApi();
    api.getSession.mockRejectedValueOnce(serverError()).mockRejectedValueOnce(new BackendUnavailable());
    const { user } = renderApp('/', api);
    await expectFailedPage(/Internal error/);
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('The local console API is not available.'));
    expect(screen.queryByText(EXAMPLE_CONTEXT)).not.toBeInTheDocument();
  });

  it('shows a failure when the context or the draft cannot be loaded', async () => {
    const noContext = fakeApi();
    noContext.getContext.mockRejectedValueOnce(serverError());
    const first = renderApp('/', noContext);
    await expectFailedPage(/Internal error/);
    first.unmount();

    const noDraft = fakeApi();
    noDraft.getDraft.mockRejectedValueOnce(new ApiError(500, 'draft_unreadable', 'The draft file cannot be read.', {}));
    renderApp('/', noDraft);
    await expectFailedPage(/The draft file cannot be read/);
  });

  it('returns to sign-in with a notice when the session ends while loading', async () => {
    const api = fakeApi();
    api.getDraft.mockRejectedValueOnce(unauthenticated());
    renderApp('/', api);
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    expect(screen.getByText('Your session ended. Sign in again.')).toBeInTheDocument();
  });

  it('shows the forced password change when loading answers password_change_required', async () => {
    const api = fakeApi();
    api.getContext.mockRejectedValueOnce(mustChange());
    renderApp('/', api);
    expect(await screen.findByRole('heading', { level: 1, name: 'Change the default password' })).toBeInTheDocument();
  });

  it('logs out from the password change page', async () => {
    const { api, user } = await reachChangePage();
    await user.click(screen.getByRole('button', { name: 'Log out' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    expect(api.logout).toHaveBeenCalledTimes(1);
  });

  it('returns to sign-in when the session ends on the password change page', async () => {
    const { api, user } = await reachChangePage();
    api.changePassword.mockRejectedValueOnce(unauthenticated());
    await user.type(screen.getByLabelText('Current password'), 'admin123');
    await user.type(screen.getByLabelText('New password'), 'correct horse battery');
    await user.type(screen.getByLabelText('Repeat the new password'), 'correct horse battery');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    expect(screen.getByText('Your session ended. Sign in again.')).toBeInTheDocument();
  });

  it('focuses the sign-in heading, then the field to fix after a wrong password', async () => {
    const api = fakeApi({ getSession: async () => Promise.reject(unauthenticated()) });
    api.login.mockRejectedValueOnce(new ApiError(401, 'invalid_credentials', 'Incorrect username or password.', {}));
    const { user } = renderApp('/', api);
    const heading = await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' });
    await waitFor(() => expect(heading).toHaveFocus());
    expect(screen.getByLabelText('Username')).toHaveAttribute('maxlength', '128');
    expect(screen.getByLabelText('Password')).toHaveAttribute('maxlength', '1024');

    await user.type(screen.getByLabelText('Username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'nope');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    const username = screen.getByLabelText('Username');
    await waitFor(() => expect(username).toHaveFocus());
    expect(username).toHaveAttribute('aria-invalid', 'true');
    expect(username).toHaveAccessibleDescription('Incorrect username or password.');
    expect(screen.getByLabelText('Password')).toHaveAttribute('aria-invalid', 'true');
  });

  it('disables Sign in during a lockout and focuses the message', async () => {
    const api = fakeApi({ getSession: async () => Promise.reject(unauthenticated()) });
    api.login.mockRejectedValueOnce(new ApiError(429, 'login_locked', 'Locked', { retry_after: 1 }, 1));
    const { user } = renderApp('/', api);
    await user.type(await screen.findByLabelText('Username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'nope');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    const message = await screen.findByText('Too many failed attempts. Try again in 1 second.');
    await waitFor(() => expect(message).toHaveFocus());
    expect(screen.getByRole('button', { name: 'Sign in' })).toBeDisabled();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Sign in' })).toBeEnabled(), { timeout: 3000 });
  });

  it('keeps the sign-in button busy until the console has loaded', async () => {
    let loaded!: (context: ConsoleContext) => void;
    const api = fakeApi({ getSession: async () => Promise.reject(unauthenticated()) });
    api.getContext.mockImplementationOnce(() => new Promise((resolve) => (loaded = resolve)));
    const { user } = renderApp('/', api);
    await user.type(await screen.findByLabelText('Username'), 'admin');
    await user.type(screen.getByLabelText('Password'), 'secret-password');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    await waitFor(() => expect(api.getContext).toHaveBeenCalled());
    expect(screen.getByRole('button', { name: 'Signing in…' })).toBeInTheDocument();
    loaded(LOCAL_CONTEXT);
    expect(await screen.findByRole('heading', { level: 1, name: 'Overview' })).toBeInTheDocument();
  });

  it('focuses the password field that needs fixing on the change page', async () => {
    const { api, user, container } = await reachChangePage();
    await waitFor(() =>
      expect(screen.getByRole('heading', { level: 1, name: 'Change the default password' })).toHaveFocus(),
    );
    const hiddenUser = container.querySelector('input[autocomplete="username"]');
    expect(hiddenUser).toHaveValue('admin');
    expect(hiddenUser).not.toBeVisible();
    for (const label of ['Current password', 'New password', 'Repeat the new password']) {
      expect(screen.getByLabelText(label)).toHaveAttribute('maxlength', '1024');
    }

    const next = screen.getByLabelText('New password');
    await user.type(screen.getByLabelText('Current password'), 'admin123');
    const confirm = screen.getByLabelText('Repeat the new password');
    await user.type(next, 'short');
    await user.type(confirm, 'short');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    await waitFor(() => expect(next).toHaveFocus());
    expect(next).toHaveAttribute('aria-invalid', 'true');
    expect(next).toHaveAccessibleDescription(/At least 12 characters.*must be at least 12 characters long/);

    await user.type(next, ' but longer now');
    await user.type(confirm, ' or something else');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    await waitFor(() => expect(confirm).toHaveFocus());
    expect(confirm).toHaveAccessibleDescription('The two new passwords are different.');
    expect(next).not.toHaveAttribute('aria-invalid');

    api.changePassword.mockRejectedValueOnce(new ApiError(400, 'invalid_current_password', 'x', {}));
    await user.clear(confirm);
    await user.type(confirm, 'short but longer now');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    const current = screen.getByLabelText('Current password');
    await waitFor(() => expect(current).toHaveFocus());
    expect(current).toHaveAccessibleDescription('The current password is incorrect.');
  });
});
