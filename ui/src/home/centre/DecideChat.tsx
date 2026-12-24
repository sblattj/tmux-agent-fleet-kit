// The DECIDE chat, the app's main surface: the human's bubbles, desk text, tables, bar charts, live answer cards and
// the working line. It follows new text only while the reader is at the bottom; otherwise the card they are on stays
// where it is, whatever is added or changes height above it. Home polls and merges; this file only draws.
import { memo, useCallback, useLayoutEffect, useRef, useState, type JSX } from "react";
import { Markdown } from "../../chat/Markdown";
import "../../chat/chat.css";
import { CallAnswer, type OnAnswer } from "./CallAnswer";
import type { ChartCard, DecideCard, TableCard } from "../../api/types";
import "./centre.css";

/** Cards drawn at first, and added by each "Show older". A chat that is followed never draws more than twice this. */
export const PAGE = 80;
/** Within this many pixels of the bottom counts as "at the bottom". */
const STICK_PX = 24;

/** Text above the top edge makes the top line fade (centre.css); at the very start nothing is cut, so nothing fades. */
const markCut = (el: HTMLElement) => el.toggleAttribute("data-cut", el.scrollTop > 2);

export interface DecideChatProps {
  cards: DecideCard[];
  working: boolean | null;
  desk: string | null;
  error?: string | null;
  onAnswer: OnAnswer;
  /** opens a call in full; without it a card answers whatever it holds */
  onOpenCall?: (id: string) => void;
  onOlder?: () => void | Promise<void>;
  hasOlder?: boolean;
}

function Table(p: { card: TableCard }): JSX.Element {
  const align = (i: number) => ({ textAlign: p.card.align[i] ?? "left" }) as const;
  return (
    <div className="dc-table-wrap">
      <table className="dc-table">
        <thead>
          <tr>
            {p.card.columns.map((c, i) => (
              <th key={i} scope="col" style={align(i)}>
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {p.card.rows.map((r, i) => (
            <tr key={i}>
              {r.map((cell, j) =>
                j === 0 ? (
                  <th key={j} scope="row" style={align(j)}>
                    {cell}
                  </th>
                ) : (
                  <td key={j} style={align(j)}>
                    {cell}
                  </td>
                ),
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const num = (v: number) => v.toLocaleString("en-US");

function Chart(p: { card: ChartCard }): JSX.Element {
  const { bars, title, unit } = p.card;
  const max = Math.max(0, ...bars.map((b) => b.value));
  const name = [title ?? "Bar chart", unit].filter(Boolean).join(", ");
  return (
    <figure className="dc-chart">
      <div className="dc-head" aria-hidden="true">
        <span>{title ?? "Bar chart"}</span>
        {unit && <span className="dc-cmd">{unit}</span>}
      </div>
      <div className="dc-bars" aria-hidden="true">
        {bars.map((b, i) => (
          <div key={i} className="dc-slot" title={`${b.label}: ${num(b.value)}`}>
            <span className="dc-value">{num(b.value)}</span>
            <div className="dc-track">
              <div className="dc-bar" style={{ height: `${max > 0 ? Math.max(0, (b.value / max) * 100) : 0}%` }} />
            </div>
            <span className="dc-tick">{b.label}</span>
          </div>
        ))}
      </div>
      <table className="dc-sr" aria-label={name}>
        <tbody>
          {bars.map((b, i) => (
            <tr key={i}>
              <th scope="row">{b.label}</th>
              <td>{num(b.value)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </figure>
  );
}

const Row = memo(function Row(p: { card: DecideCard; onAnswer: OnAnswer; onOpenCall?: (id: string) => void }): JSX.Element {
  const c = p.card;
  const mine = c.type === "text" && c.role === "user";
  return (
    <li className={mine ? "dc-row dc-user" : "dc-row"} data-id={c.id}>
      {c.type === "text" && (mine ? <div className="dc-words">{c.text}</div> : <Markdown text={c.text} />)}
      {c.type === "table" && <Table card={c} />}
      {c.type === "chart" && <Chart card={c} />}
      {c.type === "call" && <CallAnswer card={c} onAnswer={p.onAnswer} onOpen={p.onOpenCall} />}
      {c.type !== "call" && c.truncated && <div className="dc-meta">Cut short here. The full text is in the pane.</div>}
    </li>
  );
});

export function DecideChat(p: DecideChatProps): JSX.Element {
  const { cards } = p;
  const desk = p.desk ?? "DECIDE";
  const [following, setFollowing] = useState(true);
  /** The first card drawn. null: the last PAGE cards. */
  const [firstId, setFirstId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const loadingRef = useRef(false);
  const scroll = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLOListElement>(null);
  const follow = useRef(true);
  const lastTop = useRef(0);
  /** The card at the top edge and where it sat, while the reader is not at the bottom. */
  const anchor = useRef<{ id: string; y: number } | null>(null);
  /** The first card of the list when older ones were asked for from the parent. */
  const askedAt = useRef<string | null>(null);

  let start = firstId === null ? -1 : cards.findIndex((c) => c.id === firstId);
  if (start < 0 || (following && cards.length - start > PAGE * 2)) start = Math.max(0, cards.length - PAGE);
  if (askedAt.current !== null && cards[0]?.id !== askedAt.current) {
    const was = cards.findIndex((c) => c.id === askedAt.current);
    if (was > 0) start = Math.max(0, was - PAGE);
  }
  const first = cards[start]?.id ?? null;

  const onAnswerRef = useRef(p.onAnswer);
  onAnswerRef.current = p.onAnswer;
  const onAnswer = useCallback<OnAnswer>((card, body) => onAnswerRef.current(card, body), []);
  const onOpenRef = useRef(p.onOpenCall);
  onOpenRef.current = p.onOpenCall;
  const openCall = useCallback((id: string) => onOpenRef.current?.(id), []);

  const mark = () => {
    const el = scroll.current;
    const rows = list.current?.children;
    if (!el || !rows?.length) return;
    let lo = 0;
    let hi = rows.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if ((rows[mid] as HTMLElement).offsetTop <= el.scrollTop) lo = mid;
      else hi = mid - 1;
    }
    // The first card that starts inside the box holds still, even when the one cut by the top edge changes height.
    const r = rows[Math.min(lo + ((rows[lo] as HTMLElement).offsetTop < el.scrollTop ? 1 : 0), rows.length - 1)] as HTMLElement;
    anchor.current = { id: r.dataset.id ?? "", y: r.offsetTop - el.scrollTop };
  };

  const settle = useCallback(() => {
    const el = scroll.current;
    if (!el) return;
    if (follow.current) el.scrollTop = el.scrollHeight;
    else if (anchor.current) {
      const { id, y } = anchor.current;
      const r = Array.from(list.current?.children ?? []).find((x) => (x as HTMLElement).dataset.id === id) as HTMLElement | undefined;
      if (r && r.offsetTop - el.scrollTop !== y) el.scrollTop = r.offsetTop - y;
    }
    lastTop.current = el.scrollTop;
    markCut(el);
  }, []);

  useLayoutEffect(() => {
    if (askedAt.current !== null && cards[0]?.id !== askedAt.current) askedAt.current = null;
    if (first !== firstId) setFirstId(first);
    settle();
  }, [cards, first, firstId, p.working, settle]);

  // A wider window, a bigger font or a taller composer moves things too.
  useLayoutEffect(() => {
    if (typeof ResizeObserver === "undefined" || !scroll.current || !list.current) return;
    const ro = new ResizeObserver(settle);
    ro.observe(scroll.current);
    ro.observe(list.current);
    return () => ro.disconnect();
  }, [settle]);

  const onScroll = () => {
    const el = scroll.current;
    if (!el) return;
    const bottom = el.scrollHeight - el.scrollTop - el.clientHeight <= STICK_PX;
    // Only a move up lets go: text that grew below since the last settle is not the reader leaving.
    if (bottom) follow.current = true;
    else if (el.scrollTop < lastTop.current) follow.current = false;
    lastTop.current = el.scrollTop;
    mark();
    markCut(el);
    setFollowing(follow.current);
  };

  const jump = () => {
    follow.current = true;
    setFollowing(true);
    settle();
  };

  const older = async () => {
    follow.current = false;
    setFollowing(false);
    mark();
    if (start > 0) {
      setFirstId(cards[Math.max(0, start - PAGE)].id);
      return;
    }
    if (!p.onOlder || loadingRef.current) return;
    loadingRef.current = true;
    setLoading(true);
    askedAt.current = cards[0]?.id ?? null;
    try {
      await p.onOlder();
    } finally {
      loadingRef.current = false;
      setLoading(false);
    }
  };

  return (
    <div className="dc">
      <header className="dc-top">
        <div>
          <h2>{desk}</h2>
          <span className="dc-sub">main agent</span>
        </div>
        <span className="dc-cmd">fleet decisions queue input</span>
      </header>
      <div className="dc-body">
        <div className="dc-scroll" ref={scroll} onScroll={onScroll} tabIndex={0} role="region" aria-label={`${desk} chat`} data-testid="decide-scroll">
          {(start > 0 || (p.hasOlder && p.onOlder)) && (
            <button type="button" className="dc-quiet dc-older" disabled={loading} onClick={() => void older()}>
              Show older
            </button>
          )}
          {cards.length === 0 && <div className="dc-meta">No messages yet.</div>}
          <ol className="dc-list" ref={list}>
            {cards.slice(start).map((c) => (
              <Row key={c.id} card={c} onAnswer={onAnswer} onOpenCall={p.onOpenCall && openCall} />
            ))}
          </ol>
          <div className="dc-working" role="status">
            {p.working === true && (
              <>
                <span className="dc-dot" aria-hidden="true" />
                <span>{desk} is working</span>
              </>
            )}
          </div>
        </div>
        {!following && (
          <button type="button" className="dc-jump" onClick={jump}>
            Jump to latest
          </button>
        )}
      </div>
      {p.error && (
        <div className="dc-note dc-error" role="status">
          {p.error}
        </div>
      )}
    </div>
  );
}
