import { ApiError } from '../api/client';
import { describeProblem, type ProblemView } from './managedErrors';

/**
 * What a failed publish tells us about the control plane's database (spec §9, plan decision 8).
 *
 * - `refused`: a 4xx. The console server or the control plane answered before it wrote anything (a conflict, a
 *   missing precondition, a role, a rule). Nothing was published.
 * - `not_published`: 503 `set_busy` or `validator_busy`. The control plane raises both before it writes.
 * - `unknown`: no answer, a timeout, an answer that is not JSON, or a 5xx that does not say it came before the
 *   write. The revision may or may not exist. The page reads the revisions to find out; it never retries.
 */
export type PublishFailureKind = 'refused' | 'not_published' | 'unknown';

const BEFORE_THE_WRITE = ['set_busy', 'validator_busy'];

export function classifyPublishFailure(error: unknown): { kind: PublishFailureKind; problem: ProblemView } {
  const problem = describeProblem(error);
  if (error instanceof ApiError) {
    if (error.status === 503 && BEFORE_THE_WRITE.includes(error.code)) return { kind: 'not_published', problem };
    if (error.status >= 400 && error.status < 500) return { kind: 'refused', problem };
  }
  return { kind: 'unknown', problem };
}
