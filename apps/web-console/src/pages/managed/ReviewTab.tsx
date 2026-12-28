import { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useDraft } from '../../draft/DraftProvider';
import { managedStrings } from '../../i18n/managed';
import { publishStrings } from '../../i18n/managedPublish';
import { useLocalSync } from '../../local/LocalSync';
import { WhenDraftReady } from '../../managed/DraftUnavailable';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import { editableConfig } from '../../managed/managedDraftApi';
import styles from '../../managed/Managed.module.css';
import { describeChanges, documentBytes, EMPTY_BASE, groupChanges, maskChange, pointerDiff, SIZE_NOTE_BYTES } from '../../managed/pointerDiff';
import { publishGate } from '../../managed/publishGate';
import { allowed } from '../../managed/roles';
import type { PublishedRevision } from '../../managed/types';
import { ProblemCard, Skeleton, StaleBanner } from '../../managed/ui';
import { useLiveSet } from '../../managed/useLiveSet';
import { publishEffect, useReviewData } from '../../managed/useReviewData';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import { PublishDialog } from './PublishDialog';
import { PublishResult } from './PublishResult';
import { ReviewDiff } from './ReviewDiff';
import { ValidationBadge } from './ValidationBadge';

const t = publishStrings.reviewPage;

/**
 * Review & publish (spec section 9). The draft is an editor's: below that the tab says so and reads nothing of it. An
 * editor whose draft cannot be had is told so in the page area, like every other page that needs the draft.
 */
export function ReviewTab() {
  const { session } = useManagedSet();
  if (!allowed(session.role, 'readDraft')) {
    return (
      <section className={card.card}>
        <p>{t.needsEditor(managedStrings.roles.requires('editor', session.role ?? 'none'))}</p>
      </section>
    );
  }
  return (
    <WhenDraftReady>
      <Review />
    </WhenDraftReady>
  );
}

/** What the dialog was opened for: the content and the generation the person was looking at. */
interface Opened {
  sha: string;
  generation: number;
}

function Review() {
  const { session, set } = useManagedSet();
  const { dispatch } = useDraft();
  const local = useLocalSync();
  const { set: live, live: liveRead } = useLiveSet(session.api, set);
  const review = useReviewData(session.api, set.id);
  const validationHeading = useId();
  const publishHeading = useId();
  const [dialog, setDialog] = useState<Opened | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [published, setPublished] = useState<{ revision: PublishedRevision; recovered: boolean } | null>(null);

  const data = review.data;

  // The button that pressed Back to the review is gone with the result card: focus goes to the Publish control of the review.
  const publishSection = useRef<HTMLElement>(null);
  const backFromResult = useRef(false);
  useEffect(() => {
    if (published !== null || !backFromResult.current || !data) return;
    backFromResult.current = false;
    publishSection.current?.querySelector('button')?.focus();
  }, [published, data]);
  const refreshReview = review.refresh;
  const saveStatus = local?.saveStatus ?? 'saved';
  const serverVersion = local?.serverVersion ?? null;
  // The review reads once and then rests, so it is read again here when a save has moved the draft past what it shows.
  const asked = useRef<number | null>(null);
  const readVersion = data?.draft.version ?? null;
  useEffect(() => {
    if (serverVersion === null || readVersion === null || saveStatus !== 'saved') return;
    if (readVersion >= serverVersion || asked.current === serverVersion) return;
    asked.current = serverVersion;
    void refreshReview();
  }, [serverVersion, readVersion, saveStatus, refreshReview]);

  // The Validate button is the header's. The review shows the stored result for this content, so it is read again when a validation ends.
  const validating = local?.validation.state === 'running';
  const wasValidating = useRef(false);
  useEffect(() => {
    if (validating) wasValidating.current = true;
    else if (wasValidating.current) {
      wasValidating.current = false;
      void refreshReview();
    }
  }, [validating, refreshReview]);

  // Two polls decide whether the page is current: the set's own (a newer generation, a control plane that went away)
  // and the review's. Either one being stale pauses publishing.
  const stale = review.stale || liveRead.stale;
  // `publishing` stays false: the open dialog is modal, so the trigger cannot be pressed twice, and swapping it for a disabled copy
  // while the dialog is open would unmount the element that focus has to return to when the dialog closes.
  const gate = publishGate({ role: session.role, review: data, saveStatus, stale, liveGeneration: live.generation, publishing: false });

  const diff = useMemo(() => {
    if (!data || data.draft.document === null) return null;
    const base = data.revision ? data.revision.document : EMPTY_BASE;
    const changes = pointerDiff(base, data.draft.document);
    return { changes, groups: groupChanges(describeChanges(changes.map(maskChange), base, data.draft.document)), large: documentBytes(data.draft.document) > SIZE_NOTE_BYTES };
  }, [data]);
  // What the page shows is counted from the groups: a bare add or drop of an empty list is not one of them.
  const counts = useMemo(() => {
    const count = { add: 0, remove: 0, replace: 0 };
    for (const { changes } of diff?.groups ?? []) for (const change of changes) count[change.op] += 1;
    return count;
  }, [diff]);

  const reread = async () => {
    setRefreshing(true);
    try {
      await refreshReview();
    } finally {
      setRefreshing(false);
    }
  };
  const openDialog = () => {
    if (!data?.draft.content_sha256) return;
    setDialog({ sha: data.draft.content_sha256, generation: data.set.generation });
    void reread();
  };
  // A read for the dialog that failed leaves the page on what it had: the dialog closes and the page says why.
  if (dialog && !refreshing && review.error !== null) setDialog(null);

  const onPublished = (revision: PublishedRevision, recovered = false) => {
    setDialog(null);
    setPublished({ revision, recovered });
    // What was published is now what Reset returns to, and every list of sets and generations reads again.
    const config = editableConfig(data?.draft.document);
    if (config) dispatch({ type: 'rebase', base: config });
    void session.refreshAccess();
  };

  if (published) {
    return (
      <PublishResult
        revision={published.revision}
        recovered={published.recovered}
        onDone={() => {
          backFromResult.current = true;
          setPublished(null);
          void reread();
        }}
      />
    );
  }
  if (!data) {
    return review.error !== null ? <ProblemCard error={review.error} onRetry={() => void refreshReview()} /> : <Skeleton label={publishStrings.loading.draft} />;
  }
  const moved = live.generation > data.set.generation;
  const title = t.changesTitle(data.revision?.generation ?? null);
  return (
    <>
      <StaleBanner stale={stale} />
      {review.error !== null && !stale && <ProblemCard error={review.error} onRetry={() => void reread()} />}
      {moved && (
        <div role="status" className={styles.banner}>
          <span>{t.moved(live.generation)}</span>
          <Button variant="secondary" onPress={() => void reread()}>
            {t.refresh}
          </Button>
        </div>
      )}
      <section className={`${card.card} ${styles.stack}`} aria-label={title}>
        <h2 className={card.cardTitle}>{title}</h2>
        {data.revision === null && <p>{t.firstRevision}</p>}
        {diff?.large && <p role="note">{t.sizeNote}</p>}
        {saveStatus !== 'saved' && <p className={styles.muted}>{t.savedNote}</p>}
        {gate.reason === 'no_changes' && <p>{t.nothing}</p>}
        {diff && <ReviewDiff groups={diff.groups} />}
      </section>
      <section className={`${card.card} ${styles.stack}`} aria-labelledby={validationHeading}>
        <h2 id={validationHeading} className={card.cardTitle}>
          {t.validationTitle}
        </h2>
        <ValidationBadge validation={data.draft.validation} sha={data.draft.content_sha256} version={data.draft.version} />
        {!moved && (
          <div className={styles.actions}>
            <Button variant="secondary" onPress={() => void reread()}>
              {t.refresh}
            </Button>
          </div>
        )}
      </section>
      <section ref={publishSection} className={`${card.card} ${styles.stack}`} aria-labelledby={publishHeading}>
        <h2 id={publishHeading} className={card.cardTitle}>
          {t.publishTitle}
        </h2>
        <p>{publishEffect(data)}</p>
        {gate.canPublish ? (
          <Button variant="primary" onPress={openDialog}>
            {t.publish}
          </Button>
        ) : (
          <DisabledWithReason variant="primary" reason={gate.text ?? ''}>
            {t.publish}
          </DisabledWithReason>
        )}
      </section>
      <PublishDialog
        isOpen={dialog !== null}
        review={data}
        reviewedSha={dialog?.sha ?? ''}
        reviewedGeneration={dialog?.generation ?? data.set.generation}
        changes={counts}
        refreshing={refreshing}
        onClose={() => setDialog(null)}
        onPublished={onPublished}
        onReviewAgain={() => {
          // The dialog closes and reads again; the next Publish opens it for what the page then shows.
          setDialog(null);
          void reread();
        }}
      />
    </>
  );
}
