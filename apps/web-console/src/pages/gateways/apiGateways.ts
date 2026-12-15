import type { RuntimeSnapshot } from '../../api/types';
import type { GatewayConfig } from '../../contract/native-config';
import { strings } from '../../i18n/strings';

const t = strings.gatewaysMenu.api;

/**
 * The ID a gateway carries in its detail URL: `metadata.name`, except for a name that is empty or would
 * not survive as a path segment (`.` and `..` are resolved away by the browser). The table link and the
 * detail page both go through this, so they always agree.
 */
export function gatewayRouteId(name: string): string {
  return name.trim() === '' || name === '.' || name === '..' ? 'unnamed' : name;
}

export interface ApiGatewayRow {
  /** The gateway's ID in URLs, see `gatewayRouteId`. */
  id: string;
  name: string;
  deployment: 'self-managed';
  /** 'example' when the console runs without a local API: the draft is the bundled example, not a file. */
  source: 'file' | 'example';
  /** Data plane nodes: 1 when the runtime answered, 0 when it did not, null when there is no runtime to ask. */
  nodes: number | null;
  /** Upstreams (backends) of the draft. */
  services: number;
  /** True when a metrics endpoint is configured. */
  analytics: boolean;
  labels: string[];
}

/**
 * The gateways this console can show, from the real draft and runtime. The console is connected to exactly
 * one gateway, so this is one row; it is a list so the table does not change when more can be listed.
 */
export function apiGatewayRows(draft: GatewayConfig, runtime: RuntimeSnapshot | null, example = false): ApiGatewayRow[] {
  const protocols = [...new Set(draft.spec.listeners.map((l) => l.protocol))];
  return [
    {
      id: gatewayRouteId(draft.metadata.name),
      name: draft.metadata.name.trim() === '' ? t.unnamed : draft.metadata.name,
      deployment: 'self-managed',
      source: example ? 'example' : 'file',
      nodes: runtime === null ? null : runtime.reachable ? 1 : 0,
      services: draft.spec.backends.length,
      analytics: draft.spec.telemetry.metrics_address.trim() !== '',
      labels: [t.logLabel(draft.spec.telemetry.log_level), ...protocols.map(t.protocolLabel)],
    },
  ];
}

/** Search by name or ID (case-insensitive) and by deployment type ('all' keeps every type). */
export function filterGatewayRows(rows: ApiGatewayRow[], query: string, type: string): ApiGatewayRow[] {
  const needle = query.trim().toLowerCase();
  return rows.filter(
    (row) =>
      (type === 'all' || row.deployment === type) &&
      (needle === '' || row.name.toLowerCase().includes(needle) || row.id.toLowerCase().includes(needle)),
  );
}
