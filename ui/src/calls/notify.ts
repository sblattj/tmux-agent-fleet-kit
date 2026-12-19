// Desktop notifications for new calls (#985), as the older decisions page sends them. In the desktop app the page must
// not send any: the app does that itself (fleet app notify), and its window gives this page no access to them.
import { useEffect, useRef } from "react";
import type { CallsState } from "../api/types";

const inDesktopApp = () => "__TAURI_INTERNALS__" in window;

/** The Notify button: ask the browser for permission and say how it went. `on` is false when the fleet turned it off. */
export async function askToNotify(on: boolean): Promise<{ text: string; error: boolean }> {
  if (inDesktopApp()) return { text: "The Fleet UI app already notifies you about new calls.", error: false };
  if (!("Notification" in window)) return { text: "This browser has no desktop notifications.", error: true };
  let answer: string;
  try {
    answer = await Notification.requestPermission();
  } catch {
    return { text: "This browser refused desktop notifications.", error: true };
  }
  if (answer === "denied") return { text: "Notifications are blocked for this page; allow them in the browser's site settings.", error: true };
  if (answer !== "granted") return { text: "Notifications are still off.", error: false };
  if (!on) return { text: "Allowed, but decisions-ui.json has \"notify\": false, so none are sent.", error: false };
  return { text: "Notifications are on for new calls.", error: false };
}

/** One notification per call that shows up after the first load. A click focuses the page and calls onOpen(id). */
export function useCallNotifications(state: CallsState | null, onOpen: (id: string) => void): void {
  const known = useRef<Set<string> | null>(null);
  const open = useRef(onOpen);
  open.current = onOpen;
  useEffect(() => {
    if (!state) return;
    const seen = known.current;
    known.current = new Set([...(seen ?? []), ...state.calls.map((c) => c.id)]);
    // `notify` is missing on an older hub, where the Notify button is hidden too
    if (!seen || !state.notify || inDesktopApp()) return;
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    for (const c of state.calls.filter((c) => !seen.has(c.id))) {
      const n = new Notification(`DECISIONS: ${c.id} from ${c.from}`, { body: c.question.slice(0, 180), tag: c.id });
      n.onclick = () => {
        window.focus();
        open.current(c.id);
        n.close();
      };
    }
  }, [state]);
}
