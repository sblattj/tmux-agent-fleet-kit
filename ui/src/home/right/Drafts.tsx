// Unsent drafts (`fleet outbox ll`), each in at most two lines: the number `send N` uses, the topic and who it is for,
// then its words. When that is too long the words go first, then the end of the topic, and who it is for last. This
// panel cannot send: it has no client, and a click opens the draft in the middle column. The rec word is text.
import { useLayoutEffect, useRef, useState, type JSX } from "react";
import type { DraftRow, OutboxState, PanelProps } from "../../api/types";
import { byHand, copyWords, draftKey, draftLine, draftSummary } from "../item";
import { oneLine, recWord, sendText } from "./format";
import { RightPanel, useShort } from "./RightPanel";

export interface DraftsProps extends PanelProps<OutboxState> {
  /** the item kept open in the middle */
  held?: string | null;
  /** show it in the middle column. `byKey`: opened with the keyboard, so the focus goes along */
  onOpen(key: string, byKey: boolean): void;
}

const FIRST = 6;
/** So much of the words has to show with the name, or the "…" of the second line would sit in the name. */
const AHEAD = 4;
const TONE: Record<string, string> = { ready: "right-ok", send: "right-ok", copy: "right-warn", edit: "right-warn" };

/** Drafts about the same thing stay next to each other, in the order the topics first come. */
function byTopic(rows: readonly DraftRow[]): DraftRow[] {
  const by = new Map<string, DraftRow[]>();
  for (const d of rows) by.set(oneLine(d.topic), [...(by.get(oneLine(d.topic)) ?? []), d]);
  return [...by.values()].flat();
}

/** What a row gives up, step by step, until the name of the person is whole: its words, then more and more of the topic. */
const STEPS = [{ words: true, topic: Infinity }, { words: false, topic: Infinity }, { words: false, topic: 24 }, { words: false, topic: 14 }, { words: false, topic: 8 },
  { words: false, topic: Infinity }] as const; // a name too long for two lines: cutting the topic does not save it

const cut = (text: string, max: number): string => (text.length > max ? `${text.slice(0, max - 1).trimEnd()}…` : text);

/** Changes when the rows have to be measured again: another width, or the app's own font is there. */
function useMeasure() {
  const [el, list] = useState<HTMLUListElement | null>(null); // not there until the first drafts are
  const [width, setWidth] = useState(0);
  const [fonts, setFonts] = useState(0);
  useLayoutEffect(() => {
    if (!el || typeof ResizeObserver === "undefined") return;
    const seen = new ResizeObserver(() => setWidth(el.clientWidth));
    seen.observe(el);
    let on = true;
    void document.fonts?.ready.then(() => on && setFonts(1));
    return () => {
      on = false;
      seen.disconnect();
    };
  }, [el]);
  return { list, at: `${width} ${fonts}` };
}

/** Why a row has no number: the list's own reason, or that its card is not there. Without a number nothing sends it. */
function noNumber(rec: string): string {
  const why = /^(?:hold|wait): *(.+)$/.exec(rec)?.[1];
  return `No number to type after "send" yet: ${why ?? "DECIDE has not shown a card for this text"}`;
}

function Draft(p: { d: DraftRow; at: string; held: boolean; onOpen: DraftsProps["onOpen"] }): JSX.Element {
  const { d } = p;
  const [topic, line, chat] = [oneLine(d.topic), draftLine(d), oneLine(d.chat)];
  const rec = oneLine(d.rec);
  const word = recWord(rec);
  const key = draftKey(d.id);
  const n = sendText(d.number) ? d.number : null;
  const box = useRef<HTMLSpanElement>(null);
  const must = useRef<HTMLSpanElement>(null);
  const measured = [p.at, n, topic, chat, line, word].join("\n");
  const [step, setStep] = useState({ measured, i: 0 });
  const i = step.measured === measured ? step.i : 0;
  const { words, topic: max } = STEPS[i]!;
  useLayoutEffect(() => {
    const [b, m] = [box.current, must.current];
    if (!b || !m || !chat || i === STEPS.length - 1) return;
    const bottom = Math.max(...[...m.getClientRects()].map((r) => r.bottom));
    if (bottom > b.getBoundingClientRect().bottom + 1) setStep({ measured, i: i + 1 });
  }, [measured, i]);
  return (
    <li className="right-draft" data-item={key}>
      <button
        type="button"
        data-open=""
        tabIndex={0}
        title={byHand(d) ? copyWords(d, n) : n ? undefined : noNumber(rec)}
        aria-label={`Open draft ${d.number ?? d.id}: ${draftSummary(d)}${chat && `, to ${chat}`}`}
        aria-current={p.held ? "true" : undefined}
        onClick={(e) => p.onOpen(key, e.detail === 0)}
      >
        <span className="two-lines" ref={box}>
          {n && <span className="right-num">{n}</span>}
          <b>{cut(topic || line || d.id, max)}</b>
          <span ref={must}>
            {chat && <span className="right-dim"> → {chat}</span>}
            {words && topic && line && `: ${line.slice(0, AHEAD)}`}
          </span>
          {words && topic && line.slice(AHEAD)}
        </span>
      </button>
      {word && (
        <span className={TONE[word] ?? "right-dim"} title={byHand(d) ? copyWords(d, n) : rec}>
          {word}
          {rec !== word && !byHand(d) && <span className="right-sr">{rec.slice(word.length)}</span>}
        </span>
      )}
    </li>
  );
}

export function Drafts(p: DraftsProps): JSX.Element {
  const drafts = p.data?.drafts ?? null;
  const all = byTopic(drafts ?? []);
  const away = p.data?.snoozed ? `${p.data.snoozed} snoozed` : "";
  const { list, at } = useMeasure();
  const { rows, more } = useShort(all, FIRST, "drafts");
  return (
    <RightPanel label="Drafts" cmd="fleet outbox ll" state={p} has={drafts !== null} count={all.length} empty={all.length ? null : ["No drafts waiting", away].filter(Boolean).join(", ")}>
      <ul className="right-list right-drafts" ref={list}>
        {rows.map((d) => (
          <Draft key={d.id} d={d} at={at} held={p.held === draftKey(d.id)} onOpen={p.onOpen} />
        ))}
      </ul>
      {more}
      {away && <span className="right-hint">{away}</span>}
      {all.some((d) => sendText(d.number) && !byHand(d)) && <span className="right-hint">type send N in DECIDE's own terminal to send</span>}
    </RightPanel>
  );
}
