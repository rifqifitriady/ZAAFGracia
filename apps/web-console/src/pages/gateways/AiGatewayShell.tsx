import type { ReactNode } from 'react';
import { NavLink } from 'react-router';
import { strings } from '../../i18n/strings';
import { aiGatewayConsumptionPath, aiGatewayDashboardPath, aiGatewayPath } from '../../paths';
import { PageHeader } from '../../ui/PageHeader';
import { SampleBadge, SampleNote, WillDoCard } from './shared/SampleNotice';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.aiGateway;

/** What the three AI Gateway views share: header with the sample badge, the note, the view links and the plan card. */
export function AiGatewayShell({ actions, children }: { actions?: ReactNode; children: ReactNode }) {
  return (
    <>
      <PageHeader title={t.title} badges={<SampleBadge />} actions={actions} />
      <SampleNote area={t.area} />
      <nav aria-label={t.views} className={styles.viewNav}>
        <NavLink to={aiGatewayPath} end className={styles.viewLink}>
          {t.modelsView}
        </NavLink>
        <NavLink to={aiGatewayDashboardPath} className={styles.viewLink}>
          {t.dashboardView}
        </NavLink>
        <NavLink to={aiGatewayConsumptionPath} className={styles.viewLink}>
          {t.consumptionView}
        </NavLink>
      </nav>
      {children}
      <WillDoCard description={t.willDo} prerequisites={t.prerequisites} />
    </>
  );
}
