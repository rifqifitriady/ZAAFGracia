/**
 * English UI copy. Every user-visible string lives here so an Indonesian catalogue can be added
 * later without touching components. Strings marked VERBATIM come from the spec/design docs.
 */
/** `new` is part of the console's own create URLs (see src/paths.ts). */
const RESERVED_ID = 'The ID "new" is reserved by the console. Choose another ID.';

export const strings = {
  product: 'ZAAF Gracia',
  productSubtitle: 'API Gateway console',
  skipToContent: 'Skip to main content',

  // VERBATIM (spec §4.3 header)
  workspaceContext: 'Example workspace · source: file · not connected',

  actions: {
    validate: 'Validate',
    explain: 'Explain',
    apply: 'Apply',
    // VERBATIM (spec §4.3)
    requiresLocalConsole: 'Requires local console (U2)',
    requiresRuntimeApply: 'Requires runtime apply (U3)',
    resetToExample: 'Reset to example',
    exportJson: 'Export JSON',
    resetConfirmTitle: 'Reset the draft to the example?',
    resetConfirmBody: 'All changes in this draft will be lost.',
    resetConfirm: 'Reset draft',
    cancel: 'Cancel',
  },

  schemaCheck: {
    // VERBATIM (spec §4.2)
    label: 'Schema check — structure only',
    ok: 'No structural issues',
    issues: (count: number) => `${count} structural issue${count === 1 ? '' : 's'}`,
  },

  status: {
    example: 'Configuration example',
    notConnected: 'Not connected',
    draftUnchanged: 'Draft matches example',
    draftModified: 'Draft modified',
    planned: 'Planned',
    perNode: 'Per node',
  },

  // VERBATIM (docs/ui/WEB_CONSOLE_DESIGN.md §6)
  disconnectedBanner: 'No gateway is connected. Configuration changes are not live.',
  emptyRoutes: 'Create your first route to connect requests to an upstream.',
  missingUpstream: 'This route refers to an upstream that does not exist.',

  nav: {
    main: 'Main navigation',
    openMenu: 'Open navigation',
    closeMenu: 'Close navigation',
    reverseProxyGroup: 'Reverse Proxy & Ingress Controller',
  },

  overview: {
    title: 'Overview',
    intro: 'Counts come from the draft configuration. Traffic metrics appear only when a gateway is connected.',
    listeners: 'Listeners',
    routes: 'Routes',
    upstreams: 'Upstreams',
    policies: 'Policies',
    plugins: 'Plugins',
  },

  routes: {
    title: 'API Routes',
    newRoute: 'New route',
    search: 'Search routes',
    methodFilter: 'Method',
    allMethods: 'All methods',
    noResults: 'No routes match the current search and filter.',
    columns: { route: 'Route', hostnames: 'Hostnames', match: 'Match', methods: 'Methods', upstream: 'Upstream', policies: 'Policies' },
    inspectorEmpty: 'Select a route to see how requests flow through it.',
    inspectorLabel: 'Route inspector',
    requestPath: 'Request path',
    listener: 'Listener',
    match: 'Match',
    policies: 'Policies',
    upstream: 'Upstream',
    noPolicies: 'No policies',
    edit: 'Edit route',
    delete: 'Delete route',
    deleteConfirmTitle: (id: string) => `Delete route ${id}?`,
    deleteConfirmBody: 'The route is removed from the draft. Nothing changes on any gateway.',
    issuesHeading: 'Schema issues for this route',
  },

  form: {
    // Announced (polite) after a save is blocked; `reason` is the first blocking field error.
    saveBlocked: (reason: string) => `Not saved: ${reason}`,
  },

  routeEditor: {
    createTitle: 'New route',
    editTitle: (id: string) => `Edit route ${id}`,
    identity: 'Identity',
    match: 'Match',
    upstream: 'Upstream',
    policy: 'Policy',
    id: 'Route ID',
    idHelp: 'Lowercase letters, digits and hyphens; starts with a letter.',
    listener: 'Listener',
    hostnames: 'Hostnames',
    hostnamesHelp: 'One hostname per line.',
    pathType: 'Path match type',
    pathValue: 'Path',
    methods: 'Methods',
    backend: 'Upstream',
    weight: 'Weight',
    policies: 'Policies applied to this route',
    noPoliciesDefined: 'No policies are defined in this draft.',
    extraMatches: (count: number) =>
      `This route has ${count} matches. The editor changes the first one; the others are kept unchanged.`,
    extraBackends: (count: number) =>
      `This route has ${count} upstream references. The editor changes the first one; the others are kept unchanged.`,
    duplicateId: 'Another route already uses this ID.',
    reservedId: RESERVED_ID,
    goneFromDraft: 'This route is no longer in the draft (the draft was reset). Create it again from the routes page.',
    weightInvalid: 'Weight must be a whole number such as 1 or 10.',
    save: 'Save to draft',
    cancel: 'Cancel',
    unsavedTitle: 'Discard unsaved changes?',
    unsavedBody: 'Your edits to this form have not been saved to the draft.',
    keepEditing: 'Keep editing',
    discard: 'Discard changes',
  },

  upstreams: {
    title: 'Upstreams',
    newUpstream: 'New upstream',
    empty: 'No upstreams in this draft.',
    endpoints: 'Endpoints',
    tls: 'TLS',
    tlsOn: (serverName: string) => `On (${serverName})`,
    tlsOff: 'Off',
    usedBy: 'Used by',
    unused: 'Not used by any route',
    edit: 'Edit',
    delete: 'Delete',
    deleteBlocked: (routes: string[]) =>
      `Cannot delete: used by ${routes.join(', ')}. Change those routes first.`,
    createTitle: 'New upstream',
    editTitle: (id: string) => `Edit upstream ${id}`,
    id: 'Upstream ID',
    protocol: 'Protocol',
    loadBalancing: 'Load balancing',
    roundRobin: 'Round robin',
    address: 'Address',
    addressHelp: 'host:port, for example 127.0.0.1:9000',
    weight: 'Weight',
    addEndpoint: 'Add endpoint',
    removeEndpoint: (n: number) => `Remove endpoint ${n}`,
    tlsEnabled: 'Use TLS to this upstream',
    serverName: 'TLS server name',
    duplicateId: 'Another upstream already uses this ID.',
    reservedId: RESERVED_ID,
    goneFromDraft: 'This upstream is no longer in the draft (the draft was reset). Create it again from the upstreams page.',
    weightInvalid: 'Weight must be a whole number such as 1 or 10.',
    idRequired: 'Enter an upstream ID.',
    save: 'Save to draft',
    cancel: 'Cancel',
  },

  policies: {
    title: 'Policies',
    newRateLimit: 'New rate limit',
    newJwt: 'New JWT policy',
    empty: 'No policies in this draft.',
    kindRateLimit: 'Local rate limit',
    kindJwt: 'JWT (RS256)',
    rate: 'Rate (requests/second)',
    burst: 'Burst (tokens)',
    key: 'Limit key',
    keyClientIp: 'Client IP',
    keyJwtSubject: 'JWT subject',
    perNodeNote: 'Enforced separately on each gateway node; not a cluster-wide quota.',
    issuer: 'Issuer',
    audience: 'Audience',
    jwksUrl: 'JWKS URL',
    refresh: 'JWKS refresh (seconds)',
    maxStale: 'Maximum key age (seconds)',
    skew: 'Clock skew (seconds)',
    usedBy: 'Used by',
    unused: 'Not used by any route',
    edit: 'Edit',
    delete: 'Delete',
    deleteBlocked: (routes: string[]) =>
      `Cannot delete: used by ${routes.join(', ')}. Change those routes first.`,
    createTitle: (kind: string) => `New ${kind}`,
    editTitle: (id: string) => `Edit policy ${id}`,
    id: 'Policy ID',
    duplicateId: 'Another policy already uses this ID.',
    reservedId: RESERVED_ID,
    goneFromDraft: 'This policy is no longer in the draft (the draft was reset). Create it again from the policies page.',
    idRequired: 'Enter a policy ID.',
    numberInvalid: (label: string) => `${label} must be a whole number such as 10.`,
    save: 'Save to draft',
    cancel: 'Cancel',
  },

  planned: {
    badge: 'Planned',
    intro: 'This area is not available yet. Nothing on this page changes the configuration.',
    willDo: 'What this page will do',
    prerequisites: 'Prerequisites',
  },

  notFound: 'Page not found.',
} as const;
