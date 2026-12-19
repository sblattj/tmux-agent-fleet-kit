// Slot for the left part of the main screen (#989). The left lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { Api } from "../../api/client";
import type { CallsState } from "../../api/types";
import { Panel } from "../Panel";

export interface WaitingProps {
  calls: CallsState | null;
  api: Api;
  /** the call whose full card is open */
  selected?: string | null;
  onOpenCall(id: string): void;
  /** an answer was refused because the call changed: read the calls again */
  onStale(): void;
}

export function Waiting(p: WaitingProps): JSX.Element {
  void p;
  return <Panel label="Waiting on you" cmd="fleet decisions lr" note="not built yet" />;
}
