import type { ApplyCapability } from '../api/types';
import { strings } from '../i18n/strings';
import type { LocalSync } from './LocalSync';

/** The copy for a `strings.apply.reasons` key; a reason without copy reads neutrally, never as a failure. */
export function applyReasonText(reason: string): string {
  return Object.hasOwn(strings.apply.reasons, reason) ? strings.apply.reasons[reason]! : strings.apply.unavailable;
}

/**
 * Why Apply cannot run now, or null when it can. Server reasons first (gateway, live file), then the
 * browser's own: unsaved edits, nothing to apply, validation missing, stale or failing for this version.
 * Keys are `strings.apply.reasons` keys.
 */
export function applyBlockedReason(
  capability: ApplyCapability | null,
  local: Pick<LocalSync, 'saveStatus' | 'validation' | 'validationIsCurrent'>,
  dirty: boolean,
): string | null {
  if (capability === null) return 'not_configured';
  if (!capability.enabled) return capability.reason ?? 'not_configured';
  if (local.saveStatus !== 'saved') return 'unsaved';
  if (!dirty) return 'no_changes';
  if (local.validation.state !== 'done' || !local.validationIsCurrent) return 'not_validated';
  if (!local.validation.result.valid) return 'draft_invalid';
  return null;
}
