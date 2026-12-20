// Messages to and from other fleets (`fleet relay messages`): an arrow, the peer, one line, the delivery state (a
// check mark for delivered, the word for anything else).
import type { JSX } from "react";
import type { PanelProps, RelayState } from "../../api/types";
import { oneLine, shortDate } from "./format";
import { RightPanel, useShort } from "./RightPanel";

export type WireProps = PanelProps<RelayState>;

const FIRST = 5;
/** A refused message is old news, not an alarm, so it is as quiet as a delivered one. */
const TONE: Record<string, string> = { pending: "right-warn", queued: "right-warn" };

/** A machine's word at the front of a line, "BUILD-NEWS seeds packed". */
const KIND = /^[A-Z][A-Z0-9]*(?:[-_][A-Z0-9]+)+:?\s+(?=\S)/;

/** The front words at least two of the lines have. They say nothing about a single row, so the rows leave them out. */
export function repeated(lines: readonly string[]): Set<string> {
  const seen = new Map<string, number>();
  for (const l of lines) {
    const w = KIND.exec(l)?.[0].trim();
    if (w) seen.set(w, (seen.get(w) ?? 0) + 1);
  }
  return new Set([...seen].filter(([, n]) => n > 1).map(([w]) => w));
}

export function Wire(p: WireProps): JSX.Element {
  const list = p.data?.messages ?? null;
  const all = list ?? [];
  const { rows, more } = useShort(all, FIRST, "messages");
  const front = repeated(all.map((m) => oneLine(m.line)));
  return (
    <RightPanel label="Wire" cmd="fleet relay messages" state={p} has={list !== null} empty={all.length ? null : "No messages with other fleets"}>
      <ul className="right-list">
        {rows.map((m, i) => {
          const line = oneLine(m.line) || "(no text)";
          const kind = KIND.exec(line)?.[0] ?? "";
          const short = front.has(kind.trim()) ? line.slice(kind.length) : line;
          const lanes = `${oneLine(m.from_lane) || "?"} to ${oneLine(m.to_lane) || "?"}`;
          const status = oneLine(m.status) || "unknown";
          return (
            <li className="one" key={`${m.dir} ${m.peer} ${m.id ?? i}`}>
              <span className={`right-arrow ${m.dir === "in" ? "right-ok" : "right-out"}`}>
                <span aria-hidden="true">{m.dir === "in" ? "↓" : "↑"}</span>
                <span className="right-sr">{m.dir === "in" ? "from " : "to "}</span>
              </span>
              <span className="right-peer" title={lanes}>
                {oneLine(m.peer) || "unknown"}
              </span>
              <span className="grow" title={`${shortDate(m.at)}, ${lanes}: ${line}`}>
                {short}
              </span>
              {status === "delivered" ? (
                <span className="right-dim" title="delivered">
                  <span aria-hidden="true">✓</span>
                  <span className="right-sr">delivered</span>
                </span>
              ) : (
                <span className={TONE[status] ?? "right-dim"}>{status}</span>
              )}
            </li>
          );
        })}
      </ul>
      {more}
    </RightPanel>
  );
}
