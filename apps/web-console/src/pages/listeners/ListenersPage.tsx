import { EthernetPort, Pencil } from 'lucide-react';
import { Link } from 'react-router';
import { useDraft } from '../../draft/DraftProvider';
import { strings } from '../../i18n/strings';
import { listenerEditPath } from '../../paths';
import buttonStyles from '../../ui/Button.module.css';
import { PageHeader } from '../../ui/PageHeader';
import r from '../../ui/ResourceList.module.css';
import { clientIpSummary } from './listenerForm';

const t = strings.listeners;

export function ListenersPage() {
  const { draft } = useDraft();
  const listeners = draft.spec.listeners;
  return (
    <>
      <PageHeader title={t.title} />
      {listeners.length === 0 ? (
        <p className={r.empty}>{t.empty}</p>
      ) : (
        <ul className={r.list}>
          {listeners.map((listener) => (
            <li key={listener.id} className={r.item}>
              <div className={r.ticket}>
                <div className={r.identity}>
                  <span className={r.tile} aria-hidden="true">
                    <EthernetPort />
                  </span>
                  <div className={r.titleBlock}>
                    <h2 className={r.itemTitle}>{listener.id}</h2>
                  </div>
                </div>
                <dl className={r.facts}>
                  <div>
                    <dt>{t.address}</dt>
                    <dd className="mono">{listener.address}</dd>
                  </div>
                  <div>
                    <dt>{t.protocol}</dt>
                    <dd>{listener.protocol}</dd>
                  </div>
                  <div>
                    <dt>{t.http2}</dt>
                    <dd>{listener.http2 ? t.yes : t.no}</dd>
                  </div>
                  <div>
                    <dt>{t.tls}</dt>
                    <dd>{listener.tls ? t.tlsFiles : t.tlsNone}</dd>
                  </div>
                  <div>
                    <dt>{t.clientIp}</dt>
                    <dd>{clientIpSummary(listener)}</dd>
                  </div>
                </dl>
                <div className={r.actions}>
                  <Link
                    to={listenerEditPath(listener.id)}
                    className={`${buttonStyles.button} ${buttonStyles.secondary}`}
                    aria-label={`${t.edit} ${listener.id}`}
                  >
                    <Pencil aria-hidden="true" />
                    {t.edit}
                  </Link>
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}
