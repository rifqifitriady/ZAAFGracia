import { Plus, Trash2 } from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { Backend, GatewayConfig } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { useRustIssues } from '../../local/LocalSync';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { isReservedId } from '../../paths';
import { isWholeNumber } from '../routes/routeForm';
import { checkSchema, issuesUnder, unchangedIssues, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';

const t = strings.upstreams;

interface UpstreamForm {
  id: string;
  protocol: Backend['protocol'];
  endpoints: { address: string; weight: string }[];
  tlsEnabled: boolean;
  serverName: string;
}

const blankBackend: Backend = {
  id: '',
  protocol: 'HTTP1',
  load_balancing: 'round_robin',
  endpoints: [{ address: '', weight: 1 }],
  tls: { enabled: false },
};

function toForm(backend: Backend): UpstreamForm {
  return {
    id: backend.id,
    protocol: backend.protocol,
    endpoints: backend.endpoints.map((e) => ({ address: e.address, weight: String(e.weight) })),
    tlsEnabled: backend.tls.enabled,
    serverName: backend.tls.server_name ?? '',
  };
}

/**
 * Applies the form to the original backend. A weight that is not a whole number is never
 * coerced: the original weight (or 1 for a new endpoint) is kept here, and the editor reports
 * the field error and blocks saving (see `isWholeNumber`).
 */
function fromForm(form: UpstreamForm, original: Backend): Backend {
  const caFile = original.tls.ca_file;
  return {
    ...original,
    id: form.id.trim(),
    protocol: form.protocol,
    endpoints: form.endpoints.map((e, index) => ({
      address: e.address.trim(),
      weight: isWholeNumber(e.weight) ? Number(e.weight) : (original.endpoints[index]?.weight ?? 1),
    })),
    tls: {
      enabled: form.tlsEnabled,
      ...(form.tlsEnabled ? { server_name: form.serverName.trim() } : {}),
      ...(caFile !== undefined ? { ca_file: caFile } : {}),
    },
  };
}

function withBackend(config: GatewayConfig, previousId: string | null, backend: Backend): GatewayConfig {
  const backends =
    previousId === null
      ? [...config.spec.backends, backend]
      : config.spec.backends.map((b) => (b.id === previousId ? backend : b));
  return { ...config, spec: { ...config.spec, backends } };
}

/** Keyed by upstream so going straight from one edit URL to another remounts the form. */
export function UpstreamEditorPage() {
  const { upstreamId } = useParams();
  return <UpstreamEditor key={upstreamId === undefined ? 'new' : `edit:${upstreamId}`} />;
}

function UpstreamEditor() {
  const { upstreamId } = useParams();
  const { draft, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const isNew = upstreamId === undefined;
  const original = useMemo(
    () => (isNew ? blankBackend : draft.spec.backends.find((b) => b.id === upstreamId)),
    // The original is captured once per upstream; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [upstreamId],
  );
  const [form, setForm] = useState<UpstreamForm | null>(() => (original ? toForm(original) : null));
  const [submitted, setSubmitted] = useState(false);
  const idRef = useRef<HTMLInputElement>(null);
  const weightRefs = useRef<Array<HTMLInputElement | null>>([]);
  const blockedSubmit = useBlockedSubmit();
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/upstreams" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = withBackend(draft, previousId, candidate);
  const pointer = `/spec/backends/${candidateDraft.spec.backends.indexOf(candidate)}`;
  const show = submitted || !isNew;
  const issues = show
    ? issuesUnder([...checkSchema(candidateDraft), ...unchangedIssues(rustIssues, draft, candidateDraft)], pointer)
    : [];
  const at = (suffix: string): SchemaIssue[] =>
    issues.filter((i) => i.pointer === `${pointer}${suffix}` || i.pointer.startsWith(`${pointer}${suffix}/`));
  const duplicate = candidate.id !== '' && idInUse(draft, 'backend', candidate.id, previousId);
  const reserved = isReservedId(candidate.id);
  // The draft was reset while this editor was open, so saving would silently do nothing.
  const gone = previousId !== null && !draft.spec.backends.some((b) => b.id === previousId);
  const idIssues: SchemaIssue[] = [
    ...(gone ? [{ code: 'console.gone', pointer: `${pointer}/id`, message: t.goneFromDraft }] : []),
    ...(reserved ? [{ code: 'console.reserved_id', pointer: `${pointer}/id`, message: t.reservedId }] : []),
    ...(duplicate ? [{ code: 'console.duplicate_id', pointer: `${pointer}/id`, message: t.duplicateId }] : []),
    ...(submitted && candidate.id === ''
      ? [{ code: 'console.id_required', pointer: `${pointer}/id`, message: t.idRequired }]
      : []),
    ...at('/id'),
  ];
  // A non-integer weight cannot be stored in the draft, so it is reported (as soon as it is
  // typed) and blocks saving. The console message replaces the schema message for the field.
  const weightInvalid = form.endpoints.map((e) => !isWholeNumber(e.weight));
  const weightIssues = (index: number): SchemaIssue[] =>
    weightInvalid[index]
      ? [{ code: 'console.invalid_weight', pointer: `${pointer}/endpoints/${index}/weight`, message: t.weightInvalid }]
      : at(`/endpoints/${index}/weight`);
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(original));

  const edit = (next: UpstreamForm) => {
    setForm(next);
    blockedSubmit.clear();
  };
  const setEndpoint = (index: number, patch: Partial<UpstreamForm['endpoints'][number]>) =>
    edit({ ...form, endpoints: form.endpoints.map((e, i) => (i === index ? { ...e, ...patch } : e)) });

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    // Only referential integrity and unrepresentable numbers block saving; schema issues are allowed.
    if (candidate.id === '' || duplicate || reserved || gone) {
      const reason = gone
        ? t.goneFromDraft
        : reserved
          ? t.reservedId
          : candidate.id === ''
            ? t.idRequired
            : t.duplicateId;
      blockedSubmit.block(idRef.current, reason);
      return;
    }
    const badWeight = weightInvalid.indexOf(true);
    if (badWeight !== -1) {
      blockedSubmit.block(weightRefs.current[badWeight] ?? null, t.weightInvalid);
      return;
    }
    dispatch({ type: 'upsertBackend', previousId, backend: candidate });
    setSavedTo('/upstreams');
  };

  return (
    <>
      <PageHeader title={isNew ? t.createTitle : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        {blockedSubmit.status}
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{strings.routeEditor.identity}</legend>
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="upstream-id">
                {t.id}
              </label>
              <input
                id="upstream-id"
                ref={idRef}
                className={f.input}
                value={form.id}
                aria-invalid={idIssues.length > 0}
                aria-describedby={idIssues.length > 0 ? 'upstream-id-issues' : undefined}
                onChange={(e) => edit({ ...form, id: e.target.value })}
              />
              <FieldIssues id="upstream-id-issues" issues={idIssues} />
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="upstream-protocol">
                {t.protocol}
              </label>
              <select
                id="upstream-protocol"
                className={f.select}
                value={form.protocol}
                onChange={(e) => edit({ ...form, protocol: e.target.value as Backend['protocol'] })}
              >
                <option value="HTTP1">HTTP1</option>
                <option value="HTTP2">HTTP2</option>
              </select>
            </div>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.endpoints}</legend>
          <FieldIssues id="endpoints-issues" issues={issues.filter((i) => i.pointer === `${pointer}/endpoints`)} />
          {form.endpoints.map((endpoint, index) => {
            const addressIssues = at(`/endpoints/${index}/address`);
            const currentWeightIssues = weightIssues(index);
            return (
              <div key={index} className={f.row}>
                <div className={f.field}>
                  <label className={f.label} htmlFor={`endpoint-${index}-address`}>
                    {t.address} {index + 1}
                  </label>
                  <input
                    id={`endpoint-${index}-address`}
                    className={`${f.input} mono`}
                    value={endpoint.address}
                    aria-invalid={addressIssues.length > 0}
                    aria-describedby={`endpoint-${index}-help${addressIssues.length > 0 ? ` endpoint-${index}-address-issues` : ''}`}
                    onChange={(e) => setEndpoint(index, { address: e.target.value })}
                  />
                  <span id={`endpoint-${index}-help`} className={f.help}>
                    {t.addressHelp}
                  </span>
                  <FieldIssues id={`endpoint-${index}-address-issues`} issues={addressIssues} />
                </div>
                <div className={f.field}>
                  <label className={f.label} htmlFor={`endpoint-${index}-weight`}>
                    {t.weight} {index + 1}
                  </label>
                  <input
                    id={`endpoint-${index}-weight`}
                    ref={(element) => {
                      weightRefs.current[index] = element;
                    }}
                    className={f.input}
                    inputMode="numeric"
                    value={endpoint.weight}
                    aria-invalid={currentWeightIssues.length > 0}
                    aria-describedby={currentWeightIssues.length > 0 ? `endpoint-${index}-weight-issues` : undefined}
                    onChange={(e) => setEndpoint(index, { weight: e.target.value })}
                  />
                  <FieldIssues id={`endpoint-${index}-weight-issues`} issues={currentWeightIssues} />
                </div>
                <div className={f.field}>
                  <Button
                    variant="quiet"
                    isDisabled={form.endpoints.length === 1}
                    onPress={() => edit({ ...form, endpoints: form.endpoints.filter((_, i) => i !== index) })}
                  >
                    <Trash2 aria-hidden="true" />
                    {t.removeEndpoint(index + 1)}
                  </Button>
                </div>
              </div>
            );
          })}
          <div>
            <Button
              variant="secondary"
              onPress={() => edit({ ...form, endpoints: [...form.endpoints, { address: '', weight: '1' }] })}
            >
              <Plus aria-hidden="true" />
              {t.addEndpoint}
            </Button>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{t.tls}</legend>
          <label className={f.checkbox}>
            <input
              type="checkbox"
              checked={form.tlsEnabled}
              onChange={(e) => edit({ ...form, tlsEnabled: e.target.checked })}
            />
            {t.tlsEnabled}
          </label>
          {form.tlsEnabled && (
            <div className={f.field}>
              <label className={f.label} htmlFor="upstream-server-name">
                {t.serverName}
              </label>
              <input
                id="upstream-server-name"
                className={f.input}
                value={form.serverName}
                aria-invalid={at('/tls').length > 0}
                aria-describedby={at('/tls').length > 0 ? 'upstream-tls-issues' : undefined}
                onChange={(e) => edit({ ...form, serverName: e.target.value })}
              />
              <FieldIssues id="upstream-tls-issues" issues={at('/tls')} />
            </div>
          )}
        </fieldset>

        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate('/upstreams')}>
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
