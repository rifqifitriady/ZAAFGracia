import { useRef, useState } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { Link } from 'react-router';
import { publishStrings } from '../../i18n/managedPublish';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import { useManagedSet } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionsTabPath } from '../../managed/managedPaths';
import { publishDraft, type PublishOutcome } from '../../managed/publishFlow';
import type { PublishedRevision } from '../../managed/types';
import { ProblemCardBody } from '../../managed/ui';
import { publishEffect, type ReviewSnapshot } from '../../managed/useReviewData';
import { Button } from '../../ui/Button';
import dialog from '../../ui/ConfirmDialog.module.css';

const t = publishStrings.publish;

export interface PublishDialogProps {
  isOpen: boolean;
  /** Read when the dialog opened (spec section 9: read again). */
  review: ReviewSnapshot | null;
  /** The content hash of the draft the person was looking at when they pressed Publish. */
  reviewedSha: string;
  /** The generation the person was looking at: when the read after it names another, someone published in between. */
  reviewedGeneration: number;
  changes: { add: number; remove: number; replace: number };
  /** The read above is still on its way. */
  refreshing: boolean;
  onClose: () => void;
  /** `recovered` is true when the answer was lost and the revision was found by reading the revisions. */
  onPublished: (revision: PublishedRevision, recovered?: boolean) => void;
  onReviewAgain: () => void;
}

type Settled = Exclude<PublishOutcome, { kind: 'published' }>;
type Phase = { name: 'confirm' } | { name: 'sending' } | { name: 'checking' } | { name: 'done'; outcome: Settled };

export function PublishDialog({ isOpen, review, reviewedSha, reviewedGeneration, changes, refreshing, onClose, onPublished, onReviewAgain }: PublishDialogProps) {
  const { session, set } = useManagedSet();
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' });
  // Each time the dialog opens it starts at the question again (state adjusted while rendering, not in an effect).
  const [wasOpen, setWasOpen] = useState(isOpen);
  if (wasOpen !== isOpen) {
    setWasOpen(isOpen);
    if (isOpen) setPhase({ name: 'confirm' });
  }

  const busy = phase.name === 'sending' || phase.name === 'checking';
  const fresh = review !== null && !refreshing;
  const draftChanged = fresh && review.draft.content_sha256 !== reviewedSha;
  // A publish by someone else moves the base of the comparison even when the draft is the same text.
  const generationMoved = fresh && review.set.generation !== reviewedGeneration;
  const changed = draftChanged || generationMoved;
  const generation = review ? review.set.generation + 1 : set.generation + 1;

  const effect = review ? publishEffect(review) : '';

  // One send at a time: a second activation before the first answer is ignored, whatever the buttons look like.
  const sending = useRef(false);
  const send = async () => {
    if (sending.current || !review || review.draft.content_sha256 === null) return;
    sending.current = true;
    setPhase({ name: 'sending' });
    let outcome: PublishOutcome;
    try {
      outcome = await publishDraft(
      {
        api: session.api,
        csrfToken: session.csrfToken,
        // The flow waits only when no answer came and it is about to read the revisions again: say so.
        wait: (ms) => {
          setPhase({ name: 'checking' });
          return new Promise((resolve) => setTimeout(resolve, ms));
        },
      },
      { setId: set.id, draftVersion: review.draft.version, generation: review.set.generation, contentSha256: review.draft.content_sha256, subject: session.subject },
      );
    } finally {
      sending.current = false;
    }
    if (outcome.kind === 'published') {
      onPublished(outcome.revision, outcome.recovered);
      return;
    }
    setPhase({ name: 'done', outcome });
  };

  // A new review starts the dialog over: the answer it showed is about the review before.
  const reviewAgain = () => {
    setPhase({ name: 'confirm' });
    onReviewAgain();
  };

  // An unknown outcome takes a few seconds (two reads, 3 s apart); the status line says what is happening.
  const status = phase.name === 'sending' ? t.sending : phase.name === 'checking' ? t.checkingOutcome : refreshing ? t.checking : '';
  const outcome = phase.name === 'done' ? phase.outcome : null;

  return (
    <ModalOverlay isOpen={isOpen} isDismissable={phase.name === 'confirm'} isKeyboardDismissDisabled={busy} onOpenChange={(open) => !open && !busy && onClose()} className={dialog.overlay}>
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog}>
          <Heading slot="title" className={dialog.title}>
            {t.title(generation)}
          </Heading>
          <div className={styles.stack}>
            {review && (
              <>
                <p>{t.changes(changes.add, changes.remove, changes.replace)}</p>
                <p>{effect}</p>
                <p className={styles.muted}>
                  {t.reviewedContent}: <code>{(review.draft.content_sha256 ?? '').slice(0, 12)}</code> · {t.draftVersion(review.draft.version)}
                </p>
              </>
            )}
            <p role="status" aria-live="polite">
              {status}
            </p>
            {changed && !outcome && (
              <div role="alert" className={styles.problem}>
                <p>{draftChanged || !review ? t.changedSince : t.movedSince(review.set.generation)}</p>
              </div>
            )}
            {outcome && <Outcome outcome={outcome} />}
          </div>
          <div className={dialog.actions}>
            {outcome?.kind === 'refused' && outcome.next === 'review_again' && (
              <Button variant="primary" isDisabled={busy} onPress={reviewAgain}>
                {t.reviewAgain}
              </Button>
            )}
            {changed && !outcome && (
              <Button variant="primary" isDisabled={busy} onPress={reviewAgain}>
                {t.reviewAgain}
              </Button>
            )}
            {outcome?.kind === 'not_published' && (
              <Button variant="primary" isDisabled={busy} onPress={() => void send()}>
                {t.tryAgain}
              </Button>
            )}
            {busy ? (
              <DisabledWithReason variant="secondary" reason={t.cannotCancel}>
                {t.cancel}
              </DisabledWithReason>
            ) : (
              <Button variant="secondary" onPress={onClose} autoFocus>
                {outcome ? t.close : t.cancel}
              </Button>
            )}
            {!outcome && !changed && (
              <Button variant="primary" isDisabled={!fresh || busy || review.draft.content_sha256 === null} onPress={() => void send()}>
                {t.publish}
              </Button>
            )}
          </div>
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}

function Outcome({ outcome }: { outcome: Settled }) {
  if (outcome.kind === 'not_created') {
    return (
      <div role="alert" className={styles.notice}>
        <p>{t.notCreated}</p>
        <ProblemCardBody problem={outcome.problem} />
        <Link to={revisionsTabPath}>{t.openRevisions}</Link>
      </div>
    );
  }
  if (outcome.kind === 'cannot_tell') {
    return (
      <div role="alert" className={styles.problem}>
        <p>{t.cannotTell}</p>
        <ProblemCardBody problem={outcome.problem} />
        <Link to={revisionsTabPath}>{t.openRevisions}</Link>
      </div>
    );
  }
  return (
    <div role="alert" className={styles.problem}>
      <p>{outcome.kind === 'not_published' ? t.notPublished : t.nothingPublished}</p>
      {outcome.kind === 'not_published' && outcome.problem.retryAfter !== null && outcome.problem.retryAfter > 0 && <p>{t.retryAfter(outcome.problem.retryAfter)}</p>}
      <ProblemCardBody problem={outcome.problem} />
    </div>
  );
}
