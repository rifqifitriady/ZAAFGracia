import type { ManagedApi } from './ManagedApi';
import type { ProblemItem, ProblemView } from './managedErrors';
import { publishStrings } from '../i18n/managedPublish';
import { classifyPublishFailure } from './publishFailure';
import type { PublishedRevision, RevisionSummary, RolloutMode } from './types';

export const RECHECK_DELAY_MS = 3000;

/** What the person reviewed and what the control plane must still match. */
export interface PublishTarget {
  setId: string;
  draftVersion: number;
  /** The generation read at review: `If-Match`. The new revision is `generation + 1`. */
  generation: number;
  contentSha256: string;
  /** Who is signed in: only a revision by this subject can be ours. */
  subject: string;
  /** "Skip canary": publish to every node at once (administrator, step-up). Left out, the control plane's default (canary) applies. */
  mode?: RolloutMode;
}

export type PublishOutcome =
  | { kind: 'published'; revision: PublishedRevision; recovered: boolean }
  /** A 4xx: nothing was published. `next` is what the page should offer; `errors` is the list a 422 names, else empty. */
  | { kind: 'refused'; problem: ProblemView; next: 'review_again' | 'reload' | 'none'; errors: ProblemItem[] }
  /** 503 `set_busy` or `validator_busy`: raised before any write, so trying again is safe, and only a person does it. */
  | { kind: 'not_published'; problem: ProblemView }
  /** No answer, and two reads of the revisions agree that no new generation exists. */
  | { kind: 'not_created'; problem: ProblemView }
  /** No answer, and the reads could not settle it. The person checks the revisions; the page never retries. */
  | { kind: 'cannot_tell'; problem: ProblemView };

const REVIEW_AGAIN = ['version_conflict', 'generation_conflict', 'not_validated', 'no_changes', 'draft_empty'];
const RELOAD = ['precondition_required', 'if_match_invalid'];

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

async function newest(api: ManagedApi, setId: string): Promise<RevisionSummary | null> {
  return (await api.listRevisions(setId, { limit: 1 })).items[0] ?? null;
}

const isOurs = (revision: RevisionSummary, target: PublishTarget) =>
  revision.generation === target.generation + 1 && revision.published_by === target.subject && revision.kind === 'publish' && revision.content_sha256 === target.contentSha256;

/** The revision list carries no rollout; the result card finds it through the fleet reading. */
const asPublished = (revision: RevisionSummary): PublishedRevision => ({ ...revision, rollout: null });

/**
 * An unknown outcome (spec section 9, last row). The control plane has no idempotency key, so nothing here ever
 * publishes again: it reads the newest revision, waits, reads it again, and only reports what the reads prove. The
 * code and request id of the lost answer go with the outcomes that settle nothing, under a text that is true once the
 * check has finished (the checking-time sentence of `classifyPublishFailure` no longer is), so the page can show the
 * request id to whoever checks the audit log.
 */
async function reconcile(api: ManagedApi, target: PublishTarget, wait: (ms: number) => Promise<void>, problem: ProblemView): Promise<PublishOutcome> {
  try {
    const first = await newest(api, target.setId);
    if (first && isOurs(first, target)) return { kind: 'published', revision: asPublished(first), recovered: true };
    await wait(RECHECK_DELAY_MS);
    const second = await newest(api, target.setId);
    if (second && isOurs(second, target)) return { kind: 'published', revision: asPublished(second), recovered: true };
    const generationOf = (revision: RevisionSummary | null) => revision?.generation ?? 0;
    // Two reads that both show the generation the review started from: nothing was created (in those seconds).
    if (generationOf(first) === target.generation && generationOf(second) === target.generation) return { kind: 'not_created', problem: { ...problem, text: publishStrings.publish.notCreatedProblem } };
    return { kind: 'cannot_tell', problem: { ...problem, text: publishStrings.publish.cannotTellProblem } };
  } catch {
    return { kind: 'cannot_tell', problem: { ...problem, text: publishStrings.publish.cannotTellProblem } };
  }
}

export async function publishDraft(
  { api, csrfToken, wait = sleep }: { api: ManagedApi; csrfToken: string; wait?: (ms: number) => Promise<void> },
  target: PublishTarget,
): Promise<PublishOutcome> {
  try {
    const revision = await api.publish(csrfToken, target.setId, {
      draftVersion: target.draftVersion,
      generation: target.generation,
      ...(target.mode ? { mode: target.mode } : {}),
    });
    return { kind: 'published', revision, recovered: false };
  } catch (error) {
    const { kind, problem, errors } = classifyPublishFailure(error);
    if (kind === 'not_published') return { kind: 'not_published', problem };
    if (kind === 'refused') {
      const next = REVIEW_AGAIN.includes(problem.code) ? 'review_again' : RELOAD.includes(problem.code) ? 'reload' : 'none';
      return { kind: 'refused', problem, next, errors };
    }
    return reconcile(api, target, wait, problem);
  }
}
