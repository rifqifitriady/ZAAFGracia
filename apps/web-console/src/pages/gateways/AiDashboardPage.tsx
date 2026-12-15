import { Plus, RefreshCw } from 'lucide-react';
import { useId, useMemo, useState, type ReactNode } from 'react';
import { strings } from '../../i18n/strings';
import { Button } from '../../ui/Button';
import card from '../../ui/Card.module.css';
import { AiGatewayShell } from './AiGatewayShell';
import { formatCount, formatUsd } from './aiGatewayView';
import { BarColumns, BarList, DonutChart, LineChart, StackedColumns } from './charts/Charts';
import { dashboardFor, timeRanges, type TimeRange } from './fixtures/aiGateway';
import { PreviewDialog } from './shared/PreviewDialog';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.aiDashboard;

function Tile({ title, wide = false, children }: { title: string; wide?: boolean; children: ReactNode }) {
  const id = useId();
  return (
    <section className={`${card.card} ${styles.tile} ${wide ? styles.tileWide : ''}`} aria-labelledby={id}>
      <h2 id={id} className={card.cardTitle}>
        {title}
      </h2>
      {children}
    </section>
  );
}

/** AI Gateway, Dashboard: seven tiles of sample usage, with a time range. Nothing is fetched. */
export function AiDashboardPage() {
  const [range, setRange] = useState<TimeRange>('24h');
  const [refreshed, setRefreshed] = useState(false);
  const [preview, setPreview] = useState(false);
  const rangeId = useId();
  const data = useMemo(() => dashboardFor(range), [range]);

  return (
    <AiGatewayShell
      actions={
        <>
          <Button variant="primary" onPress={() => setPreview(true)}>
            <Plus aria-hidden="true" />
            {t.newTile}
          </Button>
          <label className={styles.select} htmlFor={rangeId}>
            <span className="visually-hidden">{t.timeRange}</span>
            <select
              id={rangeId}
              value={range}
              onChange={(e) => {
                setRange(e.target.value as TimeRange);
                setRefreshed(false);
              }}
            >
              {timeRanges.map((value) => (
                <option key={value} value={value}>
                  {t.ranges[value]}
                </option>
              ))}
            </select>
          </label>
          <Button variant="secondary" onPress={() => setRefreshed(true)}>
            <RefreshCw aria-hidden="true" />
            {t.refresh}
          </Button>
        </>
      }
    >
      <p role="status" className={refreshed ? styles.count : 'visually-hidden'}>
        {refreshed ? t.refreshed : ''}
      </p>
      <div className={styles.tiles}>
        <Tile title={t.tiles.modelUsage}>
          <BarList label={t.tiles.modelUsage} data={data.modelUsage} />
        </Tile>
        <Tile title={t.tiles.providerUsage}>
          <BarColumns label={t.tiles.providerUsage} data={data.providerUsage} />
        </Tile>
        <Tile title={t.tiles.statusCodes}>
          <DonutChart label={t.tiles.statusCodes} data={data.statusCodes} />
        </Tile>
        <Tile title={t.tiles.security}>
          <StackedColumns
            label={t.securityBy}
            seriesNames={[t.status400, t.status429]}
            rows={data.security.map((row) => ({
              label: row.route,
              parts: [
                { name: t.status400, value: row.status400 },
                { name: t.status429, value: row.status429 },
              ],
            }))}
          />
        </Tile>
        <Tile title={t.tiles.tokens} wide>
          <LineChart label={t.tiles.tokens} times={data.tokens.times} series={data.tokens.series} format={formatCount} />
        </Tile>
        <Tile title={t.tiles.consumerTokens}>
          <BarList label={t.tiles.consumerTokens} data={data.consumerTokens} format={formatCount} />
        </Tile>
        <Tile title={t.tiles.consumerCost}>
          <BarList label={t.tiles.consumerCost} data={data.consumerCost} format={formatUsd} />
        </Tile>
      </div>
      <PreviewDialog isOpen={preview} action={t.newTileAction} onClose={() => setPreview(false)} />
    </AiGatewayShell>
  );
}
