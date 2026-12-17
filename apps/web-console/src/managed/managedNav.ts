import { Activity as ActivityIcon, Boxes, Settings } from 'lucide-react';
import { managedStrings } from '../i18n/managed';
import { navigation, type NavEntry, type NavGroup, type NavItem } from '../shell/nav';
import { canAtLeast } from './roles';
import type { ManagedRole } from './types';

const n = managedStrings.nav;

/** Why an editor entry is disabled: the role comes first; with the role, editing itself is not available yet (U3m-b). */
export function editReason(role: ManagedRole | null): string {
  return canAtLeast(role, 'editor') ? n.editNotYet : n.editNeedsEditor(role ?? 'none');
}

const EDITOR_PATHS = new Set(['/routes', '/upstreams', '/policies', '/reverse-proxy/entrypoints']);

const adapt = (entry: NavEntry, role: ManagedRole | null): NavEntry => {
  if ('children' in entry) {
    const group: NavGroup = { ...entry, children: entry.children.map((child) => adaptItem(child, role)) };
    return group;
  }
  return adaptItem(entry, role);
};

function adaptItem(item: NavItem, role: ManagedRole | null): NavItem {
  if (item.path === '/traffic') return { ...item, disabled: n.trafficNotYet };
  if (EDITOR_PATHS.has(item.path)) return { ...item, disabled: editReason(role) };
  // Settings has a real page in managed mode ("My access"), so it is no longer planned.
  if (item.path === '/settings') return { label: item.label, path: item.path, icon: item.icon };
  return item;
}

/** The sidebar inside a deployment set: the local entries with managed states (spec section 8). */
export function setNavigation(role: ManagedRole | null): NavEntry[] {
  return navigation.map((entry) => adapt(entry, role));
}

/** The sidebar outside a set: the set list, the audit trail of every visible set, and My access. */
export const rootNavigation: NavEntry[] = [
  { label: 'Deployment sets', path: '/', icon: Boxes },
  { label: 'Activity', path: '/activity', icon: ActivityIcon },
  { label: 'Settings', path: '/settings', icon: Settings },
];
