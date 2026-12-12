import type { SchemaIssue } from '../schema/schemaCheck';
import styles from './FieldIssues.module.css';

/** Inline schema issues for one field. `id` is referenced by the field's aria-describedby. */
export function FieldIssues({ id, issues }: { id: string; issues: SchemaIssue[] }) {
  if (issues.length === 0) return null;
  return (
    <ul id={id} className={styles.issues}>
      {issues.map((issue) => (
        <li key={`${issue.pointer}-${issue.code}`}>{issue.message}</li>
      ))}
    </ul>
  );
}
