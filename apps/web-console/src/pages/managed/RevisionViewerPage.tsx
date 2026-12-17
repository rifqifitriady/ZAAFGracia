import { useMemo } from 'react';
import { Link, useParams } from 'react-router';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import styles from '../../managed/Managed.module.css';
import { useManagedSet } from '../../managed/ManagedContext';
import { revisionsTabPath } from '../../managed/managedPaths';
import { CopyValue, ProblemCard, Skeleton } from '../../managed/ui';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { usePolled } from '../../managed/usePolled';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { Time } from './Time';
import { asConfig, changesAgainst, copyHash, isCurrentRevision, kindText, limitText, maskedJson, readCurrent, shortHash, SUMMARY_KEYS, summarize } from './revisionView';

const t = managedStrings.revision;

/** An answer that asking again cannot change (not found, not allowed): the page stops reading until the user asks. */
const isDefinitive = (error: unknown) => error instanceof ApiError && error.status >= 400 && error.status < 500 && error.status !== 408 && error.status !== 429;

/** One revision, read-only: what it contains, how it differs from the current one, and its document. */
export function RevisionViewerPage() {
  const { generation: raw } = useParams();
  const { session, set } = useManagedSet();
  const generation = /^[1-9]\d{0,14}$/.test(raw ?? '') ? Number(raw) : null;
  // The key holds the revision the user chose and names no `subject`: choosing another revision is the user's own read.
  const read = usePolled(
    async (options) => {
      const [revision, live] = await Promise.all([
        session.api.getRevision(set.id, generation!, options),
        readCurrent(session.api, set.id, options).catch(() => null),
      ]);
      const current =
        live && live.generation !== 0 && live.generation !== generation ? await session.api.getRevision(set.id, live.generation, options).catch(() => null) : null;
      return { revision, live, current };
    },
    `revision:${set.id}:${generation}`,
    { intervalMs: 60_000, enabled: generation !== null, done: () => true, stopOnError: isDefinitive },
  );
  const data = read.data;
  const config = useMemo(() => (data ? asConfig(data.revision.document) : null), [data]);
  const json = useMemo(() => (data && config ? maskedJson(data.revision.document) : null), [data, config]);
  const against = useMemo(() => {
    const base = data?.current ? asConfig(data.current.document) : null;
    return config && base ? changesAgainst(base, config) : null;
  }, [config, data]);

  if (generation === null) return <ProblemCard error={new ApiError(404, 'revision_not_found', '', {})} />;
  const isCurrent = data ? isCurrentRevision(data.revision, data.live) : false;
  const sameAsNewest = data?.live?.generation === generation;
  // "The current revision" is said only when the same facts that mark a revision Current hold for the newest one.
  const newestConfirmed = data?.current && data.live ? isCurrentRevision(data.current, data.live) : false;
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
                  <p className={styles.muted}>{newestConfirmed ? t.changesIntro(data.live!.generation) : t.changesIntroNewest(data.live!.generation)}</p>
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
                  <Button variant="secondary" onPress={() => void read.refresh()}>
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
