import { Link } from 'react-router';
import { strings } from '../../i18n/strings';
import { routePath, upstreamEditPath } from '../../paths';
import { formatMetrics, formatShare, serviceTransport, type TopoService, type TrafficFeed } from '../../traffic/topology';
import { Badge } from '../../ui/Badge';
import styles from './TopologyTable.module.css';

const t = strings.traffic;

/** One card per upstream: where it is, its instances with weight bars, who sends traffic to it, and its live line. */
export function UpstreamCards({ services, feed }: { services: TopoService[]; feed?: TrafficFeed }) {
  return (
    <div className={styles.upstreamSection}>
      <h3 className={styles.subtitle}>{t.upstreamsTitle}</h3>
      <ul className={styles.cards}>
        {services.map((service) => {
          const live = formatMetrics(feed?.backends?.[service.id]);
          return (
            <li
              key={service.id}
              data-testid={`upstream-${service.id}`}
              aria-label={t.service(service.id)}
              className={service.missing ? `${styles.upstreamCard} ${styles.missing}` : styles.upstreamCard}
            >
              <div className={styles.cardHead}>
                {service.missing ? (
                  <span className={styles.cardId}>{service.id}</span>
                ) : (
                  <Link to={upstreamEditPath(service.id)} className={styles.link}>
                    {service.id}
                  </Link>
                )}
                {!service.missing && <Badge>{serviceTransport(service)}</Badge>}
                {service.tls.serverName && <Badge>{t.sni(service.tls.serverName)}</Badge>}
              </div>
              {service.missing && <p className={styles.danger}>{t.missing}</p>}
              {service.endpoints.length > 0 && (
                <ul className={styles.upstreams} aria-label={t.instances}>
                  {service.endpoints.map((endpoint, i) => (
                    <li key={`${endpoint.address}-${i}`}>
                      <span className={`mono ${styles.upstreamId}`} title={t.weight(endpoint.weight, formatShare(endpoint.share))}>
                        {endpoint.address}
                      </span>
                      <span className={styles.bar} data-bar aria-hidden="true">
                        <span className={styles.barFill} style={{ inlineSize: `${Math.round(endpoint.share * 100)}%` }} />
                      </span>
                      <span className={styles.share}>{formatShare(endpoint.share)}</span>
                    </li>
                  ))}
                </ul>
              )}
              {service.usedBy.length > 0 ? (
                <p className={styles.usedBy}>
                  <span>{t.usedBy}</span>
                  {service.usedBy.map((id) => (
                    <Link key={id} to={routePath(id)} className={styles.chipLink}>
                      {id}
                    </Link>
                  ))}
                </p>
              ) : (
                <p className={styles.quiet}>{t.unused}</p>
              )}
              {live && <p className={styles.liveLine}>{t.liveLine(live)}</p>}
            </li>
          );
        })}
      </ul>
    </div>
  );
}
