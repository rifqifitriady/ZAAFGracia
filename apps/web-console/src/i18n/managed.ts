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

  fleet: {
    heading: 'Fleet state',
    reportedByNodes: '(reported by the nodes)',
    unknown: {
      label: 'Status unavailable',
      detail: () => 'The control plane could not be read and the console has no earlier data.',
      noRollout: 'The newest rollout of this set is not known yet, so the state cannot be confirmed.',
      inconsistent: 'The set, its rollout and its nodes were read at different times. Waiting for the next update.',
      partialPage: 'Only some of the nodes are loaded, so the console cannot confirm that every node runs this revision.',
    },
    unpublished: { label: 'Nothing published', detail: () => 'No revision has been published for this deployment set.' },
    halted: { label: 'Held', detail: () => 'A canary node refused it or a publisher halted it. Nothing was reverted.' },
    blocked: { label: 'Blocked', detail: () => 'Waiting for a node restart (restart-required change).' },
    refused: {
      label: 'Refused (NACK)',
      detail: (count: number, codes: string) => `Refused by ${count} node${count === 1 ? '' : 's'}${codes ? `: ${codes}` : ''}.`,
    },
    incompatible: {
      label: 'Incompatible',
      detail: (count: number, missing: string) =>
        `${count} node${count === 1 ? '' : 's'} cannot run this revision${missing ? `; missing ${missing}` : ''}.`,
    },
    noNodes: { label: 'No nodes', detail: () => 'Published, but no node is registered to run it.' },
    canarySoak: {
      label: 'Canary soak',
      detail: (since: string | null, after: string | null) =>
        since
          ? `Canary gate open since ${since}${after ? `; promotes after ${after} if it holds` : ''}.`
          : 'Canary gate open; promotes after the soak if it holds.',
    },
    canaryGateClosed: {
      label: 'Canary gate closed',
      detail: (nodes: number, generation: number) => `Waiting for ${nodes} canary node${nodes === 1 ? '' : 's'} to be connected and on generation ${generation}.`,
    },
    partial: {
      label: 'Partial',
      detail: (on: number, of: number, generation: number) => `${on} of ${of} nodes run generation ${generation}.`,
    },
    pending: { label: 'Pending', detail: () => 'Waiting for nodes.', retrying: 'Waiting for nodes; a node refused temporarily and the control plane is retrying.' },
    stale: {
      label: 'Stale',
      detail: (count: number, since: string | null) =>
        `Last known state; ${count} node${count === 1 ? '' : 's'} not connected${since ? ` since ${since}` : ''}.`,
    },
    active: { label: 'Active', detail: (n: number) => `Active on ${n} of ${n} node${n === 1 ? '' : 's'} (reported by the nodes).` },
    andMore: (count: number) => `and ${count} more`,
    asOf: (time: string) => `as of ${time}`,
  },

  polling: {
    updatedAgo: (seconds: number) => (seconds < 5 ? 'Updated just now' : `Updated ${seconds} s ago`),
    mayBeOutOfDate: 'Status may be out of date. Retrying…',
    unreachableBlock: 'The control plane is not reachable. Configuration changes are not live.',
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
