// The "tell ROUTE" box on a lane tab: POST /tell. The UI's only way to ask for a change to a lane. Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";
import { errorNote } from "./errorNote";
import "./compose.css";

export function TellRoute(p: { lane: string | null; api: Api }): JSX.Element {
  const [text, setText] = useState("");
  const [note, setNote] = useState<{ text: string; error: boolean } | null>(null);
  const [sending, setSending] = useState(false);
  const send = async () => {
    if (!text.trim() || sending) return;
    setSending(true);
    try {
      const r = await p.api.tell(p.lane, text);
      setText("");
      setNote({ text: r.detail ? `sent: ${r.detail}` : "sent", error: false });
    } catch (e) {
      // Keep the text so the human can retry.
      setNote({ text: errorNote(e), error: true });
    } finally {
      setSending(false);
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
      <input
        value={text}
        aria-label="tell ROUTE"
        placeholder={p.lane ? `tell ROUTE about ${p.lane}` : "tell ROUTE"}
        onChange={(e) => setText(e.target.value)}
      />
      <button type="submit" disabled={sending || !text.trim()}>
        Tell ROUTE
      </button>
      {note && (
        <span className={note.error ? "tell-route-note tell-route-error" : "tell-route-note muted"} role="status">
          {note.text}
        </span>
      )}
    </form>
  );
}
