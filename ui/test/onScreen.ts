// A browser's idea of what is on screen, driven by a test (#1052): the test DOM lays nothing out, so its own
// IntersectionObserver never reports. `ratio` says how much of a call's card shows; `move()` tells the observers.
type Told = (entries: IntersectionObserverEntry[]) => void;

export function fakeScreen(idOf: (el: Element) => string) {
  const live = new Set<{ tell: Told; els: Set<Element> }>();
  const ratio = new Map<string, number>();
  const heights = new Map<string, number>();
  let visibility: DocumentVisibilityState = "visible";
  const real = window.IntersectionObserver;
  const entry = (el: Element) => {
    const r = el.isConnected ? (ratio.get(idOf(el)) ?? 0) : 0; // a hidden tab does not make this 0
    return { target: el, isIntersecting: r > 0, intersectionRatio: r, intersectionRect: { height: r * (heights.get(idOf(el)) ?? 100) } } as unknown as IntersectionObserverEntry;
  };
  class Fake {
    me: { tell: Told; els: Set<Element> };
    constructor(tell: Told) {
      this.me = { tell, els: new Set() };
      live.add(this.me);
    }
    observe(el: Element) {
      const first = this.me.els.size === 0;
      this.me.els.add(el);
      // like a browser: one first report for everything observed, a moment later
      if (first) queueMicrotask(() => live.has(this.me) && this.me.tell([...this.me.els].map(entry)));
    }
    disconnect() {
      live.delete(this.me);
    }
  }
  const put = (o: unknown) => Object.defineProperty(window, "IntersectionObserver", { configurable: true, writable: true, value: o });
  put(Fake);
  Object.defineProperty(globalThis, "IntersectionObserver", { configurable: true, writable: true, value: Fake });
  Object.defineProperty(document, "visibilityState", { configurable: true, get: () => visibility });
  return {
    ratio,
    heights,
    observers: () => live.size,
    move: () => live.forEach((o) => o.tell([...o.els].map(entry))),
    tab(state: DocumentVisibilityState) {
      visibility = state;
      document.dispatchEvent(new Event("visibilitychange"));
    },
    restore() {
      live.clear();
      put(real);
      Object.defineProperty(globalThis, "IntersectionObserver", { configurable: true, writable: true, value: real });
      delete (document as { visibilityState?: unknown }).visibilityState;
    },
  };
}
