import { ChevronDown, LogOut, Menu as MenuIcon, UserRound } from 'lucide-react';
import { Button as AriaButton, Menu, MenuItem, MenuTrigger, Popover, type Key } from 'react-aria-components';
import { useNavigate } from 'react-router';
import { managedStrings } from '../i18n/managed';
import { strings } from '../i18n/strings';
import { Avatar } from '../shell/UserMenu';
import headerStyles from '../shell/Header.module.css';
import userStyles from '../shell/UserMenu.module.css';
import { Badge } from '../ui/Badge';
import { Button } from '../ui/Button';
import { DisabledWithReason } from './DisabledWithReason';
import { DraftBar } from './DraftBar';
import type { ManagedSessionValue } from './ManagedContext';
import { reviewTabPath } from './managedPaths';
import { allowed } from './roles';
import { setHref } from './safeUrl';
import { roleName } from '../pages/managed/roleLabel';
import { UntrustedText } from './untrusted';
import styles from './Managed.module.css';

const t = managedStrings;

export function ManagedHeader({ value, onOpenMenu, signingOut }: { value: ManagedSessionValue; onOpenMenu: () => void; signingOut: boolean }) {
  const roleText = value.role ? roleName(value.role) : t.roles.none;
  const navigate = useNavigate();
  const onAction = (key: Key) => {
    // My access is a page of the set the user is in (or of the root): the router's basename already says which.
    if (key === 'access') void navigate('/settings');
    if (key === 'logout') void value.logout();
  };
  return (
    <header className={headerStyles.header}>
      <div className={headerStyles.topBar}>
        <button type="button" className={headerStyles.menuButton} onClick={onOpenMenu}>
          <MenuIcon aria-hidden="true" />
          <span className="visually-hidden">{strings.nav.openMenu}</span>
        </button>
        <div className={headerStyles.context}>
          <p className={headerStyles.workspace}>{t.shell.workspace}</p>
          <div className={headerStyles.badges}>
            <label className={styles.switcher}>
              <span className="visually-hidden">{t.shell.setSwitcher}</span>
              <select
                value={value.set?.name ?? ''}
                onChange={(event) => value.assign(setHref(event.target.value))}
              >
                <option value="">{t.shell.allSets}</option>
                {value.sets.map((s) => (
                  <option key={s.id} value={s.name}>
                    {s.name}
                  </option>
                ))}
              </select>
            </label>
            {(value.set || value.role) && <Badge tone="primary">{t.shell.roleOnSet(roleText)}</Badge>}
          </div>
        </div>
        <div className={headerStyles.user}>
          <MenuTrigger>
            <AriaButton className={userStyles.trigger} isDisabled={signingOut}>
              <Avatar name={value.display} />
              <span className={userStyles.text}>
                <span className={userStyles.name}>
                  <span className="visually-hidden">{strings.shell.signedInAs}</span> <UntrustedText value={value.display} />
                </span>
              </span>
              <ChevronDown aria-hidden="true" className={userStyles.chevron} />
            </AriaButton>
            <Popover className={userStyles.popover} placement="bottom end" offset={8}>
              <Menu className={userStyles.menu} aria-label={t.shell.userMenu} onAction={onAction}>
                <MenuItem id="access" className={userStyles.item} textValue={t.shell.myAccess}>
                  <UserRound aria-hidden="true" />
                  {t.shell.myAccess}
                </MenuItem>
                <MenuItem id="logout" className={userStyles.item} textValue={t.signIn.signOut}>
                  <LogOut aria-hidden="true" />
                  {t.signIn.signOut}
                </MenuItem>
              </Menu>
            </Popover>
          </MenuTrigger>
        </div>
      </div>
      {value.set && (
        <div className={headerStyles.draftBar}>
          {value.canAtLeast('editor') && <DraftBar />}
          <div className={headerStyles.actions}>
            {allowed(value.role, 'publish') ? (
              <Button variant="primary" onPress={() => navigate(reviewTabPath)}>
                {t.shell.publish}
              </Button>
            ) : (
              <DisabledWithReason variant="primary" reason={t.roles.requires('publisher', value.role ?? 'none')}>
                {t.shell.publish}
              </DisabledWithReason>
            )}
          </div>
        </div>
      )}
    </header>
  );
}
