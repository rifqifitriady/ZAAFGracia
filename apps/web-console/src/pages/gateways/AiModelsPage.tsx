import { Cpu, Pencil, Search, Server, Trash2, Plus } from 'lucide-react';
import { useId, useState } from 'react';
import { strings } from '../../i18n/strings';
import { Button } from '../../ui/Button';
import { AiGatewayShell } from './AiGatewayShell';
import { filterModels, formatCount, formatLatency, formatPercent } from './aiGatewayView';
import { sampleAiGateways, sampleModels } from './fixtures/aiGateway';
import { NewGatewayDialog } from './NewGatewayDialog';
import { PreviewDialog } from './shared/PreviewDialog';
import { RowMenu } from './shared/RowMenu';
import styles from './shared/Shared.module.css';

const t = strings.gatewaysMenu.aiModels;
const gatewayName = (id: string) => sampleAiGateways.find((g) => g.id === id)?.name ?? id;

/** AI Gateway, Models: the sample models as a card grid, with a filter and a gateway select. */
export function AiModelsPage() {
  const [query, setQuery] = useState('');
  const [gateway, setGateway] = useState('all');
  const [preview, setPreview] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const searchId = useId();
  const gatewayId = useId();
  const models = filterModels(sampleModels, query, gateway);

  return (
    <AiGatewayShell
      actions={
        <>
          <Button variant="secondary" onPress={() => setCreating(true)}>
            {t.newGateway}
          </Button>
          <Button variant="primary" onPress={() => setPreview(t.exposeAction)}>
            <Plus aria-hidden="true" />
            {t.exposeModel}
          </Button>
        </>
      }
    >
      <div className={styles.toolbar}>
        <label className={styles.search} htmlFor={searchId}>
          <Search aria-hidden="true" />
          <span className="visually-hidden">{t.filter}</span>
          <input id={searchId} type="search" value={query} placeholder={t.filter} onChange={(e) => setQuery(e.target.value)} />
        </label>
        <label className={styles.select} htmlFor={gatewayId}>
          <span className="visually-hidden">{t.gatewaySelect}</span>
          <select id={gatewayId} value={gateway} onChange={(e) => setGateway(e.target.value)}>
            <option value="all">{t.allGateways}</option>
            {sampleAiGateways.map((g) => (
              <option key={g.id} value={g.id}>
                {g.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      <p role="status" className={styles.count}>
        {t.showing(models.length)}
      </p>
      {models.length === 0 ? (
        <p className={styles.empty}>{t.noMatch}</p>
      ) : (
        <ul className={styles.modelGrid} aria-label={t.list}>
          {models.map((model) => (
            <li key={model.id} className={styles.modelCard}>
              <div className={styles.modelHead}>
                <span className={styles.identityIcon} aria-hidden="true">
                  <Cpu />
                </span>
                <RowMenu
                  label={t.modelActions(model.model)}
                  onAction={(id) => setPreview(id === 'edit' ? t.editAction : t.removeAction)}
                  items={[
                    { id: 'edit', label: t.edit, icon: <Pencil aria-hidden="true" /> },
                    { id: 'remove', label: t.remove, icon: <Trash2 aria-hidden="true" />, tone: 'danger' },
                  ]}
                />
              </div>
              <h2>{model.provider}</h2>
              <span className={styles.modelChip}>{model.model}</span>
              <dl className={styles.modelStats}>
                <div>
                  <dt>{t.tokens}</dt>
                  <dd>{formatCount(model.tokens)}</dd>
                </div>
                <div>
                  <dt>{t.errorRate}</dt>
                  <dd>{formatPercent(model.errorRate)}</dd>
                </div>
                <div>
                  <dt>{t.latency}</dt>
                  <dd>{formatLatency(model.averageLatencyMs)}</dd>
                </div>
              </dl>
              <p className={styles.modelFoot}>
                <span>{t.agents(model.agents)}</span>
                <span className={styles.gatewayName}>
                  <Server aria-hidden="true" />
                  <span className="visually-hidden">{t.gateway}: </span>
                  {gatewayName(model.gatewayId)}
                </span>
              </p>
            </li>
          ))}
        </ul>
      )}
      <PreviewDialog isOpen={preview !== null} action={preview ?? ''} onClose={() => setPreview(null)} />
      <NewGatewayDialog isOpen={creating} onClose={() => setCreating(false)} />
    </AiGatewayShell>
  );
}
