import { Search } from 'lucide-react';
import { useMemo, useState } from 'react';
import { ComboBox, Input, Label, ListBox, ListBoxItem, Popover, type Key } from 'react-aria-components';
import { useNavigate } from 'react-router';
import { useDraft } from '../draft/DraftProvider';
import { strings } from '../i18n/strings';
import { isReadOnlyPolicyKind, policyKindLabel } from '../pages/policies/policyKind';
import { policiesPath, policyEditPath, routePath, upstreamEditPath } from '../paths';
import styles from './FindInDraft.module.css';

interface Found {
  key: string;
  kind: keyof typeof strings.shell.findKind;
  id: string;
  detail: string;
  href: string;
}

const MAX_RESULTS = 8;

/** The top bar's search: finds a route, upstream or policy in the draft by ID or detail and opens it. */
export function FindInDraft() {
  const { spec } = useDraft().draft;
  const navigate = useNavigate();
  const [query, setQuery] = useState('');

  const all = useMemo<Found[]>(
    () => [
      ...spec.routes.map((r) => ({
        key: `route:${r.id}`,
        kind: 'route' as const,
        id: r.id,
        detail: [...r.hostnames, ...r.matches.map((m) => m.path.value)].join(' '),
        href: routePath(r.id),
      })),
      ...spec.backends.map((b) => ({
        key: `upstream:${b.id}`,
        kind: 'upstream' as const,
        id: b.id,
        detail: b.endpoints.map((e) => e.address).join(' '),
        href: upstreamEditPath(b.id),
      })),
      ...spec.policies.map((p) => ({
        key: `policy:${p.id}`,
        kind: 'policy' as const,
        id: p.id,
        detail: policyKindLabel(p.kind),
        // A read-only policy has no editor: its hit opens the list.
        href: isReadOnlyPolicyKind(p.kind) ? policiesPath : policyEditPath(p.id),
      })),
    ],
    [spec],
  );

  const needle = query.trim().toLowerCase();
  const found = needle === '' ? [] : all.filter((f) => `${f.id} ${f.detail}`.toLowerCase().includes(needle)).slice(0, MAX_RESULTS);

  const open = (key: Key | null) => {
    const hit = all.find((f) => f.key === key);
    if (!hit) return;
    setQuery('');
    navigate(hit.href);
  };

  return (
    <ComboBox
      className={styles.find}
      items={found}
      inputValue={query}
      onInputChange={setQuery}
      selectedKey={null}
      onSelectionChange={open}
      menuTrigger="input"
      // The empty state shows only while there is a query, so clearing the query after a pick closes the list.
      allowsEmptyCollection={needle !== ''}
    >
      <Label className="visually-hidden">{strings.shell.find}</Label>
      <div className={styles.field}>
        <Input className={styles.input} placeholder={strings.shell.find} />
        <Search aria-hidden="true" className={styles.icon} />
      </div>
      <Popover className={styles.popover} placement="bottom start" offset={8}>
        <ListBox<Found>
          className={styles.list}
          renderEmptyState={() => <p className={styles.empty}>{strings.shell.findEmpty}</p>}
        >
          {(item) => (
            <ListBoxItem id={item.key} textValue={item.id} className={styles.item}>
              <span className={styles.kind}>{strings.shell.findKind[item.kind]}</span>
              <span className={styles.itemId}>{item.id}</span>
              {item.detail && <span className={styles.detail}>{item.detail}</span>}
            </ListBoxItem>
          )}
        </ListBox>
      </Popover>
    </ComboBox>
  );
}
