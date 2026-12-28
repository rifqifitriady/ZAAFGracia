import { useEffect, useId, useState, type FormEvent } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { ApiError } from '../../api/client';
import { publishStrings } from '../../i18n/managedPublish';
import { useRequiredManaged } from '../../managed/ManagedContext';
import { describeProblem } from '../../managed/managedErrors';
import { setHref } from '../../managed/safeUrl';
import { ProblemCardBody } from '../../managed/ui';
import { cleanShort } from '../../managed/untrusted';
import styles from '../../managed/Managed.module.css';
import { Button } from '../../ui/Button';
import dialog from '../../ui/ConfirmDialog.module.css';

const t = publishStrings.newSet;

/** The control plane's rule for a deployment set name (`SET_NAME_RE`); it stays the authority and checks again. */
export const SET_NAME = /^[a-z0-9][a-z0-9-]{0,62}$/;

/** A refusal the control plane gave (4xx) says nothing was created; no answer, a bad answer or a 5xx leaves it open. */
const isDefinite = (error: unknown) => error instanceof ApiError && error.status < 500;

type Phase = { kind: 'idle' } | { kind: 'creating' } | { kind: 'created'; name: string } | { kind: 'failed'; error: unknown };

/**
 * Creates a deployment set and opens it. The button that opens this is only enabled for a global admin; the control
 * plane checks the role and the name again. A create is never sent twice: it is not retried, and while one is on its way
 * (or has been answered with success) the form is closed to a second submit. The form is mounted only while the dialog
 * is open, so it starts empty each time.
 */
export function NewSetDialog({ isOpen, onClose }: { isOpen: boolean; onClose: () => void }) {
  const [locked, setLocked] = useState(false);
  return (
    <ModalOverlay isOpen={isOpen} isDismissable={!locked} isKeyboardDismissDisabled={locked} onOpenChange={(open) => !open && !locked && onClose()} className={dialog.overlay}>
      <Modal className={dialog.modal}>
        <Dialog role="alertdialog" className={dialog.dialog}>
          <Heading slot="title" className={dialog.title}>
            {t.title}
          </Heading>
          <NewSetForm onClose={onClose} onLocked={setLocked} />
        </Dialog>
      </Modal>
    </ModalOverlay>
  );
}

function NewSetForm({ onClose, onLocked }: { onClose: () => void; onLocked: (locked: boolean) => void }) {
  const session = useRequiredManaged();
  const [name, setName] = useState('');
  const [phase, setPhase] = useState<Phase>({ kind: 'idle' });
  const inputId = useId();
  const hintId = useId();

  const valid = SET_NAME.test(name);
  const locked = phase.kind === 'creating' || phase.kind === 'created';
  useEffect(() => onLocked(locked), [locked, onLocked]);
  // Closing the dialog (or leaving the page) never leaves the overlay believing a request is out.
  useEffect(() => () => onLocked(false), [onLocked]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!valid || locked) return;
    setPhase({ kind: 'creating' });
    try {
      const created = await session.api.createSet(session.csrfToken, name);
      setPhase({ kind: 'created', name: created.name });
      session.assign(setHref(created.name));
    } catch (error) {
      setPhase({ kind: 'failed', error });
    }
  };

  return (
    <form onSubmit={(event) => void submit(event)} className={styles.stack} noValidate>
      <div className={styles.stack}>
        <label htmlFor={inputId}>{t.nameLabel}</label>
        <input
          id={inputId}
          type="text"
          value={name}
          autoFocus
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          maxLength={200}
          aria-invalid={name !== '' && !valid ? true : undefined}
          aria-describedby={hintId}
          readOnly={locked}
          onChange={(event) => setName(event.target.value)}
        />
        <p id={hintId} className={styles.muted}>
          {t.nameHint}
        </p>
      </div>
      <p role="status" aria-live="polite">
        {phase.kind === 'creating' ? t.creating : phase.kind === 'created' ? t.created(cleanShort(phase.name, 63)) : ''}
      </p>
      {phase.kind === 'failed' && (
        <div role="alert" className={styles.problem}>
          <ProblemCardBody problem={describeProblem(phase.error)} />
          {!isDefinite(phase.error) && <p>{t.maybeCreated}</p>}
        </div>
      )}
      <div className={dialog.actions}>
        <Button variant="secondary" onPress={onClose} isDisabled={locked}>
          {t.cancel}
        </Button>
        <Button variant="primary" type="submit" isDisabled={!valid || locked}>
          {t.create}
        </Button>
      </div>
    </form>
  );
}
