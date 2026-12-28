/**
 * Copy for U3m-c: the step-up, the typed confirmation, halt, force promote, rollback, the policy editor, "Skip canary", and
 * what the page says when an answer was lost. Plain sentences; the words are Publish, Roll back, Halt, Promote, Rollout,
 * Deployment set, Generation and Node. Spec sentences that are quoted in the spec are quoted here.
 */
import type { StepUpResult } from '../managed/stepUp';

const warning = 'The canary is a safety net against mistakes, not a security boundary.';

/** One sentence for every result the console server can put in the address: a code without one does not compile. */
const stepUpResults: Record<StepUpResult, string> = {
  ok: 'The sign-in again step finished. You can repeat the action now.',
  // Five causes end here: the identity provider refused the exchange, its token was not valid, it was another person, it sent no sign-in time, or the sign-in time was old.
  step_up_failed: 'The identity check did not complete, so nothing changed. Try again and sign in as yourself when the identity provider asks. If it keeps failing, ask an administrator to check the identity provider settings.',
  idp_unavailable: 'The identity provider could not be reached, so nothing changed. Try again in a moment.',
  // Every error the identity provider sends back except a refusal, not only a cancel.
  login_cancelled: 'The sign-in did not complete at the identity provider: it was cancelled or ended with an error. Nothing changed.',
  access_denied: 'The identity provider refused the sign-in. Nothing changed.',
};

export const opsStrings = {
  stepUp: {
    title: 'Confirm it is you',
    body: 'This needs a recent sign-in. You will go to your identity provider and come back to this page. The dialog closes; press the button again afterwards.',
    start: 'Sign in again',
    starting: 'Going to your identity provider…',
    draftKept: 'Unsaved edits stay in this browser tab while you sign in again.',
    // For a form that is not a dialog and keeps nothing across the sign-in: it is gone when the person is back.
    bodyInline: 'This needs a recent sign-in. You will go to your identity provider and come back to this page. The form is closed when you are back; open it and save again afterwards.',
    editsNotKept: 'The values you entered in this form are not kept while you sign in again. Enter them again afterwards.',
    // Said instead of `draftKept` when keeping the edits did not work. They are lost if the person goes on.
    holdFailed: {
      too_large: 'Your unsaved edits are too large to keep in this browser tab, so they are lost when you sign in again. Save them to the draft first if you can, or sign in anyway.',
      unavailable: 'This browser does not let the console keep your unsaved edits, so they are lost when you sign in again. Save them to the draft first if you can, or sign in anyway.',
    },
    startAnyway: 'Sign in anyway',
    noticeLabel: 'Identity check',
    results: stepUpResults,
    dismiss: 'Dismiss',
  },
  typed: {
    label: (name: string) => `Type the deployment set name, ${name}, to confirm`,
    reason: 'The confirm button stays disabled until the name matches exactly.',
    mismatch: 'The name does not match yet.',
  },
  common: {
    cancel: 'Cancel',
    close: 'Close',
    cannotCancel: 'This cannot be cancelled while it is being sent.',
    checking: 'No answer came. Checking what happened…',
    retryAfter: (seconds: number) => `Try again in about ${seconds} ${seconds === 1 ? 'second' : 'seconds'}.`,
    tryAgain: 'Try again',
    reading: 'Reading the current state…',
    reload: 'Read again',
    stale: (what: string) => `${what} changed since you opened this. Read it again and look before you act.`,
  },
  halt: {
    button: 'Halt rollout',
    title: (generation: string) => `Halt the rollout of generation ${generation}?`,
    body: 'Nodes that already accepted it keep it. Nodes that have not received it will not. Nothing is reverted. A publisher can publish a fix; an administrator can roll back or promote it anyway.',
    confirm: 'Halt rollout',
    sending: 'Halting the rollout…',
    notOpen: (state: string) => `The rollout is not open any more: it is ${state}. Nothing was halted by this.`,
    reason: 'Only a rollout that is canary or blocked can be halted.',
    needsStepUp: 'Halt stays disabled until you have signed in again.',
    done: 'The rollout is halted. Read the state below.',
    // Said when our halt is proven but the rollout has moved on since (a publish superseded it, or an administrator promoted it).
    appliedThenMoved: (state: string) => `Your halt was applied. The rollout is now ${state}.`,
    notDone: 'No halt was seen, and the rollout is still open. A slow control plane can still apply it, so read the rollout again before you try again.',
    changed: (state: string) => `The rollout is now ${state}. Someone else changed it; this page did not.`,
    cannotTell: 'The page could not find out whether the rollout was halted. Read the rollout again before you do anything else.',
  },
  promote: {
    button: 'Force promote',
    title: (generation: string) => `Force promote generation ${generation}?`,
    warning,
    body: 'Every node will be told to run it now, without waiting for the canary soak or for the canary nodes to accept it.',
    refused: 'Nodes that refused it will refuse it again.',
    refusals: 'What the nodes said',
    noRefusals: 'No node reported a refusal.',
    confirm: 'Force promote',
    sending: 'Promoting the rollout…',
    reason: 'Only an open rollout (canary, blocked or halted) can be promoted.',
    needsStepUp: 'Force promote stays disabled until you have signed in again.',
    notOpen: (state: string) => `The rollout is not open any more: it is ${state}. Nothing was promoted by this.`,
    done: 'The rollout was promoted by force. The node table shows what each node runs.',
    notDone: 'No promotion was seen. A slow control plane can still apply it, so read the rollout again before you try again.',
    changed: (state: string) => `The rollout is now ${state}. Someone else changed it; this page did not.`,
    cannotTell: 'The page could not find out whether the rollout was promoted. Read the rollout again before you do anything else.',
    auditLink: 'See the audit row',
  },
  rollback: {
    button: 'Roll back to this revision',
    // Starts with the visible text of the button, so a person who says the visible words reaches it.
    buttonOf: (generation: string) => `Roll back to this revision: generation ${generation}`,
    title: (target: string) => `Roll back to generation ${target}?`,
    publishes: (next: string, target: string) => `This publishes a new generation ${next} with the content of generation ${target} and sends it to every node at once. Nothing is undone or reused.`,
    noCanary: 'There is no canary: every node is told to run it now.',
    revalidated: 'The control plane checks the old content again with the running gateway before it publishes.',
    diffTitle: 'What changes against the current revision',
    diff: (add: number, remove: number, replace: number) => `${add + remove + replace} ${add + remove + replace === 1 ? 'change' : 'changes'}: ${add} added, ${remove} removed, ${replace} changed.`,
    sameContent: 'This revision has the same content as the current one.',
    resetDraft: 'Replace the draft with this revision',
    resetDraftHelp: 'Unchecked, your draft is left as it is.',
    resetDraftOverwrites: 'The saved draft is replaced by this revision. The old draft is not kept.',
    confirm: 'Roll back',
    sending: 'Rolling back…',
    needsStepUp: 'Roll back stays disabled until you have signed in again.',
    reading: 'Reading the revision and the current state…',
    unreadable: 'The revision or the current state could not be read, so the dialog cannot say what will change.',
    invalidTitle: 'This revision no longer passes validation; choose another or fix the draft.',
    noChanges: 'This revision already equals the current one. Nothing was published.',
    moved: 'A newer generation was published since you opened this dialog. Close it, read the revision list again and choose again.',
    draftUnreadable: 'The draft could not be read, so it cannot be replaced from here.',
    draftChanged: 'The draft was saved by someone since you opened this dialog. Close it and open it again to see what it holds now.',
    notCreated: 'No new generation was seen. A slow control plane can still create it, so open the revision list before you try again.',
    cannotTell: 'The page could not find out whether the rollback happened. Open the revision list and look at the newest generation before you try again.',
    openRevisions: 'Open the revision list',
    retryable: 'Nothing was published. You can try again.',
    done: (generation: number) => `Rolled back: generation ${generation} was published.`,
    resultTitle: 'Rolled back',
    resultGeneration: 'New generation',
    resultOf: 'Content of generation',
    resultRollout: 'Rollout',
    resultFleet: 'Nodes',
    draftDiffers: 'Your draft differs from the rolled-back content.',
    draftReplaced: 'The draft was replaced by this revision.',
    recovered: 'The answer was lost; the revision list shows that it happened.',
    noRole: 'Only an administrator can roll back.',
  },
  policy: {
    edit: 'Edit policy',
    title: 'Edit the rollout policy',
    soak: 'Canary soak, in seconds',
    soakHelp: 'From 0 to 86 400. 0 promotes as soon as every canary node runs the new revision.',
    stale: 'Staleness limit',
    noLimit: 'No limit',
    limit: 'Limit, in seconds',
    limitHelp: 'From 1 800 to 31 536 000.',
    takesEffect: 'Takes effect at the next publish or rollback.',
    soakInvalid: 'Enter a whole number from 0 to 86 400.',
    limitInvalid: 'Enter a whole number from 1 800 to 31 536 000.',
    save: 'Save policy',
    saving: 'Saving…',
    saved: 'The policy was saved.',
    changedElsewhere: 'The policy was changed by someone else while you edited. The values below are theirs; look before you save again.',
    unchanged: 'Nothing changed.',
    notSaved: 'No change to the policy was seen. A slow control plane can still apply it, so read the policy again before you save again.',
    cannotTell: 'The page could not find out whether the policy was saved. Read the policy again before you save.',
    otherSame: 'The saved policy has the values you entered, so the save went through.',
    needsStepUp: 'Save stays disabled until you have signed in again.',
    // The name of the number field of the limit; the radio before it keeps `limit`, so the two are told apart.
    limitField: 'Number of seconds for the limit',
    // Said, with the stored values, when the policy changed under entries the person has already typed.
    storedChanged: (soak: string, limit: string) =>
      `The stored policy changed while you edited. It now has a canary soak of ${soak} and a staleness limit of ${limit}. Your entries are kept below, but they are not saved against it.`,
    useStored: 'Use the stored values',
    // The reason Save gives while that notice is shown.
    storedReason: 'Save stays disabled until you use the stored values or cancel.',
    // Said instead of `storedChanged` while a save is already on its way: nothing can be kept or used yet, the answer decides.
    storedChangedWhileSaving: (soak: string, limit: string) =>
      `The stored policy changed while your save was on its way. It now has a canary soak of ${soak} and a staleness limit of ${limit}. Your save was sent against the earlier policy, so the control plane may refuse it. Wait for its answer.`,
  },
  skip: {
    legend: 'Skip canary',
    label: 'Publish to every node at once',
    help: 'The canary nodes do not get it first and there is no soak.',
    warning,
    notAdmin: 'Only an administrator can skip the canary.',
    effect: (generation: number) => `This publishes generation ${generation} to every node at once.`,
    confirm: 'Publish without a canary',
    needsStepUp: 'Publish without a canary stays disabled until you have signed in again.',
  },
  fleet: {
    reading: 'Reading what the nodes run…',
  },
  actions: {
    label: 'Rollout actions',
  },
};
