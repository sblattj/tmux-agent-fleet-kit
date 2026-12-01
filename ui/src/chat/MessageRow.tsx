// One text or notice message in the timeline. Assistant and user text render as Markdown (React elements only);
// notices (fleet mesh lines, hook and system reminders) render as one muted plain line.
import type { JSX } from "react";
import type { Message } from "../api/types";
import { Markdown } from "./Markdown";

export function MessageRow(p: { message: Message }): JSX.Element {
  const m = p.message;
  const cls = `msg msg-${m.role} msg-${m.kind}`;
  return (
    <li className={cls} data-id={m.id}>
      {m.kind === "notice" ? <div className="notice-text">{m.text ?? ""}</div> : <Markdown text={m.text ?? ""} />}
      {m.truncated && <div className="truncated">message truncated</div>}
    </li>
  );
}
