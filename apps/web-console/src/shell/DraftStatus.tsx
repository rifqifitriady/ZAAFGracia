import { CircleCheck, TriangleAlert } from 'lucide-react';
import { strings } from '../i18n/strings';
import type { LocalSync, SaveStatus } from '../local/LocalSync';
import { Badge, type BadgeTone } from '../ui/Badge';
import styles from './Header.module.css';

const saveTone: Record<SaveStatus, BadgeTone> = {
  saved: 'success',
  pending: 'neutral',
  saving: 'neutral',
  error: 'danger',
  conflict: 'danger',
};

export function SaveState({ local }: { local: LocalSync }) {
  return (
    <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.statusLabel}>{strings.sync.statusLabel}:</span>{' '}
      <Badge tone={saveTone[local.saveStatus]}>{strings.sync[local.saveStatus]}</Badge>
    </div>
  );
}

export function ValidationState({ local }: { local: LocalSync }) {
  const { validation, validationIsCurrent } = local;
  let badge = <Badge tone="neutral">{strings.validation.notRun}</Badge>;
  if (validation.state === 'running') badge = <Badge tone="neutral">{strings.validation.running}</Badge>;
  if (validation.state === 'failed') badge = <Badge tone="danger">{strings.validation.failed(validation.message)}</Badge>;
  if (validation.state === 'done' && validationIsCurrent) {
    const count = validation.result.errors.length;
    badge = validation.result.valid ? (
      <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
        {strings.validation.ok}
      </Badge>
    ) : (
      <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
        {strings.validation.errors(count)}
      </Badge>
    );
  }
  return (
    <div className={styles.status} role="status" aria-live="polite" aria-atomic="true">
      <span className={styles.statusLabel}>{strings.validation.label}:</span> {badge}
    </div>
  );
}
