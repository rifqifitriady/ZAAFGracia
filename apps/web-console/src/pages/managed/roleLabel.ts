import { managedStrings } from '../../i18n/managed';
import { roleOn } from '../../managed/ManagedContext';
import type { Me } from '../../managed/types';
import { cleanShort } from '../../managed/untrusted';

export function roleLabel(me: Me, setId: string): string {
  const role = roleOn(me, setId);
  return role ? roleName(role) : managedStrings.roles.none;
}

const ROLES = ['viewer', 'editor', 'publisher', 'admin'] as const;
type KnownRole = (typeof ROLES)[number];

/**
 * A role the server named, for display: our word for a known role, the server's own text (cleaned and cut) for any other.
 * The lookup is of the table's own properties only: a server string such as `__proto__` or `constructor` must never
 * reach a member inherited from `Object.prototype`.
 */
export function roleName(role: unknown): string {
  if (typeof role === 'string' && (ROLES as readonly string[]).includes(role) && Object.hasOwn(managedStrings.roles, role)) {
    return managedStrings.roles[role as KnownRole];
  }
  return cleanShort(role, 40);
}
