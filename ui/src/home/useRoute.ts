// Polling for the main screen (#989): one route in, {data, error, unsupported, ageS} out. Only Home.tsx uses it.
import { useCallback, useEffect, useRef, useState } from "react";
import { isUnsupported } from "../api/client";
import type { PanelProps } from "../api/types";

/** An older hub may be updated and restarted under the open app, so an unsupported route is asked again, slowly. */
export const UNSUPPORTED_MS = 60_000;

export function errorText(e: unknown): string {
  return e instanceof Error && e.message ? e.message : String(e);
}

/** Read fn now, every ms, and at once after reload(). Reads never overlap. A failed read keeps the last data. */
export function useRoute<T>(
  fn: () => Promise<T>,
  ms: number,
  on = true,
): { data: T | null; error: string | null; unsupported: boolean; reload: () => void } {
  const [st, setSt] = useState<{ data: T | null; error: string | null; unsupported: boolean }>({
    data: null,
    error: null,
    unsupported: false,
  });
  const latest = useRef(fn);
  latest.current = fn;
  const kick = useRef<() => void>(() => {});

  useEffect(() => {
    if (!on) return;
    let stopped = false;
    let busy = false;
    let again = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const run = async () => {
      if (busy) {
        again = true;
        return;
      }
      busy = true;
      clearTimeout(timer);
      let wait = ms;
      try {
        const data = await latest.current();
        if (!stopped) {
          setSt((s) => (s.data === data && !s.error && !s.unsupported ? s : { data, error: null, unsupported: false }));
        }
      } catch (e) {
        const unsupported = isUnsupported(e);
        if (unsupported) wait = Math.max(ms, UNSUPPORTED_MS);
        if (!stopped) setSt((s) => ({ data: unsupported ? null : s.data, error: unsupported ? null : errorText(e), unsupported }));
      }
      busy = false;
      if (stopped) return;
      if (again) {
        again = false;
        void run();
      } else timer = setTimeout(() => void run(), wait);
    };
    kick.current = () => void run();
    void run();
    return () => {
      stopped = true;
      clearTimeout(timer);
      kick.current = () => {};
    };
  }, [ms, on]);

  const reload = useCallback(() => kick.current(), []);
  return { ...st, reload };
}

/** The age in whole seconds of data read at `at`, or null. */
export function ageOf(at: string | null | undefined, now: number): number | null {
  const t = at ? Date.parse(at) : NaN;
  return Number.isNaN(t) ? null : Math.max(0, Math.round((now - t) / 1000));
}

/** A panel route's state as the panel's props. `error` also carries the hub's own "last refresh failed". */
export function panelProps<T extends { at: string | null; error: string | null }>(
  r: { data: T | null; error: string | null; unsupported: boolean },
  now: number,
): PanelProps<T> {
  return {
    data: r.data,
    error: r.error ?? r.data?.error ?? null,
    unsupported: r.unsupported,
    ageS: ageOf(r.data?.at, now),
  };
}
