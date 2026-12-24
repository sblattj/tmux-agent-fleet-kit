// The main screen (#989): decisions, desks and lanes on the left, the chat with DECIDE in the centre, tokens, drafts and
// the wire on the right. Resting on a call or a draft shows it over the chat, and a click keeps it there; the message
// box under it never moves. Only this file polls the new routes; the panels get props.
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type JSX, type MouseEvent } from "react";
import type { Api } from "../api/client";
import {
  ApiError,
  STALE_VERSION,
  type AnswerBody,
  type CallsState,
  type DecideCard,
  type DecisionsState,
  type OutboxState,
  type InputImage,
  type InputResult,
  type LanesState,
  withVersion,
} from "../api/types";
import { DecideChat } from "./centre/DecideChat";
import { DecideComposer } from "./centre/DecideComposer";
import { addressTo, fillDraft } from "./centre/fill";
import { ItemView } from "./centre/ItemView";
import { Covered } from "../calls/onScreen";
import type { Post } from "./answers";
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
import { Snoozed, SnoozeSaid } from "../calls/Snoozed";
import { sameTopic, type Later } from "../calls/SnoozeUntil";
import { putOff } from "../calls/putOff";
import "./home.css";

export const CHAT_MS = 1000;
export const OUTBOX_MS = 5000;
export const DECISIONS_MS = 5000;
export const RELAY_MS = 5000;
export const DESKS_MS = 5000;
export const BURN_MS = 15_000;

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
    return { ...c, ...(row.allow && { allow: row.allow }), ...(row.callLabel && { callLabel: row.callLabel }) };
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

  const post: Post = async (call, body): Promise<InputResult> => {
    try {
      const r = await api.answer(call.id, withVersion(body, call.version));
      reload();
      return r;
    } catch (e) {
      if (e instanceof ApiError && e.error === STALE_VERSION) reload();
      throw e;
    }
  };
  const answer = (card: { call: string; num: string; version?: string | null }, body: AnswerBody) =>
    post({ id: card.call, num: card.num, version: card.version }, body);

  const send = async (text: string, images?: InputImage[]): Promise<InputResult> => {
    if (!desk) throw new ApiError(409, "no_desk", "No DECIDE desk is running.");
    const r = await (images ? api.input(desk, text, true, images) : api.input(desk, text, true));
    chat.reload();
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

  const toView = useRef(false);
  const open = (k: string, byKey: boolean) => {
    toView.current = byKey;
    onHold(k);
    if (byKey && k === held) view.current?.focus();
  };
  useLayoutEffect(() => {
    if (held && toView.current) view.current?.focus();
    toView.current = false;
  }, [held]);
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
  useEffect(() => {
    if (!shown) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing) return;
      e.preventDefault();
      close();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [shown, close]);

  const heldNow = useRef(held);
  heldNow.current = held;
  // The view closes with the call it showed, so what was done is said at the foot of the left column.
  const [said, setSaid] = useState<string | null>(null);
  const snooze: Later["run"] = async (what, when) => {
    const r = await putOff(api, what, when);
    p.onReloadCalls();
    if (r.ok) setSaid(r.text);
    if (r.ids.some((id) => heldNow.current === callKey(id))) close();
    return r;
  };
  const presets = p.calls?.snoozePresets;

  const snoozeDraft = async (id: string) => {
    const r = await api.snoozeDraft(id, "1d");
    outbox.reload();
    if (heldNow.current === draftKey(id)) close();
    return r;
  };

  // The desks and lanes stand right under the calls, so a call that comes or goes moves them. A click that soon after was
  // aimed at what stood there before: it opens nothing.
  const ids = p.calls?.calls.map((c) => c.id).join(" ");
  const before = useRef(ids);
  const movedAt = useRef(-Infinity);
  useLayoutEffect(() => {
    if (before.current !== undefined && before.current !== ids) movedAt.current = performance.now();
    before.current = ids;
  }, [ids]);
  const onLeftClick = (e: MouseEvent) => {
    if (e.detail === 0 || performance.now() - movedAt.current >= MOVED_MS) return;
    if (!(e.target as Element).closest(".sess-row, .sess-fold")) return;
    e.preventDefault();
    e.stopPropagation();
  };

  const deskLane = p.lanes?.lanes.find((l) => l.name === desk);
  // A desk lane has no tab of its own: it is on CMD.
  const openLane = (name: string) => {
    const desks: (string | null)[] = p.lanes ? Object.values(p.lanes.desks) : [];
    p.onOpenTab(desks.includes(name) ? "cmd" : "lane:" + name);
  };

  return (
    <div className="home" data-layout="home" ref={root} {...peek.handlers}>
      <aside className="home-left" aria-label="Decisions, desks and lanes" onClickCapture={onLeftClick}>
        <header className="home-brand">
          <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true">
            <rect x="1" y="2" width="4" height="14" rx="1.5" fill="currentColor" opacity="0.55" />
            <rect x="7" y="2" width="4" height="14" rx="1.5" fill="currentColor" />
            <rect x="13" y="2" width="4" height="14" rx="1.5" fill="currentColor" opacity="0.55" />
          </svg>
          <h1>Fleet</h1>
          <button type="button" className="home-desks" title="AUTH, ROUTE and DECIDE as chats or terminals (Cmd/Ctrl+2)" onClick={() => p.onOpenTab("cmd")}>
            Desks
          </button>
        </header>
        <Decisions calls={p.calls} answered={panelProps(decisions, now)} post={post} held={held} onOpen={open} onStale={reload} />
        {p.calls && (
          <Snoozed
            tools={p.calls}
            api={api}
            onBack={() => {
              setSaid(null);
              p.onReloadCalls();
            }}
          />
        )}
        <Desks view={panelProps(desks, now)} lanes={p.lanes} onOpenTab={p.onOpenTab} />
        <Lanes lanes={p.lanes} calls={p.calls} onOpenLane={openLane} />
        {p.calls && <Tools calls={p.calls} api={api} />}
        <SnoozeSaid text={said} onClose={() => setSaid(null)} />
      </aside>
      <main className="home-centre">
        <div className="home-stage">
          {/* it stays mounted and keeps its size, so the chat is where the human left it */}
          <Covered.Provider value={shown}>
          <div className="home-chat" data-under={shown} inert={shown}>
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
                onOlder={chat.loadOlder}
                hasOlder={chat.hasOlder}
              />
            )}
          </div>
          </Covered.Provider>
          {key !== null && item !== null && (
            <ItemView
              key={key}
              item={item}
              kept={held !== null}
              desk={desk ?? "DECIDE"}
              text={p.text}
              boxRef={view}
              onClose={close}
              post={post}
              onSnooze={snooze}
              snoozePresets={presets}
              sameTopic={item.kind === "call" ? sameTopic(item.call, p.calls?.calls ?? []) : []}
              onSnoozeDraft={outbox.data?.snoozed === undefined ? undefined : snoozeDraft}
              readDraft={(id) => api.draftText(id)}
              onAddress={(name) => put(addressTo(p.text, name))}
              onFill={(t) => put(fillDraft(p.text, t))}
            />
          )}
        </div>
        <DecideComposer desk={desk} text={p.text} onText={p.onText} onSend={send} disabled={!desk} />
      </main>
      <aside className="home-right" aria-label="Tokens, drafts and the wire">
        <Tokens {...panelProps(burn, now)} />
        <Drafts {...panelProps(outbox, now)} held={held} onOpen={open} />
        <Wire {...panelProps(relay, now)} />
      </aside>
    </div>
  );
}
