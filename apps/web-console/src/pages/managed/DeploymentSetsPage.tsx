import { useCallback, useEffect, useId, useMemo, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { createLimiter, type Limiter } from '../../managed/limiter';
import { useRequiredManaged } from '../../managed/ManagedContext';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import styles from '../../managed/Managed.module.css';
import type { ManagedApi } from '../../managed/ManagedApi';
import type { SetSummary } from '../../managed/types';
import { AnnouncementRegion, FleetBadge, ProblemCard, StaleBanner, UpdatedAgo, useAnnounceChange, useAnnouncements } from '../../managed/ui';
import { FLEET_POLL_MS, useSetFleet } from '../../managed/useSetFleet';
import { usePolled } from '../../managed/usePolled';
import card from '../../ui/Card.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { setHref } from '../../managed/safeUrl';
import { cleanText, UntrustedText } from '../../managed/untrusted';
import { localTime } from './format';
import { roleLabel } from './roleLabel';

const t = managedStrings.sets;

/** Two reads at a time for the whole table: the console server allows 6 calls in flight per session. */
export const ROW_READS_AT_ONCE = 2;

/** A name from the server, cleaned and cut, for a spoken message. */
const spoken = (name: string) => [...cleanText(name)].slice(0, 100).join('');

const count = (value: unknown) => cleanText(String(value));

/** Nodes, fleet state and open rollout of one row. Reads are queued, so a long table stays under the console's limit. */
function FleetCells({
  api,
  set,
  limiter,
  onAnnounce,
  onStale,
}: {
  api: ManagedApi;
  set: SetSummary;
  limiter: Limiter;
  onAnnounce: (text: string) => void;
  onStale: (id: string, stale: boolean) => void;
}) {
  const { fleet, data, error, stale, updatedAt } = useSetFleet(api, set, { limiter });
  const open = data?.rollout && ['canary', 'blocked', 'halted'].includes(data.rollout.state) ? data.rollout : null;
  const asOf = stale && updatedAt !== null ? localTime(new Date(updatedAt).toISOString()) : null;
  useAnnounceChange(fleet ? t.announce(spoken(set.name), fleet.label) : '', onAnnounce);
  // The page-level banner says so when any row is out of date; a row that goes away takes its mark with it.
  useEffect(() => {
    onStale(set.id, stale);
    return () => onStale(set.id, false);
  }, [onStale, set.id, stale]);
  return (
    <>
      <td>{data ? t.nodesOf(count(data.nodes.summary.connected), count(data.nodes.summary.registered)) : t.nodesUnknown}</td>
      <td>{fleet ? <FleetBadge fleet={fleet} asOf={asOf} /> : error === null ? t.cellLoading : t.nodesUnknown}</td>
      <td>{open ? `${cleanText(open.state)} (${cleanText(open.mode)})` : data ? t.noRollout : t.nodesUnknown}</td>
    </>
  );
}

/** `/`: one row per deployment set the signed-in user can see. A row opens the set's console. */
export function DeploymentSetsPage() {
  const session = useRequiredManaged();
  const [search, setSearch] = useState('');
  const [limiter] = useState(() => createLimiter(ROW_READS_AT_ONCE));
  const { messages, announce } = useAnnouncements();
  const [staleRows, setStaleRows] = useState<ReadonlySet<string>>(new Set());
  const markStale = useCallback((id: string, stale: boolean) => {
    setStaleRows((previous) => {
      if (previous.has(id) === stale) return previous;
      const next = new Set(previous);
      if (stale) next.add(id);
      else next.delete(id);
      return next;
    });
  }, []);
  const searchId = useId();
  // The list is polled too, so a newer generation reaches the rows (which restart their reading) without a reload.
  const list = usePolled((read) => session.api.listSets(read), 'sets', { intervalMs: FLEET_POLL_MS });
  const sets = list.data?.items ?? session.sets;
  const rows = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return sets.filter((s) => !needle || s.name.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle));
  }, [sets, search]);

  const newButton = (
    <DisabledWithReason variant="primary" reason={session.isGlobalAdmin ? t.newNotYet : managedStrings.roles.requiresGlobalAdmin}>
      {t.new}
    </DisabledWithReason>
  );

  return (
    <>
      <PageHeader title={t.title} actions={newButton} />
      <StaleBanner stale={list.stale || staleRows.size > 0} />
      <AnnouncementRegion messages={messages} />
      {sets.length === 0 && list.error !== null && !list.data ? (
        <ProblemCard error={list.error} onRetry={() => void list.refresh()} />
      ) : sets.length === 0 ? (
        <section className={card.card}>
          <p>{managedStrings.shell.noAccess}</p>
          {session.isGlobalAdmin && <p className={styles.muted}>{t.createFirst}</p>}
        </section>
      ) : (
        <section className={card.card} aria-label={t.title}>
          <div className={styles.row}>
            <label htmlFor={searchId}>{t.search}</label>
            <input id={searchId} type="search" value={search} onChange={(event) => setSearch(event.target.value)} />
          </div>
          <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableLabel}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.columns.name}</th>
                  <th scope="col">{t.columns.id}</th>
                  <th scope="col">{t.columns.role}</th>
                  <th scope="col">{t.columns.generation}</th>
                  <th scope="col">{t.columns.draft}</th>
                  <th scope="col">{t.columns.nodes}</th>
                  <th scope="col">{t.columns.fleet}</th>
                  <th scope="col">{t.columns.rollout}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((set) => (
                  <tr key={set.id}>
                    <th scope="row">
                      <a href={setHref(set.name)}>
                        <UntrustedText value={set.name} />
                      </a>
                    </th>
                    <td className={styles.mono}>{set.id}</td>
                    <td>{roleLabel(session.me, set.id)}</td>
                    <td>{set.generation === 0 ? t.nothingPublished : set.generation}</td>
                    <td>{set.draft_version}</td>
                    <FleetCells api={session.api} set={set} limiter={limiter} onAnnounce={announce} onStale={markStale} />
                  </tr>
                ))}
              </tbody>
            </table>
            {rows.length === 0 && <p role="status">{t.noMatch}</p>}
          </div>
          <UpdatedAgo at={list.updatedAt} />
        </section>
      )}
    </>
  );
}
