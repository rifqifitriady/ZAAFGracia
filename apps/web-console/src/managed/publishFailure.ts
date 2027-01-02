import { ApiError } from '../api/client';
import { publishStrings } from '../i18n/managedPublish';
import { describeProblem, itemsOf, type ProblemItem, type ProblemView } from './managedErrors';

/**
 * What a failed publish tells us about the control plane's database (spec §9, plan decision 8).
 *
 * - `refused`: a 4xx. The console server or the control plane answered before it wrote anything (a conflict, a
 *   missing precondition, a role, a rule). Nothing was published.
 * - `not_published`: 503 `set_busy`, `validator_busy`, `secret_busy` or `idp_unavailable`. All four are raised before anything is written.
 * - `unknown`: no answer, a timeout, an answer that is not JSON, or a 5xx that does not say it came before the
 *   write. The revision may or may not exist. The page reads the revisions to find out; it never retries.
 */
export type PublishFailureKind = 'refused' | 'not_published' | 'unknown';

// `idp_unavailable` is raised by the console server before it forwards a write (it never retries one).
const BEFORE_THE_WRITE = ['set_busy', 'validator_busy', 'secret_busy', 'idp_unavailable'];

/** `errors` is the list a 422 names (which policy or reference is wrong), cleaned and cut; empty for every other answer. */
export function classifyPublishFailure(error: unknown): { kind: PublishFailureKind; problem: ProblemView; errors: ProblemItem[] } {
  const problem = describeProblem(error);
  if (error instanceof ApiError) {
    if (error.status === 503 && BEFORE_THE_WRITE.includes(error.code)) return { kind: 'not_published', problem, errors: [] };
    // On a publish the 412 is about the draft the user reviewed, not about a save.
    if (error.status === 412 && error.code === 'version_conflict') return { kind: 'refused', problem: { ...problem, text: publishStrings.draftChangedAfterReview }, errors: [] };
    if (error.status >= 400 && error.status < 500) return { kind: 'refused', problem, errors: itemsOf(error.body.errors) };
  }
  // The outcome is not known: never say "failed" or "try again" (and never carry a wait-and-retry hint), because the
  // revision may exist and the control plane has no idempotency key. The page reads the revisions instead.
  return { kind: 'unknown', problem: { ...problem, text: publishStrings.outcomeUnknown, retryAfter: null }, errors: [] };
}
