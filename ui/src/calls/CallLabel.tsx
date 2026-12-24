// What the human already did with a call (#1052): BACK, CHANGED, FOLLOW-UP or NEW. The hub words it
// (lib/fleet_call_labels.py); here it is only drawn, as text. An older hub sends none, and nothing is drawn.
import type { JSX } from "react";
import type { CallLabel } from "../api/types";
import "./calls.css";

type Label = CallLabel | null | undefined;

/** Most open calls are SEEN BEFORE or OPEN SINCE, which ask nothing of the human, so only the other labels stand out (#1078). */
const PLAIN = new Set(["seen", "unknown"]);

/** The label to draw, if any. */
export const drawnLabel = (label: Label): CallLabel | null => (label?.label && !PLAIN.has(label.kind) ? label : null);

/** The tag that stands before the call; `short` for a list with one line per call. */
export function LabelTag(p: { label: Label; short?: boolean }): JSX.Element | null {
  const l = drawnLabel(p.label);
  return l && <span className={`call-label call-label-${l.kind}`}>{p.short ? l.short : l.label}</span>;
}

/** The line under it: why it has that label. */
export function LabelLine(p: { label: Label }): JSX.Element | null {
  const l = drawnLabel(p.label);
  return l?.line ? <div className="call-label-line">{l.line}</div> : null;
}
