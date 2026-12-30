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
import { ALL_METHODS } from '../routes/routeForm';
import { entryLine, listEntries } from '../../ui/listText';
import { blankPolicy, fromForm, invalidNumberFields, NUMERIC_FIELDS, toForm, type PolicyForm } from './policyForm';
import { isEditablePolicyKind, isReadOnlyPolicyKind, policyKindLabel } from './policyKind';

const t = strings.policies;

interface FieldSpec {
  name: string;
  label: string;
  /**
   * `list`: a textarea, one entry per line. `methods`: a checkbox group over the nine methods.
   * `checkbox`: one boolean.
   */
  type: 'text' | 'number' | 'select' | 'list' | 'methods' | 'checkbox';
  options?: { value: string; label: string }[];
  help?: string;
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
        { value: 'consumer', label: t.keyConsumer },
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
  ip_access: [
    { name: 'allow', label: t.allow, type: 'list', help: t.allowHelp },
    { name: 'deny', label: t.deny, type: 'list', help: t.denyHelp },
  ],
  cors: [
    { name: 'allow_origins', label: t.origins, type: 'list', help: t.originsHelp },
    { name: 'allow_methods', label: t.methods, type: 'methods' },
    { name: 'allow_headers', label: t.allowHeaders, type: 'list', help: t.allowHeadersHelp },
    { name: 'expose_headers', label: t.exposeHeaders, type: 'list', help: t.exposeHeadersHelp },
    { name: 'allow_credentials', label: t.credentialsLabel, type: 'checkbox', help: t.credentialsHelp },
    { name: 'max_age_seconds', label: t.maxAge, type: 'number', help: t.maxAgeHelp },
  ],
  // Listed and kept, never edited here: `original` is never an authorization, API key, client certificate or introspection policy.
  authorization: [],
  api_key: [],
  response_cache: [],
  client_cert: [],
  introspection: [],
};

function withPolicy(config: GatewayConfig, previousId: string | null, policy: Policy): GatewayConfig {
  const policies =
    previousId === null
      ? [...config.spec.policies, policy]
      : config.spec.policies.map((p) => (p.id === previousId ? policy : p));
  return { ...config, spec: { ...config.spec, policies } };
}

function toggleMethod(text: string, method: string): string {
  const checked = text.split(',').filter((m) => m !== '');
  const next = checked.includes(method) ? checked.filter((m) => m !== method) : [...checked, method];
  return ALL_METHODS.filter((m) => next.includes(m)).join(',');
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
        ? // A cache policy has no create form: it is added in the configuration file.
          isEditablePolicyKind(kind) && kind !== 'response_cache'
          ? blankPolicy(kind)
          : undefined
        : draft.spec.policies.find((p) => p.id === policyId && !isReadOnlyPolicyKind(p.kind)),
    // The original is captured once per policy; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [policyId, kind],
  );
  const [form, setForm] = useState<PolicyForm | null>(() => (original ? toForm(original) : null));
  const [submitted, setSubmitted] = useState(false);
  const fieldRefs = useRef<Record<string, HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement | null>>({});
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
  // Issues on list entries (`…/allow/3`) are shown under the textarea with the line they are on.
  const atEntries = (name: string): SchemaIssue[] =>
    issues.flatMap((issue) => {
      const rest = issue.pointer.slice(`${pointer}/${name}/`.length);
      if (!issue.pointer.startsWith(`${pointer}/${name}/`) || !/^\d+$/.test(rest)) return [];
      return [{ ...issue, message: t.lineIssue(entryLine(form[name] ?? '', Number(rest)), issue.message) }];
    });
  const policyIssues = issues.filter((i) => i.pointer === pointer);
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
  // Shown at once and never blocking, like schema issues; the Rust check refuses it on validate.
  const wildcardCredentials =
    original.kind === 'cors' &&
    listEntries(form.allow_origins ?? '').includes('*') &&
    form.allow_credentials === 'true';
  // A number that is not a whole decimal integer cannot be stored in the draft, so it is reported
  // (as soon as it is typed) and blocks saving. The console message replaces the schema message.
  const invalidNumbers = new Set(invalidNumberFields(form, original.kind));
  const fieldIssues = (field: FieldSpec): SchemaIssue[] => {
    if (invalidNumbers.has(field.name)) {
      return [{ code: 'console.invalid_number', pointer: `${pointer}/${field.name}`, message: t.numberInvalid(field.label) }];
    }
    if (field.type !== 'list') return at(field.name);
    const consoleIssues =
      field.name === 'allow_origins' && wildcardCredentials
        ? [{ code: 'console.wildcard_credentials', pointer: `${pointer}/allow_origins`, message: t.wildcardCredentials }]
        : [];
    return [...consoleIssues, ...at(field.name), ...atEntries(field.name)];
  };
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(original));
  const kindLabel = policyKindLabel(original.kind);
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
    const firstBad = (NUMERIC_FIELDS[original.kind] as readonly string[]).find((name) => invalidNumbers.has(name));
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
    const helpId = field.help ? `${inputId}-help` : undefined;
    const issuesId = issuesForField.length > 0 ? `${inputId}-issues` : undefined;
    const describedBy = [helpId, issuesId].filter(Boolean).join(' ') || undefined;
    const ref = (element: HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement | null) => {
      fieldRefs.current[field.name] = element;
    };
    const help = field.help && (
      <span id={helpId} className={f.help}>
        {field.help}
      </span>
    );
    if (field.type === 'methods') {
      const checked = (form[field.name] ?? '').split(',');
      return (
        <div key={field.name} className={f.field}>
          <fieldset className={f.checkboxes} aria-describedby={describedBy}>
            <legend className={f.label}>{field.label}</legend>
            {ALL_METHODS.map((method) => (
              <label key={method} className={f.checkbox}>
                <input
                  type="checkbox"
                  checked={checked.includes(method)}
                  onChange={() => edit(field.name, toggleMethod(form[field.name] ?? '', method))}
                />
                {method}
              </label>
            ))}
          </fieldset>
          <FieldIssues id={`${inputId}-issues`} issues={issuesForField} />
        </div>
      );
    }
    if (field.type === 'checkbox') {
      return (
        <div key={field.name} className={f.field}>
          <label className={f.checkbox}>
            <input
              id={inputId}
              ref={ref}
              type="checkbox"
              checked={form[field.name] === 'true'}
              aria-invalid={issuesForField.length > 0}
              aria-describedby={describedBy}
              onChange={(e) => edit(field.name, String(e.target.checked))}
            />
            {field.label}
          </label>
          {help}
          <FieldIssues id={`${inputId}-issues`} issues={issuesForField} />
        </div>
      );
    }
    const common = {
      id: inputId,
      value: form[field.name] ?? '',
      'aria-invalid': issuesForField.length > 0,
      'aria-describedby': describedBy,
    };
    return (
      <div key={field.name} className={f.field}>
        <label className={f.label} htmlFor={inputId}>
          {field.label}
        </label>
        {field.type === 'select' ? (
          <select {...common} ref={ref} className={f.select} onChange={(e) => edit(field.name, e.target.value)}>
            {field.options?.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        ) : field.type === 'list' ? (
          <textarea
            {...common}
            ref={ref}
            className={`${f.textarea} mono`}
            rows={4}
            spellCheck={false}
            onChange={(e) => edit(field.name, e.target.value)}
          />
        ) : (
          <input
            {...common}
            ref={ref}
            className={f.input}
            inputMode={field.type === 'number' ? 'numeric' : undefined}
            onChange={(e) => edit(field.name, e.target.value)}
          />
        )}
        {help}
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
          {original.kind === 'cors' && <p className={f.help}>{t.corsNote}</p>}
          {original.kind === 'response_cache' && <p className={f.help}>{t.cacheNote}</p>}
          <FieldIssues id="policy-issues" issues={policyIssues} />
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
