// The "tell ROUTE" box on a lane tab: POST /tell. The UI's only way to ask for a change to a lane. Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";

export function TellRoute(p: { lane: string | null; api: Api }): JSX.Element {
  const [text, setText] = useState("");
  const [note, setNote] = useState<string | null>(null);
  const send = async () => {
    if (!text.trim()) return;
    try {
      const r = await p.api.tell(p.lane, text);
      setText("");
      setNote(r.detail ?? "sent");
    } catch (e) {
      setNote(String(e));
    }
  };
  return (
    <form
      className="tell-route"
      onSubmit={(e) => {
        e.preventDefault();
        void send();
      }}
    >
      <input value={text} placeholder="tell ROUTE about this lane" onChange={(e) => setText(e.target.value)} />
      <button type="submit">Tell ROUTE</button>
      {note && <span className="muted">{note}</span>}
    </form>
  );
}
