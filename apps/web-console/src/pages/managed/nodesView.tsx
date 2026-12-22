import { managedStrings } from '../../i18n/managed';
import { countText, isCount, isRecord, numberText } from '../../managed/shape';
import { StatusBadge } from '../../managed/ui';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import type { Datum } from '../gateways/fixtures/aiGateway';
import { localTime } from './format';
import { Time } from './Time';

const t = managedStrings.nodes;

export interface Entry {
  generation: number | null;
  epoch: number | null;
  nodes: number;
}

export const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

/**
 * The generations of the summary as a list of labelled counts, newest generation first and the nodes that run
 * no revision last. An entry that is not a count of nodes is left out; the answer of a server that sent
 * something else gives an empty list. A generation that two epochs share names its epoch.
 */
export function histogram(nodes: unknown): Datum[] {
  const summary = isRecord(nodes) && isRecord(nodes.summary) ? nodes.summary : null;
  const raw = summary && Array.isArray(summary.generations) ? summary.generations : [];
  const merged = new Map<string, Entry>();
  for (const item of raw) {
    if (!isRecord(item) || !isCount(item.nodes)) continue;
    const generation = item.generation === null ? null : finite(item.generation) ? item.generation : undefined;
    if (generation === undefined) continue;
    const epoch = generation === null ? null : finite(item.epoch) ? item.epoch : null;
    const key = `${generation}:${epoch}`;
    const known = merged.get(key);
    if (known) known.nodes += item.nodes;
    else merged.set(key, { generation, epoch, nodes: item.nodes });
  }
  const entries = [...merged.values()].sort((a, b) => {
    if (a.generation === null || b.generation === null) return a.generation === null ? (b.generation === null ? 0 : 1) : -1;
    return b.generation - a.generation || (b.epoch ?? -1) - (a.epoch ?? -1);
  });
  const shared = (generation: number) => entries.filter((e) => e.generation === generation).length > 1;
  return entries.map((entry) => ({
    label:
      entry.generation === null
        ? t.noGeneration
        : shared(entry.generation)
          ? t.generationEpochLabel(String(entry.generation), entry.epoch === null ? '?' : String(entry.epoch))
          : t.generationLabel(String(entry.generation)),
    value: entry.nodes,
  }));
}

export interface Revision {
  epoch: unknown;
  generation: unknown;
  sha: unknown;
}

/** A revision a node reports or should run; null when it is none or not an object. */
export const revisionOf = (value: unknown): Revision | null => (isRecord(value) ? { epoch: value.epoch, generation: value.generation, sha: value.content_sha256 } : null);

/** Both revisions are known and are the same epoch, generation and content: the only thing "converged" can mean. */
export const sameRevision = (a: Revision | null, b: Revision | null): boolean =>
  a !== null && b !== null && finite(a.epoch) && finite(a.generation) && typeof a.sha === 'string' && a.sha !== '' && a.epoch === b.epoch && a.generation === b.generation && a.sha === b.sha;

export type Result = { kind: 'none' } | { kind: 'unreadable' } | { kind: 'result'; status: unknown; generation: unknown; at: string | null; errors: Record<string, unknown>[] };

export interface NodeView {
  id: string;
  description: string | null;
  canary: boolean;
  cohort: boolean;
  connected: boolean;
  connectedAt: string | null;
  lastSeenAt: string | null;
  runtimeVersion: string | null;
  compatibility: string;
  missing: string[];
  certNotAfter: string | null;
  active: Revision | null;
  desired: Revision | null;
  converged: boolean;
  staleAfter: string | null;
  result: Result;
}

export const text = (value: unknown): string | null => (typeof value === 'string' ? value : null);

/** One node as the panel shows it. A value of the wrong kind becomes "none" or "no", never a claim of health. */
export function readNode(raw: unknown): NodeView | null {
  if (!isRecord(raw) || typeof raw.node_id !== 'string') return null;
  const active = revisionOf(raw.active);
  const desired = revisionOf(raw.desired);
  const connected = raw.connected === true;
  const result = raw.last_result;
  return {
    id: raw.node_id,
    description: text(raw.description),
    canary: raw.canary === true,
    cohort: raw.cohort === true,
    connected,
    connectedAt: text(raw.connected_at),
    lastSeenAt: text(raw.last_seen_at),
    runtimeVersion: text(raw.runtime_version),
    compatibility: text(raw.compatibility) ?? 'unknown',
    missing: Array.isArray(raw.missing_capabilities) ? raw.missing_capabilities.filter((x): x is string => typeof x === 'string') : [],
    certNotAfter: isRecord(raw.certificate) ? text(raw.certificate.not_after) : null,
    active,
    desired,
    // The server's own mark, and the node's active revision really equal to the one it should run, and connected.
    converged: connected && raw.converged === true && sameRevision(active, desired),
    staleAfter: text(raw.stale_after),
    result:
      result === null
        ? { kind: 'none' }
        : isRecord(result)
          ? { kind: 'result', status: result.status, generation: result.generation, at: text(result.at), errors: Array.isArray(result.errors) ? result.errors.filter(isRecord) : [] }
          : { kind: 'unreadable' },
  };
}

export interface Listing {
  registered: number;
  connected: string;
  converged: string;
  refused: string;
  cohort: string;
  rollout: { id: string; state: string } | null;
  items: NodeView[];
  next: string | null;
}

export const asNext = (value: unknown): string | null => (typeof value === 'string' && value !== '' ? value : null);

/** The nodes of an answer, or null when the answer is not shaped like one. */
export function readListing(answer: unknown): Listing | null {
  if (!isRecord(answer) || !isRecord(answer.summary) || !Array.isArray(answer.items)) return null;
  const { summary } = answer;
  const registered = summary.registered;
  if (!isCount(registered)) return null;
  const rollout = answer.rollout;
  return {
    registered,
    connected: countText(summary.connected),
    converged: countText(summary.converged),
    refused: countText(summary.nacked),
    cohort: countText(summary.cohort),
    rollout: isRecord(rollout) ? { id: cleanShort(rollout.id, 40), state: cleanShort(rollout.state) } : null,
    items: answer.items.map(readNode).filter((n): n is NodeView => n !== null),
    next: asNext(answer.next_after),
  };
}

export function Connection({ node }: { node: NodeView }) {
  if (node.connected) return <StatusBadge tone="success">{t.connected}</StatusBadge>;
  if (!node.connectedAt && !node.lastSeenAt) return <StatusBadge tone="neutral">{t.neverConnected}</StatusBadge>;
  return <StatusBadge tone="warning">{t.disconnectedSince(localTime(node.lastSeenAt ?? node.connectedAt))}</StatusBadge>;
}

export function LastResult({ result }: { result: Result }) {
  if (result.kind === 'none') return <>{t.noResult}</>;
  if (result.kind === 'unreadable') return <>{t.resultUnreadable}</>;
  const { status } = result;
  if (status !== 'ack' && status !== 'nack') return <>{t.resultUnreadable}</>;
  return (
    <>
      <StatusBadge tone={status === 'ack' ? 'neutral' : 'danger'}>{status === 'ack' ? t.ack : t.nack}</StatusBadge>
      {result.generation !== null && result.generation !== undefined && <> {numberText(result.generation)}</>} <Time value={result.at} />
      {result.errors.length > 0 && (
        <ul>
          {result.errors.map((error, i) => (
            <li key={i}>
              <UntrustedText value={error.code} code />
              {typeof error.message === 'string' && error.message !== '' ? (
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

export const revisionText = (revision: Revision | null) => (revision ? t.generationEpoch(numberText(revision.generation), numberText(revision.epoch)) : t.none);
