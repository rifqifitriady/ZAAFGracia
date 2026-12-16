import { strings } from '../../i18n/strings';
import type { SchemaIssue } from '../../schema/schemaCheck';
import { Button } from '../../ui/Button';
import { FieldIssues } from '../../ui/FieldIssues';
import f from '../../ui/forms.module.css';
import {
  MAX_CHANGES,
  filterIssues,
  rewritePreview,
  type ChangeRow,
  type FilterField,
  type FiltersForm,
  type Operation,
  type TableName,
} from './filtersForm';
import styles from './FiltersFieldset.module.css';

const t = strings.routeFilters;

/** A schema issue and the filter field it belongs to (computed by the editor from the candidate). */
export interface PlacedIssue {
  target: FilterField;
  issue: SchemaIssue;
}

interface Props {
  form: FiltersForm;
  onChange: (next: FiltersForm) => void;
  /** The route's first match: the preview and the prefix rewrite are relative to it. */
  match: { type: 'Exact' | 'PathPrefix'; value: string };
  /** True when any match of the route is Exact: a prefix rewrite is not allowed then. */
  anyExact: boolean;
  placed: PlacedIssue[];
}

const TABLES: Array<{ table: TableName; title: string; empty: string }> = [
  { table: 'requestHeaders', title: t.requestHeaders, empty: t.emptyRequestHeaders },
  { table: 'responseHeaders', title: t.responseHeaders, empty: t.emptyResponseHeaders },
  { table: 'query', title: t.query, empty: t.emptyQuery },
];

/** The console check and the schema check often say the same thing; show it once. */
const uniqueByMessage = (issues: SchemaIssue[]) =>
  issues.filter((issue, i) => issues.findIndex((other) => other.message === issue.message) === i);

const sameTarget = (a: FilterField, b: FilterField) => JSON.stringify(a) === JSON.stringify(b);

export function FiltersFieldset({ form, onChange, match, anyExact, placed }: Props) {
  const preview = rewritePreview(form, match);
  const immediate = filterIssues(form);
  const fieldIssues = (target: FilterField): SchemaIssue[] =>
    placed.filter((p) => sameTarget(p.target, target)).map((p) => p.issue);
  const setRows = (table: TableName, rows: ChangeRow[]) => onChange({ ...form, [table]: rows });
  // A prefix rewrite chosen before a match became Exact stays selected; only the Rust check refuses it,
  // so the console says so here. Like the other filter checks it flags and never blocks saving a draft.
  const prefixOnExact = anyExact && form.pathMode === 'prefix';
  const modeIssues: SchemaIssue[] = prefixOnExact
    ? [{ code: 'console.prefix_on_exact', pointer: '', message: t.prefixOnExactIssue }]
    : [];
  const hostnameIssues = fieldIssues({ field: 'hostname' });
  const pathIssues = [...fieldIssues({ field: 'pathValue' }), ...fieldIssues({ field: 'pathMode' })];

  // Issues on the filters as a whole (a filter type the console does not edit, say) sit above the inputs.
  const formIssues = uniqueByMessage(fieldIssues({ field: 'form' }));

  return (
    <>
      <FieldIssues id="filter-form-issues" issues={formIssues} />
      <div className={styles.group}>
        <label className={f.checkbox}>
          <input
            type="checkbox"
            checked={form.rewrite}
            onChange={(e) => onChange({ ...form, rewrite: e.target.checked })}
          />
          {t.rewriteToggle}
        </label>
        {form.rewrite && (
          <>
            <div className={f.row}>
              <div className={f.field}>
                <label className={f.label} htmlFor="filter-path-mode">
                  {t.pathMode}
                </label>
                <select
                  id="filter-path-mode"
                  className={f.select}
                  value={form.pathMode}
                  aria-invalid={prefixOnExact}
                  aria-describedby={
                    [anyExact ? 'filter-path-mode-help' : '', prefixOnExact ? 'filter-path-mode-issues' : '']
                      .filter(Boolean)
                      .join(' ') || undefined
                  }
                  onChange={(e) => onChange({ ...form, pathMode: e.target.value as FiltersForm['pathMode'] })}
                >
                  <option value="keep">{t.keepPath}</option>
                  <option value="prefix" disabled={anyExact}>
                    {t.replacePrefix}
                  </option>
                  <option value="full">{t.replaceFull}</option>
                </select>
                {anyExact && (
                  <span id="filter-path-mode-help" className={f.help}>
                    {t.prefixNeedsPrefixMatches}
                  </span>
                )}
                <FieldIssues id="filter-path-mode-issues" issues={modeIssues} />
              </div>
              <div className={f.field}>
                <label className={f.label} htmlFor="filter-path-value">
                  {t.pathValue}
                </label>
                <input
                  id="filter-path-value"
                  className={`${f.input} mono`}
                  value={form.pathValue}
                  disabled={form.pathMode === 'keep'}
                  aria-invalid={pathIssues.length > 0}
                  aria-describedby={pathIssues.length > 0 ? 'filter-path-issues' : undefined}
                  onChange={(e) => onChange({ ...form, pathValue: e.target.value })}
                />
                <FieldIssues id="filter-path-issues" issues={pathIssues} />
              </div>
            </div>
            <div className={f.field}>
              <label className={f.label} htmlFor="filter-hostname">
                {t.hostname}
              </label>
              <input
                id="filter-hostname"
                className={`${f.input} mono`}
                value={form.hostname}
                aria-invalid={hostnameIssues.length > 0}
                aria-describedby={['filter-hostname-help', hostnameIssues.length > 0 ? 'filter-hostname-issues' : '']
                  .filter(Boolean)
                  .join(' ')}
                onChange={(e) => onChange({ ...form, hostname: e.target.value })}
              />
              <span id="filter-hostname-help" className={f.help}>
                {t.hostnameHelp}
              </span>
              <FieldIssues id="filter-hostname-issues" issues={hostnameIssues} />
            </div>
            {fieldIssues({ field: 'rewrite' }).length > 0 && (
              <FieldIssues id="filter-rewrite-issues" issues={fieldIssues({ field: 'rewrite' })} />
            )}
          </>
        )}
        {/* Always mounted so a screen reader announces the first preview as well as later ones. */}
        <p className={styles.preview} aria-live="polite">
          {form.rewrite && preview && <span className="mono">{preview}</span>}
        </p>
      </div>

      {TABLES.map(({ table, title, empty }) => {
        const rows = form[table];
        const own = immediate.filter((i) => i.table === table);
        const tableIssues = fieldIssues({ table });
        const headingId = `filter-${table}`;
        return (
          <div key={table} className={styles.group} role="group" aria-labelledby={headingId}>
            <span id={headingId} className={styles.groupTitle}>
              {title}
            </span>
            {rows.length === 0 ? (
              <p className={styles.empty}>{empty}</p>
            ) : (
              <ul className={styles.rows}>
                {rows.map((row, index) => {
                  const rowIssues = uniqueByMessage([
                    ...own
                      .filter((i) => i.row === index)
                      .map((i) => ({ code: 'console.filter', pointer: '', message: i.message })),
                    ...fieldIssues({ table, row: index }),
                  ]);
                  const label = (what: string) => t.rowLabel(title, index + 1, what);
                  const update = (patch: Partial<ChangeRow>) =>
                    setRows(table, rows.map((r, i) => (i === index ? { ...r, ...patch } : r)));
                  return (
                    <li key={index} className={styles.row}>
                      <select
                        className={f.select}
                        aria-label={label(t.operation)}
                        value={row.op}
                        onChange={(e) => update({ op: e.target.value as Operation })}
                      >
                        <option value="set">{t.set}</option>
                        <option value="add">{t.add}</option>
                        <option value="remove">{t.remove}</option>
                      </select>
                      <div className={styles.cell}>
                        <input
                          className={`${f.input} mono`}
                          aria-label={label(t.name)}
                          aria-invalid={rowIssues.length > 0}
                          aria-describedby={rowIssues.length > 0 ? `${headingId}-${index}-issues` : undefined}
                          value={row.name}
                          spellCheck={false}
                          autoCapitalize="off"
                          onChange={(e) => update({ name: e.target.value })}
                        />
                        <FieldIssues id={`${headingId}-${index}-issues`} issues={rowIssues} />
                      </div>
                      <input
                        className={`${f.input} mono`}
                        aria-label={label(t.value)}
                        value={row.op === 'remove' ? '' : row.value}
                        disabled={row.op === 'remove'}
                        onChange={(e) => update({ value: e.target.value })}
                      />
                      <Button
                        variant="quiet"
                        aria-label={t.removeRow(title, index + 1)}
                        onPress={() => setRows(table, rows.filter((_, i) => i !== index))}
                      >
                        {t.remove}
                      </Button>
                    </li>
                  );
                })}
              </ul>
            )}
            <FieldIssues id={`${headingId}-issues`} issues={tableIssues} />
            <div className={styles.footer}>
              <Button
                variant="secondary"
                isDisabled={rows.length >= MAX_CHANGES}
                onPress={() => setRows(table, [...rows, { op: 'set', name: '', value: '' }])}
              >
                {t.addChange}
              </Button>
              {rows.length >= MAX_CHANGES && <span className={f.help}>{t.atMost(MAX_CHANGES)}</span>}
            </div>
          </div>
        );
      })}
    </>
  );
}
