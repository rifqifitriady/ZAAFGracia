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

  signIn: {
    title: 'Sign in',
    intro: 'Sign in with your organisation account to manage deployment sets.',
    button: 'Sign in with your organisation account',
    panelNote: 'Managed console, signed in through your identity provider',
    checking: 'Loading the console…',
    bootTitle: 'Opening the console',
    bootNote: 'Checking which console answers on this address',
    chunkFailed: 'The console files could not be loaded.',
    failedTitle: 'The console could not load',
    loadFailed: (message: string) => `The console could not load: ${message}`,
    retry: 'Try again',
    errors: {
      state_invalid: 'The sign-in attempt expired or did not match this browser. Try again.',
      idp_unavailable: 'Your identity provider is not reachable. Try again in a moment.',
      login_cancelled: 'Sign-in was cancelled.',
      access_denied: 'Your identity provider did not grant access.',
      login_failed: 'Sign-in failed. Try again, or ask an administrator.',
      too_many_sessions: 'The console has too many sessions open. Try again in a few minutes.',
      console_busy: 'Too many sign-in attempts. Try again in a moment.',
      login_url_refused: 'The sign-in address from the console server was not accepted. Ask an administrator.',
      logout_url_refused: 'You were signed out, but the identity provider’s sign-out page was not opened because its address was not accepted.',
    } as Record<string, string>,
    unknownError: 'Sign-in failed. Try again.',
    sessionEndedTitle: 'Your session ended',
    sessionEnded: 'Your session ended. Sign in again.',
    signInAgain: 'Sign in again',
    signOut: 'Sign out',
    signingOut: 'Signing out…',
    signOutFailed: 'Signing out did not work. Try again.',
  },

  shell: {
    workspace: 'Managed console',
    setSwitcher: 'Deployment set',
    allSets: 'All deployment sets',
    roleOnSet: (role: string) => `Your role: ${role}`,
    publish: 'Publish',
    publishUnavailable: 'Publishing from the console is not available yet.',
    userMenu: 'Account',
    myAccess: 'My access',
    refreshAccess: 'Refresh my access',
    accessStale: 'Your access information may be out of date. Retrying…',
    loadingPage: 'Loading the page…',
    noAccess: 'Your account has no access to any deployment set. Ask an administrator to grant a role in your identity provider.',
    setNotFoundTitle: 'Deployment set not found',
    setNotFound: (name: string) => `There is no deployment set named "${name}" that you can see.`,
    backToSets: 'Back to deployment sets',
  },

  nav: {
    editNeedsEditor: (role: string) => `Requires editor role. Your role on this set: ${role}.`,
    editNotYet: 'Editing in the console is not available for managed deployment sets yet.',
    trafficNotYet: 'The traffic map needs the draft view, which is not available for managed deployment sets yet.',
    explain: 'Explain is not available for managed deployment sets yet.',
    overview: 'Overview',
  },

  sets: {
    title: 'Deployment sets',
    new: 'New deployment set',
    newNotYet: 'Creating a deployment set from the console is not available yet.',
    createFirst: 'Create the first deployment set through the control-plane API.',
    search: 'Search deployment sets',
    tableLabel: 'Deployment sets you can see',
    noMatch: 'No deployment set matches the search.',
    nothingPublished: 'Nothing published',
    columns: { name: 'Name', id: 'ID', role: 'Your role', generation: 'Generation', draft: 'Draft version', nodes: 'Nodes connected', fleet: 'Fleet state', rollout: 'Open rollout' },
    cellLoading: 'Loading…',
    noRollout: 'None open',
    nodesOf: (connected: string, registered: string) => `${connected} of ${registered}`,
    nodesUnknown: '—',
    unknownCell: 'Unknown',
    listAsOf: (time: string) => `The list of deployment sets is as of ${time}.`,
    announce: (name: string, state: string) => `${name}: ${state}`,
  },

  overview: {
    facts: 'Deployment set',
    id: 'ID',
    generation: 'Generation',
    draftVersion: 'Draft version',
    created: 'Created',
    yourRole: 'Your role on this set',
    signedInAs: 'Signed in as',
    fleetTitle: 'Fleet',
    loadingFleet: 'Loading the fleet state…',
    openRollout: 'Newest rollout',
    noRollout: 'This set has no rollout yet.',
    viewRollout: 'View rollout',
    rolloutLine: (state: string, mode: string, generation: string) => `${state} (${mode}) for generation ${generation}`,
    nodes: (registered: string, connected: string, converged: string) =>
      `${registered} registered, ${connected} connected, ${converged} on the desired revision`,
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
