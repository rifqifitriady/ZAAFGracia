import { useEffect, useRef, useState } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { publishStrings } from '../i18n/managedPublish';
import { AuthLayout } from '../local/AuthLayout';
import authStyles from '../local/AuthPage.module.css';
import { Button } from '../ui/Button';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import styles from './Managed.module.css';

const t = publishStrings.empty;

/**
 * A set with no draft, or with one the editors cannot open: the user chooses where the draft starts. Choosing does not
 * write anything by itself; the first autosave does, with the draft version the page read.
 */
export function EmptyDraftPage({
  reason,
  example,
  revision,
  generation,
  onStart,
}: {
  reason: 'empty' | 'shape';
  example: GatewayConfig;
  /** The current revision as a configuration the editors can open; null when there is none. */
  revision: GatewayConfig | null;
  generation: number;
  onStart: (config: GatewayConfig) => void;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const [pending, setPending] = useState<GatewayConfig | null>(null);
  useEffect(() => heading.current?.focus(), []);
  const choose = (config: GatewayConfig) => (reason === 'shape' ? setPending(config) : onStart(config));
  return (
    <AuthLayout note="">
      <div className={authStyles.card} role="region" aria-labelledby="empty-draft-title">
        <h1 id="empty-draft-title" ref={heading} tabIndex={-1} className={authStyles.title}>
          {reason === 'empty' ? t.title : t.shapeTitle}
        </h1>
        <p className={authStyles.intro}>{publishStrings.draft.notEditable(reason)}</p>
        <p className={styles.muted}>{reason === 'empty' ? t.body : t.shapeBody}</p>
        <div className={styles.actions}>
          <Button variant="primary" onPress={() => choose(structuredClone(example))}>
            {t.fromExample}
          </Button>
          {revision && (
            <Button variant="secondary" onPress={() => choose(structuredClone(revision))}>
              {t.fromRevision(generation)}
            </Button>
          )}
        </div>
      </div>
      <ConfirmDialog
        isOpen={pending !== null}
        title={t.replaceTitle}
        body={t.replaceBody}
        confirmLabel={t.replace}
        cancelLabel={t.cancel}
        tone="danger"
        onConfirm={() => {
          if (pending) onStart(pending);
          setPending(null);
        }}
        onCancel={() => setPending(null)}
      />
    </AuthLayout>
  );
}
