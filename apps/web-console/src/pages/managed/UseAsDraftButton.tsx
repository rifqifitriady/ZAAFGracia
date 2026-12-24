import { useEffect, useRef, useState } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { useDraft } from '../../draft/DraftProvider';
import { publishStrings } from '../../i18n/managedPublish';
import { useLocalSync } from '../../local/LocalSync';
import { useManagedSet } from '../../managed/ManagedContext';
import { editableConfig } from '../../managed/managedDraftApi';
import { describeProblem } from '../../managed/managedErrors';
import { ProblemCardBody } from '../../managed/ui';
import { cleanShort } from '../../managed/untrusted';
import styles from '../../managed/Managed.module.css';
import { Button } from '../../ui/Button';
import dialog from '../../ui/ConfirmDialog.module.css';

const t = publishStrings.revisions;

type Phase = { name: 'confirm' } | { name: 'reading' } | { name: 'not_editable' } | { name: 'failed'; error: unknown };

/**
 * "Use as draft" on one revision. Only rendered for an editor, so `useDraft()` is always inside the draft provider.
 * The revision is read when the person confirms, not before: opening the dialog costs nothing.
 */
export function UseAsDraftButton({ generation, onReplaced }: { generation: number; onReplaced: (generation: number) => void }) {
  const { session, set } = useManagedSet();
  const { dirty, dispatch } = useDraft();
  const [open, setOpen] = useState(false);
  const [phase, setPhase] = useState<Phase>({ name: 'confirm' });
  // A read that was cancelled (or replaced by a newer press) must not touch the draft when it answers.
  const attempt = useRef(0);
  const label = cleanShort(String(generation), 20);
  const reading = phase.name === 'reading';

  // Leaving the page ends the press: an answer that comes after must not replace (and then save) the draft of a page nobody is on.
  useEffect(
    () => () => {
      attempt.current += 1;
    },
    [],
  );

  const close = () => {
    attempt.current += 1;
    setOpen(false);
  };
  const show = () => {
    setPhase({ name: 'confirm' });
    setOpen(true);
  };
  const confirm = async () => {
    const mine = ++attempt.current;
    setPhase({ name: 'reading' });
    try {
      const revision = await session.api.getRevision(set.id, generation);
      if (attempt.current !== mine) return;
      const config = editableConfig(revision.document);
      if (!config) {
        setPhase({ name: 'not_editable' });
        return;
      }
      dispatch({ type: 'replace', draft: config });
      setOpen(false);
      onReplaced(generation);
    } catch (error) {
      if (attempt.current === mine) setPhase({ name: 'failed', error });
    }
  };

  return (
    <>
      <Button variant="secondary" aria-label={t.useAsDraftOf(label)} onPress={show}>
        {t.useAsDraft}
      </Button>
      <ModalOverlay isOpen={open} isDismissable onOpenChange={(next) => !next && close()} className={dialog.overlay}>
        <Modal className={dialog.modal}>
          <Dialog role="alertdialog" className={dialog.dialog}>
            <Heading slot="title" className={dialog.title}>
              {t.dialogTitle(label)}
            </Heading>
            <div className={styles.stack}>
              <p>{dirty ? t.bodyDirty : t.bodyClean}</p>
              <p role="status" aria-live="polite">
                {reading ? t.reading : ''}
              </p>
              {phase.name === 'not_editable' && <p role="alert">{t.notEditable}</p>}
              {phase.name === 'failed' && (
                <div role="alert" className={styles.problem}>
                  <ProblemCardBody problem={describeProblem(phase.error)} />
                </div>
              )}
            </div>
            <div className={dialog.actions}>
              <Button variant="secondary" onPress={close} autoFocus>
                {t.cancel}
              </Button>
              <Button variant={dirty ? 'danger' : 'primary'} isDisabled={reading} onPress={() => void confirm()}>
                {t.confirm}
              </Button>
            </div>
          </Dialog>
        </Modal>
      </ModalOverlay>
    </>
  );
}

/**
 * The always-present live region that says what happened to the draft after a replace, and follows the save until it is
 * saved (or failed). Empty (and visually hidden) until a revision was used.
 */
export function ReplacedNote({ generation }: { generation: number | null }) {
  const status = useLocalSync()?.saveStatus ?? 'saved';
  const label = generation === null ? '' : cleanShort(String(generation), 20);
  const text =
    generation === null ? '' : status === 'saved' ? t.replacedSaved(label) : status === 'pending' || status === 'saving' ? t.replacedSaving(label) : t.replacedUnsaved(label);
  return (
    <p role="status" aria-live="polite" className={generation === null ? 'visually-hidden' : undefined}>
      {text}
    </p>
  );
}
