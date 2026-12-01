// Turn what xterm.js emits (onData: one string per keystroke, or one chunk for a paste) into the /keys allowlist
// (docs/ui/api-v1.md, "Raw terminal"). Named keys map to their tmux names, printable runs go as {literal}, and any
// sequence the hub would refuse is dropped, since one bad key gets the whole batch a 400 bad_key. Owner: fe-term.
import type { Key } from "../api/types";

/** The hub's cap on one literal, in characters. */
export const LITERAL_MAX = 512;

/** Escape sequences xterm sends for the allowlisted keys (normal and application cursor modes). */
const SEQUENCES: Record<string, Key> = {
  "\x1b[A": "Up",
  "\x1b[B": "Down",
  "\x1b[C": "Right",
  "\x1b[D": "Left",
  "\x1bOA": "Up",
  "\x1bOB": "Down",
  "\x1bOC": "Right",
  "\x1bOD": "Left",
  "\x1b[5~": "PageUp",
  "\x1b[6~": "PageDown",
  "\x1b[H": "Home",
  "\x1bOH": "Home",
  "\x1b[1~": "Home",
  "\x1b[F": "End",
  "\x1bOF": "End",
  "\x1b[4~": "End",
};

/** Single control characters. */
const CONTROLS: Record<string, Key> = {
  "\r": "Enter",
  "\n": "Enter",
  "\t": "Tab",
  "\x7f": "BSpace",
  "\b": "BSpace",
  "\x03": "C-c",
  "\x04": "C-d",
  "\x0c": "C-l",
  "\x15": "C-u",
  "\x12": "C-r",
};

/** Length of the escape sequence starting at s[i] (s[i] is ESC): CSI, SS3, or a lone ESC (1). */
function escapeLength(s: string, i: number): number {
  const next = s[i + 1];
  if (next === "[") {
    // CSI: parameter and intermediate bytes, then one final byte in @..~
    let j = i + 2;
    while (j < s.length && /[0-?]/.test(s[j])) j++;
    while (j < s.length && /[ -/]/.test(s[j])) j++;
    return j < s.length && /[@-~]/.test(s[j]) ? j - i + 1 : s.length - i;
  }
  if (next === "O" && i + 2 < s.length) return 3;
  // Alt+key arrives as ESC + the key: treat it as a lone Escape, and the key follows on its own.
  return 1;
}

/** Map one onData chunk to /keys entries, in order. Unknown sequences and control characters are dropped. */
export function dataToKeys(data: string): Key[] {
  const out: Key[] = [];
  let literal: string[] = [];
  const flush = () => {
    for (let k = 0; k < literal.length; k += LITERAL_MAX) out.push({ literal: literal.slice(k, k + LITERAL_MAX).join("") });
    literal = [];
  };
  const chars = Array.from(data); // code points, so a surrogate pair is never split
  // Work on code points but find escape sequences on the joined string: rebuild an index map.
  let i = 0;
  const s = chars;
  while (i < s.length) {
    const c = s[i];
    if (c === "\x1b") {
      const rest = s.slice(i).join("");
      const len = escapeLength(rest, 0);
      const seq = rest.slice(0, len);
      flush();
      if (len === 1) out.push("Escape");
      else if (SEQUENCES[seq]) out.push(SEQUENCES[seq]);
      // any other CSI/SS3 (focus reports, bracketed-paste markers, F-keys) is dropped
      i += Array.from(seq).length;
      continue;
    }
    const ctl = CONTROLS[c];
    if (ctl) {
      flush();
      out.push(ctl);
    } else if (c >= " ") {
      literal.push(c);
    }
    // other C0 controls are not on the allowlist: drop
    i++;
  }
  flush();
  return out;
}
