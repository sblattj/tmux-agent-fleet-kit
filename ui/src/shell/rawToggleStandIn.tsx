// Stand-in for fe-term's RawToggle and initialView (ui/src/terminal/), same props, until fe-term lands. At
// integration the lead points Pane.tsx's import at ../terminal/ and deletes this file. Owner: fe-shell.
import type { JSX } from "react";
import type { Lane, LaneView } from "../api/types";

/** A lane's starting view: lane.view, so codex and opencode lanes start in terminal. */
export function initialView(lane: Pick<Lane, "view">): LaneView {
  return lane.view;
}

export function RawToggle(p: { view: LaneView; onChange: (v: LaneView) => void }): JSX.Element {
  return (
    <span className="pane-toggle" role="group" aria-label="view">
      {(["chat", "terminal"] as const).map((v) => (
        <button key={v} type="button" aria-pressed={p.view === v} className={p.view === v ? "on" : ""} onClick={() => p.onChange(v)}>
          {v === "chat" ? "Chat" : "Terminal"}
        </button>
      ))}
    </span>
  );
}
