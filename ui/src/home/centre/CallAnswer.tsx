// The answer card in the DECIDE chat: the rec filled, the other options beside it. The click hands over the card as it
// is on screen, so the hub can refuse an answer to a call that changed since. ../answers.ts keeps it to one answer.
import { useContext, type JSX } from "react";
import type { AnswerBody, CallCard, InputResult } from "../../api/types";
import { LabelLine, LabelTag } from "../../calls/CallLabel";
import { useOnScreen } from "../../calls/onScreen";
import { answerOnce, answerState, useAnswers } from "../answers";
import { entryLine } from "../entryWords";
import { splitId } from "../item";
import { LiveAnswers } from "../ledger";

export type OnAnswer = (card: CallCard, body: AnswerBody) => Promise<InputResult>;

function answered(c: CallCard): string {
  const letter = c.answer?.trim().toLowerCase().replace(/^\d+/, "");
  const o = c.options.find((x) => x.letter === letter);
  if (o) return `Answered: ${o.letter}) ${o.text}`;
  return c.answer ? `Answered: ${c.answer}` : `Closed: ${c.status}`;
}

export function CallAnswer(p: { card: CallCard; onAnswer: OnAnswer; onOpen?: (id: string) => void }): JSX.Element {
  const c = p.card;
  useAnswers();
  const seen = useOnScreen<HTMLElement>(c.live ? c.call : null, c.version);
  const label = c.live ? c.callLabel : null;
  const shown = { id: c.call, num: c.num, version: c.version, stale: c.stale };
  const entry = useContext(LiveAnswers).get(c.call); // answered here, or on another page
  const s = answerState(shown);
  const options = [...c.options.filter((o) => o.rec), ...c.options.filter((o) => !o.rec)];
  const closed = c.allow !== undefined && !c.allow.includes("pick");
  // Without a version the hub can't refuse an answer to a call that changed since, so nothing is sent from here.
  const unchecked = !c.version;
  const { id, text } = splitId(c.question);
  // One click here must not post, or answer what went out of date: such a call is read in full first.
  const look = p.onOpen && c.facts && (c.facts.send || c.facts.posts.length > 0 || c.stale) ? p.onOpen : null;
  const downsides = options.filter((o) => o.downside);
  return (
    <section ref={seen} className={c.live ? "dc-call" : "dc-call dc-call-done"} aria-label={`Call ${c.call}`}>
      <div className="dc-head" tabIndex={0}>
        <LabelTag label={label} />
        <span className="dc-label">Answer card</span>
        <span className="dc-id">{c.call}</span>
        <span className="dc-cmd">{id && `${id} · `}fleet decisions pick {c.call}</span>
      </div>
      <LabelLine label={label} />
      <div className="dc-question">{text}</div>
      <div className={c.stale ? "dc-meta dc-warn" : "dc-meta"}>
        {[`from ${c.from}`, c.live ? c.ageText : null, c.subject].filter(Boolean).join(" · ")}
      </div>
      {!c.live && <div className="dc-answered">{answered(c)}</div>}
      {c.live && (
        <div className="dc-options">
          {options.map((o) => (
            <button
              key={o.letter}
              type="button"
              className={o.rec ? "dc-option dc-rec" : "dc-option"}
              disabled={s.phase !== "free" || !!entry || closed || unchecked}
              onClick={() => (look ? look(c.call) : void answerOnce(shown, o.letter, (_, body) => p.onAnswer(c, body)))}
            >
              {o.text}
              {o.rec ? " · recommended" : ""}
            </button>
          ))}
        </div>
      )}
      {c.live && options.length === 0 && <div className="dc-meta">Answer in the box below: {c.num}: your words</div>}
      {c.live && look && !closed && <div className="dc-meta">{c.stale ? "It is out of date" : "A pick here can't be undone"}, so a click opens the call first.</div>}
      {c.live && closed && <div className="dc-meta">The facts behind this call changed, so it can't be picked here.</div>}
      {c.live && !closed && unchecked && options[0] && (
        <div className="dc-meta">
          This call can't be checked for changes, so its buttons are off. Answer in the box below, like {c.num}
          {options[0].letter}.
        </div>
      )}
      {c.live &&
        downsides.map((o) => (
          <div key={o.letter} className="dc-meta">
            Downside of "{o.text}": {o.downside}
          </div>
        ))}
      {(entry || s.note) && c.live && (
        <div className={(entry ? entry.state === "unsure" : s.error) ? "dc-meta dc-warn" : "dc-meta"} role="status">
          {entry ? `${entryLine(entry)}${entry.state === "waiting" ? " in a few seconds. Undo is at the foot of the page." : ""}` : s.note}
        </div>
      )}
    </section>
  );
}
