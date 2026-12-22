import { Link } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import styles from '../../managed/Managed.module.css';
import { useManagedSet } from '../../managed/ManagedContext';
import { rolloutPath } from '../../managed/managedPaths';
import type { RolloutSummary } from '../../managed/types';
import { cleanShort, UntrustedText } from '../../managed/untrusted';
import { LoadMore, ProblemCard, Skeleton, UpdatedAgo } from '../../managed/ui';
import { usePaged } from '../../managed/usePaged';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import { RolloutStateBadge } from './RolloutStateBadge';
import { Time } from './Time';

const t = managedStrings.rollouts;
const PAGE = 50;

/** Rollouts, newest first by target generation. A row is a link to the rollout. Read on open and on demand, and says how old it is. */
export function RolloutsTab() {
  const { session, set } = useManagedSet();
  const paged = usePaged<RolloutSummary>((before, read) => session.api.listRollouts(set.id, { before, limit: PAGE }, read), `rollouts:${set.id}`, (r) => r.id);
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
      <div className={styles.row}>
        <Button variant="secondary" onPress={paged.refresh}>
          {managedStrings.common.refresh}
        </Button>
      </div>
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
                <th scope="col">{t.columns.target}</th>
                <th scope="col">{t.columns.state}</th>
                <th scope="col">{t.columns.mode}</th>
                <th scope="col">{t.columns.baseline}</th>
                <th scope="col">{t.columns.cohort}</th>
                <th scope="col">{t.columns.by}</th>
                <th scope="col">{t.columns.created}</th>
                <th scope="col">{t.columns.promoted}</th>
                <th scope="col">{t.columns.ended}</th>
              </tr>
            </thead>
            <tbody>
              {paged.items.map((rollout) => {
                const generation = cleanShort(String(rollout.target_generation), 20);
                return (
                  <tr key={rollout.id}>
                    <th scope="row">
                      <Link to={rolloutPath(rollout.id)} aria-label={t.open(generation)}>
                        {generation}
                      </Link>
                    </th>
                    <td>
                      <RolloutStateBadge state={rollout.state} />
                    </td>
                    <td>{Object.hasOwn(t.modes, rollout.mode) ? t.modes[rollout.mode] : cleanShort(rollout.mode)}</td>
                    <td>{rollout.baseline_generation === null ? t.noBaseline : cleanShort(String(rollout.baseline_generation), 20)}</td>
                    <td>{cleanShort(String(rollout.cohort_size), 20)}</td>
                    <td>
                      <UntrustedText value={rollout.created_by} />
                    </td>
                    <td>
                      <Time value={rollout.created_at} />
                    </td>
                    <td>
                      <Time value={rollout.promoted_at} />
                    </td>
                    <td>
                      <Time value={rollout.ended_at} />
                    </td>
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
