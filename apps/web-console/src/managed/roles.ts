import type { ManagedRole } from './types';

export const ROLE_ORDER: readonly ManagedRole[] = ['viewer', 'editor', 'publisher', 'admin'];

/** True when `role` is at least `required`. A missing or unknown role (no access) is never enough. */
export function canAtLeast(role: ManagedRole | null | undefined, required: ManagedRole): boolean {
  if (!role) return false;
  // An unknown role is -1, below every required role.
  return ROLE_ORDER.indexOf(role) >= ROLE_ORDER.indexOf(required);
}

/** What each capability needs on the set (spec section 7). The server is the authority; this only pre-disables. */
export const CAPABILITY_ROLE = {
  readDraft: 'editor',
  editDraft: 'editor',
  publish: 'publisher',
  haltRollout: 'publisher',
  skipCanary: 'admin',
  rollback: 'admin',
  forcePromote: 'admin',
  editPolicy: 'admin',
} as const satisfies Record<string, ManagedRole>;

export type Capability = keyof typeof CAPABILITY_ROLE;

export function allowed(role: ManagedRole | null | undefined, capability: Capability): boolean {
  return canAtLeast(role, CAPABILITY_ROLE[capability]);
}
