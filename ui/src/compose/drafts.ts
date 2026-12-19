// Half-typed text, one draft per lane or call (#992). It lives outside the boxes, so a tab switch neither loses it nor
// hands it to the next lane, and a send that ends after a switch reports to the box it came from. In memory only, per
// Api: a reload drops it, and nothing goes to disk or the address. Owner: fe-compose.
import { useCallback, useSyncExternalStore } from "react";
import type { Api } from "../api/client";
import type { Call, Lane } from "../api/types";

export interface Draft {
  text: string;
  /** what the last send said */
  note: { text: string; error: boolean } | null;
  sending: boolean;
  /** calls only: the callVersion the text was written for */
  version: string | null;
}

const EMPTY: Draft = { text: "", note: null, sending: false, version: null };

class Drafts {
  private all = new Map<string, Draft>();
  private listeners = new Set<() => void>();
  subscribe = (fn: () => void) => {
    this.listeners.add(fn);
    return () => void this.listeners.delete(fn);
  };
  get(key: string): Draft {
    return this.all.get(key) ?? EMPTY;
  }
  set(key: string, patch: Partial<Draft>) {
    this.all.set(key, { ...this.get(key), ...patch });
    this.listeners.forEach((fn) => fn());
  }
}

const stores = new WeakMap<Api, Drafts>();

function draftsOf(api: Api): Drafts {
  let s = stores.get(api);
  if (!s) stores.set(api, (s = new Drafts()));
  return s;
}

/** Which lane a draft belongs to: a new lane under an old name has another laneId. An older hub sends only the name. */
export const laneKey = (l: Pick<Lane, "name" | "laneId">): string => l.laneId || l.name;

/** What the human read when answering. Its age and the like are left out: they change without the call changing. */
export const callVersion = (c: Call): string =>
  JSON.stringify([c.question, c.options.map((o) => [o.letter, o.text, o.rec, o.downside]), c.subject ?? null]);

export interface DraftBox extends Draft {
  patch: (p: Partial<Draft>) => void;
  /** The human's typing. A "sent" note goes, an error stays until the next send. */
  type: (text: string, version?: string) => void;
  /** Sent: empty the box, unless other text was typed meanwhile. */
  clear: (sent: string) => void;
}

export function useDraft(api: Api, key: string): DraftBox {
  const store = draftsOf(api);
  const draft = useSyncExternalStore(store.subscribe, () => store.get(key));
  const patch = useCallback((p: Partial<Draft>) => store.set(key, p), [store, key]);
  return {
    ...draft,
    patch,
    type: (text, version) => {
      const was = store.get(key);
      // text that goes on from older text keeps the version that text was written for
      patch({ text, note: was.note?.error ? was.note : null, version: !text ? null : was.text ? was.version : (version ?? null) });
    },
    clear: (sent) => {
      if (store.get(key).text === sent) patch({ text: "", version: null });
    },
  };
}
