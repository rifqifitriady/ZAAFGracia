import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { createLimiter, type Limiter } from '../../managed/limiter';
import { useRequiredManaged } from '../../managed/ManagedContext';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import styles from '../../managed/Managed.module.css';
import type { ManagedApi } from '../../managed/ManagedApi';
import { nodeCounts } from '../../managed/shape';
import type { SetSummary } from '../../managed/types';
import { AnnouncementRegion, FleetBadge, ProblemCard, StaleBanner, UpdatedAgo, useAnnounceChange, useAnnouncements } from '../../managed/ui';
import { FLEET_POLL_MS, useSetFleet } from '../../managed/useSetFleet';
import { usePolled } from '../../managed/usePolled';
import card from '../../ui/Card.module.css';
import { Button } from '../../ui/Button';
import { PageHeader } from '../../ui/PageHeader';
import { setHref } from '../../managed/safeUrl';
import { cleanShort, cleanText, UntrustedText } from '../../managed/untrusted';
import { localTime } from './format';
import { NewSetDialog } from './NewSetDialog';
import { Time } from './Time';
import { roleLabel } from './roleLabel';

const t = managedStrings.sets;

/** Two reads at a time for the whole table: the console server allows 6 calls in flight per session. */
export const ROW_READS_AT_ONCE = 2;

/** A name from the server, cleaned and cut, for a spoken message. */
const spoken = (name: string) => [...cleanText(name)].slice(0, 100).join('');

/** The "no value" cell: the dash is for the eye, the word for a screen reader. */
function Unknown() {
  return (
    <>
      <span aria-hidden="true">{t.nodesUnknown}</span>
      <span className="visually-hidden">{t.unknownCell}</span>
    </>
  );
}

/** What a row tells the page: whether its data is out of date and when it was read. */
interface RowState {
  stale: boolean;
  updatedAt: number | null;
  /** When the row appeared: the age of a row that has not answered yet. */
  since: number;
}

/** Nodes, fleet state and open rollout of one row. Reads are queued, so a long table stays under the console's limit. */
function FleetCells({
  api,
  set,
  limiter,
  shown,
  onAnnounce,
  onRow,
}: {
  api: ManagedApi;
  set: SetSummary;
  limiter: Limiter;
  /** False while a search hides the row: it keeps reading, but says nothing aloud. */
  shown: boolean;
  onAnnounce: (text: string) => void;
  onRow: (id: string, state: RowState | null) => void;
}) {
  const { fleet, data, error, stale, updatedAt } = useSetFleet(api, set, { limiter });
  // A summary that cannot be read is Unknown, never a count.
  const counts = nodeCounts(data?.nodes);
  const open = data?.rollout && ['canary', 'blocked', 'halted'].includes(data.rollout.state) ? data.rollout : null;
  const asOf = stale && updatedAt !== null ? localTime(new Date(updatedAt).toISOString()) : null;
  useAnnounceChange(fleet ? t.announce(spoken(set.name), fleet.label) : '', onAnnounce, shown);
  // The page-level banner and "Updated N s ago" speak for the rows; a row that goes away takes its mark with it.
  const [since] = useState(() => Date.now());
  // The time of the last answer survives a restart (a new generation clears the data until it answers again):
  // the row is as old as that answer, not as old as its mount.
  const lastAnswer = useRef<number | null>(null);
  useEffect(() => {
    if (updatedAt !== null) lastAnswer.current = updatedAt;
    onRow(set.id, { stale, updatedAt: updatedAt ?? lastAnswer.current, since });
    return () => onRow(set.id, null);
  }, [onRow, set.id, stale, updatedAt, since]);
  return (
    <>
      <td>{counts && counts.connected !== null ? t.nodesOf(String(counts.connected), String(counts.registered)) : <Unknown />}</td>
      <td>{fleet ? <FleetBadge fleet={fleet} asOf={asOf} /> : error === null ? t.cellLoading : <Unknown />}</td>
      <td>{open ? `${cleanShort(open.state)} (${cleanShort(open.mode)})` : data ? t.noRollout : <Unknown />}</td>
    </>
  );
}

/** `/`: one row per deployment set the signed-in user can see. A row opens the set's console. */
export function DeploymentSetsPage() {
  const session = useRequiredManaged();
  const [search, setSearch] = useState('');
  const [creating, setCreating] = useState(false);
  const [limiter] = useState(() => createLimiter(ROW_READS_AT_ONCE));
  const { messages, announce } = useAnnouncements();
  const [rowStates, setRowStates] = useState<ReadonlyMap<string, RowState>>(new Map());
  const markRow = useCallback((id: string, state: RowState | null) => {
    setRowStates((previous) => {
      const before = previous.get(id) ?? null;
      if (before === state || (before && state && before.stale === state.stale && before.updatedAt === state.updatedAt && before.since === state.since)) return previous;
      const next = new Map(previous);
      if (state) next.set(id, state);
      else next.delete(id);
      return next;
    });
  }, []);
  const searchId = useId();
  // The list is polled too, so a newer generation reaches the rows (which restart their reading) without a reload.
  const list = usePolled((read) => session.api.listSets(read), 'sets', { intervalMs: FLEET_POLL_MS });
  const sets = list.data?.items ?? session.sets;
  // Every set keeps its row (and its reading) while a search hides it: a row that is only hidden is not read
  // again, and nothing it has queued is thrown away, when the search is cleared.
  const matching = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return new Set(sets.filter((s) => !needle || s.name.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle)).map((s) => s.id));
  }, [sets, search]);
  // The table is as old as its oldest row (or the list): a row slow in the queue must not hide behind a fresh list.
  const times = [list.updatedAt, ...[...rowStates.values()].map((row) => row.updatedAt ?? row.since)].filter((at): at is number => at !== null);
  const oldest = times.length > 0 ? Math.min(...times) : null;

  const newButton = session.isGlobalAdmin ? (
    <Button variant="primary" onPress={() => setCreating(true)}>
      {t.new}
    </Button>
  ) : (
    <DisabledWithReason variant="primary" reason={managedStrings.roles.requiresGlobalAdmin}>
      {t.new}
    </DisabledWithReason>
  );

  return (
    <>
      <PageHeader title={t.title} actions={newButton} />
      <StaleBanner stale={list.stale || [...rowStates.values()].some((row) => row.stale)} />
      <AnnouncementRegion messages={messages} />
      <NewSetDialog isOpen={creating} onClose={() => setCreating(false)} />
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
                {sets.map((set) => (
                  <tr key={set.id} hidden={!matching.has(set.id)}>
                    <th scope="row">
                      <a href={setHref(set.name)}>
                        <UntrustedText value={set.name} />
                      </a>
                    </th>
                    <td className={styles.mono}>{set.id}</td>
                    <td>{roleLabel(session.me, set.id)}</td>
                    <td>{set.generation === 0 ? t.nothingPublished : set.generation}</td>
                    <td>{set.draft_version}</td>
                    <FleetCells api={session.api} set={set} limiter={limiter} shown={matching.has(set.id)} onAnnounce={announce} onRow={markRow} />
                  </tr>
                ))}
              </tbody>
            </table>
            {matching.size === 0 && <p role="status">{t.noMatch}</p>}
          </div>
          {list.stale && list.updatedAt !== null && (
            <p className={styles.muted}>
              {t.listAsOf.before} <Time value={new Date(list.updatedAt).toISOString()} />
              {t.listAsOf.after}
            </p>
          )}
          <UpdatedAgo at={oldest} />
        </section>
      )}
    </>
  );
}
