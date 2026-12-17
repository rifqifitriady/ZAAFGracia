import { managedStrings } from '../../i18n/managed';
import type { BadgeTone } from '../../ui/Badge';
import { StatusBadge } from '../../managed/ui';
import type { RolloutState } from '../../managed/types';
import { cleanShort } from '../../managed/untrusted';

const TONE: Record<RolloutState, BadgeTone> = { canary: 'primary', blocked: 'warning', halted: 'danger', promoted: 'neutral', superseded: 'neutral' };

/** The words for a rollout state; a state this console does not know is shown as cleaned, cut text. */
export const rolloutStateText = (state: string): string => managedStrings.rollouts.states[state] ?? cleanShort(state);

/** The state of a rollout. "Promoted" is neutral on purpose: only the fleet state Active is a success. */
export function RolloutStateBadge({ state }: { state: RolloutState }) {
  return <StatusBadge tone={TONE[state] ?? 'neutral'}>{rolloutStateText(state)}</StatusBadge>;
}
