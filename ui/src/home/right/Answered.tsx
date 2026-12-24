// What was answered (#1078): first the answers that wait in the hub, are on their way or went wrong, then DECIDE's own
// record of the last ones. An answer can be taken back while it waits; after that Change only writes the words for DECIDE.
import { useState, type JSX } from "react";
import type { AnswerEntry, DecisionRow, DecisionsState, PanelProps } from "../../api/types";
import { errorNote } from "../../compose/errorNote";
import { Countdown } from "../Countdown";
import { changeWords, entryLine, idsOf, saidOf } from "../entryWords";
import { callKey, callSummary, optionText, pickedLetter } from "../item";
import { needsEye } from "../ledger";
import { Panel } from "../Panel";
import { oneLine } from "./format";
import { stateLine, useShort } from "./RightPanel";

/** "a) name of the pick", or the human's own words. */
export function answerWords(d: DecisionRow): string {
  const letter = pickedLetter(d);
  if (!letter) return oneLine(d.answer || d.kind);
  const option = d.options?.find((o) => o.letter === letter);
  return option ? `${letter}) ${optionText(option)}` : `picked ${letter}`;
}

export interface AnsweredProps {
  entries: AnswerEntry[];
  recorded: PanelProps<DecisionsState>;
  /** open calls: one of these is not answered, whatever an old row says */
  open: ReadonlySet<string>;
  held?: string | null;
  onOpen(key: string, byKey: boolean): void;
  onUndo(entryId: string): void;
  onSettle(entryId: string): Promise<void>;
  onChange(words: string): void;
  leavesAt(e: AnswerEntry): number | null;
}

/** seconds a recorded answer may still be missing from DECIDE's list, which is read less often */
const CATCH_UP_S = 60;
const SHOW = new Set(["waiting", "sending", "typed", "unsure", "not-sent"]);

function EntryRow(p: AnsweredProps & { e: AnswerEntry }): JSX.Element {
  const { e } = p;
  const [open, setOpen] = useState(false);
  const [failed, setFailed] = useState<string | null>(null);
  const one = e.items.length === 1 ? e.items[0]! : null;
  const bad = needsEye(e);
  return (
    <li className={bad ? "ans-row ans-bad" : "ans-row"} data-answer={e.id} data-state={e.state}>
      <div className="two-lines">{one ? one.summary || one.id : `${e.items.length} answers together`}</div>
      {one ? (
        <div className="done-pick">
          {one.id}, {saidOf(one)}
        </div>
      ) : (
        <button type="button" className="btn-link" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? "Hide them" : `Show ${idsOf(e)}`}
        </button>
      )}
      {open && (
        <ul className="ans-items">
          {e.items.map((i) => (
            <li key={i.id}>
              {i.id}, {saidOf(i)}
            </li>
          ))}
        </ul>
      )}
      <div className="ans-foot">
        {e.state === "waiting" ? (
          <>
            <span className="muted">
              goes out <Countdown at={p.leavesAt(e)} />
            </span>
            <button type="button" className="btn-link" aria-label={`Undo the answer to ${idsOf(e)}`} onClick={() => p.onUndo(e.id)}>
              Undo
            </button>
          </>
        ) : bad ? (
          <>
            <p>{entryLine(e)}</p>
            <button
              type="button"
              className="btn"
              onClick={() => {
                setFailed(null);
                p.onSettle(e.id).catch((x: unknown) => setFailed(errorNote(x)));
              }}
            >
              {e.state === "not-sent" ? "OK, I read it" : "It did not arrive, let me answer again"}
            </button>
            {failed && <p className="item-warn">{failed}</p>}
          </>
        ) : (
          <>
            <span className="muted">{e.state === "sending" ? "going out now" : e.state === "recorded" ? "DECIDE recorded it" : "DECIDE has it"}</span>
            {one && (
              <button type="button" className="btn-link" aria-label={`Change the answer to ${one.id}`} onClick={() => p.onChange(changeWords(one))}>
                Change
              </button>
            )}
          </>
        )}
      </div>
    </li>
  );
}

export function Answered(p: AnsweredProps): JSX.Element {
  const listed = new Set((p.recorded.data?.decisions ?? []).map((d) => d.id));
  const late = (e: AnswerEntry) => e.state === "recorded" && e.ago < CATCH_UP_S && e.items.some((i) => !listed.has(i.id) && !p.open.has(i.id));
  const live = p.entries.filter((e) => SHOW.has(e.state) || late(e));
  const ids = new Set(live.flatMap((e) => (e.state === "not-sent" ? [] : e.items.map((i) => i.id))));
  const rows = (p.recorded.data?.decisions ?? []).filter((d) => !ids.has(d.id) && !p.open.has(d.id));
  const { rows: shown, more } = useShort(rows, 3, "answered calls");
  const has = !!p.recorded.data?.decisions;
  const line = stateLine(p.recorded, has || (p.recorded.data !== null && !p.recorded.data.loading && p.recorded.error === null), rows.length || live.length ? null : "Nothing answered yet.");
  return (
    <Panel label="Answered" count={rows.length + live.length || null} cmd="fleet decisions recent" className="right-answered" note={line}>
      <ul className="left-list">
        {live.map((e) => (
          <EntryRow key={e.id} {...p} e={e} />
        ))}
        {shown.map((d) => (
          <li key={d.id} className="done-row" data-item={callKey(d.id)}>
            <button
              type="button"
              data-open=""
              tabIndex={0}
              aria-label={`Open ${d.id}, answered: ${oneLine(d.question)}`}
              aria-current={p.held === callKey(d.id) ? "true" : undefined}
              onClick={(e) => p.onOpen(callKey(d.id), e.detail === 0)}
            >
              <span className="two-lines">{callSummary(d)}</span>
              <span className="done-pick">
                {d.id}, {answerWords(d)}
              </span>
            </button>
            <button type="button" className="btn-link" aria-label={`Change the answer to ${d.id}`} onClick={() => p.onChange(changeWords({ id: d.id, letter: pickedLetter(d) }))}>
              Change
            </button>
          </li>
        ))}
      </ul>
      {more}
    </Panel>
  );
}
