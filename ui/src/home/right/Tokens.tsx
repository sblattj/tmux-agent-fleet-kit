// Slot for the right part of the main screen (#989). The right lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { BurnState, PanelProps } from "../../api/types";
import { Panel } from "../Panel";

export type TokensProps = PanelProps<BurnState>;

export function Tokens(p: TokensProps): JSX.Element {
  void p;
  return <Panel label="Tokens" cmd="fleet burn" note="not built yet" />;
}
