import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer } from '../../api/client';
import { ManagedSessionContext } from '../../managed/ManagedContext';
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

  it('never offers a retry when the outcome is unknown, and says what it found', { timeout: 15_000 }, async () => {
    const lost = fakeManagedApi({ publish: async () => Promise.reject(new NoAnswer()), listRevisions: async () => ({ items: [revision(5)], next_before: null }) }, 'publisher');
    mount(lost);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText(/No new generation was created/, undefined, { timeout: 6000 })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    expect(lost.publish).toHaveBeenCalledTimes(1);
  });

  it('shows the problem text, never a retry, for a 5xx that may or may not have written', { timeout: 15_000 }, async () => {
    const lost = fakeManagedApi({ publish: async () => Promise.reject(new ApiError(500, 'internal_error', 't', {})), listRevisions: async () => ({ items: [revision(7)], next_before: null }) }, 'publisher');
    mount(lost);
    await userEvent.click(screen.getByRole('button', { name: 'Publish' }));
    expect(await screen.findByText(/could not find out whether the revision was created/, undefined, { timeout: 6000 })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open the revisions' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull();
    expect(lost.publish).toHaveBeenCalledTimes(1);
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
