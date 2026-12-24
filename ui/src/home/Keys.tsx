// The keys of the main screen (#1078). None of them works while the human types in a box or a dialog is open, and a key
// that is held down does its thing once.
import { useEffect, useRef, type JSX } from "react";
import { Dialog } from "./Dialog";

const LIST: [string, string][] = [
  ["j, down", "the next call"],
  ["k, up", "the call before"],
  ["a to i", "pick that answer on the open call"],
  ["Enter", "take the pick when both agree and nothing speaks against it"],
  ["s, then a number", "snooze the open call, or the ticked ones"],
  ["x", "tick the open call"],
  ["t", "answer in your own words"],
  ["u", "undo the last thing"],
  ["/", "filter"],
  ["Esc", "close what is open"],
  ["?", "this list"],
];

export function KeysDialog(p: { onClose(): void }): JSX.Element {
  return (
    <Dialog title="Keys" onClose={p.onClose}>
      <dl className="keys">
        {LIST.map(([k, what]) => [<dt key={k}>{k}</dt>, <dd key={k + "d"}>{what}</dd>])}
      </dl>
      <button type="button" className="btn" onClick={p.onClose}>
        Close
      </button>
    </Dialog>
  );
}

const typing = (t: EventTarget | null): boolean =>
  t instanceof Element && !!t.closest("input:not([type=checkbox]), textarea, select, [contenteditable=true], [role=dialog]");

/** `onKey` gets a plain key press outside every box; true: it was used. */
export function useKeys(onKey: (key: string, e: KeyboardEvent) => boolean): void {
  const latest = useRef(onKey);
  latest.current = onKey;
  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.metaKey || e.ctrlKey || e.altKey) return;
      if (typing(e.target) || document.querySelector("[role=dialog]")) return;
      // Enter and Space belong to the button that has the focus.
      if ((e.key === "Enter" || e.key === " ") && e.target instanceof Element && e.target.closest("button, a, summary, input")) return;
      if (e.repeat && !["j", "k", "ArrowDown", "ArrowUp"].includes(e.key)) return;
      if (latest.current(e.key, e)) e.preventDefault();
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, []);
}
