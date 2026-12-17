import { useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { useRequiredManaged } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { isRecord } from '../../managed/shape';
import { UntrustedText } from '../../managed/untrusted';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { roleName } from './roleLabel';

const t = managedStrings.access;

/** Settings › My access: who you are and what you may do, read-only (D15: the console edits no roles). */
export function MyAccessPage() {
  const session = useRequiredManaged();
  const [state, setState] = useState<'idle' | 'busy' | 'done'>('idle');
  const { me } = session;
  // The answer of `/me` is the server's: a list that is not a list shows as "no role", never as a failure of the page.
  const setRoles = Array.isArray(me.set_roles) ? me.set_roles.filter(isRecord) : [];
  const refresh = async () => {
    setState('busy');
    try {
      // The user's own read: no poll mark.
      await session.refreshAccess();
    } finally {
      setState('done');
    }
  };
  return (
    <>
      <PageHeader title={t.title} />
      <section className={`${card.card} ${styles.stack}`} aria-label={t.identity}>
        <p className={styles.muted}>{t.intro}</p>
        <dl className={view.facts}>
          <div>
            <dt>{t.display}</dt>
            <dd>
              <UntrustedText value={session.display} />
            </dd>
          </div>
          <div>
            <dt>{t.subject}</dt>
            <dd>
              <UntrustedText value={me.subject} code />
            </dd>
          </div>
          <div>
            <dt>{t.issuer}</dt>
            <dd>
              <UntrustedText value={me.issuer} code />
            </dd>
          </div>
          <div>
            <dt>{t.globalRole}</dt>
            <dd>{me.global_role ? roleName(me.global_role) : t.none}</dd>
          </div>
        </dl>
        <h2 className={card.cardTitle}>{t.setRoles}</h2>
        {setRoles.length === 0 ? (
          <p>{t.noRoles}</p>
        ) : (
          <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableLabel}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.set}</th>
                  <th scope="col">{t.role}</th>
                </tr>
              </thead>
              <tbody>
                {setRoles.map((entry, index) => (
                  <tr key={index}>
                    <th scope="row">
                      <UntrustedText value={entry.name} />
                    </th>
                    <td>{entry.role ? roleName(entry.role) : managedStrings.roles.none}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <div className={styles.row}>
          <Button variant="secondary" isDisabled={state === 'busy'} onPress={() => void refresh()}>
            {state === 'busy' ? t.refreshing : t.refresh}
          </Button>
          <span role="status">{state === 'done' ? (session.accessError ? t.refreshFailed : t.refreshed) : ''}</span>
        </div>
      </section>
    </>
  );
}
