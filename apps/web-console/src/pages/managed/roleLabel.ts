import { managedStrings } from '../../i18n/managed';
import { roleOn } from '../../managed/ManagedContext';
import type { Me } from '../../managed/types';

export function roleLabel(me: Me, setId: string): string {
  const role = roleOn(me, setId);
  return role ? managedStrings.roles[role] : managedStrings.roles.none;
}
