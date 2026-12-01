// Open DECIDE calls as cards: one button per option, (rec) marked, and a free-form box. POST /calls/<id>/answer.
// Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";
import type { AnswerBody, Call } from "../api/types";

function Card(p: { call: Call; api: Api }): JSX.Element {
  const [text, setText] = useState("");
  const [note, setNote] = useState<string | null>(null);
  const answer = async (body: AnswerBody) => {
    try {
      const r = await p.api.answer(p.call.id, body);
      setNote(r.typed ? `typed ${r.typed}` : (r.detail ?? "sent"));
      setText("");
    } catch (e) {
      setNote(String(e));
    }
  };
  return (
    <article className="call-card">
      <header>
        <strong>{p.call.id}</strong> <span className="muted">from {p.call.from}</span>
      </header>
      <p>{p.call.question}</p>
      <div className="call-options">
        {p.call.options.map((o) => (
          <button key={o.letter} type="button" onClick={() => void answer({ letter: o.letter })}>
            {o.letter}) {o.text}
            {o.rec ? " (rec)" : ""}
          </button>
        ))}
      </div>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (text.trim()) void answer({ text });
        }}
      >
        <input value={text} placeholder="free-form answer" onChange={(e) => setText(e.target.value)} />
      </form>
      {note && <div className="muted">{note}</div>}
    </article>
  );
}

export function CallCards(p: { calls: Call[]; api: Api }): JSX.Element {
  return (
    <div className="call-cards">
      {p.calls.map((c) => (
        <Card key={c.id} call={c} api={p.api} />
      ))}
    </div>
  );
}
