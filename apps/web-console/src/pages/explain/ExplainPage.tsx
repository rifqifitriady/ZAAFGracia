import { CircleCheck } from 'lucide-react';
import { useId, useRef, useState, type FormEvent } from 'react';
import { Link } from 'react-router';
import { ApiError, endsSession } from '../../api/client';
import type { ExplainHeader, ExplainOperations, ExplainRequest, ExplainResponse } from '../../api/types';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { useLocalSync } from '../../local/LocalSync';
import { routePath } from '../../paths';
import { Badge } from '../../ui/Badge';
import { Button } from '../../ui/Button';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import styles from './ExplainPage.module.css';

const t = strings.explain;
const METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'] as const;

type Outcome =
  | { kind: 'idle' }
  | { kind: 'running' }
  | { kind: 'done'; result: ExplainResponse }
  | { kind: 'error'; message: string };

/** "Name: Value" lines to headers; returns the first bad line instead when one does not parse. */
export function parseHeaderLines(text: string): ExplainHeader[] | { badLine: string } {
  const headers: ExplainHeader[] = [];
  for (const raw of text.split('\n')) {
    const line = raw.trim();
    if (line === '') continue;
    const colon = line.indexOf(':');
    if (colon <= 0) return { badLine: line };
    headers.push({ name: line.slice(0, colon).trim(), value: line.slice(colon + 1).trim() });
  }
  return headers;
}

function failureMessage(error: unknown): string {
  if (error instanceof ApiError && Array.isArray(error.body.errors) && error.body.errors.length > 0) {
    return (error.body.errors as Array<{ message?: string }>).map((e) => e.message ?? '').join(' ');
  }
  return error instanceof Error ? error.message : String(error);
}

export function ExplainPage() {
  const local = useLocalSync();
  const { draft } = useDraft();
  const [method, setMethod] = useState<string>('GET');
  const [host, setHost] = useState(() => draft.spec.routes[0]?.hostnames[0] ?? '');
  const [path, setPath] = useState('/');
  const [headerText, setHeaderText] = useState('');
  const [listener, setListener] = useState('');
  const [outcome, setOutcome] = useState<Outcome>({ kind: 'idle' });
  const headersRef = useRef<HTMLTextAreaElement>(null);
  const resultId = useId();

  if (!local) {
    return (
      <>
        <PageHeader title={t.title} />
        <p className={styles.intro}>{t.requiresLocal}</p>
      </>
    );
  }

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const headers = parseHeaderLines(headerText);
    if ('badLine' in headers) {
      setOutcome({ kind: 'error', message: t.invalidHeader(headers.badLine) });
      headersRef.current?.focus();
      return;
    }
    const request: ExplainRequest = { host, method, path, headers, ...(listener ? { listener } : {}) };
    setOutcome({ kind: 'running' });
    try {
      setOutcome({ kind: 'done', result: await local.explain(request) });
    } catch (error) {
      // A lost session is handled by sign-in; the form is kept for after it.
      setOutcome(endsSession(error) ? { kind: 'idle' } : { kind: 'error', message: failureMessage(error) });
    }
  };

  return (
    <>
      <PageHeader title={t.title} />
      <p className={styles.intro}>{t.intro}</p>
      <div className={styles.layout}>
        <div className={styles.formColumn}>
          <form className={f.form} onSubmit={onSubmit} noValidate>
            <fieldset className={f.fieldset}>
              <legend className="visually-hidden">{t.title}</legend>
              <div className={f.row}>
                <div className={f.field}>
                  <label className={f.label} htmlFor="explain-method">
                    {t.method}
                  </label>
                  <select id="explain-method" className={f.select} value={method} onChange={(e) => setMethod(e.target.value)}>
                    {METHODS.map((m) => (
                      <option key={m}>{m}</option>
                    ))}
                  </select>
                </div>
                <div className={f.field}>
                  <label className={f.label} htmlFor="explain-host">
                    {t.host}
                  </label>
                  <input id="explain-host" className={f.input} value={host} onChange={(e) => setHost(e.target.value)} />
                </div>
                <div className={f.field}>
                  <label className={f.label} htmlFor="explain-listener">
                    {t.listener}
                  </label>
                  <select
                    id="explain-listener"
                    className={f.select}
                    value={listener}
                    onChange={(e) => setListener(e.target.value)}
                  >
                    <option value="">{t.anyListener}</option>
                    {draft.spec.listeners.map((l) => (
                      <option key={l.id} value={l.id}>
                        {l.id}
                      </option>
                    ))}
                  </select>
                </div>
              </div>
              <div className={f.field}>
                <label className={f.label} htmlFor="explain-path">
                  {t.path}
                </label>
                <input
                  id="explain-path"
                  className={`${f.input} mono`}
                  value={path}
                  aria-describedby="explain-path-help"
                  onChange={(e) => setPath(e.target.value)}
                />
                <span id="explain-path-help" className={f.help}>
                  {t.pathHelp}
                </span>
              </div>
              <div className={f.field}>
                <label className={f.label} htmlFor="explain-headers">
                  {t.headers}
                </label>
                <textarea
                  id="explain-headers"
                  ref={headersRef}
                  className={`${f.textarea} mono`}
                  value={headerText}
                  aria-describedby="explain-headers-help"
                  onChange={(e) => setHeaderText(e.target.value)}
                />
                <span id="explain-headers-help" className={f.help}>
                  {t.headersHelp}
                </span>
              </div>
            </fieldset>
            <div>
              <Button type="submit" variant="primary" isDisabled={outcome.kind === 'running'}>
                {outcome.kind === 'running' ? t.running : t.submit}
              </Button>
            </div>
          </form>

          {outcome.kind === 'error' && (
            <p role="alert" className={styles.formError}>
              {outcome.message}
            </p>
          )}
        </div>
        <div aria-live="polite" className={styles.answer}>
          {outcome.kind === 'done' ? (
            // A result describes one saved version; once the draft moves on it is not shown.
            outcome.result.version === local.serverVersion && local.saveStatus === 'saved' ? (
              <ExplainResult id={resultId} result={outcome.result} />
            ) : (
              <p className={styles.waiting}>{t.stale}</p>
            )
          ) : (
            <p className={styles.waiting}>{t.waiting}</p>
          )}
        </div>
      </div>
    </>
  );
}

/** `set a: 1; add b: 2; remove c`, set first, then add, then remove. */
function describeOperations(operations: ExplainOperations): string {
  const parts = [
    ...operations.set.map((h) => `set ${h.name}: ${h.value}`),
    ...operations.add.map((h) => `add ${h.name}: ${h.value}`),
    ...operations.remove.map((name) => `remove ${name}`),
  ];
  return parts.length === 0 ? t.noChanges : parts.join('; ');
}

function ExplainResult({ id, result }: { id: string; result: ExplainResponse }) {
  return (
    <section className={styles.result} aria-labelledby={id}>
      <h2 id={id}>{t.resultHeading}</h2>
      <p className={styles.resultNote}>
        {t.noTraffic} {t.forVersion(result.version)}.
      </p>
      {!result.valid ? (
        <>
          <p className={styles.resultError}>{t.invalidDraft}</p>
          <ul>
            {result.errors.map((e, index) => (
              <li key={`${index}-${e.pointer}-${e.code}`}>
                <code>{e.pointer || strings.validation.documentLevel}</code> {e.message}
              </li>
            ))}
          </ul>
        </>
      ) : !result.matched || !result.route_id ? (
        <p>{t.noMatch}</p>
      ) : (
        <>
          <p>
            <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
              {t.matched}
            </Badge>
          </p>
          <dl className={styles.facts}>
            <dt>{t.route}</dt>
            <dd>
              <Link to={routePath(result.route_id)}>{result.route_id}</Link>
            </dd>
            <dt>{t.listenerResult}</dt>
            <dd>{result.listener_id}</dd>
            <dt>{t.policies}</dt>
            <dd>{result.policy_ids && result.policy_ids.length > 0 ? result.policy_ids.join(', ') : t.noPolicies}</dd>
            {result.cors_preflight && (
              <>
                <dt>{t.corsPreflight}</dt>
                <dd>
                  {result.cors_preflight.status === 204
                    ? t.preflightAllowed
                    : t.preflightDenied(result.cors_preflight.reason)}
                </dd>
              </>
            )}
            {result.rewrite && (
              <>
                <dt>{t.upstreamTarget}</dt>
                <dd className="mono">
                  {result.rewrite.original_target === result.rewrite.effective_target
                    ? t.unchanged(result.rewrite.original_target)
                    : `${result.rewrite.original_target} → ${result.rewrite.effective_target}`}
                </dd>
                {result.rewrite.effective_host !== null && (
                  <>
                    <dt>{t.upstreamHost}</dt>
                    <dd className="mono">{result.rewrite.effective_host}</dd>
                  </>
                )}
                {result.rewrite.request_headers && (
                  <>
                    <dt>{t.requestHeaderChanges}</dt>
                    <dd className="mono">{describeOperations(result.rewrite.request_headers)}</dd>
                  </>
                )}
                {result.rewrite.response_headers && (
                  <>
                    <dt>{t.responseHeaderChanges}</dt>
                    <dd className="mono">{describeOperations(result.rewrite.response_headers)}</dd>
                  </>
                )}
              </>
            )}
            <dt>{t.upstreams}</dt>
            <dd>
              {(result.action?.backend_refs ?? [])
                .map((ref) => `${ref.backend_id} (${t.weight(ref.weight)})`)
                .join(', ')}
            </dd>
          </dl>
        </>
      )}
    </section>
  );
}
