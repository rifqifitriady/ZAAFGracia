import { Link } from 'react-router';
import { strings } from '../../i18n/strings';
import { routePath, upstreamEditPath } from '../../paths';
import {
  formatMetrics,
  formatShare,
  listenerTransport,
  serviceTransport,
  type PipelineStep,
  type Topology,
  type TopoRoute,
  type TrafficFeed,
} from '../../traffic/topology';
import styles from './TrafficMap.module.css';

const t = strings.traffic;

function pipelineText(steps: PipelineStep[]): string {
  if (steps.length === 0) return t.noPipeline;
  return steps.map((step) => `${t.pipeline[step.kind]} (${step.ids.join(', ')})`).join(' → ');
}

function RouteItem({ route, feed }: { route: TopoRoute; feed?: TrafficFeed }) {
  const hosts = route.hostnames.length > 0 ? route.hostnames.join(', ') : t.anyHost;
  const live = formatMetrics(feed?.routes?.[route.id]);
  return (
    <li>
      <Link to={routePath(route.id)} className={styles.listLink}>
        {route.id}
      </Link>{' '}
      <span className={styles.listMeta}>
        {hosts} · {route.methods.join(', ')} {route.match}
      </span>
      <ul className={styles.listNested}>
        {live && <li>{t.liveLine(live)}</li>}
        <li>{t.pipelineLine(pipelineText(route.pipeline))}</li>
        <li>
          {t.sendsTo}:{' '}
          {route.backends.map((ref, i) => (
            <span key={`${ref.backendId}-${i}`}>
              {i > 0 && ', '}
              <span className="mono">{ref.backendId}</span> ({t.weight(ref.weight, formatShare(ref.share))})
            </span>
          ))}
        </li>
      </ul>
    </li>
  );
}

/** The same topology as the diagram, as nested lists: the diagram's text alternative, live numbers included. */
export function TopologyList({ topology, feed }: { topology: Topology; feed?: TrafficFeed }) {
  const routesOn = (listenerId: string) => topology.routes.filter((r) => r.listenerId === listenerId);
  const orphans = topology.routes.filter((r) => !r.listenerKnown);
  const orphanListeners = [...new Set(orphans.map((r) => r.listenerId))];
  return (
    <section className={styles.listCard} aria-labelledby="topology-list">
      <h2 id="topology-list" className={styles.cardTitle}>
        {t.listTitle}
      </h2>
      <p className={styles.cardIntro}>{t.listIntro}</p>
      <p className={styles.listMeta}>{t.gatewayLine}</p>

      <h3 className={styles.listHeading}>{t.columns.listeners}</h3>
      <ul className={styles.list}>
        {topology.listeners.map((listener) => {
          const routes = routesOn(listener.id);
          return (
            <li key={listener.id}>
              <span className={styles.listName}>{listener.id}</span>{' '}
              <span className={styles.listMeta}>{t.listenerLine(listenerTransport(listener), listener.address)}</span>
              <ul className={styles.listNested}>
                <li>
                  {listener.streams.length > 0
                    ? t.streamsLine(listener.streams.map((kind) => t.streams[kind]).join(', '))
                    : t.noStreams}
                </li>
                {routes.length === 0 ? (
                  <li>{t.noRoutes}</li>
                ) : (
                  routes.map((route) => <RouteItem key={route.id} route={route} feed={feed} />)
                )}
              </ul>
            </li>
          );
        })}
        {orphanListeners.map((id) => (
          <li key={`missing-${id}`}>
            <span className={styles.listName}>{t.unknownListener(id)}</span>
            <ul className={styles.listNested}>
              {orphans
                .filter((r) => r.listenerId === id)
                .map((route) => (
                  <RouteItem key={route.id} route={route} feed={feed} />
                ))}
            </ul>
          </li>
        ))}
      </ul>

      <h3 className={styles.listHeading}>{t.columns.upstreams}</h3>
      <ul className={styles.list}>
        {topology.services.map((service) => {
          const live = formatMetrics(feed?.backends?.[service.id]);
          return (
            <li key={service.id}>
              {service.missing ? (
                <span className={styles.listName}>{service.id}</span>
              ) : (
                <Link to={upstreamEditPath(service.id)} className={styles.listLink}>
                  {service.id}
                </Link>
              )}{' '}
              <span className={service.missing ? styles.listMissing : styles.listMeta}>
                {service.missing
                  ? t.missing
                  : [serviceTransport(service), service.tls.serverName ? t.sni(service.tls.serverName) : null]
                      .filter(Boolean)
                      .join(' · ')}
              </span>
              <ul className={styles.listNested}>
                {live && <li>{t.liveLine(live)}</li>}
                <li>{service.usedBy.length > 0 ? t.usedBy(service.usedBy.join(', ')) : t.unused}</li>
                {service.endpoints.length > 0 && (
                  <li>
                    {t.instances}:{' '}
                    {service.endpoints.map((endpoint, i) => (
                      <span key={`${endpoint.address}-${i}`}>
                        {i > 0 && ', '}
                        <span className="mono">{endpoint.address}</span> ({t.weight(endpoint.weight, formatShare(endpoint.share))})
                      </span>
                    ))}
                  </li>
                )}
              </ul>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
