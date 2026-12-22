// Left column, top: the open calls, each as a summary of at most two lines with the asker's rec (letter and words) as a
// button, and the answered ones folded to one line below (#989). The whole call opens in the middle column. A rec click answers with the version on
// screen; the hub refuses a stale one. It types into DECIDE's pane, so this panel says "sent", never "answered".
// Anything that makes a one-click answer unsafe (no rec, no version, past its TTL, not open to a pick) turns the rec
// into a way to open the call. Every open call is always listed: only answered ones fold.
import { useId, useLayoutEffect, useRef, useState, type ComponentProps, type JSX } from "react";
import { ApiError, STALE_VERSION, type Call, type CallOption, type CallsState, type DecisionRow, type DecisionsState, type PanelProps } from "../../api/types";
import { LabelTag } from "../../calls/CallLabel";
import { useOnScreen } from "../../calls/onScreen";
import { errorNote } from "../../compose/errorNote";
import { answerOnce, answerState, useAnswers, type Post } from "../answers";
import { isUnsure } from "../centre/sends";
import { callKey, callSummary, optionText } from "../item";
import { Panel } from "../Panel";
import { oneLine } from "../right/format";
import { stateLine } from "../right/RightPanel";
import "./left.css";

/** A mouse click this soon after the rows moved was aimed at what stood there before, so it sends nothing. */
export const MOVED_MS = 600;

export interface DecisionsProps {
  calls: CallsState | null;
  answered: PanelProps<DecisionsState>;
  post: Post;
  /** the item kept open in the middle */
  held?: string | null;
  /** `byKey`: opened with the keyboard, so the focus goes along */
  onOpen(key: string, byKey: boolean): void;
  /** the list on screen is out of date: read the calls again now */
  onStale(): void;
}

/** Why the rec can't be sent in one click; null when it can. */
function holdReason(call: Call): string | null {
  if (call.stale) return "out of date";
  if (!call.version || (call.allow && !call.allow.includes("pick"))) return "needs a look";
  return null;
}

/** What was answered, in words: the picked option's own text when the log has it, else its letter, else what was typed. */
function answerWords(d: DecisionRow): string {
  if (!d.pick) return oneLine(d.answer || d.kind);
  const option = d.options?.find((o) => o.letter === d.pick);
  return option ? `${d.pick}) ${optionText(option)}` : `picked ${d.pick}`;
}

/** The list item of one open call. */
function WaitRow({ call, ...rest }: { call: Call } & ComponentProps<"li">): JSX.Element {
  return <li ref={useOnScreen<HTMLLIElement>(call.id, call.version)} className="wait-row" {...rest} />;
}

export function Decisions(p: DecisionsProps): JSX.Element {
  const calls = p.calls?.calls ?? [];
  useAnswers();
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const list = useRef<HTMLUListElement>(null);
  const focused = useRef<{ id: string; index: number } | null>(null);

  // When a row already on screen moves or changes, remember when: see MOVED_MS. Rows added at the end move nothing.
  const rows = calls.map((c) => `${c.id} ${c.version ?? ""}`);
  const before = useRef(rows);
  const movedAt = useRef(-Infinity);
  useLayoutEffect(() => {
    const old = before.current;
    before.current = rows;
    if (old.some((r, i) => rows[i] !== r)) movedAt.current = performance.now();
    // The focused row is gone: go on from the question in its place. Never a rec, where a second Enter would answer.
    const f = focused.current;
    if (f && document.activeElement === document.body && !calls.some((c) => c.id === f.id)) {
      focused.current = null;
      list.current?.querySelectorAll<HTMLElement>(".wait-q")[Math.min(f.index, calls.length - 1)]?.focus();
    }
  }, [rows.join("\n")]);

  const send = async (call: Call, rec: CallOption) => {
    const typed = call.num + rec.letter;
    setNote({ text: `${call.id}: sending ${typed}...`, error: false });
    const r = await answerOnce(call, rec.letter, p.post);
    if (!r) return;
    if (r.kind === "sent") {
      setNote({ text: `${call.id}: sent ${r.typed} (${rec.text}) to DECIDE.`, error: false });
    } else if (r.kind === "unsure") {
      setNote({
        text: isUnsure(r.error)
          ? `${call.id}: ${errorNote(r.error)}`
          : `${call.id}: the hub did not reply, so ${typed} may or may not have been sent. Check DECIDE.`,
        error: true,
      });
    } else {
      const code = r.error instanceof ApiError ? r.error.error : "";
      const why = typeof r.error === "string" ? r.error : errorNote(r.error);
      const text =
        code === STALE_VERSION
          ? `${call.id} changed or was answered since you saw it. Nothing was sent; read it again.`
          : code === "no_call"
            ? `${call.id} is no longer open. Nothing was sent.`
            : `${call.id} was not sent. ${why}`.trim();
      setNote({ text, error: true });
      if (code === STALE_VERSION || code === "no_call") p.onStale();
    }
  };

  const done = p.answered.data?.decisions ?? null;
  // Just answered and still listed as open: one row is enough, and the open one is the one that matters.
  const closed = (done ?? []).filter((d) => !calls.some((c) => c.id === d.id));
  const [openDone, setOpenDone] = useState(false);
  const doneList = useId();
  const answeredNote = stateLine(p.answered, done !== null, closed.length ? null : "No answered calls yet");

  return (
    <Panel
      label="Decisions"
      count={p.calls ? `${calls.length} open` : null}
      cmd="fleet decisions lr"
      className={calls.length ? "left-decisions" : "left-decisions left-no-calls"}
    >
      {!p.calls && <p className="panel-note">Loading calls...</p>}
      {p.calls && calls.length === 0 && <p className="panel-note">Nothing is waiting on you.</p>}
      <div className="left-scroll">
      <ul className="left-list" ref={list}>
        {calls.map((c, index) => {
          const rec = c.options.find((o) => o.rec);
          const hold = holdReason(c);
          const was = answerState(c);
          const sent = was.phase !== "free";
          const live = !!rec && !hold && !sent;
          const word = was.phase === "unsure" ? "maybe sent" : was.phase;
          const label = sent
            ? `Open ${c.id}, ${word} ${was.typed}`
            : !rec
              ? `Open ${c.id} to answer it, no recommendation`
              : hold
                ? `Open ${c.id} to answer it, ${hold}. Recommended ${rec.letter}: ${rec.text}`
                : `Answer ${c.id} with ${rec.letter}: ${rec.text} (recommended)`;
          const open = (byKey: boolean) => p.onOpen(callKey(c.id), byKey);
          return (
            <WaitRow
              key={c.id}
              call={c}
              data-waiting={c.id}
              data-item={callKey(c.id)}
              onFocus={() => (focused.current = { id: c.id, index })}
              onBlur={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget)) focused.current = null;
              }}
            >
              <button
                type="button"
                className="wait-q"
                data-open=""
                tabIndex={0}
                aria-label={`Open ${c.id}${c.callLabel ? `, ${c.callLabel.label}` : ""}: ${oneLine(c.question)}`}
                title={c.callLabel?.line ?? undefined}
                aria-current={p.held === callKey(c.id) ? "true" : undefined}
                onClick={(e) => open(e.detail === 0)}
              >
                <span className="two-lines">
                  {c.callLabel && (
                    <>
                      <LabelTag label={c.callLabel} short />{" "}
                    </>
                  )}
                  {callSummary(c)}
                </span>
              </button>
              <div className="wait-foot">
                <button
                  type="button"
                  className={live ? "wait-rec wait-rec-live" : "wait-rec"}
                  tabIndex={0}
                  aria-label={label}
                  title={rec?.text}
                  onClick={(e) => {
                    // The lock, not the last render, decides: two clicks can land before React draws the first.
                    const now = answerState(c).phase;
                    if (now === "sending" || (live && now !== "free")) return;
                    if (!live) return open(e.detail === 0);
                    // detail is 0 for a key press, which follows the focused row and so can't hit the wrong one.
                    if (e.detail > 0 && performance.now() - movedAt.current < MOVED_MS) {
                      setNote({ text: "The list just moved. Nothing was sent; click again.", error: false });
                      return;
                    }
                    void send(c, rec);
                  }}
                >
                  {rec && !sent && <span className="wait-letter">{rec.letter}</span>}
                  <span className="wait-rec-text">
                    {sent ? `${was.phase === "unsure" ? "sent?" : was.phase} ${was.typed}` : rec ? optionText(rec) : "no rec"}
                  </span>
                  {live && <span aria-hidden="true">→</span>}
                </button>
                <span className="wait-id">{c.id}</span>
              </div>
            </WaitRow>
          );
        })}
      </ul>
      {closed.length > 0 && (
        <div className="panel-head done-fold">
          <button type="button" className="done-toggle" aria-expanded={openDone} aria-controls={doneList} onClick={() => setOpenDone(!openDone)}>
            <span>Answered · {closed.length}</span>
            <span>{openDone ? "Hide" : "Show"}</span>
          </button>
          <code className="panel-cmd">fleet decisions recent</code>
        </div>
      )}
      {closed.length > 0 && openDone && (
        <ul className="left-list" aria-label="Answered" id={doneList}>
          {closed.map((d) => (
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
                <span className="done-pick">{answerWords(d)}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {answeredNote && <p className="panel-note">{answeredNote}</p>}
      </div>
      {/* outside the list, so what happened to an answer never scrolls away */}
      <div className={note?.error ? "left-note left-note-error" : "left-note muted"} role="status">
        {note?.text}
      </div>
    </Panel>
  );
}
