// A lane's status dot: green pulsing = working, grey = idle, amber = waiting on you, dim outline = parked or gone.
// Owner: fe-shell.
import type { JSX } from "react";
import type { Lane } from "../api/types";
import { DOT_LABEL, dotState } from "./status";
import "./shell.css";

export function StatusDot(p: { lane: Pick<Lane, "status" | "activity"> }): JSX.Element {
  const s = dotState(p.lane);
  return <span className={`status-dot dot-${s}`} data-state={s} title={DOT_LABEL[s]} aria-hidden="true" />;
}
