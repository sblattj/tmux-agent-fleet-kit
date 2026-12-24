// The open call in the middle (#1078): what it asks, why it needs a look, and one card per answer that says what the
// answer does. A quick look (`kept` false) is the same page without buttons. An answer goes with the version on screen, so
// the hub refuses a call that changed since; one that can't be undone takes a second press.
import { useContext, useEffect, useImperativeHandle, useRef, useState, type JSX, type Ref } from "react";
import type { Call, CallOption } from "../../api/types";
import { LabelLine, LabelTag } from "../../calls/CallLabel";
import { useOnScreen } from "../../calls/onScreen";
import { Recheck } from "../../calls/Recheck";
import { answerOnce, answerState, useAnswers, type Post } from "../answers";
import { areaName, areaOf, cantUndo, lookAt, oneClick } from "../callFacts";
import { Countdown } from "../Countdown";
import { entryLine } from "../entryWords";
import { addressed, callSummary, optionText } from "../item";
import { LiveAnswers } from "../ledger";
import { CallTags } from "../left/Decisions";
import { oneLine } from "../right/format";
import { BACK, Tabled } from "../Tabled";

/** A click this soon after the call changed on screen, or after the next one took its place, was aimed at the old one. */
export const CHANGED_MS = 600;

export interface OpenCallKeys {
  /** a letter, or null for the pick both agree on (Enter) */
  press(letter: string | null): void;
}

export interface OpenCallProps {
  call: Call;
  kept: boolean;
  desk: string;
  /** what is in the message box now */
  text: string;
  boxRef?: Ref<HTMLElement>;
  keys?: Ref<OpenCallKeys>;
  onClose(): void;
  post: Post;
  onSnooze(): void;
  /** put "Q901:" in front of the box's text and go there; false when it already names something else */
  onAddress(name: string): boolean;
  /** takes back the answer that waits in the hub */
  onUndo?(entryId: string): void;
  leavesAt?(entryId: string): number | null;
}

export function OpenCall(p: OpenCallProps): JSX.Element {
  const { call: c, kept } = p;
  useAnswers();
  const box = useOnScreen<HTMLElement>(c.id, c.version);
  useImperativeHandle(p.boxRef, () => box.current!, [box]);
  const s = answerState(c);
  const entry = useContext(LiveAnswers).get(c.id);
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [armed, setArmed] = useState<string | null>(null);
  const [left, setLeft] = useState(false);

  // A call that changes while it is open says so, and a click already on its way to the old text does nothing.
  const version = useRef(c.version);
  // So does a click or a key that was meant for what stood here before this call opened.
  const settled = useRef(performance.now());
  const [changed, setChanged] = useState(false);
  useEffect(() => {
    if (version.current === c.version) return;
    version.current = c.version;
    settled.current = performance.now();
    setChanged(true);
    setNote(null);
    setArmed(null);
  }, [c.version]);
  // What a pick does can change under the same text: it went out of date, or now posts.
  const rules = JSON.stringify([kept, !!c.stale, c.allow, c.facts?.posts, c.facts?.send, c.facts?.alone, c.facts?.joinedWith]);
  const ruled = useRef(rules);
  useEffect(() => {
    if (ruled.current === rules) return;
    ruled.current = rules;
    settled.current = performance.now();
    setArmed(null);
  }, [rules]);
  const armedAt = useRef(-Infinity);

  const look = lookAt(c);
  const f = c.facts;
  const closed = c.allow !== undefined && !c.allow.includes("pick");
  const unchecked = !c.version;
  const locked = s.phase !== "free" || !!entry;
  const off = locked || closed || unchecked || !!f?.send;

  const pick = async (o: CallOption) => {
    if (off) return;
    if (performance.now() - settled.current < CHANGED_MS) {
      setNote({ text: changed ? "This call just changed. Nothing was sent; read it again." : `${c.id} just opened or changed here. Nothing was sent; press again.`, error: changed });
      return;
    }
    if (cantUndo(c, o.letter) && armed !== o.letter) {
      setArmed(o.letter);
      armedAt.current = performance.now();
      setNote({ text: `This can't be undone once it goes out. Press ${o.letter} again to send "${optionText(o)}".`, error: true });
      return;
    }
    // The second press has to be one of its own, not the end of a double-click.
    if (cantUndo(c, o.letter) && performance.now() - armedAt.current < CHANGED_MS) return;
    setArmed(null);
    setNote(null);
    await answerOnce(c, o.letter, p.post);
  };
  const latest = useRef(pick);
  latest.current = pick;
  useImperativeHandle(p.keys, () => ({
    press: (letter) => {
      if (letter === null) {
        const hit = oneClick(c);
        const o = hit && c.options.find((x) => x.letter === hit.letter);
        if (o) void latest.current(o);
        else if (!off) setNote({ text: `Enter takes a pick only when nothing speaks against it, and this call ${look.alone ?? "needs a look"}. Press its letter.`, error: false });
        return;
      }
      const o = c.options.find((x) => x.letter.toLowerCase() === letter);
      if (o) void latest.current(o);
    },
  }));

  const other = addressed(p.text);
  const said = note ?? (!entry && s.note ? { text: s.note, error: s.error } : null);
  const name = c.id;
  return (
    <section ref={box} className="item item-call" tabIndex={-1} data-kept={kept} aria-label={kept ? `${name} in full` : `${name}, quick look`}>
      <div className="item-full" tabIndex={kept ? 0 : -1} role="group" aria-label="Full text">
        <div className="oc">
          <header className="oc-top">
            <LabelTag label={c.callLabel} />
            <b className="oc-id">{name}</b>
            <span className="item-grow" />
            {kept ? (
              <button type="button" className="item-quiet" onClick={p.onClose}>
                <span className="phone-only">Back to the list</span>
                <span className="phone-not">
                  Close <kbd>esc</kbd>
                </span>
              </button>
            ) : (
              <span className="item-dim">click or Enter keeps it open</span>
            )}
            <div className="oc-meta">
              <span className="item-dim">{[areaName(areaOf(c)), `asked by ${c.from}`, c.ageText].filter(Boolean).join(" · ")}</span>
              <CallTags call={c} />
            </div>
          </header>
          <LabelLine label={c.callLabel} />
          <h2>{callSummary(c)}</h2>
          {look.now && <p className="oc-now">Needs an answer now: {look.now}.</p>}
          {oneLine(c.question) !== oneLine(callSummary(c)) && <p className="item-words">{c.question}</p>}
          {c.subject && <p className="item-dim">About {c.subject}</p>}
          <Tabled words={c.tabled} title={BACK} />
          {!!f?.lanes.length && (
            <p>
              Lanes waiting on this: <b>{f.lanes.join(", ")}</b>
            </p>
          )}
          {look.asker && look.desk && (
            <p className="oc-note">
              The two picks differ. <b>{c.from}</b> says {look.asker.letter}, <b>the desk</b> says {look.desk.letter}
              {f?.deskWhy ? `: ${f.deskWhy}` : "."}
            </p>
          )}
          {!!f?.unchecked.length && <p className="oc-note">Nobody checked the claims in {f.unchecked.join(", ")} yet.</p>}
          {c.stale && <p className="oc-note">This call is out of date{c.ageText ? ` (${c.ageText})` : ""}. Check that it still holds before you answer.</p>}
          <Recheck call={c} />
          {!!f?.joinedWith.length && <p className="oc-note">One answer here closes {f.joinedWith.join(", ")} too.</p>}
          {f?.send && <p className="oc-note">Only "send" and the draft's number, typed in DECIDE, answers this one. The number stands beside the draft under Drafts, once DECIDE has shown it.</p>}
          {c.policy && (
            <p className="item-dim">
              policy: row {c.policy.row} ({c.policy.rule}),{" "}
              {c.policy.letter ? `prefilled ${c.policy.letter}` : `no option offers ${c.policy.action}`}
              {c.policy.body ? `, body: ${c.policy.body}` : ""}; nothing posts until you pick
            </p>
          )}
          {changed && !locked && <p className="item-warn">This call changed while it was open. Read it again before you answer.</p>}
          <div className="oc-options">
            {c.options.map((o) => {
              const rec = look.rec?.letter === o.letter;
              const tags = [
                rec && "recommended",
                look.asker?.letter === o.letter && "asker's pick",
                look.desk?.letter === o.letter && "desk's pick",
                cantUndo(c, o.letter) && "can't be undone",
              ].filter(Boolean) as string[];
              const body = (
                <>
                  <span className="wait-letter">{o.letter}</span>
                  <span className="oc-words">
                    <span className="oc-text">{optionText(o)}</span>
                    {o.impact && <span className="item-dim">What happens: {o.impact}</span>}
                    {o.downside && <span className="item-dim">Downside: {o.downside}</span>}
                  </span>
                  <span className="tags">
                    {tags.map((t) => (
                      <span key={t} className={t === "can't be undone" ? "tag tag-warn" : "tag tag-acc"}>
                        {t}
                      </span>
                    ))}
                  </span>
                </>
              );
              const cls = `oc-option${rec ? " oc-option-rec" : ""}${armed === o.letter ? " oc-option-armed" : ""}`;
              return kept ? (
                <button key={o.letter} type="button" className={cls} disabled={off} onClick={() => void pick(o)}>
                  {body}
                </button>
              ) : (
                <div key={o.letter} className={cls}>
                  {body}
                </div>
              );
            })}
          </div>
          {closed && <p className="item-warn">The facts behind this call changed, so it can't be picked here.</p>}
          {!closed && unchecked && <p className="item-warn">This call can't be checked for changes, so its buttons are off. Answer in the box.</p>}
          {entry && (
            <p className={entry.state === "unsure" ? "item-warn" : "oc-sent"} role="status">
              {entryLine(entry)} {entry.state === "waiting" && <Countdown at={p.leavesAt?.(entry.id) ?? null} />}{" "}
              {entry.state === "waiting" && p.onUndo && kept && (
                <button type="button" className="item-quiet" onClick={() => p.onUndo!(entry.id)}>
                  Undo <kbd>u</kbd>
                </button>
              )}
            </p>
          )}
          {said && (
            <p className={said.error ? "item-warn" : "item-dim"} role="status">
              {said.text}
            </p>
          )}
          {other && other !== c.num && (
            <p className="item-warn" role="status">
              The box below starts with {other}, so it answers call {other}, not this one.
            </p>
          )}
          {kept && (
            <div className="item-foot">
              {(!c.allow || c.allow.includes("snooze")) && (
                <button type="button" className="item-quiet" disabled={locked} aria-label={`Snooze ${name}`} onClick={p.onSnooze}>
                  Snooze <kbd>s</kbd>
                </button>
              )}
              {!f?.send && (
                <button type="button" className="item-quiet" disabled={!!entry} aria-label={`Answer ${name} in my own words`} onClick={() => setLeft(!p.onAddress(name))}>
                  Answer in my own words <kbd>t</kbd>
                </button>
              )}
              {left && <span className="item-dim">The box already names something else, so it was left alone.</span>}
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
