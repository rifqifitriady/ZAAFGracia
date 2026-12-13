import type { GatewayConfig } from '../contract/native-config';

export type ChangeKind = 'added' | 'changed' | 'removed';
export type ChangeGroup = 'listener' | 'route' | 'upstream' | 'policy' | 'plugin' | 'setting';

export interface DraftChange {
  group: ChangeGroup;
  /** Resource ID, or the `spec` key for a gateway setting (for example `timeouts`). */
  id: string;
  change: ChangeKind;
}

type Spec = GatewayConfig['spec'];
const LISTS = [
  ['listener', 'listeners'],
  ['route', 'routes'],
  ['upstream', 'backends'],
  ['policy', 'policies'],
  ['plugin', 'plugins'],
] as const satisfies ReadonlyArray<readonly [ChangeGroup, keyof Spec]>;

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

function diffList(group: ChangeGroup, base: Array<{ id: string }>, draft: Array<{ id: string }>): DraftChange[] {
  const before = new Map(base.map((item) => [item.id, item]));
  const after = new Set(draft.map((item) => item.id));
  const changes: DraftChange[] = [];
  for (const item of draft) {
    const old = before.get(item.id);
    if (!old) changes.push({ group, id: item.id, change: 'added' });
    else if (!same(old, item)) changes.push({ group, id: item.id, change: 'changed' });
  }
  for (const item of base) if (!after.has(item.id)) changes.push({ group, id: item.id, change: 'removed' });
  return changes;
}

/**
 * What the draft changes compared with its base (the bundled example, or the --config base file),
 * per resource ID. Everything else in `spec` is reported per top-level key as a changed setting.
 * A renamed resource shows as removed plus added, which is what the gateway will see.
 */
export function diffDraft(base: GatewayConfig, draft: GatewayConfig): DraftChange[] {
  const changes = LISTS.flatMap(([group, key]) => diffList(group, base.spec[key], draft.spec[key]));
  const listKeys = new Set<string>(LISTS.map(([, key]) => key));
  const settingKeys = [...new Set([...Object.keys(base.spec), ...Object.keys(draft.spec)])].filter((k) => !listKeys.has(k));
  for (const key of settingKeys) {
    if (!same(base.spec[key as keyof Spec], draft.spec[key as keyof Spec])) {
      changes.push({ group: 'setting', id: key, change: 'changed' });
    }
  }
  if (!same(base.metadata, draft.metadata)) changes.push({ group: 'setting', id: 'metadata', change: 'changed' });
  return changes;
}
