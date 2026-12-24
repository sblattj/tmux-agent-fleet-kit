// What the middle column can show over the chat (#989): an open call, an answered one or a draft, named by one key.
// Also the short summaries of the lists, which use only fields the call or the draft already has. Nothing here asks a
// model anything.
import type { Call, DecisionRow, DraftRow } from "../api/types";
import { oneLine, recWord, sendText } from "./right/format";

export const callKey = (id: string): string => "call:" + id;
export const draftKey = (id: string): string => "draft:" + id;

export type Item =
  | { kind: "call"; call: Call }
  | { kind: "answered"; row: DecisionRow }
  /** it was on screen and then left the open calls; its last text stays, its buttons do not */
  | { kind: "closed"; call: Call }
  | { kind: "draft"; draft: DraftRow; gone: boolean };

/** A sentence shorter than this ("OK?", "Which one?") says nothing without the one before it. */
const SHORT = 25;
/** "ask-1219-own-thing " at the front of a question is a name for machines. */
const MACHINE_ID = /^(?=[\w-]*\d)\w+(?:-\w+){3,}:?\s+/;

/** The name at the front of a question that only machines use, and the question without it: "ask-1219-own-thing Ship it?"
 * or "bread#12 (box-7f3a): Ship it?", where the ticket stays. */
export function splitId(question: string): { id: string | null; text: string } {
  const front = MACHINE_ID.exec(question);
  if (front) return { id: front[0].trim().replace(/:$/, ""), text: question.slice(front[0].length) };
  const inside = /^(\S+#\d+) \(([\w.-]*\d[\w.-]*)\):\s+(?=\S)/.exec(question);
  return inside ? { id: inside[2]!, text: `${inside[1]}: ${question.slice(inside[0].length)}` } : { id: null, text: question };
}

/** The sentence of a question that asks something; without one, the first sentence. Always text of the question. */
export function summaryOf(question: string | null | undefined): string {
  const q = oneLine(question).replace(/\*\*|`/g, "").replace(MACHINE_ID, "");
  const parts = (q.match(/.*?[.?!]+["')\]]*(?=\s|$)|.+$/g) ?? []).map((s) => s.trim()).filter(Boolean);
  const i = parts.findIndex((s) => /\?["')\]]*$/.test(s));
  if (i < 0) return parts[0] ?? "";
  const ask = parts[i]!;
  return ask.length < SHORT && i > 0 ? `${parts[i - 1]} ${ask}` : ask;
}

/** What a list shows for a call: the asker's own summary (#996), else the asking sentence of its question. */
export function callSummary(c: { id: string; question: string; summary?: string | null }): string {
  return oneLine(c.summary) || summaryOf(c.question) || c.id;
}

/** An option's words without its letter. Some older answered calls have it in the text too: "a: yes" under "a". */
export function optionText(o: { letter: string; text: string }): string {
  const text = oneLine(o.text);
  return text.toLowerCase().startsWith(o.letter.toLowerCase() + ": ") ? text.slice(o.letter.length + 2) : text;
}

/** `fleet outbox ll` cuts a draft's first line at this many characters, without a mark. */
const LINE_CUT = 80;

/** A draft's first line. One that was cut ends on a whole word and an ellipsis. */
export function draftLine(d: DraftRow): string {
  const line = oneLine(d.line);
  return line.length < LINE_CUT ? line : line.replace(/\s+\S*$/, "") + "…";
}

/** A draft in one line: its topic, then its first line when the hub knows it. */
export function draftSummary(d: DraftRow): string {
  return [oneLine(d.topic), draftLine(d)].filter(Boolean).join(": ") || d.id;
}

/** The number at the front of "901: my words" or "901a": the call such a message answers. */
export function addressed(text: string): string | null {
  return /^\s*Q?(\d+)(?:\s*[a-z])?\s*(?::|$)/i.exec(text)?.[1] ?? null;
}

const PLACE: Record<string, string> = {
  teams: "a Teams chat", messages: "a text message", slack: "a Slack message", jira: "a comment on the ticket",
  outlook: "an email", email: "an email", gmail: "an email",
};

/** A "copy" draft goes out by hand: DECIDE refuses send N for it, and sent N says it went out. */
export const byHand = (d: DraftRow): boolean => recWord(d.rec) === "copy";

/** What to do with a copy draft now. No app can send it, so it never says that it waits for something. */
export function copyWords(d: DraftRow, number: string | null | undefined): string {
  const paste = `into ${PLACE[oneLine(d.app).toLowerCase()] ?? "a message"} to send it.`;
  const then = sendText(number) ? ` Then type "sent ${number}" in DECIDE.` : "";
  return (d.flags?.includes("copied") ? `Copied. Paste it ${paste}` : `Copy it, then paste it ${paste}`) + then;
}

/** The option an answered call was picked by. The hub sends the kind ("own", "refuse") as the pick of any other answer. */
export function pickedLetter(d: DecisionRow): string | null {
  return d.pick && d.pick !== d.kind ? d.pick : null;
}
