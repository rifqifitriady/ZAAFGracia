import { useEffect, useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import styles from '../../managed/Managed.module.css';
import { Aborted, type ManagedApi } from '../../managed/ManagedApi';
import { ProblemCard, Skeleton, StatusBadge, UpdatedAgo } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import { useNow } from '../../managed/useNow';
import { usePolled } from '../../managed/usePolled';
import { FLEET_POLL_MS, NODES_PAGE } from '../../managed/useSetFleet';
import { Button } from '../../ui/Button';
import buttons from '../../ui/Button.module.css';
import { BarList } from '../gateways/charts/Charts';
import { localTime } from './format';
import { Time } from './Time';
import { Connection, LastResult, type NodeView, histogram, readListing, readNode, revisionText } from './nodesView';

export { histogram } from './nodesView';

const t = managedStrings.nodes;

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
  // The Load more that is out: cancelled when the list it belongs to is replaced and when the panel goes away.
  const moreRead = useRef<AbortController | null>(null);
  useEffect(() => {
    latest.current = listId;
    return () => moreRead.current?.abort();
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
      // The user's own read: no poll mark, but a signal.
      const controller = new AbortController();
      moreRead.current = controller;
      const page: unknown = await api.listNodes(setId, { after: next, limit: NODES_PAGE }, { signal: controller.signal });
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
      if (failure instanceof Aborted) return;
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
