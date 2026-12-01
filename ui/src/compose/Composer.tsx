// The input box under a lane: POST /lanes/<n>/input. Enter sends, Shift+Enter adds a new line. A 409 busy reply
// shows above the box and the text stays. Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";
import { errorNote } from "./errorNote";
import "./compose.css";

export function Composer(p: { lane: string; api: Api; disabled?: boolean }): JSX.Element {
  const [text, setText] = useState("");
  const [note, setNote] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const send = async () => {
    if (!text.trim() || p.disabled || sending) return;
    setSending(true);
    try {
      await p.api.input(p.lane, text, true);
      setText("");
      setNote(null);
    } catch (e) {
      // The text stays in the box: the hub never queues it and never types over the human's keys.
      setNote(errorNote(e));
    } finally {
      setSending(false);
    }
  };
  return (
    <div className="composer">
      {note && (
        <div className="composer-note" role="status">
          {note}
        </div>
      )}
      <textarea
        value={text}
        disabled={p.disabled}
        aria-label={`message to ${p.lane}`}
        aria-busy={sending}
        placeholder={p.disabled ? "lane is not live" : `type to ${p.lane} (Enter sends, Shift+Enter new line)`}
        onChange={(e) => setText(e.target.value)}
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
