import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import type { GatewayConfig, Policy } from '../../contract/native-config';
import { useDraft } from '../../draft/DraftProvider';
import { useRustIssues } from '../../local/LocalSync';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { isReservedId } from '../../paths';
import { checkSchema, issuesUnder, unchangedIssues, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import { blankPolicy, fromForm, invalidNumberFields, NUMERIC_FIELDS, toForm, type PolicyForm } from './policyForm';

const t = strings.policies;

interface FieldSpec {
  name: string;
  label: string;
  type: 'text' | 'number' | 'select';
  options?: { value: string; label: string }[];
}

const FIELDS: Record<Policy['kind'], FieldSpec[]> = {
  local_rate_limit: [
    { name: 'rate_per_second', label: t.rate, type: 'number' },
    { name: 'burst', label: t.burst, type: 'number' },
    {
      name: 'key',
      label: t.key,
      type: 'select',
      options: [
        { value: 'client_ip', label: t.keyClientIp },
        { value: 'jwt_subject', label: t.keyJwtSubject },
      ],
    },
  ],
  jwt: [
    { name: 'issuer', label: t.issuer, type: 'text' },
    { name: 'audience', label: t.audience, type: 'text' },
    { name: 'jwks_url', label: t.jwksUrl, type: 'text' },
    { name: 'refresh_seconds', label: t.refresh, type: 'number' },
    { name: 'max_stale_seconds', label: t.maxStale, type: 'number' },
    { name: 'clock_skew_seconds', label: t.skew, type: 'number' },
  ],
  // Forms for the E1a kinds follow with their editor; until then they have no fields here.
  ip_access: [],
  cors: [],
};

function withPolicy(config: GatewayConfig, previousId: string | null, policy: Policy): GatewayConfig {
  const policies =
    previousId === null
      ? [...config.spec.policies, policy]
      : config.spec.policies.map((p) => (p.id === previousId ? policy : p));
  return { ...config, spec: { ...config.spec, policies } };
}

/** Keyed by policy (and kind, for new ones) so going straight from one editor URL to another remounts the form. */
export function PolicyEditorPage() {
  const { policyId, kind } = useParams();
  return <PolicyEditor key={policyId === undefined ? `new:${kind}` : `edit:${policyId}`} />;
}

function PolicyEditor() {
  const { policyId, kind } = useParams();
  const { draft, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const isNew = policyId === undefined;
  const original = useMemo(
    () =>
      isNew
        ? kind === 'jwt' || kind === 'local_rate_limit'
          ? blankPolicy(kind)
          : undefined
        : draft.spec.policies.find((p) => p.id === policyId),
    // The original is captured once per policy; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [policyId, kind],
  );
  const [form, setForm] = useState<PolicyForm | null>(() => (original ? toForm(original) : null));
  const [submitted, setSubmitted] = useState(false);
  const fieldRefs = useRef<Record<string, HTMLInputElement | HTMLSelectElement | null>>({});
  const blockedSubmit = useBlockedSubmit();
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/policies" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = withPolicy(draft, previousId, candidate);
  const pointer = `/spec/policies/${candidateDraft.spec.policies.indexOf(candidate)}`;
  const show = submitted || !isNew;
  const issues = show
    ? issuesUnder([...checkSchema(candidateDraft), ...unchangedIssues(rustIssues, draft, candidateDraft)], pointer)
    : [];
  const at = (name: string): SchemaIssue[] => issues.filter((i) => i.pointer === `${pointer}/${name}`);
  const duplicate = candidate.id !== '' && idInUse(draft, 'policy', candidate.id, previousId);
  const reserved = isReservedId(candidate.id);
  // The draft was reset while this editor was open, so saving would silently do nothing.
  const gone = previousId !== null && !draft.spec.policies.some((p) => p.id === previousId);
  const idIssues: SchemaIssue[] = [
    ...(gone ? [{ code: 'console.gone', pointer: `${pointer}/id`, message: t.goneFromDraft }] : []),
    ...(reserved ? [{ code: 'console.reserved_id', pointer: `${pointer}/id`, message: t.reservedId }] : []),
    ...(duplicate ? [{ code: 'console.duplicate_id', pointer: `${pointer}/id`, message: t.duplicateId }] : []),
    ...(submitted && candidate.id === ''
      ? [{ code: 'console.id_required', pointer: `${pointer}/id`, message: t.idRequired }]
      : []),
    ...at('id'),
  ];
  // A number that is not a whole decimal integer cannot be stored in the draft, so it is reported
  // (as soon as it is typed) and blocks saving. The console message replaces the schema message.
  const invalidNumbers = new Set(invalidNumberFields(form, original.kind));
  const fieldIssues = (field: FieldSpec): SchemaIssue[] =>
    invalidNumbers.has(field.name)
      ? [{ code: 'console.invalid_number', pointer: `${pointer}/${field.name}`, message: t.numberInvalid(field.label) }]
      : at(field.name);
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(original));
  const kindLabel = original.kind === 'jwt' ? t.kindJwt : t.kindRateLimit;
  const fields: FieldSpec[] = FIELDS[original.kind];

  const edit = (name: string, value: string) => {
    setForm({ ...form, [name]: value });
    blockedSubmit.clear();
  };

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
      blockedSubmit.block(fieldRefs.current.id ?? null, reason);
      return;
    }
    const firstBad = NUMERIC_FIELDS[original.kind].find((name) => invalidNumbers.has(name));
    if (firstBad !== undefined) {
      const label = fields.find((field) => field.name === firstBad)?.label ?? firstBad;
      blockedSubmit.block(fieldRefs.current[firstBad] ?? null, t.numberInvalid(label));
      return;
    }
    dispatch({ type: 'upsertPolicy', previousId, policy: candidate });
    setSavedTo('/policies');
  };

  const renderField = (field: FieldSpec) => {
    const issuesForField = field.name === 'id' ? idIssues : fieldIssues(field);
    const inputId = `policy-${field.name}`;
    const common = {
      id: inputId,
      value: form[field.name] ?? '',
      'aria-invalid': issuesForField.length > 0,
      'aria-describedby': issuesForField.length > 0 ? `${inputId}-issues` : undefined,
    };
    return (
      <div key={field.name} className={f.field}>
        <label className={f.label} htmlFor={inputId}>
          {field.label}
        </label>
        {field.type === 'select' ? (
          <select
            {...common}
            ref={(element) => {
              fieldRefs.current[field.name] = element;
            }}
            className={f.select}
            onChange={(e) => edit(field.name, e.target.value)}
          >
            {field.options?.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        ) : (
          <input
            {...common}
            ref={(element) => {
              fieldRefs.current[field.name] = element;
            }}
            className={f.input}
            inputMode={field.type === 'number' ? 'numeric' : undefined}
            onChange={(e) => edit(field.name, e.target.value)}
          />
        )}
        <FieldIssues id={`${inputId}-issues`} issues={issuesForField} />
      </div>
    );
  };

  return (
    <>
      <PageHeader title={isNew ? t.createTitle(kindLabel) : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        {blockedSubmit.status}
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>{kindLabel}</legend>
          {original.kind === 'local_rate_limit' && <p className={f.help}>{t.perNodeNote}</p>}
          <div className={f.row}>
            {renderField({ name: 'id', label: t.id, type: 'text' })}
            {fields.map(renderField)}
          </div>
        </fieldset>
        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate('/policies')}>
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
