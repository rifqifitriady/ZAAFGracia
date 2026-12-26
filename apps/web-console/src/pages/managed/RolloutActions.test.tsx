import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { managedStrings } from '../../i18n/managed';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import type { ManagedRole, RolloutDetail } from '../../managed/types';
import { fakeManagedApi, rolloutDetail } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { RolloutActions } from './RolloutActions';
import { rolloutStateText } from './RolloutStateBadge';

const t = opsStrings;
const open = (over: Partial<RolloutDetail> = {}) => rolloutDetail({ state: 'canary', version: 4, promoted_by: null, promoted_at: null, ...over });

function mount(role: ManagedRole, rollout: RolloutDetail, api = fakeManagedApi({}, role), session: Partial<Parameters<typeof fakeSessionValue>[0]> = {}) {
  const onChanged = vi.fn();
  const value = fakeSessionValue({ api, role, ...session });
  const tree = (current: RolloutDetail) => (
    <MemoryRouter>
      <ManagedSessionContext.Provider value={value}>
        <RolloutActions rollout={current} onChanged={onChanged} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>
  );
  const view = render(tree(rollout));
  // What the page does when its poll reads the rollout again.
  return { api, onChanged, unmount: view.unmount, rerender: (next: RolloutDetail) => view.rerender(tree(next)) };
}

afterEach(() => vi.useRealTimers());

describe('which controls each role gets', () => {
  it.each(['canary', 'blocked'] as const)('a publisher can halt a %s rollout and sees force promote disabled with the reason', (state) => {
    mount('publisher', open({ state }));
    expect(screen.getByRole('button', { name: t.halt.button })).not.toHaveAttribute('aria-disabled');
    const promote = screen.getByRole('button', { name: t.promote.button });
    expect(promote).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText(managedStrings.roles.requires('admin', 'publisher'))).toBeVisible();
  });

  it('an admin can do both on a canary rollout', () => {
    mount('admin', open());
    expect(screen.getByRole('button', { name: t.halt.button })).not.toHaveAttribute('aria-disabled');
    expect(screen.getByRole('button', { name: t.promote.button })).not.toHaveAttribute('aria-disabled');
  });

  it.each(['viewer', 'editor'] as const)('a %s sees both disabled with the role reason, and pressing does nothing', async (role) => {
    const { api } = mount(role, open());
    for (const name of [t.halt.button, t.promote.button]) {
      const button = screen.getByRole('button', { name });
      expect(button).toHaveAttribute('aria-disabled', 'true');
      await userEvent.click(button);
    }
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(api.haltRollout).not.toHaveBeenCalled();
  });

  it('a halted rollout cannot be halted again but an admin can promote it', () => {
    mount('admin', open({ state: 'halted' }));
    expect(screen.getByRole('button', { name: t.halt.button })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText(t.halt.reason)).toBeVisible();
    expect(screen.getByRole('button', { name: t.promote.button })).not.toHaveAttribute('aria-disabled');
  });

  it.each(['promoted', 'superseded'] as const)('a %s rollout has no actions', (state) => {
    mount('admin', open({ state }));
    expect(screen.queryByRole('button', { name: t.halt.button })).toBeNull();
    expect(screen.queryByRole('button', { name: t.promote.button })).toBeNull();
  });

  it('shows nothing for a rollout whose version is not a number', () => {
    mount('admin', open({ version: 'x' as unknown as number }));
    expect(screen.queryByRole('button', { name: t.halt.button })).toBeNull();
  });
});

describe('Halt', () => {
  it('asks first, focuses Cancel, sends the version it saw and asks the page to read again; it claims nothing', async () => {
    const { api, onChanged } = mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const dialog = screen.getByRole('alertdialog', { name: t.halt.title('5') });
    expect(within(dialog).getByRole('button', { name: t.common.cancel })).toHaveFocus();
    expect(within(dialog).getByText(t.halt.body)).toBeVisible();
    expect(api.haltRollout).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(api.haltRollout).toHaveBeenCalledWith('csrf-1', expect.any(String), '33333333-3333-4333-8333-333333333333', 4);
    expect(screen.queryByText(t.halt.done)).toBeNull(); // no success text of its own: the page shows the state it read
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('Cancel sends nothing', async () => {
    const { api, onChanged } = mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.common.cancel }));
    expect(api.haltRollout).not.toHaveBeenCalled();
    expect(onChanged).not.toHaveBeenCalled();
  });

  it('a 409 rollout_not_open names the state and offers to read again', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(409, 'rollout_not_open', '', { code: 'rollout_not_open', state: 'halted' }, null); } }, 'publisher');
    const { onChanged } = mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByText(t.halt.notOpen('halted'))).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: t.common.reload }));
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('a 412 asks to read again and never sends a second time', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null); } }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByRole('button', { name: t.common.reload })).toBeVisible();
    expect(screen.getByText(t.common.stale('The rollout'))).toBeVisible();
    expect(screen.queryByText(/newer draft/)).toBeNull();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('a busy set says nothing was halted and offers Try again, which is a person pressing a button', async () => {
    let busy = true;
    const api = fakeManagedApi({ haltRollout: async () => {
      if (busy) throw new ApiError(503, 'set_busy', '', { code: 'set_busy' }, 1);
      return { rollout: open({ state: 'halted' }), etag: '"5"', serverNow: null };
    } }, 'publisher');
    const { onChanged } = mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    await userEvent.click(await screen.findByRole('button', { name: t.common.tryAgain }));
    busy = false;
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    expect(api.haltRollout).toHaveBeenCalledTimes(2);
  });

  it('a busy set says how long the control plane asked to wait, and says nothing when it asked for no wait', async () => {
    let wait = 2;
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(503, 'set_busy', '', { code: 'set_busy' }, wait); } }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByText(t.common.retryAfter(2))).toBeVisible();
    wait = 0;
    await userEvent.click(screen.getByRole('button', { name: t.common.tryAgain }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByRole('button', { name: t.common.tryAgain })).toBeVisible();
    expect(screen.queryByText(/Try again in about/)).toBeNull();
  });

  it('an identity provider that is down is raised before the write: nothing was halted, nothing is read, and the wait it asked for is shown', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(503, 'idp_unavailable', '', { code: 'idp_unavailable' }, 5); } }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByRole('button', { name: t.common.tryAgain })).toBeVisible();
    expect(screen.getByText(t.common.retryAfter(5))).toBeVisible();
    expect(screen.queryByText(t.halt.cannotTell)).toBeNull();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
    expect(api.getRollout).not.toHaveBeenCalled();
  });

  it('with no answer it says it is checking, reads the rollout and never sends again', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => ({ rollout: open({ state: 'canary', version: 4 }), etag: '"4"', serverNow: null }) }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByText(t.common.checking)).toBeVisible();
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.halt.notDone)).toBeVisible();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
    expect(api.getRollout).toHaveBeenCalledTimes(2);
  });

  it('a page left while the second check is waiting does not read again afterwards', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const api = fakeManagedApi({ haltRollout: async () => { throw new NoAnswer(); }, getRollout: async () => ({ rollout: open({ state: 'canary', version: 4 }), etag: '"4"', serverNow: null }) }, 'publisher');
    const view = mount('publisher', open(), api);
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.setup({ advanceTimers: vi.advanceTimersByTime }).click(screen.getByRole('button', { name: t.halt.confirm }));
    expect(await screen.findByText(t.common.checking)).toBeVisible();
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    view.unmount();
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS * 3)));
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });
});

describe('what the dialog was opened on', () => {
  it('sends the version of the moment it was opened; when the poll reads a newer one, Confirm is off, the dialog stays and says to read again', async () => {
    const { api, rerender, onChanged } = mount('publisher', open({ version: 4 }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const dialog = screen.getByRole('alertdialog');
    rerender(open({ version: 5, state: 'halted' }));
    expect(screen.getByRole('alertdialog')).toBeVisible(); // not unmounted although the trigger is now disabled
    expect(within(dialog).getByText(t.common.stale('The rollout'))).toBeVisible();
    expect(within(dialog).getByRole('button', { name: t.halt.confirm })).toBeDisabled();
    expect(api.haltRollout).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: t.common.reload }));
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('keeps the dialog open and the typed name when the rollout leaves the open states under it', async () => {
    const { rerender } = mount('admin', open({ state: 'halted', version: 4 }));
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    rerender(open({ state: 'promoted', version: 5 }));
    expect(screen.getByRole('alertdialog')).toBeVisible();
    expect(screen.getByLabelText(t.typed.label('payments'))).toHaveValue('payments');
    expect(screen.getByRole('button', { name: t.promote.confirm })).toBeDisabled();
  });

  it('sends once when the button is pressed twice in the same tick', async () => {
    const api = fakeManagedApi({ haltRollout: () => new Promise(() => undefined) }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const confirm = within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm });
    act(() => {
      fireEvent.click(confirm);
      fireEvent.click(confirm);
    });
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
  });

  it('after an operation went through, the focus is on the group of actions, not lost to the page', async () => {
    const { onChanged } = mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByRole('group', { name: t.actions.label })).toHaveFocus());
  });

  it('a page left right after an operation went through cancels the pending focus move', async () => {
    const frames: FrameRequestCallback[] = [];
    const request = vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => frames.push(callback));
    const cancel = vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => undefined);
    try {
      const view = mount('publisher', open());
      // The group asks the page to read again and then waits one frame: the first frame requested after that is its own.
      let ours = -1;
      view.onChanged.mockImplementation(() => {
        ours = frames.length + 1;
      });
      await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
      await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
      await waitFor(() => expect(ours).toBeGreaterThan(0));
      expect(cancel).not.toHaveBeenCalledWith(ours);
      view.unmount();
      expect(cancel).toHaveBeenCalledWith(ours);
    } finally {
      request.mockRestore();
      cancel.mockRestore();
    }
  });
});

describe('Force promote', () => {
  const refused = open({ state: 'halted', halt_reason: [{ node_id: 'edge-1', code: 'BAD_ROUTE', pointer: '/spec/routes/0' }] });

  it('lists what the nodes refused, warns, and keeps Confirm disabled until the set name is typed exactly', async () => {
    const { api } = mount('admin', refused);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    const dialog = screen.getByRole('alertdialog', { name: t.promote.title('5') });
    expect(within(dialog).getByRole('button', { name: t.common.cancel })).toHaveFocus();
    expect(within(dialog).getByText(t.promote.warning)).toBeVisible();
    expect(within(dialog).getByText(t.promote.refused)).toBeVisible();
    expect(within(dialog).getByText('edge-1', { exact: false })).toBeVisible();
    expect(within(dialog).getByText('BAD_ROUTE')).toBeVisible();
    const confirm = within(dialog).getByRole('button', { name: t.promote.confirm });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(t.typed.reason);
    const field = within(dialog).getByLabelText(t.typed.label('payments'));
    await userEvent.type(field, 'payment');
    expect(confirm).toBeDisabled();
    await userEvent.type(field, 's');
    expect(confirm).toBeEnabled();
    await userEvent.click(confirm);
    await waitFor(() => expect(api.promoteRollout).toHaveBeenCalledWith('csrf-1', expect.any(String), expect.any(String), 4));
  });

  it('says that no node reported a refusal when none did', async () => {
    mount('admin', open());
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    expect(screen.getByText(t.promote.noRefusals)).toBeVisible();
    expect(screen.queryByText(t.promote.refused)).toBeNull();
  });

  it('when the step-up is no longer fresh, shows the sign-in-again panel instead of a usable Confirm, and pressing it starts the step-up', async () => {
    const startStepUp = vi.fn();
    const { api } = mount('admin', refused, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    expect(screen.getByRole('button', { name: t.promote.confirm })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.start }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    expect(api.promoteRollout).not.toHaveBeenCalled();
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the dialog does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mount('admin', refused, undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'too_large', startStepUp, assign });
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    expect(screen.queryByText(t.stepUp.draftKept)).toBeNull();
    expect(screen.getByText(t.stepUp.holdFailed.too_large)).toBeVisible();
    expect(screen.queryByRole('button', { name: t.stepUp.start })).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(api.promoteRollout).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });

  it('when the server says step_up_required although the page thought it was fresh, the same panel appears and nothing else changes', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }, 'admin');
    mount('admin', refused, api);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByRole('button', { name: t.stepUp.start })).toBeVisible();
    expect(api.promoteRollout).toHaveBeenCalledTimes(1);
  });

  it('a busy set says nothing was promoted, offers Try again and says how long the control plane asked to wait', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new ApiError(503, 'validator_busy', '', { code: 'validator_busy' }, 3); } }, 'admin');
    mount('admin', refused, api);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByRole('button', { name: t.common.tryAgain })).toBeVisible();
    expect(screen.getByText(t.common.retryAfter(3))).toBeVisible();
    expect(api.promoteRollout).toHaveBeenCalledTimes(1);
  });

  it('a 412 is about the rollout, not about a draft, and asks to read again', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null); } }, 'admin');
    mount('admin', refused, api);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByRole('button', { name: t.common.reload })).toBeVisible();
    expect(screen.getAllByText(t.common.stale('The rollout')).length).toBeGreaterThan(0);
    expect(screen.queryByText(/newer draft/)).toBeNull();
    expect(api.promoteRollout).toHaveBeenCalledTimes(1);
  });

  it('a 403 forbidden is shown as the control plane said it', async () => {
    const api = fakeManagedApi({ promoteRollout: async () => { throw new ApiError(403, 'forbidden', '', { code: 'forbidden', required_role: 'admin' }, null); } }, 'admin');
    mount('admin', refused, api);
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    await userEvent.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByText(managedStrings.problems.forbidden('admin'))).toBeVisible();
  });

  it('an unknown outcome where the distributor promoted it by itself is not claimed as this person action', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const api = fakeManagedApi({
      promoteRollout: async () => { throw new NoAnswer(); },
      getRollout: async () => ({ rollout: open({ state: 'promoted', promoted_by: 'system:distributor', version: 5 }), etag: '"5"', serverNow: null }),
    }, 'admin');
    mount('admin', refused, api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.promote.button }));
    await user.type(screen.getByLabelText(t.typed.label('payments')), 'payments');
    await user.click(screen.getByRole('button', { name: t.promote.confirm }));
    expect(await screen.findByText(t.promote.changed('promoted'))).toBeVisible();
  });
});

describe('a halt that landed and was followed by something else', () => {
  // The answer was lost; the first read shows the halt is ours (halted_by is the signed-in subject) but the rollout has moved on.
  const movedOn = (state: 'superseded' | 'promoted') =>
    fakeManagedApi({
      haltRollout: async () => { throw new NoAnswer(); },
      getRollout: async () => ({ rollout: open({ state, version: 6, halted_by: 'user-1', halt_reason: [{ node_id: null, code: 'MANUAL_HALT', pointer: '' }] }), etag: '"6"', serverNow: null }),
    }, 'publisher');

  it.each(['superseded', 'promoted'] as const)('says the halt was applied and that the rollout is now %s, and does not say it is halted', async (state) => {
    const api = movedOn(state);
    const { onChanged } = mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    const dialog = screen.getByRole('alertdialog');
    expect(await within(dialog).findByText(t.halt.appliedThenMoved(rolloutStateText(state)))).toBeVisible();
    expect(within(dialog).queryByText(t.halt.done)).toBeNull();
    expect(within(dialog).queryByRole('button', { name: t.halt.confirm })).toBeNull();
    expect(api.haltRollout).toHaveBeenCalledTimes(1);
    // The dialog is the only place that says it; closing it asks the page to read the rollout and puts the focus on the group.
    expect(onChanged).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: t.common.close }));
    expect(onChanged).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('alertdialog')).toBeNull();
    await waitFor(() => expect(screen.getByRole('group', { name: t.actions.label })).toHaveFocus());
  });

  it('puts the sentence in the live region the dialog already had, so it is announced', async () => {
    mount('publisher', open(), movedOn('superseded'));
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    const sentence = await screen.findByText(t.halt.appliedThenMoved(rolloutStateText('superseded')));
    expect(sentence).toHaveAttribute('role', 'status');
  });

  it('a halt that landed and left the rollout halted closes the dialog with no sentence of its own', async () => {
    const api = fakeManagedApi({
      haltRollout: async () => { throw new NoAnswer(); },
      getRollout: async () => ({ rollout: open({ state: 'halted', version: 5, halted_by: 'user-1' }), etag: '"5"', serverNow: null }),
    }, 'publisher');
    const { onChanged } = mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1));
    expect(screen.queryByText(t.halt.done)).toBeNull();
    expect(screen.queryByText(/Your halt was applied/)).toBeNull();
  });
});

describe('dialog behaviour', () => {
  it('returns the focus to the control that opened the dialog when it is cancelled', async () => {
    mount('publisher', open());
    const trigger = screen.getByRole('button', { name: t.halt.button });
    await userEvent.click(trigger);
    await userEvent.click(screen.getByRole('button', { name: t.common.cancel }));
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it('returns the focus to the control that opened the dialog when it is closed with Escape', async () => {
    mount('admin', open());
    const trigger = screen.getByRole('button', { name: t.promote.button });
    await userEvent.click(trigger);
    await userEvent.keyboard('{Escape}');
    expect(screen.queryByRole('alertdialog')).toBeNull();
    await waitFor(() => expect(trigger).toHaveFocus());
  });

  it('keeps the focus inside the dialog while it is open', async () => {
    mount('publisher', open());
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    const dialog = screen.getByRole('alertdialog');
    for (let step = 0; step < 4; step += 1) {
      await userEvent.tab();
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    }
  });

  it('cannot be cancelled while the halt is being sent, and the disabled Cancel says why', async () => {
    const api = fakeManagedApi({ haltRollout: () => new Promise(() => undefined) }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    const cancel = await screen.findByRole('button', { name: t.common.cancel });
    expect(cancel).toHaveAttribute('aria-disabled', 'true');
    expect(cancel).toHaveAccessibleDescription(t.common.cannotCancel);
    expect(screen.getByText(t.halt.sending)).toBeVisible();
    await userEvent.keyboard('{Escape}');
    expect(screen.getByRole('alertdialog')).toBeVisible();
  });

  it('describes why Confirm is off when the rollout changed under the dialog', async () => {
    const { rerender } = mount('publisher', open({ version: 4 }));
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    rerender(open({ version: 5 }));
    expect(screen.getByRole('button', { name: t.halt.confirm })).toHaveAccessibleDescription(t.common.stale('The rollout'));
  });
});

describe('the reason Confirm is off names the operation', () => {
  it('a halt that is asked to sign in again says Halt, not Force promote', async () => {
    const api = fakeManagedApi({ haltRollout: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }, 'publisher');
    mount('publisher', open(), api);
    await userEvent.click(screen.getByRole('button', { name: t.halt.button }));
    await userEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: t.halt.confirm }));
    const confirm = await screen.findByRole('button', { name: t.halt.confirm });
    await waitFor(() => expect(confirm).toBeDisabled());
    expect(screen.getByText(t.halt.needsStepUp)).toBeVisible();
    expect(screen.queryByText(t.promote.needsStepUp)).toBeNull();
    expect(confirm).toHaveAccessibleDescription(t.halt.needsStepUp);
  });
});

describe('Force promote: what is listed and what is said once', () => {
  it('does not list a manual halt as something a node refused', async () => {
    mount('admin', open({ state: 'halted', halt_reason: [{ node_id: null, code: 'MANUAL_HALT', pointer: '' }] }));
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    expect(screen.getByText(t.promote.noRefusals)).toBeVisible();
    expect(screen.queryByText('MANUAL_HALT')).toBeNull();
    expect(screen.queryByText(t.promote.refused)).toBeNull();
  });

  it('the sign-in-again panel says the unsaved edits are kept exactly once, and Confirm points at the reason it is off', async () => {
    mount('admin', open(), undefined, { stepUpUntil: '2000-01-01T00:00:00Z' });
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    expect(screen.getAllByText(t.stepUp.draftKept)).toHaveLength(1);
    expect(screen.getByRole('button', { name: t.promote.confirm })).toHaveAccessibleDescription(t.promote.needsStepUp);
  });

  it.each(['too_large', 'unavailable'] as const)('when the edits cannot be kept (%s) the dialog itself never navigates, the first press changes nothing and the claim is not shown', async (hold) => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mount('admin', open(), undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: hold, startStepUp, assign });
    await userEvent.click(screen.getByRole('button', { name: t.promote.button }));
    const dialog = screen.getByRole('alertdialog');
    expect(within(dialog).queryByText(t.stepUp.draftKept)).toBeNull();
    expect(within(dialog).getByText(t.stepUp.holdFailed[hold])).toBeVisible();
    expect(within(dialog).queryByRole('button', { name: t.stepUp.start })).toBeNull();
    expect(within(dialog).getByRole('button', { name: t.promote.confirm })).toBeDisabled();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(api.promoteRollout).not.toHaveBeenCalled();
    await userEvent.click(within(dialog).getByRole('button', { name: t.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    expect(assign).not.toHaveBeenCalled();
  });
});
