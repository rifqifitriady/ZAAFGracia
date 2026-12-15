/**
 * List fields edited as text, one entry per line (address ranges, origins, header names). Shared by
 * the policy and listener editors.
 */

/** The entries of a list field: one per line, trimmed, blank lines dropped. */
export function listEntries(text: string): string[] {
  return text
    .split('\n')
    .map((line) => line.trim())
    .filter((line) => line !== '');
}

/** The 1-based line of `text` holding entry `index` of `listEntries(text)`. */
export function entryLine(text: string, index: number): number {
  let seen = -1;
  const lines = text.split('\n');
  for (let line = 0; line < lines.length; line++) {
    if (lines[line]!.trim() !== '') seen += 1;
    if (seen === index) return line + 1;
  }
  return index + 1;
}
