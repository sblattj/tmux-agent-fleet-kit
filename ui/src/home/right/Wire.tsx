// Messages to and from other fleets (`fleet relay messages`): an arrow, the peer, one line, the delivery state (a
// check mark for delivered, the word for anything else).
import type { JSX } from "react";
import type { PanelProps, RelayState } from "../../api/types";
import { oneLine, shortDate } from "./format";
import { RightPanel, useShort } from "./RightPanel";

export type WireProps = PanelProps<RelayState>;

const FIRST = 5;
const TONE: Record<string, string> = { refused: "right-err", pending: "right-warn", queued: "right-warn" };

export function Wire(p: WireProps): JSX.Element {
  const list = p.data?.messages ?? null;
  const all = list ?? [];
  const { rows, more } = useShort(all, FIRST, "messages");
  return (
    <RightPanel label="Wire" cmd="fleet relay messages" state={p} has={list !== null} empty={all.length ? null : "No messages with other fleets"}>
      <ul className="right-list">
        {rows.map((m, i) => {
          const line = oneLine(m.line) || "(no text)";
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
                {line}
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
