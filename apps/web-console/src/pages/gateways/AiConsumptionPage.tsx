import { useId, useState } from 'react';
import { strings } from '../../i18n/strings';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import view from '../../ui/DataView.module.css';
import { AiGatewayShell } from './AiGatewayShell';
import { flowTotals, formatCount, formatLatency } from './aiGatewayView';
import { flowRequests } from './fixtures/aiGateway';
import chartStyles from './charts/Charts.module.css';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.aiConsumption;

// Drawing geometry, in the SVG's own units.
const AGENT = { x: 20, width: 190, height: 44 };
const PROVIDER = { x: 450, width: 300, height: 56 };
/** Vertical room per provider box and per agent box; the drawing is as tall as the longer column needs. */
const PROVIDER_ROW = 72;
const AGENT_ROW = 56;

/** AI Gateway, Consumption flow: agents on the left, providers on the right, a line per connection. */
export function AiConsumptionPage() {
  const totals = flowTotals();
  const [open, setOpen] = useState(false);
  const tableId = useId();
  const height = Math.max(totals.providers.length * PROVIDER_ROW, totals.agents.length * AGENT_ROW);
  const agentY = (i: number) => (height / totals.agents.length) * (i + 0.5);
  const providerY = (j: number) => (height / totals.providers.length) * (j + 0.5);
  const grand = totals.agents.reduce((sum, a) => sum + a.requests, 0);

  return (
    <AiGatewayShell>
      <section className={card.card}>
        <div className={styles.flowHeader}>
          <h2 className={card.cardTitle}>{t.last30}</h2>
          <p className={styles.count}>{t.notRefreshing}</p>
        </div>
        <div className={styles.flowScroll} role="region" aria-label={t.diagramRegion} tabIndex={0}>
          <svg
            viewBox={`0 0 780 ${height}`}
            className={styles.flowSvg}
            role="img"
            aria-label={t.summary(totals.agents.length, totals.providers.length, formatCount(grand))}
          >
            {totals.links.map((link) => {
              const x1 = AGENT.x + AGENT.width;
              const y1 = agentY(link.agent);
              const y2 = providerY(link.provider);
              const mid = (x1 + PROVIDER.x) / 2;
              return (
                <path
                  key={`${link.agent}-${link.provider}`}
                  d={`M ${x1} ${y1} C ${mid} ${y1} ${mid} ${y2} ${PROVIDER.x} ${y2}`}
                  className={styles.flowLink}
                  strokeWidth={1 + (5 * link.requests) / totals.max}
                />
              );
            })}
            {totals.agents.map((agent, i) => (
              <g key={agent.name}>
                <rect x={AGENT.x} y={agentY(i) - AGENT.height / 2} width={AGENT.width} height={AGENT.height} rx={10} className={styles.flowBox} />
                <text x={AGENT.x + 16} y={agentY(i) + 5} className={styles.flowName}>
                  {agent.name}
                </text>
                <circle cx={AGENT.x + AGENT.width} cy={agentY(i)} r={3} className={styles.flowDot} />
              </g>
            ))}
            {totals.providers.map((provider, j) => (
              <g key={provider.id}>
                <rect x={PROVIDER.x} y={providerY(j) - PROVIDER.height / 2} width={PROVIDER.width} height={PROVIDER.height} rx={10} className={styles.flowBox} />
                <text x={PROVIDER.x + 16} y={providerY(j) - 4} className={styles.flowName}>
                  {provider.name}
                </text>
                <text x={PROVIDER.x + 16} y={providerY(j) + 14} className={styles.flowStat}>
                  {t.providerStat(formatCount(provider.requests), formatLatency(provider.averageLatencyMs))}
                </text>
                <circle cx={PROVIDER.x} cy={providerY(j)} r={3} className={styles.flowDot} />
              </g>
            ))}
          </svg>
        </div>
        <Button variant="quiet" aria-expanded={open} aria-controls={tableId} onPress={() => setOpen((v) => !v)}>
          {open ? t.hideTable : t.showTable}
        </Button>
        <div id={tableId}>
          {open && (
            <div className={`${view.tableWrap} ${chartStyles.tableBox}`} role="region" aria-label={t.tableRegion} tabIndex={0}>
              <table className={view.table}>
                <caption>{t.tableTitle}</caption>
                <thead>
                  <tr>
                    <th scope="col">{t.agent}</th>
                    {totals.providers.map((p) => (
                      <th key={p.id} scope="col">
                        {p.name}
                      </th>
                    ))}
                    <th scope="col">{t.total}</th>
                  </tr>
                </thead>
                <tbody>
                  {totals.agents.map((agent, i) => (
                    <tr key={agent.name}>
                      <th scope="row">{agent.name}</th>
                      {flowRequests[i]!.map((requests, j) => (
                        <td key={j}>{formatCount(requests)}</td>
                      ))}
                      <td>{formatCount(agent.requests)}</td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <th scope="row">{t.total}</th>
                    {totals.providers.map((p) => (
                      <td key={p.id}>{formatCount(p.requests)}</td>
                    ))}
                    <td>{formatCount(grand)}</td>
                  </tr>
                </tfoot>
              </table>
            </div>
          )}
        </div>
      </section>
    </AiGatewayShell>
  );
}
