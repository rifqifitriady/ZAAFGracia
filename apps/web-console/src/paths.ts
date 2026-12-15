/**
 * Console URLs for resources addressed by ID. IDs are free text (drafts may hold schema-invalid
 * IDs by design), so every ID is encoded into a single path segment; React Router decodes the
 * params again. Build links with these helpers, never with a template string.
 */
const segment = encodeURIComponent;

export const routesPath = '/routes';
export const upstreamsPath = '/upstreams';
export const policiesPath = '/policies';
export const listenersPath = '/reverse-proxy/entrypoints';

export const routePath = (id: string) => `/routes/${segment(id)}`;
export const routeEditPath = (id: string) => `/routes/${segment(id)}/edit`;
export const upstreamEditPath = (id: string) => `/upstreams/${segment(id)}/edit`;
export const policyEditPath = (id: string) => `/policies/${segment(id)}/edit`;
export const listenerEditPath = (id: string) => `/reverse-proxy/entrypoints/${segment(id)}/edit`;
export const newPolicyPath = (kind: 'local_rate_limit' | 'jwt' | 'ip_access' | 'cors') => `/policies/new/${kind}`;

/**
 * `new` is part of the console's own create URLs (`/routes/new`, `/policies/new/:kind`), and the
 * router matches case-insensitively, so no resource may use it as an ID.
 */
export const isReservedId = (id: string) => id.trim().toLowerCase() === 'new';
