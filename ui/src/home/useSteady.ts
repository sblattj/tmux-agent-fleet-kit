// While the mouse is over a list, nothing in it moves by itself (#1078): a row that left stays as a grey one, and what is
// new waits until the mouse leaves. What the human does here (`acted`) is no surprise, so that draws the list anew.
import { useRef } from "react";

export interface Place<T> {
  id: string;
  /** the group it stands in: "now", an area, a day */
  group: string;
  item: T;
}
export interface SteadyRow<T> extends Place<T> {
  gone: boolean;
}

export function useSteady<T>(live: Place<T>[], frozen: boolean, acted: number): { rows: SteadyRow<T>[]; news: Place<T>[] } {
  const last = useRef<{ rows: SteadyRow<T>[]; acted: number } | null>(null);
  const was = last.current;
  let rows: SteadyRow<T>[];
  let news: Place<T>[] = [];
  if (!frozen || !was || was.acted !== acted || !was.rows.length) {
    rows = live.map((p) => ({ ...p, gone: false }));
  } else {
    const now = new Map(live.map((p) => [p.id, p]));
    rows = was.rows.map((r) => {
      const p = now.get(r.id);
      return p ? { ...r, item: p.item, gone: false } : { ...r, gone: true };
    });
    const have = new Set(rows.map((r) => r.id));
    news = live.filter((p) => !have.has(p.id));
  }
  last.current = { rows, acted };
  return { rows, news };
}
