// Slot for the left part of the main screen (#989). The left lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { CallsState, LanesState } from "../../api/types";
import { Panel } from "../Panel";

export interface SessionsProps {
  lanes: LanesState | null;
  /** to mark the lanes that wait on a call (Call.from) */
  calls: CallsState | null;
  active?: string | null;
  onOpenLane(name: string): void;
}

export function Sessions(p: SessionsProps): JSX.Element {
  void p;
  return <Panel label="Sessions" cmd="fleet lane-view" note="not built yet" />;
}
