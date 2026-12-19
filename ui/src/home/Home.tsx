// The main screen (#989): what waits on the human and the sessions on the left, the chat with DECIDE in the centre,
// tokens, drafts, decisions and the wire on the right. Only this file polls the new routes; the panels get props.
import { useCallback, useEffect, useMemo, useRef, useState, type JSX } from "react";
import type { Api } from "../api/client";
import {
  ApiError,
  STALE_VERSION,
  type AnswerBody,
  type CallCard,
  type CallsState,
  type DecideCard,
  type InputResult,
  type LanesState,
  withVersion,
} from "../api/types";
import { DecideChat } from "./centre/DecideChat";
import { DecideComposer } from "./centre/DecideComposer";
import { fillDraft } from "./centre/fill";
import { Sessions } from "./left/Sessions";
import { Waiting } from "./left/Waiting";
import { mergePage } from "./mergePage";
import { Decisions } from "./right/Decisions";
import { Drafts } from "./right/Drafts";
import { Tokens } from "./right/Tokens";
import { Wire } from "./right/Wire";
import { panelProps, useRoute } from "./useRoute";
import { OpenCall } from "./OpenCall";
import { Pane } from "../shell/Pane";
import { Tools } from "./Tools";
import "./home.css";

export const CHAT_MS = 1000;
export const OUTBOX_MS = 5000;
export const DECISIONS_MS = 5000;
export const RELAY_MS = 5000;
export const BURN_MS = 15_000;

export interface HomeProps {
  api: Api;
  lanes: LanesState | null;
  calls: CallsState | null;
  /** the text box's content, held above the tabs so it outlives a tab change */
  text: string;
  onText(text: string): void;
  selectedCall?: string | null;
  /** null closes it */
  onOpenCall(id: string | null): void;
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

/** The chat's live call cards with `allow` from the calls list. */
export function withAllow(cards: DecideCard[], calls: CallsState | null): DecideCard[] {
  const by = new Map(calls?.calls.map((c) => [c.id, c.allow]));
  return cards.map((c) => {
    const allow = c.type === "call" && c.live ? by.get(c.call) : undefined;
    return c.type === "call" && allow ? { ...c, allow } : c;
  });
}

export function Home(p: HomeProps): JSX.Element {
  const { api } = p;
  const burn = useRoute(() => api.burn(), BURN_MS);
  const outbox = useRoute(() => api.outbox(), OUTBOX_MS);
  const decisions = useRoute(() => api.decisionsRecent(20), DECISIONS_MS);
  const relay = useRoute(() => api.relayMessages(20), RELAY_MS);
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

  const answer = async (card: CallCard, body: AnswerBody): Promise<InputResult> => {
    try {
      const r = await api.answer(card.call, withVersion(body, card.version));
      reload();
      return r;
    } catch (e) {
      if (e instanceof ApiError && e.error === STALE_VERSION) reload();
      throw e;
    }
  };

  const send = async (text: string): Promise<InputResult> => {
    if (!desk) throw new ApiError(409, "no_desk", "No DECIDE desk is running.");
    const r = await api.input(desk, text, true);
    chat.reload();
    return r;
  };

  // A click on a draft never wipes the human's own words (null then).
  const fill = (draft: string) => {
    const next = fillDraft(p.text, draft);
    if (next !== null) p.onText(next);
  };

  const deskLane = p.lanes?.lanes.find((l) => l.name === desk);
  const open = p.selectedCall ? p.calls?.calls.find((c) => c.id === p.selectedCall) : undefined;
  // A desk lane has no tab of its own: it is on CMD.
  const openLane = (name: string) => {
    const desks: (string | null)[] = p.lanes ? Object.values(p.lanes.desks) : [];
    p.onOpenTab(desks.includes(name) ? "cmd" : "lane:" + name);
  };

  return (
    <div className="home" data-layout="home">
      <aside className="home-left" aria-label="Calls and sessions">
        <header className="home-brand">
          <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true">
            <rect x="1" y="2" width="4" height="14" rx="1.5" fill="currentColor" opacity="0.55" />
            <rect x="7" y="2" width="4" height="14" rx="1.5" fill="currentColor" />
            <rect x="13" y="2" width="4" height="14" rx="1.5" fill="currentColor" opacity="0.55" />
          </svg>
          <h1>Fleet</h1>
          <button type="button" className="home-quiet" title="AUTH, ROUTE and DECIDE as chats or terminals (Cmd/Ctrl+2)" onClick={() => p.onOpenTab("cmd")}>
            Desks
          </button>
        </header>
        <Waiting calls={p.calls} api={api} selected={p.selectedCall} onOpenCall={p.onOpenCall} onStale={reload} />
        <Sessions lanes={p.lanes} calls={p.calls} onOpenLane={openLane} />
        {p.calls && <Tools calls={p.calls} api={api} />}
      </aside>
      <main className="home-centre">
        {open && <OpenCall key={open.id} call={open} api={api} onClose={() => p.onOpenCall(null)} />}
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
        <DecideComposer desk={desk} text={p.text} onText={p.onText} onSend={send} disabled={!desk} />
      </main>
      <aside className="home-right" aria-label="Tokens, drafts, decisions and the wire">
        <Tokens {...panelProps(burn, now)} />
        <Drafts {...panelProps(outbox, now)} onFill={fill} />
        <Decisions {...panelProps(decisions, now)} />
        <Wire {...panelProps(relay, now)} />
      </aside>
    </div>
  );
}
