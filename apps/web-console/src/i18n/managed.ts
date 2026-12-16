/**
 * Copy of the managed console (English only; spec section 16). Merged into `strings` as `strings.managed`,
 * the same way `gatewaysMenu.ts` is, so a later translation touches no component.
 * Words: Publish, Roll back, Halt, Promote, Rollout, Deployment set, Generation, Node. Never Apply or Runtime.
 */
export const managedStrings = {
  untrusted: { showMore: 'Show all', showLess: 'Show less' },

  roles: {
    viewer: 'Viewer',
    editor: 'Editor',
    publisher: 'Publisher',
    admin: 'Admin',
    none: 'No role',
    globalAdmin: 'Global admin',
    /** "Requires publisher role. Your role on this set: editor." */
    requires: (required: string, current: string) => `Requires ${required} role. Your role on this set: ${current}.`,
    requiresGlobalAdmin: 'Requires the global admin role.',
  },

  problems: {
    unauthenticated: 'You are not signed in.',
    session_expired: 'Your session ended. Sign in again.',
    forbidden: (required: string | null) =>
      required ? `Your role does not allow this. It needs the ${required} role.` : 'Your role does not allow this.',
    not_found: 'That does not exist, or you cannot see it.',
    deployment_set_not_found: 'That deployment set does not exist, or you cannot see it.',
    revision_not_found: 'That revision does not exist.',
    rollout_not_found: 'That rollout does not exist.',
    request_invalid: 'The control plane refused the request as invalid.',
    control_plane_unreachable: 'The control plane is not reachable.',
    control_plane_timeout: 'The control plane did not answer in time.',
    control_plane_bad_response: 'The control plane sent an answer the console cannot read.',
    console_busy: 'The console is busy. Try again in a moment.',
    idp_unavailable: 'Your identity provider is not reachable. You stay signed in until your access expires.',
    database_unavailable: 'The control plane database is not available.',
    database_timeout: 'The control plane database did not answer in time.',
    internal: 'The control plane failed on its own. Try again.',
    csrf_invalid: 'The page is out of date. Reload it and try again.',
    forbidden_origin: 'The request came from an origin the console does not accept.',
    forbidden_host: 'The console does not accept this address. Ask your administrator.',
    method_not_allowed: 'The console does not accept that kind of request.',
    unknown: (code: string) => `The request failed (code ${code}).`,
    requestId: 'Request id',
    tryAgain: 'Try again',
    noAnswer: 'The console server did not answer.',
    badAnswer: 'The console server sent an answer the console cannot read.',
    /** The message of an error whose answer was not JSON (a proxy's page). Never says "local". */
    httpError: (status: number) => `The console server answered with HTTP ${status}.`,
  },
} as const;
