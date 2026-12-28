import { useMemo } from 'react';
import { managedStrings } from '../i18n/managed';
import { deriveFleetState } from './fleet';
import type { ManagedApi } from './ManagedApi';
import { isRecord } from './shape';
import { useSetFleet, type FleetSnapshot, type SetFleet } from './useSetFleet';

export interface RolloutProgress extends SetFleet {
  /**
   * True only when the answer in `data` is about the generation the page waits for or a newer one, and its parts agree:
   * the nodes list names it as desired, the newest rollout targets it, and so do the rollout of the nodes answer and the
   * detail of a canary when they are present. Until then `fleet` is null, whatever the data says.
   */
  reported: boolean;
  /** The answer is about a newer generation than `target`: someone published again, and nothing here is good news for `target`. */
  superseded: boolean;
}

const isGeneration = (value: unknown): value is number => typeof value === 'number' && Number.isInteger(value) && value >= 1;

/**
 * The generation every part of a snapshot names, or null when one is missing, unreadable or at odds with another.
 * The parts come from separate requests, so a read taken while a publish happens can name two generations.
 */
function generationOf(data: FleetSnapshot | null): number | null {
  if (!data || !isRecord(data.nodes) || !isRecord(data.nodes.desired) || !isRecord(data.rollout)) return null;
  const generation = data.nodes.desired.generation;
  if (!isGeneration(generation) || data.rollout.target_generation !== generation) return null;
  // The rollout the nodes answer carries is another look at the same newest rollout: it names the same generation. A publish
  // always creates one, so a nodes answer with none for a generation that exists is not one the control plane gives.
  const own = data.nodes.rollout;
  if (!isRecord(own) || own.target_generation !== generation) return null;
  // The detail of a canary is read after the list: it must still be the rollout of that generation.
  const detail = data.detail;
  if (detail !== null && detail !== undefined && (!isRecord(detail) || !isRecord(detail.target) || detail.target.generation !== generation)) return null;
  return generation;
}

/**
 * The fleet of a set for a page that is waiting for generation `target` (the one it just published). The same reading
 * and the same derivation as every other fleet badge, with rules that keep it from answering for the wrong generation:
 *
 * - An answer counts only after the control plane has caught up: the nodes list, the newest rollout (and its detail)
 *   all name one generation, and it is at least `target`. Before that `fleet` is null, so the page cannot show Active
 *   (or any state) for the generation before, or for a mix of two.
 * - The read is keyed by `target`, so a reading of generation 5 never shows under a page waiting for 6.
 * - When a read fails after an answer, the answer stays but a success state does not: Active becomes Unknown until
 *   the next answer, so the last good read is never a green badge about now. A read that was cancelled is neither.
 * - A newer generation than `target` is reported (`superseded`), but its fleet is derived for `target`, so it is never
 *   a success: the nodes running generation 7 do not run generation 6.
 */
export function useRolloutProgress(api: ManagedApi, set: { id: string }, target: number, enabled = true): RolloutProgress {
  const valid = isGeneration(target);
  // Generation 0 is "nothing published" to the fleet state; an invalid target is never read for.
  const polled = useSetFleet(api, { id: set.id, generation: valid ? target : 0 }, { enabled: enabled && valid });
  const { data, error, fleet } = polled;
  const generation = valid ? generationOf(data) : null;
  const reported = generation !== null && generation >= target;
  const failed = error !== null;
  const shown = useMemo(() => {
    if (!reported || fleet === null) return null;
    // After a failed read the state is of an older moment: it may show progress, but never success.
    if (failed && fleet.success) return { ...deriveFleetState({ generation: target, rollout: null, nodes: null, now: 0 }), detail: managedStrings.fleet.unknown.outOfDate };
    return fleet;
  }, [reported, fleet, failed, target]);
  return { ...polled, reported, superseded: reported && generation !== target, fleet: shown };
}
