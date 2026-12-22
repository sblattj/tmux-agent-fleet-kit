// What the human already did with a call (#1052): BACK, CHANGED, SEEN BEFORE, FOLLOW-UP, OPEN SINCE or NEW. The hub words
// it (lib/fleet_call_labels.py); here it is only drawn, as text. An older hub sends none, and nothing is drawn.
import type { JSX } from "react";
import type { CallLabel } from "../api/types";
import "./calls.css";

type Label = CallLabel | null | undefined;

/** The tag that stands before the call; `short` for a list with one line per call. */
export function LabelTag(p: { label: Label; short?: boolean }): JSX.Element | null {
  if (!p.label?.label) return null;
  return <span className={`call-label call-label-${p.label.kind}`}>{p.short ? p.label.short : p.label.label}</span>;
}

/** The line under it: why it has that label. */
export function LabelLine(p: { label: Label }): JSX.Element | null {
  return p.label?.line ? <div className="call-label-line">{p.label.line}</div> : null;
}
