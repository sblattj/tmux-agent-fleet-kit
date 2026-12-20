// The input box under a lane: POST /lanes/<n>/input. Enter sends, Shift+Enter adds a new line. After a
// failed send the text stays, with its lane (drafts.ts), and the line above the box says why in plain words (#998). Owner: fe-compose.
import type { JSX } from "react";
import type { Api } from "../api/client";
import { useDraft } from "./drafts";
import { keptNote, unsentNote } from "./errorNote";
import { dropPictures, PictureStrip, toImages, usePictures } from "./pictures";
import "./compose.css";

export function Composer(p: { lane: string; draftKey?: string; api: Api; disabled?: boolean }): JSX.Element {
  const { text, note, sending, patch, type, clear } = useDraft(p.api, "input:" + (p.draftKey ?? p.lane));
  const pictures = usePictures("input:" + (p.draftKey ?? p.lane));
  const { pics } = pictures;
  const send = async () => {
    if ((!text.trim() && !pics.length) || !pictures.ready || p.disabled || sending) return;
    patch({ sending: true });
    try {
      const images = toImages(pics);
      await (images ? p.api.input(p.lane, text, true, images) : p.api.input(p.lane, text, true));
      clear(text);
      if (pics.length) dropPictures(pictures.key, pics);
      patch({ note: null });
    } catch (e) {
      // The text stays in the box: the hub never queues it and never types over the human's keys.
      patch({ note: { text: unsentNote(e, keptNote(text, pics.length)), error: true } });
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
      <PictureStrip box={pictures} />
      <textarea
        value={text}
        disabled={p.disabled}
        aria-label={`message to ${p.lane}`}
        aria-busy={sending}
        placeholder={p.disabled ? "lane is not live" : `type to ${p.lane} (Enter sends, Shift+Enter new line)`}
        onChange={(e) => type(e.target.value)}
        onPaste={pictures.onPaste}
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
