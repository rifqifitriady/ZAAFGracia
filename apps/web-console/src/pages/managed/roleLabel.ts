import { managedStrings } from '../../i18n/managed';
import { roleOn } from '../../managed/ManagedContext';
import type { Me } from '../../managed/types';
import { cleanShort } from '../../managed/untrusted';

export function roleLabel(me: Me, setId: string): string {
  const role = roleOn(me, setId);
  return role ? managedStrings.roles[role] : managedStrings.roles.none;
}

const ROLES = ['viewer', 'editor', 'publisher', 'admin'] as const;

/** A role the server named, for display: our word for a known role, the server's own text (cleaned and cut) for any other. */
export function roleName(role: unknown): string {
  return typeof role === 'string' && (ROLES as readonly string[]).includes(role) ? managedStrings.roles[role as (typeof ROLES)[number]] : cleanShort(role, 40);
}
