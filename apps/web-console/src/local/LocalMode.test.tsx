import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../api/client';
import { fakeApi } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

const PATH_ERROR = {
  code: 'INVALID_MATCH',
  pointer: '/spec/routes/0/matches/0/path/value',
  message: 'path must not contain `?`, `#`, whitespace or control characters',
};

describe('local console mode', () => {
  it('shows the local context, the signed-in user and logs out', async () => {
    const api = fakeApi();
    const { user } = renderApp('/', api);
    expect(await screen.findByText('Local console · source: file · gateway not running')).toBeInTheDocument();
    expect(screen.getByText('Gateway not running')).toBeInTheDocument();
    expect(screen.getByText('Draft matches base file')).toBeInTheDocument();
    expect(screen.getByText('Signed in as admin')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Log out' }));
    expect(api.logout).toHaveBeenCalled();
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
  });

  it('enables Validate and Explain; Apply stays disabled with its reason', async () => {
    renderApp('/', fakeApi());
    expect(await screen.findByRole('button', { name: 'Validate' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Explain' })).toBeEnabled();
    const apply = screen.getByRole('button', { name: 'Apply' });
    expect(apply).toBeDisabled();
    expect(apply).toHaveAccessibleDescription('Requires runtime apply (U3)');
  });

  it('validates and announces a clean result', async () => {
    const api = fakeApi();
    const { user } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    expect(api.validate).toHaveBeenCalled();
    const status = (await screen.findAllByRole('status')).find((s) =>
      s.textContent?.includes('Rust compiler — static validation'),
    )!;
    await waitFor(() => expect(status).toHaveTextContent('No errors'));
  });

  it('maps a Rust error onto the same field as the schema check and lists it', async () => {
    const api = fakeApi();
    api.validate.mockResolvedValue({ version: 1, valid: false, errors: [PATH_ERROR] });
    const { user, router } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    const results = await screen.findByRole('region', { name: 'Rust compiler — static validation results' });
    expect(within(results).getByText(PATH_ERROR.pointer)).toBeInTheDocument();

    await router.navigate('/routes/echo-route/edit');
    const path = await screen.findByLabelText('Path');
    expect(path).toHaveAttribute('aria-invalid', 'true');
    expect(path).toHaveAccessibleDescription(`Rust compiler: ${PATH_ERROR.message}`);
  });

  it('shows the conflict banner on 412 and reloads the server draft', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValue(new ApiError(412, 'version_conflict', 'Changed', { current_version: 3 }));
    const { user } = renderApp('/routes/echo-route/edit', api);
    const hostnames = await screen.findByLabelText('Hostnames');
    await user.clear(hostnames);
    await user.type(hostnames, 'other.localhost');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    const banner = await screen.findByRole('alert', {}, { timeout: 3000 });
    expect(banner).toHaveTextContent('This draft was changed in another tab or window.');
    expect(within(banner).getByRole('button', { name: 'Keep my changes and overwrite' })).toBeInTheDocument();
    await user.click(within(banner).getByRole('button', { name: 'Reload server draft' }));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(api.getDraft).toHaveBeenCalledTimes(2);
  });

  it('returns to sign-in when the session ends during use', async () => {
    const api = fakeApi();
    api.validate.mockRejectedValue(new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {}));
    const { user } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    expect(await screen.findByText('Your session ended. Sign in again.')).toBeInTheDocument();
  });
});
