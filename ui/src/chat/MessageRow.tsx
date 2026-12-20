// One text or notice message in the timeline. Assistant and user text render as Markdown (React elements only).
// A notice (slash-command output, hook and system text, the summary after a compaction) is never in the human's
// bubble: one muted line, which opens on click when there is more. Another lane's message shows whole, with its name.
import { useState, type JSX } from "react";
import type { Message } from "../api/types";
import { Markdown } from "./Markdown";
import { readNotice, typedText } from "./notice";

function Cut(p: { message: Message }): JSX.Element | null {
  return p.message.truncated ? <div className="truncated">message truncated</div> : null;
}

function NoticeRow(p: { message: Message }): JSX.Element | null {
  const m = p.message;
  const [open, setOpen] = useState(false);
  const n = readNotice(m.text ?? "");
  if (!n) return null;
  if (n.as === "lane") {
    return (
      <li className="msg msg-lane" data-id={m.id}>
        <div className="msg-from">from {n.from}</div>
        <Markdown text={n.text} />
        <Cut message={m} />
      </li>
    );
  }
  return (
    <li className="msg msg-notice" data-id={m.id}>
      {n.as === "line" ? (
        <div className="notice-text">{n.text}</div>
      ) : (
        <>
          <button type="button" className="notice-head" aria-expanded={open} onClick={() => setOpen(!open)}>
            <span aria-hidden="true">{open ? "▾" : "▸"}</span>
            <span className="notice-title">{n.title}</span>
          </button>
          {open && (
            <div className="notice-body">
              <div className="notice-text">{n.text}</div>
              <Cut message={m} />
            </div>
          )}
        </>
      )}
    </li>
  );
}

export function MessageRow(p: { message: Message }): JSX.Element | null {
  const m = p.message;
  if (m.kind === "notice") return <NoticeRow message={m} />;
  const text = m.text ?? "";
  return (
    <li className={`msg msg-${m.role} msg-${m.kind}`} data-id={m.id}>
      <Markdown text={m.role === "user" ? typedText(text, m.truncated) : text} />
      <Cut message={m} />
    </li>
  );
}
