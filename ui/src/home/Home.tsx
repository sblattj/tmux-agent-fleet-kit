// The main screen (#989, #1078): the open calls on the left, the chat with DECIDE in the centre, and on the right what was
// answered, what is snoozed and the rest of the fleet. Resting on a call or a draft shows it over the chat, and a click
// keeps it there; the message box under it never moves. An answer waits in the hub for a few seconds (ledger.ts), and the
// line at the foot says so, with Undo. Only this file polls the new routes; the panels get props.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type JSX, type MouseEvent } from "react";
import { isUnsupported, type Api } from "../api/client";
import {
  ApiError,
  STALE_VERSION,
  type AnswerBody,
  type AnswerEntry,
  type Call,
  type CallsState,
  type DecideCard,
  type DecisionsState,
  type OutboxState,
  type InputImage,
  type InputResult,
  type LanesState,
  type SnoozedCall,
  withVersion,
} from "../api/types";
import { DecideChat } from "./centre/DecideChat";
import { DecideComposer } from "./centre/DecideComposer";
import { addressTo, fillDraft } from "./centre/fill";
import { ItemView } from "./centre/ItemView";
import { Covered } from "../calls/onScreen";
import { answerOnce, doubtAnswers, type Post } from "./answers";
import { callKey, draftKey, type Item } from "./item";
import { Decisions, MOVED_MS } from "./left/Decisions";
import { Desks } from "./left/Desks";
import { Lanes } from "./left/Lanes";
import { mergePage } from "./mergePage";
import { Drafts } from "./right/Drafts";
import { Tokens } from "./right/Tokens";
import { Wire } from "./right/Wire";
import { panelProps, useRoute } from "./useRoute";
import { usePeek } from "./usePeek";
import { Pane } from "../shell/Pane";
import { Tools } from "./Tools";
import { sameTopic } from "../calls/SnoozeUntil";
import { putOff } from "../calls/putOff";
import { errorNote } from "../compose/errorNote";
import { dotState } from "../shell/status";
import { BottomBar, type Hint } from "./BottomBar";
import { areaName, areaOf, filtering, matches, matchesSnoozed, NO_FILTER, sections, type Filter } from "./callFacts";
import { askBatch, Batch, type BatchAsk, batchTrouble } from "./centre/Batch";
import { CHANGED_MS, type OpenCallKeys } from "./centre/OpenCall";
import { isUnsure, surelyFailed } from "./centre/sends";
import { changeWords, idsOf } from "./entryWords";
import { KeysDialog, useKeys } from "./Keys";
import { LiveAnswers, needsEye, useLedger, type PutItem } from "./ledger";
import { Answered } from "./right/Answered";
import { oneLine, tokens } from "./right/format";
import { SnoozedPanel } from "./right/SnoozedPanel";
import { SnoozeDialog } from "./SnoozeDialog";
import { useStillClicks } from "./stillClicks";
import { TopBar } from "./TopBar";
import "./home.css";

export const CHAT_MS = 1000;
export const OUTBOX_MS = 5000;
export const DECISIONS_MS = 5000;
export const RELAY_MS = 5000;
export const DESKS_MS = 5000;
export const BURN_MS = 15_000;

const NONE: Call[] = [];
/** Refusals that say the list on screen is old. */
const REREAD = new Set([STALE_VERSION, "no_call", "already_answered", "out_of_date", "facts_changed", "not_in_a_batch"]);

/** The last thing done here: an answer in the hub, or a line of its own, for a snooze or a call brought back. */
type Act = { entry: string } | { text: string; error?: boolean; undo?: () => void };

export interface HomeProps {
  api: Api;
  lanes: LanesState | null;
  calls: CallsState | null;
  /** the text box's content, held above the tabs so it outlives a tab change */
  text: string;
  onText(text: string): void;
  /** the call or draft kept open over the chat, "call:Q1" or "draft:ID" */
  held?: string | null;
  /** null closes it */
  onHold(key: string | null): void;
  /** "cmd", "lane:NAME": the tab ids App.buildTabs makes */
  onOpenTab(id: string): void;
  /** read the calls again now */
  onReloadCalls(): void;
}

/** The chat's merged cards, the cursor and the page before. */
function useDecideChat(api: Api) {
  const [cards, setCards] = useState<DecideCard[]>([]);
  const [older, setOlder] = useState<string | null>(null);
  const cursor = useRef<string | null>(null);
  const route = useRoute(async () => {
    const asked = cursor.current;
    const page = await api.decideChat(asked ? { after: asked } : {});
    // The first page, and a reset one, say what is before them; a page of news does not.
    if (!asked || page.reset) setOlder(page.older);
    setCards((prev) => mergePage(prev, page));
    cursor.current = page.cursor;
    return page;
  }, CHAT_MS);

  const loadOlder = useCallback(async () => {
    if (!older) return;
    const session = cursor.current?.split(":")[0];
    const page = await api.decideChat({ before: older });
    // A new session replaced the list while this was on its way: the page belongs to the old one.
    if (cursor.current?.split(":")[0] !== session) return;
    setCards((prev) => mergePage(prev, page, true));
    setOlder(page.older);
  }, [api, older]);

  return { ...route, cards, hasOlder: older !== null, loadOlder };
}

/** The chat's live call cards with `allow` and the label (#1052) from the calls list. */
export function withAllow(cards: DecideCard[], calls: CallsState | null): DecideCard[] {
  const by = new Map(calls?.calls.map((c) => [c.id, c]));
  return cards.map((c) => {
    const row = c.type === "call" && c.live ? by.get(c.call) : undefined;
    if (c.type !== "call" || !row) return c;
    return { ...c, ...(row.allow && { allow: row.allow }), ...(row.callLabel && { callLabel: row.callLabel }), ...(row.facts && { facts: row.facts }) };
  });
}

/** What a key stands for now. An open call wins over an answered one with the same id. */
export function findItem(key: string, calls: CallsState | null, answered: DecisionsState | null, outbox: OutboxState | null): Item | null {
  const call = calls?.calls.find((c) => callKey(c.id) === key);
  if (call) return { kind: "call", call };
  const row = answered?.decisions?.find((d) => callKey(d.id) === key);
  if (row) return { kind: "answered", row };
  const draft = outbox?.drafts?.find((d) => draftKey(d.id) === key);
  return draft ? { kind: "draft", draft, gone: false } : null;
}

/** What was last seen under a key, once it is gone: the words stay, nothing in it can be picked. */
function goneItem(last: Item): Item {
  if (last.kind === "call") return { kind: "closed", call: last.call };
  return last.kind === "draft" ? { ...last, gone: true } : last;
}

/** not typed yet, or being typed: how it ends is still open */
const leaving = (e: AnswerEntry | null | undefined): boolean => e?.state === "waiting" || e?.state === "sending";

export function Home(p: HomeProps): JSX.Element {
  const { api } = p;
  const burn = useRoute(() => api.burn(), BURN_MS);
  const outbox = useRoute(() => api.outbox(), OUTBOX_MS);
  const decisions = useRoute(() => api.decisionsRecent(20), DECISIONS_MS);
  const relay = useRoute(() => api.relayMessages(20), RELAY_MS);
  const desks = useRoute(() => api.desks(), DESKS_MS);
  const chat = useDecideChat(api);

  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 5000);
    return () => clearInterval(t);
  }, []);

  // Which answers a call takes is on GET /calls only; a call whose facts changed must not be picked from the chat either.
  const cards = useMemo(() => withAllow(chat.cards, p.calls), [chat.cards, p.calls]);

  const desk = chat.data?.decide ?? p.calls?.decide ?? p.lanes?.desks.decide ?? null;
  const reload = () => {
    p.onReloadCalls();
    chat.reload();
  };

  const ledger = useLedger(api, true, reload);
  const [act, setAct] = useState<Act | null>(null);
  const [acted, setActed] = useState(0);
  const undoAtFoot = useRef(false);
  const did = (a: Act) => {
    setAct(a);
    setActed((n) => n + 1);
  };

  /** Into the hub, where it waits and can be taken back; a hub without that types it at once. */
  const toHub = async (items: PutItem[]): Promise<AnswerEntry> => {
    setHint(null); // "click again" must not stand beside the answer that click just gave
    try {
      const e = await ledger.put(items);
      did({ entry: e.id });
      // Asked twice after a lost reply, the hub may say it was taken back in between.
      if (e.state === "undone") throw new ApiError(409, "undone", "It was taken back, so nothing was sent.");
      return e;
    } catch (e) {
      if (e instanceof ApiError && REREAD.has(e.error)) reload();
      throw e;
    }
  };
  const post: Post = async (call, body): Promise<InputResult> => {
    if (ledger.on !== false && call.version) {
      try {
        const e = await toHub([{ id: call.id, ...body, version: call.version, sawStale: !!call.stale }]);
        // Asked twice after a lost reply, the hub may say how the first one ended.
        if (e.state === "not-sent") throw new ApiError(409, "not_sent", e.reason ?? "The hub did not send it.");
        if (e.state === "unsure") throw new ApiError(409, "unsure", e.reason ?? "It may not have arrived.");
        after([call.id]);
        return { ok: true, typed: e.typed, waits: true };
      } catch (e) {
        if (!isUnsupported(e)) throw e;
      }
    }
    try {
      const r = await api.answer(call.id, withVersion(body, call.version));
      reload();
      return r;
    } catch (e) {
      if (e instanceof ApiError && e.error === STALE_VERSION) reload();
      throw e;
    }
  };
  const answer = (card: { call: string; num: string; version?: string | null; stale?: boolean }, body: AnswerBody) =>
    post({ id: card.call, num: card.num, version: card.version, stale: card.stale }, body);

  const send = async (text: string, images?: InputImage[]): Promise<InputResult> => {
    if (!desk) throw new ApiError(409, "no_desk", "No DECIDE desk is running.");
    const r = await (images ? api.input(desk, text, true, images) : api.input(desk, text, true));
    chat.reload();
    // An open call covers the chat, and DECIDE may take a while: without this line the words just vanish from the box.
    const said = text.replace(/\s+/g, " ").trim();
    const line = `Typed into DECIDE: ${said.length > 90 ? said.slice(0, 89).trimEnd() + "…" : said || "a picture"}`;
    // Never in the place of an Undo that still holds: beside it then.
    if (undoAtFoot.current) setHint({ text: line, good: true });
    else did({ text: line });
    return r;
  };

  // Neither of these wipes the human's own words (null then), and neither sends.
  const put = (next: string | null): boolean => {
    if (next !== null) p.onText(next);
    return next !== null;
  };

  // The call or draft over the chat: the one kept open, else the one under the mouse or the keyboard focus.
  const root = useRef<HTMLDivElement>(null);
  const view = useRef<HTMLElement>(null);
  const held = p.held ?? null;
  const { onHold } = p;
  const last = useRef<{ key: string; item: Item } | null>(null);
  const peek = usePeek(held !== null);
  const key = held ?? peek.key;
  const found = key ? findItem(key, p.calls, decisions.data, outbox.data) : null;
  let item = found;
  if (key && found) last.current = { key, item: found };
  else if (held && last.current?.key === held) item = goneItem(last.current.item);

  // The calls the lists show: one whose answer is on its way, or that such an answer closes too, is out of them.
  const all = p.calls?.calls ?? NONE;
  const away = useMemo(() => {
    const ids = new Set(ledger.live.keys());
    for (const c of all) if (ledger.live.has(c.id)) c.facts?.joinedWith.forEach((id) => ids.add(id));
    return ids;
  }, [ledger.live, all]);
  const openCalls = useMemo(() => all.filter((c) => !away.has(c.id)), [all, away]);
  const [filter, setFilter] = useState<Filter>(NO_FILTER);
  const listed = useMemo(() => openCalls.filter((c) => matches(c, filter)), [openCalls, filter]);
  const order = sections(listed).flatMap((s) => s.calls.map((c) => c.id));
  const latestOrder = useRef(order);
  latestOrder.current = order;

  const [tickedRaw, setTicked] = useState<ReadonlySet<string>>(new Set());
  const ticked = useMemo(() => new Set([...tickedRaw].filter((id) => openCalls.some((c) => c.id === id))), [tickedRaw, openCalls]);
  const tick = (ids: string[], on: boolean) =>
    setTicked((was) => {
      const next = new Set(was);
      for (const id of ids) if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  const [batch, setBatch] = useState<BatchAsk | null>(null);
  const batchNow = useRef(batch);
  batchNow.current = batch;
  const [asking, setAsking] = useState<{ ids: string[]; group?: { area: string; ids: string[] }; was?: SnoozedCall } | null>(null);
  const [keysOpen, setKeysOpen] = useState(false);
  const [chatOpen, setChatOpen] = useState(false); // phone width: the chat in place of the list

  const toView = useRef(false);
  const toList = useRef(false);
  const open = (k: string, byKey: boolean) => {
    toView.current = byKey;
    onHold(k);
    if (byKey && k === held) view.current?.focus();
  };
  useLayoutEffect(() => {
    if (held && toView.current) view.current?.focus();
    toView.current = false;
  }, [held]);
  // What had the focus is gone and nothing took its place: on to the list, on a row's title, which opens and never answers.
  useLayoutEffect(() => {
    if (!toList.current) return;
    toList.current = false;
    if (document.activeElement === document.body) root.current?.querySelector<HTMLElement>(".home-left [data-open], .home-left .panel-head")?.focus({ preventScroll: true });
  });
  /** The human is done with these calls. When one of them is open, the next one takes its place, or the review it was read from. */
  const after = (ids: string[]) => {
    const at = heldNow.current;
    if (!at || !ids.some((id) => callKey(id) === at)) return;
    const gone = new Set(ids);
    for (const c of all) if (gone.has(c.id)) c.facts?.joinedWith.forEach((id) => gone.add(id));
    const list = latestOrder.current;
    const i = list.findIndex((id) => callKey(id) === at);
    // From one that needs an answer now to the next of those, also when it came in above; else down the list.
    const now = sections(listed).find((s) => s.key === "now")?.calls.map((c) => c.id) ?? [];
    const urgent = now.some((id) => callKey(id) === at) ? now.find((id) => !gone.has(id) && list.includes(id)) : undefined;
    const next = i < 0 ? undefined : (urgent ?? list.slice(i + 1).find((id) => !gone.has(id)) ?? list.slice(0, i).reverse().find((id) => !gone.has(id)));
    const on = document.activeElement;
    const inView = on === document.body || !!view.current?.contains(on) || !!on?.closest("[role=dialog]");
    if (batch || !next) {
      toList.current = inView && !batch;
      onHold(null);
    } else open(callKey(next), inView);
  };
  const { clear } = peek;
  const close = useCallback(() => {
    // Back to its row, unless the human is writing in the box.
    const at = document.activeElement;
    const back = held && (at === document.body || view.current?.contains(at ?? null));
    clear();
    onHold(null);
    if (back) {
      const row = [...(root.current?.querySelectorAll<HTMLElement>("[data-item]") ?? [])].find((r) => r.dataset.item === held);
      row?.querySelector<HTMLElement>("[data-open]")?.focus();
    }
  }, [held, clear, onHold]);
  const shown = key !== null && item !== null;
  const closeTop = (): boolean => {
    if (shown) close();
    else if (batch) setBatch(null);
    else if (chatOpen) setChatOpen(false);
    else return false;
    return true;
  };
  const heldNow = useRef(held);
  heldNow.current = held;

  const textNow = useRef(p.text);
  textNow.current = p.text;

  const undo = async (id: string) => {
    const e = ledger.entries.find((x) => x.id === id);
    try {
      const r = await ledger.undo(id);
      if (r.undone) {
        did({ entry: id });
        if (e?.items.length === 1) open(callKey(e.items[0]!.id), false);
      } else if (r.state === "not-sent") did({ text: `${e ? idsOf(e) : "It"}: nothing to undo, the hub had not sent it. Answered shows why.`, error: true });
      else if (e && (r.state === "typed" || r.state === "recorded")) change(e);
      else {
        did({ entry: id }); // it may still turn out as not sent: the foot follows what the hub says
        if (r.state === "sending") setHint({ text: "It is being typed right now, so it can't be taken back.", entry: id });
      }
    } catch (x) {
      const why = surelyFailed(x) ? "The hub did not take it back" : "The hub did not reply to Undo, so it may or may not be taken back";
      did({ text: `${why}. Answered shows what happened. ${errorNote(x)}`, error: true });
    }
  };
  /** It has gone: only DECIDE can change it, in the human's own words. */
  const change = (e: AnswerEntry) => {
    if (p.calls?.decideTyping === false) {
      did({ text: `${idsOf(e)}: the answer has gone to ${desk ?? "DECIDE"}, so it can't be taken back here. Tell ${desk ?? "DECIDE"} in its own terminal what to change.`, error: true });
      return;
    }
    const one = e.items.length === 1 ? e.items[0]! : null;
    const filled = one ? fillChange(changeWords(one)) : false;
    const how = filled ? "Finish the words in the box and press Enter." : `Tell ${desk ?? "DECIDE"} in the box what to change.`;
    did({ text: `${idsOf(e)}: the answer has gone to ${desk ?? "DECIDE"}, so it can't be taken back here. ${how}`, error: true });
  };
  const fillChange = (words: string): boolean => {
    const next = fillDraft(textNow.current, words);
    if (next === null) return false;
    p.onText(next + " ");
    // only a phone has to be shown the box
    if (window.matchMedia?.("(max-width: 759px)").matches) setChatOpen(true);
    return true;
  };

  /** null: done. Else why nothing was snoozed. */
  const snooze = async (ids: string[], when: string, was?: SnoozedCall): Promise<string | null> => {
    const by = new Map<string, { topic: string; ids: string[] }>();
    for (const id of ids) {
      const topic = all.find((c) => c.id === id)?.topic;
      const k = topic && ids.length > 1 ? "t " + topic.toLowerCase() : "c " + id;
      const g = by.get(k) ?? { topic: topic ?? "", ids: [] };
      g.ids.push(id);
      by.set(k, g);
    }
    const done: string[] = [];
    const said: string[] = [];
    const refused: string[] = [];
    for (const g of by.values()) {
      try {
        const r = await putOff(api, g.ids.length > 1 ? { topic: g.topic, ids: g.ids } : { id: g.ids[0]! }, when);
        done.push(...(r.ok ? r.ids : []));
        (r.ok ? said : refused).push(r.text);
      } catch (e) {
        refused.push(errorNote(e));
        if (!done.length) break; // a time that can't be read is wrong for every one of them
      }
    }
    p.onReloadCalls();
    if (!done.length) return refused[0] ?? "Nothing was snoozed.";
    const text = said.length > 2 ? `${done.length} calls snoozed: ${when}.` : said.join(" ");
    did({
      text: [text, ...refused].join(" "),
      error: refused.length > 0,
      // an older hub can't say which snooze a call has, so there is nothing to take back with
      undo: was?.until ? () => void moveBack(was) : p.calls?.snoozedCalls ? () => void bringBack(done) : undefined,
    });
    tick(done, false);
    after(done);
    return null;
  };
  const moveBack = async (r: SnoozedCall) => {
    try {
      did({ text: (await api.snooze(r.id, r.until!)).text ?? `${r.id} is snoozed until its old time again.` });
    } catch (e) {
      did({ text: errorNote(e), error: true });
    }
    p.onReloadCalls();
  };
  /** Undo of a snooze. The hub's list says which snooze each one has now. */
  const bringBack = async (ids: string[]) => {
    const said: string[] = [];
    let failed: string | null = null;
    try {
      const rows = (await api.calls()).snoozedCalls ?? [];
      for (const id of ids) {
        const r = rows.find((x) => x.id === id);
        if (!r?.canReturn) failed = `${id} is not among the snoozed calls any more.`;
        else said.push((await api.unsnooze(id, r.token)).text);
      }
    } catch (e) {
      failed = errorNote(e);
    }
    did({ text: [said.length > 2 ? `${said.length} calls are back in the list.` : said.join(" "), failed].filter(Boolean).join(" "), error: failed !== null });
    p.onReloadCalls();
  };
  const wake = async (r: SnoozedCall) => {
    try {
      const { text } = await api.unsnooze(r.id, r.token);
      did({ text, ...(r.kind === "time" && r.until && { undo: () => void moveBack(r) }) });
    } catch (e) {
      did({ text: errorNote(e), error: true });
    }
    p.onReloadCalls();
  };
  const askSnooze = (ids: string[]) => {
    const can = ids.filter((id) => all.find((c) => c.id === id)?.allow?.includes("snooze") ?? true);
    const one = can.length === 1 ? all.find((c) => c.id === can[0]) : undefined;
    if (!can.length) return did({ text: `${ids.join(", ")} can't be snoozed.`, error: true });
    setAsking({ ids: can, ...(one?.topic && { group: { area: areaName(areaOf(one)), ids: sameTopic(one, openCalls) } }) });
  };
  const askBatchOf = (title: string, ids: string[]) => {
    onHold(null);
    clear();
    setBatch(askBatch(title, ids, openCalls));
  };
  const presets = p.calls?.snoozePresets;

  const snoozeDraft = async (id: string) => {
    const r = await api.snoozeDraft(id, "1d");
    outbox.reload();
    if (heldNow.current === draftKey(id)) close();
    return r;
  };

  // The desks and lanes stand under lists that grow and shrink. A click soon after they moved was aimed at what stood
  // there before: it opens nothing.
  const above = [ledger.entries.map((e) => e.id + e.state), p.calls?.snoozed, decisions.data?.decisions?.filter((d) => !all.some((c) => c.id === d.id)).length, outbox.data?.drafts?.length].join(" ");
  const before = useRef(above);
  const movedAt = useRef(-Infinity);
  useLayoutEffect(() => {
    if (before.current !== above) movedAt.current = performance.now();
    before.current = above;
  }, [above]);
  const onSideClick = (e: MouseEvent) => {
    if (e.detail === 0 || performance.now() - movedAt.current >= MOVED_MS) return;
    if (!(e.target as Element).closest(".sess-row, .sess-fold")) return;
    e.preventDefault();
    e.stopPropagation();
  };

  // The last thing done. Without one on this page, an answer that still waits, from another page or before a reload.
  const waiting = ledger.entries.filter((e) => e.state === "waiting");
  const actEntry = act && "entry" in act ? ledger.entries.find((e) => e.id === act.entry) : undefined;
  const local = act && "text" in act ? act : null;
  const barEntry = local ? null : (actEntry ?? waiting[0] ?? null);
  undoAtFoot.current = !!local?.undo || leaving(barEntry);
  const more = waiting.filter((e) => e !== barEntry).length;
  const undoLast = (): boolean => {
    if (local?.undo) local.undo();
    else if (barEntry && ["waiting", "sending", "typed", "recorded"].includes(barEntry.state)) void undo(barEntry.id);
    // One the line does not name is shown first: the next press takes it back.
    else if (waiting[0]) did({ entry: waiting[0].id });
    else return false;
    return true;
  };

  const keys = useRef<OpenCallKeys>(null);
  const filterBox = useRef<HTMLInputElement>(null);
  const heldCall = held && found?.kind === "call" ? found.call : null;
  const writeIn = (name: string): boolean => {
    const ok = put(addressTo(p.text, name));
    if (ok) root.current?.querySelector<HTMLElement>(".dc-composer textarea")?.focus();
    return ok;
  };
  const step = (by: 1 | -1): boolean => {
    const i = heldCall ? order.indexOf(heldCall.id) : -1;
    const to = i < 0 ? order[by === 1 ? 0 : order.length - 1] : order[i + by];
    if (to === undefined) return false;
    open(callKey(to), true);
    return true;
  };
  useKeys((k, e) => {
    const at = e.target instanceof Element ? e.target : null;
    // in a list the arrows go from row to row (usePeek), in the open text they scroll
    if (k === "j" || (k === "ArrowDown" && !at?.closest(".item-full, aside, [data-item]"))) return step(1);
    if (k === "k" || (k === "ArrowUp" && !at?.closest(".item-full, aside, [data-item]"))) return step(-1);
    if (k === "u") return undoLast();
    if (k === "/") {
      filterBox.current?.focus();
      filterBox.current?.select();
      return true;
    }
    if (k === "?") {
      setKeysOpen(true);
      return true;
    }
    if (k === "s" && (heldCall || ticked.size)) {
      askSnooze(heldCall ? [heldCall.id] : [...ticked]);
      return true;
    }
    if (!heldCall) return false;
    if (k === "x") tick([heldCall.id], !ticked.has(heldCall.id));
    else if (k === "t") writeIn(heldCall.id);
    else if (/^[a-i]$/.test(k)) keys.current?.press(k);
    else if (k === "Enter") keys.current?.press(null);
    else return false;
    return true;
  });
  const top = useRef(closeTop);
  top.current = closeTop;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || e.defaultPrevented || document.querySelector("[role=dialog]")) return;
      if (top.current()) e.preventDefault();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const jump = (panel: string) => {
    const el = [...(root.current?.querySelectorAll<HTMLElement>(".panel") ?? [])].find((x) => x.getAttribute("aria-label") === panel);
    el?.scrollIntoView?.({ block: "start" });
    el?.querySelector<HTMLElement>(".panel-head")?.focus({ preventScroll: true });
  };
  const working = p.lanes?.lanes.filter((l) => dotState(l) === "working").length;
  const stats = [
    ...(working === undefined ? [] : [{ text: `${working} ${working === 1 ? "lane" : "lanes"} working`, panel: "Lanes" }]),
    ...(outbox.data?.drafts ? [{ text: `${outbox.data.drafts.length} ${outbox.data.drafts.length === 1 ? "draft" : "drafts"}`, panel: "Drafts" }] : []),
    ...(burn.data?.h1 ? [{ text: `${tokens(burn.data.h1.total)} tokens this hour`, panel: "Tokens" }] : []),
  ];
  const areas = useMemo(() => [...new Set(openCalls.map(areaOf))].sort((x, y) => x.localeCompare(y)), [openCalls]);
  const snoozedRows = p.calls?.snoozedCalls ?? (p.calls?.snoozed ? null : []);
  const lastWord = useMemo(() => {
    const c = [...chat.cards].reverse().find((x) => x.type === "text" && x.role === "assistant");
    return c?.type === "text" ? oneLine(c.text) : "";
  }, [chat.cards]);
  // The open call as it was last drawn: its words are answered as they were read.
  const shownCall = heldCall && `${heldCall.id} ${heldCall.version} ${heldCall.stale}`;
  const openedAt = useRef(-Infinity);
  useLayoutEffect(() => {
    openedAt.current = performance.now();
  }, [shownCall]);
  const answerOwn = async (text: string): Promise<string | null> => {
    if (!heldCall) return "The call is no longer open. Nothing was sent.";
    if (performance.now() - openedAt.current < CHANGED_MS) return `${heldCall.id} just opened or changed. Nothing was sent; press again.`;
    const r = await answerOnce(heldCall, { text }, post);
    if (!r) return `${heldCall.id} already has an answer from this page. Nothing was sent.`;
    if (r.kind === "sent") return null;
    const why = typeof r.error === "string" ? r.error : errorNote(r.error);
    if (r.kind === "unsure") return `The hub did not reply, so the answer may or may not be on its way. Look at Answered before you send it again. ${why}`;
    return `Not sent. ${why}`;
  };

  const deskLane = p.lanes?.lanes.find((l) => l.name === desk);
  // A desk lane has no tab of its own: it is on CMD.
  const openLane = (name: string) => {
    const desks: (string | null)[] = p.lanes ? Object.values(p.lanes.desks) : [];
    p.onOpenTab(desks.includes(name) ? "cmd" : "lane:" + name);
  };

  const [hint, setHint] = useState<Hint | null>(null);
  useEffect(() => {
    if (!hint) return;
    const t = setTimeout(() => setHint(null), 5000);
    return () => clearTimeout(t);
  }, [hint]);
  const clicks = useStillClicks(root, () => setHint({ text: "The page moved under the mouse just then, so that click did nothing. Click again." }));

  const shownNow = useRef(shown);
  shownNow.current = shown;

  const midOpen = shown || batch !== null;
  return (
    <LiveAnswers.Provider value={ledger.live}>
      <div className="home" data-layout="home" data-mid={midOpen || chatOpen} ref={root} {...peek.handlers} {...clicks}>
        <TopBar
          open={p.calls ? openCalls.length : null}
          snoozed={p.calls?.snoozed}
          shown={listed.length}
          filter={filter}
          onFilter={setFilter}
          areas={areas}
          filterRef={filterBox}
          stats={stats}
          onJump={jump}
          onDesks={() => p.onOpenTab("cmd")}
          onKeys={() => setKeysOpen(true)}
          onChat={() => setChatOpen(true)}
        />
        <div className="home-cols">
          <aside className="home-left" aria-label="Decisions">
            <Decisions
              calls={p.calls ? listed : null}
              empty={filtering(filter) ? "No open call fits this filter." : undefined}
              post={post}
              held={held}
              onOpen={open}
              onStale={reload}
              acted={acted}
              ticked={ticked}
              onTick={tick}
              onBatch={ledger.on ? askBatchOf : undefined}
              onSnooze={askSnooze}
              trouble={ledger.entries.filter(needsEye)}
              onTrouble={() => jump("Answered")}
            />
          </aside>
          <main className="home-centre">
            <button type="button" className="btn phone-only home-back" onClick={closeTop}>
              Back to the list
            </button>
            <div className="home-stage">
              {/* it stays mounted and keeps its size, so the chat is where the human left it */}
              <Covered.Provider value={midOpen}>
                <div className="home-chat" data-under={midOpen} inert={midOpen}>
                  {chat.unsupported ? (
                    // an older hub: DECIDE's plain chat, with its own chat/terminal toggle
                    <Pane lane={deskLane} slot="decide" api={api} className="pane-grow home-old-chat" />
                  ) : (
                    <DecideChat
                      cards={cards}
                      working={chat.data?.working ?? null}
                      desk={desk}
                      error={chat.error}
                      onAnswer={answer}
                      onOpenCall={(id) => open(callKey(id), true)}
                      onOlder={chat.loadOlder}
                      hasOlder={chat.hasOlder}
                    />
                  )}
                </div>
              </Covered.Provider>
              {batch && (
                <div hidden={shown}>
                  <Batch
                    key={batch.no}
                    ask={batch}
                    calls={openCalls}
                    onOpen={(k) => open(k, true)}
                    onClose={() => {
                      toList.current = true;
                      setBatch(null);
                    }}
                    onAnswer={async (go) => {
                      const here = () => batchNow.current?.no === batch.no;
                      try {
                        await toHub(go.map(({ call, letter }) => ({ id: call.id, letter, version: call.version!, sawStale: false })));
                      } catch (e) {
                        if (isUnsure(e) || !surelyFailed(e)) doubtAnswers(go);
                        // Closed or covered while it was being sent: nothing else on the page would say it.
                        if (!here() || shownNow.current) did({ text: `${go.map((g) => g.call.id).join(", ")}: ${batchTrouble(e)}`, error: true });
                        throw e;
                      }
                      if (here()) {
                        toList.current = true;
                        setBatch(null);
                      }
                      tick(go.map((g) => g.call.id), false);
                    }}
                  />
                </div>
              )}
              {key !== null && item !== null && (
                <ItemView
                  key={key}
                  item={item}
                  kept={held !== null}
                  desk={desk ?? "DECIDE"}
                  text={p.text}
                  typing={p.calls?.decideTyping}
                  boxRef={view}
                  onClose={close}
                  post={post}
                  onSnooze={() => item?.kind === "call" && askSnooze([item.call.id])}
                  keys={keys}
                  onUndo={(id) => void undo(id)}
                  leavesAt={(id) => {
                    const e = ledger.entries.find((x) => x.id === id);
                    return e ? ledger.leavesAt(e) : null;
                  }}
                  onSnoozeDraft={outbox.data?.snoozed === undefined ? undefined : snoozeDraft}
                  readDraft={(id) => api.draftText(id)}
                  onAddress={writeIn}
                  onFill={(t) => put(fillDraft(p.text, t))}
                />
              )}
            </div>
            {held !== null && lastWord && (
              <div className="home-last">
                <span className="one-line">
                  <b>{desk ?? "DECIDE"}:</b> {lastWord}
                </span>
                <button
                  type="button"
                  className="btn-link"
                  onClick={() => {
                    close();
                    setBatch(null);
                    setChatOpen(true);
                  }}
                >
                  Open chat
                </button>
              </div>
            )}
            <DecideComposer
              desk={desk}
              text={p.text}
              onText={p.onText}
              onSend={send}
              disabled={!desk}
              typing={p.calls?.decideTyping}
              answer={heldCall && !heldCall.facts?.send && !ledger.live.has(heldCall.id) && (heldCall.allow?.includes("own") ?? true) ? { id: heldCall.id, run: answerOwn } : null}
            />
          </main>
          <aside className="home-right" aria-label="Answered, snoozed and the rest of the fleet" onClickCapture={onSideClick}>
            <Answered
              entries={ledger.entries}
              recorded={panelProps(decisions, now)}
              open={new Set(all.map((c) => c.id))}
              held={held}
              onOpen={open}
              onUndo={(id) => void undo(id)}
              onSettle={ledger.settle}
              onChange={(words) => {
                if (p.calls?.decideTyping === false) did({ text: `Tell ${desk ?? "DECIDE"} in its own terminal what to change.`, error: true });
                else if (!fillChange(words)) did({ text: "Your own words are in the box, so it was left alone.", error: true });
              }}
              leavesAt={ledger.leavesAt}
            />
            <SnoozedPanel
              count={p.calls?.snoozed}
              rows={snoozedRows && snoozedRows.filter((r) => matchesSnoozed(r, filter))}
              filtered={filtering(filter)}
              acted={acted}
              onBack={(r) => void wake(r)}
              onNewTime={presets ? (r) => setAsking({ ids: [r.id], was: r }) : undefined}
            />
            <Drafts {...panelProps(outbox, now)} held={held} onOpen={open} />
            <Desks view={panelProps(desks, now)} lanes={p.lanes} onOpenTab={p.onOpenTab} />
            <Lanes lanes={p.lanes} calls={p.calls} onOpenLane={openLane} />
            <Tokens {...panelProps(burn, now)} />
            <Wire {...panelProps(relay, now)} />
            {p.calls && <Tools calls={p.calls} api={api} />}
          </aside>
        </div>
        <BottomBar
          entry={barEntry}
          leavesAt={barEntry ? ledger.leavesAt(barEntry) : null}
          more={more}
          local={local}
          hint={hint?.entry && !leaving(ledger.entries.find((x) => x.id === hint.entry)) ? null : hint}
          noWait={ledger.on === false}
          trouble={ledger.on ? ledger.error : null}
          onUndo={(id) => void undo(id)}
          onChange={change}
        />
        {asking && (
          <SnoozeDialog
            ids={asking.ids}
            group={asking.group}
            presets={presets}
            run={(ids, when) => snooze(ids, when, asking.was)}
            onClose={() => setAsking((now) => (now === asking ? null : now))} // a late reply closes its own window only
          />
        )}
        {keysOpen && <KeysDialog onClose={() => setKeysOpen(false)} />}
      </div>
    </LiveAnswers.Provider>
  );
}
