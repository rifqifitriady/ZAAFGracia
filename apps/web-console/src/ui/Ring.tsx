import type { ReactNode } from 'react';
import styles from './Ring.module.css';

const RADIUS = 24;
const CIRCUMFERENCE = 2 * Math.PI * RADIUS;

/**
 * A ring for a real ratio (Smart Home), e.g. routes that have a policy out of all routes. The value
 * is always written beside it; the ring itself is decorative. Nothing is drawn when `total` is 0.
 */
export function Ring({ value, total, label, caption }: { value: number; total: number; label: string; caption: ReactNode }) {
  const share = total === 0 ? 0 : Math.min(1, value / total);
  return (
    <div className={styles.ring}>
      <svg viewBox="0 0 64 64" className={styles.svg} aria-hidden="true">
        <circle cx="32" cy="32" r={RADIUS} className={styles.track} />
        {share > 0 && (
          <circle
            cx="32"
            cy="32"
            r={RADIUS}
            className={styles.value}
            strokeDasharray={`${share * CIRCUMFERENCE} ${CIRCUMFERENCE}`}
          />
        )}
      </svg>
      <div className={styles.text}>
        <p className={styles.label}>{label}</p>
        <p className={styles.caption}>{caption}</p>
      </div>
    </div>
  );
}
