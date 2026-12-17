import { useId, useMemo, useState } from 'react';
import { managedStrings } from '../../i18n/managed';
import { useRequiredManaged } from '../../managed/ManagedContext';
import { DisabledWithReason } from '../../managed/DisabledWithReason';
import styles from '../../managed/Managed.module.css';
import card from '../../ui/Card.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { setHref } from '../../managed/safeUrl';
import { UntrustedText } from '../../managed/untrusted';
import { roleLabel } from './roleLabel';

const t = managedStrings.sets;

/** `/`: one row per deployment set the signed-in user can see. A row opens the set's console. */
export function DeploymentSetsPage() {
  const session = useRequiredManaged();
  const [search, setSearch] = useState('');
  const searchId = useId();
  const rows = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return session.sets.filter((s) => !needle || s.name.toLowerCase().includes(needle) || s.id.toLowerCase().includes(needle));
  }, [session.sets, search]);

  const newButton = (
    <DisabledWithReason variant="primary" reason={session.isGlobalAdmin ? t.newNotYet : managedStrings.roles.requiresGlobalAdmin}>
      {t.new}
    </DisabledWithReason>
  );

  return (
    <>
      <PageHeader title={t.title} actions={newButton} />
      {session.sets.length === 0 ? (
        <section className={card.card}>
          <p>{managedStrings.shell.noAccess}</p>
          {session.isGlobalAdmin && <p className={styles.muted}>{t.createFirst}</p>}
        </section>
      ) : (
        <section className={card.card} aria-label={t.title}>
          <div className={styles.row}>
            <label htmlFor={searchId}>{t.search}</label>
            <input id={searchId} type="search" value={search} onChange={(event) => setSearch(event.target.value)} />
          </div>
          <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
            <table className={styles.table}>
              <caption className="visually-hidden">{t.tableLabel}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.columns.name}</th>
                  <th scope="col">{t.columns.id}</th>
                  <th scope="col">{t.columns.role}</th>
                  <th scope="col">{t.columns.generation}</th>
                  <th scope="col">{t.columns.draft}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((set) => (
                  <tr key={set.id}>
                    <th scope="row">
                      <a href={setHref(set.name)}>
                        <UntrustedText value={set.name} />
                      </a>
                    </th>
                    <td className={styles.mono}>{set.id}</td>
                    <td>{roleLabel(session.me, set.id)}</td>
                    <td>{set.generation === 0 ? t.nothingPublished : set.generation}</td>
                    <td>{set.draft_version}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {rows.length === 0 && <p role="status">{t.noMatch}</p>}
          </div>
        </section>
      )}
    </>
  );
}
