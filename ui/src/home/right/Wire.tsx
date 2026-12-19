// Slot for the right part of the main screen (#989). The right lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { PanelProps, RelayState } from "../../api/types";
import { Panel } from "../Panel";

export type WireProps = PanelProps<RelayState>;

export function Wire(p: WireProps): JSX.Element {
  void p;
  return <Panel label="Wire" cmd="fleet relay messages" note="not built yet" />;
}
