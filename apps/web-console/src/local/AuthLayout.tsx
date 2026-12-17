import type { ReactNode } from 'react';
import mark from '../assets/zaaf-gracia-mark-128.png';
import { strings } from '../i18n/strings';
import styles from './AuthPage.module.css';

/** The pages before the console opens: a purple brand panel beside the card that holds the form. */
export function AuthLayout({ children, note = strings.auth.panelNote }: { children: ReactNode; note?: string }) {
  return (
    <main className={styles.page}>
      <div className={styles.frame}>
        <div className={styles.panel}>
          <img src={mark} alt="" width={56} height={56} className={styles.logo} />
          <p className={styles.product}>{strings.product}</p>
          <p className={styles.subtitle}>{strings.productSubtitle}</p>
          <p className={styles.panelNote}>{note}</p>
        </div>
        {children}
      </div>
    </main>
  );
}
