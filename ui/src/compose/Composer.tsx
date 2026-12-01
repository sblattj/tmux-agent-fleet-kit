// The input box under a lane: POST /lanes/<n>/input. Enter sends, Shift+Enter adds a new line. A 409 busy reply
// shows above the box and the text stays. Owner: fe-compose.
import { useState, type JSX } from "react";
import type { Api } from "../api/client";
import { ApiError } from "../api/types";

export function Composer(p: { lane: string; api: Api; disabled?: boolean }): JSX.Element {
  const [text, setText] = useState("");
  const [note, setNote] = useState<string | null>(null);
  const send = async () => {
    if (!text.trim() || p.disabled) return;
    try {
      await p.api.input(p.lane, text, true);
      setText("");
      setNote(null);
    } catch (e) {
      setNote(e instanceof ApiError ? (e.detail ?? e.error) : String(e));
    }
  };
  return (
    <div className="composer">
      {note && <div className="composer-note">{note}</div>}
      <textarea
        value={text}
        disabled={p.disabled}
        placeholder={p.disabled ? "lane is not live" : `type to ${p.lane}`}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            void send();
          }
        }}
      />
    </div>
  );
}
