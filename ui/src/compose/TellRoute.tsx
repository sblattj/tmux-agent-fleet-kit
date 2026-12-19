// The "tell ROUTE" box on a lane tab: POST /tell. The UI's only way to ask for a change to a lane.
// The text stays with the lane it is about (drafts.ts). Owner: fe-compose.
import type { JSX } from "react";
import type { Api } from "../api/client";
import { useDraft } from "./drafts";
import { errorNote } from "./errorNote";
import "./compose.css";

export function TellRoute(p: { lane: string | null; draftKey?: string; api: Api }): JSX.Element {
  const { text, note, sending, patch, type, clear } = useDraft(p.api, "tell:" + (p.draftKey ?? p.lane ?? ""));
  const send = async () => {
    if (!text.trim() || sending) return;
    patch({ sending: true });
    try {
      const r = await p.api.tell(p.lane, text);
      clear(text);
      patch({ note: { text: r.detail ? `sent: ${r.detail}` : "sent", error: false } });
    } catch (e) {
      // Keep the text so the human can retry.
      patch({ note: { text: errorNote(e), error: true } });
    } finally {
      patch({ sending: false });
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
        onChange={(e) => type(e.target.value)}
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
