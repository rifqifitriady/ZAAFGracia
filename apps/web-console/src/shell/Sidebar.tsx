import { ChevronDown, ChevronRight } from 'lucide-react';
import { useId, useState } from 'react';
import { NavLink, useLocation } from 'react-router';
import { strings } from '../i18n/strings';
import { isGroup, navigation, type NavEntry, type NavGroup, type NavItem } from './nav';
import styles from './Sidebar.module.css';

function ItemLink({ item, onNavigate }: { item: NavItem; onNavigate?: () => void }) {
  const Icon = item.icon;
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

export function Sidebar({ entries = navigation, onNavigate }: { entries?: NavEntry[]; onNavigate?: () => void }) {
  return (
    <nav aria-label={strings.nav.main} className={styles.sidebar}>
      <div className={styles.brand}>
        <span className={styles.logo} aria-hidden="true">
          Z
        </span>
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
