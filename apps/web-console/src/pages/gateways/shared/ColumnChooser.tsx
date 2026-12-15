import { Check, Columns3 } from 'lucide-react';
import { Menu, MenuItem, MenuTrigger, Popover, type Selection } from 'react-aria-components';
import { strings } from '../../../i18n/strings';
import { Button } from '../../../ui/Button';
import menu from '../../../shell/UserMenu.module.css';
import styles from './Shared.module.css';

const t = strings.gatewaysMenu.common;

export interface ChooserColumn {
  id: string;
  label: string;
  /** Always shown; its menu item is disabled. */
  required?: boolean;
}

/** The column chooser button of a table: a multi-select menu. `visible` and `onChange` use column ids. */
export function ColumnChooser({
  columns,
  visible,
  onChange,
}: {
  columns: ChooserColumn[];
  visible: string[];
  onChange: (visible: string[]) => void;
}) {
  const onSelectionChange = (selection: Selection) => {
    const chosen = selection === 'all' ? columns.map((c) => c.id) : [...selection].map(String);
    // Required columns cannot be switched off, whatever the menu reports.
    onChange(columns.filter((c) => c.required || chosen.includes(c.id)).map((c) => c.id));
  };
  return (
    <MenuTrigger>
      <Button variant="secondary" aria-label={t.chooseColumns}>
        <Columns3 aria-hidden="true" />
      </Button>
      <Popover className={menu.popover} placement="bottom end" offset={4}>
        <Menu
          className={menu.menu}
          aria-label={t.columnsGroup}
          selectionMode="multiple"
          selectedKeys={new Set(visible)}
          onSelectionChange={onSelectionChange}
        >
          {columns.map((column) => (
            <MenuItem key={column.id} id={column.id} textValue={column.label} isDisabled={column.required} className={menu.item}>
              {({ isSelected }) => (
                <>
                  {column.label}
                  {isSelected && <Check aria-hidden="true" className={styles.menuCheck} />}
                </>
              )}
            </MenuItem>
          ))}
        </Menu>
      </Popover>
    </MenuTrigger>
  );
}
