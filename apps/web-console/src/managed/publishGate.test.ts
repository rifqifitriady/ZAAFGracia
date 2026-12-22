import { describe, expect, it } from 'vitest';
import { draftRead, policy, revision, SHA, setSummary } from '../test/fakeManagedApi';
import { publishGate, type GateInput } from './publishGate';
import type { ReviewSnapshot } from './useReviewData';

const snapshot = (over: Partial<ReviewSnapshot> = {}): ReviewSnapshot => ({
  draft: draftRead({ content_sha256: SHA }),
  set: setSummary({ generation: 5 }),
  revision: { ...revision(5, { content_sha256: 'cd'.repeat(32) }), document: {} },
  policy: policy({ max_stale_seconds: null }),
  canary: { kind: 'known', count: 2 },
  readAt: 0,
  ...over,
});

const input = (over: Partial<GateInput> = {}): GateInput => ({
  role: 'publisher',
  review: snapshot(),
  saveStatus: 'saved',
  stale: false,
  liveGeneration: 5,
  publishing: false,
  ...over,
});

describe('publishGate', () => {
  it('allows a publisher with a saved, validated draft that differs from the current revision', () => {
    expect(publishGate(input())).toEqual({ canPublish: true, reason: null, text: null });
  });

  it.each([
    ['role', input({ role: 'editor' }), /Requires publisher role. Your role on this set: editor/],
    ['loading', input({ review: null }), /Reading the draft/],
    ['stale', input({ stale: true }), /could not refresh/],
    ['moved', input({ liveGeneration: 6 }), /newer revision \(generation 6\)/],
    ['draft_empty', input({ review: snapshot({ draft: draftRead({ version: 0, document: null, content_sha256: null, validation: null }) }) }), /draft is empty/],
    ['conflict', input({ saveStatus: 'conflict' }), /changed elsewhere/],
    ['save_failed', input({ saveStatus: 'error' }), /last save failed/],
    ['unsaved', input({ saveStatus: 'pending' }), /not saved yet/],
    ['unsaved', input({ saveStatus: 'saving' }), /not saved yet/],
    ['no_changes', input({ review: snapshot({ revision: { ...revision(5, { content_sha256: SHA }), document: {} } }) }), /equals generation 5/],
    ['not_validated', input({ review: snapshot({ draft: draftRead({ content_sha256: SHA, validation: null }) }) }), /not been validated/],
    ['invalid', input({ review: snapshot({ draft: draftRead({ validation: { valid: false, validation_scope: 'static', errors: [{ code: 'x', pointer: '', message: 'm' }], checked_at: 't' } }) }) }), /found 1 error/],
    ['publishing', input({ publishing: true }), /in progress/],
  ] as const)('refuses for %s, with a sentence', (reason, given, text) => {
    const gate = publishGate(given);
    expect(gate.canPublish).toBe(false);
    expect(gate.reason).toBe(reason);
    expect(gate.text).toMatch(text);
  });

  it('names the first reason only, in the order of the spec: the role before the data, the data before the save', () => {
    expect(publishGate(input({ role: 'viewer', review: null, saveStatus: 'pending' })).reason).toBe('role');
    expect(publishGate(input({ review: null, saveStatus: 'pending' })).reason).toBe('loading');
    expect(publishGate(input({ saveStatus: 'pending', stale: true })).reason).toBe('stale');
    expect(publishGate(input({ saveStatus: 'conflict', liveGeneration: 9 })).reason).toBe('moved');
  });

  it('lets a policy-only change through: the same content with another staleness limit is not "no changes"', () => {
    const review = snapshot({
      revision: { ...revision(5, { content_sha256: SHA, max_stale_seconds: 3600 }), document: {} },
      policy: policy({ max_stale_seconds: null }),
    });
    expect(publishGate(input({ review })).canPublish).toBe(true);
  });

  it('is not fooled by a live generation that is older or unknown', () => {
    expect(publishGate(input({ liveGeneration: 4 })).canPublish).toBe(true);
    expect(publishGate(input({ liveGeneration: null })).canPublish).toBe(true);
  });

  it('treats a set that was never published as having something to publish', () => {
    const review = snapshot({ set: setSummary({ generation: 0 }), revision: null });
    expect(publishGate(input({ review, liveGeneration: 0 })).canPublish).toBe(true);
  });
});
