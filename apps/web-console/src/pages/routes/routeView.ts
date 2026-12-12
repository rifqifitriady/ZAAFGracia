import type { GatewayConfig, Route, RouteMatch } from '../../contract/native-config';

export function matchSummary(match: RouteMatch | undefined): string {
  if (!match) return '—';
  return `${match.path.type === 'Exact' ? '=' : 'prefix'} ${match.path.value}`;
}

export function routeMethods(route: Route): string[] {
  return [...new Set(route.matches.flatMap((m) => m.methods))];
}

/** Case-insensitive search over ID, hostnames and paths, plus an optional method filter. */
export function filterRoutes(routes: Route[], query: string, method: string): Route[] {
  const needle = query.trim().toLowerCase();
  return routes.filter((route) => {
    const haystack = [route.id, ...route.hostnames, ...route.matches.map((m) => m.path.value)]
      .join(' ')
      .toLowerCase();
    const methodOk = method === '' || routeMethods(route).includes(method);
    return methodOk && (needle === '' || haystack.includes(needle));
  });
}

export function routeIndex(config: GatewayConfig, id: string): number {
  return config.spec.routes.findIndex((route) => route.id === id);
}
