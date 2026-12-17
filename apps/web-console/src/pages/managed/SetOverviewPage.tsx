import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import styles from '../../managed/Managed.module.css';
import { useManagedSet } from '../../managed/ManagedContext';
import { rolloutPath } from '../../managed/managedPaths';
import { countText, currentSet, nodeCounts } from '../../managed/shape';
import { Announcer, FleetBadge, ProblemCard, Skeleton, StaleBanner, UpdatedAgo } from '../../managed/ui';
import { FLEET_POLL_MS, useSetFleet } from '../../managed/useSetFleet';
import { usePolled } from '../../managed/usePolled';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { localTime } from './format';
import { roleName } from './roleLabel';
import { Time } from './Time';

const t = managedStrings.overview;

const count = (value: unknown) => cleanShort(String(value));

/** `/sets/<name>/`: what this deployment set is, its fleet state (spec section 10) and its newest rollout. */
export function SetOverviewPage() {
  const { set: known, session } = useManagedSet();
  // The set's own summary is polled, so a newer generation (a publish by someone else) restarts the fleet reading.
  const live = usePolled((read) => session.api.getSet(known.id, read), `set:${known.id}`, { intervalMs: FLEET_POLL_MS });
  const set = currentSet(live.data, known);
  const { fleet, data, error, stale, updatedAt, refresh } = useSetFleet(session.api, set);
  // A nodes answer without a readable summary is said to be unreadable; the page does not guess at the counts.
  const counts = nodeCounts(data?.nodes);
  const asOf = stale && updatedAt !== null ? localTime(new Date(updatedAt).toISOString()) : null;
  return (
    <>
      <PageHeader title={set.name} badges={fleet ? <FleetBadge fleet={fleet} asOf={asOf} /> : undefined} />
      <StaleBanner stale={stale} />
      <Announcer text={fleet ? fleet.label : ''} />
      <section className={card.card} aria-label={t.fleetTitle}>
        <h2 className={card.cardTitle}>{t.fleetTitle}</h2>
        {!fleet && error === null && <Skeleton label={t.loadingFleet} />}
        {error !== null && !data && <ProblemCard error={error} onRetry={() => void refresh()} />}
        {fleet && <p>{fleet.detail}</p>}
        {data && (
          <p className={styles.muted}>{counts ? t.nodes(String(counts.registered), countText(counts.connected), countText(counts.converged)) : managedStrings.nodes.unreadable}</p>
        )}
        {data && (
          <p>
            {data.rollout ? (
              <>
                {t.openRollout}:{' '}
                {t.rolloutLine(cleanShort(data.rollout.state), cleanShort(data.rollout.mode), count(data.rollout.target_generation))}{' '}
                <Link to={rolloutPath(data.rollout.id)}>{t.viewRollout}</Link>
              </>
            ) : (
              t.noRollout
            )}
          </p>
        )}
        <UpdatedAgo at={updatedAt} />
      </section>
      <section className={card.card} aria-label={t.facts}>
        <dl className={view.facts}>
          <div>
            <dt>{t.id}</dt>
            <dd>{set.id}</dd>
          </div>
          <div>
            <dt>{t.generation}</dt>
            <dd>{set.generation === 0 ? managedStrings.sets.nothingPublished : set.generation}</dd>
          </div>
          <div>
            <dt>{t.draftVersion}</dt>
            <dd>{set.draft_version}</dd>
          </div>
          <div>
            <dt>{t.created}</dt>
            <dd>
              <Time value={set.created_at} />
            </dd>
          </div>
          <div>
            <dt>{t.yourRole}</dt>
            <dd>{session.role ? roleName(session.role) : managedStrings.roles.none}</dd>
          </div>
          <div>
            <dt>{t.signedInAs}</dt>
            <dd>
              <UntrustedText value={session.display} />
            </dd>
          </div>
        </dl>
      </section>
    </>
  );
}
