import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { ClientIp, GatewayConfig } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { useRustIssues } from '../../local/LocalSync';
import { listenersPath } from '../../paths';
import { checkSchema, issuesUnder, unchangedIssues, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { entryLine } from '../../ui/listText';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import { isWholeNumber } from '../routes/routeForm';
import { fromForm, toForm, type ForwardedHeader, type ListenerForm } from './listenerForm';

const t = strings.listeners;

function withClientIp(config: GatewayConfig, listenerId: string, clientIp: ClientIp | null): GatewayConfig {
  const listeners = config.spec.listeners.map((listener) => {
    if (listener.id !== listenerId) return listener;
    const next = { ...listener };
    if (clientIp === null) delete next.client_ip;
    else next.client_ip = clientIp;
    return next;
  });
  return { ...config, spec: { ...config.spec, listeners } };
}

/** Keyed by listener so going straight from one edit URL to another remounts the form. */
export function ListenerEditorPage() {
  const { listenerId } = useParams();
  return <ListenerEditor key={listenerId} />;
}

function ListenerEditor() {
  const { listenerId } = useParams();
  const { draft, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const original = useMemo(
    () => draft.spec.listeners.find((l) => l.id === listenerId),
    // The original is captured once per listener; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [listenerId],
  );
  const [form, setForm] = useState<ListenerForm | null>(() => (original ? toForm(original) : null));
  const trustRef = useRef<HTMLInputElement>(null);
  const maxHopsRef = useRef<HTMLInputElement>(null);
  const blockedSubmit = useBlockedSubmit();
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to={listenersPath} replace />;

  const clientIp = fromForm(form, original);
  const candidateDraft = withClientIp(draft, original.id, clientIp);
  const index = draft.spec.listeners.findIndex((l) => l.id === original.id);
  const pointer = `/spec/listeners/${index}/client_ip`;
  // Editing an existing listener: issues are shown at once, as in the other editors' edit mode.
  const issues =
    index === -1
      ? []
      : issuesUnder([...checkSchema(candidateDraft), ...unchangedIssues(rustIssues, draft, candidateDraft)], pointer);
  const at = (name: string): SchemaIssue[] => issues.filter((i) => i.pointer === `${pointer}/${name}`);
  const proxyIssues: SchemaIssue[] = [
    ...at('trusted_proxies'),
    ...issues.flatMap((issue) => {
      const rest = issue.pointer.slice(`${pointer}/trusted_proxies/`.length);
      if (!issue.pointer.startsWith(`${pointer}/trusted_proxies/`) || !/^\d+$/.test(rest)) return [];
      return [{ ...issue, message: t.lineIssue(entryLine(form.trustedProxies, Number(rest)), issue.message) }];
    }),
  ];
  const badMaxHops = form.trust && !isWholeNumber(form.maxHops);
  const maxHopsIssues: SchemaIssue[] = badMaxHops
    ? [{ code: 'console.invalid_number', pointer: `${pointer}/max_hops`, message: t.maxHopsInvalid }]
    : at('max_hops');
  // The draft was reset while this editor was open, so saving would silently do nothing.
  const gone = index === -1;
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(original));

  const edit = (next: ListenerForm) => {
    setForm(next);
    blockedSubmit.clear();
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (gone) {
      blockedSubmit.block(trustRef.current, t.goneFromDraft);
      return;
    }
    if (badMaxHops) {
      blockedSubmit.block(maxHopsRef.current, t.maxHopsInvalid);
      return;
    }
    dispatch({ type: 'setListenerClientIp', listenerId: original.id, clientIp });
    setSavedTo(listenersPath);
  };

  const describedBy = (help: string, issueList: SchemaIssue[], issuesId: string) =>
    [help, issueList.length > 0 ? issuesId : undefined].filter(Boolean).join(' ');

  return (
    <>
      <PageHeader title={t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        {blockedSubmit.status}
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.bindSettings}</legend>
          <p className={f.help}>{t.restartNote}</p>
          <dl className={f.row}>
            <div className={f.field}>
              <dt className={f.label}>{t.address}</dt>
              <dd className="mono">{original.address}</dd>
            </div>
            <div className={f.field}>
              <dt className={f.label}>{t.protocol}</dt>
              <dd>{original.protocol}</dd>
            </div>
            <div className={f.field}>
              <dt className={f.label}>{t.http2}</dt>
              <dd>{original.http2 ? t.yes : t.no}</dd>
            </div>
            <div className={f.field}>
              <dt className={f.label}>{t.tls}</dt>
              <dd>{original.tls ? t.tlsFiles : t.tlsNone}</dd>
            </div>
          </dl>
        </fieldset>
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.clientIp}</legend>
          <label className={f.checkbox}>
            <input
              ref={trustRef}
              type="checkbox"
              checked={form.trust}
              onChange={(e) => edit({ ...form, trust: e.target.checked })}
            />
            {t.trust}
          </label>
          {form.trust && (
            <>
              <div className={f.field}>
                <label className={f.label} htmlFor="listener-trusted-proxies">
                  {t.trustedProxies}
                </label>
                <textarea
                  id="listener-trusted-proxies"
                  className={`${f.textarea} mono`}
                  rows={4}
                  spellCheck={false}
                  value={form.trustedProxies}
                  aria-invalid={proxyIssues.length > 0}
                  aria-describedby={describedBy('listener-trusted-proxies-help', proxyIssues, 'listener-trusted-proxies-issues')}
                  onChange={(e) => edit({ ...form, trustedProxies: e.target.value })}
                />
                <span id="listener-trusted-proxies-help" className={f.help}>
                  {t.trustedProxiesHelp}
                </span>
                <FieldIssues id="listener-trusted-proxies-issues" issues={proxyIssues} />
              </div>
              <div className={f.row}>
                <div className={f.field}>
                  <label className={f.label} htmlFor="listener-header">
                    {t.header}
                  </label>
                  <select
                    id="listener-header"
                    className={f.select}
                    value={form.header}
                    aria-describedby="listener-header-help"
                    onChange={(e) => edit({ ...form, header: e.target.value as ForwardedHeader })}
                  >
                    <option value="x_forwarded_for">{t.headerName('x_forwarded_for')}</option>
                    <option value="forwarded">{t.headerName('forwarded')}</option>
                  </select>
                  <span id="listener-header-help" className={f.help}>
                    {t.headerHelp}
                  </span>
                </div>
                <div className={f.field}>
                  <label className={f.label} htmlFor="listener-max-hops">
                    {t.maxHops}
                  </label>
                  <input
                    id="listener-max-hops"
                    ref={maxHopsRef}
                    className={f.input}
                    inputMode="numeric"
                    value={form.maxHops}
                    aria-invalid={maxHopsIssues.length > 0}
                    aria-describedby={describedBy('listener-max-hops-help', maxHopsIssues, 'listener-max-hops-issues')}
                    onChange={(e) => edit({ ...form, maxHops: e.target.value })}
                  />
                  <span id="listener-max-hops-help" className={f.help}>
                    {t.maxHopsHelp}
                  </span>
                  <FieldIssues id="listener-max-hops-issues" issues={maxHopsIssues} />
                </div>
              </div>
            </>
          )}
        </fieldset>
        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate(listenersPath)}>
            {t.cancel}
          </Button>
          <Button variant="primary" type="submit">
            {t.save}
          </Button>
        </div>
      </form>
      <UnsavedChangesGuard when={dirty && savedTo === null} />
    </>
  );
}
