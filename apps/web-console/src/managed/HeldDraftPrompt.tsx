import { useEffect, useMemo, useRef } from 'react';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { Button } from '../ui/Button';
import type { HeldDraft } from './heldDraft';
import { pointerDiff } from './pointerDiff';
import styles from './Managed.module.css';

const t = publishStrings.held;

/**
 * Shown after sign-in, before the editors mount, when this tab kept edits the session ended on. The choice has to
 * come first because the editors start from one draft or the other.
 */
export function HeldDraftPrompt({
  held,
  serverDocument,
  onRestore,
  onDiscard,
}: {
  held: HeldDraft;
  /** The draft the control plane holds now, or null when the set has none. */
  serverDocument: unknown;
  onRestore: () => void;
  onDiscard: () => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  const changes = useMemo(() => (serverDocument === null ? 0 : pointerDiff(serverDocument, held.draft).length), [serverDocument, held.draft]);
  const when = new Date(held.savedAt).toLocaleString();
  return (
    <AuthLayout note="">
      <div className={authStyles.card} role="region" aria-labelledby="held-title">
        <h1 id="held-title" ref={heading} tabIndex={-1} className={authStyles.title}>
          {t.title}
        </h1>
        <p className={authStyles.intro}>{t.body(changes, when, serverDocument === null)}</p>
        <p className={styles.muted}>{t.note}</p>
        <div className={styles.actions}>
          <Button variant="primary" onPress={onRestore}>
            {t.restore}
          </Button>
          <Button variant="secondary" onPress={onDiscard}>
            {t.discard}
          </Button>
        </div>
      </div>
    </AuthLayout>
  );
}
