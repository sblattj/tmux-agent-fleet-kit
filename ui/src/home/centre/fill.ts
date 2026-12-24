// What a click may put in the composer. It never submits, and never replaces the human's own words.

/** What these buttons put there themselves: "send 3", "Q901:", "draft demo-1:" with nothing after it. */
const OURS = /^\s*(?:send [\w-]+|Q?\d+:|draft \S+:|Q\d+: change my answer from .* to)\s*$/i;
/** A message that already says what it is about. */
const ABOUT = /^\s*(?:Q?\d+(?:\s*[a-z])?|draft \S+)\s*:/i;

/** "send 3" from a draft: the composer's new text, or null when it holds something the human typed. */
export function fillDraft(current: string, fill: string): string | null {
  return !current.trim() || OURS.test(current) ? fill.trim() : null;
}

/** Put "Q901:" in front, so the box itself says which call the words are for. null: it already names something else. */
export function addressTo(current: string, name: string): string | null {
  if (!current.trim() || OURS.test(current)) return `${name}: `;
  if (current.trimStart().toLowerCase().startsWith(`${name.toLowerCase()}:`)) return current;
  return ABOUT.test(current) ? null : `${name}: ${current.trimStart()}`;
}
