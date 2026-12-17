import { X } from 'lucide-react';
import { useState, type ReactNode } from 'react';
import { Dialog, Modal, ModalOverlay } from 'react-aria-components';
import { Outlet } from 'react-router';
import { strings } from '../i18n/strings';
import { LocalBanners } from '../local/LocalBanners';
import { RuntimeBanners } from '../local/RuntimeBanners';
import { Header } from './Header';
import { Sidebar } from './Sidebar';
import styles from './AppShell.module.css';

/** Managed mode swaps the sidebar, the top bar and the banners; local and example mode use the defaults. */
export interface ShellParts {
  sidebar?: (variant: 'rail' | 'drawer', onNavigate: (() => void) | undefined) => ReactNode;
  header?: (onOpenMenu: () => void) => ReactNode;
  banners?: ReactNode;
}

export function AppShell({ sidebar, header, banners }: ShellParts = {}) {
  const [drawerOpen, setDrawerOpen] = useState(false);
  const renderSidebar = sidebar ?? ((variant, onNavigate) => <Sidebar variant={variant} onNavigate={onNavigate} />);
  return (
    <div className={styles.shell}>
      <a href="#main" className={styles.skipLink}>
        {strings.skipToContent}
      </a>
      <aside className={styles.sidebar}>{renderSidebar('rail', undefined)}</aside>

      <ModalOverlay isOpen={drawerOpen} onOpenChange={setDrawerOpen} isDismissable className={styles.drawerOverlay}>
        <Modal className={styles.drawer}>
          <Dialog aria-label={strings.nav.main} className={styles.drawerDialog}>
            <button type="button" className={styles.closeButton} onClick={() => setDrawerOpen(false)}>
              <X aria-hidden="true" />
              <span className="visually-hidden">{strings.nav.closeMenu}</span>
            </button>
            {renderSidebar('drawer', () => setDrawerOpen(false))}
          </Dialog>
        </Modal>
      </ModalOverlay>

      <div className={styles.main}>
        {header ? header(() => setDrawerOpen(true)) : <Header onOpenMenu={() => setDrawerOpen(true)} />}
        <main id="main" tabIndex={-1} className={styles.content}>
          {banners ?? (
            <>
              <RuntimeBanners />
              <LocalBanners />
            </>
          )}
          <Outlet />
        </main>
      </div>
    </div>
  );
}
