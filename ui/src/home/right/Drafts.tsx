// Unsent drafts by topic (`fleet outbox ll`). This panel cannot send: it has no client, and a click only hands
// "send N" to onFill, which puts it in the composer for the human to read and press Enter on. The rec word is text.
import type { JSX } from "react";
import type { DraftRow, OutboxState, PanelProps } from "../../api/types";
import { oneLine, recWord, sendText } from "./format";
import { RightPanel, useShort } from "./RightPanel";

export interface DraftsProps extends PanelProps<OutboxState> {
  /** put "send N" in the text box. It sends nothing: the human presses Enter there. */
  onFill(text: string): void;
}

const FIRST = 6;
const TONE: Record<string, string> = { ready: "right-ok", send: "right-ok", copy: "right-warn", edit: "right-warn" };

function groups(rows: readonly DraftRow[]): [string, DraftRow[]][] {
  const by = new Map<string, DraftRow[]>();
  for (const d of rows) {
    const topic = oneLine(d.topic) || "No topic";
    const g = by.get(topic);
    if (g) g.push(d);
    else by.set(topic, [d]);
  }
  return [...by];
}

function Draft(p: { d: DraftRow; onFill: (text: string) => void }): JSX.Element {
  const chat = oneLine(p.d.chat);
  const body = oneLine(p.d.line);
  const text = [chat && `→ ${chat}`, body].filter(Boolean).join(": ") || p.d.id;
  const rec = oneLine(p.d.rec);
  const word = recWord(rec);
  const fill = sendText(p.d.number);
  return (
    <li className="one">
      {fill ? (
        <button type="button" className="right-fill grow" title={text} aria-label={`${text}. Put "${fill}" in the message box`} onClick={() => p.onFill(fill)}>
          {text}
        </button>
      ) : (
        <span className="grow" title={text}>
          {text}
        </span>
      )}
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
  const all = groups(drafts ?? []).flatMap(([, g]) => g); // topic order first, so a cut list keeps topics whole
  const { rows, more } = useShort(all, FIRST, "drafts");
  return (
    <RightPanel label="Drafts" cmd="fleet outbox ll" state={p} has={drafts !== null} count={all.length} empty={all.length ? null : "No drafts waiting"}>
      {groups(rows).map(([topic, g]) => (
        <div key={topic} role="group" aria-label={topic}>
          <h3 className="right-topic" title={topic}>
            {topic}
          </h3>
          <ul className="right-list">
            {g.map((d) => (
              <Draft key={d.id} d={d} onFill={p.onFill} />
            ))}
          </ul>
        </div>
      ))}
      {more}
      {all.some((d) => sendText(d.number)) && <span className="right-hint">type send N to send</span>}
    </RightPanel>
  );
}
