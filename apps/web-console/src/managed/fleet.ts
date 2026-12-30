import { managedStrings } from '../i18n/managed';
import type { BadgeTone } from '../ui/Badge';
import type { ActiveRevision, FleetNode, NodesResponse, RolloutMode, RolloutState } from './types';
import { isCount, isRecord } from './shape';
import { cleanText } from './untrusted';

const f = managedStrings.fleet;

export type FleetStateKey =
  | 'unknown'
  | 'unpublished'
  | 'halted'
  | 'blocked'
  | 'refused'
  | 'incompatible'
  | 'noNodes'
  | 'canarySoak'
  | 'canaryGateClosed'
  | 'partial'
  | 'pending'
  | 'stale'
  | 'active';

export interface FleetInput {
  /** The set's newest generation (from the set summary); 0 means nothing is published. */
  generation: number;
  /**
   * The newest rollout, or null when it is not loaded. Every published set has one, so null is not "promoted":
   * the nodes response's own `rollout` is used instead, and with neither the state is Unknown.
   */
  rollout: { state: RolloutState; mode: RolloutMode; target_generation: number } | null;
  /** `gate_since` from the rollout detail when it is known. Undefined: derived from the nodes. */
  gateSince?: string | null;
  promoteAfter?: string | null;
  nodes: NodesResponse | null;
  /** The last fetch failed. Informational: row 1 (Unknown) is chosen whenever `nodes` is null. */
  failed?: boolean;
  /** Epoch ms of the time of the last successful fetch; used for `stale_after`. */
  now: number;
  /** Formats an ISO time for display (local time in the app, UTC in tests). */
  formatTime?: (iso: string) => string;
}

export interface FleetState {
  key: FleetStateKey;
  tone: BadgeTone;
  label: string;
  detail: string;
  /** Row 5 downgraded to Pending because every refusal was temporary. */
  retrying: boolean;
  /** Only Active is a success state. */
  success: boolean;
}

/** Codes the control plane retries by itself (C3 section 3): never a refusal. */
export const TEMPORARY_CODES: readonly string[] = ['RELOAD_BUSY', 'PREPARE_TIMEOUT', 'NOT_READY', 'CREDENTIALS_PENDING'];

const isoTime = (iso: string) => iso;

/** An estimate that cannot be read counts as passed: a doubt about a node is never shown as health. */
const lapsedAt = (staleAfter: string, now: number) => {
  const at = Date.parse(staleAfter);
  return Number.isNaN(at) || at <= now;
};

/** Node-supplied text is cleaned and cut: one node must not be able to make the badge detail huge. */
const MAX_PART = 64;
const MAX_LISTED = 5;
const part = (value: unknown) => {
  const chars = [...cleanText(value)];
  return chars.length > MAX_PART ? `${chars.slice(0, MAX_PART).join('')}…` : chars.join('');
};
const listOf = (values: string[]) => {
  const distinct = [...new Set(values)];
  const shown = distinct.slice(0, MAX_LISTED).join(', ');
  return distinct.length > MAX_LISTED ? `${shown} ${f.andMore(distinct.length - MAX_LISTED)}` : shown;
};

/** Rollout states from the least to the most reassuring; two reads that disagree show the least. */
const STATE_ORDER: RolloutState[] = ['halted', 'blocked', 'canary', 'superseded', 'promoted'];

/**
 * The derived fleet state of a deployment set (spec section 10; the first matching row wins). A pure
 * function of what the control plane said. "Active" needs a promoted rollout, every registered node
 * connected, every node's `active` equal to the target `(epoch, generation, content_sha256)` and no
 * NACK, and it says the nodes reported it. Every input that is missing, partial or at odds with another
 * ends in Unknown, Pending or Refused, never in Active.
 */
export function deriveFleetState(input: FleetInput): FleetState {
  const time = input.formatTime ?? isoTime;
  const make = (key: FleetStateKey, tone: BadgeTone, detail: string, retrying = false): FleetState => ({
    key,
    tone,
    label: f[key].label,
    detail,
    retrying,
    success: key === 'active',
  });
  const { nodes } = input;
  if (!nodes) return make('unknown', 'neutral', f.unknown.detail());
  if (input.generation === 0) return make('unpublished', 'neutral', f.unpublished.detail());
  // The counts of the summary decide Partial, Stale and Refused: a count that is missing or is not a count
  // (so that a sum with it is NaN) is a doubt, and a doubt is never Active.
  const summary: unknown = nodes.summary;
  if (!isRecord(summary) || !isCount(summary.registered) || !isCount(summary.connected) || !isCount(summary.nacked)) return make('unknown', 'neutral', f.unknown.unreadable);

  // The newest rollout comes from the caller and from the nodes' own snapshot. Neither may be missing, and
  // the two reads (and the set's generation) must name the same target: they come from separate requests.
  const known = [input.rollout, nodes.rollout].filter((r): r is NonNullable<typeof r> => r !== null);
  const first = known[0];
  if (!first) return make('unknown', 'neutral', f.unknown.noRollout);
  const target = first.target_generation;
  if (
    known.some((r) => r.target_generation !== target) ||
    input.generation !== target ||
    nodes.desired.generation !== target
  ) {
    return make('unknown', 'neutral', f.unknown.inconsistent);
  }
  const state = known.map((r) => r.state).sort((a, b) => STATE_ORDER.indexOf(a) - STATE_ORDER.indexOf(b))[0] ?? first.state;
  // A superseded newest rollout means a newer one exists that this read has not seen.
  if (state === 'superseded') return make('unknown', 'neutral', f.unknown.inconsistent);
  if (state === 'halted') return make('halted', 'danger', f.halted.detail());
  if (state === 'blocked') return make('blocked', 'warning', f.blocked.detail());

  const registered = nodes.summary.registered;
  // Only a page that is the whole list lets the items speak for every node.
  const complete = nodes.next_after === null && nodes.items.length >= registered;
  // The summary and the items can be read a moment apart: never count fewer nodes than were seen.
  const total = Math.max(registered, nodes.items.length);

  // A node is on the target only when its epoch, generation and content all equal the set's desired revision.
  const desired = nodes.desired;
  const isTarget = (active: ActiveRevision | null): boolean =>
    active !== null &&
    desired.content_sha256 !== null &&
    active.generation === target &&
    active.epoch === desired.epoch &&
    active.content_sha256 === desired.content_sha256;

  // A NACK counts for the node's desired revision; one that does not say which revision it answers counts too.
  const desiredGeneration = (node: FleetNode) => node.desired?.generation ?? desired.generation;
  const refusals = nodes.items.filter(
    (node) => node.last_result?.status === 'nack' && (node.last_result.generation === null || node.last_result.generation === desiredGeneration(node)),
  );
  const errorsOf = (node: FleetNode) => node.last_result?.errors ?? [];
  // A refusal with no error at all has an unknown cause: it is permanent, not one the control plane retries.
  const permanent = refusals.filter((node) => errorsOf(node).length === 0 || errorsOf(node).some((e) => !TEMPORARY_CODES.includes(e.code)));
  // A NACK the page of nodes does not show: the summary counts the whole set, so the NACKs beyond the ones on
  // the page are counted as refusals (never shown as success).
  const nackedOnPage = nodes.items.filter((node) => node.last_result?.status === 'nack').length;
  const unseen = complete ? 0 : Math.max(0, nodes.summary.nacked - nackedOnPage);
  const refusedCount = permanent.length + unseen;
  if (refusedCount > 0) {
    const codes = listOf(refusals.flatMap((node) => errorsOf(node).map((e) => part(e.code))));
    return make('refused', 'danger', f.refused.detail(refusedCount, codes));
  }
  // Row 5: a NACK whose codes are all temporary is Pending, retrying, wherever the node runs.
  if (refusals.length > 0) return make('pending', 'primary', f.pending.retrying, true);

  const incompatible = nodes.items.filter((node) => node.compatibility === 'incompatible');
  if (incompatible.length > 0) {
    const missing = listOf(incompatible.flatMap((node) => node.missing_capabilities.map(part)));
    return make('incompatible', 'warning', f.incompatible.detail(incompatible.length, missing));
  }
  if (registered === 0) return make('noNodes', 'warning', f.noNodes.detail());

  // A complete page is counted node by node (it carries the content hash); a partial page falls back to the
  // histogram over the whole set, which has the epoch and generation only.
  const onTargetCount = complete
    ? nodes.items.filter((node) => isTarget(node.active)).length
    : desired.content_sha256 === null
      ? 0
      : nodes.summary.generations
          .filter((entry) => entry.generation === target && entry.epoch === desired.epoch)
          .reduce((sum, entry) => sum + entry.nodes, 0);

  if (state === 'canary') {
    const cohort = nodes.items.filter((node) => node.cohort);
    const derivedOpen = cohort.length > 0 && cohort.every((node) => node.connected && isTarget(node.active));
    const open = input.gateSince !== undefined ? input.gateSince !== null : derivedOpen;
    if (open) {
      return make('canarySoak', 'primary', f.canarySoak.detail(input.gateSince ? time(input.gateSince) : null, input.promoteAfter ? time(input.promoteAfter) : null));
    }
    // The count of canary nodes is worded into the text: a value that is not a count is a doubt, not "[object Object]".
    if (!isCount(nodes.summary.cohort)) return make('unknown', 'neutral', f.unknown.unreadable);
    return make('canaryGateClosed', 'warning', f.canaryGateClosed.detail(nodes.summary.cohort, target));
  }

  if (onTargetCount === 0) return make('pending', 'primary', f.pending.detail());
  if (onTargetCount < total) return make('partial', 'warning', f.partial.detail(onTargetCount, total, target));

  const disconnected = nodes.items.filter((node) => !node.connected);
  const notConnected = Math.max(total - nodes.summary.connected, disconnected.length);
  const lapsed = nodes.items.filter((node) => node.stale_after !== null && lapsedAt(node.stale_after, input.now)).length;
  if (notConnected > 0 || lapsed > 0) {
    const since = disconnected
      .map((node) => node.last_seen_at)
      .filter((value): value is string => value !== null)
      .sort()[0];
    return make('stale', 'warning', f.stale.detail(Math.max(notConnected, lapsed), since ? time(since) : null));
  }
  // Every node is on the target and connected, but a partial page cannot show the stale_after of the nodes it hides.
  if (!complete) return make('unknown', 'neutral', f.unknown.partialPage);
  return make('active', 'success', f.active.detail(total));
}
