// The box under the DECIDE chat. What is typed goes to DECIDE as text; nothing here runs a command. Home holds the
// text, so it survives a tab change, and a filled "send N" waits for the human's Enter.
import { useEffect, useRef, type JSX } from "react";
import type { InputResult } from "../../api/types";
import { cleared, sendOnce, useSends } from "./sends";
import "./centre.css";

export interface DecideComposerProps {
  desk: string | null;
  text: string;
  onText: (text: string) => void;
  onSend: (text: string) => Promise<InputResult>;
  disabled?: boolean;
}

export function DecideComposer(p: DecideComposerProps): JSX.Element {
  const desk = p.desk ?? "DECIDE";
  const off = p.disabled || p.desk === null;
  const s = useSends(desk);
  const box = useRef<HTMLTextAreaElement>(null);
  const own = useRef(p.text);
  const { text, onText } = p;

  const change = (t: string) => {
    own.current = t;
    onText(t);
  };

  useEffect(() => {
    if (s.arrived === null) return;
    if (text === s.arrived) {
      own.current = "";
      onText("");
    }
    cleared(desk);
  }, [s.arrived, text, onText, desk]);

  // Text that came from outside (a filled "send N") takes the focus, so Enter is the human's next key.
  useEffect(() => {
    if (text === own.current) return;
    own.current = text;
    if (text) box.current?.focus();
  }, [text]);

  const send = (again = false) => {
    if (!off) void sendOnce(desk, text, p.onSend, again);
  };
  const unsure = s.unsure !== null && s.unsure === text;

  return (
    <div className="dc-composer">
      {s.note && (
        <div className="dc-note" role="status">
          {s.note}
          {unsure && (
            <button type="button" className="dc-quiet" disabled={s.sending || off} onClick={() => send(true)}>
              Send again
            </button>
          )}
        </div>
      )}
      <div className="dc-box">
        <textarea
          ref={box}
          rows={Math.min(8, text.split("\n").length)}
          value={text}
          disabled={off}
          aria-label={`Message ${desk}`}
          aria-busy={s.sending}
          placeholder={off ? `${desk} is not live` : `Message ${desk}, or type a fleet command`}
          onChange={(e) => change(e.target.value)}
          onKeyDown={(e) => {
            // Enter while an IME is composing confirms the composition; a held Enter must not send over and over.
            if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
            e.preventDefault();
            if (!e.repeat) send();
          }}
        />
        <span className="dc-cmd" aria-hidden="true">
          {s.sending ? "sending" : "⏎"}
        </span>
      </div>
    </div>
  );
}
