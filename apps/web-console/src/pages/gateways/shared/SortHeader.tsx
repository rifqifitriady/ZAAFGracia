import { ArrowDown, ArrowUp, ArrowUpDown } from 'lucide-react';
import { strings } from '../../../i18n/strings';
import styles from './Shared.module.css';

export type SortDirection = 'asc' | 'desc';

/** A sortable column header: a button inside the th, with `aria-sort` on the th while it is the sorted one. */
export function SortHeader({
  label,
  active,
  direction,
  onSort,
  className,
}: {
  label: string;
  active: boolean;
  direction: SortDirection;
  onSort: () => void;
  className?: string;
}) {
  const Icon = !active ? ArrowUpDown : direction === 'asc' ? ArrowUp : ArrowDown;
  return (
    <th scope="col" className={className} aria-sort={active ? (direction === 'asc' ? 'ascending' : 'descending') : undefined}>
      <button type="button" className={styles.sortButton} aria-label={strings.gatewaysMenu.common.sortBy(label)} onClick={onSort}>
        {label}
        <Icon aria-hidden="true" />
      </button>
    </th>
  );
}
