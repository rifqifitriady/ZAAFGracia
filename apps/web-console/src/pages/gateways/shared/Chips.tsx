import { strings } from '../../../i18n/strings';
import styles from './Shared.module.css';

const t = strings.gatewaysMenu.common;

/** Label chips with a "+N" overflow; the hidden labels are named for screen readers and on hover. */
export function Chips({ labels, max = 2 }: { labels: string[]; max?: number }) {
  if (labels.length === 0) return <span className={styles.quiet}>{t.none}</span>;
  const shown = labels.slice(0, max);
  const hidden = labels.slice(max);
  return (
    <span className={styles.chips}>
      {shown.map((label) => (
        <span key={label} className={styles.chip} title={label}>
          {label}
        </span>
      ))}
      {hidden.length > 0 && (
        <span className={styles.more} title={hidden.join(', ')}>
          <span aria-hidden="true">+{hidden.length}</span>
          <span className="visually-hidden">{t.moreLabels(hidden.length, hidden.join(', '))}</span>
        </span>
      )}
    </span>
  );
}
