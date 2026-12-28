import { useState } from 'react';
import type { GatewayConfig } from '../contract/native-config';
import { publishStrings } from '../i18n/managedPublish';
import { Button } from '../ui/Button';
import card from '../ui/Card.module.css';
import { ConfirmDialog } from '../ui/ConfirmDialog';
import styles from './Managed.module.css';

const t = publishStrings.empty;

/**
 * A set with no draft, or with one the editors cannot open: the user chooses where the draft starts. Choosing does not
 * write anything by itself; the first autosave does, with the draft version the page read. It is drawn in the page area,
 * so the header, the set switcher and the read-only pages stay where they are. Replacing a draft that exists is asked
 * about first, and the question says the old draft is not kept.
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
  const [pending, setPending] = useState<GatewayConfig | null>(null);
  const choose = (config: GatewayConfig) => (reason === 'shape' ? setPending(config) : onStart(config));
  return (
    <section className={`${card.card} ${styles.stack}`} aria-labelledby="empty-draft-title">
      <h2 id="empty-draft-title" className={card.cardTitle}>
        {reason === 'empty' ? t.title : t.shapeTitle}
      </h2>
      <p>{publishStrings.draft.notEditable(reason)}</p>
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
    </section>
  );
}
