import { useEffect, useRef } from 'react';
import { Link } from 'react-router';
import { publishStrings } from '../../i18n/managedPublish';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { rolloutPath } from '../../managed/managedPaths';
import type { PublishedRevision } from '../../managed/types';
import { cleanShort } from '../../managed/untrusted';
import { Announcer, FleetBadge } from '../../managed/ui';
import { useRolloutProgress } from '../../managed/useRolloutProgress';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';

const t = publishStrings.result;

/**
 * What a 201 turns the dialog into. Its tone is neutral: the control plane stored a revision, no node has it yet.
 * The fleet reading is the fail-closed one (Task 11), so nothing here describes the generation before, and a newer
 * generation than this one is never described as this one.
 */
export function PublishResult({ revision, recovered = false, onDone }: { revision: PublishedRevision; recovered?: boolean; onDone: () => void }) {
  const { session, set } = useManagedSet();
  const progress = useRolloutProgress(session.api, set, revision.generation);
  const rollout = revision.rollout;
  // The rollout the fleet reading found is this publish's only when nothing newer exists.
  const found = progress.reported && !progress.superseded ? progress.data?.rollout : null;
  const rolloutId = rollout?.id ?? found?.id ?? null;
  // The review, and the button that was pressed, are gone: focus moves to the heading, which a screen reader then reads.
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  return (
    <section className={card.card} aria-labelledby="published-title">
      <h2 id="published-title" ref={heading} tabIndex={-1} className={card.cardTitle}>
        {t.title(revision.generation)}
      </h2>
      <div className={styles.stack}>
        <p>{t.sent}</p>
        {recovered && <p className={styles.muted}>{publishStrings.publish.recovered(revision.generation)}</p>}
        {rollout && <p className={styles.muted}>{t.rollout(cleanShort(rollout.mode), rollout.cohort_size, rollout.soak_seconds)}</p>}
        {!progress.reported && <p role="status">{t.waitingReport(revision.generation)}</p>}
        {progress.reported && progress.superseded && <p role="status">{t.superseded}</p>}
        {progress.reported && !progress.superseded && progress.fleet && (
          <>
            <p>
              <FleetBadge fleet={progress.fleet} />
            </p>
            <p>{progress.fleet.detail}</p>
            {!progress.fleet.success && <p>{t.lagging}</p>}
            <Announcer text={progress.fleet.label} />
          </>
        )}
      </div>
      <div className={styles.actions}>
        {rolloutId && <Link to={rolloutPath(rolloutId)}>{t.viewRollout}</Link>}
        <Button variant="secondary" onPress={onDone}>
          {t.back}
        </Button>
      </div>
    </section>
  );
}
