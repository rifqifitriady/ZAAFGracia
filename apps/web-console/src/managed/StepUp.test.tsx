import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { MemoryRouter, useLocation } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import { opsStrings } from '../i18n/managedOps';
import { fakeSessionValue } from '../test/sessionValue';
import { ManagedSessionContext } from './ManagedContext';
import { StepUpNotice } from './StepUpNotice';
import { StepUpPanel } from './StepUpPanel';
import { STEP_UP_RESULTS } from './stepUp';
import { TypedConfirm, typedMatches } from './TypedConfirm';

const t = opsStrings;

describe('StepUpPanel', () => {
  it('explains, says edits are kept and starts the step-up on press', async () => {
    const startStepUp = vi.fn();
    render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', startStepUp })}>
        <StepUpPanel />
      </ManagedSessionContext.Provider>,
    );
    expect(screen.getByText(t.stepUp.body)).toBeInTheDocument();
    expect(screen.getByText(t.stepUp.draftKept)).toBeInTheDocument();
    expect(screen.queryByText(t.stepUp.editsNotKept)).toBeNull();
    expect(screen.queryByText(t.stepUp.bodyInline)).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.start }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
  });

  it.each(['too_large', 'unavailable'] as const)('does not say edits are kept when keeping them failed (%s), and offers to go on anyway', (hold) => {
    render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', stepUpHold: hold })}>
        <StepUpPanel />
      </ManagedSessionContext.Provider>,
    );
    expect(screen.queryByText(t.stepUp.draftKept)).toBeNull();
    expect(screen.getByRole('alert')).toHaveTextContent(t.stepUp.holdFailed[hold]);
    expect(screen.queryByRole('button', { name: t.stepUp.start })).toBeNull();
    expect(screen.getByRole('button', { name: t.stepUp.startAnyway })).toBeInTheDocument();
  });

  it('makes no claim about edits for a form that keeps nothing, but still stops on a failed hold and starts on press', async () => {
    const startStepUp = vi.fn();
    const view = render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', startStepUp })}>
        <StepUpPanel keepsEdits={false} />
      </ManagedSessionContext.Provider>,
    );
    expect(screen.getByText(t.stepUp.bodyInline)).toBeInTheDocument();
    expect(screen.queryByText(t.stepUp.body)).toBeNull();
    expect(screen.getByText(t.stepUp.editsNotKept)).toBeInTheDocument();
    expect(screen.queryByText(t.stepUp.draftKept)).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.start }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
    view.unmount();
    render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', stepUpHold: 'too_large' })}>
        <StepUpPanel keepsEdits={false} />
      </ManagedSessionContext.Provider>,
    );
    expect(screen.getByRole('button', { name: t.stepUp.startAnyway })).toBeInTheDocument();
    expect(screen.getByText(t.stepUp.editsNotKept)).toBeInTheDocument();
  });

  it('forgets a failed hold when the panel goes away, so the next dialog does not repeat it', () => {
    const clearStepUpHold = vi.fn();
    const view = render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', stepUpHold: 'too_large', clearStepUpHold })}>
        <StepUpPanel />
      </ManagedSessionContext.Provider>,
    );
    expect(clearStepUpHold).not.toHaveBeenCalled();
    view.unmount();
    expect(clearStepUpHold).toHaveBeenCalledTimes(1);
  });

  it('keeps the claim when the edits were kept or there was nothing to keep', () => {
    render(
      <ManagedSessionContext.Provider value={fakeSessionValue({ role: 'admin', stepUpHold: 'held' })}>
        <StepUpPanel />
      </ManagedSessionContext.Provider>,
    );
    expect(screen.getByText(t.stepUp.draftKept)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('the sentences for the results of a step-up', () => {
  it('has one for each result the console server sends, no other, each non-empty and each different', () => {
    expect(Object.keys(t.stepUp.results).sort()).toEqual([...STEP_UP_RESULTS].sort());
    const sentences = Object.values(t.stepUp.results);
    expect(sentences.every((sentence) => sentence.trim() !== '')).toBe(true);
    expect(new Set(sentences).size).toBe(STEP_UP_RESULTS.length);
  });
});

describe('StepUpNotice', () => {
  function Where() {
    const { search } = useLocation();
    return <output aria-label="search">{search}</output>;
  }

  it('shows the fixed sentence for the result in the address and removes the result from the address', async () => {
    render(
      <MemoryRouter initialEntries={['/sets/prod/configuration/policy?stepup=step_up_failed&a=1']}>
        <StepUpNotice />
        <Where />
      </MemoryRouter>,
    );
    expect(await screen.findByText(t.stepUp.results.step_up_failed)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText('search')).toHaveTextContent('?a=1'));
    expect(screen.getByLabelText('search')).not.toHaveTextContent('stepup');
  });

  it('keeps the sentence after the address is cleaned, until it is dismissed', async () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=ok']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(await screen.findByText(t.stepUp.results.ok)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.dismiss }));
    expect(screen.queryByText(t.stepUp.results.ok)).toBeNull();
  });

  it('moves focus to the page when it is dismissed, because the button goes away with the notice', async () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=ok']}>
        <StepUpNotice />
        <main id="main" tabIndex={-1} />
      </MemoryRouter>,
    );
    await userEvent.click(await screen.findByRole('button', { name: t.stepUp.dismiss }));
    expect(document.getElementById('main')).toHaveFocus();
  });

  it('announces a result that failed at once and the one that worked politely', async () => {
    const { unmount } = render(
      <MemoryRouter initialEntries={['/p?stepup=idp_unavailable']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(await screen.findByRole('alert')).toHaveTextContent(t.stepUp.results.idp_unavailable);
    unmount();
    render(
      <MemoryRouter initialEntries={['/p?stepup=ok']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(await screen.findByRole('status')).toHaveTextContent(t.stepUp.results.ok);
  });

  it('shows nothing for a value it does not know', () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=%3Cb%3E']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(screen.queryByRole('status')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('TypedConfirm', () => {
  function Harness({ name }: { name: string }) {
    const [value, setValue] = useState('');
    return (
      <>
        <TypedConfirm name={name} value={value} onChange={setValue} />
        <button type="button" aria-disabled={!typedMatches(name, value)} aria-describedby="typed-reason">
          Go
        </button>
      </>
    );
  }

  it('has a visible label that names the set, and the reason sentence', () => {
    render(<Harness name="payments" />);
    expect(screen.getByLabelText(t.typed.label('payments'))).toBeVisible();
    expect(screen.getByText(t.typed.reason)).toBeVisible();
  });

  it('is described by the reason the confirm button points at', () => {
    render(<Harness name="payments" />);
    expect(screen.getByLabelText(t.typed.label('payments'))).toHaveAccessibleDescription(t.typed.reason);
    expect(screen.getByRole('button', { name: 'Go' })).toHaveAccessibleDescription(t.typed.reason);
  });

  it.each([
    ['payments', true],
    ['payment', false],
    ['Payments', false],
    [' payments', false],
    ['payments ', false],
    ['', false],
  ])('matches %j exactly: %s', (typed, ok) => {
    expect(typedMatches('payments', typed)).toBe(ok);
  });

  it('never matches an empty set name', () => {
    expect(typedMatches('', '')).toBe(false);
  });
});
