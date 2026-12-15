import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { loadExampleConfig } from '../draft/example';
import { applyModeApi, applyResult, draftResponse, fakeApi, runtimeResponse } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';

/** Apply mode with a draft that differs from the applied base (one route renamed). */
function applyApi(overrides: Parameters<typeof fakeApi>[0] = {}) {
  const applied = loadExampleConfig();
  const draft = structuredClone(applied);
  draft.spec.routes[0]!.id = 'renamed-route';
  return applyModeApi({
    getDraft: vi.fn(async () => ({ ...draftResponse(1), draft, base: applied })),
    getRuntime: vi.fn(async () => runtimeResponse()),
    getDiff: async () => ({
      version: 1,
      changes: [{ op: 'replace', pointer: '/spec/routes/0/id', before: 'echo-route', after: 'renamed-route' }],
      restart_required: [],
    }),
    ...overrides,
  });
}

async function validateAndOpenApply(user: ReturnType<typeof renderApp>['user']) {
  await user.click(await screen.findByRole('button', { name: 'Validate' }));
  const review = await screen.findByRole('tabpanel');
  const apply = within(review).getByRole('button', { name: 'Apply' });
  await waitFor(() => expect(apply).toBeEnabled());
  await user.click(apply);
  return screen.findByRole('alertdialog', { name: 'Apply to the live gateway?' });
}

describe('Apply (U3)', () => {
  it('keeps Apply disabled with the reason when the console has no admin socket', async () => {
    renderApp('/', fakeApi());
    const apply = await screen.findByRole('button', { name: 'Apply' });
    expect(apply).toBeDisabled();
    expect(apply).toHaveAccessibleDescription('Requires runtime apply (U3)');
  });

  it('applies, shows Active only after the result and rebases the draft', async () => {
    const api = applyApi();
    const { user } = renderApp('/configuration', api);
    const dialog = await validateAndOpenApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    expect(await screen.findByText('The gateway confirmed the new configuration (generation 5).')).toBeInTheDocument();
    expect(api.apply).toHaveBeenCalledWith(1, expect.stringMatching(/^[0-9a-f-]{36}$/), {});
    await waitFor(() => expect(api.getDraft).toHaveBeenCalledTimes(2)); // the base is loaded again
  });

  it('asks for the password after a 403 and keeps the session', async () => {
    let calls = 0;
    const api = applyApi({
      apply: async (_version, _id, options) => {
        calls += 1;
        if (!options?.password) throw new ApiError(403, 'reauth_required', 'Enter your password to continue.', {});
        return applyResult();
      },
    });
    const { user } = renderApp('/configuration', api);
    const dialog = await validateAndOpenApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    const password = await within(dialog).findByLabelText('Password');
    expect(password).toHaveFocus();
    await user.type(password, 'correct horse battery');
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    expect(await screen.findByText(/confirmed the new configuration/)).toBeInTheDocument();
    expect(calls).toBe(2);
    expect(screen.queryByRole('heading', { name: 'Sign in to ZAAF Gracia' })).not.toBeInTheDocument();
  });

  it('shows a rejected result with its pointers and never a success', async () => {
    const api = applyApi({
      apply: async () =>
        applyResult({
          state: 'rejected',
          code: 'CONFIG_INVALID',
          file_reverted: true,
          generation: { before: 4, after: null },
          problems: [{ code: 'TLS_UNAVAILABLE', pointer: '/spec/listeners/0/tls', message: 'cannot read' }],
        }),
    });
    const { user } = renderApp('/configuration', api);
    const dialog = await validateAndOpenApply(user);
    await user.click(within(dialog).getByRole('button', { name: 'Apply' }));
    expect(await screen.findByText('The gateway kept the previous configuration.')).toBeInTheDocument();
    expect(screen.getByText('The previous file was restored.')).toBeInTheDocument();
    expect(screen.getByText('/spec/listeners/0/tls')).toBeInTheDocument();
    expect(screen.queryByText(/confirmed the new configuration/)).not.toBeInTheDocument();
  });

  it('requires the explicit write-only choice for restart-required changes', async () => {
    const api = applyApi({
      getDiff: async () => ({
        version: 1,
        changes: [{ op: 'replace', pointer: '/spec/listeners/0/address', before: 'a', after: 'b' }],
        restart_required: [{ code: 'RESTART_REQUIRED', pointer: '/spec/listeners/0/address', message: 'm' }],
      }),
      apply: vi.fn(async () => applyResult({ state: 'restart_pending', generation: { before: 4, after: null } })),
    });
    const { user } = renderApp('/configuration', api);
    expect(await screen.findByText('Needs restart')).toBeInTheDocument();
    const dialog = await validateAndOpenApply(user);
    const confirm = within(dialog).getByRole('button', { name: 'Apply' });
    expect(confirm).toBeDisabled();
    await user.click(within(dialog).getByRole('checkbox', { name: 'Write file, restart pending' }));
    await user.click(confirm);
    expect(api.apply).toHaveBeenCalledWith(1, expect.any(String), { acknowledgeRestart: true });
    expect(await screen.findByText(/Restart gatewayd to load it/)).toBeInTheDocument();
  });

  it('offers Adopt live file on drift and rebases after it', async () => {
    const drifted = runtimeResponse({
      flags: { drift: true, file_ahead_of_runtime: false, restart_pending: false, inconsistent: false, in_sync: false },
    });
    drifted.apply = { enabled: false, reason: 'live_config_drift' };
    const api = applyApi({ getRuntime: async () => drifted });
    const { user } = renderApp('/', api);
    await user.click(await screen.findByRole('button', { name: 'Adopt live file' }));
    await waitFor(() => expect(api.adoptLive).toHaveBeenCalledWith(2, expect.any(String)));
    expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription(
      'The live file was changed outside the console. Review and adopt it first.',
    );
  });

  it('shows the running gateway read-only on Gateways', async () => {
    renderApp('/gateways', applyApi());
    expect(await screen.findByRole('heading', { level: 1, name: 'API Gateway' })).toBeInTheDocument();
    expect(await screen.findByText('In sync')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /reload|restart/i })).not.toBeInTheDocument();
  });

  it('lists audit records on Activity', async () => {
    const api = applyApi({
      getActivity: async () => ({
        records: [{ seq: 9, ts_ms: 1_700_000_000_000, kind: 'apply', state: 'active', user: 'admin', generation_before: 4, generation_after: 5 }],
      }),
    });
    renderApp('/activity', api);
    const table = await screen.findByRole('table', { name: 'Apply, rollback and adopt events, newest first' });
    expect(within(table).getByText('4 → 5')).toBeInTheDocument();
  });
});
