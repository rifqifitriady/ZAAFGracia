import { Search } from 'lucide-react';
import { strings } from '../i18n/strings';
import styles from './FindInDraft.module.css';

/** Holds the find field's place, with the same look, while its chunk loads. Not interactive. */
export function FindPlaceholder() {
  return (
    <div className={styles.field} aria-hidden="true">
      <span className={`${styles.input} ${styles.placeholder}`}>{strings.shell.find}</span>
      <Search className={styles.icon} />
    </div>
  );
}
