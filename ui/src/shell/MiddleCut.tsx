// A long lane name cut in the middle, for the LANES rows and the lane tabs.
import { useLayoutEffect, useRef, type JSX } from "react";
import "./shell.css";

/** Two lanes often differ only at the end ("...-q1291"), so a long name is cut in the middle: the front ends in an
 * ellipsis when there is no room, the last characters always show. */
export const TAIL = 6;

/** The browser cuts at a whole letter and leaves the rest of the room empty; without it the end sits right after the dots. */
function closeGap(head: HTMLElement): void {
  head.style.flex = "";
  const room = head.clientWidth;
  const text = head.firstChild;
  const pen = document.createElement("canvas").getContext("2d");
  if (head.scrollWidth <= room || !text || !pen) return;
  pen.font = getComputedStyle(head).font;
  const dots = pen.measureText("…").width;
  const range = document.createRange();
  range.setStart(text, 0);
  for (let n = text.textContent!.length - 1; n > 0; n--) {
    range.setEnd(text, n);
    const width = Math.ceil(range.getBoundingClientRect().width + dots);
    if (width > room) continue;
    head.style.flex = `0 0 ${width}px`;
    return;
  }
}

export function MiddleCut(p: { text: string }): JSX.Element {
  const head = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    const el = head.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const seen = new ResizeObserver(() => closeGap(el));
    seen.observe(el.parentElement!);
    let on = true;
    void document.fonts?.ready.then(() => on && closeGap(el));
    return () => {
      on = false;
      seen.disconnect();
    };
  }, [p.text]);
  if (p.text.length <= TAIL * 2) return <span className="sess-name">{p.text}</span>;
  return (
    <span className="sess-name sess-mid">
      <span className="sess-head" ref={head}>{p.text.slice(0, -TAIL)}</span>
      <span>{p.text.slice(-TAIL)}</span>
    </span>
  );
}
