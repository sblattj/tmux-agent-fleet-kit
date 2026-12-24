// What the page says about an answer that waits in the hub or left it (#1078): the same words at the foot of the page,
// in the Answered list and on the call itself.
import type { AnswerEntry, AnswerItem } from "../api/types";
import { oneLine } from "./right/format";

export const idsOf = (e: AnswerEntry): string => {
  const ids = e.items.map((i) => i.id);
  return ids.length > 3 ? `${ids.length} calls (${ids.slice(0, 2).join(", ")} ...)` : ids.join(", ");
};

/** "a: ship it on Friday", or the human's own words. */
export function saidOf(i: AnswerItem): string {
  const words = oneLine(i.letter ? i.says : (i.text ?? i.says));
  return i.letter ? [i.letter, words].filter(Boolean).join(": ") : words;
}

const what = (e: AnswerEntry): string => (e.items.length === 1 ? `${e.items[0]!.id}, ${saidOf(e.items[0]!)}` : `${e.items.length} answers, ${e.typed}`);

/** One sentence on where an answer is. A waiting one ends before its countdown. */
export function entryLine(e: AnswerEntry): string {
  switch (e.state) {
    case "waiting":
      return `${what(e)}. Goes to DECIDE`;
    case "undone":
      return `Undone, nothing was sent: ${what(e)}.`;
    case "sending":
      return `${what(e)}. Going to DECIDE now.`;
    case "typed":
      return e.unrecorded
        ? `${what(e)}. DECIDE got it and has not recorded it yet. Look in the chat.`
        : `${what(e)}. DECIDE has it.`;
    case "recorded":
      return `${what(e)}. Recorded.`;
    case "not-sent":
      return `Not sent: ${what(e)}. ${e.reason ?? ""}`.trim();
    case "unsure":
      return `It may not have arrived: ${what(e)}. ${e.reason ?? ""} Look in DECIDE's chat before you answer again.`;
    case "settled":
      return `${idsOf(e)} can be answered again.`;
  }
}

/** What goes in the message box to change an answer that has gone: DECIDE reads it as words, the human finishes it. */
export function changeWords(i: { id: string; letter?: string | null }): string {
  return `${i.id}: change my answer${i.letter ? ` from ${i.letter}` : ""} to `;
}
