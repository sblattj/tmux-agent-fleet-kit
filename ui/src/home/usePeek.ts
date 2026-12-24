// The quick look (#989): resting the mouse on a row, or reaching it with Tab or the arrow keys, shows its item in the
// middle column. Rows carry data-item="call:Q1" (and data-open on the button that opens it); one set of handlers on the
// screen's root does the rest, so a row that goes away under the mouse leaves nothing behind.
import { useCallback, useEffect, useRef, useState, type FocusEvent, type KeyboardEvent, type MouseEvent } from "react";

/** The mouse has to rest this long, so one that only passes by shows nothing. */
export const REST_MS = 120;
/** Between two rows the first one stays this long, so the chat does not flash in between. */
export const LEAVE_MS = 150;

/** In one column (home.css) an item stands in place of the lists: a quick look would take the row away from under the mouse. */
const oneColumn = (): boolean => window.matchMedia("(max-width: 759px)").matches;

const itemAt = (t: EventTarget | null): string | null =>
  t instanceof Element ? ((t.closest("[data-item]") as HTMLElement | null)?.dataset.item ?? null) : null;

export interface Peek {
  key: string | null;
  clear(): void;
  handlers: {
    onMouseMove(e: MouseEvent): void;
    onMouseLeave(): void;
    onFocus(e: FocusEvent): void;
    onBlur(e: FocusEvent): void;
    onKeyDown(e: KeyboardEvent): void;
  };
}

/** `held`: an item was opened to stay, so nothing is previewed over it. */
export function usePeek(held: boolean): Peek {
  const [key, setKey] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const now = useRef<string | null>(null); // on screen
  const next = useRef<string | null>(null); // wanted
  const by = useRef<"mouse" | "keys">("mouse");
  const at = useRef({ x: NaN, y: NaN });
  const lastKey = useRef("");

  const set = useCallback((k: string | null) => {
    clearTimeout(timer.current);
    now.current = next.current = k;
    setKey(k);
  }, []);
  const clear = useCallback(() => set(null), [set]);
  const want = (k: string | null, ms: number) => {
    if (k !== null && oneColumn()) k = null;
    if (k === next.current) return;
    clearTimeout(timer.current);
    next.current = k;
    if (k !== now.current) timer.current = setTimeout(() => set(k), ms);
  };

  useEffect(() => {
    if (held) clear();
  }, [held, clear]);
  useEffect(() => {
    // Only focus that follows a key that moves the focus previews: not a click, and not focus the app moves itself.
    const onKey = (e: globalThis.KeyboardEvent) => void (lastKey.current = e.key);
    const onDown = () => void (lastKey.current = "");
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("pointerdown", onDown, true);
    return () => {
      clearTimeout(timer.current);
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("pointerdown", onDown, true);
    };
  }, []);

  return {
    key: held ? null : key,
    clear,
    handlers: {
      onMouseMove: (e) => {
        // The list moving under a mouse that rests is not the human pointing at something else.
        if (e.clientX === at.current.x && e.clientY === at.current.y) return;
        at.current = { x: e.clientX, y: e.clientY };
        if (held) return;
        const k = itemAt(e.target);
        if (k === null && by.current === "keys") return;
        if (k !== null) by.current = "mouse";
        want(k, k === null ? LEAVE_MS : REST_MS);
      },
      onMouseLeave: () => {
        at.current = { x: NaN, y: NaN };
        if (by.current === "mouse") want(null, LEAVE_MS);
      },
      onFocus: (e) => {
        const k = itemAt(e.target);
        if (held || k === null || !["Tab", "ArrowDown", "ArrowUp"].includes(lastKey.current)) return;
        by.current = "keys";
        want(k, REST_MS);
      },
      onBlur: (e) => {
        if (by.current !== "keys" || itemAt(e.relatedTarget) === itemAt(e.target)) return;
        want(null, LEAVE_MS);
      },
      onKeyDown: (e) => {
        if ((e.key !== "ArrowDown" && e.key !== "ArrowUp") || itemAt(e.target) === null) return;
        const rows = [...((e.target as Element).closest(".panel")?.querySelectorAll<HTMLElement>("[data-item] [data-open]") ?? [])];
        const i = rows.findIndex((r) => itemAt(r) === itemAt(e.target));
        const to = rows[i + (e.key === "ArrowDown" ? 1 : -1)];
        if (!to) return;
        e.preventDefault();
        to.focus();
      },
    },
  };
}
