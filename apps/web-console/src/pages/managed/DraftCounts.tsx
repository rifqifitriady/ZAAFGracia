import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { DraftUnavailable } from '../../managed/DraftUnavailable';
import { isUnavailable, useDraftSource } from '../../managed/DraftSource';
import { useManagedSet } from '../../managed/ManagedContext';
import card from '../../ui/Card.module.css';

const t = publishStrings.overview;

/** The counts of what the editors (draft) or the viewer (current revision) work with. Inside a `DraftProvider` only. */
function Counts({ revision }: { revision: number | null }) {
  const { draft } = useDraft();
  const s = draft.spec;
  return (
    <section className={card.card} aria-label={revision === null ? t.draftTitle : t.revisionTitle}>
      <h2 className={card.cardTitle}>{revision === null ? t.draftTitle : t.revisionTitle}</h2>
      {revision !== null && <p>{t.generation(revision)}</p>}
      <p>{t.counts(s.listeners.length, s.routes.length, s.backends.length, s.policies.length, s.plugins.length)}</p>
    </section>
  );
}

export function DraftCounts() {
  const source = useDraftSource();
  const { set } = useManagedSet();
  if (isUnavailable(source)) return <DraftUnavailable />;
  if (source.kind === 'none') {
    return (
      <section className={card.card}>
        {/* A published revision that cannot be read is not "nothing published". */}
        <p>{set.generation > 0 ? t.unreadable : t.nothing}</p>
      </section>
    );
  }
  return <Counts revision={source.kind === 'revision' ? source.generation : null} />;
}
