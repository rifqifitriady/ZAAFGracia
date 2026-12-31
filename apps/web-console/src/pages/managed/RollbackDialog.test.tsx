import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { problemText } from '../../managed/managedErrors';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import type { ManagedApi } from '../../managed/ManagedApi';
import { draftRead, fakeManagedApi, revision } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { RollbackAction, RollbackUnavailable } from './RollbackDialog';

const t = opsStrings.rollback;
const doc = (name: string, extra: unknown[] = []) => ({ spec: { listeners: [], routes: extra, backends: [], policies: [], plugins: [] }, metadata: { name } });
const target = { ...revision(3, { content_sha256: 'cd'.repeat(32) }), document: doc('old') };
const current = { ...revision(6, { content_sha256: 'ee'.repeat(32) }), document: doc('new', [{ id: 'r1' }]) };

function apiFor(over: Partial<ManagedApi> = {}) {
  return fakeManagedApi({
    listRevisions: async () => ({ items: [revision(6)], next_before: null }),
    getRevision: async (_id: string, generation: number) => (generation === 3 ? target : current),
    getDraft: async () => draftRead({ version: 9 }),
    ...over,
  }, 'admin');
}

function mount(api = apiFor(), session: Parameters<typeof fakeSessionValue>[0] = {}) {
  const onRolledBack = vi.fn();
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'admin', ...session })}>
        <RollbackAction generation={3} onRolledBack={onRolledBack} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, onRolledBack };
}

const openIt = async () => {
  await userEvent.click(screen.getByRole('button', { name: t.buttonOf('3') }));
  return await screen.findByRole('alertdialog', { name: t.title('3') });
};

afterEach(() => vi.useRealTimers());

describe('the Rollback dialog', () => {
  it('reads first, then states the new generation, the effect, the diff and the unchecked draft box; Cancel has the focus', async () => {
    mount();
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.publishes('7', '3'))).toBeVisible();
    expect(within(dialog).getByText(t.noCanary)).toBeVisible();
    expect(within(dialog).getByText(t.revalidated)).toBeVisible();
    expect(within(dialog).getByText(t.diff(0, 1, 1))).toBeVisible(); // the route list loses an entry and the name changes
    const box = within(dialog).getByRole('checkbox', { name: t.resetDraft });
    expect(box).not.toBeChecked();
    expect(within(dialog).getByRole('button', { name: opsStrings.common.cancel })).toHaveFocus();
  });

  it('says so when the revision has the same content as the current one, and still lets the control plane decide', async () => {
    mount(apiFor({ getRevision: async () => target, listRevisions: async () => ({ items: [revision(3)], next_before: null }) }));
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.sameContent)).toBeVisible();
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeEnabled();
  });

  it('cannot say what changes when the reads fail, and offers nothing to confirm', async () => {
    mount(apiFor({ getRevision: async () => { throw new ApiError(502, 'control_plane_unreachable', '', {}, null); } }));
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.unreadable)).toBeVisible();
    expect(within(dialog).queryByRole('button', { name: t.confirm })).toBeNull();
  });

  it('sends the generation, the generation it saw and no draft version by default, and shows the result card', async () => {
    const { api, onRolledBack } = mount();
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await screen.findByRole('heading', { name: t.resultTitle })).toBeVisible();
    expect(api.rollback).toHaveBeenCalledWith('csrf-1', expect.any(String), { generation: 3, currentGeneration: 6, draftVersion: null });
    expect(onRolledBack).toHaveBeenCalledTimes(1);
    expect(screen.getByText(opsStrings.rollback.resultOf)).toBeVisible();
  });

  it('with the box ticked, warns that the draft is replaced and sends the draft version the dialog read', async () => {
    const { api } = mount();
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('checkbox', { name: t.resetDraft }));
    expect(within(dialog).getByText(t.resetDraftOverwrites)).toBeVisible();
    await userEvent.click(within(dialog).getByRole('button', { name: t.confirm }));
    await waitFor(() => expect(api.rollback).toHaveBeenCalledWith('csrf-1', expect.any(String), { generation: 3, currentGeneration: 6, draftVersion: 9 }));
  });

  it('with an unreadable draft, the box is disabled and says why', async () => {
    mount(apiFor({ getDraft: async () => { throw new ApiError(502, 'control_plane_unreachable', '', {}, null); } }));
    const dialog = await openIt();
    expect(await within(dialog).findByRole('checkbox', { name: t.resetDraft })).toBeDisabled();
    expect(within(dialog).getByText(t.draftUnreadable)).toBeVisible();
  });

  it('says in the result card when the draft differs from the content that was rolled back to', async () => {
    mount(apiFor({ rollback: async () => ({ ...revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1' }), rollout: { id: '66666666-6666-4666-8666-666666666666', mode: 'immediate', state: 'promoted' }, draft_differs: true }) }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await screen.findByText(t.draftDiffers)).toBeVisible();
    expect(screen.getByRole('link', { name: /rollout/i })).toHaveAttribute('href', expect.stringContaining('66666666-6666-4666-8666-666666666666'));
  });

  it('sends once when Confirm is pressed twice in the same tick', async () => {
    const { api } = mount(apiFor({ rollback: () => new Promise(() => undefined) }));
    const dialog = await openIt();
    const confirm = await within(dialog).findByRole('button', { name: t.confirm });
    act(() => {
      fireEvent.click(confirm);
      fireEvent.click(confirm);
    });
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it('with a stale step-up shows the sign-in-again panel and keeps Confirm disabled', async () => {
    const startStepUp = vi.fn();
    const { api } = mount(apiFor(), { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeDisabled();
    await userEvent.click(within(dialog).getByRole('button', { name: opsStrings.stepUp.start }));
    expect(startStepUp).toHaveBeenCalled();
    expect(api.rollback).not.toHaveBeenCalled();
  });

  it.each(['too_large', 'unavailable'] as const)('when the unsaved edits cannot be kept (%s), the panel does not say they are kept, offers to sign in anyway and the first press does not navigate', async (hold) => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mount(apiFor(), { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: hold, startStepUp, assign });
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    expect(within(dialog).queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(within(dialog).getByText(opsStrings.stepUp.holdFailed[hold])).toBeVisible();
    expect(within(dialog).queryByRole('button', { name: opsStrings.stepUp.start })).toBeNull();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeDisabled();
    await userEvent.click(within(dialog).getByRole('button', { name: opsStrings.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    expect(assign).not.toHaveBeenCalled();
    expect(api.rollback).not.toHaveBeenCalled();
  });

  it('says the unsaved edits are kept exactly once, and Confirm points at the reason it is off', async () => {
    mount(apiFor(), { stepUpUntil: '2000-01-01T00:00:00Z' });
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    expect(within(dialog).getAllByText(opsStrings.stepUp.draftKept)).toHaveLength(1);
    expect(within(dialog).getByRole('button', { name: t.confirm })).toHaveAccessibleDescription(t.needsStepUp);
  });

  it('when the server says step_up_required although the page thought it was fresh, the same panel appears and nothing else is sent', async () => {
    const { api } = mount(apiFor({ rollback: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByRole('button', { name: opsStrings.stepUp.start })).toBeVisible();
    expect(within(dialog).getByRole('button', { name: t.confirm })).toBeDisabled();
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it('lists the errors of a 422 revision_invalid and says to choose another', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(422, 'revision_invalid', '', { code: 'revision_invalid', errors: [{ code: 'BAD_ROUTE', pointer: '/spec/routes/0', message: 'no such backend' }] }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.invalidTitle)).toBeVisible();
    expect(within(dialog).getByText('/spec/routes/0')).toBeVisible();
    expect(within(dialog).getByText(/no such backend/)).toBeVisible();
  });

  it('lists the errors of any refusal that names them, such as a policy that reuses the sign-in audience', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(422, 'admin_audience_reuse', '', { code: 'admin_audience_reuse', errors: [{ code: 'ADMIN_AUDIENCE_REUSE', pointer: '/spec/policies/2', message: 'use the API own audience' }] }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(problemText('admin_audience_reuse'))).toBeVisible();
    expect(within(dialog).getByText('/spec/policies/2')).toBeVisible();
    expect(within(dialog).getByText(/use the API own audience/)).toBeVisible();
  });

  it('says a 409 no_changes means the revision already equals the current one', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(409, 'no_changes', '', { code: 'no_changes' }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.noChanges)).toBeVisible();
  });

  it('says a 412 generation_conflict means a newer generation exists, and a draft 412 that the draft moved', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(412, 'generation_conflict', '', { code: 'generation_conflict' }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.moved)).toBeVisible();
  });

  it.each(['set_busy', 'validator_busy'])('a %s answer says nothing was published and offers Try again', async (code) => {
    mount(apiFor({ rollback: async () => { throw new ApiError(503, code, '', { code }, 2); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByRole('button', { name: opsStrings.common.tryAgain })).toBeVisible();
    expect(within(dialog).getByText(opsStrings.common.retryAfter(2))).toBeVisible();
  });

  it('with no answer, checks the revision list twice and finds its own rollback', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const ours = revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1', content_sha256: 'cd'.repeat(32) });
    let reads = 0; // the first call is the dialog's own read, the next two are the checks
    const { api } = mount(apiFor({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [++reads > 2 ? ours : revision(6)], next_before: null }) }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await screen.findByText(opsStrings.common.checking)).toBeVisible();
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.recovered)).toBeVisible();
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });

  it('with no answer and nothing created in two reads, says no new generation was seen', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    mount(apiFor({ rollback: async () => { throw new NoAnswer(); } }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.notCreated)).toBeVisible();
  });

  it('when the checks cannot settle it, says so, offers the revision list and never sends again', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const { api } = mount(apiFor({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [revision(7, { published_by: 'pat-publisher' })], next_before: null }) }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await screen.findByText(t.cannotTell)).toBeVisible();
    expect(screen.getByRole('link', { name: t.openRevisions })).toBeVisible();
    expect(api.rollback).toHaveBeenCalledTimes(1);
  });
});

describe('after the answer', () => {
  it.each([
    ['a 412 generation_conflict', 412, 'generation_conflict', t.moved],
    ['a 409 no_changes', 409, 'no_changes', t.noChanges],
  ])('%s: the dialog stops saying that it publishes, because nothing was published', async (_name, status, code, sentence) => {
    mount(apiFor({ rollback: async () => { throw new ApiError(status, code, '', { code }, null); } }));
    const dialog = await openIt();
    expect(await within(dialog).findByText(t.publishes('7', '3'))).toBeVisible();
    await userEvent.click(within(dialog).getByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(sentence)).toBeVisible();
    expect(within(dialog).queryByText(t.publishes('7', '3'))).toBeNull();
    expect(within(dialog).queryByText(t.noCanary)).toBeNull();
    expect(within(dialog).queryByText(t.revalidated)).toBeNull();
  });

  it('a request that was turned away before it did anything keeps saying what it would publish, since Try again goes back to it', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(503, 'set_busy', '', { code: 'set_busy' }, 2); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByRole('button', { name: opsStrings.common.tryAgain })).toBeVisible();
    expect(within(dialog).getByText(t.publishes('7', '3'))).toBeVisible();
  });

  it('the trigger button name contains its visible text, so a person who says the visible words reaches it', () => {
    mount();
    const visible = t.button;
    const button = screen.getByRole('button', { name: (name, element) => element.textContent === visible && name.includes(visible) });
    expect(button).toBeVisible();
  });

  it.each([
    ['no new generation was seen', t.notCreated],
    ['the checks cannot settle it', t.cannotTell],
  ])('when %s, the revision list link is there and closes the dialog it was pressed in', async (_name, sentence) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    mount(
      apiFor({
        rollback: async () => { throw new NoAnswer(); },
        listRevisions: async () => ({ items: [sentence === t.notCreated ? revision(6) : revision(7, { published_by: 'pat-publisher' })], next_before: null }),
      }),
    );
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('button', { name: t.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await within(dialog).findByText(sentence)).toBeVisible();
    await user.click(within(dialog).getByRole('link', { name: t.openRevisions }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    // Let what the closing dialog scheduled (the focus going back) run on the fake clock, not on the next test's.
    await act(async () => void (await vi.advanceTimersByTimeAsync(1000)));
  });

  it('the revision list link of the result card closes the dialog too, so it does not stay open over the list it points at', async () => {
    mount();
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    await userEvent.click(await within(dialog).findByRole('link', { name: t.openRevisions }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });
});

describe('what else the dialog says and does', () => {
  it('says the draft moved when the draft version no longer matches', async () => {
    mount(apiFor({ rollback: async () => { throw new ApiError(412, 'version_conflict', '', { code: 'version_conflict' }, null); } }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('checkbox', { name: t.resetDraft }));
    await userEvent.click(within(dialog).getByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByText(t.draftChanged)).toBeVisible();
  });

  it('shows a recovered rollback without claiming what happened to the draft or to the nodes', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'], shouldAdvanceTime: true });
    const ours = revision(7, { kind: 'rollback', rollback_of: 3, published_by: 'user-1', content_sha256: 'cd'.repeat(32) });
    let reads = 0;
    mount(apiFor({ rollback: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [++reads > 2 ? ours : revision(6)], next_before: null }) }));
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('button', { name: t.buttonOf('3') }));
    const dialog = await screen.findByRole('alertdialog', { name: t.title('3') });
    await user.click(await within(dialog).findByRole('checkbox', { name: t.resetDraft }));
    await user.click(within(dialog).getByRole('button', { name: t.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS)));
    expect(await within(dialog).findByText(t.recovered)).toBeVisible();
    expect(within(dialog).queryByText(t.draftReplaced)).toBeNull();
    expect(within(dialog).queryByText(t.draftDiffers)).toBeNull();
  });

  it('does not say what the nodes run until the control plane has reported the new generation', async () => {
    mount();
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    expect(await within(dialog).findByRole('heading', { name: t.resultTitle })).toBeVisible();
    expect(within(dialog).queryByText(new RegExp(`${t.resultFleet}:`))).toBeNull();
  });

  it('Cancel sends nothing and the focus goes back to the control that opened the dialog', async () => {
    const { api } = mount();
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    await userEvent.click(within(dialog).getByRole('button', { name: opsStrings.common.cancel }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    await waitFor(() => expect(screen.getByRole('button', { name: t.buttonOf('3') })).toHaveFocus());
    expect(api.rollback).not.toHaveBeenCalled();
  });

  it('Escape closes it and the focus goes back to the control that opened the dialog', async () => {
    mount();
    await openIt();
    await userEvent.keyboard('{Escape}');
    expect(screen.queryByRole('alertdialog')).toBeNull();
    await waitFor(() => expect(screen.getByRole('button', { name: t.buttonOf('3') })).toHaveFocus());
  });

  it('keeps the focus inside the dialog while it is open', async () => {
    mount();
    const dialog = await openIt();
    await within(dialog).findByText(t.publishes('7', '3'));
    for (let step = 0; step < 6; step += 1) {
      await userEvent.tab();
      expect(dialog).toContainElement(document.activeElement as HTMLElement);
    }
  });

  it('cannot be cancelled while the rollback is being sent, and the disabled Cancel says why', async () => {
    mount(apiFor({ rollback: () => new Promise(() => undefined) }));
    const dialog = await openIt();
    await userEvent.click(await within(dialog).findByRole('button', { name: t.confirm }));
    const cancel = await within(dialog).findByRole('button', { name: opsStrings.common.cancel });
    expect(cancel).toHaveAttribute('aria-disabled', 'true');
    expect(within(dialog).getByText(opsStrings.common.cannotCancel)).toBeVisible();
    await userEvent.keyboard('{Escape}');
    expect(screen.getByRole('alertdialog')).toBeVisible();
  });

  it('a person who cannot roll back gets no dialog from the disabled trigger shown in its place', async () => {
    render(
      <MemoryRouter>
        <RollbackUnavailable role="publisher" />
      </MemoryRouter>,
    );
    const button = screen.getByRole('button', { name: t.button });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    await userEvent.click(button);
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });
});
