import { managedStrings } from '../i18n/managed';
import { publishStrings } from '../i18n/managedPublish';
import type { SaveStatus } from '../local/LocalSync';
import { allowed } from './roles';
import type { ManagedRole } from './types';
import type { ReviewSnapshot } from './useReviewData';

export type GateReason =
  | 'role'
  | 'loading'
  | 'stale'
  | 'moved'
  | 'draft_empty'
  | 'conflict'
  | 'save_failed'
  | 'unsaved'
  | 'no_changes'
  | 'not_validated'
  | 'invalid'
  | 'publishing';

export interface GateInput {
  role: ManagedRole | null;
  review: ReviewSnapshot | null;
  saveStatus: SaveStatus;
  /** The review could not be refreshed (two missed reads, or the control plane said it is unreachable). */
  stale: boolean;
  /** The generation the live set poll reports now; null when it has not answered. */
  liveGeneration: number | null;
  publishing: boolean;
}

export interface PublishGate {
  canPublish: boolean;
  reason: GateReason | null;
  text: string | null;
}

const g = publishStrings.review.gate;

/**
 * Whether Publish may be pressed, and the first reason it may not (spec section 9). The order is the order a person
 * fixes things in: the role, then the data, then the save, then the validation. The server re-checks all of it;
 * this only pre-disables with a reason.
 */
export function publishGate(input: GateInput): PublishGate {
  const { role, review, saveStatus, stale, liveGeneration, publishing } = input;
  const no = (reason: GateReason, text: string): PublishGate => ({ canPublish: false, reason, text });
  if (!allowed(role, 'publish')) return no('role', managedStrings.roles.requires('publisher', role ?? 'none'));
  // A failed first read leaves no review and a stale page: that is "could not refresh", not "still reading".
  if (stale) return no('stale', g.stale);
  if (!review) return no('loading', g.loading);
  if (liveGeneration !== null && liveGeneration > review.set.generation) return no('moved', g.moved(liveGeneration));
  const { draft, revision, policy } = review;
  if (draft.document === null || draft.content_sha256 === null) return no('draft_empty', g.draft_empty);
  if (saveStatus === 'conflict') return no('conflict', g.conflict);
  if (saveStatus === 'error') return no('save_failed', g.save_failed);
  if (saveStatus !== 'saved') return no('unsaved', g.unsaved);
  // The control plane's own `no_changes` rule: the same content and the same staleness limit as the newest revision.
  if (revision && revision.content_sha256 === draft.content_sha256 && revision.max_stale_seconds === policy.max_stale_seconds) {
    return no('no_changes', g.no_changes(revision.generation));
  }
  if (draft.validation === null) return no('not_validated', g.not_validated);
  if (!draft.validation.valid) return no('invalid', g.invalid(draft.validation.errors.length));
  if (publishing) return no('publishing', g.publishing);
  return { canPublish: true, reason: null, text: null };
}
