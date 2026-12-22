import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';
import { HeldDraftPrompt } from './HeldDraftPrompt';

const held = (draft: unknown) => ({ setId: 'S1', subject: 'u', baseVersion: 4, savedAt: Date.parse('2026-12-21T10:00:00Z'), draft });

describe('HeldDraftPrompt', () => {
  it('names the number of changes against the draft the control plane holds, and offers both choices', async () => {
    const onRestore = vi.fn();
    const onDiscard = vi.fn();
    render(<HeldDraftPrompt held={held({ a: 1, b: 2, c: 3 })} serverDocument={{ a: 1 }} onRestore={onRestore} onDiscard={onDiscard} />);
    expect(screen.getByRole('heading', { name: /unsaved edits/i })).toBeInTheDocument();
    expect(screen.getByText(/2 changes/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Restore my edits' }));
    expect(onRestore).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: 'Discard them' }));
    expect(onDiscard).toHaveBeenCalledTimes(1);
  });

  it('says one change in the singular and names the draft that is not saved yet when the set has none', () => {
    render(<HeldDraftPrompt held={held({ a: 2 })} serverDocument={{ a: 1 }} onRestore={() => undefined} onDiscard={() => undefined} />);
    expect(screen.getByText(/1 change\b/)).toBeInTheDocument();
    render(<HeldDraftPrompt held={held({ a: 2 })} serverDocument={null} onRestore={() => undefined} onDiscard={() => undefined} />);
    expect(screen.getAllByText(/no saved draft/i).length).toBeGreaterThan(0);
  });

  it('puts focus on the heading so a screen reader starts there', () => {
    render(<HeldDraftPrompt held={held({})} serverDocument={{}} onRestore={() => undefined} onDiscard={() => undefined} />);
    expect(screen.getByRole('heading', { name: /unsaved edits/i })).toHaveFocus();
  });
});
