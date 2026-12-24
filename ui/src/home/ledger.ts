// The answers that wait in the hub (#1078). The hub holds each one for ten seconds and types it itself, so nothing here
// has a timer that sends: this only shows what the hub says, puts an answer there and takes it back.
import { createContext, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { isUnsupported, type Api } from "../api/client";
import { ApiError, type AnswerEntry, type AnswersState, type PutAnswers, type UndoResult } from "../api/types";
import { freeAnswer } from "./answers";
import { surelyFailed } from "./centre/sends";
import { useRoute } from "./useRoute";

export const ANSWERS_MS = 1000;
/** A recorded answer keeps its call off the list this long, until the list was read again. */
const JUST_S = 8;

export type PutItem = PutAnswers["items"][number];

const COMES_BACK = new Set(["undone", "not-sent", "settled"]);

/** An answer that still holds its call: it waits, is on its way, or nobody knows whether it arrived. */
export const isLive = (e: AnswerEntry): boolean =>
  ["waiting", "sending", "typed", "unsure"].includes(e.state) || (e.state === "recorded" && e.ago < JUST_S);

/** What the page still has to say about an answer that went wrong. */
export const needsEye = (e: AnswerEntry): boolean => e.state === "unsure" || e.state === "not-sent" || e.unrecorded;

/** Call id to the live answer it has, for every list and card on the page. */
export const LiveAnswers = createContext<ReadonlyMap<string, AnswerEntry>>(new Map());

export interface Ledger {
  /** null until the hub answered; false: a hub without the wait, which answers at once and has no undo */
  on: boolean | null;
  wait: number;
  /** newest first */
  entries: AnswerEntry[];
  live: ReadonlyMap<string, AnswerEntry>;
  error: string | null;
  put(items: PutItem[]): Promise<AnswerEntry>;
  /** `undone`: taken back, nothing was typed. Else `state` says what became of it. */
  undo(id: string): Promise<UndoResult>;
  settle(id: string): Promise<void>;
  /** when an entry leaves, by performance.now() */
  leavesAt(e: AnswerEntry): number | null;
}

// Answers whose sending got no clear reply. The next good read tells: not in the hub's list, so it never got there. Kept
// outside the page part, like the locks they undo: a tab change must not leave a call locked for good.
let doubt: { id: string; version: string; at: number }[] = [];

let clicks = 0;
/** crypto.randomUUID needs a secure page; the hub only wants a name no other click has. */
const newKey = (): string => `${Date.now().toString(36)}-${(++clicks).toString(36)}-${Math.random().toString(36).slice(2, 12)}`;

export function useLedger(api: Api, wanted: boolean, onMoved: () => void): Ledger {
  // What this page put there, kept over a read that started before it: that one can't know it yet.
  const own = useRef(new Map<string, { entry: AnswerEntry; at: number }>());
  const due = useRef(new Map<string, number>());
  const [tick, setTick] = useState(0);
  const readAt = useRef(-Infinity);
  const latest = useRef<AnswersState | null>(null);

  const note = useCallback((e: AnswerEntry) => {
    if (e.leavesIn === null) due.current.delete(e.id);
    else {
      // The hub's whole seconds jitter; the first word on an answer stands unless a later one is well off it.
      const at = performance.now() + e.leavesIn * 1000;
      const was = due.current.get(e.id);
      if (was === undefined || Math.abs(was - at) > 1500) due.current.set(e.id, at);
    }
  }, []);

  const read = useCallback(async () => {
    const started = performance.now();
    const got = await api.answers();
    got.entries.forEach(note);
    readAt.current = started;
    latest.current = got;
    for (const [id, o] of own.current) if (o.at < started) own.current.delete(id);
    const known = new Set(got.entries.filter(isLive).flatMap((e) => e.items.map((i) => i.id)));
    doubt = doubt.filter((d) => {
      if (d.at >= started) return true;
      if (!known.has(d.id)) freeAnswer(d);
      return false;
    });
    return got;
  }, [api, note]);
  const route = useRoute(read, ANSWERS_MS, wanted);

  const keep = useCallback(
    (entry: AnswerEntry) => {
      note(entry);
      own.current.set(entry.id, { entry, at: performance.now() });
      setTick((n) => n + 1);
    },
    [note],
  );

  const entries = useMemo(() => {
    const mine = [...own.current.values()].map((o) => o.entry);
    const ids = new Set(mine.map((e) => e.id));
    return [...mine.reverse(), ...(route.data?.entries ?? []).filter((e) => !ids.has(e.id))];
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [route.data, tick]);

  const live = useMemo(() => {
    const m = new Map<string, AnswerEntry>();
    for (const e of entries) if (isLive(e)) for (const i of e.items) if (!m.has(i.id)) m.set(i.id, e);
    return m;
  }, [entries]);

  // A call whose newest answer came back can be answered again; and once one was recorded the lists are old.
  const states = entries.map((e) => e.id + e.state).join(" ");
  const before = useRef("");
  const moved = useRef(onMoved);
  moved.current = onMoved;
  useEffect(() => {
    const newest = new Set<string>();
    for (const e of entries)
      for (const i of e.items) {
        const k = JSON.stringify([i.id, i.version]);
        if (!newest.has(k) && COMES_BACK.has(e.state)) freeAnswer(i);
        newest.add(k);
      }
    if (before.current && before.current !== states) moved.current();
    before.current = states;
  }, [states]);

  const put = useCallback(
    async (items: PutItem[]): Promise<AnswerEntry> => {
      const body: PutAnswers = { key: newKey(), items };
      try {
        const { entry } = await api.putAnswer(body);
        keep(entry);
        return entry;
      } catch (e) {
        if (isUnsupported(e) || surelyFailed(e)) throw e;
        // No clear answer. The same key again is the same answer, so asking once more can't answer twice.
        await new Promise((r) => setTimeout(r, 400));
        try {
          const { entry } = await api.putAnswer(body);
          keep(entry);
          return entry;
        } catch (again) {
          // Only the hub's own word on this answer (400, 409) says the first try did not get there. A 403 from a hub that
          // was restarted in between does not: that hub still sends what the old one wrote down.
          if (again instanceof ApiError && (again.status === 400 || again.status === 409)) throw again;
          // answerOnce locks the call right after this, and a read that starts later settles it
          setTimeout(() => doubt.push(...items.map((i) => ({ id: i.id, version: i.version, at: performance.now() }))));
          throw e;
        }
      }
    },
    [api, keep],
  );

  const { reload } = route;
  const undo = useCallback(
    async (id: string): Promise<UndoResult> => {
      const r = await api.undoAnswer(id);
      const e = own.current.get(id)?.entry ?? latest.current?.entries.find((x) => x.id === id);
      if (e) keep({ ...e, state: r.state, leavesIn: null, ago: 0 });
      reload();
      return r;
    },
    [api, keep, reload],
  );
  const settle = useCallback(
    async (id: string) => {
      try {
        keep((await api.settleAnswer(id)).entry);
      } catch (e) {
        // It was recorded in the meantime: the next read shows that, and there is nothing left to settle.
        if (!(e instanceof ApiError && e.error === "not_settled")) throw e;
      }
      reload();
    },
    [api, keep, reload],
  );

  const on = route.unsupported ? false : route.data ? true : null;
  return {
    on: wanted ? on : false,
    wait: route.data?.wait ?? 10,
    entries,
    live,
    error: route.error,
    put,
    undo,
    settle,
    leavesAt: (e) => due.current.get(e.id) ?? null,
  };
}
