// Which calls the human has in front of them (#1052). A call counts as shown when it was on screen, in a visible tab, for
// a second; it is reported once until it leaves the screen, however often React draws it and in however many places.
// lib/decisions-ui.html has the same rule for the older page. A showing that can't be reported changes nothing here.
import { createContext, createElement, useContext, useEffect, useMemo, useRef, type JSX, type ReactNode, type RefObject } from "react";
import type { ShownCall } from "../api/types";

export const SHOWN_MS = 1000;

class ScreenWatch {
  /** what draws a call now */
  private cards = new Map<Element, ShownCall>();
  /** "id version" on screen now: its timer, or null once reported */
  private stay = new Map<string, ReturnType<typeof setTimeout> | null>();
  private observer: IntersectionObserver | null = null;
  private queued = false;
  private running = false;

  constructor(private report: (calls: ShownCall[]) => Promise<unknown>) {}

  add(el: Element, call: ShownCall): () => void {
    this.cards.set(el, call);
    this.queue();
    return () => {
      this.cards.delete(el);
      this.queue();
    };
  }

  start(): () => void {
    this.running = true;
    document.addEventListener("visibilitychange", this.look);
    this.look();
    return () => {
      this.running = false;
      document.removeEventListener("visibilitychange", this.look);
      this.look();
    };
  }

  /** One new look for all the cards of a render, so a call that moves from one place to another stays on screen. */
  private queue() {
    if (this.queued) return;
    this.queued = true;
    queueMicrotask(() => {
      this.queued = false;
      this.look();
    });
  }

  private leave(key: string) {
    clearTimeout(this.stay.get(key) ?? undefined);
    this.stay.delete(key);
  }

  private look = () => {
    this.observer?.disconnect();
    this.observer = null;
    const on = this.running && document.visibilityState === "visible" && !!window.IntersectionObserver;
    const cards = on ? new Map(this.cards) : new Map<Element, ShownCall>();
    this.keep(new Set([...cards.values()].map(keyOf)));
    if (!cards.size) return;
    const seen = new Set<Element>();
    this.observer = new IntersectionObserver(
      (entries) => {
        for (const e of entries) {
          // half of the card, or half of the window for a card taller than that
          if (e.isIntersecting && (e.intersectionRatio >= 0.5 || e.intersectionRect.height >= window.innerHeight / 2)) seen.add(e.target);
          else seen.delete(e.target);
        }
        const now = new Map<string, ShownCall>();
        for (const [el, call] of cards) if (seen.has(el)) now.set(keyOf(call), call);
        this.keep(new Set(now.keys()));
        for (const [key, call] of now) if (!this.stay.has(key)) this.stay.set(key, setTimeout(() => this.tell(key, call), SHOWN_MS));
      },
      { threshold: Array.from({ length: 21 }, (_, i) => i / 20) },
    );
    for (const el of cards.keys()) this.observer.observe(el);
  };

  private keep(keys: Set<string>) {
    for (const key of [...this.stay.keys()]) if (!keys.has(key)) this.leave(key);
  }

  private tell(key: string, call: ShownCall) {
    this.stay.set(key, null);
    this.report([call]).catch(() => {});
  }
}

const keyOf = (c: ShownCall) => `${c.id} ${c.version}`;

const Watch = createContext<ScreenWatch | null>(null);
/** true around calls that something else lies over: they are laid out but not seen */
export const Covered = createContext(false);

/** Without this around it, a drawn call counts nothing. */
export function CountShown(p: { report(calls: ShownCall[]): Promise<unknown>; children: ReactNode }): JSX.Element {
  const report = useRef(p.report);
  report.current = p.report;
  const watch = useMemo(() => new ScreenWatch((calls) => report.current(calls)), []);
  useEffect(() => watch.start(), [watch]);
  return createElement(Watch.Provider, { value: watch }, p.children);
}

/** The ref for the element that draws the open call `id`. No id or no version (an older hub): never counted. */
export function useOnScreen<T extends Element>(id: string | null, version: string | null | undefined): RefObject<T | null> {
  const ref = useRef<T>(null);
  const watch = useContext(Watch);
  const covered = useContext(Covered);
  useEffect(() => {
    if (!watch || covered || !ref.current || !id || !version) return;
    return watch.add(ref.current, { id, version });
  }, [watch, covered, id, version]);
  return ref;
}
