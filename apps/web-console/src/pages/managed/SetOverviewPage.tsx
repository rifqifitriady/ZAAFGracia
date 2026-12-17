import { managedStrings } from '../../i18n/managed';
import { useManagedSet } from '../../managed/ManagedContext';
import { UntrustedText } from '../../managed/untrusted';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { Time } from './Time';

const t = managedStrings.overview;

/** `/sets/<name>/`: what this deployment set is. The fleet state and the open rollout are added by the nodes panel task. */
export function SetOverviewPage() {
  const { set, session } = useManagedSet();
  return (
    <>
      <PageHeader title={set.name} />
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
            <dd>{session.role ? managedStrings.roles[session.role] : managedStrings.roles.none}</dd>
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
