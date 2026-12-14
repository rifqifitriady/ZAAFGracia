import { ChevronDown, FlaskConical, KeyRound, LogOut } from 'lucide-react';
import { Button as AriaButton, Menu, MenuItem, MenuTrigger, Popover, type Key } from 'react-aria-components';
import { strings } from '../i18n/strings';
import { useLocalSession, type ConsoleRole } from '../local/session';
import { useLogout } from './useLogout';
import styles from './UserMenu.module.css';

/** Up to two initials from a user name: "admin" → "A", "rifqi.fitriady" → "RF". */
export function initials(name: string): string {
  const parts = name.split(/[\s._@-]+/).filter(Boolean);
  const letters = parts.slice(0, 2).map((part) => [...part][0]!.toUpperCase());
  return letters.join('') || '?';
}

/** Generated initials avatar on the brand colour; no photos. */
export function Avatar({ name }: { name: string }) {
  return (
    <span className={styles.avatar} aria-hidden="true">
      {initials(name)}
    </span>
  );
}

/** Name and role level. The role is a value so C1/RBAC can supply real roles later. */
export function UserBadge({ user, role }: { user: string; role: ConsoleRole }) {
  return (
    <>
      <Avatar name={user} />
      <span className={styles.text}>
        <span className={styles.name}>
          <span className="visually-hidden">{strings.shell.signedInAs}</span> {user}
        </span>{' '}
        <span className={styles.role}>{strings.shell.roles[role]}</span>
      </span>
    </>
  );
}

/** Top right of the top bar: the signed-in user and their menu (U2), or the example-mode note (U1). */
export function UserMenu() {
  const session = useLocalSession();
  const { logout, busy, dialog } = useLogout();

  if (!session) {
    return (
      <p className={styles.example}>
        <span className={`${styles.avatar} ${styles.avatarMuted}`} aria-hidden="true">
          <FlaskConical />
        </span>
        <span className={styles.exampleText}>{strings.shell.exampleNotSignedIn}</span>
      </p>
    );
  }

  const onAction = (key: Key) => {
    if (key === 'password') session.changePassword?.();
    if (key === 'logout') void logout();
  };

  return (
    <>
      <MenuTrigger>
        <AriaButton className={styles.trigger} isDisabled={busy}>
          <UserBadge user={session.user} role={session.role} />
          <ChevronDown aria-hidden="true" className={styles.chevron} />
        </AriaButton>
        <Popover className={styles.popover} placement="bottom end" offset={8}>
          <Menu className={styles.menu} aria-label={strings.shell.userMenu} onAction={onAction}>
            {session.changePassword && (
              <MenuItem id="password" className={styles.item} textValue={strings.shell.changePassword}>
                <KeyRound aria-hidden="true" />
                {strings.shell.changePassword}
              </MenuItem>
            )}
            <MenuItem id="logout" className={styles.item} textValue={strings.local.logout}>
              <LogOut aria-hidden="true" />
              {strings.local.logout}
            </MenuItem>
          </Menu>
        </Popover>
      </MenuTrigger>
      {dialog}
    </>
  );
}
