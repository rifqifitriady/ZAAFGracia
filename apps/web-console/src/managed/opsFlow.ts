import { ApiError } from '../api/client';
import { opsStrings } from '../i18n/managedOps';
import type { ManagedApi } from './ManagedApi';
import { describeProblem, type ProblemView } from './managedErrors';
import { RECHECK_DELAY_MS } from './publishFlow';
import { isRecord } from './shape';
import { cleanShort } from './untrusted';
import type { RolloutDetail, RolloutPolicy, RollbackResult, RevisionSummary } from './types';

/**
 * What the page does with a write whose answer may be lost (spec §9, last row). The control plane has no idempotency key,
 * so nothing in this file ever sends a write a second time: when no answer came, it reads the state twice, 3 s apart, and
 * says only what the reads prove. A person decides about the next attempt.
 */

/** `state` is the state a 409 `rollout_not_open` names (a short, cleaned value), else null. */
export type Refused = { kind: 'refused'; problem: ProblemView; next: 'read_again' | 'step_up' | 'none'; state: string | null; errors: ProblemItem[] };

/** One entry of a 422's `errors` list, cleaned and cut. */
export interface ProblemItem {
  code: string;
  pointer: string;
  message: string;
}
export type NotDone = { kind: 'not_done'; problem: ProblemView };

export type Outcome<T> =
  | { kind: 'done'; value: T; recovered: boolean }
  | Refused
  | NotDone
  /** No answer, and two reads agree that nothing happened. */
  | { kind: 'not_applied'; problem: ProblemView }
  /** The state is one this person did not cause (someone else halted, promoted or saved). */
  | { kind: 'changed_by_other'; problem: ProblemView; state: string }
  /** No answer, and the reads could not settle it. */
  | { kind: 'cannot_tell'; problem: ProblemView };

export interface Ctx {
  api: ManagedApi;
  csrfToken: string;
  wait?: (ms: number) => Promise<void>;
}

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

/**
 * Raised before anything is forwarded to the control plane or written by it: a busy lock, a busy validator or a referenced secret that is being changed, or the identity provider being
 * down when the console server renews the access token (mutations are never retried there).
 */
const BEFORE_THE_WRITE = ['set_busy', 'validator_busy', 'secret_busy', 'idp_unavailable'];
const READ_AGAIN = ['version_conflict', 'generation_conflict', 'rollout_not_open', 'precondition_required', 'if_match_invalid'];

/**
 * `refused`: a 4xx, so nothing was written. `not_done`: 503 `set_busy`, `validator_busy`, `secret_busy` or `idp_unavailable`. `unknown`: no answer, a timeout,
 * an answer that is not JSON, or a 5xx that does not say it came before the write. An unknown outcome carries no retry hint.
 * The text of an unknown outcome is for the log only: it names the code and can read as a failure, so the flows replace it
 * with a sentence that is true once the reads have finished.
 */
export function classifyWriteFailure(error: unknown): { kind: 'refused' | 'not_done' | 'unknown'; problem: ProblemView; next: 'read_again' | 'step_up' | 'none'; state: string | null; errors: ProblemItem[] } {
  const problem = describeProblem(error);
  if (error instanceof ApiError) {
    if (error.status === 503 && BEFORE_THE_WRITE.includes(error.code)) return { kind: 'not_done', problem, next: 'none', state: null, errors: [] };
    if (error.status >= 400 && error.status < 500) {
      const next = error.code === 'step_up_required' ? 'step_up' : READ_AGAIN.includes(error.code) ? 'read_again' : 'none';
      const state = error.code === 'rollout_not_open' && typeof error.body.state === 'string' ? cleanShort(error.body.state) : null;
      return { kind: 'refused', problem, next, state, errors: itemsOf(error.body.errors) };
    }
  }
  return { kind: 'unknown', problem: { ...problem, retryAfter: null }, next: 'none', state: null, errors: [] };
}

/** At most 50 entries of a server's `errors` list; anything that is not an object is skipped. */
const itemsOf = (value: unknown): ProblemItem[] =>
  Array.isArray(value)
    ? value
        .filter(isRecord)
        .slice(0, 50)
        .map((entry) => ({ code: cleanShort(entry.code, 64), pointer: cleanShort(entry.pointer, 200), message: cleanShort(entry.message, 300) }))
    : [];

const unknownText = (problem: ProblemView, text: string): ProblemView => ({ ...problem, text });

/** Two reads of the same thing, `RECHECK_DELAY_MS` apart. The first answer that proves something ends it. */
async function twice<T>(
  read: () => Promise<T>,
  judge: (value: T) => 'ours' | 'other' | 'unchanged' | 'unclear',
  wait: (ms: number) => Promise<void>,
): Promise<{ result: 'ours' | 'other' | 'not_applied' | 'cannot_tell'; value: T | null }> {
  try {
    const first = await read();
    const a = judge(first);
    if (a === 'ours' || a === 'other') return { result: a, value: first };
    await wait(RECHECK_DELAY_MS);
    const second = await read();
    const b = judge(second);
    if (b === 'ours' || b === 'other') return { result: b, value: second };
    return a === 'unchanged' && b === 'unchanged' ? { result: 'not_applied', value: second } : { result: 'cannot_tell', value: second };
  } catch {
    return { result: 'cannot_tell', value: null };
  }
}

// --- rollout actions ----------------------------------------------------------------------------------

export interface RolloutTarget {
  setId: string;
  rolloutId: string;
  /** The rollout version the person saw (`If-Match`). */
  version: number;
  subject: string;
}

export type RolloutDone = { rollout: RolloutDetail; etag: string | null; serverNow: number | null };

type RolloutAction = {
  call: (api: ManagedApi, csrf: string, target: RolloutTarget) => Promise<RolloutDone>;
  /** Did this person's action produce this state? */
  ours: (rollout: RolloutDetail, subject: string) => boolean;
  /** The states in which the rollout is still as it was before the action. */
  unchanged: (rollout: RolloutDetail, target: RolloutTarget) => boolean;
};

async function rolloutFlow({ api, csrfToken, wait = sleep }: Ctx, target: RolloutTarget, action: RolloutAction, text: { cannotTell: string; notDone: string; changed: (state: string) => string }): Promise<Outcome<RolloutDone>> {
  try {
    return { kind: 'done', value: await action.call(api, csrfToken, target), recovered: false };
  } catch (error) {
    const failure = classifyWriteFailure(error);
    if (failure.kind === 'not_done') return { kind: 'not_done', problem: failure.problem };
    if (failure.kind === 'refused') return { kind: 'refused', problem: failure.problem, next: failure.next, state: failure.state, errors: failure.errors };
    const judged = await twice(
      () => api.getRollout(target.setId, target.rolloutId),
      (read) => (action.ours(read.rollout, target.subject) ? 'ours' : action.unchanged(read.rollout, target) ? 'unchanged' : read.rollout.state === 'canary' || read.rollout.state === 'blocked' ? 'unclear' : 'other'),
      wait,
    );
    if (judged.result === 'ours' && judged.value) return { kind: 'done', value: judged.value, recovered: true };
    if (judged.result === 'other' && judged.value) return { kind: 'changed_by_other', problem: unknownText(failure.problem, text.changed(judged.value.rollout.state)), state: judged.value.rollout.state };
    if (judged.result === 'not_applied') return { kind: 'not_applied', problem: unknownText(failure.problem, text.notDone) };
    return { kind: 'cannot_tell', problem: unknownText(failure.problem, text.cannotTell) };
  }
}

export const haltRollout = (ctx: Ctx, target: RolloutTarget) =>
  rolloutFlow(
    ctx,
    target,
    {
      call: (api, csrf, t) => api.haltRollout(csrf, t.setId, t.rolloutId, t.version),
      // `halted_by` is written once, by the halt, and the control plane never clears it: a halted rollout that a publish
      // supersedes or an administrator promotes keeps it. So it proves the halt was this person's in every state.
      ours: (rollout, subject) => rollout.halted_by === subject,
      unchanged: (rollout, t) => (rollout.state === 'canary' || rollout.state === 'blocked') && rollout.version === t.version,
    },
    opsStrings.halt,
  );

export const promoteRollout = (ctx: Ctx, target: RolloutTarget) =>
  rolloutFlow(
    ctx,
    target,
    {
      call: (api, csrf, t) => api.promoteRollout(csrf, t.setId, t.rolloutId, t.version),
      // The distributor promotes by itself as `system:distributor`: that is not this person's action.
      ours: (rollout, subject) => rollout.state === 'promoted' && rollout.promoted_by === subject,
      unchanged: (rollout, t) => (rollout.state === 'canary' || rollout.state === 'blocked' || rollout.state === 'halted') && rollout.version === t.version,
    },
    opsStrings.promote,
  );

// --- rollback -----------------------------------------------------------------------------------------

export interface RollbackTarget {
  setId: string;
  /** The revision the content comes from. */
  targetGeneration: number;
  /** The generation the person saw: the new one is this plus one. */
  currentGeneration: number;
  /** The content hash of the revision the person chose. */
  contentSha256: string;
  /** The draft version to send when the draft is to be replaced; null leaves the draft alone. */
  draftVersion: number | null;
  subject: string;
}

const isOurRollback = (revision: RevisionSummary, t: RollbackTarget) =>
  revision.generation === t.currentGeneration + 1 &&
  revision.kind === 'rollback' &&
  revision.rollback_of === t.targetGeneration &&
  revision.published_by === t.subject &&
  revision.content_sha256 === t.contentSha256;

export async function rollBack({ api, csrfToken, wait = sleep }: Ctx, target: RollbackTarget): Promise<Outcome<RollbackResult | (RevisionSummary & { rollout: null; draft_differs: null })>> {
  try {
    const value = await api.rollback(csrfToken, target.setId, { generation: target.targetGeneration, currentGeneration: target.currentGeneration, draftVersion: target.draftVersion });
    return { kind: 'done', value, recovered: false };
  } catch (error) {
    const failure = classifyWriteFailure(error);
    if (failure.kind === 'not_done') return { kind: 'not_done', problem: failure.problem };
    if (failure.kind === 'refused') return { kind: 'refused', problem: failure.problem, next: failure.next, state: failure.state, errors: failure.errors };
    // The newest three, not only the newest: somebody may have published after our rollback landed.
    const judged = await twice(
      async () => (await api.listRevisions(target.setId, { limit: 3 })).items,
      (newest) => (newest.some((revision) => isOurRollback(revision, target)) ? 'ours' : (newest[0]?.generation ?? 0) === target.currentGeneration ? 'unchanged' : 'unclear'),
      wait,
    );
    const mine = judged.value?.find((revision) => isOurRollback(revision, target));
    if (judged.result === 'ours' && mine) return { kind: 'done', value: { ...mine, rollout: null, draft_differs: null }, recovered: true };
    if (judged.result === 'not_applied') return { kind: 'not_applied', problem: unknownText(failure.problem, opsStrings.rollback.notCreated) };
    return { kind: 'cannot_tell', problem: unknownText(failure.problem, opsStrings.rollback.cannotTell) };
  }
}

// --- policy -------------------------------------------------------------------------------------------

export interface PolicyTarget {
  setId: string;
  /** The policy version the person saw (`If-Match`). */
  version: number;
  canarySoakSeconds: number;
  maxStaleSeconds: number | null;
  subject: string;
}

export async function savePolicy({ api, csrfToken, wait = sleep }: Ctx, target: PolicyTarget): Promise<Outcome<RolloutPolicy>> {
  try {
    const value = await api.putPolicy(csrfToken, target.setId, { canarySoakSeconds: target.canarySoakSeconds, maxStaleSeconds: target.maxStaleSeconds, version: target.version });
    return { kind: 'done', value, recovered: false };
  } catch (error) {
    const failure = classifyWriteFailure(error);
    if (failure.kind === 'not_done') return { kind: 'not_done', problem: failure.problem };
    if (failure.kind === 'refused') return { kind: 'refused', problem: failure.problem, next: failure.next, state: failure.state, errors: failure.errors };
    const judged = await twice(
      () => api.getPolicy(target.setId),
      (read) =>
        read.version === target.version + 1 && read.updated_by === target.subject && read.canary_soak_seconds === target.canarySoakSeconds && read.max_stale_seconds === target.maxStaleSeconds
          ? 'ours'
          : read.version === target.version
            ? 'unchanged'
            : // Exactly one save by someone else proves ours did not land; further away, ours may have landed and been overwritten.
              read.version === target.version + 1
              ? 'other'
              : 'unclear',
      wait,
    );
    if (judged.result === 'ours' && judged.value) return { kind: 'done', value: judged.value, recovered: true };
    // A policy has no states; `state` carries the word "changed" only to satisfy the shape.
    if (judged.result === 'other') return { kind: 'changed_by_other', problem: unknownText(failure.problem, opsStrings.policy.changedElsewhere), state: 'changed' };
    if (judged.result === 'not_applied') return { kind: 'not_applied', problem: unknownText(failure.problem, opsStrings.policy.notSaved) };
    return { kind: 'cannot_tell', problem: unknownText(failure.problem, opsStrings.policy.cannotTell) };
  }
}
