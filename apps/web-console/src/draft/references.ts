import type { GatewayConfig } from '../contract/native-config';

export type ResourceKind = 'route' | 'backend' | 'policy';

/** IDs of routes that reference the given backend or policy. Routes are never referenced. */
export function referencingRoutes(config: GatewayConfig, kind: ResourceKind, id: string): string[] {
  if (kind === 'route') return [];
  return config.spec.routes
    .filter((route) =>
      kind === 'backend'
        ? route.action.backend_refs.some((ref) => ref.backend_id === id)
        : route.policy_ids.includes(id),
    )
    .map((route) => route.id);
}

/** True when another resource of the same kind already uses `id`. `exceptId` is the resource being edited. */
export function idInUse(
  config: GatewayConfig,
  kind: ResourceKind,
  id: string,
  exceptId: string | null,
): boolean {
  const list =
    kind === 'route'
      ? config.spec.routes
      : kind === 'backend'
        ? config.spec.backends
        : config.spec.policies;
  return list.some((item) => item.id === id && item.id !== exceptId);
}
