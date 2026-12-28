import { useMemo, useState } from 'react';
import { Link, useParams } from 'react-router';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import { publishStrings } from '../../i18n/managedPublish';
import { DraftUnavailable } from '../../managed/DraftUnavailable';
import { isUnavailable, useDraftSource } from '../../managed/DraftSource';
import styles from '../../managed/Managed.module.css';
import { useManagedSet } from '../../managed/ManagedContext';
import { revisionsTabPath } from '../../managed/managedPaths';
import { allowed } from '../../managed/roles';
import { CopyValue, ProblemCard, Skeleton, UpdatedAgo } from '../../managed/ui';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
import { usePolled } from '../../managed/usePolled';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { CompareWithDraft } from './CompareWithDraft';
import { RollbackAction, RollbackUnavailable, canRollBack } from './RollbackDialog';
import { Time } from './Time';
import { ReplacedNote, UseAsDraftButton } from './UseAsDraftButton';
import { asConfig, changesAgainst, copyHash, isCurrentRevision, kindText, limitText, maskedJson, readCurrent, shortHash, SUMMARY_KEYS, summarize } from './revisionView';

const t = managedStrings.revision;

/** An answer that asking again cannot change (not found, not allowed): the page stops reading until the user asks. */
const isDefinitive = (error: unknown) => error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;

/** One revision, read-only: what it contains, how it differs from the current one, and its document. */
export function RevisionViewerPage() {
  const { generation: raw } = useParams();
  const { session, set } = useManagedSet();
  const source = useDraftSource();
  const isEditor = allowed(session.role, 'editDraft');
  const canUse = isEditor && !isUnavailable(source);
  const [compare, setCompare] = useState(false);
  const [replaced, setReplaced] = useState<number | null>(null);
  const generation = /^[1-9]\d{0,14}$/.test(raw ?? '') ? Number(raw) : null;
  // The revision the user chose cannot change, so it is read once (a failure is retried quietly). Choosing another revision
  // is the user's own read: no subject. The newest revision, to compare with, is read again when its number changes by
  // itself (someone publishes), as a background read; the page keeps showing the chosen revision meanwhile.
  const read = usePolled((options) => session.api.getRevision(set.id, generation!, options).then((revision) => ({ revision })), `revision:${set.id}:${generation}`, {
    intervalMs: 60_000,
    enabled: generation !== null,
    done: () => true,
    stopOnError: isDefinitive,
  });
  // What decides "current" is read every 10 s on its own: only the newest revision's number can change, and the
  // revision the user chose cannot. A failed read says nothing (fail closed): `live` is null until one succeeds.
  const liveRead = usePolled((options) => readCurrent(session.api, set.id, options), `current:${set.id}`, { intervalMs: FLEET_POLL_MS, enabled: generation !== null && !(read.error !== null && isDefinitive(read.error)) });
  const live = liveRead.error === null ? liveRead.data : null;
  const newest = live && live.generation !== 0 && live.generation !== generation ? live.generation : null;
  const newestRead = usePolled((options) => session.api.getRevision(set.id, newest!, options), `newest:${set.id}:${newest}`, {
    intervalMs: 60_000,
    subject: `newest:${set.id}`,
    enabled: generation !== null && newest !== null,
    done: () => true,
    stopOnError: isDefinitive,
  });
  const newestDocument = newest !== null && newestRead.error === null ? newestRead.data : null;
  const data = read.data;
  const config = useMemo(() => (data ? asConfig(data.revision.document) : null), [data]);
  const json = useMemo(() => (data && config ? maskedJson(data.revision.document) : null), [data, config]);
  const against = useMemo(() => {
    const base = newestDocument ? asConfig(newestDocument.document) : null;
    return config && base ? changesAgainst(base, config) : null;
  }, [config, newestDocument]);

  if (generation === null) return <ProblemCard error={new ApiError(404, 'revision_not_found', '', {})} />;
  const isCurrent = data ? isCurrentRevision(data.revision, live) : false;
  const sameAsNewest = live?.generation === generation;
  // "The current revision" is said only when the same facts that mark a revision Current hold for the newest one.
  const newestConfirmed = newestDocument && live ? isCurrentRevision(newestDocument, live) : false;
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title(generation)}>
      <div className={styles.row}>
        <Link to={revisionsTabPath}>{managedStrings.common.back}</Link>
        <h2 className={card.cardTitle}>{t.title(generation)}</h2>
      </div>
      {read.loading && read.error === null && <Skeleton label={t.loading} />}
      {read.error !== null && !data && <ProblemCard error={read.error} onRetry={() => void read.refresh()} />}
      {data && (
        <>
          {isCurrent && <p>{t.isCurrent}</p>}
          <UpdatedAgo at={liveRead.updatedAt} />
          <dl className={view.facts}>
            <div>
              <dt>{t.kind}</dt>
              <dd>{kindText(data.revision.kind, data.revision.rollback_of)}</dd>
            </div>
            <div>
              <dt>{t.publishedBy}</dt>
              <dd>
                <UntrustedText value={data.revision.published_by} />
              </dd>
            </div>
            <div>
              <dt>{t.publishedAt}</dt>
              <dd>
                <Time value={data.revision.published_at} />
              </dd>
            </div>
            <div>
              <dt>{t.contentHash}</dt>
              <dd>
                <CopyValue value={copyHash(data.revision.content_sha256)} shown={shortHash(data.revision.content_sha256)} label={t.hashOf(String(generation))} />
              </dd>
            </div>
            <div>
              <dt>{t.staleness}</dt>
              <dd>{limitText(data.revision.max_stale_seconds)}</dd>
            </div>
            <div>
              <dt>{t.draftVersion}</dt>
              <dd>{cleanShort(String(data.revision.draft_version))}</dd>
            </div>
          </dl>
          {isEditor && !canUse && <DraftUnavailable />}
          <div className={styles.row}>
            {canRollBack(session.role) ? <RollbackAction generation={generation} onRolledBack={() => void liveRead.refresh()} /> : <RollbackUnavailable role={session.role} />}
          </div>
          {canUse && (
            <>
              <div className={styles.row}>
                <UseAsDraftButton generation={generation} onReplaced={setReplaced} />
                <Button variant="secondary" aria-expanded={compare} onPress={() => setCompare((shown) => !shown)}>
                  {compare ? publishStrings.revisions.compareHide : publishStrings.revisions.compare}
                </Button>
              </div>
              <ReplacedNote generation={replaced} />
              {compare && <CompareWithDraft generation={generation} document={data.revision.document} />}
            </>
          )}
          {!config && (
            <p role="alert" className={styles.problem}>
              {t.unreadable}
            </p>
          )}
          {config && (
            <>
              <h3>{t.summary}</h3>
              <ul className={styles.strip}>
                {SUMMARY_KEYS.map((key) => (
                  <li key={key}>
                    {t.summaryLabels[key]}: {summarize(config)[key]}
                  </li>
                ))}
              </ul>
              {!sameAsNewest && against && (
                <>
                  <h3>{t.changes}</h3>
                  <p className={styles.muted}>{newestConfirmed ? t.changesIntro(live!.generation) : t.changesIntroNewest(live!.generation)}</p>
                  {against.length === 0 ? (
                    <p>{t.noChanges}</p>
                  ) : (
                    <ul>
                      {against.map((change, index) => (
                        <li key={index}>
                          {t.changeKinds[change.change]} · {t.groups[change.group]} <UntrustedText value={change.id} code />
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
              {!sameAsNewest && !against && (
                <div className={styles.row}>
                  <p className={styles.muted}>{t.noComparison}</p>
                  <Button variant="secondary" onPress={() => void Promise.all([read.refresh(), liveRead.refresh(), newestRead.refresh()])}>
                    {managedStrings.problems.tryAgain}
                  </Button>
                </div>
              )}
              {json && (
                <details>
                  <summary>{t.json}</summary>
                  <p className={styles.muted}>{t.jsonNote}</p>
                  <div className={styles.region} tabIndex={0} role="region" aria-label={t.json}>
                    <pre className={styles.mono}>{json.text}</pre>
                    {json.cut > 0 && <p className={styles.muted}>{t.jsonCut(json.cut)}</p>}
                  </div>
                </details>
              )}
            </>
          )}
        </>
      )}
    </section>
  );
}
