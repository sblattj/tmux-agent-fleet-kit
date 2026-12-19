// Slot for the right part of the main screen (#989). The right lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { DecisionsState, PanelProps } from "../../api/types";
import { Panel } from "../Panel";

export type DecisionsProps = PanelProps<DecisionsState>;

export function Decisions(p: DecisionsProps): JSX.Element {
  void p;
  return <Panel label="Decisions" cmd="fleet decisions recent" note="not built yet" />;
}
