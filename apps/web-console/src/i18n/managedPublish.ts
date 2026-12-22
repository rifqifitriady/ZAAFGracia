/**
 * Copy for U3m-b: drafts, validation, the review page, publishing and the new-set form. Plain sentences, no
 * product jargon, nothing that says what the server "title" said. Later tasks add their own groups here so that
 * `managed.ts` (already over 500 lines) does not grow.
 */

/**
 * One sentence per problem code a write route can answer. The read codes stay in `managed.ts`. The control plane's
 * own 401 codes (`authentication_required`, `invalid_token`) are not here on purpose: the console server turns them
 * into `session_expired` or a retry and they never reach the browser (spec section 5).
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
  payload_too_large: 'The request is larger than 4 MiB, which the console does not accept.',
  unsupported_media_type: 'The control plane accepts only JSON here. Reload the page and try again.',
  revision_invalid: 'The revision does not pass validation with the running gateway.',
  set_busy: 'Another change to this deployment set is being written. Try again in a moment.',
  validator_busy: 'Too many validations are running. Try again in a moment.',
  gatewayd_timeout: 'The control plane could not finish checking the configuration in time. Try again.',
  gatewayd_output_too_large: 'The check produced more output than the control plane keeps. Try again; if it repeats, tell your administrator.',
  gatewayd_failed: 'The control plane could not run its check. Try again; if it repeats, tell your administrator.',
  deployment_set_exists: 'A deployment set with that name already exists.',
  step_up_required: 'Publishing without a canary needs a fresh confirmation, which this console version does not offer yet.',
};

export const publishStrings = {} as const;
