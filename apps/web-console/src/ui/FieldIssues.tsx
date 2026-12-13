import { strings } from '../i18n/strings';
import type { SchemaIssue } from '../schema/schemaCheck';
import styles from './FieldIssues.module.css';

/**
 * Inline issues for one field: schema issues, console checks and (local mode) Rust compiler errors.
 * `id` is referenced by the field's aria-describedby.
 */
export function FieldIssues({ id, issues }: { id: string; issues: SchemaIssue[] }) {
  if (issues.length === 0) return null;
  return (
    <ul id={id} className={styles.issues}>
      {issues.map((issue, index) => (
        <li key={`${index}-${issue.source ?? 'schema'}-${issue.pointer}-${issue.code}`}>
          {issue.source === 'rust' && (
            <>
              <span className={styles.source}>{strings.validation.fieldPrefix}</span>{' '}
            </>
          )}
          {issue.message}
        </li>
      ))}
    </ul>
  );
}
