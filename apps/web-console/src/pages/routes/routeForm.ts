import type { GatewayConfig, Route, RouteMatch } from '../../contract/native-config';
import { filtersFromForm, filtersToForm, type FiltersForm } from './filtersForm';

export type Method = RouteMatch['methods'][number];
export const ALL_METHODS: Method[] = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS', 'CONNECT', 'TRACE'];

/** Flat form state for the first match and first backend reference of a route. */
export interface RouteForm {
  id: string;
  listenerId: string;
  hostnames: string;
  pathType: 'Exact' | 'PathPrefix';
  pathValue: string;
  methods: Method[];
  backendId: string;
  weight: string;
  policyIds: string[];
  filters: FiltersForm;
}

export function newRoute(config: GatewayConfig): Route {
  return {
    id: '',
    listener_id: config.spec.listeners[0]?.id ?? '',
    hostnames: [],
    matches: [{ path: { type: 'PathPrefix', value: '/' }, methods: ['GET'] }],
    action: { type: 'forward', backend_refs: [{ backend_id: config.spec.backends[0]?.id ?? '', weight: 1 }] },
    policy_ids: [],
    plugin_ids: [],
  };
}

export function toForm(route: Route): RouteForm {
  const match = route.matches[0];
  const ref = route.action.backend_refs[0];
  return {
    id: route.id,
    listenerId: route.listener_id,
    hostnames: route.hostnames.join('\n'),
    pathType: match?.path.type ?? 'PathPrefix',
    pathValue: match?.path.value ?? '/',
    methods: match ? [...match.methods] : ['GET'],
    backendId: ref?.backend_id ?? '',
    weight: String(ref?.weight ?? 1),
    policyIds: [...route.policy_ids],
    filters: filtersToForm(route.filters),
  };
}

/** True only for whole decimal integers such as `0` or `10`: no sign, fraction, exponent, spaces or text. */
export function isWholeNumber(text: string): boolean {
  return /^\d+$/.test(text);
}

/**
 * Applies the form to the original route. Matches and backend refs beyond the first,
 * plugin_ids and optional fields are preserved unchanged. A weight that is not a whole
 * number is never coerced: the original weight is kept here and the editor reports the
 * field error and blocks saving (see `isWholeNumber`).
 */
export function fromForm(form: RouteForm, original: Route): Route {
  const [firstMatch, ...otherMatches] = original.matches;
  const [, ...otherRefs] = original.action.backend_refs;
  const weight = isWholeNumber(form.weight) ? Number(form.weight) : original.action.backend_refs[0]?.weight ?? 0;
  const match: RouteMatch = {
    ...firstMatch,
    path: { type: form.pathType, value: form.pathValue },
    methods: ALL_METHODS.filter((m) => form.methods.includes(m)),
  };
  const filters = filtersFromForm(form.filters, original.filters);
  const next: Route = {
    ...original,
    id: form.id.trim(),
    listener_id: form.listenerId,
    hostnames: form.hostnames
      .split('\n')
      .map((h) => h.trim())
      .filter((h) => h !== ''),
    matches: [match, ...otherMatches],
    action: {
      ...original.action,
      backend_refs: [{ backend_id: form.backendId, weight }, ...otherRefs],
    },
    policy_ids: form.policyIds,
  };
  // A route without a filter has no `filters` key: it is never written as an empty array.
  if (filters) next.filters = filters;
  else delete next.filters;
  return next;
}

/** The draft as it would look with `route` saved; used to run the schema check before saving. */
export function draftWithRoute(config: GatewayConfig, previousId: string | null, route: Route): GatewayConfig {
  const routes =
    previousId === null
      ? [...config.spec.routes, route]
      : config.spec.routes.map((r) => (r.id === previousId ? route : r));
  return { ...config, spec: { ...config.spec, routes } };
}

/** Maps a schema pointer under one route to the form field that edits it. */
export function fieldForPointer(routePointer: string, pointer: string): keyof RouteForm | 'form' {
  const rest = pointer.slice(routePointer.length);
  if (rest === '/id') return 'id';
  if (rest === '/listener_id') return 'listenerId';
  if (rest.startsWith('/hostnames')) return 'hostnames';
  if (rest.startsWith('/matches/0/path')) return 'pathValue';
  if (rest.startsWith('/matches/0/methods')) return 'methods';
  if (rest.startsWith('/action/backend_refs/0/weight')) return 'weight';
  if (rest.startsWith('/action/backend_refs/0')) return 'backendId';
  if (rest.startsWith('/policy_ids')) return 'policyIds';
  if (rest.startsWith('/filters')) return 'filters';
  return 'form';
}
