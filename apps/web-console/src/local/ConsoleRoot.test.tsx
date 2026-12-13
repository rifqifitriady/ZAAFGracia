import { screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError, BackendUnavailable } from '../api/client';
import { fakeApi } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

const unauthenticated = () => new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {});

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
});
