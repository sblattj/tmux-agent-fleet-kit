// The chat/terminal toggle in a pane header. Controlled: the pane frame (fe-shell) keeps the view state, starting
// from initialView(lane). Owner: fe-term.
import type { JSX } from "react";
import "./terminal.css";
import type { Lane, LaneView } from "../api/types";

/** The view a pane opens in: the hub's `view` (chat for Claude lanes, terminal for codex and opencode, Q336). */
export function initialView(lane: Pick<Lane, "view">): LaneView {
  return lane.view === "chat" ? "chat" : "terminal";
}

export function RawToggle(p: { view: LaneView; onChange: (v: LaneView) => void }): JSX.Element {
  const pick = (v: LaneView) => () => {
    if (v !== p.view) p.onChange(v);
  };
  return (
    <div className="raw-toggle" role="group" aria-label="view">
      <button type="button" aria-pressed={p.view === "chat"} onClick={pick("chat")}>
        Chat
      </button>
      <button type="button" aria-pressed={p.view === "terminal"} onClick={pick("terminal")}>
        Terminal
      </button>
    </div>
  );
}
