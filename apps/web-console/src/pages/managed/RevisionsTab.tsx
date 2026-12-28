import { useState } from 'react';
import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import { publishStrings } from '../../i18n/managedPublish';
import { DraftUnavailable } from '../../managed/DraftUnavailable';
import { isUnavailable, useDraftSource } from '../../managed/DraftSource';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionPath } from '../../managed/managedPaths';
import { allowed } from '../../managed/roles';
import type { RevisionSummary } from '../../managed/types';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { CopyValue, LoadMore, ProblemCard, Skeleton, UpdatedAgo } from '../../managed/ui';
import { usePaged } from '../../managed/usePaged';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
import { usePolled } from '../../managed/usePolled';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import { RollbackAction, canRollBack } from './RollbackDialog';
import { Time } from './Time';
import { ReplacedNote, UseAsDraftButton } from './UseAsDraftButton';
import { copyHash, isCurrentRevision, kindText, limitText, readCurrent, shortHash } from './revisionView';

const t = managedStrings.revisions;
const PAGE = 50;
const a = publishStrings.revisions;

/**
 * Revisions, newest first. An editor can start the draft from a revision; an administrator can roll back. The list is read on open and on demand and
 * says how old it is; what decides the Current mark is read again every 10 s, like the other pages.
 */
export function RevisionsTab() {
  const { session, set } = useManagedSet();
  const source = useDraftSource();
  // An editor whose draft cannot be had keeps the list (a roll back may be what they came for) and is told why in the page area.
  const isEditor = allowed(session.role, 'editDraft');
  const canUse = isEditor && !isUnavailable(source);
  const isAdmin = canRollBack(session.role);
  const showActions = canUse || isAdmin;
  const [replaced, setReplaced] = useState<number | null>(null);
  const paged = usePaged<RevisionSummary>((before, read) => session.api.listRevisions(set.id, { before, limit: PAGE }, read), `revisions:${set.id}`, (r) => r.generation);
  // What decides the Current mark: read with the list, again on Refresh and every 10 s, so a revision published by
  // someone else takes the mark away at once (the list itself stays as read; its age is shown).
  const current = usePolled((read) => readCurrent(session.api, set.id, read), `current:${set.id}`, { intervalMs: FLEET_POLL_MS });
  // Only a read that succeeded last speaks: after a failed read the old answer is out of date, and a list that
  // shows a newer revision than the read knows about is newer than the read.
  const known = current.error === null ? current.data : null;
  const newest = paged.items.reduce((most, r) => (typeof r.generation === 'number' && r.generation > most ? r.generation : most), 0);
  const refresh = () => {
    paged.refresh();
    void current.refresh();
  };
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
      <div className={styles.row}>
        <Button variant="secondary" onPress={refresh}>
          {managedStrings.common.refresh}
        </Button>
      </div>
      {canUse ? <ReplacedNote generation={replaced} /> : isEditor ? <DraftUnavailable /> : <p className={styles.muted}>{a.needsEditor}</p>}
      {!isAdmin && <p className={styles.muted}>{opsStrings.rollback.noRole}</p>}
      {paged.loading && paged.error === null && <Skeleton label={t.loading} />}
      {paged.error !== null && <ProblemCard error={paged.error} onRetry={paged.refresh} />}
      {paged.stale && paged.updatedAt !== null && (
        <p className={styles.muted}>
          {managedStrings.common.asOf} <Time value={new Date(paged.updatedAt).toISOString()} />
        </p>
      )}
      <UpdatedAgo at={paged.updatedAt} />
      {!paged.loading && paged.error === null && paged.items.length === 0 && <p>{t.empty}</p>}
      {paged.items.length > 0 && (
        <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
          <table className={styles.table}>
            <caption className="visually-hidden">{t.tableLabel}</caption>
            <thead>
              <tr>
                <th scope="col">{t.columns.generation}</th>
                <th scope="col">{t.columns.kind}</th>
                <th scope="col">{t.columns.by}</th>
                <th scope="col">{t.columns.at}</th>
                <th scope="col">{t.columns.hash}</th>
                <th scope="col">{t.columns.stale}</th>
                <th scope="col">{t.columns.draft}</th>
                {showActions && <th scope="col">{a.actions}</th>}
              </tr>
            </thead>
            <tbody>
              {paged.items.map((revision) => {
                const generation = cleanShort(String(revision.generation), 20);
                return (
                  <tr key={revision.generation}>
                    <th scope="row">
                      <Link to={revisionPath(revision.generation)} aria-label={t.open(generation)}>
                        {generation}
                      </Link>
                      {isCurrentRevision(revision, known, newest) && <> ({t.current})</>}
                    </th>
                    <td>{kindText(revision.kind, revision.rollback_of)}</td>
                    <td>
                      <UntrustedText value={revision.published_by} />
                    </td>
                    <td>
                      <Time value={revision.published_at} />
                    </td>
                    <td>
                      <CopyValue value={copyHash(revision.content_sha256)} shown={shortHash(revision.content_sha256)} label={managedStrings.revision.hashOf(generation)} />
                    </td>
                    <td>{limitText(revision.max_stale_seconds)}</td>
                    <td>{cleanShort(String(revision.draft_version))}</td>
                    {showActions && (
                      <td>
                        <div className={styles.row}>
                          {canUse && <UseAsDraftButton generation={revision.generation} onReplaced={setReplaced} />}
                          {isAdmin && <RollbackAction generation={revision.generation} onRolledBack={refresh} />}
                        </div>
                      </td>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <LoadMore paged={paged} />
    </section>
  );
}
