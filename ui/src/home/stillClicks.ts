// A click that was aimed at something else (#1078). A banner, a new line or a changed call can move the page in the moment
// between the look and the click, and then the click lands on a button nobody chose. So the page remembers where each
// button that does something stood, and a mouse click on one that moved a moment ago does nothing but say so. A key
// press follows the focus and is let through, but a key that is held down presses its button once.
import { useEffect, useRef, type KeyboardEvent, type MouseEvent, type RefObject } from "react";

export const STILL_MS = 600;
const LOOK_MS = 150;
/** a flick goes on by itself after the finger has left: scrolls this close behind each other are one movement */
const FLICK_MS = 200;
/** closer than this is the same place */
const NEAR_PX = 6;

/** What answers, sends, brings back or opens. Not Undo: it moves with its seconds, and must never be refused. */
const BUTTONS = ".wait-rec, .oc-option, .dc-option, .batch-foot .btn-main, .batch-open, .done-row button, .snz-row button, .ans-bad button, .sess-row, .sess-fold";

interface Spot {
  x: number;
  y: number;
  /** the same place inside everything that scrolls around it */
  inX: number;
  inY: number;
  movedAt: number;
}

/** null: nobody can reach it. What another view or a dialog covers keeps its size. */
function place(el: Element): Omit<Spot, "movedAt"> | null {
  if (el.closest("[inert]")) return null;
  const over = document.querySelector("[aria-modal=true]");
  if (over && !over.contains(el)) return null;
  const r = el.getBoundingClientRect();
  if (!r.width && !r.height) return null;
  let left = 0;
  let top = 0;
  for (let at = el.parentElement; at; at = at.parentElement) {
    left += at.scrollLeft;
    top += at.scrollTop;
  }
  return { x: r.left, y: r.top, inX: r.left + left, inY: r.top + top };
}
const far = (ax: number, ay: number, bx: number, by: number) => Math.abs(ax - bx) > NEAR_PX || Math.abs(ay - by) > NEAR_PX;

export function useStillClicks(root: RefObject<HTMLElement | null>, onRefused: () => void) {
  const spots = useRef(new WeakMap<Element, Spot>());
  const scrolledAt = useRef(-Infinity);
  /** true: it stands where it stood a moment ago */
  const still = (el: Element, now: number): boolean => {
    const p = place(el);
    if (!p) {
      spots.current.delete(el); // hidden: when it is back, it just came
      return true;
    }
    const was = spots.current.get(el);
    // One that just came was not there to be aimed at.
    let movedAt = was ? was.movedAt : now;
    // Scrolled by the human's own hand, it moved on the screen and not in its list.
    if (was && far(p.x, p.y, was.x, was.y) && (far(p.inX, p.inY, was.inX, was.inY) || now - scrolledAt.current > STILL_MS)) movedAt = now;
    spots.current.set(el, { ...p, movedAt });
    return now - movedAt >= STILL_MS;
  };
  const latest = useRef(still);
  latest.current = still;

  useEffect(() => {
    const look = () => {
      if (document.hidden) return;
      const now = performance.now();
      root.current?.querySelectorAll(BUTTONS).forEach((el) => latest.current(el, now));
    };
    let dragging = false;
    const scrolled = () => (scrolledAt.current = performance.now());
    // The page scrolls by script too, so a scroll counts only right behind the hand's own, or while the bar is dragged.
    const goesOn = () => {
      if (dragging || performance.now() - scrolledAt.current < FLICK_MS) scrolled();
    };
    const down = (e: Event) => (dragging = (e as unknown as { button?: number }).button === 0 && e.target instanceof Element && !e.target.closest("button, a, input, textarea, select, label"));
    const up = () => (dragging = false);
    look();
    const t = setInterval(look, LOOK_MS);
    const el = root.current;
    el?.addEventListener("wheel", scrolled, { passive: true });
    el?.addEventListener("touchmove", scrolled, { passive: true });
    el?.addEventListener("mousedown", down);
    window.addEventListener("mouseup", up);
    window.addEventListener("scroll", goesOn, { passive: true, capture: true });
    return () => {
      clearInterval(t);
      el?.removeEventListener("wheel", scrolled);
      el?.removeEventListener("touchmove", scrolled);
      el?.removeEventListener("mousedown", down);
      window.removeEventListener("mouseup", up);
      window.removeEventListener("scroll", goesOn, { capture: true });
    };
  }, [root]);

  return {
    onClickCapture(e: MouseEvent) {
      const el = e.detail > 0 && e.target instanceof Element ? e.target.closest(BUTTONS) : null;
      if (!el || still(el, performance.now())) return;
      e.preventDefault();
      e.stopPropagation();
      onRefused();
    },
    onKeyDownCapture(e: KeyboardEvent) {
      if (e.repeat && (e.key === "Enter" || e.key === " ") && e.target instanceof Element && e.target.closest("button")) e.preventDefault();
    },
  };
}
