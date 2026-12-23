import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { ManagedSessionContext } from '../../managed/ManagedContext';
import { fakeManagedApi, node, nodesResponse, publishedRevision, rolloutDetail, rolloutSummary, SET_ID, SHA } from '../../test/fakeManagedApi';
import { fakeSessionValue } from '../../test/sessionValue';
import { PublishResult } from './PublishResult';

const detailOf = (generation: number) => async () => ({
  rollout: rolloutDetail({ id: 'r1', state: 'canary', target: { generation, content_sha256: SHA, kind: 'publish', rollback_of: null } }),
  etag: '"4"',
  serverNow: Date.parse('2026-12-16T12:00:00Z'),
});

const caughtUp = (generation: number) =>
  nodesResponse([node('a', { canary: true, active: { epoch: 1, generation, content_sha256: SHA }, desired: { epoch: 1, generation, content_sha256: SHA } })], {
    desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA },
    rollout: { id: 'r1', state: 'canary', mode: 'canary', target_generation: generation, baseline_generation: generation - 1 },
  });

function mount(api = fakeManagedApi({}, 'publisher'), revision = publishedRevision(), recovered = false) {
  const onDone = vi.fn();
  render(
    <MemoryRouter>
      <ManagedSessionContext.Provider value={fakeSessionValue({ api, role: 'publisher' })}>
        <PublishResult revision={revision} recovered={recovered} onDone={onDone} />
      </ManagedSessionContext.Provider>
    </MemoryRouter>,
  );
  return { api, onDone };
}

describe('PublishResult', () => {
  it('is neutral, says what was created, and waits for the control plane to report the generation', async () => {
    mount(fakeManagedApi({ listNodes: async () => nodesResponse(), listRollouts: async () => ({ items: [rolloutSummary({ target_generation: 5, state: 'promoted' })], next_before: null }) }, 'publisher'));
    expect(screen.getByRole('heading', { name: 'Published as generation 6' })).toBeInTheDocument();
    expect(screen.getByText('Configuration sent. Waiting for gateway confirmation.')).toBeInTheDocument();
    expect(await screen.findByText('Waiting for the control plane to report generation 6.')).toBeInTheDocument();
    expect(screen.queryByText(/Active/)).toBeNull();
  });

  it('shows the fleet and links to the rollout once generation 6 is reported', async () => {
    mount(
      fakeManagedApi(
        {
          listNodes: async () => caughtUp(6),
          getRollout: detailOf(6),
          listRollouts: async () => ({ items: [rolloutSummary({ id: 'r1', target_generation: 6, state: 'canary' })], next_before: null }),
        },
        'publisher',
      ),
    );
    expect(await screen.findByRole('link', { name: 'View the rollout' })).toHaveAttribute('href', expect.stringContaining('/configuration/rollouts/'));
    await waitFor(() => expect(screen.queryByText('Waiting for the control plane to report generation 6.')).toBeNull());
  });

  it('says it cannot speak for generation 6 when the control plane reports a newer generation', async () => {
    mount(
      fakeManagedApi(
        {
          listNodes: async () => caughtUp(7),
          getRollout: detailOf(7),
          listRollouts: async () => ({ items: [rolloutSummary({ id: 'r1', target_generation: 7, state: 'canary' })], next_before: null }),
        },
        'publisher',
      ),
    );
    expect(await screen.findByText('A newer generation was published after this one, so this page does not describe the fleet for this generation.')).toBeInTheDocument();
    expect(screen.queryByText('Waiting for the control plane to report generation 6.')).toBeNull();
    expect(screen.queryByText(/Active/)).toBeNull();
  });

  it('describes the rollout the control plane opened: mode, cohort and soak', () => {
    mount();
    expect(screen.getByText('canary rollout, 1 canary node, 600 seconds of soak')).toBeInTheDocument();
  });

  it('links to the rollout the control plane opened in its answer, before the fleet reading reports anything', () => {
    mount();
    expect(screen.getByRole('link', { name: 'View the rollout' })).toHaveAttribute('href', '/configuration/rollouts/55555555-5555-4555-8555-555555555555');
  });

  it('describes a publish to a set with no registered nodes as the control plane answered it, without a soak claim', () => {
    mount(undefined, publishedRevision({ rollout: { id: '66666666-6666-4666-8666-666666666666', mode: 'immediate', state: 'promoted', cohort_size: 0, soak_seconds: 0 } }));
    expect(screen.getByText('immediate rollout, 0 canary nodes, 0 seconds of soak')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View the rollout' })).toHaveAttribute('href', '/configuration/rollouts/66666666-6666-4666-8666-666666666666');
  });

  it('says so when the revision was found by reading the revisions after an unanswered publish', () => {
    mount(undefined, publishedRevision({ rollout: null }), true);
    expect(screen.getByText('The control plane did not answer, but the revision was created. Published as generation 6.')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'View the rollout' })).toBeNull();
  });

  it('hands control back with the button', async () => {
    const { onDone } = mount();
    await userEvent.click(await screen.findByRole('button', { name: 'Back to the review' }));
    expect(onDone).toHaveBeenCalled();
  });
});
