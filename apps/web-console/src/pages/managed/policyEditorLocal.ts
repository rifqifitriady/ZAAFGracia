/**
 * TO BE MOVED to `opsStrings.policy` in `i18n/managedOps.ts` (that file belongs to another change in progress); until then the
 * policy editor reads them from here. Keys proposed for the catalogue: `limitField`, `storedChanged`, `useStored`.
 */
export const policyLocal = {
  /** The name of the number field of the limit; the radio before it keeps `opsStrings.policy.limit`, so the two are told apart. */
  limitField: 'Number of seconds for the limit',
  /** Said, with the stored values, when the policy changed under entries the person has already typed. */
  storedChanged: (soak: string, limit: string) =>
    `The stored policy changed while you edited. It now has a canary soak of ${soak} and a staleness limit of ${limit}. Your entries are kept below, but they are not saved against it.`,
  useStored: 'Use the stored values',
  /** The reason Save gives while that notice is shown. */
  storedReason: 'Save stays disabled until you use the stored values or cancel.',
};
