import { screen, waitFor, within } from '@testing-library/react';
import type { UserEvent } from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, type ConsoleApi } from '../api/client';
import type { ApplyResult, ExplainResponse, RuntimeResponse, TrafficHistoryResponse, TrafficResponse, ValidationResult } from '../api/types';
import { applyResult, draftResponse, fakeApi, LOCAL_CONTEXT } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

const sessionEnded = () => new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {});
const mustChange = () => new ApiError(403, 'password_change_required', 'Change the default password first.', {});

/** Edits the hostname in the open route editor and saves it to the (browser) draft. */
async function saveHostname(user: UserEvent, host: string) {
  const hostnames = await screen.findByLabelText('Hostnames');
  await user.clear(hostnames);
  await user.type(hostnames, host);
  await user.click(screen.getByRole('button', { name: 'Save to draft' }));
}

async function signInAgain(user: UserEvent) {
  await user.type(await screen.findByLabelText('Username'), 'admin');
  await user.type(screen.getByLabelText('Password'), 'secret-password');
  await user.click(screen.getByRole('button', { name: 'Sign in' }));
}

/** The user menu at the top right of the top bar; its accessible name starts with "Signed in as". */
const userMenuButton = () => screen.findByRole('button', { name: /^Signed in as admin/ });

/** Opens the user menu and chooses Log out. */
async function logOutFromMenu(user: UserEvent) {
  await user.click(await userMenuButton());
  await user.click(await screen.findByRole('menuitem', { name: 'Log out' }));
}

const hostnameSent = (json: string) => JSON.parse(json).spec.routes[0].hostnames;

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
    // The user sits at the top right: initials avatar, name and level; "Signed in as" is read first.
    const account = await userMenuButton();
    expect(within(account).getByText('admin')).toHaveTextContent('Signed in as admin');
    expect(within(account).getByText('Administrator')).toBeInTheDocument();
    expect(within(account).getByText('A')).toHaveAttribute('aria-hidden', 'true');
    await logOutFromMenu(user);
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
    const banner = await screen.findByRole('alert');
    expect(banner).toHaveTextContent('This draft was changed in another tab or window.');
    expect(within(banner).getByRole('button', { name: 'Keep my changes and overwrite' })).toBeInTheDocument();
    const server = draftResponse(3);
    server.draft.spec.routes[0]!.hostnames = ['theirs.localhost'];
    api.getDraft.mockResolvedValueOnce(server);
    await user.click(within(banner).getByRole('button', { name: 'Reload server draft' }));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(api.getDraft).toHaveBeenCalledTimes(2);
    expect(screen.getAllByText('theirs.localhost').length).toBeGreaterThan(0);
    expect(screen.queryByText('other.localhost')).not.toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('shows a failed conflict resolution in the banner and keeps focus on the button', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', { current_version: 3 }));
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    const banner = await screen.findByRole('alert');
    api.getDraft.mockRejectedValueOnce(new Error('connection refused'));
    const reload = within(banner).getByRole('button', { name: 'Reload server draft' });
    await user.click(reload);
    expect(await within(banner).findByText('Could not load the server draft: connection refused')).toBeInTheDocument();
    expect(reload).toHaveFocus();
    expect(screen.getAllByText('other.localhost').length).toBeGreaterThan(0);

    await user.click(within(banner).getByRole('button', { name: 'Keep my changes and overwrite' }));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(api.putDraft).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('moves focus to the main region after Retry saving succeeds', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(new Error('disk full'));
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    const banner = await screen.findByRole('alert');
    expect(banner).toHaveTextContent('The draft could not be saved: disk full');
    await user.click(within(banner).getByRole('button', { name: 'Retry saving' }));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('returns to sign-in when the session ends during use', async () => {
    const api = fakeApi();
    api.validate.mockRejectedValue(new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {}));
    const { user } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    expect(await screen.findByText('Your session ended. Sign in again.')).toBeInTheDocument();
  });

  it('keeps unsaved edits across a session that ends mid-save and replays them after sign-in', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(sessionEnded());
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    expect(
      await screen.findByText('Your session ended. Sign in again; your unsaved changes are kept.'),
    ).toBeInTheDocument();
    expect(api.getDraft).toHaveBeenCalledTimes(1);

    await signInAgain(user);
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(2));
    const [json, ifMatch] = api.putDraft.mock.calls[1]!;
    expect(ifMatch).toBe(1);
    expect(hostnameSent(json)).toEqual(['other.localhost']);
    expect(api.getDraft).toHaveBeenCalledTimes(1);
    expect(screen.getAllByText('other.localhost').length).toBeGreaterThan(0);
    const saveState = screen.getAllByRole('status').find((s) => s.textContent?.startsWith('Draft:'))!;
    await waitFor(() => expect(saveState).toHaveTextContent('Saved'));
  });

  it('shows the conflict banner when the server draft moved while signed out, keeping the edits', async () => {
    const api = fakeApi();
    api.putDraft
      .mockRejectedValueOnce(sessionEnded())
      .mockRejectedValueOnce(new ApiError(412, 'version_conflict', 'Changed', { current_version: 3 }));
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    await signInAgain(user);
    const banner = await screen.findByRole('alert');
    expect(banner).toHaveTextContent('This draft was changed in another tab or window.');
    expect(api.putDraft.mock.calls[1]![1]).toBe(1);
    expect(screen.getAllByText('other.localhost').length).toBeGreaterThan(0);
  });

  it('keeps edits across a forced password change and the input of an open editor form', async () => {
    const api = fakeApi();
    api.validate.mockRejectedValueOnce(mustChange());
    const { user } = renderApp('/routes/echo-route/edit', api);
    const hostnames = await screen.findByLabelText('Hostnames');
    await user.clear(hostnames);
    await user.type(hostnames, 'typed.localhost');
    await user.click(screen.getByRole('button', { name: 'Validate' }));

    expect(await screen.findByRole('heading', { level: 1, name: 'Change the default password' })).toBeInTheDocument();
    await user.type(screen.getByLabelText('Current password'), 'admin123');
    await user.type(screen.getByLabelText('New password'), 'correct horse battery');
    await user.type(screen.getByLabelText('Repeat the new password'), 'correct horse battery');
    await user.click(screen.getByRole('button', { name: 'Change password' }));

    expect(await screen.findByLabelText('Hostnames')).toHaveValue('typed.localhost');
    expect(api.getDraft).toHaveBeenCalledTimes(1);
  });

  it('saves waiting edits before logging out', async () => {
    const api = fakeApi();
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    await logOutFromMenu(user);
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    expect(api.putDraft).toHaveBeenCalledTimes(1);
    expect(hostnameSent(api.putDraft.mock.calls[0]![0])).toEqual(['other.localhost']);
    expect(api.putDraft.mock.invocationCallOrder[0]).toBeLessThan(api.logout.mock.invocationCallOrder[0]!);
  });

  it('asks before logging out when the edits cannot be saved', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValue(new Error('disk full'));
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    await logOutFromMenu(user);
    const dialog = await screen.findByRole('alertdialog', { name: 'Log out with unsaved changes?' });
    expect(dialog).toHaveTextContent('You have unsaved changes. Log out and discard them?');
    expect(api.logout).not.toHaveBeenCalled();

    await user.click(within(dialog).getByRole('button', { name: 'Stay signed in' }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(api.logout).not.toHaveBeenCalled();

    await logOutFromMenu(user);
    await user.click(await screen.findByRole('button', { name: 'Log out and discard' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in to ZAAF Gracia' })).toBeInTheDocument();
    expect(api.logout).toHaveBeenCalledTimes(1);
  });

  it('asks before logging out with an editor form that is not saved to the draft', async () => {
    const api = fakeApi();
    const { user } = renderApp('/routes/echo-route/edit', api);
    await user.type(await screen.findByLabelText('Hostnames'), 'x');
    await logOutFromMenu(user);
    expect(await screen.findByRole('alertdialog', { name: 'Log out with unsaved changes?' })).toBeInTheDocument();
    expect(api.putDraft).not.toHaveBeenCalled();
    expect(api.logout).not.toHaveBeenCalled();
  });

  it('asks before logging out from the password page while edits are held', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValueOnce(mustChange());
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'other.localhost');
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Change the default password' }),
    ).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Log out' }));
    expect(await screen.findByRole('alertdialog', { name: 'Log out with unsaved changes?' })).toBeInTheDocument();
    expect(api.logout).not.toHaveBeenCalled();
  });

  it('changes the password from the user menu and returns to the console', async () => {
    const api = fakeApi();
    const { user } = renderApp('/routes', api);
    await user.click(await userMenuButton());
    await user.click(await screen.findByRole('menuitem', { name: 'Change password' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'Change password' })).toBeInTheDocument();
    expect(screen.getByText('Other browsers signed in as this user are signed out when the password changes.')).toBeInTheDocument();
    await user.type(screen.getByLabelText('Current password'), 'current-password-1');
    await user.type(screen.getByLabelText('New password'), 'correct horse battery');
    await user.type(screen.getByLabelText('Repeat the new password'), 'correct horse battery');
    await user.click(screen.getByRole('button', { name: 'Change password' }));
    expect(api.changePassword).toHaveBeenCalledWith('current-password-1', 'correct horse battery');
    expect(await screen.findByRole('heading', { level: 1, name: 'API Routes' })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('cancels a password change without losing unsaved edits', async () => {
    const api = fakeApi();
    api.putDraft.mockRejectedValue(new Error('disk full'));
    const { user } = renderApp('/routes/echo-route/edit', api);
    await saveHostname(user, 'kept.localhost');
    await screen.findByText('The draft could not be saved: disk full');
    await user.click(await userMenuButton());
    await user.click(await screen.findByRole('menuitem', { name: 'Change password' }));
    await user.click(await screen.findByRole('button', { name: 'Cancel' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'API Routes' })).toBeInTheDocument();
    expect(screen.getAllByText('kept.localhost').length).toBeGreaterThan(0);
    expect(api.changePassword).not.toHaveBeenCalled();
    expect(api.logout).not.toHaveBeenCalled();
  });

  it('works with an API object whose methods rely on `this`', async () => {
    class ClassApi implements ConsoleApi {
      private version = 1;
      async getSession() {
        return { user: 'admin', must_change_password: false };
      }
      async login() {
        return this.getSession();
      }
      async logout() {}
      async changePassword() {
        return this.getSession();
      }
      async getContext() {
        return LOCAL_CONTEXT;
      }
      async getDraft() {
        return draftResponse(this.version);
      }
      async putDraft() {
        return { version: ++this.version };
      }
      async validate(): Promise<ValidationResult> {
        return { version: this.version, valid: true, errors: [] };
      }
      async explain(): Promise<ExplainResponse> {
        return { version: this.version, valid: true, errors: [] } as unknown as ExplainResponse;
      }
      async getDiff() {
        return { version: this.version, changes: [] };
      }
      async getRuntime(): Promise<RuntimeResponse> {
        return { apply: { enabled: false, reason: 'not_configured' }, runtime: null };
      }
      async apply(): Promise<ApplyResult> {
        return applyResult();
      }
      async getApplyOperation(): Promise<ApplyResult> {
        return applyResult();
      }
      async rollback(): Promise<ApplyResult> {
        return applyResult({ kind: 'rollback' });
      }
      async getHistory() {
        return { applied_seq: 0, entries: [] };
      }
      async getActivity() {
        return { records: [] };
      }
      async adoptLive() {
        return { operation_id: '00000000-0000-4000-8000-000000000009', kind: 'adopt' as const, sha256: 'c'.repeat(64), audit_id: 1, warnings: [] };
      }
      async getTraffic(): Promise<TrafficResponse> {
        return { available: false, reason: 'telemetry_disabled' };
      }
      async getTrafficHistory(): Promise<TrafficHistoryResponse> {
        return { available: false, reason: 'telemetry_disabled' };
      }
    }
    const { user } = renderApp('/', new ClassApi());
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    const status = (await screen.findAllByRole('status')).find((s) =>
      s.textContent?.includes('Rust compiler — static validation'),
    )!;
    await waitFor(() => expect(status).toHaveTextContent('No errors'));
  });

  it('drops a Rust error from a field once its value is changed in the open editor', async () => {
    const api = fakeApi();
    api.validate.mockResolvedValue({ version: 1, valid: false, errors: [PATH_ERROR] });
    const { user, router } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Validate' }));
    await screen.findByRole('region', { name: 'Rust compiler — static validation results' });

    await router.navigate('/routes/echo-route/edit');
    const path = await screen.findByLabelText('Path');
    expect(path).toHaveAttribute('aria-invalid', 'true');
    await user.clear(path);
    await user.type(path, '/ok');
    expect(path).not.toHaveAttribute('aria-invalid', 'true');
    expect(path).not.toHaveAccessibleDescription(/Rust compiler:/);
  });

  it('lists repeated Rust errors without duplicate React keys', async () => {
    const api = fakeApi();
    api.validate.mockResolvedValue({ version: 1, valid: false, errors: [PATH_ERROR, PATH_ERROR] });
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    try {
      const { user, router } = renderApp('/', api);
      await user.click(await screen.findByRole('button', { name: 'Validate' }));
      const results = await screen.findByRole('region', { name: 'Rust compiler — static validation results' });
      expect(within(results).getAllByRole('listitem')).toHaveLength(2);
      await router.navigate('/routes/echo-route/edit');
      expect(await screen.findByLabelText('Path')).toHaveAttribute('aria-invalid', 'true');
      const keyWarnings = consoleError.mock.calls.filter((call) => String(call[0]).includes('same key'));
      expect(keyWarnings).toEqual([]);
    } finally {
      consoleError.mockRestore();
    }
  });
});
