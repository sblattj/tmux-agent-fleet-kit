// What a lane's status dot shows, from the lane's status and activity (api-v1.md /lanes). Owner: fe-shell.
import type { Lane } from "../api/types";

export type DotState = "working" | "idle" | "waiting" | "parked";

/** Parked and gone lanes get the dim outline; otherwise waiting beats working beats idle (unknown reads as idle). */
export function dotState(lane: Pick<Lane, "status" | "activity">): DotState {
  if (lane.status !== "live") return "parked";
  if (lane.activity === "waiting") return "waiting";
  if (lane.activity === "working") return "working";
  return "idle";
}

export const DOT_LABEL: Record<DotState, string> = {
  working: "working",
  idle: "idle",
  waiting: "waiting on you",
  parked: "parked or gone",
};

/** Tabs are at least this tall (spec: at least 44 px). */
export const TAB_MIN_HEIGHT = 48;
/** CMD's AUTH pane takes about a quarter of the column. */
export const AUTH_PANE_SHARE = "25%";

/** Cmd/Ctrl+1..9 picks tab 0..8; anything else is null. */
export function tabIndexForKey(e: Pick<KeyboardEvent, "key" | "metaKey" | "ctrlKey" | "altKey">): number | null {
  if (!(e.metaKey || e.ctrlKey) || e.altKey) return null;
  if (!/^[1-9]$/.test(e.key)) return null;
  return Number(e.key) - 1;
}
