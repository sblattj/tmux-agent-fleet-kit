// The input box under a lane: POST /lanes/<n>/input. Enter sends, Shift+Enter adds a new line. After a
// failed send the text stays, with its lane (drafts.ts), and the line above the box says why in plain words (#998). Owner: fe-compose.
import type { JSX } from "react";
import type { Api } from "../api/client";
import { useDraft } from "./drafts";
import { unsentNote } from "./errorNote";
import "./compose.css";

export function Composer(p: { lane: string; draftKey?: string; api: Api; disabled?: boolean }): JSX.Element {
  const { text, note, sending, patch, type, clear } = useDraft(p.api, "input:" + (p.draftKey ?? p.lane));
  const send = async () => {
    if (!text.trim() || p.disabled || sending) return;
    patch({ sending: true });
    try {
      await p.api.input(p.lane, text, true);
      clear(text);
      patch({ note: null });
    } catch (e) {
      // The text stays in the box: the hub never queues it and never types over the human's keys.
      patch({ note: { text: unsentNote(e), error: true } });
    } finally {
      patch({ sending: false });
    }
  };
  return (
    <div className="composer">
      {note && (
        <div className="composer-note" role="status">
          {note.text}
        </div>
      )}
      <textarea
        value={text}
        disabled={p.disabled}
        aria-label={`message to ${p.lane}`}
        aria-busy={sending}
        placeholder={p.disabled ? "lane is not live" : `type to ${p.lane} (Enter sends, Shift+Enter new line)`}
        onChange={(e) => type(e.target.value)}
        onKeyDown={(e) => {
          // Enter while an IME is composing confirms the composition; it must not send.
          if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
            e.preventDefault();
            void send();
          }
        }}
      />
    </div>
  );
}
