// The box under the DECIDE chat. What is typed goes to DECIDE as text; nothing here runs a command. Home holds the
// text, so it survives a tab change, and a filled "send N" waits for the human's Enter.
import { useEffect, useRef, useState, type JSX } from "react";
import type { InputImage, InputResult } from "../../api/types";
import { PictureStrip, usePictures } from "../../compose/pictures";
import { cleared, messageKey, sendOnce, useSends } from "./sends";
import "./centre.css";

export interface DecideComposerProps {
  desk: string | null;
  text: string;
  onText: (text: string) => void;
  onSend: (text: string, images?: InputImage[]) => Promise<InputResult>;
  disabled?: boolean;
  /** CallsState.decideTyping. false: the box takes only an answer to the open call, and Enter gives it */
  typing?: boolean;
  /** the call that is open above the box (#1078): its own-words answer goes from a button of its own, with Undo */
  answer?: { id: string; run(text: string): Promise<string | null> } | null;
}

/** The words for the open call in the box, or null when the box is empty, names something else or holds a command. */
export function wordsFor(id: string, text: string): string | null {
  const own = new RegExp(`^\\s*${id.replace(/^Q/, "Q?")}\\s*:`, "i");
  if (own.test(text)) return text.replace(own, "").trim() || null;
  return /^\s*(?:Q?\d+(?:\s*[a-z])?(?:[\s,]+Q?\d+\s*[a-z])*\s*(?::|$)|draft \S+\s*:|send\s|(?:un)?snooze\s+Q?\d|l[lcr]\s*$)/i.test(text) ? null : text.trim() || null;
}

export function DecideComposer(p: DecideComposerProps): JSX.Element {
  const desk = p.desk ?? "DECIDE";
  const off = p.disabled || p.desk === null;
  const s = useSends(desk);
  const pictures = usePictures("decide:" + desk);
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
    if (!off && pictures.ready) void sendOnce(desk, text, p.onSend, again, pictures);
  };
  const [answering, setAnswering] = useState(false);
  const [refused, setRefused] = useState<{ id: string; no: string } | null>(null);
  const words = p.answer && !off && !pictures.pics.length ? wordsFor(p.answer.id, text) : null;
  const onlyAnswers = p.typing === false;
  const asAnswer = async () => {
    if (!p.answer || !words || answering) return;
    const { id } = p.answer;
    const sent = text;
    setAnswering(true);
    setRefused(null);
    const no = await p.answer.run(words);
    setAnswering(false);
    // What the human typed in the meantime is theirs.
    if (no !== null) setRefused({ id, no });
    else if (own.current === sent) change("");
  };
  const unsure = s.unsure !== null && s.unsure === messageKey(text, pictures.pics);

  const hint = off
    ? `${desk} is not live`
    : onlyAnswers
      ? p.answer
        ? `Write your own answer to ${p.answer.id}`
        : `Open a call to answer it. Anything else: ${desk}'s own terminal`
      : p.answer
        ? `Ask ${desk} about ${p.answer.id}, or write your own answer`
        : `Message ${desk}, or type a fleet command`;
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
      {refused && refused.id === p.answer?.id && (
        <div className="dc-note" role="alert">
          {refused.no}
        </div>
      )}
      <PictureStrip box={pictures} />
      <div className="dc-box">
        <textarea
          ref={box}
          rows={Math.min(8, text.split("\n").length)}
          value={text}
          disabled={off}
          aria-label={`Message ${desk}`}
          aria-busy={s.sending}
          placeholder={hint}
          onChange={(e) => change(e.target.value)}
          onPaste={pictures.onPaste}
          onKeyDown={(e) => {
            // Enter while an IME is composing confirms the composition; a held Enter must not send over and over.
            if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing) return;
            e.preventDefault();
            if (e.repeat) return;
            if (onlyAnswers && words) void asAnswer();
            else send();
          }}
        />
        <span className="dc-cmd" aria-hidden="true">
          {s.sending ? "sending" : "⏎"}
        </span>
      </div>
      {p.answer && (
        <div className="dc-actions">
          <button type="button" className="dc-quiet" disabled={!words || answering} onClick={() => void asAnswer()}>
            {answering ? "Answering..." : `Answer ${p.answer.id}`}
          </button>
          <button type="button" className="dc-quiet" disabled={off || onlyAnswers || s.sending || !text.trim()} onClick={() => send()}>
            Ask {desk}
          </button>
          <span className="muted">{onlyAnswers ? `Enter answers ${p.answer.id} with these words.` : `Enter sends the words to ${desk} as they are.`}</span>
        </div>
      )}
      {p.typing === false && (
        <p className="dc-typing muted">
          Typing into {desk} from this page is off; answers to its calls still go. Type anything else in {desk}'s own terminal.
        </p>
      )}
      {p.typing === true && (
        <p className="dc-typing muted">
          Typing into {desk} from this page is on. To turn it off, run <code>fleet ui decide-typing off</code> in a terminal.
        </p>
      )}
    </div>
  );
}
