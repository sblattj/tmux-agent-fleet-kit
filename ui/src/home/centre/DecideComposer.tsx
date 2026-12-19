// Slot for the centre part of the main screen (#989). The centre lane replaces the body; the props are the contract.
import type { JSX } from "react";
import type { InputResult } from "../../api/types";

export interface DecideComposerProps {
  desk: string | null;
  /** held by Home, so it outlives a tab change */
  text: string;
  onText(text: string): void;
  /** types it into the desk as the human's own words; rejects with ApiError and the text stays */
  onSend(text: string): Promise<InputResult>;
  disabled?: boolean;
}

export function DecideComposer(p: DecideComposerProps): JSX.Element {
  void p;
  return <div className="panel-note">not built yet</div>;
}
