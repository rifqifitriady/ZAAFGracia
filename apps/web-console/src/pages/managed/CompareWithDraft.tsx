import { useMemo } from 'react';
import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { describeChanges, documentBytes, groupChanges, maskChange, pointerDiff, SIZE_NOTE_BYTES } from '../../managed/pointerDiff';
import { cleanShort } from '../../managed/untrusted';
import styles from '../../managed/Managed.module.css';
import { ReviewDiff } from './ReviewDiff';

const t = publishStrings.revisions;

/**
 * What the draft in this browser changes compared with one revision (base: the revision, target: the draft), grouped
 * and masked like the review. It reads no endpoint, so it works for edits that are not saved yet.
 */
export function CompareWithDraft({ generation, document }: { generation: number; document: unknown }) {
  const { draft } = useDraft();
  const label = cleanShort(String(generation), 20);
  const view = useMemo(() => {
    const changes = pointerDiff(document, draft);
    return { groups: groupChanges(describeChanges(changes.map(maskChange), document, draft)), large: documentBytes(draft) > SIZE_NOTE_BYTES };
  }, [document, draft]);
  return (
    <section className={styles.stack} aria-label={t.compareTitle(label)}>
      <h3>{t.compareTitle(label)}</h3>
      <p className={styles.muted}>{t.compareIntro(label)}</p>
      {view.large && <p className={styles.muted}>{publishStrings.reviewPage.sizeNote}</p>}
      <ReviewDiff groups={view.groups} />
    </section>
  );
}
