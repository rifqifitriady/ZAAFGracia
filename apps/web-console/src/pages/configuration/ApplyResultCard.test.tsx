import { fireEvent, render, screen, within } from '@testing-library/react';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { describe, expect, it, vi } from 'vitest';
import type { ApplyResult } from '../../api/types';
import { applyResult } from '../../test/fakeApi';
import { ApplyResultCard, ApplyUnresolvedCard } from './ApplyResultCard';

function show(result: ApplyResult, onCheckStatus = vi.fn()) {
  render(<ApplyResultCard result={result} onCheckStatus={onCheckStatus} />);
  return screen.getByRole('region', { name: result.kind === 'rollback' ? 'Rollback result' : 'Apply result' });
}

const SUCCESS = /confirmed the new configuration/;

describe('ApplyResultCard', () => {
  it('active is the only success', () => {
    const card = show(applyResult());
    expect(card).toHaveTextContent('Active');
    expect(card).toHaveTextContent('The gateway confirmed the new configuration (generation 5).');
    expect(card).toHaveTextContent('4 → 5');
    expect(screen.queryByRole('button', { name: 'Check status' })).not.toBeInTheDocument();
  });

  it.each([
    ['rejected', 'Rejected', 'The gateway kept the previous configuration.', false],
    ['restart_pending', 'Restart pending', 'Restart gatewayd to load it', false],
    ['unverified', 'Not verified', 'its status shows a different configuration', true],
    ['unknown', 'Outcome unknown', 'Check its status before doing anything else.', true],
    ['inconsistent', 'Inconsistent', 'The previous file could not be restored.', true],
  ] as const)('%s says what is true and never reads as a success', (state, badge, copy, check) => {
    const card = show(applyResult({ state, generation: { before: 4, after: null } }));
    expect(card).toHaveTextContent(badge);
    expect(card).toHaveTextContent(copy);
    expect(card).not.toHaveTextContent(SUCCESS);
    expect(within(card).queryByText('Active')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Check status' }) !== null).toBe(check);
  });

  it('explains the result code (§5) and falls back for an unknown one', () => {
    show(applyResult({ state: 'rejected', code: 'busy', file_reverted: true }));
    expect(screen.getByText(/busy with other reloads/)).toBeInTheDocument();
    expect(screen.getByText('The previous file was restored.')).toBeInTheDocument();
  });

  it('names an unknown code without inventing a meaning', () => {
    show(applyResult({ state: 'unknown', code: 'brand_new' }));
    expect(screen.getByText(/The gateway reported brand_new\./)).toBeInTheDocument();
  });

  it('titles a rollback as one', () => {
    expect(show(applyResult({ kind: 'rollback' }))).toBeInTheDocument();
  });
});

describe('ApplyUnresolvedCard', () => {
  it('says the outcome is unknown, points at Activity and offers one more look-up', () => {
    const onCheckAgain = vi.fn();
    const router = createMemoryRouter(
      [{ path: '/', element: <ApplyUnresolvedCard kind="apply" note={null} checking={false} onCheckAgain={onCheckAgain} /> }],
      { initialEntries: ['/'] },
    );
    render(<RouterProvider router={router} />);
    const card = screen.getByRole('region', { name: 'Apply result' });
    expect(card).toHaveTextContent('Outcome unknown — check Activity');
    expect(card).not.toHaveTextContent(/failed/i);
    expect(screen.getByRole('link', { name: 'Open Activity' })).toHaveAttribute('href', '/activity');
    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
    expect(onCheckAgain).toHaveBeenCalledTimes(1);
  });
});
