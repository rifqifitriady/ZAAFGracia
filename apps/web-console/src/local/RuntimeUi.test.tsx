import { act, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import type { RuntimeFlags, RuntimeResponse } from '../api/types';
import { RUNTIME_STALE_MS } from './Runtime';
import { fakeApi, LOCAL_CONTEXT, runtimeResponse } from '../test/fakeApi';
import { renderApp } from '../test/renderApp';
import { strings } from '../i18n/strings';

const FILE_AHEAD = strings.banners.fileAhead;

const APPLY_CONTEXT = { ...LOCAL_CONTEXT, capabilities: { ...LOCAL_CONTEXT.capabilities, apply: { enabled: true, reason: null } } };

function applyApi(flags: Partial<RuntimeFlags> = {}, runtime: Parameters<typeof runtimeResponse>[0] = {}) {
  const api = fakeApi();
  api.getContext.mockResolvedValue(APPLY_CONTEXT);
  const base = runtimeResponse();
  api.getRuntime.mockResolvedValue(
    runtimeResponse({ ...runtime, flags: { ...base.runtime!.flags, ...flags } }),
  );
  return api;
}

/** Edits the hostname in the open route editor and saves it to the browser draft. */
async function editDraft(user: ReturnType<typeof renderApp>['user']) {
  const hostnames = await screen.findByLabelText('Hostnames');
  await user.clear(hostnames);
  await user.type(hostnames, 'other.localhost');
  await user.click(screen.getByRole('button', { name: 'Save to draft' }));
}

describe('runtime state in the console', () => {
  it('shows the gateway state from the runtime answer', async () => {
    renderApp('/', applyApi());
    expect(await screen.findByText('Gateway ready')).toBeInTheDocument();
    expect(screen.queryByText('Gateway not running')).toBeNull();
  });

  it('never says "gateway not running" in apply mode, before or after the first runtime answer (final review I4)', async () => {
    const api = applyApi();
    let answer: (response: RuntimeResponse) => void = () => {};
    api.getRuntime.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    renderApp('/', api);
    expect(await screen.findByText('Local console · source: file · apply through the admin socket')).toBeInTheDocument();
    expect(screen.queryByText('Local console · source: file · gateway not running')).toBeNull();
    await act(async () => answer(runtimeResponse()));
    expect(await screen.findByText('Gateway ready')).toBeInTheDocument();
    expect(screen.getByText('Local console · source: file · apply through the admin socket')).toBeInTheDocument();
    expect(screen.queryByText(/gateway not running/i)).toBeNull();
  });

  it('keeps the U2 line exactly when the runtime answer says Apply is not configured', async () => {
    const api = applyApi();
    api.getRuntime.mockResolvedValue({ apply: { enabled: false, reason: 'not_configured' }, runtime: null });
    renderApp('/', api);
    expect(await screen.findByText('Local console · source: file · gateway not running')).toBeInTheDocument();
  });

  it.each([
    [{ reachable: false }, 'Gateway unreachable'],
    [{ restarted: true }, 'Gateway restarted'],
    [{ ready: false }, 'Gateway not ready'],
  ])('shows %j as "%s"', async (runtime, label) => {
    renderApp('/', applyApi({}, runtime));
    expect(await screen.findByText(label)).toBeInTheDocument();
  });

  it('keeps Apply off with the written reason until the draft is changed, saved and validated', async () => {
    const api = applyApi();
    const { user, router } = renderApp('/routes/echo-route/edit', api);
    await screen.findByLabelText('Hostnames');
    const apply = screen.getByRole('button', { name: 'Apply' });
    expect(apply).toBeDisabled();
    expect(apply).toHaveAccessibleDescription('Nothing to apply: the draft matches the applied configuration.');

    await editDraft(user);
    await waitFor(() => expect(api.putDraft).toHaveBeenCalled(), { timeout: 3000 });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription('Validate this version of the draft first.'));

    await user.click(screen.getByRole('button', { name: 'Validate' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Apply' })).toBeEnabled());
    expect(screen.getByRole('button', { name: 'Apply' })).not.toHaveAttribute('aria-describedby');

    await user.click(screen.getByRole('button', { name: 'Apply' }));
    expect(router.state.location.pathname).toBe('/configuration');
    expect(await screen.findByRole('heading', { level: 1, name: 'Configuration' })).toBeInTheDocument();
  });

  it('gives the server reason when the gateway cannot take an apply', async () => {
    const api = applyApi();
    api.getRuntime.mockResolvedValue({ ...runtimeResponse(), apply: { enabled: false, reason: 'gateway_unreachable' } });
    renderApp('/', api);
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription('The gateway admin socket is not answering.'),
    );
  });

  it.each([
    ['brand_new_reason', 'Apply is not available right now.'],
    ['live_dir_unavailable', 'The live configuration directory is not available.'],
    ['live_file_bind_mounted', 'The live file is a bind mount and cannot be replaced.'],
  ])('describes a disabled Apply for the reason %s neutrally, never as "Apply failed." (Task 8 I2)', async (reason, copy) => {
    const api = applyApi();
    api.getRuntime.mockResolvedValue(runtimeResponse({}, { enabled: false, reason }));
    renderApp('/', api);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription(copy));
    expect(screen.queryByText('Apply failed.')).toBeNull();
  });

  it('shows the restart notice in a polite live region, and not the file-ahead notice beside it', async () => {
    renderApp('/', applyApi({ restart_pending: true, file_ahead_of_runtime: true }));
    const notice = await screen.findByText('A written configuration waits for a gateway restart.');
    expect(notice.closest('[role="status"]')).toHaveAttribute('aria-live', 'polite');
    expect(screen.queryByText(FILE_AHEAD)).toBeNull();
  });

  it('shows the file-ahead notice when nothing else is pending', async () => {
    renderApp('/', applyApi({ file_ahead_of_runtime: true }));
    expect(await screen.findByText(FILE_AHEAD)).toBeInTheDocument();
  });

  it('gives live_file_mismatch its recovery steps: reload or restart gatewayd, adopting alone does not help (contract §8)', async () => {
    const api = applyApi({ file_ahead_of_runtime: true });
    api.getRuntime.mockResolvedValue(
      runtimeResponse({ flags: { ...runtimeResponse().runtime!.flags, file_ahead_of_runtime: true, in_sync: false } }, {
        enabled: false,
        reason: 'live_file_mismatch',
      }),
    );
    renderApp('/', api);
    const banner = await screen.findByText(FILE_AHEAD);
    expect(banner.textContent).toMatch(/Reload or restart gatewayd/);
    expect(banner.textContent).toMatch(/Adopting alone does not fix this/);
    // No Adopt button: adopting cannot fix this state.
    expect(screen.queryByRole('button', { name: 'Adopt live file' })).toBeNull();
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription(
        'The gateway is not running the live file. Reload or restart gatewayd; adopting alone does not fix this.',
      ),
    );
  });

  it('announces an inconsistent state as an alert', async () => {
    renderApp('/', applyApi({ inconsistent: true }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('A revert failed');
  });

  it('adopts an outside edit, reloads the base and moves focus to the main region', async () => {
    const api = applyApi({ drift: true, in_sync: false });
    const { user } = renderApp('/', api);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('The live file was changed outside the console.');
    // Once adopted the server no longer reports drift.
    api.getRuntime.mockResolvedValue(runtimeResponse());
    await user.click(within(alert).getByRole('button', { name: 'Adopt live file' }));
    expect(api.adoptLive).toHaveBeenCalledWith(2, expect.stringMatching(/^[0-9a-f-]{36}$/));
    expect(api.getDraft).toHaveBeenCalledTimes(2); // sign-in load + rebase
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('keeps the banner, shows a plain message and returns focus to Adopt when it fails', async () => {
    const api = applyApi({ drift: true, in_sync: false });
    api.adoptLive.mockRejectedValue(new ApiError(409, 'apply_in_progress', 'busy', {}));
    const { user } = renderApp('/', api);
    const alert = await screen.findByRole('alert');
    await user.click(within(alert).getByRole('button', { name: 'Adopt live file' }));
    expect(await within(alert).findByText('Another apply or rollback is running.')).toBeInTheDocument();
    await waitFor(() => expect(within(alert).getByRole('button', { name: 'Adopt live file' })).toHaveFocus());
  });
});

describe('runtime state when answers are missing or old (Task 8 M3, M6, M7)', () => {
  it('a 401 on the runtime request returns to sign-in through the session guard', async () => {
    const api = applyApi();
    api.getRuntime.mockRejectedValue(new ApiError(401, 'unauthenticated', 'Sign in to use the console.', {}));
    renderApp('/gateways', api);
    expect(await screen.findByText('Your session ended. Sign in again.')).toBeInTheDocument();
  });

  it('says it is checking before the first answer, using the context for Apply meanwhile', async () => {
    const api = applyApi();
    api.getRuntime.mockReturnValue(new Promise(() => undefined));
    renderApp('/', api);
    expect(await screen.findByText('Checking gateway…')).toBeInTheDocument();
    expect(screen.queryByText('Gateway not running')).toBeNull();
    // The context said Apply is configured; the draft-side reason applies.
    expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription(
      'Nothing to apply: the draft matches the applied configuration.',
    );
  });

  it('says the state is unknown when the first request failed, not "not running"', async () => {
    const api = applyApi();
    api.getRuntime.mockRejectedValue(new Error('offline'));
    renderApp('/', api);
    expect(await screen.findByText('Gateway status unknown')).toBeInTheDocument();
    expect(screen.queryByText('Gateway not running')).toBeNull();
  });

  it('keeps "Gateway not running" without --admin-socket (U2 unchanged)', async () => {
    renderApp('/', fakeApi());
    expect(await screen.findByText('Gateway not running')).toBeInTheDocument();
  });

  it('greys a stale badge and says the status is unavailable when polling fails', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const api = applyApi();
      renderApp('/gateways', api);
      const header = await screen.findByRole('banner');
      const ready = await within(header).findByText('Gateway ready');
      expect(ready.className).toMatch(/success/);
      // Polling starts only once a page that shows runtime state has mounted, and /gateways is a lazy
      // chunk behind a redirect. The header badge answers before it: advancing the clock now would let
      // the 15 s pass with nobody polling, and the failed poll would come after the assertion instead.
      await screen.findByRole('button', { name: 'Refresh' });
      api.getRuntime.mockRejectedValue(new Error('offline'));
      await act(async () => void (await vi.advanceTimersByTimeAsync(RUNTIME_STALE_MS + 1)));
      expect(await within(header).findByText('Status unavailable')).toBeInTheDocument();
      expect(within(header).getByText('Gateway ready').className).toMatch(/neutral/);
    } finally {
      vi.useRealTimers();
    }
  });

  it('announces a state present in the first answer: the live region exists before it', async () => {
    const api = applyApi({ restart_pending: true });
    let answer: (value: RuntimeResponse) => void = () => undefined;
    const first = api.getRuntime.getMockImplementation();
    api.getRuntime.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    renderApp('/routes', api);
    await screen.findByText('Checking gateway…');
    const region = document.querySelector('[role="status"][aria-live="polite"]:empty');
    expect(region).not.toBeNull();
    await act(async () => answer(await first!()));
    expect(region).toHaveTextContent('A written configuration waits for a gateway restart.');
  });

  it('keeps the banner node when a poll brings the same answer', async () => {
    const api = applyApi({ restart_pending: true });
    const { user } = renderApp('/gateways', api);
    const notice = await screen.findByText('A written configuration waits for a gateway restart.');
    // The page is a lazy chunk; the banner can show before it has loaded.
    await user.click(await screen.findByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(api.getRuntime.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect(screen.getByText('A written configuration waits for a gateway restart.')).toBe(notice);
  });
});

describe('runtime answers of the U3a server (Task 5 B, D)', () => {
  it('says why an adopt was refused in Adopt terms: a 412 is the applied seq, not the draft (B2)', async () => {
    const api = applyApi({ drift: true, in_sync: false });
    api.adoptLive.mockRejectedValue(new ApiError(412, 'version_conflict', 'x', {}));
    const { user } = renderApp('/', api);
    const alert = await screen.findByRole('alert');
    await user.click(within(alert).getByRole('button', { name: 'Adopt live file' }));
    expect(await within(alert).findByText(/Another apply, rollback or adopt happened/)).toBeInTheDocument();
    expect(alert).not.toHaveTextContent('The draft changed');
  });

  it.each([
    ['live_file_invalid', 422, /cannot be adopted/],
    ['operation_conflict', 409, /already used for another kind of operation/],
    ['applied_state_invalid', 500, /adopting cannot fix that/],
    ['brand_new', 409, /refused to adopt the live file \(brand_new\)/],
  ])('has Adopt copy for %s, never "Apply failed." (B2)', async (code, status, copy) => {
    const api = applyApi({ drift: true, in_sync: false });
    api.adoptLive.mockRejectedValue(new ApiError(status, code, 'x', {}));
    const { user } = renderApp('/', api);
    const alert = await screen.findByRole('alert');
    await user.click(within(alert).getByRole('button', { name: 'Adopt live file' }));
    expect(await within(alert).findByText(copy)).toBeInTheDocument();
    expect(alert).not.toHaveTextContent('Apply failed.');
  });

  it('announces the warnings of a successful adopt (B1)', async () => {
    const api = applyApi({ drift: true, in_sync: false });
    api.adoptLive.mockImplementation(async (_seq, id) => ({
      operation_id: id,
      kind: 'adopt',
      sha256: 'c'.repeat(64),
      audit_id: null,
      warnings: [{ code: 'audit_write_failed', pointer: '', message: 'm' }],
    }));
    const { user } = renderApp('/', api);
    const alert = await screen.findByRole('alert');
    api.getRuntime.mockResolvedValue(runtimeResponse());
    await user.click(within(alert).getByRole('button', { name: 'Adopt live file' }));
    const notice = await screen.findByText(/The live file is now the applied configuration\. The outcome could not be written to the audit log\./);
    expect(notice.closest('[role="status"]')).toHaveAttribute('aria-live', 'polite');
  });

  it('does not offer Adopt when applied.json cannot be read (B3, D2)', async () => {
    renderApp('/', applyApi({ drift: true, in_sync: false }, { applied: null }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('The console cannot read what it last applied (applied.json)');
    expect(within(alert).queryByRole('button', { name: 'Adopt live file' })).toBeNull();
  });

  it('shows no drift or file-ahead banner while an operation runs, and says why Apply waits (D5)', async () => {
    const api = applyApi({ drift: true, file_ahead_of_runtime: true, apply_in_progress: true });
    api.getRuntime.mockResolvedValue({
      ...runtimeResponse({ flags: { ...runtimeResponse().runtime!.flags, drift: true, file_ahead_of_runtime: true, apply_in_progress: true } }),
      apply: { enabled: false, reason: 'apply_in_progress' },
    });
    renderApp('/', api);
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Apply' })).toHaveAccessibleDescription('An apply, rollback or adopt is running.'),
    );
    expect(screen.queryByText('The live file was changed outside the console.')).toBeNull();
    expect(screen.queryByText(FILE_AHEAD)).toBeNull();
  });

  it('keeps "Gateway restarted" after the one snapshot that reported it (D4)', async () => {
    const api = applyApi({}, { restarted: true });
    renderApp('/gateways', api);
    expect(await screen.findByText('Gateway restarted')).toBeInTheDocument();
    api.getRuntime.mockResolvedValue(runtimeResponse());
    await act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));
    await userRefresh();
    expect(screen.getByText('Gateway restarted')).toBeInTheDocument();
  });
});

/** Presses the Gateways page Refresh button and waits for the answer. */
async function userRefresh() {
  const before = screen.getAllByRole('button', { name: 'Refresh' })[0]!;
  await act(async () => before.click());
  await act(async () => void (await new Promise((resolve) => setTimeout(resolve, 0))));
}

describe('navigation', () => {
  it.each([
    ['/gateways', 'API Gateway', '/gateways/api-gateway', 'API Gateway'],
    ['/configuration', 'Configuration', '/configuration', 'Configuration'],
    ['/activity', 'Activity', '/activity', 'Activity'],
  ])('opens %s from its menu entry, no longer marked planned', async (_from, label, path, heading) => {
    const { user, router } = renderApp('/');
    const nav = await screen.findByRole('navigation', { name: 'Main navigation' });
    // API Gateway lives in the Gateways group, which starts collapsed away from /gateways.
    if (label === 'API Gateway') await user.click(within(nav).getByRole('button', { name: 'Gateways' }));
    const link = within(nav).getByRole('link', { name: new RegExp(`^${label}`) });
    expect(link).not.toHaveTextContent(/planned/i);
    await user.click(link);
    expect(router.state.location.pathname).toBe(path);
    expect(await screen.findByRole('heading', { level: 1, name: heading })).toBeInTheDocument();
  });
});
