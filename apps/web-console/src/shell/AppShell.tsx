import { X } from 'lucide-react';
import { useState } from 'react';
import { Dialog, Modal, ModalOverlay } from 'react-aria-components';
import { Outlet } from 'react-router';
import { strings } from '../i18n/strings';
import { LocalBanners } from '../local/LocalBanners';
import { RuntimeBanners } from '../local/RuntimeBanners';
import { Header } from './Header';
import { Sidebar } from './Sidebar';
import styles from './AppShell.module.css';

export function AppShell() {
  const [drawerOpen, setDrawerOpen] = useState(false);
  return (
    <div className={styles.shell}>
      <a href="#main" className={styles.skipLink}>
        {strings.skipToContent}
      </a>
      <aside className={styles.sidebar}>
        <Sidebar />
      </aside>

      <ModalOverlay isOpen={drawerOpen} onOpenChange={setDrawerOpen} isDismissable className={styles.drawerOverlay}>
        <Modal className={styles.drawer}>
          <Dialog aria-label={strings.nav.main} className={styles.drawerDialog}>
            <button type="button" className={styles.closeButton} onClick={() => setDrawerOpen(false)}>
              <X aria-hidden="true" />
              <span className="visually-hidden">{strings.nav.closeMenu}</span>
            </button>
            <Sidebar variant="drawer" onNavigate={() => setDrawerOpen(false)} />
          </Dialog>
        </Modal>
      </ModalOverlay>

      <div className={styles.main}>
        <Header onOpenMenu={() => setDrawerOpen(true)} />
        <main id="main" tabIndex={-1} className={styles.content}>
          <RuntimeBanners />
          <LocalBanners />
          <Outlet />
        </main>
      </div>
    </div>
  );
}
