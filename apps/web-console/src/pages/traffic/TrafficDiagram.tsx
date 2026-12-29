import { Cloud } from 'lucide-react';
import { useId } from 'react';
import { Link } from 'react-router';
import mark from '../../assets/zaaf-gracia-mark-128.png';
import { strings } from '../../i18n/strings';
import { routePath, upstreamEditPath } from '../../paths';
import { GEOMETRY, type Layout, type LaidNode, type LaidService } from '../../traffic/layout';
import {
  formatShare,
  listenerTransport,
  serviceTransport,
  type Highlight,
  type PipelineStep, type TopoListener, type TopoRoute,
} from '../../traffic/topology';
import styles from './TrafficMap.module.css';

const t = strings.traffic;

/** `undefined` without a highlight; otherwise whether the thing is on the highlighted path. */
const litAttr = (highlight: Highlight | null | undefined, on: boolean) => (highlight ? String(on) : undefined);

/** Cuts text to roughly `max` characters; the full text stays in the title and the list view. */
function fit(text: string, max: number): string {
  return text.length <= max ? text : `${text.slice(0, Math.max(1, max - 1))}…`;
}

/** Approximate chip width for 11 px text in DT Flow or the system fallback. */
const chipWidth = (label: string) => Math.round(label.length * 6 + 14);

interface Chip {
  label: string;
  tone?: 'default' | 'quiet';
}

/** A row of small pills inside a dark node, cut off (not wrapped) when it runs out of room. */
function Chips({ chips, x, y, room }: { chips: Chip[]; x: number; y: number; room: number }) {
  let cx = x;
  const placed: Array<Chip & { x: number; w: number }> = [];
  for (const [i, chip] of chips.entries()) {
    const w = chipWidth(chip.label);
    const rest = chips.length - i - 1;
    // Leave room for a "+N" chip when later chips will not fit.
    const reserve = rest > 0 ? chipWidth(`+${rest}`) + 6 : 0;
    const fitsAll = chips.slice(i).reduce((sum, c) => sum + chipWidth(c.label) + 6, 0) - 6 <= x + room - cx;
    if (!fitsAll && cx + w + reserve > x + room) {
      const more = `+${chips.length - i}`;
      placed.push({ label: more, tone: 'quiet', x: cx, w: chipWidth(more) });
      break;
    }
    placed.push({ ...chip, x: cx, w });
    cx += w + 6;
  }
  return (
    <>
      {placed.map((chip) => (
        <g key={chip.label} transform={`translate(${chip.x} ${y})`}>
          <rect width={chip.w} height={20} rx={10} className={chip.tone === 'quiet' ? styles.chipQuiet : styles.chip} />
          <text x={chip.w / 2} y={14} textAnchor="middle" className={styles.chipText}>
            {chip.label}
          </text>
        </g>
      ))}
    </>
  );
}

function pipelineChips(steps: PipelineStep[]): Chip[] {
  if (steps.length === 0) return [{ label: t.noPipeline, tone: 'quiet' }];
  return steps.map((step) =>
    step.kind === 'lua' || step.kind === 'python'
      ? { label: step.ids.length > 1 ? t.pluginCount(t.pipeline[step.kind], step.ids.length) : t.pipeline[step.kind] }
      : { label: t.pipeline[step.kind] },
  );
}

function hostLine(route: TopoRoute): string {
  const host = route.hostnames[0] ?? t.anyHost;
  const more = route.hostnames.length > 1 ? ` ${t.moreHosts(route.hostnames.length - 1)}` : '';
  return `${host}${more} · ${route.match}`;
}

function ListenerNode({ node, lit }: { node: LaidNode<TopoListener>; lit?: string }) {
  const { item: listener, w, h } = node;
  return (
    <g transform={`translate(${node.x} ${node.y})`} data-node={`listener:${listener.id}`} data-lit={lit}>
      <title>{`${listener.id}: ${listenerTransport(listener)} on ${listener.address}`}</title>
      <rect width={w} height={h} rx={22} className={styles.node} />
      <text x={16} y={26} className={styles.nodeTitle}>
        {listenerTransport(listener)}
      </text>
      <text x={16} y={45} className={styles.nodeMeta}>
        {fit(`${listener.id} · ${listener.address}`, 24)}
      </text>
      <Chips chips={listener.streams.map((kind) => ({ label: t.streams[kind] }))} x={16} y={54} room={w - 28} />
    </g>
  );
}

/**
 * A route node. The link holds only the node shape and its visible name (the route ID, clipped
 * rather than shortened, so the accessible name always contains the visible text); the host line
 * and pipeline chips sit beside it, outside the link.
 */
function RouteNode({ node, lit }: { node: LaidNode<TopoRoute>; lit?: string }) {
  const { item: route, w, h } = node;
  const clip = useId();
  return (
    <g transform={`translate(${node.x} ${node.y})`} data-node={`route:${route.id}`} data-lit={lit}>
      <clipPath id={clip}>
        <rect x={12} y={0} width={w - 24} height={h} />
      </clipPath>
      <Link to={routePath(route.id)} className={styles.nodeLink} aria-label={t.openRoute(route.id)}>
        <rect x={-5} y={-5} width={w + 10} height={h + 10} rx={26} className={styles.focusRing} />
        <rect width={w} height={h} rx={22} className={styles.node} />
        <text x={16} y={28} className={styles.nodeTitle} clipPath={`url(#${clip})`}>
          {route.id}
        </text>
      </Link>
      <g aria-hidden="true" className={styles.passThrough}>
        <title>{`${route.id}: ${hostLine(route)}`}</title>
        <text x={16} y={48} className={styles.nodeMeta}>
          {fit(hostLine(route), 28)}
        </text>
        <Chips chips={pipelineChips(route.pipeline)} x={16} y={62} room={w - 28} />
      </g>
    </g>
  );
}

/** An upstream group. Its header link is named by the visible title ("Service echo"). */
function ServiceGroup({ node, lit }: { node: LaidService; lit?: string }) {
  const { item: service, w, h } = node;
  const clip = useId();
  const detail = service.missing
    ? t.missing
    : [serviceTransport(service), service.tls.serverName ? t.sni(service.tls.serverName) : null, service.usedBy.length === 0 ? t.unused : null]
        .filter(Boolean)
        .join(' · ');
  const title = (
    <text x={16} y={24} className={styles.groupTitle} clipPath={`url(#${clip})`}>
      {t.service(service.id)}
    </text>
  );
  return (
    <g transform={`translate(${node.x} ${node.y})`} data-node={`service:${service.id}`} data-lit={lit}>
      <clipPath id={clip}>
        <rect x={12} y={0} width={w - 24} height={GEOMETRY.service.header} />
      </clipPath>
      <rect width={w} height={h} rx={20} className={service.missing ? styles.groupBoxMissing : styles.groupBox} />
      {service.missing ? (
        <g aria-hidden="true">{title}</g>
      ) : (
        <Link to={upstreamEditPath(service.id)} className={styles.nodeLink} aria-label={t.service(service.id)}>
          <rect x={4} y={4} width={w - 8} height={GEOMETRY.service.header - 10} rx={14} className={styles.groupHit} />
          <rect x={4} y={4} width={w - 8} height={GEOMETRY.service.header - 10} rx={14} className={styles.focusRing} />
          {title}
        </Link>
      )}
      <g aria-hidden="true" className={styles.passThrough}>
        <title>{`${t.service(service.id)}: ${detail}`}</title>
        <text x={16} y={44} className={service.missing ? styles.groupMissing : styles.groupMeta}>
          {fit(detail, 38)}
        </text>
        {node.instances.map((instance, i) => (
          <g key={`${instance.address}-${i}`} transform={`translate(${instance.x - node.x} ${instance.y - node.y})`}>
            <title>{`${instance.address}, ${t.weight(instance.weight, formatShare(instance.share))}`}</title>
            <rect width={instance.w} height={instance.h} rx={20} className={styles.node} />
            <text x={14} y={25} className={styles.instanceText}>
              {fit(instance.address, 17)}
            </text>
            {service.tls.enabled && (
              <g transform={`translate(${instance.w - 82} 10)`}>
                <rect width={30} height={20} rx={10} className={styles.chip} />
                <text x={15} y={14} textAnchor="middle" className={styles.chipText}>
                  {t.tls}
                </text>
              </g>
            )}
            <text x={instance.w - 14} y={25} textAnchor="end" className={styles.instanceShare}>
              {formatShare(instance.share)}
            </text>
          </g>
        ))}
      </g>
    </g>
  );
}

/**
 * The map itself, drawn in SVG from the layout, at `size` when given (the zoom level of MapCanvas). Routes and upstreams are links to their inspector
 * or editor; every other shape is decoration here, because the list view carries the same facts.
 */
export function TrafficDiagram({
  layout,
  size,
  highlight,
}: {
  layout: Layout;
  size?: { width: number; height: number };
  highlight?: Highlight | null;
}) {
  const arrow = useId();
  const { clients, gateway } = layout;
  const gap = layout.upstreamGap;
  return (
    <svg
      viewBox={`0 0 ${layout.width} ${layout.height}`}
      className={styles.svg}
      // `size` (from the zoomable canvas) replaces the fit-the-card width rules once it is measured.
      style={size ? { width: size.width, height: size.height, minWidth: 0, maxWidth: 'none' } : { maxWidth: layout.width }}
      role="group"
    >
      <defs>
        <marker id={arrow} viewBox="0 0 10 10" refX={9} refY={5} markerWidth={7} markerHeight={7} orient="auto-start-reverse">
          <path d="M 0 0 L 10 5 L 0 10 z" className={styles.arrowHead} />
        </marker>
      </defs>

      <g aria-hidden="true">
        {layout.columns.map((column) => (
          <text key={column.key} x={column.x} y={18} textAnchor="middle" className={styles.columnCaption}>
            {t.columns[column.key]}
          </text>
        ))}
        {layout.services.length > 0 && (
          <text x={(gap.from + gap.to) / 2} y={38} textAnchor="middle" className={styles.edgeCaption}>
            {t.loadBalancing}
          </text>
        )}
        {layout.upstreamBox && (
          <rect
            x={layout.upstreamBox.x}
            y={layout.upstreamBox.y}
            width={layout.upstreamBox.w}
            height={layout.upstreamBox.h}
            rx={26}
            className={styles.upstreamBox}
          />
        )}
        {layout.groups.map((group) => (
          <g key={group.key} transform={`translate(${group.x} ${group.y})`} data-group={group.key}>
            <rect width={group.w} height={group.h} rx={22} className={styles.listenerGroup} />
            <text x={16} y={19} className={styles.listenerGroupLabel}>
              {t.listenerGroup[group.key]}
            </text>
          </g>
        ))}

        {layout.edges.map((edge) => {
          const on = highlight
            ? edge.routeId !== undefined
              ? highlight.routes.has(edge.routeId)
              : edge.listenerId !== undefined && highlight.listeners.has(edge.listenerId)
            : false;
          return (
            <path
              key={edge.id}
              d={edge.path}
              data-edge={edge.id}
              data-lit={litAttr(highlight, on)}
              className={`${styles.edge} ${edge.metrics ? styles.live : ''}`}
              strokeWidth={edge.width}
              markerEnd={`url(#${arrow})`}
            />
          );
        })}
        {layout.edges.map(
          (edge) =>
            edge.label && (
              <text key={`${edge.id}:label`} x={edge.label.x} y={edge.label.y} className={styles.edgeLabel}>
                {edge.label.text}
              </text>
            ),
        )}
        {layout.edges.map(
          (edge) =>
            edge.metrics && (
              <text
                key={`${edge.id}:metrics`}
                x={edge.metrics.x}
                y={edge.metrics.y}
                textAnchor={edge.kind === 'route' ? 'end' : 'start'}
                className={styles.metricsLabel}
              >
                {edge.metrics.text}
              </text>
            ),
        )}

        <g transform={`translate(${clients.x} ${clients.y})`}>
          <rect width={clients.w} height={clients.h} rx={clients.h / 2} className={styles.node} />
          <Cloud x={14} y={clients.h / 2 - 9} width={18} height={18} className={styles.nodeIcon} />
          <text x={38} y={clients.h / 2 + 5} className={styles.nodeMetaStrong}>
            {t.clients}
          </text>
        </g>

        {layout.listeners.map((node, i) => (
          <ListenerNode
            key={`${node.item.id}-${i}`}
            node={node}
            lit={litAttr(highlight, highlight?.listeners.has(node.item.id) ?? false)}
          />
        ))}

        <g transform={`translate(${gateway.x} ${gateway.y})`}>
          <rect width={gateway.w} height={gateway.h} rx={26} className={styles.gateway} />
          <image href={mark} x={gateway.w / 2 - 28} y={24} width={56} height={56} />
          <text x={gateway.w / 2} y={112} textAnchor="middle" className={styles.gatewayName}>
            {t.gatewayName}
          </text>
          <text x={gateway.w / 2} y={134} textAnchor="middle" className={styles.gatewayMeta}>
            {t.columns.gateway}
          </text>
        </g>
      </g>

      {layout.routes.map((node, i) => (
        <RouteNode key={`${node.item.id}-${i}`} node={node} lit={litAttr(highlight, highlight?.routes.has(node.item.id) ?? false)} />
      ))}
      {layout.services.map((node, i) => (
        <ServiceGroup
          key={`${node.item.id}-${i}`}
          node={node}
          lit={litAttr(highlight, highlight?.backends.has(node.item.id) ?? false)}
        />
      ))}
    </svg>
  );
}
