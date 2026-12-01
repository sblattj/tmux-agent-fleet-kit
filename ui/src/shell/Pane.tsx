// One pane frame: a header (status dot, name, role, CLI, activity) with a chat/terminal toggle that starts at
// lane.view, then the lane's chat or raw terminal. `above` sits between the header and the body (DECIDE's call
// cards). Owner: fe-shell.
import { useState, type CSSProperties, type JSX, type ReactNode } from "react";
import type { Api } from "../api/client";
import type { Lane, LaneView } from "../api/types";
import { ChatView } from "../chat/ChatView";
import { TerminalView } from "../terminal/TerminalView";
import { StatusDot } from "./StatusDot";
import { RawToggle, initialView } from "../terminal/RawToggle";
import { useFeature } from "../api/features";
import "./shell.css";

function Body(p: { lane: Lane; api: Api; above?: ReactNode; className?: string; style?: CSSProperties }): JSX.Element {
  const [picked, setView] = useState<LaneView>(() => initialView(p.lane));
  const hasChat = useFeature("transcript");
  const hasTerm = useFeature("screen");
  // A view whose endpoint the hub does not serve falls back to the other; the toggle shows only when both exist.
  const view: LaneView = picked === "chat" && !hasChat ? "terminal" : picked === "terminal" && !hasTerm ? "chat" : picked;
  const l = p.lane;
  return (
    <section className={"pane " + (p.className ?? "")} style={p.style} data-lane={l.name} aria-label={`${l.name} pane`}>
      <header className="pane-head">
        <StatusDot lane={l} />
        <strong className="pane-name">{l.name}</strong>
        <span className="pane-meta muted">
          <span className="pane-role">{l.role}</span>
          <span className="pane-cli">{l.cli}</span>
          <span className="pane-activity">{l.status === "live" ? l.activity : l.status}</span>
        </span>
        <span className="pane-toggle-slot">
          {hasChat && hasTerm && <RawToggle view={view} onChange={setView} />}
        </span>
      </header>
      {p.above && <div className="pane-above">{p.above}</div>}
      <div className={"pane-body pane-body-" + view} data-view={view}>
        {view === "chat" ? <ChatView lane={l.name} api={p.api} /> : <TerminalView lane={l.name} api={p.api} active />}
      </div>
    </section>
  );
}

export function Pane(p: {
  lane: Lane | undefined;
  /** shown when no lane fills the slot */
  slot?: string;
  api: Api;
  above?: ReactNode;
  className?: string;
  style?: CSSProperties;
}): JSX.Element {
  if (!p.lane) {
    const name = p.slot ? p.slot.toUpperCase() : "?";
    return (
      <section className={"pane pane-empty " + (p.className ?? "")} style={p.style} aria-label={`${name} pane`}>
        <header className="pane-head">
          <strong className="pane-name">{name}</strong>
          <span className="pane-meta muted">not running</span>
        </header>
        {p.above && <div className="pane-above">{p.above}</div>}
      </section>
    );
  }
  // Keyed by lane name, so a different lane in the same slot starts at its own default view.
  return <Body key={p.lane.name} lane={p.lane} api={p.api} above={p.above} className={p.className} style={p.style} />;
}
