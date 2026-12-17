import { Tab, TabList, TabPanel, Tabs, type Key } from 'react-aria-components';
import { Outlet, useLocation, useNavigate } from 'react-router';
import { managedStrings } from '../../i18n/managed';
import { configurationPath } from '../../managed/managedPaths';
import view from '../../ui/DataView.module.css';
import { PageHeader } from '../../ui/PageHeader';

const t = managedStrings.config;

/** The tabs of Configuration, in order. The tab id is the path segment under `/configuration`. */
export const CONFIG_TABS = [
  { id: 'review', label: t.reviewTab },
  { id: 'revisions', label: t.revisionsTab },
  { id: 'rollouts', label: t.rolloutsTab },
  { id: 'policy', label: t.policyTab },
] as const;

/** Configuration > tabs. A tab is a route, so a revision has a link that can be shared. */
export function ConfigurationLayout() {
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const segment = pathname.replace(/^\/configuration\/?/, '').split('/')[0] ?? '';
  const selected = CONFIG_TABS.some((tab) => tab.id === segment) ? segment : CONFIG_TABS[0].id;
  return (
    <>
      <PageHeader title={t.title} />
      <Tabs selectedKey={selected} onSelectionChange={(key: Key) => void navigate(`${configurationPath}/${String(key)}`)}>
        <TabList aria-label={t.tabs} className={view.tabList}>
          {CONFIG_TABS.map((tab) => (
            <Tab key={tab.id} id={tab.id} className={view.tab}>
              {tab.label}
            </Tab>
          ))}
        </TabList>
        {/* The key remounts the panel when the tab changes: react-aria keeps the panel's DOM id from its first
            render, so without it the tab's aria-controls points at an id that no longer exists. */}
        <TabPanel key={selected} id={selected} className={view.tabPanel}>
          <Outlet />
        </TabPanel>
      </Tabs>
    </>
  );
}
