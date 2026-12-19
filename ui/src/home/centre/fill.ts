// A click on a draft may only put "send N" in the composer (never submit it), and never over the human's own words.
const FILLED = /^\s*send [\w-]+\s*$/i;

/** The composer's new text, or null when it holds something the human typed. */
export function fillDraft(current: string, fill: string): string | null {
  return !current.trim() || FILLED.test(current) ? fill.trim() : null;
}
