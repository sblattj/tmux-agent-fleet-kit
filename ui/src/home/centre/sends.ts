// One message at a time to each desk. This lives outside the composer, which goes away on a tab change, so a message
// still on its way can't be sent a second time from a fresh composer.
import { useSyncExternalStore } from "react";
import { ApiError, type InputResult } from "../../api/types";
import { errorNote, unsentNote } from "../../compose/errorNote";

export interface SendState {
  sending: boolean;
  note: string | null;
  /** the text whose send got no clear answer: it may have arrived, so Enter alone does not repeat it */
  unsure: string | null;
  /** a text that arrived and still has to be cleared from the box */
  arrived: string | null;
}

const IDLE: SendState = { sending: false, note: null, unsure: null, arrived: null };
const states = new Map<string, SendState>();
const listeners = new Set<() => void>();

function put(desk: string, s: Partial<SendState>): void {
  states.set(desk, { ...(states.get(desk) ?? IDLE), ...s });
  listeners.forEach((f) => f());
}
const subscribe = (f: () => void) => {
  listeners.add(f);
  return () => void listeners.delete(f);
};

export const useSends = (desk: string): SendState => useSyncExternalStore(subscribe, () => states.get(desk) ?? IDLE);
export const cleared = (desk: string): void => put(desk, { arrived: null });

/** For tests: forget every send. */
export function resetSends(): void {
  states.clear();
  listeners.forEach((f) => f());
}

/** The hub pressed Enter and the desk did not react (#998): a 4xx, and still it may have been sent. */
export const isUnsure = (e: unknown): boolean => e instanceof ApiError && e.error === "unsure";
/** The hub answered and sent nothing (any other 4xx). Anything else may have reached the desk. */
export const surelyFailed = (e: unknown): boolean => e instanceof ApiError && e.status >= 400 && e.status < 500 && !isUnsure(e);

export async function sendOnce(desk: string, text: string, onSend: (t: string) => Promise<InputResult>, again = false): Promise<void> {
  const s = states.get(desk) ?? IDLE;
  if (!text.trim() || s.sending || (s.unsure === text && !again)) return;
  put(desk, { sending: true, note: null, unsure: null, arrived: null });
  try {
    await onSend(text);
    put(desk, { sending: false, arrived: text });
  } catch (e) {
    const sure = surelyFailed(e);
    const where = /^\s*send\b/i.test(text) ? ` Type it in the ${desk} pane itself.` : "";
    put(desk, {
      sending: false,
      unsure: sure ? null : text,
      note: sure
        ? unsentNote(e) + where
        : unsentNote(isUnsure(e) ? e : new Error(errorNote(e))), // a 5xx gives no clear answer either
    });
  }
}
