/**
 * Copy for U3m-b: drafts, validation, the review page, publishing and the new-set form. Plain sentences, no
 * product jargon, nothing that says what the server "title" said. Later tasks add their own groups here so that
 * `managed.ts` (already over 500 lines) does not grow.
 */

/**
 * One sentence per problem code a write route can answer. The read codes stay in `managed.ts`. The control plane's
 * own 401 codes (`authentication_required`, `invalid_token`) are not here on purpose: the console server turns them
 * into `session_expired` or a retry and they never reach the browser (spec section 5). `payload_too_large` and
 * `unsupported_media_type` are left out for the same reason: the console server answers 408, 413 and 415 with
 * `request_invalid` before anything is forwarded.
 */
export const writeProblems: Record<string, string> = {
  version_conflict: 'Someone saved a newer draft than the one you have. Reload the draft before you save again.',
  generation_conflict: 'A new revision was published since you opened this page. Review your draft against it, then publish again.',
  not_validated: 'This exact draft has not passed validation with the running gateway. Validate it first.',
  no_changes: 'The draft is the same as the current revision, so there is nothing to publish.',
  draft_empty: 'The draft has no configuration yet. Edit and save it first.',
  precondition_required: 'The console did not send a version with this change. Reload the page and try again.',
  if_match_invalid: 'The console sent a version the control plane cannot read. Reload the page and try again.',
  document_too_large: 'The configuration is larger than 4 MiB, which the control plane does not accept.',
  revision_invalid: 'The revision does not pass validation with the running gateway.',
  set_busy: 'Another change to this deployment set is being written. Try again in a moment.',
  validator_busy: 'Too many validations are running. Try again in a moment.',
  gatewayd_timeout: 'The control plane could not finish checking the configuration in time. Try again.',
  gatewayd_output_too_large: 'The check produced more output than the control plane keeps. Try again; if it repeats, tell your administrator.',
  gatewayd_failed: 'The control plane could not run its check. Try again; if it repeats, tell your administrator.',
  deployment_set_exists: 'A deployment set with that name already exists.',
  step_up_required: 'This needs a recent sign-in. Sign in again, then repeat the action.',
  rollout_not_open: 'The rollout is not open any more. Another person may have changed it.',
  admin_audience_reuse:
    "A policy accepts the same issuer and audience as the control plane's own sign-in, so a token that signs an administrator in to the control plane would also be accepted by the routes that use that policy. Give the policy the audience of your own API, then publish a corrected draft.",
  secret_unavailable:
    'A secret this configuration refers to cannot be used: it does not exist, or every version of it that is not retired has been revoked. Publish a draft that refers to a current version of the secret or to another secret. A revision that uses a revoked version cannot be rolled back to.',
  secret_kind_mismatch:
    'A reference in this configuration names a secret of another kind than the reference needs, for example a private key where a certificate is expected. Point it at a secret of the right kind, then try again.',
  secrets_too_large:
    'The secrets this configuration refers to are more than the gateway can load at once (64 secrets or 3 MiB in all). Remove references to secrets that are not needed, or use smaller secrets.',
  secret_busy: 'A secret this configuration refers to is being changed right now. Try again in a moment.',
  credential_set_unknown:
    'The configuration refers to a key set that does not exist in this deployment set, or that is of another kind than the policy needs. Create the key set or correct the reference, then try again.',
};

export const publishStrings = {
  draft: {
    notEditable: (reason: 'empty' | 'shape') =>
      reason === 'empty'
        ? 'This deployment set has no draft yet.'
        : 'The saved draft is not shaped like a gateway configuration, so the editors cannot open it.',
    explainUnavailable: 'Explain is not available in the managed console.',
  },
  held: {
    title: 'You have unsaved edits from before you signed out',
    body: (changes: number, when: string, empty: boolean) =>
      `Your session ended before these edits were saved. ${
        empty ? 'The control plane has no saved draft for this set, so all of it is new' : `They differ from the draft the control plane holds by ${changes} ${changes === 1 ? 'change' : 'changes'}`
      }. They were kept in this browser tab at ${when}.`,
    restore: 'Restore my edits',
    discard: 'Discard them',
    note: 'Restoring puts them back in the editor and saves them again unless someone changed the draft in the meantime. In that case you choose between the two versions.',
    sessionEnded: {
      held: 'Your unsaved edits are kept in this browser tab. After you sign in you can restore them or discard them.',
      too_large: 'Your unsaved edits are too large to keep in this browser tab, so they are lost when you sign in again.',
      unavailable: 'This browser does not let the console keep your unsaved edits, so they are lost when you sign in again.',
    },
  },
  loading: { draft: 'Loading the draft…', revision: 'Loading the current revision…' },
  unavailable: {
    title: 'The draft is not available',
    revisionTitle: 'The current revision is not available',
    draftFailed: 'The draft could not be read.',
    revisionFailed: 'The current revision could not be read.',
  },
  empty: {
    title: 'This deployment set has no draft yet',
    shapeTitle: 'The saved draft cannot be opened',
    body: 'Choose where the draft starts. It is saved to the control plane as soon as you make the first change, and you can edit it from there.',
    shapeBody: 'The control plane holds a draft that is not shaped like a gateway configuration, so the editors cannot open it. You can replace it with a configuration that is.',
    fromExample: 'Start from the example configuration',
    fromRevision: (generation: number) => `Start from the current revision (generation ${generation})`,
    replaceTitle: 'Replace the saved draft?',
    replaceBody: 'The saved draft is replaced when the first autosave runs. The old one is not kept.',
    replace: 'Replace the draft',
    cancel: 'Keep it for now',
  },
  gate: {
    title: 'You cannot edit this deployment set',
    back: 'Back to the overview',
  },
  overview: {
    draftTitle: 'Draft',
    revisionTitle: 'Current revision',
    generation: (generation: number) => `Generation ${generation}`,
    counts: (listeners: number, routes: number, upstreams: number, policies: number, plugins: number) =>
      `${listeners} ${listeners === 1 ? 'listener' : 'listeners'}, ${routes} ${routes === 1 ? 'route' : 'routes'}, ${upstreams} ${upstreams === 1 ? 'upstream' : 'upstreams'}, ${policies} ${policies === 1 ? 'policy' : 'policies'}, ${plugins} ${plugins === 1 ? 'plugin' : 'plugins'}`,
    nothing: 'Nothing is published yet, so there is no configuration to count.',
    unreadable: 'The configuration could not be read, so it cannot be counted.',
  },
  traffic: {
    fromRevision: 'From the current revision',
    notice: 'The managed console draws the configuration only. Live traffic is not shown.',
    nothing: 'Nothing is published yet, so there is no traffic map to draw.',
    unreadable: 'The configuration could not be read, so there is no traffic map to draw.',
  },
  publish: {
    title: (generation: number) => `Publish generation ${generation}`,
    checking: 'Checking the latest state…',
    changes: (add: number, remove: number, replace: number) => `${add + remove + replace} ${add + remove + replace === 1 ? 'change' : 'changes'}: ${add} added, ${remove} removed, ${replace} changed.`,
    effectCanary: (generation: number, canaries: number, soak: number) =>
      `This publishes generation ${generation}. ${canaries === 1 ? '1 canary node gets it first and stays' : `${canaries} canary nodes get it first and stay`} connected for ${soak} seconds before every other node gets it.`,
    effectNone: 'No canary node is registered: this goes to every node at once.',
    effectUnknown: (generation: number) => `This publishes generation ${generation}. The canary nodes could not be counted; the control plane decides which nodes get it first.`,
    reviewedContent: 'Reviewed content',
    draftVersion: (version: number) => `Draft version ${version}`,
    publish: 'Publish',
    cancel: 'Cancel',
    sending: 'Publishing…',
    cannotCancel: 'You can close this when the answer arrives.',
    changedSince: 'The draft changed after you reviewed it. Review again.',
    movedSince: (generation: number) => `A newer revision (generation ${generation}) was published after you reviewed this draft. Review again.`,
    reviewAgain: 'Review again',
    tryAgain: 'Try again',
    close: 'Close',
    nothingPublished: 'Nothing was published.',
    notPublished: 'Nothing was published. The control plane was busy; try again in a moment.',
    retryAfter: (seconds: number) => `The control plane asks you to wait ${seconds} ${seconds === 1 ? 'second' : 'seconds'} before you try again.`,
    // The console server could not reach the identity provider to renew the sign-in, and said so before it forwarded anything.
    notPublishedIdp: 'Nothing was published. The identity provider could not be reached; try again in a moment.',
    retryAfterIdp: (seconds: number) => `The console asks you to wait ${seconds} ${seconds === 1 ? 'second' : 'seconds'} before you try again.`,
    checkingOutcome: 'The control plane did not answer. Checking whether the revision was created…',
    recovered: (generation: number) => `The control plane did not answer, but the revision was created. Published as generation ${generation}.`,
    notCreated: 'No new generation has appeared yet. The control plane may still be finishing the publish, so open the revisions and look before you publish again. The draft is as you left it.',
    cannotTell: 'The console could not find out whether the revision was created. Open the revisions list and check before you publish again.',
    openRevisions: 'Open the revisions',
    /** The problem line once the check of the revisions has finished: the checking-time sentence no longer applies. */
    notCreatedProblem: 'The control plane did not give a clear answer to the publish request, and two reads of the revisions, 3 seconds apart, found no new generation. A slow control plane can still complete it. Quote the code and request id below if you ask someone to check the audit log.',
    cannotTellProblem: 'The control plane did not give a clear answer to the publish request, and the check of the revisions could not settle it. Quote the code and request id below if you ask someone to check the audit log.',
  },
  result: {
    title: (generation: number) => `Published as generation ${generation}`,
    sent: 'Configuration sent. Waiting for gateway confirmation.',
    rollout: (mode: string, cohort: number, soak: number) => `${mode} rollout, ${cohort} canary ${cohort === 1 ? 'node' : 'nodes'}, ${soak} seconds of soak`,
    waitingReport: (generation: number) => `Waiting for the control plane to report generation ${generation}.`,
    lagging: 'Some gateways are still using the previous revision.',
    superseded: 'A newer generation was published after this one, so this page does not describe the fleet for this generation.',
    viewRollout: 'View the rollout',
    back: 'Back to the review',
  },
  /**
   * What the page says when a publish got no clear answer (no answer, a timeout, a 5xx). The control plane has no
   * idempotency key, so the page reads the revisions to find out and never offers to send the publish again.
   */
  outcomeUnknown: 'The console did not get a clear answer, so it cannot say whether this was published. It will read the revisions to find out. Do not publish again until it has.',
  /** 412 `version_conflict` on a publish: the draft moved after it was reviewed (the save wording does not fit). */
  draftChangedAfterReview: 'The draft changed after you reviewed it. Review it again before you publish.',
  review: {
    gate: {
      loading: 'Reading the draft, the current revision and the nodes…',
      stale: 'The page could not refresh from the control plane. Publishing is paused until it can.',
      moved: (generation: number) => `A newer revision (generation ${generation}) was published. Refresh the review, then publish again.`,
      draft_empty: 'The draft is empty. Edit and save it first.',
      conflict: 'The draft changed elsewhere. Resolve the conflict first.',
      save_failed: 'The last save failed. Retry saving first.',
      unsaved: 'The draft has changes that are not saved yet. Publishing waits for the save.',
      no_changes: (generation: number) => `The draft equals generation ${generation}. There is nothing to publish.`,
      not_validated: 'This draft has not been validated by the control plane yet. Validate it first.',
      invalid: (errors: number) => `The control plane found ${errors} ${errors === 1 ? 'error' : 'errors'} in this draft. Fix ${errors === 1 ? 'it' : 'them'} first.`,
      publishing: 'A publish is in progress.',
    },
  },
  reviewPage: {
    needsEditor: (reason: string) => `The draft is for editors. ${reason}`,
    firstRevision: 'This is the first revision of this deployment set: everything in the draft is new.',
    changesTitle: (generation: number | null) => (generation === null ? 'Changes' : `Changes since generation ${generation}`),
    savedNote: 'The review shows the saved draft. Changes that are still waiting to be saved are not in it.',
    refresh: 'Refresh the review',
    validationTitle: 'Validation',
    publishTitle: 'Publish',
    publish: 'Publish this draft',
    moved: (generation: number) => `A newer revision (generation ${generation}) exists.`,
    sizeNote: 'This configuration is large. The comparison may take a moment.',
    nothing: 'Nothing to publish',
  },
  diff: {
    groups: { listener: 'Listeners', route: 'Routes', upstream: 'Upstreams', policy: 'Policies', plugin: 'Plugins', setting: 'Other settings' },
    ops: { add: 'Added', remove: 'Removed', replace: 'Changed' },
    before: 'Before',
    after: 'After',
    showAll: (count: number) => `Show all ${count} changes`,
    none: 'There are no changes.',
  },
  validation: {
    none: 'Not validated for the running gateway',
    valid: 'Valid',
    errors: (count: number) => `${count} ${count === 1 ? 'error' : 'errors'}`,
    scope: "Static check by the control plane's gatewayd. It does not see certificate, CA or plugin files on nodes; a node can still refuse it.",
    draftVersion: (version: number) => `Draft version ${version}`,
    content: 'Content',
    copyHash: 'content hash',
    checkedAt: 'Checked',
  },
  revisions: {
    actions: 'Actions',
    useAsDraft: 'Use as draft',
    useAsDraftOf: (generation: string) => `Use as draft: generation ${generation}`,
    needsEditor: 'Using a revision as the draft needs the editor role on this set.',
    dialogTitle: (generation: string) => `Use generation ${generation} as the draft?`,
    bodyClean: 'The draft already matches the current revision, so nothing of yours is lost. After the draft is replaced you can review it and publish it as a new revision.',
    bodyDirty: 'The draft has changes that are not published. They are replaced by the content of this revision and cannot be brought back from the console.',
    confirm: 'Replace the draft',
    cancel: 'Cancel',
    reading: 'Reading the revision…',
    notEditable: 'The document of this revision cannot be opened in the editors, so it cannot become the draft.',
    replacedSaved: (generation: string) => `The draft now holds the content of generation ${generation} and is saved.`,
    replacedSaving: (generation: string) => `The draft now holds the content of generation ${generation}. It is being saved.`,
    replacedUnsaved: (generation: string) => `The draft now holds the content of generation ${generation} in this browser, but it is not saved yet. See the notice at the top of the page.`,
    compare: 'Compare with the draft',
    compareHide: 'Hide the comparison',
    compareTitle: (generation: string) => `Draft compared with generation ${generation}`,
    compareIntro: (generation: string) => `What the draft has that generation ${generation} does not, and the reverse. This is the draft in this browser, including edits that are not saved yet.`,
  },
  newSet: {
    title: 'New deployment set',
    nameLabel: 'Name',
    nameHint: 'Lowercase letters, digits and hyphens, starting with a letter or a digit, up to 63 characters. The name is part of the address of the set and cannot be changed later.',
    create: 'Create',
    cancel: 'Cancel',
    creating: 'Creating the deployment set…',
    created: (name: string) => `Created ${name}. Opening it…`,
    maybeCreated: 'The control plane did not say whether the deployment set was created, so it may have been created already. Look at the list before you try again.',
  },
} as const;
