// The body for the active tab. CMD: AUTH (short) over ROUTE on the left, call cards over DECIDE on the right.
// MTR: WATCH | BROWSE. LRN: LEARN full. A lane tab: its chat or terminal, the composer and the tell-ROUTE box.
// Owner: fe-shell.
import type { JSX } from "react";
import type { Api } from "../api/client";
import type { Call, DeskSlot, LanesState, TabSpec } from "../api/types";
import { ChatView } from "../chat/ChatView";
import { TerminalView } from "../terminal/TerminalView";
import { Composer } from "../compose/Composer";
import { TellRoute } from "../compose/TellRoute";
import { CallCards } from "../calls/CallCards";

function Pane(p: { name: string | null; slot?: string; lanes: LanesState; api: Api; className?: string }): JSX.Element {
  const lane = p.name ? p.lanes.lanes.find((l) => l.name === p.name) : undefined;
  return (
    <section className={"pane " + (p.className ?? "")}>
      <header className="pane-head">
        <strong>{p.name ?? p.slot?.toUpperCase() ?? "?"}</strong>
        {lane && <span className="muted"> {lane.role} . {lane.cli} . {lane.activity}</span>}
        {!lane && <span className="muted"> not running</span>}
      </header>
      <div className="pane-body">
        {lane && (lane.view === "chat" ? <ChatView lane={lane.name} api={p.api} /> : <TerminalView lane={lane.name} api={p.api} active />)}
      </div>
    </section>
  );
}

export function Workspace(p: { tab: TabSpec; lanes: LanesState; calls: Call[]; api: Api }): JSX.Element {
  const desk = (slot: DeskSlot) => p.lanes.desks[slot] ?? null;
  const pane = (slot: DeskSlot, className?: string) => (
    <Pane name={desk(slot)} slot={slot} lanes={p.lanes} api={p.api} className={className} />
  );
  switch (p.tab.kind) {
    case "cmd":
      return (
        <div className="ws ws-cmd">
          <div className="col">
            {pane("auth", "pane-short")}
            {pane("route", "pane-grow")}
          </div>
          <div className="col">
            <CallCards calls={p.calls} api={p.api} />
            {pane("decide", "pane-grow")}
          </div>
        </div>
      );
    case "mtr":
      return (
        <div className="ws ws-mtr">
          {pane("watch", "pane-grow")}
          {pane("browse", "pane-grow")}
        </div>
      );
    case "lrn":
      return <div className="ws ws-lrn">{pane("learn", "pane-grow")}</div>;
    case "lane": {
      const lane = p.lanes.lanes.find((l) => l.name === p.tab.lane);
      if (!lane) return <div className="ws muted">Lane {p.tab.lane} is no longer listed.</div>;
      return (
        <div className="ws ws-lane">
          <Pane name={lane.name} lanes={p.lanes} api={p.api} className="pane-grow" />
          <Composer lane={lane.name} api={p.api} disabled={lane.status !== "live"} />
          <TellRoute lane={lane.name} api={p.api} />
        </div>
      );
    }
  }
}
