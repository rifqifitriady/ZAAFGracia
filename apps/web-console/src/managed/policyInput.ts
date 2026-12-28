/**
 * The bounds of the rollout policy (spec §11). They are the control plane's own (`set_policy.py`); its refusal is shown when
 * this page missed one. A value outside them is refused here, never clamped.
 */
export const SOAK_MAX = 86_400;
export const LIMIT_MIN = 1_800;
export const LIMIT_MAX = 31_536_000;

/** Digits only (ASCII), no sign, no fraction, no exponent: a count of seconds. */
const parseCount = (text: string): number | null => {
  const trimmed = text.trim();
  return /^[0-9]{1,10}$/.test(trimmed) ? Number(trimmed) : null;
};

/** The canary soak in seconds, or null when the text is not a whole number from 0 to 86 400. */
export function parseSoak(text: string): number | null {
  const value = parseCount(text);
  return value !== null && value <= SOAK_MAX ? value : null;
}

/** The staleness limit in seconds, or null when the text is not a whole number from 1 800 to 31 536 000. */
export function parseLimit(text: string): number | null {
  const value = parseCount(text);
  return value !== null && value >= LIMIT_MIN && value <= LIMIT_MAX ? value : null;
}
