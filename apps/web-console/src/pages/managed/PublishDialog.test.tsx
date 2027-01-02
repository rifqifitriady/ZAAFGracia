import { act, render, screen, waitFor } from '@testing-library/react';
import { StrictMode } from 'react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { opsStrings } from '../../i18n/managedOps';
import { publishStrings } from '../../i18n/managedPublish';
import { RECHECK_DELAY_MS } from '../../managed/publishFlow';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import type { ManagedRole } from '../../managed/types';
import type { ReviewSnapshot } from '../../managed/useReviewData';
import { draftRead, fakeManagedApi, policy, publishedRevision, revision, SHA, setSummary } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { PublishDialog } from './PublishDialog';

const review = (over: Partial<ReviewSnapshot> = {}): ReviewSnapshot => ({
  draft: draftRead({ content_sha256: SHA, version: 3 }),
  set: setSummary({ generation: 5 }),
  revision: { ...revision(5, { content_sha256: 'cd'.repeat(32) }), document: {} },
  policy: policy(),
  canary: { kind: 'known', count: 2 },
  readAt: 1,
  ...over,
});

function mount(api = fakeManagedApi({}, 'publisher'), over: Partial<React.ComponentProps<typeof PublishDialog>> = {}) {
  const props = {
    isOpen: true,
    review: review(),
    reviewedSha: SHA,
    reviewedGeneration: 5,
    changes: { add: 1, remove: 2, replace: 3 },
    refreshing: false,
    onClose: vi.fn(),
    onPublished: vi.fn(),
    onReviewAgain: vi.fn(),
    ...over,
  };
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'publisher' })}>
        <PublishDialog {...props} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, props };
}

describe('PublishDialog', () => {
  it('states the generation, the changes, the canary effect and the reviewed content, and publishes on confirm', async () => {
    const { api, props } = mount();
    expect(screen.getByRole('alertdialog', { name: 'Publish generation 6' })).toBeInTheDocument();
    expect(screen.getByText('6 changes: 1 added, 2 removed, 3 changed.')).toBeInTheDocument();
    expect(screen.getByText('This publishes generation 6. 2 canary nodes get it first and stay connected for 600 seconds before every other node gets it.')).toBeInTheDocument();
    expect(screen.getByText(SHA.slice(0, 12))).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(props.onPublished).toHaveBeenCalledTimes(1));
    expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 });
  });

  it('says there is no canary node when none is registered', () => {
    mount(undefined, { review: review({ canary: { kind: 'known', count: 0 } }) });
    expect(screen.getByText('No canary node is registered: this goes to every node at once.')).toBeInTheDocument();
  });

  it('says it could not count the canary nodes when it could not', () => {
    mount(undefined, { review: review({ canary: { kind: 'unknown' } }) });
    expect(screen.getByText(/could not be counted/)).toBeInTheDocument();
  });

  it('waits for the fresh read before it lets anyone publish', () => {
    mount(undefined, { refreshing: true });
    expect(screen.getByText('Checking the latest state…')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Publish' })).toBeDisabled();
  });

  it('does not publish before there is a read at all', () => {
    mount(undefined, { review: null });
    expect(screen.getByRole('button', { name: 'Publish' })).toBeDisabled();
  });

  it('stops and offers a new review when the draft changed after it was reviewed, without sending anything', async () => {
    const { api, props } = mount(undefined, { reviewedSha: 'ee'.repeat(32) });
    expect(screen.getByRole('alert')).toHaveTextContent('The draft changed after you reviewed it. Review again.');
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Review again' }));
    expect(props.onReviewAgain).toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
  });

  it('stops and offers a new review when a newer generation was published after the review, even though the draft is the same', async () => {
    const { api, props } = mount(undefined, { review: review({ set: setSummary({ generation: 6 }) }), reviewedGeneration: 5 });
    expect(screen.getByRole('alert')).toHaveTextContent('A newer revision (generation 6) was published after you reviewed this draft. Review again.');
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Review again' }));
    expect(props.onReviewAgain).toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
  });

  describe('the errors of a 422', () => {
    const refuse = (code: string, errors?: unknown) => {
      const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(422, code, 't', { code, ...(errors === undefined ? {} : { errors }) })) }, 'publisher');
      mount(api);
      return api;
    };

    it.each([
      ['admin_audience_reuse', 'ADMIN_AUDIENCE_REUSE', '/spec/policies/2', 'use the API own audience'],
      ['secret_unavailable', 'SECRET_UNAVAILABLE', '/spec/policies/3/secret', 'the secret is not stored'],
      ['secret_kind_mismatch', 'SECRET_KIND_MISMATCH', '/spec/policies/4/secret', 'the secret is not a bearer token'],
      ['credential_set_unknown', 'CREDENTIAL_SET_UNKNOWN', '/spec/routes/1/credentials', 'no such credential set'],
    ])('lists the pointer, the code and the message of each entry of a %s refusal', async (code, entryCode, pointer, message) => {
      refuse(code, [{ code: entryCode, pointer, message }, { code: 'OTHER', pointer: '/spec/other', message: 'another problem' }]);
      await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('Nothing was published.');
      expect(screen.getByText(pointer)).toBeVisible();
      expect(screen.getByText(entryCode)).toBeVisible();
      expect(screen.getByText(message)).toBeVisible();
      expect(screen.getByText('/spec/other')).toBeVisible();
      expect(screen.getAllByRole('listitem')).toHaveLength(2);
    });

    it.each([
      ['no errors at all', undefined],
      ['an empty list', []],
    ])('shows a 422 with %s as before, without a list', async (_name, errors) => {
      refuse('request_invalid', errors);
      await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('Nothing was published.');
      expect(alert).toHaveTextContent('request_invalid');
      expect(screen.queryByRole('list')).toBeNull();
    });

    it('shows the entries as text, never as HTML', async () => {
      refuse('secret_unavailable', [{ code: 'SECRET_UNAVAILABLE', pointer: '/spec/<img src=x onerror=alert(1)>', message: '<b>bold</b> <script>alert(1)</script>' }]);
      await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
      await screen.findByRole('alert');
      expect(screen.getByText(/<b>bold<\/b>/)).toBeVisible();
      expect(screen.getByText('/spec/<img src=x onerror=alert(1)>')).toBeVisible();
      expect(document.querySelector('dialog img, [role="alertdialog"] img, [role="alertdialog"] b, [role="alertdialog"] script')).toBeNull();
    });
  });

  it('shows a refusal with the request id, says nothing was published, and offers a new review for a conflict', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(412, 'generation_conflict', 't', { code: 'generation_conflict', request_id: 'req-77' })) }, 'publisher');
    const { props } = mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Nothing was published.');
    expect(alert).toHaveTextContent('A new revision was published since you opened this page.');
    expect(alert).toHaveTextContent('req-77');
    await userEvent.click(screen.getByRole('button', { name: 'Review again' }));
    expect(props.onReviewAgain).toHaveBeenCalled();
  });

  it('offers no new review for a refusal that a new review cannot fix', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(403, 'step_up_required', 't', { code: 'step_up_required' })) }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Nothing was published.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Review again' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Close' })).toBeInTheDocument();
  });

  it('shows how long the control plane asks to wait when it is busy', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(503, 'validator_busy', 't', { code: 'validator_busy' }, 7)) }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('The control plane asks you to wait 7 seconds before you try again.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('says the identity provider could not be reached, not that the control plane was busy, and keeps the wait it asked for', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(503, 'idp_unavailable', 't', { code: 'idp_unavailable' }, 5)) }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Nothing was published. The identity provider could not be reached; try again in a moment.')).toBeInTheDocument();
    expect(screen.getByText('The console asks you to wait 5 seconds before you try again.')).toBeInTheDocument();
    expect(screen.queryByText(/control plane was busy/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
    expect(api.publish).toHaveBeenCalledTimes(1);
    expect(api.listRevisions).not.toHaveBeenCalled();
  });

  it('says nothing about waiting when the wait time is zero', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(503, 'set_busy', 't', { code: 'set_busy' }, 0)) }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText(/The control plane was busy/)).toBeInTheDocument();
    expect(screen.queryByText(/asks you to wait/)).toBeNull();
  });

  it('says nothing about waiting when the control plane gave no wait time', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(503, 'set_busy', 't', { code: 'set_busy' })) }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText(/The control plane was busy/)).toBeInTheDocument();
    expect(screen.queryByText(/asks you to wait/)).toBeNull();
  });

  it('shows the problem and the request id for a refusal that needs a reload, with Close and no retry', async () => {
    const api = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(428, 'precondition_required', 't', { code: 'precondition_required', request_id: 'req-5' })) }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Nothing was published.');
    expect(alert).toHaveTextContent('Reload the page and try again.');
    expect(alert).toHaveTextContent('req-5');
    expect(screen.getByRole('button', { name: 'Close' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Review again' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('offers Try again for a busy control plane, and sends the publish again only when the person presses it', async () => {
    const busy = fakeManagedApi({ publish: vi.fn().mockRejectedValueOnce(new ApiError(503, 'set_busy', 't', { code: 'set_busy' })).mockResolvedValue(publishedRevision()) }, 'publisher');
    const first = mount(busy);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText(/The control plane was busy/)).toBeInTheDocument();
    expect(busy.publish).toHaveBeenCalledTimes(1);
    await userEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(first.props.onPublished).toHaveBeenCalled());
    expect(busy.publish).toHaveBeenCalledTimes(2);
  });

  describe('when the answer is lost', () => {
    afterEach(() => {
      vi.useRealTimers();
    });

    // The sentence for the moment of checking must not appear once the check has finished.
    function expectNoCheckingWording(alert: HTMLElement) {
      expect(alert).not.toHaveTextContent('It will read the revisions');
      expect(alert).not.toHaveTextContent('cannot say whether this was published');
      expect(alert).not.toHaveTextContent('Do not publish again');
    }

    async function publishWithFakeTimers() {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
      await user.click(screen.getByRole('button', { name: 'Publish' }));
      // The flow reads, waits RECHECK_DELAY_MS, and reads again.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(RECHECK_DELAY_MS);
      });
    }

    it('never offers a retry when no new generation was created, and shows the problem with its request id', async () => {
      const lost = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(500, 'internal_error', 't', { code: 'internal_error', request_id: 'req-9' })), listRevisions: async () => ({ items: [revision(5)], next_before: null }) }, 'publisher');
      mount(lost);
      await publishWithFakeTimers();
      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('No new generation has appeared yet.');
      expect(alert).toHaveTextContent('internal_error');
      expect(alert).toHaveTextContent('req-9');
      expect(alert).toHaveTextContent(publishStrings.publish.notCreatedProblem);
      expectNoCheckingWording(alert);
      // It does not say "created" or "not created" as a fact: a slow control plane can still land the publish, so it points at the revisions.
      expect(alert).not.toHaveTextContent(/was created|was not created/);
      expect(screen.getByRole('link', { name: 'Open the revisions' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
      expect(lost.publish).toHaveBeenCalledTimes(1);
    });

    it('shows the problem text and request id, a link to the revisions and no retry when it cannot tell', async () => {
      const lost = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(500, 'internal_error', 't', { code: 'internal_error', request_id: 'req-9' })), listRevisions: async () => ({ items: [revision(7)], next_before: null }) }, 'publisher');
      mount(lost);
      await publishWithFakeTimers();
      const alert = await screen.findByRole('alert');
      expect(alert).toHaveTextContent('could not find out whether the revision was created');
      expect(alert).toHaveTextContent(publishStrings.publish.cannotTellProblem);
      expectNoCheckingWording(alert);
      expect(alert).toHaveTextContent('internal_error');
      expect(alert).toHaveTextContent('req-9');
      expect(screen.getByRole('link', { name: 'Open the revisions' })).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
      expect(lost.publish).toHaveBeenCalledTimes(1);
    });

    it('hands the revision it found to the page and says it was recovered', async () => {
      const mine = revision(6, { content_sha256: SHA, published_by: 'user-1', kind: 'publish' });
      const lost = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => ({ items: [mine], next_before: null }) }, 'publisher');
      const { props } = mount(lost);
      await publishWithFakeTimers();
      await waitFor(() => expect(props.onPublished).toHaveBeenCalledWith(expect.objectContaining({ generation: 6, rollout: null }), true));
      expect(lost.publish).toHaveBeenCalledTimes(1);
    });
  });

  it('sends one publish for a double click and for a mount under StrictMode', async () => {
    const api = fakeManagedApi({ publish: () => new Promise<never>(() => undefined) }, 'publisher');
    render(
      <StrictMode>
        <MemoryRouter>
          <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'publisher' })}>
            <PublishDialog isOpen review={review()} reviewedSha={SHA} reviewedGeneration={5} changes={{ add: 1, remove: 0, replace: 0 }} refreshing={false} onClose={vi.fn()} onPublished={vi.fn()} onReviewAgain={vi.fn()} />
          </ManagedSessionContext.Provider>
        </MemoryRouter>
      </StrictMode>,
    );
    await userEvent.dblClick(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Publishing…')).toBeInTheDocument();
    expect(api.publish).toHaveBeenCalledTimes(1);
  });

  it('sends the publish once and offers Try again only after the busy answer', async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => (release = resolve));
    let calls = 0;
    const api = fakeManagedApi({ publish: async () => { calls += 1; await gate; throw new ApiError(503, 'set_busy', 't', { code: 'set_busy', request_id: 'r' }); } }, 'publisher');
    mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Publishing…')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    release();
    const again = await screen.findByRole('button', { name: 'Try again' });
    expect(again).toBeEnabled();
    expect(calls).toBe(1);
  });

  it('cannot be closed while the request is out', async () => {
    const api = fakeManagedApi({ publish: () => new Promise<never>(() => undefined) }, 'publisher');
    const { props } = mount(api);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText('Publishing…')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveAttribute('aria-disabled', 'true');
    await userEvent.keyboard('{Escape}');
    expect(props.onClose).not.toHaveBeenCalled();
  });
});

function mountAs(role: ManagedRole, api = fakeManagedApi({}, role), session: Parameters<typeof fakeSessionValue>[0] = {}) {
  const props = { isOpen: true, review: review(), reviewedSha: SHA, reviewedGeneration: 5, changes: { add: 1, remove: 2, replace: 3 }, refreshing: false, onClose: vi.fn(), onPublished: vi.fn(), onReviewAgain: vi.fn() };
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role, ...session })}>
        <PublishDialog {...props} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, props };
}

describe('PublishDialog: Skip canary', () => {
  const s = opsStrings.skip;

  afterEach(() => {
    vi.useRealTimers();
  });

  it('is a usable box for an admin and unchecked by default; the normal publish is unchanged', async () => {
    const { api } = mountAs('admin');
    expect(screen.getByRole('checkbox', { name: s.label })).not.toBeChecked();
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 }));
  });

  it('is shown to a publisher as a disabled box with the reason, and ticking it does nothing', async () => {
    mountAs('publisher');
    const box = screen.getByRole('checkbox', { name: s.label });
    expect(box).toBeDisabled();
    expect(box).toHaveAccessibleDescription(new RegExp(s.notAdmin));
    await userEvent.click(box);
    expect(box).not.toBeChecked();
  });

  it('keeps publishing without skipping working for a publisher, with no step-up asked even when the sign-in is old', async () => {
    const startStepUp = vi.fn();
    const { api, props } = mountAs('publisher', undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    expect(screen.queryByRole('button', { name: opsStrings.stepUp.start })).toBeNull();
    expect(screen.getByRole('button', { name: 'Publish' })).toBeEnabled();
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    await waitFor(() => expect(props.onPublished).toHaveBeenCalledTimes(1));
    expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5 });
    expect(startStepUp).not.toHaveBeenCalled();
  });

  it('when ticked: warns, states the effect, replaces Publish by the typed confirmation and keeps it disabled until the name matches', async () => {
    const { api } = mountAs('admin');
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    expect(screen.getByText(s.warning)).toBeVisible();
    expect(screen.getByText(s.effect(6))).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    const confirm = screen.getByRole('button', { name: s.confirm });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(opsStrings.typed.reason);
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    expect(confirm).toBeEnabled();
    await userEvent.click(confirm);
    await waitFor(() => expect(api.publish).toHaveBeenCalledWith('csrf-1', expect.any(String), { draftVersion: 3, generation: 5, mode: 'immediate' }));
  });

  it('unticking goes back to the normal publish and forgets what was typed', async () => {
    mountAs('admin');
    const box = screen.getByRole('checkbox', { name: s.label });
    await userEvent.click(box);
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'pay');
    await userEvent.click(box);
    expect(screen.getByRole('button', { name: 'Publish' })).toBeEnabled();
    await userEvent.click(box);
    expect(screen.getByLabelText(opsStrings.typed.label('payments'))).toHaveValue('');
  });

  it('with a stale step-up shows the panel and keeps the confirm disabled', async () => {
    const startStepUp = vi.fn();
    const { api } = mountAs('admin', undefined, { stepUpUntil: '2000-01-01T00:00:00Z', startStepUp });
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    const confirm = screen.getByRole('button', { name: s.confirm });
    expect(confirm).toBeDisabled();
    expect(confirm).toHaveAccessibleDescription(s.needsStepUp);
    await userEvent.click(screen.getByRole('button', { name: opsStrings.stepUp.start }));
    expect(startStepUp).toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
  });

  it('when keeping the unsaved edits failed, the panel does not say they are kept, offers to sign in anyway and the dialog does not navigate by itself', async () => {
    const startStepUp = vi.fn();
    const assign = vi.fn();
    const { api } = mountAs('admin', undefined, { stepUpUntil: '2000-01-01T00:00:00Z', stepUpHold: 'too_large', startStepUp, assign });
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    expect(screen.queryByText(opsStrings.stepUp.draftKept)).toBeNull();
    expect(screen.getByText(opsStrings.stepUp.holdFailed.too_large)).toBeVisible();
    expect(screen.getByRole('button', { name: s.confirm })).toBeDisabled();
    expect(assign).not.toHaveBeenCalled();
    expect(startStepUp).not.toHaveBeenCalled();
    expect(api.publish).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: opsStrings.stepUp.startAnyway }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    expect(assign).not.toHaveBeenCalled();
  });

  it('shows the same panel when the server says step_up_required', async () => {
    const api = fakeManagedApi({ publish: async () => { throw new ApiError(403, 'step_up_required', '', { code: 'step_up_required' }, null); } }, 'admin');
    mountAs('admin', api);
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: s.confirm }));
    expect(await screen.findByRole('button', { name: opsStrings.stepUp.start })).toBeVisible();
    expect(screen.getAllByRole('button', { name: opsStrings.stepUp.start })).toHaveLength(1);
  });

  it('shows the control planes 403 for a role the page thought was enough', async () => {
    const api = fakeManagedApi({ publish: async () => { throw new ApiError(403, 'forbidden', '', { code: 'forbidden', required_role: 'admin' }, null); } }, 'admin');
    mountAs('admin', api);
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: s.confirm }));
    expect(await screen.findByText(/It needs the admin role/)).toBeVisible();
  });

  it('with no answer, reads the revisions like any publish and never sends again', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const ours = revision(6, { content_sha256: SHA, published_by: 'user-1', draft_version: 3 });
    const api = fakeManagedApi({ publish: async () => { throw new NoAnswer(); }, listRevisions: async () => ({ items: [ours], next_before: null }) }, 'admin');
    const { props } = mountAs('admin', api);
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    await user.click(screen.getByRole('checkbox', { name: s.label }));
    await user.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await user.click(screen.getByRole('button', { name: s.confirm }));
    await act(async () => void (await vi.advanceTimersByTimeAsync(0)));
    expect(props.onPublished).toHaveBeenCalledWith(expect.objectContaining({ generation: 6 }), true);
    expect(api.publish).toHaveBeenCalledTimes(1);
  });

  describe('after a busy answer while skipping', () => {
    const busyOnce = () => {
      let calls = 0;
      return fakeManagedApi({
        publish: async () => {
          calls += 1;
          if (calls === 1) throw new ApiError(503, 'set_busy', '', { code: 'set_busy' }, 2);
          return publishedRevision({ generation: 6 });
        },
      }, 'admin');
    };
    const tickAndSend = async (api: ReturnType<typeof busyOnce>) => {
      mountAs('admin', api);
      await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
      await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
      await userEvent.click(screen.getByRole('button', { name: s.confirm }));
      return await screen.findByRole('button', { name: 'Try again' });
    };

    it('Try again keeps skipping the canary: the second send carries the immediate mode too', async () => {
      const api = busyOnce();
      const again = await tickAndSend(api);
      expect(again).toBeEnabled();
      await userEvent.click(again);
      await waitFor(() => expect(api.publish).toHaveBeenCalledTimes(2));
      expect(api.publish).toHaveBeenNthCalledWith(1, 'csrf-1', expect.any(String), { draftVersion: 3, generation: 5, mode: 'immediate' });
      expect(api.publish).toHaveBeenNthCalledWith(2, 'csrf-1', expect.any(String), { draftVersion: 3, generation: 5, mode: 'immediate' });
    });

    it('Try again is off while the typed name no longer matches, and comes back when it matches again', async () => {
      const api = busyOnce();
      const again = await tickAndSend(api);
      const field = screen.getByLabelText(opsStrings.typed.label('payments'));
      await userEvent.type(field, 'x');
      expect(again).toBeDisabled();
      await userEvent.click(again);
      expect(api.publish).toHaveBeenCalledTimes(1);
      await userEvent.type(field, '{Backspace}');
      expect(again).toBeEnabled();
    });
  });

  it('locks the Skip canary box while the request is out and after the answer', async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const api = fakeManagedApi({ publish: async () => { await gate; throw new ApiError(503, 'set_busy', '', { code: 'set_busy' }, null); } }, 'admin');
    mountAs('admin', api);
    const box = screen.getByRole('checkbox', { name: s.label });
    await userEvent.click(box);
    expect(box).toBeEnabled();
    await userEvent.type(screen.getByLabelText(opsStrings.typed.label('payments')), 'payments');
    await userEvent.click(screen.getByRole('button', { name: s.confirm }));
    expect(await screen.findByText('Publishing…')).toBeInTheDocument();
    expect(box).toBeDisabled();
    release();
    await screen.findByRole('button', { name: 'Try again' });
    expect(box).toBeDisabled();
    expect(box).toBeChecked();
  });

  it('starts over each time the dialog opens', async () => {
    const props = { isOpen: true, review: review(), reviewedSha: SHA, reviewedGeneration: 5, changes: { add: 0, remove: 0, replace: 0 }, refreshing: false, onClose: vi.fn(), onPublished: vi.fn(), onReviewAgain: vi.fn() };
    const api = fakeManagedApi({}, 'admin');
    const tree = (isOpen: boolean) => (
      <MemoryRouter>
        <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'admin' })}>
          <PublishDialog {...props} isOpen={isOpen} />
        </ManagedSessionContext.Provider>
      </MemoryRouter>
    );
    const view = render(tree(true));
    await userEvent.click(screen.getByRole('checkbox', { name: s.label }));
    view.rerender(tree(false));
    view.rerender(tree(true));
    expect(screen.getByRole('checkbox', { name: s.label })).not.toBeChecked();
  });
});
