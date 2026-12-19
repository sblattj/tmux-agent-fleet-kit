// Slot for the right part of the main screen (#989). The right lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { OutboxState, PanelProps } from "../../api/types";
import { Panel } from "../Panel";

export interface DraftsProps extends PanelProps<OutboxState> {
  /** put "send N" in the text box. It sends nothing: the human presses Enter there. */
  onFill(text: string): void;
}

export function Drafts(p: DraftsProps): JSX.Element {
  void p;
  return <Panel label="Drafts" cmd="fleet outbox ll" note="not built yet" />;
}
