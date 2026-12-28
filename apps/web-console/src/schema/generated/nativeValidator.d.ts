import type { ErrorObject } from 'ajv';

/** The native config schema as a function; `errors` is set by the last call, as with any Ajv validator. */
declare const validate: ((data: unknown) => boolean) & { errors: ErrorObject[] | null };
export default validate;
