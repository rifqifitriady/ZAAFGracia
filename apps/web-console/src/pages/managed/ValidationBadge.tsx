import { CircleCheck, TriangleAlert } from 'lucide-react';
import { publishStrings } from '../../i18n/managedPublish';
import { CopyValue } from '../../managed/ui';
import { UntrustedText } from '../../managed/untrusted';
import type { DraftValidation } from '../../managed/types';
import { Badge } from '../../ui/Badge';
import { Time } from './Time';
import styles from '../../managed/Managed.module.css';

const t = publishStrings.validation;

/**
 * The control plane's validation of exactly this content, with the short hash that proves which content that is
 * (spec section 9). `validation` comes from `GET draft`, which the control plane answers for the stored content and the
 * running `gatewayd`, so a result for other content, or for an older `gatewayd`, simply is not there.
 */
export function ValidationBadge({ validation, sha, version }: { validation: DraftValidation | null; sha: string | null; version: number }) {
  return (
    <div className={styles.stack} role="status" aria-live="polite">
      <p>
        {validation === null ? (
          <Badge tone="warning">{t.none}</Badge>
        ) : validation.valid ? (
          <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
            {t.valid}
          </Badge>
        ) : (
          <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
            {t.errors(validation.errors.length)}
          </Badge>
        )}
      </p>
      {sha && (
        <p className={styles.muted}>
          {t.content}: <CopyValue value={sha} shown={sha.slice(0, 12)} label={t.copyHash} /> · {t.draftVersion(version)}
          {validation && (
            <>
              {' · '}
              {t.checkedAt} <Time value={validation.checked_at} />
            </>
          )}
        </p>
      )}
      {validation && <p className={styles.muted}>{t.scope}</p>}
      {validation && !validation.valid && (
        <ul>
          {validation.errors.slice(0, 20).map((error, index) => (
            <li key={`${index}-${error.pointer}-${error.code}`}>
              <code>
                <UntrustedText value={error.pointer || '/'} />
              </code>{' '}
              <UntrustedText value={error.message} /> (<UntrustedText value={error.code} />)
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
