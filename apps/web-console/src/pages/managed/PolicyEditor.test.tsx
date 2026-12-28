import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import type { ManagedRole, RolloutPolicy } from '../../managed/types';
import { fakeManagedApi, policy } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { PolicyEditor } from './PolicyEditor';

const t = opsStrings.policy;

function mount(role: ManagedRole, current: RolloutPolicy = policy({ version: 2, canary_soak_seconds: 600, max_stale_seconds: null }), api = fakeManagedApi({}, role), session: Parameters<typeof fakeSessionValue>[0] = {}) {
  const onChanged = vi.fn();
  const value = fakeSessionValue({ api, role, ...session });
  const tree = (shown: RolloutPolicy) => (
    <MemoryRouter>
      <ManagedSessionContext.Provider value={value}>
        <PolicyEditor policy={shown} onChanged={onChanged} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>
  );
  const view = render(tree(current));
  // What a poll does: the page hands the editor a policy read later.
  const pollReturns = (next: RolloutPolicy) => view.rerender(tree(next));
  return { api, onChanged, pollReturns };
}
const edit = async () => userEvent.click(screen.getByRole('button', { name: t.edit }));
const soakField = () => screen.getByLabelText(t.soak);
// The radio is named by `t.limit`; the number field has its own name.
const limitField = () => screen.getByRole('textbox', { name: t.limitField });

afterEach(() => vi.useRealTimers());

describe('who can edit', () => {
  it.each(['viewer', 'editor', 'publisher'] as const)('a %s sees the control disabled with the reason', async (role) => {
    mount(role);
    expect(screen.getByRole('button', { name: t.edit })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByRole('button', { name: t.edit })).toHaveAccessibleDescription(`Requires admin role. Your role on this set: ${role}.`);
    await userEvent.click(screen.getByRole('button', { name: t.edit }));
    expect(screen.queryByLabelText(t.soak)).toBeNull();
  });
  it('an admin opens a form with the current values', async () => {
    mount('admin', policy({ canary_soak_seconds: 90, max_stale_seconds: 7200 }));
    await edit();
    expect(soakField()).toHaveValue('90');
    expect(screen.getByRole('radio', { name: t.limit })).toBeChecked();
    expect(limitField()).toHaveValue('7200');
    expect(screen.getByText(t.takesEffect)).toBeVisible();
  });
  it('puts the focus in the first field, and back on the Edit button after Cancel', async () => {
    mount('admin');
    await edit();
    expect(soakField()).toHaveFocus();
    await userEvent.click(screen.getByRole('button', { name: opsStrings.common.cancel }));
    expect(screen.queryByLabelText(t.soak)).toBeNull();
    expect(screen.getByRole('button', { name: t.edit })).toHaveFocus();
  });
});

describe('the fields', () => {
  it('shows a human duration under each value and the bounds as text', async () => {
    mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '3600');
    expect(screen.getByText(/1 h/)).toBeVisible();
    expect(screen.getByText(t.soakHelp)).toBeVisible();
    expect(screen.getByText(t.limitHelp)).toBeVisible();
  });

  it.each(['86401', '-1', '1.5', 'abc', ''])('refuses a soak of %j with a message and a disabled Save', async (text) => {
    mount('admin');
    await edit();
    await userEvent.clear(soakField());
    if (text) await userEvent.type(soakField(), text);
    expect(screen.getByText(t.soakInvalid)).toBeVisible();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
    expect(soakField()).toHaveAttribute('aria-invalid', 'true');
    // The field and the disabled button both point at the message that says why.
    expect(soakField()).toHaveAccessibleDescription(expect.stringContaining(t.soakInvalid));
    expect(screen.getByRole('button', { name: t.save })).toHaveAccessibleDescription(expect.stringContaining(t.soakInvalid));
  });

  it('No limit is the default for a policy without one, and choosing a limit needs a valid number', async () => {
    mount('admin');
    await edit();
    expect(screen.getByRole('radio', { name: t.noLimit })).toBeChecked();
    expect(limitField()).toBeDisabled();
    await userEvent.click(screen.getByRole('radio', { name: t.limit }));
    await userEvent.clear(limitField());
    await userEvent.type(limitField(), '1799');
    expect(screen.getByText(t.limitInvalid)).toBeVisible();
    expect(limitField()).toHaveAttribute('aria-invalid', 'true');
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
  });

  it('keeps Save disabled while nothing differs from the saved policy', async () => {
    mount('admin');
    await edit();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
    expect(screen.getByText(t.unchanged)).toBeVisible();
    expect(screen.getByRole('button', { name: t.save })).toHaveAccessibleDescription(expect.stringContaining(t.unchanged));
  });
});

describe('saving', () => {
  it('sends both fields and the policy version, null for no limit, and asks the page to read again', async () => {
    const { api, onChanged } = mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '90');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.putPolicy).toHaveBeenCalledWith('csrf-1', expect.any(String), { canarySoakSeconds: 90, maxStaleSeconds: null, version: 2 });
  });

  it('sends the limit when one is chosen', async () => {
    const { api } = mount('admin');
    await edit();
    await userEvent.click(screen.getByRole('radio', { name: t.limit }));
    await userEvent.type(limitField(), '3600');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await waitFor(() => expect(api.putPolicy).toHaveBeenCalledWith('csrf-1', expect.any(String), { canarySoakSeconds: 600, maxStaleSeconds: 3600, version: 2 }));
  });

  it('sends once when Save is pressed twice in the same tick, and the focus goes to the note after the save', async () => {
    const { api, onChanged } = mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '90');
    const save = screen.getByRole('button', { name: t.save });
    act(() => {
      fireEvent.click(save);
      fireEvent.click(save);
    });
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.getByText(t.saved)).toHaveFocus());
  });

  it('with a stale step-up shows the panel and sends nothing; the server step_up_required shows the same panel', async () => {
    const startStepUp = vi.fn();
    const stale = mount('admin', undefined, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await userEvent.click(await screen.findByRole('button', { name: opsStrings.stepUp.start }));
    expect(startStepUp).toHaveBeenCalled();
    expect(stale.api.putPolicy).not.toHaveBeenCalled();
    // The entries of this form are not held across the sign-in, so the panel does not say they are.
    expect(screen.queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
  });

  it('tells the person, from the catalogue, that the entries are not kept across the sign-in and that no dialog closes', async () => {
    mount('admin', undefined, undefined, { stepUpUntil: '2000-01-01T00:00:00Z' });
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(opsStrings.stepUp.editsNotKept)).toBeVisible();
    expect(screen.getByText(opsStrings.stepUp.bodyInline)).toBeVisible();
    expect(screen.queryByText(opsStrings.stepUp.body)).toBeNull();
    expect(screen.queryByText(/dialog closes/)).toBeNull();
  });

  it('shows the same panel when the server answers step_up_required, after one send', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }, 'admin');
    mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByRole('button', { name: opsStrings.stepUp.start })).toBeVisible();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the page does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const stale = mount('admin', undefined, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'too_large', startStepUp, assign });
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(opsStrings.stepUp.holdFailed.too_large)).toBeVisible();
    expect(screen.queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(stale.api.putPolicy).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: opsStrings.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });

  it('shows the control planes refusal for a bound the page did not catch, with the field it names', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new ApiError(422, 'request_invalid', '', { code: 'request_invalid', errors: [{ code: 'less_than_equal', pointer: '/canary_soak_seconds', message: 'too big' }] }, null); } }, 'admin');
    mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText('/canary_soak_seconds')).toBeVisible();
    expect(screen.getByRole('button', { name: t.save })).toBeEnabled();
  });

  it('a 412 reads the policy again, says someone else changed it and shows their values; nothing was sent twice', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null); } }, 'admin');
    const { onChanged } = mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '5');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(t.changedElsewhere)).toBeVisible();
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('with no answer it checks the policy: version + 1 by this person with the same values counts as saved', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 3, updated_by: 'user-1', canary_soak_seconds: 90, max_stale_seconds: null }) }, 'admin');
    const { onChanged } = mount('admin', undefined, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.edit }));
    await user.clear(soakField());
    await user.type(soakField(), '90');
    await user.click(screen.getByRole('button', { name: t.save }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(await screen.findByText(t.otherSame)).toBeVisible();
    expect(onChanged).toHaveBeenCalled();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('with no answer and the policy unchanged in two reads, says no change was seen', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => policy({ version: 2 }) }, 'admin');
    mount('admin', undefined, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.edit }));
    await user.clear(soakField());
    await user.type(soakField(), '90');
    await user.click(screen.getByRole('button', { name: t.save }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.notSaved)).toBeVisible();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('with no answer and a read that cannot settle it, says it could not find out and offers no automatic second send', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy: async () => { throw new NoAnswer(); } }, 'admin');
    mount('admin', undefined, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.edit }));
    await user.clear(soakField());
    await user.type(soakField(), '90');
    await user.click(screen.getByRole('button', { name: t.save }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.cannotTell)).toBeVisible();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });
});

describe('the radio and the number field', () => {
  it('have names of their own', async () => {
    mount('admin');
    await edit();
    expect(screen.getByRole('radio', { name: t.limit })).toBeVisible();
    expect(limitField()).toBeInTheDocument();
    expect(screen.getAllByLabelText(t.limit)).toHaveLength(1);
  });
});

describe('the page reads a newer policy while the form is open', () => {
  const theirs = (over: Partial<RolloutPolicy> = {}) => policy({ version: 3, updated_by: 'user-9', canary_soak_seconds: 120, max_stale_seconds: 7200, ...over });

  it('replaces entries nobody changed, and says so', async () => {
    const { pollReturns } = mount('admin');
    await edit();
    pollReturns(theirs());
    expect(await screen.findByText(t.changedElsewhere)).toBeVisible();
    expect(soakField()).toHaveValue('120');
    expect(limitField()).toHaveValue('7200');
  });

  it('keeps what the person typed, says what is stored now, and refuses to save it against the new version until they choose', async () => {
    const { api, pollReturns } = mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '45');
    pollReturns(theirs());
    expect(await screen.findByText(t.storedChanged('120 s (2 min)', '7200 s (2 h)'))).toBeVisible();
    expect(soakField()).toHaveValue('45');
    const save = screen.getByRole('button', { name: t.save });
    expect(save).toBeDisabled();
    expect(save).toHaveAccessibleDescription(expect.stringContaining(t.storedReason));
    expect(api.putPolicy).not.toHaveBeenCalled();
    // The person decides: the stored values replace the entries, and a save is then sent against version 3.
    await userEvent.click(screen.getByRole('button', { name: t.useStored }));
    expect(soakField()).toHaveValue('120');
    expect(screen.queryByText(t.useStored)).toBeNull();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '30');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    await waitFor(() => expect(api.putPolicy).toHaveBeenCalledWith('csrf-1', expect.any(String), { canarySoakSeconds: 30, maxStaleSeconds: 7200, version: 3 }));
  });

  it('keeps what was typed when the newer policy has the same version as before, and shows no notice', async () => {
    const { pollReturns } = mount('admin');
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '45');
    pollReturns(policy({ version: 2, canary_soak_seconds: 600, max_stale_seconds: null }));
    expect(soakField()).toHaveValue('45');
    expect(screen.queryByText(t.useStored)).toBeNull();
  });

  it('while a save is on its way: no second send, the one send carries the version the person saw, and the outcome is shown', async () => {
    let refuse: (error: unknown) => void = () => undefined;
    const api = fakeManagedApi({ putPolicy: () => new Promise((_resolve, reject) => { refuse = reject; }) }, 'admin');
    const { onChanged, pollReturns } = mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '45');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(t.saving)).toBeVisible();
    pollReturns(theirs());
    expect(await screen.findByText(t.storedChangedWhileSaving('120 s (2 min)', '7200 s (2 h)'))).toBeVisible();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
    expect(screen.getByText(t.saving)).toBeVisible();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
    expect(api.putPolicy).toHaveBeenCalledWith('csrf-1', expect.any(String), { canarySoakSeconds: 45, maxStaleSeconds: null, version: 2 });
    await act(async () => {
      refuse(new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null));
    });
    expect(await screen.findByText(t.changedElsewhere)).toBeVisible();
    expect(onChanged).toHaveBeenCalledTimes(1);
    // The note said the values are theirs, so now they are.
    await waitFor(() => expect(soakField()).toHaveValue('120'));
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('while a save is on its way the notice does not offer the stored values, does not say the entries are kept or that Save waits for the person, and the one send is never repeated', async () => {
    let refuse: (error: unknown) => void = () => undefined;
    const api = fakeManagedApi({ putPolicy: () => new Promise((_resolve, reject) => { refuse = reject; }) }, 'admin');
    const { pollReturns } = mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '45');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText(t.saving)).toBeVisible();
    pollReturns(theirs());
    expect(await screen.findByText(t.storedChangedWhileSaving('120 s (2 min)', '7200 s (2 h)'))).toBeVisible();
    // Nothing to press, nothing untrue: the person cannot act on the stored values while the request is out.
    expect(screen.queryByRole('button', { name: t.useStored })).toBeNull();
    expect(screen.queryByText(t.storedChanged('120 s (2 min)', '7200 s (2 h)'))).toBeNull();
    expect(screen.queryByText(t.storedReason)).toBeNull();
    expect(screen.getByRole('button', { name: t.save })).toBeDisabled();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
    await act(async () => {
      refuse(new ApiError(503, 'set_busy', '', { code: 'set_busy' }, null));
    });
    // The answer came: it is the ordinary notice again, with the button, and the entries are still there.
    expect(await screen.findByRole('button', { name: t.useStored })).toBeVisible();
    expect(screen.getByText(t.storedChanged('120 s (2 min)', '7200 s (2 h)'))).toBeVisible();
    expect(screen.queryByText(t.storedChangedWhileSaving('120 s (2 min)', '7200 s (2 h)'))).toBeNull();
    expect(soakField()).toHaveValue('45');
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });

  it('a refusal that is showing stays when the policy changes under the form', async () => {
    const api = fakeManagedApi({ putPolicy: async () => { throw new ApiError(422, 'request_invalid', '', { code: 'request_invalid', errors: [{ code: 'less_than_equal', pointer: '/canary_soak_seconds', message: 'too big' }] }, null); } }, 'admin');
    const { pollReturns } = mount('admin', undefined, api);
    await edit();
    await userEvent.clear(soakField());
    await userEvent.type(soakField(), '45');
    await userEvent.click(screen.getByRole('button', { name: t.save }));
    expect(await screen.findByText('/canary_soak_seconds')).toBeVisible();
    pollReturns(theirs());
    expect(await screen.findByText(t.useStored)).toBeVisible();
    expect(screen.getByText('/canary_soak_seconds')).toBeVisible();
    expect(soakField()).toHaveValue('45');
  });

  it.each([
    ['not seen', 'notSaved'],
    ['not settled', 'cannotTell'],
  ] as const)('after a lost answer that was %s the policy is read again, and the card goes when the person takes the stored values', async (_label, key) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const getPolicy = key === 'notSaved' ? async () => policy({ version: 2 }) : async () => { throw new NoAnswer(); };
    const api = fakeManagedApi({ putPolicy: async () => { throw new NoAnswer(); }, getPolicy }, 'admin');
    const { onChanged, pollReturns } = mount('admin', undefined, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.edit }));
    await user.clear(soakField());
    await user.type(soakField(), '90');
    await user.click(screen.getByRole('button', { name: t.save }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t[key])).toBeVisible();
    expect(onChanged).toHaveBeenCalledTimes(1);
    pollReturns(theirs());
    await user.click(await screen.findByRole('button', { name: t.useStored }));
    expect(screen.queryByText(t[key])).toBeNull();
    expect(api.putPolicy).toHaveBeenCalledTimes(1);
  });
});
