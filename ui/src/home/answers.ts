// One answer per version of a call, wherever it is clicked: the list, the chat's card or the open call (#989). The lock
// lives outside the components, since a tab change or a closed view must not allow a second answer.
import { useSyncExternalStore } from "react";
import type { AnswerBody, InputResult } from "../api/types";
import { errorNote } from "../compose/errorNote";
import { isUnsure, surelyFailed } from "./centre/sends";

/** A call as it is on screen. `version` is what the hub checks, so a call that changed since is refused. */
export interface ShownCall {
  id: string;
  num: string;
  version?: string | null;
  /** it was drawn as out of date */
  stale?: boolean;
}
export type Post = (call: ShownCall, body: AnswerBody) => Promise<InputResult>;

export interface AnswerState {
  phase: "free" | "sending" | "sent" | "unsure";
  /** "901a" */
  typed: string;
  note: string | null;
  error: boolean;
}
export type Outcome =
  /** `waits`: it is in the hub, and Undo still works */
  | { kind: "sent"; typed: string; waits?: boolean }
  /** the hub typed nothing */
  | { kind: "refused"; error: unknown }
  /** no clear reply: it may have been typed, so it stays locked */
  | { kind: "unsure"; typed: string; error: unknown };

const FREE: AnswerState = { phase: "free", typed: "", note: null, error: false };
const states = new Map<string, AnswerState>();
const listeners = new Set<() => void>();
let rev = 0;
/** One version of one call: a changed call starts free again. */
const keyOf = (c: ShownCall) => JSON.stringify([c.id, c.version ?? null]);
const changed = () => {
  rev++;
  listeners.forEach((f) => f());
};
const put = (key: string, s: AnswerState) => {
  states.set(key, s);
  changed();
};
const subscribe = (f: () => void) => {
  listeners.add(f);
  return () => void listeners.delete(f);
};

/** For tests: forget every answer. */
export function resetAnswers(): void {
  states.clear();
  changed();
}

/** Where this version's answer stands now, also between two renders. */
export const answerState = (c: ShownCall): AnswerState => states.get(keyOf(c)) ?? FREE;
/** Draws again whenever any answer moves on. */
export const useAnswers = (): number => useSyncExternalStore(subscribe, () => rev);

/** The answer was undone, or the hub never sent it: this version can be answered again. One still on its way stays locked. */
export function freeAnswer(c: Pick<ShownCall, "id" | "version">): void {
  const key = keyOf({ num: "", ...c });
  const phase = states.get(key)?.phase;
  if (phase === undefined || phase === "free" || phase === "sending") return;
  states.delete(key);
  changed();
}

/** Post one letter. null: this version was already answered from here, so nothing was posted. */
export async function answerOnce(call: ShownCall, letter: string, post: Post): Promise<Outcome | null> {
  const key = keyOf(call);
  if (answerState(call).phase !== "free") return null;
  const typed = call.num + letter;
  put(key, { phase: "sending", typed, note: null, error: false });
  try {
    const r = await post(call, { letter });
    if (!r.ok) {
      const error = r.detail ?? "";
      put(key, { ...FREE, note: `Not sent. ${error}`.trim(), error: true });
      return { kind: "refused", error };
    }
    const was = r.typed ?? typed;
    const note = r.waits ? `${was} goes to DECIDE in a few seconds. Undo is at the foot of the page.` : `typed ${was}`;
    put(key, { phase: "sent", typed: was, note, error: false });
    return { kind: "sent", typed: was, ...(r.waits && { waits: true }) };
  } catch (error) {
    if (surelyFailed(error)) {
      put(key, { ...FREE, note: errorNote(error), error: true });
      return { kind: "refused", error };
    }
    const note = isUnsure(error) ? errorNote(error) : `${errorNote(error)}. The answer may have been typed: check the chat, or answer in the box below.`;
    put(key, { phase: "unsure", typed, note, error: true });
    return { kind: "unsure", typed, error };
  }
}
