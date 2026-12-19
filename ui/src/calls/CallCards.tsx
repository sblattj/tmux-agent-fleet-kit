// Open DECIDE calls as cards: one button per option, (rec) marked, and a free-form box. POST /calls/<id>/answer.
// The UI never writes the decisions log: the hub types the answer into DECIDE's pane (Q339). Snooze, and the row of
// buttons above the cards (CallTools), use the older decisions page's routes (#985). Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";
import type { AnswerBody, Call, CallTools } from "../api/types";
import { withVersion } from "../api/types";
import { errorNote } from "../compose/errorNote";
import { CallToolbar } from "./CallToolbar";
import "./calls.css";

export function Card(p: { call: Call; api: Api }): JSX.Element {
  const [text, setText] = useState("");
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [pending, setPending] = useState(false);
  const snooze = async () => {
    if (pending) return;
    setPending(true);
    try {
      const r = await p.api.snooze(p.call.id, "1d");
      setNote({ text: `snoozed until ${new Date(r.snoozedUntil).toLocaleString()}`, error: false });
      // stays locked: the next poll takes the card off the list
    } catch (e) {
      setNote({ text: errorNote(e), error: true });
      setPending(false);
    }
  };
  const answer = async (body: AnswerBody) => {
    if (pending) return;
    setPending(true);
    try {
      const r = await p.api.answer(p.call.id, withVersion(body, p.call.version));
      setNote({ text: r.typed ? `typed ${r.typed}` : (r.detail ?? "sent"), error: false });
      if ("text" in body) setText("");
    } catch (e) {
      setNote({ text: errorNote(e), error: true });
    } finally {
      setPending(false);
    }
  };
  return (
    <article className="call-card" data-call={p.call.id} aria-label={`call ${p.call.id}`}>
      <header>
        <strong>{p.call.id}</strong> <span className="muted">from {p.call.from}</span>
        {p.call.sourceTag && <span className="call-source"> [{p.call.sourceTag}]</span>}
        {p.call.ageText && (
          // #140: how old the call is and when it was last refreshed; STALE past its TTL
          <span className={p.call.stale ? "call-age call-age-stale" : "call-age muted"} title={p.call.dueAt ? `stale at ${p.call.dueAt}` : undefined}>
            {" "}
            {p.call.ageText}
          </span>
        )}
      </header>
      {p.call.subject && <div className="call-subject muted">subject: {p.call.subject}</div>}
      {p.call.policy && (
        // #552: the policy row only prefilled the rec; the human still picks
        <div className="call-policy muted">
          policy: row {p.call.policy.row} ({p.call.policy.rule}),{" "}
          {p.call.policy.letter ? `prefilled ${p.call.policy.letter}` : `no option offers ${p.call.policy.action}`}
          {p.call.policy.body ? `, body: ${p.call.policy.body}` : ""}; nothing posts until you pick
        </div>
      )}
      <p>{p.call.question}</p>
      <div className="call-options">
        {p.call.options.map((o) => (
          // "(rec)" comes from the rec flag, never the position (#59).
          <button
            key={o.letter}
            type="button"
            className={o.rec ? "call-option call-option-rec" : "call-option"}
            data-rec={o.rec ? "true" : undefined}
            disabled={pending}
            title={o.downside ? `downside: ${o.downside}` : undefined}
            onClick={() => void answer({ letter: o.letter })}
          >
            {o.letter}) {o.text}
            {o.rec ? " (rec)" : ""}
          </button>
        ))}
      </div>
      <form
        className="call-freeform"
        onSubmit={(e) => {
          e.preventDefault();
          if (text.trim()) void answer({ text });
        }}
      >
        <input
          value={text}
          aria-label={`free-form answer to ${p.call.id}`}
          placeholder="free-form answer"
          onChange={(e) => setText(e.target.value)}
        />
        <button type="submit" disabled={pending || !text.trim()}>
          Answer
        </button>
        {p.call.allow?.includes("snooze") && (
          <button
            type="button"
            className="call-quiet"
            disabled={pending}
            aria-label={`Snooze ${p.call.id} for 1 day`}
            title="hide this call for a day (DECIDE: snooze N 3h, mon 9am)"
            onClick={() => void snooze()}
          >
            Snooze 1d
          </button>
        )}
      </form>
      {note && (
        <div className={note.error ? "call-note call-note-error" : "call-note muted"} role="status">
          {note.text}
        </div>
      )}
    </article>
  );
}

export function CallCards(p: { calls: Call[]; api: Api; tools?: CallTools }): JSX.Element {
  return (
    <div className="call-cards">
      {p.tools && <CallToolbar tools={p.tools} api={p.api} />}
      {p.calls.length === 0 && <div className="muted">No open calls.</div>}
      {p.calls.map((c) => (
        <Card key={c.id} call={c} api={p.api} />
      ))}
    </div>
  );
}
