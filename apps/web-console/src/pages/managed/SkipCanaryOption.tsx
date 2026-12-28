import { useId } from 'react';
import { opsStrings } from '../../i18n/managedOps';
import { useManagedSet } from '../../managed/ManagedContext';
import { StepUpPanel } from '../../managed/StepUpPanel';
import { TypedConfirm } from '../../managed/TypedConfirm';
import styles from '../../managed/Managed.module.css';
import forms from '../../ui/forms.module.css';

const t = opsStrings.skip;

/**
 * The administrator-only box of spec D12. Other roles see it disabled, with the reason as its description (spec section 7).
 * When it is ticked the option shows the warning, the effect and the typed confirmation, and, when a recent sign-in is
 * needed, the step-up panel. The dialog owns the check of the typed name and the confirm button; this only draws them.
 * The panel is the shared one: this component never starts a sign-in itself.
 */
export function SkipCanaryOption({
  canSkip,
  locked,
  skip,
  onSkip,
  typed,
  onTyped,
  generation,
  needStepUp,
  stepUpReasonId,
}: {
  canSkip: boolean;
  /** A request is out or has been answered: the choice cannot change any more. */
  locked: boolean;
  skip: boolean;
  onSkip: (skip: boolean) => void;
  typed: string;
  onTyped: (text: string) => void;
  generation: number;
  /** A recent sign-in is needed and the panel is shown. */
  needStepUp: boolean;
  /** The id of the sentence that says why the confirm button is disabled while the panel is shown. */
  stepUpReasonId: string;
}) {
  const { set } = useManagedSet();
  const box = useId();
  const help = useId();
  const reason = useId();
  const ticked = skip && canSkip;
  return (
    <fieldset className={`${styles.stack} ${styles.optionGroup}`}>
      <legend>{t.legend}</legend>
      <label htmlFor={box} className={forms.checkbox}>
        <input
          id={box}
          type="checkbox"
          checked={ticked}
          disabled={!canSkip || locked}
          aria-describedby={canSkip ? help : `${help} ${reason}`}
          onChange={(event) => onSkip(event.target.checked)}
        />
        {t.label}
      </label>
      <p id={help} className={styles.muted}>
        {t.help}
      </p>
      {!canSkip && (
        <p id={reason} className={styles.disabledReason}>
          {t.notAdmin}
        </p>
      )}
      {ticked && (
        <div className={styles.stack}>
          <p role="note" className={styles.notice}>
            {t.warning}
          </p>
          <p>{t.effect(generation)}</p>
          <TypedConfirm name={set.name} value={typed} onChange={onTyped} />
          {needStepUp && (
            <>
              <StepUpPanel />
              <p id={stepUpReasonId} className={styles.muted}>
                {t.needsStepUp}
              </p>
            </>
          )}
        </div>
      )}
    </fieldset>
  );
}
