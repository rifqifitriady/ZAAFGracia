import { useEffect, useId, useState } from 'react';
import type { ActivityRecord } from '../../api/types';
import { strings } from '../../i18n/strings';
import { useRuntime } from '../../local/Runtime';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';

const t = strings.activity;
const KINDS = ['apply', 'rollback', 'adopt_base', 'apply_refused', 'reauth_failed'];
const STATES = ['active', 'rejected', 'restart_pending', 'unverified', 'unknown', 'inconsistent', 'refused'];

const label = (map: Record<string, string>, key: string) => (Object.hasOwn(map, key) ? map[key]! : key);

function result(record: ActivityRecord): string {
  const state = record.state ? label(strings.apply.states, record.state) : null;
  // A refusal's HTTP status says which kind it was (for example 409 bind mount, 500 write failure).
  const status = typeof record.http_status === 'number' && record.http_status !== 200 ? t.httpStatus(record.http_status) : null;
  const detail = [record.code, status].filter(Boolean).join(', ');
  if (state && detail) return `${state} (${detail})`;
  return state ?? (detail || '—');
}

function event(record: ActivityRecord): string {
  const kind = label(t.kinds, record.kind);
  return record.acknowledge_restart ? `${kind} (${t.writeOnly})` : kind;
}

type Page = { records: ActivityRecord[]; more: boolean };

/** The local audit log of applies, rollbacks and adopts, read-only and newest first. */
export function ActivityPage() {
  const runtime = useRuntime();
  const [kind, setKind] = useState('');
  const [state, setState] = useState('');
  const [page, setPage] = useState<Page | null>(null);
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(false);
  // Bumped by Refresh so the first page loads again with the same filters.
  const [loads, setLoads] = useState(0);
  const kindId = useId();
  const stateId = useId();
  const api = runtime?.api;

  useEffect(() => {
    if (!api) return;
    let current = true;
    api.getActivity({ ...(kind ? { kind } : {}), ...(state ? { state } : {}) }).then(
      (answer) => {
        if (!current) return;
        setPage({ records: answer.records, more: answer.records.length > 0 });
        setError(false);
      },
      () => current && setError(true),
    );
    return () => {
      current = false;
    };
  }, [api, kind, state, loads]);

  if (!api) {
    return (
      <>
        <PageHeader title={t.title} />
        <p className={view.quiet}>{strings.apply.reasons.not_configured}</p>
      </>
    );
  }

  // The API pages by `before` (a seq) and has no "more" marker: an empty page is the end.
  const loadOlder = async () => {
    const last = page?.records.at(-1);
    if (!page || !last) return;
    setLoading(true);
    try {
      const answer = await api.getActivity({ ...(kind ? { kind } : {}), ...(state ? { state } : {}), before: last.seq });
      setPage({ records: [...page.records, ...answer.records], more: answer.records.length > 0 });
      setError(false);
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  };

  const records = page?.records ?? null;
  return (
    <>
      <PageHeader
        title={t.title}
        actions={
          <Button variant="secondary" onPress={() => setLoads((n) => n + 1)}>
            {strings.runtime.refresh}
          </Button>
        }
      />
      <section className={`${card.card} ${view.stack}`} aria-label={t.title}>
        <div className={f.row} role="group" aria-label={t.filters}>
          <div className={f.field}>
            <label className={f.label} htmlFor={kindId}>
              {t.filterKind}
            </label>
            <select id={kindId} className={f.select} value={kind} onChange={(e) => setKind(e.target.value)}>
              <option value="">{t.all}</option>
              {KINDS.map((k) => (
                <option key={k} value={k}>
                  {label(t.kinds, k)}
                </option>
              ))}
            </select>
          </div>
          <div className={f.field}>
            <label className={f.label} htmlFor={stateId}>
              {t.filterState}
            </label>
            <select id={stateId} className={f.select} value={state} onChange={(e) => setState(e.target.value)}>
              <option value="">{t.all}</option>
              {STATES.map((s) => (
                <option key={s} value={s}>
                  {label(strings.apply.states, s)}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div role="alert">{error && <p className={view.quiet}>{t.failed}</p>}</div>
        {records === null && !error && (
          <p role="status" className={view.quiet}>
            {t.loading}
          </p>
        )}
        {records !== null && records.length === 0 && <p className={view.quiet}>{t.empty}</p>}
        {records !== null && records.length > 0 && (
          <div className={view.tableWrap}>
            <table className={view.table}>
              <caption>{t.caption}</caption>
              <thead>
                <tr>
                  <th scope="col">{t.columns.time}</th>
                  <th scope="col">{t.columns.kind}</th>
                  <th scope="col">{t.columns.user}</th>
                  <th scope="col">{t.columns.state}</th>
                  <th scope="col">{t.columns.generation}</th>
                  <th scope="col">{t.columns.duration}</th>
                </tr>
              </thead>
              <tbody>
                {records.map((record) => (
                  <tr key={record.seq}>
                    <th scope="row">{new Date(record.ts_ms).toLocaleString()}</th>
                    <td>{event(record)}</td>
                    <td>{record.user ?? '—'}</td>
                    <td>{result(record)}</td>
                    <td>{`${record.generation_before ?? '—'} → ${record.generation_after ?? '—'}`}</td>
                    <td>{typeof record.duration_ms === 'number' ? t.duration(record.duration_ms) : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {page !== null && page.records.length > 0 && (
          <div className={view.actions}>
            {page.more ? (
              <Button variant="secondary" isDisabled={loading} onPress={() => void loadOlder()}>
                {t.loadOlder}
              </Button>
            ) : (
              <p className={view.quiet}>{t.noOlder}</p>
            )}
          </div>
        )}
      </section>
    </>
  );
}
