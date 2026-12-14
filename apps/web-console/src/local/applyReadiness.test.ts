import { describe, expect, it } from 'vitest';
import { applyBlockedReason } from './applyReadiness';

const ready = {
  saveStatus: 'saved' as const,
  validation: { state: 'done' as const, result: { version: 3, valid: true, errors: [] } },
  validationIsCurrent: true,
};

describe('applyBlockedReason', () => {
  it('passes server reasons through first', () => {
    expect(applyBlockedReason(null, ready, true)).toBe('not_configured');
    expect(applyBlockedReason({ enabled: false, reason: 'gateway_unreachable' }, ready, true)).toBe('gateway_unreachable');
  });

  it('then needs a saved, changed and freshly validated draft', () => {
    const on = { enabled: true, reason: null };
    expect(applyBlockedReason(on, { ...ready, saveStatus: 'pending' }, true)).toBe('unsaved');
    expect(applyBlockedReason(on, ready, false)).toBe('no_changes');
    expect(applyBlockedReason(on, { ...ready, validationIsCurrent: false }, true)).toBe('not_validated');
    expect(applyBlockedReason(on, { ...ready, validation: { state: 'idle' } }, true)).toBe('not_validated');
    expect(
      applyBlockedReason(on, { ...ready, validation: { state: 'done', result: { version: 3, valid: false, errors: [] } } }, true),
    ).toBe('draft_invalid');
    expect(applyBlockedReason(on, ready, true)).toBeNull();
  });
});
