// The last thing done, at the foot of the page (#1078), with Undo while there is something to take back. What the hub says
// about an answer decides the words: an answer that has gone is never offered an undo that would not hold.
import type { JSX } from "react";
import type { AnswerEntry } from "../api/types";
import { Countdown } from "./Countdown";
import { entryLine } from "./entryWords";
import { needsEye } from "./ledger";

export const NO_WAIT = "This hub sends an answer at once: it has no wait and no Undo. Update the fleet kit and restart fleet ui.";

/** `entry`: true only until that answer has ended */
export type Hint = { text: string; good?: boolean; entry?: string };

export function BottomBar(p: {
  entry: AnswerEntry | null;
  leavesAt: number | null;
  /** answers on their way out besides that one */
  more: number;
  /** a snooze or a call brought back, when that came last */
  local: { text: string; error?: boolean; undo?: () => void } | null;
  noWait: boolean;
  /** beside the line, for a moment: a click that was not taken, or words that went while an Undo stands here */
  hint?: Hint | null;
  /** the hub could not be asked about the answers */
  trouble: string | null;
  onUndo(id: string): void;
  onChange(e: AnswerEntry): void;
}): JSX.Element {
  const { entry: e, local } = p;
  const waits = e?.state === "waiting";
  const empty = !p.hint && !e && !local && !p.noWait && !p.trouble;
  return (
    <footer className="bottombar" data-empty={empty || undefined} aria-label="The last thing you did">
      {/* the words only, not the seconds: a reader hears each change once */}
      <span className={local?.error || (e && !local && needsEye(e)) ? "bottom-text item-warn" : "bottom-text"} role="status">
        {local ? local.text : e ? entryLine(e) : ""}
      </span>
      {!local && waits && (
        <>
          <Countdown at={p.leavesAt} />
          <button type="button" className="btn" onClick={() => p.onUndo(e.id)}>
            Undo <kbd>u</kbd>
          </button>
        </>
      )}
      {!local && e && (e.state === "typed" || e.state === "recorded") && e.items.length === 1 && (
        <button type="button" className="btn-link" onClick={() => p.onChange(e)}>
          Change it
        </button>
      )}
      {local?.undo && (
        <button type="button" className="btn" onClick={local.undo}>
          Undo <kbd>u</kbd>
        </button>
      )}
      {/* after both Undo buttons, so neither moves when it comes or goes */}
      {p.hint && <span className={p.hint.good ? "muted" : "item-warn"} role="status">{p.hint.text}</span>}
      {p.more > 0 && <span className="muted">{p.more === 1 ? "1 more answer waits" : `${p.more} more answers wait`}, see Answered.</span>}
      {empty && <span className="muted">The last thing you did shows here, with Undo.</span>}
      {p.trouble && <span className="item-warn">Can't read what happened to the answers: {p.trouble}</span>}
      {p.noWait && <span className="muted">{NO_WAIT}</span>}
    </footer>
  );
}
