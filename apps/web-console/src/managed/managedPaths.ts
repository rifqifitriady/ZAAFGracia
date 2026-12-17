/**
 * Paths inside a deployment set (the router's basename is `/sets/<name>`, so these never carry it).
 * IDs that come from the server are encoded into a single segment, as `paths.ts` does.
 */
const segment = encodeURIComponent;

export const setHomePath = '/';
export const configurationPath = '/configuration';
export const revisionsTabPath = '/configuration/revisions';
export const rolloutsTabPath = '/configuration/rollouts';
export const policyTabPath = '/configuration/policy';
export const apiGatewayManagedPath = '/gateways/api-gateway';
export const activityPath = '/activity';
export const settingsPath = '/settings';

export const revisionPath = (generation: number) => `/configuration/revisions/${segment(String(generation))}`;
/** A rollout id that would read as a dot segment goes to the rollouts tab, as `setUrl` does for a set. */
export const rolloutPath = (id: string) => (id === '' || id === '.' || id === '..' ? rolloutsTabPath : `${rolloutsTabPath}/${segment(id)}`);

/** Full URL of a set's console, for links from outside the set (a different router basename). */
export const setUrl = (name: string, path = '/') =>
  name === '' || name === '.' || name === '..' ? '/' : `/sets/${segment(name)}${path === '/' ? '/' : path}`;
