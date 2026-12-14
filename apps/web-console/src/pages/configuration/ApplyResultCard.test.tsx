import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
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

  it('names an unknown code without inventing a meaning or blaming the gateway (Task 5 A5)', () => {
    show(applyResult({ state: 'unknown', code: 'brand_new' }));
    expect(screen.getByText(/Result code: brand_new\./)).toBeInTheDocument();
    expect(screen.queryByText(/gateway reported brand_new/)).not.toBeInTheDocument();
  });

  it('says an interrupted operation was settled by the console, not the gateway (Task 5 A5)', () => {
    show(applyResult({ state: 'active', code: 'interrupted' }));
    expect(screen.getByText(/The console stopped during this operation/)).toBeInTheDocument();
  });

  it('shows warnings as text, with copy for the console codes, never as JSON (Task 5 A1, A3)', () => {
    const card = show(
      applyResult({
        audit_id: null,
        warnings: [
          { code: 'audit_write_failed', pointer: '', message: 'server text' },
          { code: 'DEPRECATED_FIELD', pointer: '/spec/x', message: 'x is deprecated' },
        ],
      }),
    );
    expect(card).toHaveTextContent('The outcome could not be written to the audit log.');
    expect(card).toHaveTextContent('/spec/x x is deprecated');
    expect(card).not.toHaveTextContent('{');
    expect(card).not.toHaveTextContent('server text');
  });

  it('names the revision to restore on inconsistent, from the result or from applied.json (Task 5 A2)', () => {
    show(applyResult({ state: 'inconsistent', code: 'revert_failed', restore_history_id: '1700000000001-aaaaaaaaaaaa' }));
    expect(screen.getByText('Restore revision 1700000000001-aaaaaaaaaaaa to the live file, then adopt it.')).toBeInTheDocument();
    cleanup();
    render(
      <ApplyResultCard
        result={applyResult({ state: 'inconsistent', restore_history_id: null })}
        restoreFallback="1700000000002-bbbbbbbbbbbb"
        onCheckStatus={vi.fn()}
      />,
    );
    expect(screen.getByText('Restore revision 1700000000002-bbbbbbbbbbbb to the live file, then adopt it.')).toBeInTheDocument();
    cleanup();
    show(applyResult({ state: 'inconsistent', restore_history_id: null }));
    expect(screen.getByText('Restore the last applied revision to the live file, then adopt it.')).toBeInTheDocument();
  });

  it('a result rebuilt from the audit log shows code copy where the message is empty (Task 5 A6)', () => {
    const card = show(
      applyResult({
        state: 'rejected',
        changed: null,
        problems: [
          { code: 'CONFIG_INVALID', pointer: '/spec/routes/0', message: '' },
          { code: 'TLS_UNAVAILABLE', pointer: '/spec/listeners/0/tls', message: '' },
        ],
      }),
    );
    expect(card).toHaveTextContent('/spec/routes/0 The gateway refused the configuration as invalid. (CONFIG_INVALID)');
    expect(card).toHaveTextContent('/spec/listeners/0/tls (TLS_UNAVAILABLE)');
  });

  it('does not break on another kind of outcome replayed for a reused id (Task 5 A4)', () => {
    const adopt = { operation_id: 'x', kind: 'adopt', sha256: 'c'.repeat(64), audit_id: 1, warnings: [] } as unknown as ApplyResult;
    render(<ApplyResultCard result={adopt} onCheckStatus={vi.fn()} />);
    const card = screen.getByRole('region', { name: 'Apply result' });
    expect(card).toHaveTextContent('Outcome unknown');
    expect(card).toHaveTextContent('— → —');
    expect(card).not.toHaveTextContent(SUCCESS);
  });

  it('titles a rollback as one', () => {
    expect(show(applyResult({ kind: 'rollback' }))).toBeInTheDocument();
  });
});

describe('ApplyUnresolvedCard', () => {
  it('says the outcome is unknown, points at Activity and offers one more look-up', () => {
    const onCheckAgain = vi.fn();
    const router = createMemoryRouter(
      [{ path: '/', element: <ApplyUnresolvedCard
            kind="apply"
            operationId="00000000-0000-4000-8000-00000000000b"
            note={null}
            checking={false}
            onCheckAgain={onCheckAgain}
          /> }],
      { initialEntries: ['/'] },
    );
    render(<RouterProvider router={router} />);
    const card = screen.getByRole('region', { name: 'Apply result' });
    expect(card).toHaveTextContent('Outcome unknown — check Activity');
    // The id to find the operation in Activity (Task 9 I1).
    expect(card).toHaveTextContent('Operation id: 00000000-0000-4000-8000-00000000000b');
    expect(card).not.toHaveTextContent(/failed/i);
    expect(screen.getByRole('link', { name: 'Open Activity' })).toHaveAttribute('href', '/activity');
    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));
    expect(onCheckAgain).toHaveBeenCalledTimes(1);
  });
});
