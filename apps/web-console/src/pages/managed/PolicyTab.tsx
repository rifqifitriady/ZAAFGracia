import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { isCount, isRecord } from '../../managed/shape';
import { usePolled } from '../../managed/usePolled';
import { ProblemCard, Skeleton, StaleBanner } from '../../managed/ui';
import type { RolloutPolicy } from '../../managed/types';
import { UntrustedText } from '../../managed/untrusted';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { humanDuration } from './format';
import { PolicyEditor } from './PolicyEditor';
import { Time } from './Time';

const t = managedStrings.policy;

/** "90 s (1 min 30 s)"; a value that is not a count of seconds is said to be unreadable, never shown as a limit. */
const duration = (seconds: unknown) => (isCount(seconds) ? `${t.seconds(seconds)} (${humanDuration(seconds)})` : t.unreadableValue);

/** The rollout policy of the set. An administrator edits it (with a step-up); the others see why they cannot. */
export function PolicyTab() {
  const { session, set } = useManagedSet();
  const read = usePolled((options) => session.api.getPolicy(set.id, options), `policy:${set.id}`, { intervalMs: 60_000 });
  const policy = isRecord(read.data) ? read.data : null;
  return (
    <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
      <StaleBanner stale={read.stale} />
      {read.loading && read.error === null && <Skeleton label={t.loading} />}
      {read.error !== null && !policy && <ProblemCard error={read.error} onRetry={() => void read.refresh()} />}
      {!read.loading && read.error === null && !policy && <p role="status">{t.unreadable}</p>}
      {policy && (
        <>
          <dl className={view.facts}>
            <div>
              <dt>{t.soak}</dt>
              <dd>
                {duration(policy.canary_soak_seconds)}
                <span className={styles.disabledReason}>{t.soakHelp}</span>
              </dd>
            </div>
            <div>
              <dt>{t.stale}</dt>
              <dd>
                {policy.max_stale_seconds === null ? t.noLimit : duration(policy.max_stale_seconds)}
                <span className={styles.disabledReason}>{t.staleHelp}</span>
              </dd>
            </div>
            <div>
              <dt>{t.version}</dt>
              <dd>{isCount(policy.version) ? policy.version : t.unreadableValue}</dd>
            </div>
            <div>
              <dt>{t.updatedBy}</dt>
              <dd>{policy.updated_by === null ? t.neverChanged : typeof policy.updated_by === 'string' ? <UntrustedText value={policy.updated_by} /> : t.unreadableValue}</dd>
            </div>
            {/* A policy nobody changed carries the time it was created: that is not a change. */}
            {typeof policy.updated_by === 'string' && (
              <div>
                <dt>{t.updatedAt}</dt>
                <dd>
                  <Time value={typeof policy.updated_at === 'string' ? policy.updated_at : null} />
                </dd>
              </div>
            )}
          </dl>
          <ul className={styles.muted}>
            {t.rules.map((rule) => (
              <li key={rule}>{rule}</li>
            ))}
          </ul>
          {isCount(policy.version) && typeof policy.canary_soak_seconds === 'number' && (policy.max_stale_seconds === null || typeof policy.max_stale_seconds === 'number') && (
            <PolicyEditor policy={policy as unknown as RolloutPolicy} onChanged={() => void read.refresh()} />
          )}
        </>
      )}
    </section>
  );
}
