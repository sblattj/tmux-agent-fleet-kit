// The chat view of one lane, from its transcript (GET /lanes/<n>/transcript every 1 s). Placeholder: lists each
// message's text plainly. Owner: fe-chat.
import { useEffect, useState, type JSX } from "react";
import type { Api } from "../api/client";
import { poll } from "../api/client";
import type { Message } from "../api/types";

function line(m: Message): string {
  if (m.kind === "tool" && m.tool) return `${m.tool.name} ${m.tool.summary} [${m.tool.status}]`;
  return m.text ?? "";
}

export function ChatView(p: { lane: string; api: Api }): JSX.Element {
  const [messages, setMessages] = useState<Message[]>([]);
  useEffect(() => {
    let cursor: string | undefined;
    setMessages([]);
    return poll(
      () => p.api.transcript(p.lane, cursor),
      1000,
      (page) => {
        const fresh = page.reset || cursor === undefined;
        cursor = page.cursor ?? undefined;
        setMessages((prev) => {
          let list = fresh ? page.messages : prev.concat(page.messages);
          if (page.patches.length) {
            const byId = new Map(page.patches.map((x) => [x.id, x]));
            list = list.map((m) => {
              const patch = byId.get(m.id);
              return patch && m.tool ? { ...m, tool: { ...m.tool, status: patch.status, result: patch.result } } : m;
            });
          }
          return list;
        });
      },
    );
  }, [p.lane, p.api]);
  return (
    <ol className="chat">
      {messages.map((m) => (
        <li key={m.id} className={`msg msg-${m.role} msg-${m.kind}`}>
          {line(m)}
        </li>
      ))}
    </ol>
  );
}
