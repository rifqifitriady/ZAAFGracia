import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { useRustIssues } from '../../local/LocalSync';
import { idInUse } from '../../draft/references';
import { strings } from '../../i18n/strings';
import { isReservedId, routePath } from '../../paths';
import { checkSchema, issuesUnder, unchangedIssues, type SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import { PageHeader } from '../../ui/PageHeader';
import { UnsavedChangesGuard } from '../../ui/UnsavedChangesGuard';
import { useBlockedSubmit } from '../../ui/useBlockedSubmit';
import { policyKindLabel } from '../policies/policyKind';
import { FiltersFieldset, type PlacedIssue } from './FiltersFieldset';
import { fieldForFilterPointer } from './filtersForm';
import {
  ALL_METHODS,
  draftWithRoute,
  fieldForPointer,
  fromForm,
  isWholeNumber,
  newRoute,
  toForm,
  type Method,
  type RouteForm,
} from './routeForm';

const t = strings.routeEditor;

/** Keyed by route so going straight from one edit URL to another remounts the form. */
export function RouteEditorPage() {
  const { routeId } = useParams();
  return <RouteEditor key={routeId === undefined ? 'new' : `edit:${routeId}`} />;
}

function RouteEditor() {
  const { routeId } = useParams();
  const { draft, dispatch } = useDraft();
  const rustIssues = useRustIssues();
  const navigate = useNavigate();
  const isNew = routeId === undefined;
  const original = useMemo(
    () => (isNew ? newRoute(draft) : draft.spec.routes.find((r) => r.id === routeId)),
    // The original is captured once per route; later draft changes must not reset the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [routeId],
  );
  const [form, setForm] = useState<RouteForm | null>(() => (original ? toForm(original) : null));
  const [touched, setTouched] = useState<Set<keyof RouteForm>>(() => new Set());
  const [submitted, setSubmitted] = useState(false);
  const idRef = useRef<HTMLInputElement>(null);
  const weightRef = useRef<HTMLInputElement>(null);
  const blockedSubmit = useBlockedSubmit();
  // Navigate only after the guard has re-rendered with saving complete, so it does not block.
  const [savedTo, setSavedTo] = useState<string | null>(null);
  useEffect(() => {
    if (savedTo !== null) navigate(savedTo);
  }, [savedTo, navigate]);

  if (!original || !form) return <Navigate to="/routes" replace />;

  const previousId = isNew ? null : original.id;
  const candidate = fromForm(form, original);
  const candidateDraft = draftWithRoute(draft, previousId, candidate);
  const index = candidateDraft.spec.routes.findIndex((r) => r === candidate);
  const routePointer = `/spec/routes/${index}`;
  const issues = issuesUnder(
    [...checkSchema(candidateDraft), ...unchangedIssues(rustIssues, draft, candidateDraft)],
    routePointer,
  );
  const duplicate = candidate.id !== '' && idInUse(draft, 'route', candidate.id, previousId);
  const reserved = isReservedId(candidate.id);
  // The draft was reset while this editor was open, so saving would silently do nothing.
  const gone = previousId !== null && !draft.spec.routes.some((r) => r.id === previousId);
  const weightInvalid = !isWholeNumber(form.weight);
  // A non-integer weight cannot be stored in the draft, so it is reported and blocks saving.
  const dirty = JSON.stringify(candidate) !== JSON.stringify(original) || form.weight !== toForm(original).weight;

  // Issues for a field regardless of visibility, console-level checks first.
  const allFieldIssues = (field: keyof RouteForm): SchemaIssue[] => {
    const own: SchemaIssue[] = [];
    if (field === 'id' && gone) {
      own.push({ code: 'console.gone', pointer: `${routePointer}/id`, message: t.goneFromDraft });
    }
    if (field === 'id' && reserved) {
      own.push({ code: 'console.reserved_id', pointer: `${routePointer}/id`, message: t.reservedId });
    }
    if (field === 'id' && duplicate) {
      own.push({ code: 'console.duplicate_id', pointer: `${routePointer}/id`, message: t.duplicateId });
    }
    if (field === 'weight' && weightInvalid) {
      own.push({
        code: 'console.invalid_weight',
        pointer: `${routePointer}/action/backend_refs/0/weight`,
        message: t.weightInvalid,
      });
    }
    // The console message replaces the schema message for the same field (e.g. weight).
    const schema =
      field === 'weight' && weightInvalid
        ? []
        : issues.filter((issue) => fieldForPointer(routePointer, issue.pointer) === field);
    return [...own, ...schema];
  };
  const visible = (field: keyof RouteForm) => submitted || !isNew || touched.has(field);
  const placedFilterIssues: PlacedIssue[] = visible('filters')
    ? issues.flatMap((issue) => {
        const target = fieldForFilterPointer(routePointer, issue.pointer, candidate.filters, form.filters);
        return target ? [{ target, issue }] : [];
      })
    : [];
  const anyExact = candidate.matches.some((m) => m.path.type === 'Exact');
  const firstPath = candidate.matches[0]?.path ?? { type: 'PathPrefix' as const, value: '/' };
  const fieldIssues = (field: keyof RouteForm): SchemaIssue[] => (visible(field) ? allFieldIssues(field) : []);
  const describedBy = (field: keyof RouteForm, help?: string) =>
    [help, fieldIssues(field).length > 0 ? `${field}-issues` : undefined].filter(Boolean).join(' ') || undefined;

  const update = <K extends keyof RouteForm>(field: K, value: RouteForm[K]) => {
    setForm({ ...form, [field]: value });
    setTouched(new Set(touched).add(field));
    blockedSubmit.clear();
  };

  const toggle = (list: string[], value: string) =>
    list.includes(value) ? list.filter((v) => v !== value) : [...list, value];

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    setSubmitted(true);
    // Only referential integrity blocks saving. Schema issues are allowed in a draft.
    const blocking: Array<[keyof RouteForm, HTMLInputElement | null]> = [
      ['id', idRef.current],
      ['weight', weightRef.current],
    ];
    for (const [field, element] of blocking) {
      const blocked = field === 'id' ? candidate.id === '' || duplicate || reserved || gone : weightInvalid;
      if (blocked) {
        // Focus the first invalid field so its error is read, and announce why nothing was saved.
        blockedSubmit.block(element, allFieldIssues(field)[0]?.message ?? '');
        return;
      }
    }
    dispatch({ type: 'upsertRoute', previousId, route: candidate });
    setSavedTo(routePath(candidate.id));
  };

  const idIssues = fieldIssues('id');

  return (
    <>
      <PageHeader title={isNew ? t.createTitle : t.editTitle(original.id)} />
      <form className={f.form} onSubmit={onSubmit} noValidate>
        {blockedSubmit.status}
        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>1</span>
            {t.identity}
          </legend>
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-id">
                {t.id}
              </label>
              <input
                id="route-id"
                ref={idRef}
                className={f.input}
                value={form.id}
                aria-invalid={idIssues.length > 0}
                aria-describedby={idIssues.length > 0 ? 'route-id-help id-issues' : 'route-id-help'}
                onChange={(e) => update('id', e.target.value)}
              />
              <span id="route-id-help" className={f.help}>
                {t.idHelp}
              </span>
              <FieldIssues id="id-issues" issues={idIssues} />
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-listener">
                {t.listener}
              </label>
              <select
                id="route-listener"
                className={f.select}
                value={form.listenerId}
                aria-invalid={fieldIssues('listenerId').length > 0}
                aria-describedby={describedBy('listenerId')}
                onChange={(e) => update('listenerId', e.target.value)}
              >
                {draft.spec.listeners.map((l) => (
                  <option key={l.id} value={l.id}>
                    {l.id} ({l.protocol} {l.address})
                  </option>
                ))}
              </select>
              <FieldIssues id="listenerId-issues" issues={fieldIssues('listenerId')} />
            </div>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>2</span>
            {t.match}
          </legend>
          {original.matches.length > 1 && <p className={f.note}>{t.extraMatches(original.matches.length)}</p>}
          <div className={f.field}>
            <label className={f.label} htmlFor="route-hostnames">
              {t.hostnames}
            </label>
            <textarea
              id="route-hostnames"
              className={f.textarea}
              value={form.hostnames}
              aria-invalid={fieldIssues('hostnames').length > 0}
              aria-describedby={describedBy('hostnames', 'route-hostnames-help')}
              onChange={(e) => update('hostnames', e.target.value)}
            />
            <span id="route-hostnames-help" className={f.help}>
              {t.hostnamesHelp}
            </span>
            <FieldIssues id="hostnames-issues" issues={fieldIssues('hostnames')} />
          </div>
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-path-type">
                {t.pathType}
              </label>
              <select
                id="route-path-type"
                className={f.select}
                value={form.pathType}
                onChange={(e) => update('pathType', e.target.value as RouteForm['pathType'])}
              >
                <option value="PathPrefix">PathPrefix</option>
                <option value="Exact">Exact</option>
              </select>
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-path-value">
                {t.pathValue}
              </label>
              <input
                id="route-path-value"
                className={`${f.input} mono`}
                value={form.pathValue}
                aria-invalid={fieldIssues('pathValue').length > 0}
                aria-describedby={describedBy('pathValue')}
                onChange={(e) => update('pathValue', e.target.value)}
              />
              <FieldIssues id="pathValue-issues" issues={fieldIssues('pathValue')} />
            </div>
          </div>
          <fieldset className={f.checkboxes} aria-describedby={describedBy('methods')}>
            <legend className={f.label}>{t.methods}</legend>
            {ALL_METHODS.map((method) => (
              <label key={method} className={f.checkbox}>
                <input
                  type="checkbox"
                  checked={form.methods.includes(method)}
                  onChange={() => update('methods', toggle(form.methods, method) as Method[])}
                />
                {method}
              </label>
            ))}
          </fieldset>
          <FieldIssues id="methods-issues" issues={fieldIssues('methods')} />
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>3</span>
            {t.upstream}
          </legend>
          {original.action.backend_refs.length > 1 && (
            <p className={f.note}>{t.extraBackends(original.action.backend_refs.length)}</p>
          )}
          <div className={f.row}>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-backend">
                {t.backend}
              </label>
              <select
                id="route-backend"
                className={f.select}
                value={form.backendId}
                aria-invalid={fieldIssues('backendId').length > 0}
                aria-describedby={describedBy('backendId')}
                onChange={(e) => update('backendId', e.target.value)}
              >
                {!draft.spec.backends.some((b) => b.id === form.backendId) && (
                  <option value={form.backendId}>{form.backendId || '—'}</option>
                )}
                {draft.spec.backends.map((b) => (
                  <option key={b.id} value={b.id}>
                    {b.id}
                  </option>
                ))}
              </select>
              <FieldIssues id="backendId-issues" issues={fieldIssues('backendId')} />
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="route-weight">
                {t.weight}
              </label>
              <input
                id="route-weight"
                ref={weightRef}
                className={f.input}
                inputMode="numeric"
                value={form.weight}
                aria-invalid={fieldIssues('weight').length > 0}
                aria-describedby={describedBy('weight')}
                onChange={(e) => update('weight', e.target.value)}
              />
              <FieldIssues id="weight-issues" issues={fieldIssues('weight')} />
            </div>
          </div>
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>4</span>
            {t.policy}
          </legend>
          <p className={f.help}>{t.policyOrderNote}</p>
          {draft.spec.policies.length === 0 ? (
            <p className={f.help}>{t.noPoliciesDefined}</p>
          ) : (
            <fieldset className={f.checkboxes}>
              <legend className={f.label}>{t.policies}</legend>
              {draft.spec.policies.map((policy) => (
                <label key={policy.id} className={f.checkbox}>
                  <input
                    type="checkbox"
                    checked={form.policyIds.includes(policy.id)}
                    onChange={() => update('policyIds', toggle(form.policyIds, policy.id))}
                  />
                  {policy.id} ({policyKindLabel(policy.kind)})
                </label>
              ))}
            </fieldset>
          )}
        </fieldset>

        <fieldset className={f.fieldset}>
          <legend className={f.legend}>
            <span className={f.step}>5</span>
            {t.filters}
          </legend>
          <FiltersFieldset
            form={form.filters}
            onChange={(next) => update('filters', next)}
            match={firstPath}
            anyExact={anyExact}
            placed={placedFilterIssues}
          />
        </fieldset>

        <div className={f.formActions}>
          <Button variant="secondary" onPress={() => navigate(isNew ? '/routes' : routePath(original.id))}>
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
