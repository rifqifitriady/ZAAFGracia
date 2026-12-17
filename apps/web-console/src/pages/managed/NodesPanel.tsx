import { useEffect, useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import styles from '../../managed/Managed.module.css';
import type { ManagedApi } from '../../managed/ManagedApi';
import { countText, isCount, isRecord, numberText } from '../../managed/shape';
import { ProblemCard, Skeleton, StatusBadge, UpdatedAgo } from '../../managed/ui';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { useNow } from '../../managed/useNow';
import { usePolled } from '../../managed/usePolled';
import { FLEET_POLL_MS, NODES_PAGE } from '../../managed/useSetFleet';
import { Button } from '../../ui/Button';
import buttons from '../../ui/Button.module.css';
import { BarList } from '../gateways/charts/Charts';
import type { Datum } from '../gateways/fixtures/aiGateway';
import { localTime } from './format';
import { Time } from './Time';

const t = managedStrings.nodes;

interface Entry {
  generation: number | null;
  epoch: number | null;
  nodes: number;
}

const finite = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);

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

interface Revision {
  epoch: unknown;
  generation: unknown;
  sha: unknown;
}

/** A revision a node reports or should run; null when it is none or not an object. */
const revisionOf = (value: unknown): Revision | null => (isRecord(value) ? { epoch: value.epoch, generation: value.generation, sha: value.content_sha256 } : null);

/** Both revisions are known and are the same epoch, generation and content: the only thing "converged" can mean. */
const sameRevision = (a: Revision | null, b: Revision | null): boolean =>
  a !== null && b !== null && finite(a.epoch) && finite(a.generation) && typeof a.sha === 'string' && a.sha !== '' && a.epoch === b.epoch && a.generation === b.generation && a.sha === b.sha;

type Result = { kind: 'none' } | { kind: 'unreadable' } | { kind: 'result'; status: unknown; generation: unknown; at: string | null; errors: Record<string, unknown>[] };

interface NodeView {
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

const text = (value: unknown): string | null => (typeof value === 'string' ? value : null);

/** One node as the panel shows it. A value of the wrong kind becomes "none" or "no", never a claim of health. */
function readNode(raw: unknown): NodeView | null {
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

interface Listing {
  registered: number;
  connected: string;
  converged: string;
  refused: string;
  cohort: string;
  rollout: { id: string; state: string } | null;
  items: NodeView[];
  next: string | null;
}

const asNext = (value: unknown): string | null => (typeof value === 'string' && value !== '' ? value : null);

/** The nodes of an answer, or null when the answer is not shaped like one. */
function readListing(answer: unknown): Listing | null {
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

function Connection({ node }: { node: NodeView }) {
  if (node.connected) return <StatusBadge tone="success">{t.connected}</StatusBadge>;
  if (!node.connectedAt && !node.lastSeenAt) return <StatusBadge tone="neutral">{t.neverConnected}</StatusBadge>;
  return <StatusBadge tone="warning">{t.disconnectedSince(localTime(node.lastSeenAt ?? node.connectedAt))}</StatusBadge>;
}

function LastResult({ result }: { result: Result }) {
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

const revisionText = (revision: Revision | null) => (revision ? t.generationEpoch(numberText(revision.generation), numberText(revision.epoch)) : t.none);

interface More {
  id: string;
  items: unknown[];
  next: string | null | undefined;
  at: number | null;
}

const noMore = (id: string): More => ({ id, items: [], next: undefined, at: null });

/**
 * The nodes of a set, read-only (spec section 12). The first page of `NODES_PAGE` nodes is polled with the
 * set's own cadence; further pages are the user's own reads (`after`), kept until the set or its generation
 * changes or the panel is refreshed. The panel says how many nodes it shows of how many are registered.
 * The state badge of the page does not come from here: it reads every page.
 */
export function NodesPanel({ api, setId, generation }: { api: ManagedApi; setId: string; generation: number }) {
  const key = `nodes:${setId}:${generation}`;
  // The key changes when someone else publishes: that restart is a background read of the same panel.
  const read = usePolled((options) => api.listNodes(setId, { limit: NODES_PAGE }, options), key, { intervalMs: FLEET_POLL_MS, subject: `nodes:${setId}` });
  // The list the rows and the cursor belong to: the panel's key and the number of Refresh presses. A page that
  // arrives for a list that was replaced (another generation, Refresh) is dropped, and so is what it left.
  const [epoch, setEpoch] = useState(0);
  const listId = `${key}#${epoch}`;
  const latest = useRef(listId);
  useEffect(() => {
    latest.current = listId;
  }, [listId]);
  const [more, setMore] = useState<More>(() => noMore(listId));
  const [outcome, setOutcome] = useState<{ id: string; busy: boolean; error: unknown; added: string }>({ id: listId, busy: false, error: null, added: '' });
  const now = useNow();

  const listing = readListing(read.data);
  const extra = more.id === listId ? more : noMore(listId);
  const { busy, error: moreError, added } = outcome.id === listId ? outcome : { busy: false, error: null, added: '' };
  const seen = new Set((listing?.items ?? []).map((n) => n.id));
  const rows: NodeView[] = [...(listing?.items ?? [])];
  for (const raw of extra.items) {
    const node = readNode(raw);
    if (node && !seen.has(node.id)) {
      seen.add(node.id);
      rows.push(node);
    }
  }
  const next = extra.next === undefined ? (listing?.next ?? null) : extra.next;

  const loadMore = async () => {
    if (next === null || busy) return;
    const mine = listId;
    setOutcome({ id: mine, busy: true, error: null, added: '' });
    try {
      // The user's own read: no poll mark.
      const page: unknown = await api.listNodes(setId, { after: next, limit: NODES_PAGE });
      if (latest.current !== mine) return;
      const got = readListing(page);
      if (!got) throw new Error('unreadable nodes page');
      setMore((m) => {
        const base = m.id === mine ? m : noMore(mine);
        // A cursor that does not move on ends the list: a server that repeats itself cannot keep Load more alive.
        return { id: mine, items: [...base.items, ...(page as { items: unknown[] }).items], next: got.next === next ? null : got.next, at: base.at ?? Date.now() };
      });
      setOutcome({ id: mine, busy: false, error: null, added: managedStrings.common.moreLoaded(got.items.length) });
    } catch (failure) {
      if (latest.current === mine) setOutcome({ id: mine, busy: false, error: failure, added: '' });
    }
  };

  const refresh = () => {
    setEpoch((n) => n + 1);
    void read.refresh();
  };

  // An answer that is not an object (null included) is an answer: the nodes could not be read.
  const unreadable = listing === null && (read.data !== null || (!read.loading && read.error === null));
  return (
    <div className={styles.stack}>
      <div className={styles.row}>
        <Button variant="secondary" onPress={refresh}>
          {managedStrings.common.refresh}
        </Button>
      </div>
      {read.loading && read.error === null && <Skeleton label={t.loading} />}
      {read.error !== null && read.data === null && <ProblemCard error={read.error} onRetry={refresh} />}
      {read.stale && read.updatedAt !== null && (
        <p className={styles.muted}>
          {managedStrings.common.asOf} <Time value={new Date(read.updatedAt).toISOString()} />
        </p>
      )}
      {unreadable && <p role="status">{t.unreadable}</p>}
      {listing !== null && listing.registered === 0 && rows.length === 0 && (
        <div>
          <p role="status">{t.empty}</p>
          <p className={styles.muted}>{t.emptyHelp}</p>
        </div>
      )}
      {listing !== null && !(listing.registered === 0 && rows.length === 0) && (
        <>
          <p>{t.summary(String(listing.registered), listing.connected, listing.converged, listing.refused)}</p>
          {listing.rollout && <p className={styles.muted}>{t.openRollout(listing.rollout.id, listing.rollout.state, listing.cohort)}</p>}
          {histogram(read.data).length > 0 && <BarList label={t.histogramLabel} data={histogram(read.data)} />}
          <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableLabel}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.columns.node}</th>
                  <th scope="col">{t.columns.connection}</th>
                  <th scope="col">{t.columns.tags}</th>
                  <th scope="col">{t.columns.active}</th>
                  <th scope="col">{t.columns.desired}</th>
                  <th scope="col">{t.columns.converged}</th>
                  <th scope="col">{t.columns.last}</th>
                  <th scope="col">{t.columns.compat}</th>
                  <th scope="col">{t.columns.version}</th>
                  <th scope="col">{t.columns.seen}</th>
                  <th scope="col">{t.columns.cert}</th>
                  <th scope="col">{t.columns.staleAfter}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((node) => {
                  const expired = node.certNotAfter !== null && Date.parse(node.certNotAfter) <= now;
                  return (
                    <tr key={node.id}>
                      <th scope="row">
                        <UntrustedText value={node.id} code />
                        {node.description && (
                          <span className={styles.disabledReason}>
                            <UntrustedText value={node.description} />
                          </span>
                        )}
                      </th>
                      <td>
                        <Connection node={node} />
                      </td>
                      <td>
                        {node.canary && <StatusBadge tone="primary">{t.canary}</StatusBadge>} {node.cohort && <span>{t.cohort}</span>}
                      </td>
                      <td>{revisionText(node.active)}</td>
                      <td>{revisionText(node.desired)}</td>
                      <td>{node.converged ? <StatusBadge tone="success">{t.converged}</StatusBadge> : <StatusBadge tone="neutral">{t.notConverged}</StatusBadge>}</td>
                      <td>
                        <LastResult result={node.result} />
                      </td>
                      <td>
                        {node.compatibility === 'incompatible' ? (
                          <>
                            <StatusBadge tone="warning">{t.incompatible}</StatusBadge> {node.missing.length > 0 && <UntrustedText value={t.missing(node.missing.join(', '))} />}
                          </>
                        ) : node.compatibility === 'compatible' ? (
                          t.compatible
                        ) : (
                          t.unknownCompat
                        )}
                      </td>
                      <td>{node.runtimeVersion ? <UntrustedText value={node.runtimeVersion} code /> : t.none}</td>
                      <td>
                        <Time value={node.lastSeenAt} />
                      </td>
                      <td>
                        {node.certNotAfter ? (
                          <>
                            <Time value={node.certNotAfter} />
                            {expired && <StatusBadge tone="danger">{t.expired}</StatusBadge>}
                          </>
                        ) : (
                          t.none
                        )}
                      </td>
                      <td>
                        {node.staleAfter ? (
                          <>
                            <Time value={node.staleAfter} />
                            <span className={styles.disabledReason}>{t.staleEstimate}</span>
                          </>
                        ) : (
                          t.none
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {listing.registered > rows.length && <p className={styles.muted}>{t.showing(rows.length, listing.registered)}</p>}
          {extra.at !== null && (
            <p className={styles.muted}>
              {t.laterPages(localTime(new Date(extra.at).toISOString()))}
            </p>
          )}
          <div role="status" className="visually-hidden">
            {added}
          </div>
          {moreError !== null && <ProblemCard error={moreError} />}
          {next !== null && (
            <div>
              <button
                type="button"
                className={`${buttons.button} ${buttons.secondary}`}
                aria-disabled={busy ? 'true' : undefined}
                onClick={() => {
                  if (!busy) void loadMore();
                }}
              >
                {busy ? managedStrings.common.loadingMore : managedStrings.common.loadMore}
              </button>
            </div>
          )}
        </>
      )}
      <UpdatedAgo at={read.updatedAt} />
    </div>
  );
}
