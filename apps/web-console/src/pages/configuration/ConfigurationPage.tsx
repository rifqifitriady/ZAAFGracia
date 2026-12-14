import { useEffect, useRef, useState } from 'react';
import { Tab, TabList, TabPanel, Tabs } from 'react-aria-components';
import { useNavigate } from 'react-router';
import { ApiError } from '../../api/client';
import type { ActivityRecord, ApplyResult, DiffChange, DiffResponse, HistoryEntry, HistoryResponse } from '../../api/types';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { applyBlockedReason, applyReasonText as reasonText } from '../../local/applyReadiness';
import { useLocalSync, type LocalSync } from '../../local/LocalSync';
import { useRuntime, useRuntimePolling, type Runtime } from '../../local/Runtime';
import { useLocalSession } from '../../local/session';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { ApplyDialog } from './ApplyDialog';
import { ApplyResultCard, ApplyUnresolvedCard } from './ApplyResultCard';

const t = strings.configuration;
const a = strings.apply;
const o = strings.applyOutcome;
const GROUPS = ['routes', 'backends', 'policies'] as const;

function group(pointer: string): string {
  const section = pointer.split('/')[2] ?? '';
  return (GROUPS as readonly string[]).includes(section) ? section : 'other';
}

function show(value: unknown): string {
  if (value === undefined) return '—';
  const text = JSON.stringify(value);
  return text.length > 200 ? `${text.slice(0, 199)}…` : text;
}

type Loaded<T> = { state: 'loading' } | { state: 'ready'; value: T } | { state: 'failed' } | { state: 'notConfigured' };

const isNotConfigured = (error: unknown) => error instanceof ApiError && error.code === 'apply_not_configured';

/**
 * Who applied each revision and how it ended, from the audit log (history entries carry neither): the
 * newest apply, rollback or adopt that wrote that sha. A refusal wrote nothing and is skipped.
 */
function authorsBySha(records: ActivityRecord[]): Map<string, ActivityRecord> {
  const bySha = new Map<string, ActivityRecord>();
  for (const record of records) {
    if (!record.sha_after || bySha.has(record.sha_after)) continue;
    const wrote =
      record.kind === 'adopt_base' ||
      ((record.kind === 'apply' || record.kind === 'rollback') && record.phase === 'finished' && record.state !== 'refused');
    if (wrote) bySha.set(record.sha_after, record);
  }
  return bySha;
}

function historyResult(record: ActivityRecord | undefined): string {
  if (!record) return '—';
  if (record.kind === 'adopt_base') return t.adopted;
  return record.state && Object.hasOwn(a.states, record.state) ? a.states[record.state]! : (record.state ?? '—');
}

type Outcome =
  | { type: 'result'; result: ApplyResult }
  // The dialog was left while the outcome was unknown; the page keeps the id and can look it up again.
  | { type: 'unresolved'; kind: 'apply' | 'rollback'; operationId: string; note: string | null; checking: boolean };

type DialogState = { kind: 'apply'; diff: DiffResponse } | { kind: 'rollback'; entry: HistoryEntry; appliedSeq: number };

/** Review & apply, and History: the only place that changes the live gateway (local mode, U3). */
export function ConfigurationPage() {
  const local = useLocalSync();
  const runtime = useRuntime();
  useRuntimePolling();
  if (!local || !runtime) {
    return (
      <>
        <PageHeader title={t.title} />
        <p className={view.quiet}>{a.reasons.not_configured}</p>
      </>
    );
  }
  return <Configuration local={local} runtime={runtime} />;
}

function Configuration({ local, runtime }: { local: LocalSync; runtime: Runtime }) {
  const session = useLocalSession();
  const navigate = useNavigate();
  const { dirty } = useDraft();
  const { api } = runtime;
  const [diff, setDiff] = useState<Loaded<DiffResponse>>({ state: 'loading' });
  const [history, setHistory] = useState<Loaded<HistoryResponse>>({ state: 'loading' });
  const [authors, setAuthors] = useState<Map<string, ActivityRecord>>(() => new Map());
  const [dialog, setDialog] = useState<DialogState | null>(null);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  // Bumped when a new outcome is shown, so focus moves to it once the dialog is gone.
  const [shown, setShown] = useState(0);
  const outcomeRef = useRef<HTMLElement>(null);
  // Bumped after an operation so the diff and history load again.
  const [loads, setLoads] = useState(0);
  const appliedSeq = runtime.response?.runtime?.applied?.seq ?? null;
  // Without --admin-socket there is no history (the server answers 409 apply_not_configured): the
  // runtime answer says so, and before it arrives, what the console reported at start.
  const configured = runtime.response
    ? runtime.response.runtime !== null
    : session?.context.capabilities.apply.reason !== 'not_configured';
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    let current = true;
    api.getDiff().then(
      (value) => current && setDiff({ state: 'ready', value }),
      () => current && setDiff({ state: 'failed' }),
    );
    return () => {
      current = false;
    };
  }, [api, local.serverVersion, appliedSeq, loads]);

  useEffect(() => {
    if (!configured) return;
    let current = true;
    api.getHistory().then(
      (value) => current && setHistory({ state: 'ready', value }),
      (error: unknown) => current && setHistory({ state: isNotConfigured(error) ? 'notConfigured' : 'failed' }),
    );
    // The user and result columns; without them the columns show "—".
    api.getActivity({ limit: 200 }).then(
      (answer) => current && setAuthors(authorsBySha(answer.records)),
      () => undefined,
    );
    return () => {
      current = false;
    };
  }, [api, configured, appliedSeq, loads]);
  const historyView: Loaded<HistoryResponse> = configured ? history : { state: 'notConfigured' };

  useEffect(() => {
    // After the dialog unmounts; React Aria then leaves focus where it was put.
    if (shown > 0) outcomeRef.current?.focus();
  }, [shown]);

  const capability = runtime.response?.apply ?? session?.context.capabilities.apply ?? null;
  const reviewed = diff.state === 'ready' && diff.value.version === local.serverVersion ? diff.value : null;
  const blocked = applyBlockedReason(capability, local, dirty);
  const applyReason =
    blocked !== null ? reasonText(blocked) : reviewed !== null ? null : diff.state === 'failed' ? t.diffFailed : t.diffLoading;
  const rollbackReason = capability?.enabled ? null : reasonText(capability?.reason ?? 'not_configured');

  const changes = diff.state === 'ready' ? diff.value.changes : [];
  const restartPointers = (diff.state === 'ready' ? (diff.value.restart_required ?? []) : []).map((p) => p.pointer);
  const needsRestart = (pointer: string) => restartPointers.some((p) => pointer === p || pointer.startsWith(`${p}/`));
  const grouped = new Map<string, DiffChange[]>();
  for (const change of changes) grouped.set(group(change.pointer), [...(grouped.get(group(change.pointer)) ?? []), change]);

  /** Shows the outcome first, then loads the server's base, diff, history and runtime again. */
  const settle = async (next: Outcome) => {
    setDialog(null);
    setOutcome(next);
    setShown((n) => n + 1);
    try {
      // The server decides the applied base whatever the state; the draft and its version are kept.
      await runtime.rebaseFromServer();
    } catch {
      // The diff below still loads; the base catches up with the next successful load.
    }
    setLoads((n) => n + 1);
    // A poll that started before the write may still be running; wait for it and ask again.
    await runtime.refresh({ fresh: true });
  };

  const checkAgain = async (current: Extract<Outcome, { type: 'unresolved' }>) => {
    setOutcome({ ...current, checking: true, note: null });
    let result: ApplyResult;
    try {
      result = await api.getApplyOperation(current.operationId);
    } catch (error) {
      if (!mounted.current) return;
      // Every outcome of the look-up is said: still running, no record, or no answer again.
      const note =
        error instanceof ApiError && error.status === 409
          ? o.stillRunning
          : error instanceof ApiError && error.status === 404
            ? `${o.noRecord} ${o.retrySafe}`
            : o.stillNoAnswer;
      setOutcome({ ...current, checking: false, note });
      return;
    }
    if (mounted.current) await settle({ type: 'result', result });
  };

  const retryDiff = () => {
    setDiff({ state: 'loading' });
    setLoads((n) => n + 1);
  };

  return (
    <>
      <PageHeader title={t.title} />
      <div className={view.stack}>
        {outcome?.type === 'result' && (
          <ApplyResultCard
            ref={outcomeRef}
            result={outcome.result}
            // A rebuilt result names no revision to restore; applied.json does while inconsistent.
            restoreFallback={
              runtime.response?.runtime?.applied?.status === 'inconsistent' ? runtime.response.runtime.applied.history_id : null
            }
            onCheckStatus={() => navigate('/gateways')}
          />
        )}
        {outcome?.type === 'unresolved' && (
          <ApplyUnresolvedCard
            ref={outcomeRef}
            kind={outcome.kind}
            operationId={outcome.operationId}
            note={outcome.note}
            checking={outcome.checking}
            onCheckAgain={() => void checkAgain(outcome)}
          />
        )}
        <Tabs>
          <TabList aria-label={t.tabs} className={view.tabList}>
            <Tab id="review" className={view.tab}>
              {t.reviewTab}
            </Tab>
            <Tab id="history" className={view.tab}>
              {t.historyTab}
            </Tab>
          </TabList>
          <TabPanel id="review" className={view.tabPanel}>
            <section className={`${card.card} ${view.stack}`} aria-labelledby="review-title">
              <div className={card.cardHeader}>
                <h2 id="review-title" className={card.cardTitle}>
                  {diff.state === 'loading'
                    ? t.diffLoading
                    : diff.state === 'failed'
                      ? t.diffFailed
                      : changes.length === 0
                        ? t.noChanges
                        : t.changes(changes.length)}
                </h2>
                <div className={view.actions}>
                  {diff.state === 'failed' && (
                    <Button variant="secondary" onPress={retryDiff}>
                      {t.retryDiff}
                    </Button>
                  )}
                  <Button
                    variant={applyReason === null ? 'primary' : 'secondary'}
                    isDisabled={applyReason !== null}
                    aria-describedby={applyReason !== null ? 'review-apply-reason' : undefined}
                    onPress={() => reviewed && setDialog({ kind: 'apply', diff: reviewed })}
                  >
                    {strings.actions.apply}
                  </Button>
                  {applyReason !== null && (
                    <span id="review-apply-reason" className={view.quiet}>
                      {applyReason}
                    </span>
                  )}
                </div>
              </div>
              {restartPointers.length > 0 && <p className={f.note}>{a.restartNotice}</p>}
              {[...GROUPS, 'other'].map((name) => {
                const items = grouped.get(name);
                if (!items) return null;
                return (
                  <div key={name} className={view.tableWrap}>
                    <table className={view.table}>
                      <caption>{t.groups[name]}</caption>
                      <thead>
                        <tr>
                          <th scope="col">{t.pointer}</th>
                          <th scope="col">{t.before}</th>
                          <th scope="col">{t.after}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {items.map((change) => (
                          <tr key={`${change.op}-${change.pointer}`}>
                            <th scope="row">
                              <code>{change.pointer}</code>{' '}
                              {needsRestart(change.pointer) && <Badge tone="warning">{t.needsRestart}</Badge>}
                            </th>
                            <td className={view.value}>{show(change.before)}</td>
                            <td className={view.value}>{show(change.after)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                );
              })}
            </section>
          </TabPanel>
          <TabPanel id="history" className={view.tabPanel}>
            <section className={`${card.card} ${view.stack}`} aria-label={t.historyTab}>
              {historyView.state === 'notConfigured' && (
                <>
                  <p className={view.quiet}>{a.reasons.not_configured}</p>
                  <p className={view.quiet}>{a.errors.apply_not_configured}</p>
                </>
              )}
              {historyView.state === 'failed' && <p className={view.quiet}>{t.historyFailed}</p>}
              {historyView.state === 'ready' && historyView.value.entries.length === 0 && (
                <p className={view.quiet}>{t.historyEmpty}</p>
              )}
              {historyView.state === 'ready' && historyView.value.entries.length > 0 && (
                <>
                  {rollbackReason !== null && (
                    <p id="rollback-reason" className={view.quiet}>
                      {rollbackReason}
                    </p>
                  )}
                  <div className={view.tableWrap}>
                    <table className={view.table}>
                      <caption>{t.historyCaption}</caption>
                      <thead>
                        <tr>
                          <th scope="col">{t.columns.saved}</th>
                          <th scope="col">{t.columns.sha}</th>
                          <th scope="col">{t.columns.user}</th>
                          <th scope="col">{t.columns.result}</th>
                          <th scope="col">{t.columns.current}</th>
                          <th scope="col">{t.columns.action}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {historyView.value.entries.map((entry) => (
                          <tr key={entry.history_id}>
                            <th scope="row">{new Date(entry.saved_at_ms).toLocaleString()}</th>
                            <td>
                              <code>{entry.sha256.slice(0, 12)}</code>
                            </td>
                            <td>{authors.get(entry.sha256)?.user ?? '—'}</td>
                            <td>{historyResult(authors.get(entry.sha256))}</td>
                            <td>{entry.current ? <Badge tone="success">{t.current}</Badge> : null}</td>
                            <td>
                              {!entry.current && (
                                <Button
                                  variant="secondary"
                                  isDisabled={rollbackReason !== null}
                                  aria-describedby={rollbackReason !== null ? 'rollback-reason' : undefined}
                                  aria-label={`${t.rollBack} ${new Date(entry.saved_at_ms).toLocaleString()}`}
                                  onPress={() =>
                                    setDialog({ kind: 'rollback', entry, appliedSeq: historyView.value.applied_seq })
                                  }
                                >
                                  {t.rollBack}
                                </Button>
                              )}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </section>
          </TabPanel>
        </Tabs>
      </div>
      {dialog?.kind === 'apply' && (
        <ApplyDialog
          isOpen
          title={a.dialogTitle}
          body={a.dialogBody(dialog.diff.changes.length)}
          confirmLabel={a.confirm}
          restartPointers={(dialog.diff.restart_required ?? []).map((p) => p.pointer)}
          // The version the changes were reviewed for: a newer save is refused (412), never applied unseen.
          run={(id, options) => api.apply(dialog.diff.version, id, options)}
          recover={(id) => api.getApplyOperation(id)}
          onDone={(result) => void settle({ type: 'result', result })}
          onCancel={() => setDialog(null)}
          onUnresolved={(operationId) =>
            void settle({ type: 'unresolved', kind: 'apply', operationId, note: null, checking: false })
          }
        />
      )}
      {dialog?.kind === 'rollback' && (
        <ApplyDialog
          isOpen
          kind="rollback"
          title={o.rollbackTitle}
          body={o.rollbackBody(new Date(dialog.entry.saved_at_ms).toLocaleString(), dialog.entry.sha256.slice(0, 12))}
          confirmLabel={a.rollbackConfirm}
          restartPointers={[]}
          run={(id, options) => api.rollback(dialog.entry.history_id, dialog.appliedSeq, id, options)}
          recover={(id) => api.getApplyOperation(id)}
          onDone={(result) => void settle({ type: 'result', result })}
          onCancel={() => setDialog(null)}
          onUnresolved={(operationId) =>
            void settle({ type: 'unresolved', kind: 'rollback', operationId, note: null, checking: false })
          }
        />
      )}
    </>
  );
}
