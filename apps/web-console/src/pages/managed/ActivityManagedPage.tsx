import { useState, type FormEvent } from 'react';
import { Dialog, Heading, Modal, ModalOverlay } from 'react-aria-components';
import { Link } from 'react-router';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import { useRequiredManaged } from '../../managed/ManagedContext';
import styles from '../../managed/Managed.module.css';
import { revisionPath, rolloutPath, setUrl } from '../../managed/managedPaths';
import type { AuditQuery } from '../../managed/types';
import { CopyValue, LoadMore, ProblemCard, Skeleton, StatusBadge } from '../../managed/ui';
import { cleanShort, cleanText, UntrustedText } from '../../managed/untrusted';
import { usePaged } from '../../managed/usePaged';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { actionLabel, detailEntries, KNOWN_ACTIONS, readAuditPage, RESULTS, type AuditRow } from './auditView';
import { roleName } from './roleLabel';
import { Time } from './Time';

const t = managedStrings.activity;
const PAGE = 50;
const RESULT_TONE = { ok: 'neutral', denied: 'warning', conflict: 'warning', invalid: 'warning', error: 'danger' } as const;

/** Text from the server, or a dash when there is none. */
function Text({ value }: { value: string }) {
  return value === '' ? <>{managedStrings.common.none}</> : <UntrustedText value={value} />;
}

/** Activity in managed mode: the control plane's audit trail, read-only. Inside a set it can widen to all visible sets. */
export function ActivityManagedPage() {
  const session = useRequiredManaged();
  const inSet = session.set !== null;
  const [all, setAll] = useState(!inSet);
  const [filters, setFilters] = useState<{ action: string; actor: string; result: string }>({ action: '', actor: '', result: '' });
  const [draft, setDraft] = useState(filters);
  const [open, setOpen] = useState<AuditRow | null>(null);

  const query: AuditQuery = {
    ...(!all && session.set ? { set_id: session.set.id } : {}),
    ...(filters.action ? { action: filters.action } : {}),
    ...(filters.actor ? { actor: filters.actor } : {}),
    ...(filters.result ? { result: filters.result } : {}),
  };
  const key = `audit:${JSON.stringify(query)}`;
  // Every read here is the user's own (opening, a filter, Refresh, Try again, Load more): no poll mark, no subject.
  const paged = usePaged<AuditRow>(async (before, read) => readAuditPage(await session.api.listAudit({ ...query, before, limit: PAGE }, read)), key, (row) => row.id);

  // A caller with no role anywhere gets 403 forbidden: that is "no access", not an error (spec section 6.3).
  const noAccess = paged.error instanceof ApiError && paged.error.status === 403 && paged.error.code === 'forbidden';
  const setName = (id: string | null) => (id === null ? t.noSet : (session.sets.find((s) => s.id === id)?.name ?? t.unknownSet));

  const submit = (event: FormEvent) => {
    event.preventDefault();
    setFilters({ action: draft.action.trim(), actor: draft.actor.trim(), result: draft.result });
  };

  return (
    <>
      <PageHeader title={t.title} />
      <section className={`${card.card} ${styles.stack}`} aria-label={t.title}>
        <p className={styles.muted}>{t.notInLog}</p>
        {noAccess ? (
          <>
            <p role="status">{t.noAccess}</p>
            <div className={styles.row}>
              <Button variant="quiet" onPress={paged.refresh}>
                {managedStrings.common.refresh}
              </Button>
            </div>
          </>
        ) : (
          <>
            <form className={`${styles.row} ${styles.filters}`} onSubmit={submit} aria-label={t.filters}>
              {inSet && (
                <label>
                  {t.scopeLabel}
                  <select value={all ? 'all' : 'set'} onChange={(event) => setAll(event.target.value === 'all')}>
                    <option value="set">{t.thisSet}</option>
                    <option value="all">{t.allSets}</option>
                  </select>
                </label>
              )}
              <label>
                {t.action}
                <select value={draft.action} onChange={(event) => setDraft({ ...draft, action: event.target.value })}>
                  <option value="">{t.anyAction}</option>
                  {KNOWN_ACTIONS.map((action) => (
                    <option key={action} value={action}>
                      {actionLabel(action)}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                {t.actor}
                <input type="text" maxLength={255} value={draft.actor} onChange={(event) => setDraft({ ...draft, actor: event.target.value })} />
              </label>
              <label>
                {t.result}
                <select value={draft.result} onChange={(event) => setDraft({ ...draft, result: event.target.value })}>
                  <option value="">{t.anyResult}</option>
                  {RESULTS.map((result) => (
                    <option key={result} value={result}>
                      {t.results[result]}
                    </option>
                  ))}
                </select>
              </label>
              <Button type="submit" variant="secondary">
                {t.apply}
              </Button>
              <Button
                variant="quiet"
                onPress={() => {
                  const empty = { action: '', actor: '', result: '' };
                  setDraft(empty);
                  setFilters(empty);
                }}
              >
                {t.clear}
              </Button>
              <Button variant="quiet" onPress={paged.refresh}>
                {managedStrings.common.refresh}
              </Button>
            </form>
            {paged.loading && paged.error === null && <Skeleton label={t.loading} />}
            {paged.error !== null && <ProblemCard error={paged.error} onRetry={paged.refresh} />}
            {paged.stale && paged.updatedAt !== null && (
              <p className={styles.muted}>
                {managedStrings.common.asOf} <Time value={new Date(paged.updatedAt).toISOString()} />
              </p>
            )}
            {!paged.loading && paged.error === null && paged.items.length === 0 && <p role="status">{t.empty}</p>}
            {paged.items.length > 0 && (
              <div className={styles.region} tabIndex={0} role="region" aria-label={t.tableLabel}>
                <table className={styles.table}>
                  <caption className="visually-hidden">{t.tableLabel}</caption>
                  <thead>
                    <tr>
                      <th scope="col">{t.columns.time}</th>
                      <th scope="col">{t.columns.actor}</th>
                      <th scope="col">{t.columns.role}</th>
                      <th scope="col">{t.columns.action}</th>
                      <th scope="col">{t.columns.set}</th>
                      <th scope="col">{t.columns.result}</th>
                      <th scope="col">{t.columns.request}</th>
                      <th scope="col">{t.details}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {paged.items.map((row) => (
                      <tr key={row.id}>
                        <td>
                          <Time value={row.ts} />
                        </td>
                        <td>
                          <Text value={row.actor} />
                        </td>
                        <td>{row.role === null ? managedStrings.common.none : roleName(row.role)}</td>
                        <td>
                          <Text value={actionLabel(row.action)} />
                        </td>
                        <td>
                          <UntrustedText value={setName(row.set_id)} />
                        </td>
                        <td>
                          <StatusBadge tone={Object.hasOwn(RESULT_TONE, row.result) ? RESULT_TONE[row.result as keyof typeof RESULT_TONE] : 'neutral'}>
                            {Object.hasOwn(t.results, row.result) ? t.results[row.result] : <Text value={row.result} />}
                          </StatusBadge>
                        </td>
                        <td>
                          <RequestId value={row.request_id} short />
                        </td>
                        <td>
                          <Button variant="quiet" aria-label={t.openDetails(cleanShort(actionLabel(row.action), 80))} onPress={() => setOpen(row)}>
                            {t.details}
                          </Button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <LoadMore paged={paged} />
          </>
        )}
      </section>
      <ModalOverlay isOpen={open !== null} onOpenChange={(isOpen) => !isOpen && setOpen(null)} isDismissable className={styles.overlay}>
        <Modal className={styles.drawerRight}>
          <Dialog className={styles.drawerBody}>{open && <AuditDetails row={open} setName={setName(open.set_id)} onClose={() => setOpen(null)} />}</Dialog>
        </Modal>
      </ModalOverlay>
    </>
  );
}

/** The request id: copyable, the same id the problem cards show. The copy is the cleaned text, never markup. */
function RequestId({ value, short = false }: { value: string; short?: boolean }) {
  if (value === '') return <>{managedStrings.common.none}</>;
  const clean = cleanText(value);
  return <CopyValue value={clean} shown={short ? [...clean].slice(0, 8).join('') : clean} label={t.columns.request.toLowerCase()} />;
}

function AuditDetails({ row, setName, onClose }: { row: AuditRow; setName: string; onClose: () => void }) {
  const session = useRequiredManaged();
  const entries = detailEntries(row.details);
  const setOfRow = row.set_id === null ? undefined : session.sets.find((s) => s.id === row.set_id);
  const sameSet = session.set !== null && setOfRow?.id === session.set.id;
  // A link to a revision or rollout only when the row's set is known: inside this set it stays in the page, for
  // another set it is a full address (another router base).
  const to = (path: string, shown: string) =>
    sameSet ? <Link to={path}>{shown}</Link> : setOfRow ? <a href={setUrl(setOfRow.name, path)}>{shown}</a> : <code>{shown}</code>;
  return (
    <div className={styles.stack}>
      <Heading slot="title" className={card.cardTitle}>
        {t.drawerTitle}
      </Heading>
      <dl className={view.facts}>
        <div>
          <dt>{t.columns.action}</dt>
          <dd>
            <Text value={actionLabel(row.action)} />
            {actionLabel(row.action) !== row.action && row.action !== '' && (
              <>
                {' '}
                <code>
                  <UntrustedText value={row.action} />
                </code>
              </>
            )}
          </dd>
        </div>
        <div>
          <dt>{t.columns.actor}</dt>
          <dd>
            <Text value={row.actor} />
          </dd>
        </div>
        <div>
          <dt>{t.columns.set}</dt>
          <dd>
            <UntrustedText value={setName} />
          </dd>
        </div>
        <div>
          <dt>{t.columns.time}</dt>
          <dd>
            <Time value={row.ts} />
          </dd>
        </div>
        <div>
          <dt>{t.columns.request}</dt>
          <dd>
            <RequestId value={row.request_id} />
          </dd>
        </div>
      </dl>
      <h3>{t.details}</h3>
      {entries.length === 0 ? (
        <p>{t.noDetails}</p>
      ) : (
        <dl className={view.facts}>
          {entries.map((entry) => (
            <div key={entry.key}>
              <dt>{entry.known ? entry.label : <UntrustedText value={entry.label} />}</dt>
              <dd>
                {entry.value.kind === 'generation' && to(revisionPath(entry.value.generation), String(entry.value.generation))}
                {entry.value.kind === 'rollout' && to(rolloutPath(entry.value.id), entry.value.id)}
                {entry.value.kind === 'text' && <UntrustedText value={entry.value.text} />}
              </dd>
            </div>
          ))}
        </dl>
      )}
      <p className={styles.muted}>{t.masked}</p>
      <Button variant="secondary" onPress={onClose} autoFocus>
        {t.close}
      </Button>
    </div>
  );
}
