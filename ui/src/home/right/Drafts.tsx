// Unsent drafts (`fleet outbox ll`), each in at most two lines: the topic and who it is for, then its words. This
// panel cannot send: it has no client, and a click opens the draft in the middle column. The rec word is text.
import type { JSX } from "react";
import type { DraftRow, OutboxState, PanelProps } from "../../api/types";
import { draftKey, draftLine, draftSummary } from "../item";
import { oneLine, recWord, sendText } from "./format";
import { RightPanel, useShort } from "./RightPanel";

export interface DraftsProps extends PanelProps<OutboxState> {
  /** the item kept open in the middle */
  held?: string | null;
  /** show it in the middle column. `byKey`: opened with the keyboard, so the focus goes along */
  onOpen(key: string, byKey: boolean): void;
}

const FIRST = 6;
const TONE: Record<string, string> = { ready: "right-ok", send: "right-ok", copy: "right-warn", edit: "right-warn" };

/** Drafts about the same thing stay next to each other, in the order the topics first come. */
function byTopic(rows: readonly DraftRow[]): DraftRow[] {
  const by = new Map<string, DraftRow[]>();
  for (const d of rows) by.set(oneLine(d.topic), [...(by.get(oneLine(d.topic)) ?? []), d]);
  return [...by.values()].flat();
}

function Draft(p: { d: DraftRow; held: boolean; onOpen: DraftsProps["onOpen"] }): JSX.Element {
  const { d } = p;
  const [topic, line, chat] = [oneLine(d.topic), draftLine(d), oneLine(d.chat)];
  const rec = oneLine(d.rec);
  const word = recWord(rec);
  const key = draftKey(d.id);
  return (
    <li className="right-draft" data-item={key}>
      <button
        type="button"
        data-open=""
        tabIndex={0}
        aria-label={`Open draft ${d.number ?? d.id}: ${draftSummary(d)}${chat && `, to ${chat}`}`}
        aria-current={p.held ? "true" : undefined}
        onClick={(e) => p.onOpen(key, e.detail === 0)}
      >
        <span className="two-lines">
          <b>{topic || line || d.id}</b>
          {chat && <span className="right-dim"> → {chat}</span>}
          {topic && line && `: ${line}`}
        </span>
      </button>
      {word && (
        <span className={TONE[word] ?? "right-dim"} title={rec}>
          {word}
          {rec !== word && <span className="right-sr">{rec.slice(word.length)}</span>}
        </span>
      )}
    </li>
  );
}

export function Drafts(p: DraftsProps): JSX.Element {
  const drafts = p.data?.drafts ?? null;
  const all = byTopic(drafts ?? []);
  const { rows, more } = useShort(all, FIRST, "drafts");
  return (
    <RightPanel label="Drafts" cmd="fleet outbox ll" state={p} has={drafts !== null} count={all.length} empty={all.length ? null : "No drafts waiting"}>
      <ul className="right-list right-drafts">
        {rows.map((d) => (
          <Draft key={d.id} d={d} held={p.held === draftKey(d.id)} onOpen={p.onOpen} />
        ))}
      </ul>
      {more}
      {all.some((d) => sendText(d.number)) && <span className="right-hint">type send N to send</span>}
    </RightPanel>
  );
}
