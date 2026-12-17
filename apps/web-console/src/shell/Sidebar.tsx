import { ChevronDown, ChevronRight } from 'lucide-react';
import { useId, useState } from 'react';
import { NavLink, useLocation } from 'react-router';
import mark from '../assets/zaaf-gracia-mark-128.png';
import { strings } from '../i18n/strings';
import { isGroup, navigation, type NavEntry, type NavGroup, type NavItem } from './nav';
import styles from './Sidebar.module.css';

function ItemLink({ item, onNavigate }: { item: NavItem; onNavigate?: () => void }) {
  const Icon = item.icon;
  const reasonId = useId();
  if (item.disabled) {
    // Shown, not hidden, and still focusable: aria-disabled with the reason as visible text.
    return (
      <span role="link" tabIndex={0} aria-disabled="true" aria-describedby={reasonId} className={`${styles.link} ${styles.disabled}`}>
        {Icon && <Icon aria-hidden="true" className={styles.icon} />}
        <span className={styles.label}>
          {item.label}
          <span id={reasonId} className={styles.reason}>
            {item.disabled}
          </span>
        </span>
      </span>
    );
  }
  return (
    <NavLink
      to={item.path}
      end={item.path === '/'}
      className={({ isActive }) => `${styles.link} ${isActive ? styles.active : ''}`}
      onClick={onNavigate}
    >
      {Icon && <Icon aria-hidden="true" className={styles.icon} />}
      <span className={styles.label}>{item.label}</span>
      {item.planned && <span className={styles.planned}>{strings.status.planned}</span>}
      {item.sample && <span className={styles.planned}>{strings.gatewaysMenu.sampleTag}</span>}
    </NavLink>
  );
}

function Group({ group, onNavigate }: { group: NavGroup; onNavigate?: () => void }) {
  const { pathname } = useLocation();
  const containsActive = pathname.startsWith(group.basePath);
  const [expanded, setExpanded] = useState(containsActive);
  const [wasActive, setWasActive] = useState(containsActive);
  // Entering a child route auto-expands the group; afterwards the user's toggle always wins.
  if (containsActive !== wasActive) {
    setWasActive(containsActive);
    if (containsActive) setExpanded(true);
  }
  const Icon = group.icon;
  const panelId = useId();
  return (
    <li>
      <button
        type="button"
        className={`${styles.link} ${styles.groupToggle} ${containsActive ? styles.groupActive : ''}`}
        aria-expanded={expanded}
        aria-controls={panelId}
        onClick={() => setExpanded(!expanded)}
      >
        <Icon aria-hidden="true" className={styles.icon} />
        <span className={styles.label}>{group.label}</span>
        {expanded ? (
          <ChevronDown aria-hidden="true" className={styles.chevron} />
        ) : (
          <ChevronRight aria-hidden="true" className={styles.chevron} />
        )}
      </button>
      <ul id={panelId} className={styles.children} hidden={!expanded}>
        {group.children.map((child) => (
          <li key={child.path}>
            <ItemLink item={child} onNavigate={onNavigate} />
          </li>
        ))}
      </ul>
    </li>
  );
}

/**
 * `rail`: the inset panel beside the workspace (≥ 1200 px), whose current item is a tab cut into
 * the panel. `drawer`: the same content inside the navigation drawer, current item as a pill.
 */
export function Sidebar({
  entries = navigation,
  onNavigate,
  variant = 'rail',
}: {
  entries?: NavEntry[];
  onNavigate?: () => void;
  variant?: 'rail' | 'drawer';
}) {
  return (
    <nav aria-label={strings.nav.main} className={`${styles.sidebar} ${styles[variant]}`}>
      <div className={styles.brand}>
        <img src={mark} alt="" width={40} height={40} className={styles.logo} />
        <span>
          <span className={styles.product}>{strings.product}</span>
          <span className={styles.subtitle}>{strings.productSubtitle}</span>
        </span>
      </div>
      <ul className={styles.list}>
        {entries.map((entry) =>
          isGroup(entry) ? (
            <Group key={entry.basePath} group={entry} onNavigate={onNavigate} />
          ) : (
            <li key={entry.path}>
              <ItemLink item={entry} onNavigate={onNavigate} />
            </li>
          ),
        )}
      </ul>
    </nav>
  );
}
