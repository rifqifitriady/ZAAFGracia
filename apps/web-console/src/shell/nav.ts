import {
  Activity,
  FileCog,
  LayoutDashboard,
  Network,
  Puzzle,
  Route as RouteIcon,
  Server,
  Settings,
  ShieldCheck,
  Waypoints,
  Workflow,
  type LucideIcon,
} from 'lucide-react';

export interface PlannedInfo {
  /** What the page will do once its backend exists. */
  description: string;
  /** Task IDs and requirements from docs/IMPLEMENTATION_PLAN.md and the PRD. */
  prerequisites: string;
}

export interface NavItem {
  label: string;
  path: string;
  icon?: LucideIcon;
  planned?: PlannedInfo;
}

export interface NavGroup {
  label: string;
  icon: LucideIcon;
  /** Path prefix shared by all children; used to expand the group when a child is active. */
  basePath: string;
  children: NavItem[];
}

export type NavEntry = NavItem | NavGroup;

export function isGroup(entry: NavEntry): entry is NavGroup {
  return 'children' in entry;
}

const rp = (slug: string) => `/reverse-proxy/${slug}`;

/** Sidebar order follows docs/ui/REVERSE_PROXY_INGRESS_MENU.md §1. */
export const navigation: NavEntry[] = [
  { label: 'Overview', path: '/', icon: LayoutDashboard },
  { label: 'Traffic map', path: '/traffic', icon: Workflow },
  { label: 'API Routes', path: '/routes', icon: RouteIcon },
  { label: 'Upstreams', path: '/upstreams', icon: Server },
  { label: 'Policies', path: '/policies', icon: ShieldCheck },
  {
    label: 'Plugins',
    path: '/plugins',
    icon: Puzzle,
    planned: {
      description: 'Manage Lua plugin bundles: capability, budget, binding to routes and versions.',
      prerequisites: 'V5 bounded Lua executor; U2 local console.',
    },
  },
  {
    label: 'Reverse Proxy & Ingress Controller',
    icon: Network,
    basePath: '/reverse-proxy',
    children: [
      {
        label: 'Overview',
        path: rp('overview'),
        planned: {
          description: 'Entry point, router, service and provider counts from the configuration, source freshness and items that need attention.',
          prerequisites: 'R8; FR-58, FR-81.',
        },
      },
      {
        label: 'EntryPoints & Listeners',
        path: rp('entrypoints'),
        planned: {
          description: 'Bind address, protocol, trusted proxies, limits and TLS defaults, showing which changes need a restart.',
          prerequisites: 'R1, R4; FR-59.',
        },
      },
      {
        label: 'HTTP Routers',
        path: rp('http-routers'),
        planned: {
          description: 'Host, path, header, query and method matching with priority and effective-match explain. Same routes as API Routes.',
          prerequisites: 'R1, R4, R8; FR-60, FR-70.',
        },
      },
      {
        label: 'TCP & UDP Routers',
        path: rp('tcp-udp-routers'),
        planned: {
          description: 'TCP, SNI, TLS termination or passthrough and UDP targets with limits and protocol applicability.',
          prerequisites: 'R6 L4 profile; FR-76, FR-77.',
        },
      },
      {
        label: 'Services & Load Balancing',
        path: rp('services'),
        planned: {
          description: 'Endpoints, pools, transport, health, weighted, hash and sticky balancing. Same backends as Upstreams.',
          prerequisites: 'R4; FR-67, FR-68, FR-75.',
        },
      },
      {
        label: 'Middlewares',
        path: rp('middlewares'),
        planned: {
          description: 'Versioned middleware chains with order, phase and protocol scope; mandatory security policies cannot be removed.',
          prerequisites: 'R4; FR-70, FR-71, FR-72, FR-83.',
        },
      },
      {
        label: 'TLS & Certificates',
        path: rp('tls'),
        planned: {
          description: 'Certificate references, issuers, challenges, renewal and expiry, showing safe metadata only.',
          prerequisites: 'V3, R5; FR-73, FR-74, FR-75.',
        },
      },
      {
        label: 'Service Discovery & Providers',
        path: rp('providers'),
        planned: {
          description: 'Provider scope, source owner, permissions, watch status, last sync, lease and errors.',
          prerequisites: 'R1, R2; FR-61, FR-62, FR-63, FR-66.',
        },
      },
      {
        label: 'Kubernetes Ingress',
        path: rp('kubernetes-ingress'),
        planned: {
          description: 'IngressClass, Ingress, Service, EndpointSlice and TLS Secret provenance and status. Kubernetes-owned resources are read-only.',
          prerequisites: 'K1–K3, R3; FR-64, FR-82, FR-85.',
        },
      },
      {
        label: 'Gateway API',
        path: rp('gateway-api'),
        planned: {
          description: 'GatewayClass, Gateway, HTTPRoute and GRPCRoute attachment, grants, conditions and supported profile.',
          prerequisites: 'K1–K4, R3; FR-20–24, FR-65, FR-85.',
        },
      },
      {
        label: 'Traffic Policies',
        path: rp('traffic-policies'),
        planned: {
          description: 'Canary, shadow, failover, retry and limit profiles with mirror redaction and attempt budgets.',
          prerequisites: 'R4, E3, E8; FR-69, FR-80.',
        },
      },
      {
        label: 'Diagnostics & Topology',
        path: rp('diagnostics'),
        planned: {
          description: 'Source → listener → router → chain → service → TLS graph with explain, desired versus active state and errors.',
          prerequisites: 'R8, U4, V7; FR-81, FR-82, FR-84.',
        },
      },
    ],
  },
  {
    label: 'Gateways',
    path: '/gateways',
    icon: Waypoints,
    planned: {
      description: 'Gateway nodes with desired and active revision, connection and staleness.',
      prerequisites: 'V6 runtime apply; C2/C3 managed distribution; U4.',
    },
  },
  {
    label: 'Configuration',
    path: '/configuration',
    icon: FileCog,
    planned: {
      description: 'Draft, validation, diff, publish and rollback of configuration revisions.',
      prerequisites: 'U2 local console for validation; U3 for apply.',
    },
  },
  {
    label: 'Activity',
    path: '/activity',
    icon: Activity,
    planned: {
      description: 'Audit trail of configuration changes and management events.',
      prerequisites: 'C1 control plane audit store.',
    },
  },
  {
    label: 'Settings',
    path: '/settings',
    icon: Settings,
    planned: {
      description: 'Administrator identity, roles, certificates and preferences.',
      prerequisites: 'C1 admin authentication and RBAC; U3.',
    },
  },
];

/** Every planned page, flattened, for routing and tests. */
export function plannedItems(entries: NavEntry[] = navigation): NavItem[] {
  return entries.flatMap((entry) =>
    isGroup(entry) ? entry.children.filter((c) => c.planned) : entry.planned ? [entry] : [],
  );
}
