import { CircleCheck, TriangleAlert } from 'lucide-react';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { useLocalSync } from '../local/LocalSync';
import { SaveState, ValidationState } from '../shell/DraftStatus';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { useDraftSource } from './DraftSource';
import headerStyles from '../shell/Header.module.css';

/** The three states of the draft and the Validate button, in the managed header (editors only, and only while there is a draft). */
export function DraftBar() {
  return useDraftSource().kind === 'draft' ? <Bar /> : null;
}

function Bar() {
  const { issues } = useDraft();
  const local = useLocalSync();
  if (!local) return null;
  return (
    <>
      <div className={headerStyles.statusGroup} role="group" aria-label={strings.shell.draftChecks}>
        <div className={headerStyles.status} role="status" aria-live="polite" aria-atomic="true">
          <span className={headerStyles.statusLabel}>{strings.schemaCheck.label}:</span>{' '}
          {issues.length === 0 ? (
            <Badge tone="success" icon={<CircleCheck aria-hidden="true" />}>
              {strings.schemaCheck.ok}
            </Badge>
          ) : (
            <Badge tone="danger" icon={<TriangleAlert aria-hidden="true" />}>
              {strings.schemaCheck.issues(issues.length)}
            </Badge>
          )}
        </div>
        <ValidationState local={local} />
        <SaveState local={local} />
      </div>
      <div className={headerStyles.buttons}>
        <Button variant="secondary" isDisabled={local.validation.state === 'running'} onPress={() => void local.validate()}>
          {strings.actions.validate}
        </Button>
      </div>
    </>
  );
}
