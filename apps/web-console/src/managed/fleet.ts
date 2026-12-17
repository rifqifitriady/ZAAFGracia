import { managedStrings } from '../i18n/managed';
import type { BadgeTone } from '../ui/Badge';
import type { ActiveRevision, FleetNode, NodesResponse, RolloutMode, RolloutState } from './types';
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
  /** The newest rollout, or null when the set has none (published before rollouts existed). */
  rollout: { state: RolloutState; mode: RolloutMode; target_generation: number } | null;
  /** `gate_since` from the rollout detail when it is known. Undefined: derived from the nodes. */
  gateSince?: string | null;
  promoteAfter?: string | null;
  nodes: NodesResponse | null;
  /** The last fetch failed (with `nodes` null this is row 1, Unknown). */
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
export const TEMPORARY_CODES: readonly string[] = ['RELOAD_BUSY', 'PREPARE_TIMEOUT', 'NOT_READY'];

const isoTime = (iso: string) => iso;

/**
 * The derived fleet state of a deployment set (spec section 10; the first matching row wins). A pure
 * function of what the control plane said. "Active" needs a promoted rollout, every registered node
 * connected, every node's `active` equal to the target `(epoch, generation, content_sha256)` and no
 * refusal, and it says the nodes reported it.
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
  const { nodes, rollout } = input;
  if (!nodes) return make('unknown', 'neutral', f.unknown.detail());
  if (input.generation === 0) return make('unpublished', 'neutral', f.unpublished.detail());

  const state = rollout?.state ?? 'promoted';
  const target = rollout?.target_generation ?? nodes.desired.generation;
  if (state === 'halted') return make('halted', 'danger', f.halted.detail());
  if (state === 'blocked') return make('blocked', 'warning', f.blocked.detail());

  const registered = nodes.summary.registered;
  const complete = nodes.items.length >= registered;

  // The set's desired revision is the newest rollout's target, so its epoch and content are known
  // whenever the target is that generation; a node must match all three, not the generation alone.
  const desired = nodes.desired;
  const isTarget = (active: ActiveRevision | null): boolean => {
    if (!active || active.generation !== target) return false;
    if (target !== desired.generation) return true;
    return active.epoch === desired.epoch && (desired.content_sha256 === null || active.content_sha256 === desired.content_sha256);
  };

  const desiredGeneration = (node: FleetNode) => node.desired?.generation ?? desired.generation;
  const refusals = nodes.items.filter((node) => node.last_result?.status === 'nack' && node.last_result.generation === desiredGeneration(node));
  const codes = [...new Set(refusals.flatMap((node) => node.last_result?.errors.map((e) => cleanText(e.code)) ?? []))];
  const permanent = refusals.filter((node) => (node.last_result?.errors ?? []).some((e) => !TEMPORARY_CODES.includes(e.code)));
  // A NACK the page of nodes does not show: the summary counts the whole set, so when the page is partial
  // the NACKs beyond the ones on the page are counted as refusals (never shown as success).
  const nackedOnPage = nodes.items.filter((node) => node.last_result?.status === 'nack').length;
  const unseen = complete ? 0 : Math.max(0, nodes.summary.nacked - nackedOnPage);
  const refusedCount = permanent.length + unseen;
  if (refusedCount > 0) {
    return make('refused', 'danger', f.refused.detail(refusedCount, codes.join(', ')));
  }
  const onlyTemporary = refusals.length > 0;

  const incompatible = nodes.items.filter((node) => node.compatibility === 'incompatible');
  if (incompatible.length > 0) {
    const missing = [...new Set(incompatible.flatMap((node) => node.missing_capabilities.map(cleanText)))].join(', ');
    return make('incompatible', 'warning', f.incompatible.detail(incompatible.length, missing));
  }
  if (registered === 0) return make('noNodes', 'warning', f.noNodes.detail());

  // A complete page is counted node by node (it carries the content hash); a partial page falls back to the
  // histogram over the whole set, which has the epoch and generation only.
  const onTargetCount = complete
    ? nodes.items.filter((node) => isTarget(node.active)).length
    : nodes.summary.generations
        .filter((entry) => entry.generation === target && (target !== desired.generation || entry.epoch === desired.epoch))
        .reduce((sum, entry) => sum + entry.nodes, 0);

  if (state === 'canary') {
    const cohort = nodes.items.filter((node) => node.cohort);
    const derivedOpen = cohort.length > 0 && cohort.every((node) => node.connected && isTarget(node.active));
    const open = input.gateSince !== undefined ? input.gateSince !== null : derivedOpen;
    if (open) {
      return make('canarySoak', 'primary', f.canarySoak.detail(input.gateSince ? time(input.gateSince) : null, input.promoteAfter ? time(input.promoteAfter) : null));
    }
    return make('canaryGateClosed', 'warning', f.canaryGateClosed.detail(nodes.summary.cohort, target));
  }

  if (onTargetCount === 0) return onlyTemporary ? make('pending', 'primary', f.pending.retrying, true) : make('pending', 'primary', f.pending.detail());
  if (onTargetCount < registered) return make('partial', 'warning', f.partial.detail(onTargetCount, registered, target));

  const notConnected = registered - nodes.summary.connected;
  const lapsed = nodes.items.filter((node) => node.stale_after !== null && Date.parse(node.stale_after) <= input.now).length;
  if (notConnected > 0 || lapsed > 0) {
    const since = nodes.items
      .filter((node) => !node.connected)
      .map((node) => node.last_seen_at)
      .filter((value): value is string => value !== null)
      .sort()[0];
    return make('stale', 'warning', f.stale.detail(Math.max(notConnected, lapsed), since ? time(since) : null));
  }
  return make('active', 'success', f.active.detail(registered));
}
