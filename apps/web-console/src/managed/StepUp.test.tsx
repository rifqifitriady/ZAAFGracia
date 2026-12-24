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
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.start }));
    expect(startStepUp).toHaveBeenCalledTimes(1);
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
    expect(await screen.findByText(t.stepUp.results.step_up_failed!)).toBeInTheDocument();
    await waitFor(() => expect(screen.getByLabelText('search')).toHaveTextContent('?a=1'));
    expect(screen.getByLabelText('search')).not.toHaveTextContent('stepup');
  });

  it('keeps the sentence after the address is cleaned, until it is dismissed', async () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=ok']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(await screen.findByText(t.stepUp.results.ok!)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: t.stepUp.dismiss }));
    expect(screen.queryByText(t.stepUp.results.ok!)).toBeNull();
  });

  it('shows nothing for a value it does not know', () => {
    render(
      <MemoryRouter initialEntries={['/p?stepup=%3Cb%3E']}>
        <StepUpNotice />
      </MemoryRouter>,
    );
    expect(screen.queryByRole('status')).toBeNull();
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
