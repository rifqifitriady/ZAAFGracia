import { managedStrings } from '../../i18n/managed';
import { isRecord, numberText } from '../../managed/shape';
import type { RolloutDetail } from '../../managed/types';
import { UntrustedText } from '../../managed/untrusted';

const t = managedStrings.rollout;

export const COUNT_KEYS = ['on_target', 'on_baseline', 'other', 'none'] as const;

export type Counts = RolloutDetail['counts'];

/** The four counts when each is a number a count can be; null when any is missing or odd (nothing is inferred from it). */
export function readCounts(rollout: RolloutDetail): Counts | null {
  const counts = rollout.counts as Partial<Record<(typeof COUNT_KEYS)[number], unknown>> | null | undefined;
  if (!counts) return null;
  for (const key of COUNT_KEYS) {
    const value = counts[key];
    if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null;
  }
  return counts as Counts;
}

/**
 * No longer worth polling every 5 s: replaced, or promoted with every node on the target. A held (halted) rollout
 * is not settled: an admin can still promote it, and a view that stopped reading would go on saying "Held".
 */
export function isSettled(rollout: RolloutDetail): boolean {
  if (rollout.state === 'superseded') return true;
  if (rollout.state !== 'promoted') return false;
  const counts = readCounts(rollout);
  // Counts that cannot be read never end the polling: there is nothing to say that the nodes arrived.
  return counts !== null && counts.on_baseline + counts.other + counts.none === 0;
}

/** The generation a rollout targets, as text; "unknown" when the target is not an object or has no generation. */
export function targetText(rollout: RolloutDetail): string {
  const target: unknown = rollout.target;
  const generation = isRecord(target) ? target.generation : undefined;
  return typeof generation === 'number' || (typeof generation === 'string' && generation !== '') ? numberText(generation) : t.unknownGeneration;
}

export function explanation(rollout: RolloutDetail): string {
  const target = targetText(rollout);
  const baseline: unknown = rollout.baseline;
  switch (rollout.state) {
    case 'canary':
      return t.explain.canary(target, isRecord(baseline) ? numberText(baseline.generation) : null);
    case 'blocked':
      return t.explain.blocked;
    case 'halted':
      return t.explain.halted;
    case 'promoted':
      return t.explain.promoted(target);
    case 'superseded':
      return t.explain.superseded;
    default:
      return t.explain.unknown;
  }
}

export type StepId = 'published' | 'soak' | 'promoted' | 'active';

export type StepState = 'done' | 'current' | 'skipped' | 'pending' | 'held';

/**
 * Published → Canary soak → Promoted → All nodes active. The last step is done only for a promoted rollout
 * whose fleet is in the state Active (`fleetActive`, decided by the caller), never from the rollout alone.
 * While the rollout is open the first step that is not done is the current one. A replaced rollout has none, and a
 * held (halted) one has none either: the first step it did not finish is "held", not something that is going on.
 */
export function progressSteps(rollout: RolloutDetail, fleetActive: boolean): { id: StepId; state: StepState }[] {
  const superseded = rollout.state === 'superseded';
  // A replaced rollout reached Promoted only if it was promoted before it was replaced.
  const promoted = rollout.state === 'promoted' || (superseded && rollout.promoted_at !== null);
  // Only an immediate rollout has no soak; for a mode this console does not know nothing is claimed to be skipped.
  const immediate = rollout.mode === 'immediate';
  const steps: { id: StepId; state: StepState }[] = [
    { id: 'published', state: 'done' },
    { id: 'soak', state: immediate ? 'skipped' : promoted ? 'done' : 'pending' },
    { id: 'promoted', state: promoted ? 'done' : 'pending' },
    { id: 'active', state: fleetActive && rollout.state === 'promoted' ? 'done' : 'pending' },
  ];
  if (superseded) return steps;
  let seen = false;
  return steps.map((step) => {
    if (step.state === 'done' || step.state === 'skipped' || seen) return step;
    seen = true;
    return { ...step, state: rollout.state === 'halted' ? 'held' : 'current' };
  });
}

/** A step that is not done: "not yet" while the rollout is open, "not reached" once it was held or replaced. */
export const stepWord = (state: StepState, rolloutState: RolloutDetail['state']) =>
  state === 'done'
    ? t.stepDone
    : state === 'current'
      ? t.stepCurrent
      : state === 'skipped'
        ? t.stepSkipped
        : state === 'held'
          ? t.stepHeld
          : rolloutState === 'halted' || rolloutState === 'superseded'
            ? t.stepNotReached
            : t.stepPending;

export function ResultCell({ entry }: { entry: Record<string, unknown> }) {
  const result = entry.last_result;
  if (result === null) return <>{t.noResult}</>;
  if (!isRecord(result) || (result.status !== 'ack' && result.status !== 'nack')) return <>{t.resultUnreadable}</>;
  const errors = Array.isArray(result.errors) ? result.errors.filter(isRecord) : [];
  return (
    <>
      {t.resultLine(result.status === 'ack' ? t.ack : t.nack, result.generation === null || result.generation === undefined ? null : numberText(result.generation))}
      {errors.length > 0 && (
        <ul>
          {errors.map((error, i) => (
            <li key={i}>
              <UntrustedText value={error.code} code />
              {error.pointer ? (
                <>
                  {' '}
                  <UntrustedText value={error.pointer} code />
                </>
              ) : null}
              {error.message ? (
                <>
                  {' '}
                  <UntrustedText value={error.message} />
                </>
              ) : null}
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

/** Keys that stay one per row even when a node id is missing or repeated. */
export function rowKeys(entries: Record<string, unknown>[]): string[] {
  const seen = new Map<string, number>();
  return entries.map((entry, i) => {
    const id = typeof entry.node_id === 'string' ? entry.node_id : `#${i}`;
    const times = seen.get(id) ?? 0;
    seen.set(id, times + 1);
    return times === 0 ? id : `${id}#${i}`;
  });
}
