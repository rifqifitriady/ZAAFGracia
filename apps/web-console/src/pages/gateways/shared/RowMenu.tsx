import { ChevronDown, EllipsisVertical } from 'lucide-react';
import type { ReactNode } from 'react';
import { Menu, MenuItem, MenuTrigger, Popover, type Key } from 'react-aria-components';
import { Button } from '../../../ui/Button';
import menu from '../../../shell/UserMenu.module.css';
import styles from './Shared.module.css';

export interface RowMenuItem {
  id: string;
  label: string;
  icon?: ReactNode;
  tone?: 'danger';
  isDisabled?: boolean;
}

/** The "⋮" actions menu of a table row or card: a labelled button that opens a React Aria menu. */
export function RowMenu({
  label,
  items,
  onAction,
  triggerText,
}: {
  label: string;
  items: RowMenuItem[];
  onAction: (id: string) => void;
  /** Draws a text button ("Actions ▾") instead of the "⋮" icon; `label` is still the menu's name. */
  triggerText?: string;
}) {
  return (
    <MenuTrigger>
      {triggerText ? (
        <Button variant="secondary">
          {triggerText}
          <ChevronDown aria-hidden="true" />
        </Button>
      ) : (
        <Button variant="quiet" aria-label={label}>
          <EllipsisVertical aria-hidden="true" />
        </Button>
      )}
      <Popover className={menu.popover} placement="bottom end" offset={4}>
        <Menu className={menu.menu} aria-label={label} onAction={(key: Key) => onAction(String(key))}>
          {items.map((item) => (
            <MenuItem
              key={item.id}
              id={item.id}
              textValue={item.label}
              isDisabled={item.isDisabled}
              className={`${menu.item} ${item.tone === 'danger' ? styles.danger : ''}`}
            >
              {item.icon}
              {item.label}
            </MenuItem>
          ))}
        </Menu>
      </Popover>
    </MenuTrigger>
  );
}
