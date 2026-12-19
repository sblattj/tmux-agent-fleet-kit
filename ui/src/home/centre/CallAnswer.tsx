// The answer card in the DECIDE chat: the rec filled, the other options beside it. The click hands over the card as it
// is on screen, so the hub can refuse an answer to a call that changed since. The lock on a clicked card lives outside
// the component: a tab change must not allow a second answer.
import { useSyncExternalStore, type JSX } from "react";
import type { AnswerBody, CallCard, InputResult } from "../../api/types";
import { errorNote } from "../../compose/errorNote";
import { surelyFailed } from "./sends";

export type OnAnswer = (card: CallCard, body: AnswerBody) => Promise<InputResult>;

interface AnswerState {
  locked: boolean;
  note: string | null;
  error: boolean;
}
const FREE: AnswerState = { locked: false, note: null, error: false };
const states = new Map<string, AnswerState>();
const listeners = new Set<() => void>();
const put = (key: string, s: AnswerState) => {
  states.set(key, s);
  listeners.forEach((f) => f());
};
const subscribe = (f: () => void) => {
  listeners.add(f);
  return () => void listeners.delete(f);
};
/** One version of one call: a changed call starts free again. */
const keyOf = (c: CallCard) => JSON.stringify([c.call, c.version]);

/** For tests: forget every answer. */
export function resetAnswers(): void {
  states.clear();
  listeners.forEach((f) => f());
}

async function answerOnce(card: CallCard, letter: string, onAnswer: OnAnswer): Promise<void> {
  const key = keyOf(card);
  if (states.get(key)?.locked) return;
  put(key, { locked: true, note: null, error: false });
  try {
    const r = await onAnswer(card, { letter });
    put(key, { locked: true, note: r.typed ? `typed ${r.typed}` : (r.detail ?? "sent"), error: false });
  } catch (e) {
    const sure = surelyFailed(e);
    const note = sure ? errorNote(e) : `${errorNote(e)}. The answer may have been typed: check the chat, or answer in the box below.`;
    put(key, { locked: !sure, note, error: true });
  }
}

function answered(c: CallCard): string {
  const letter = c.answer?.trim().toLowerCase().replace(/^\d+/, "");
  const o = c.options.find((x) => x.letter === letter);
  if (o) return `Answered: ${o.letter}) ${o.text}`;
  return c.answer ? `Answered: ${c.answer}` : `Closed: ${c.status}`;
}

export function CallAnswer(p: { card: CallCard; onAnswer: OnAnswer }): JSX.Element {
  const c = p.card;
  const s = useSyncExternalStore(subscribe, () => states.get(keyOf(c)) ?? FREE);
  const options = [...c.options.filter((o) => o.rec), ...c.options.filter((o) => !o.rec)];
  const closed = c.allow !== undefined && !c.allow.includes("pick");
  // Without a version the hub can't refuse an answer to a call that changed since, so nothing is sent from here.
  const unchecked = !c.version;
  const downsides = options.filter((o) => o.downside);
  return (
    <section className={c.live ? "dc-call" : "dc-call dc-call-done"} aria-label={`Call ${c.call}`}>
      <div className="dc-head">
        <span className="dc-label">Answer card</span>
        <span className="dc-cmd">fleet decisions pick {c.call}</span>
      </div>
      <div className="dc-question">{c.question}</div>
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
              disabled={s.locked || closed || unchecked}
              onClick={() => void answerOnce(c, o.letter, p.onAnswer)}
            >
              {o.text}
              {o.rec ? " · recommended" : ""}
            </button>
          ))}
        </div>
      )}
      {c.live && options.length === 0 && <div className="dc-meta">Answer in the box below: {c.num}: your words</div>}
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
      {s.note && c.live && (
        <div className={s.error ? "dc-meta dc-warn" : "dc-meta"} role="status">
          {s.note}
        </div>
      )}
    </section>
  );
}
