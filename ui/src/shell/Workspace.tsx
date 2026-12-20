// The body for the active tab. CMD: AUTH (short, about a quarter) over ROUTE on the left, DECIDE as the full right
// column with the call cards above its chat. MTR: WATCH | BROWSE. LRN: LEARN full. A lane tab: its chat or terminal,
// the composer and the tell-ROUTE box. Owner: fe-shell.
import type { CSSProperties, JSX } from "react";
import type { Api } from "../api/client";
import type { CallsState, DeskSlot, LanesState, TabSpec } from "../api/types";
import { Composer } from "../compose/Composer";
import { TellRoute } from "../compose/TellRoute";
import { laneKey } from "../compose/drafts";
import { CallCards } from "../calls/CallCards";
import { AutoSwitch } from "./AutoSwitch";
import { Pane } from "./Pane";
import { useFeature } from "../api/features";
import { AUTH_PANE_SHARE } from "./status";
import "./shell.css";

export function Workspace(p: { tab: TabSpec; lanes: LanesState; calls: CallsState | null; api: Api }): JSX.Element {
  const canAnswer = useFeature("answer");
  const canInput = useFeature("input");
  const canTell = useFeature("tell");
  const find = (name: string | null | undefined) => (name ? p.lanes.lanes.find((l) => l.name === name) : undefined);
  const desk = (slot: DeskSlot, className: string, extra: { above?: JSX.Element; style?: CSSProperties } = {}) => (
    <Pane lane={find(p.lanes.desks[slot])} slot={slot} api={p.api} className={className} {...extra} />
  );
  const has = (slot: DeskSlot) => !p.lanes.retired?.includes(slot);
  switch (p.tab.kind) {
    case "home": // App draws the main screen itself (home/Home.tsx)
      return <></>;
    case "cmd":
      return (
        <div className="ws ws-cmd" data-layout="cmd">
          <div className="col col-left">
            {desk("auth", "pane-short pane-auth", { style: { flex: `0 0 ${AUTH_PANE_SHARE}` } })}
            {desk("route", "pane-grow pane-route")}
          </div>
          <div className="col col-right">
            {desk("decide", "pane-grow pane-decide", {
              // with no open call the row of buttons stays (#985); an older hub has none, so there it is just the cards
              above:
                canAnswer && p.calls && (p.calls.calls.length || p.calls.notify !== undefined) ? (
                  <CallCards calls={p.calls.calls} api={p.api} tools={p.calls} />
                ) : undefined,
            })}
          </div>
        </div>
      );
    case "mtr":
      return (
        <div className="ws ws-mtr" data-layout="mtr">
          {has("watch") && desk("watch", "pane-grow pane-watch", { above: <AutoSwitch desk="watch" api={p.api} /> })}
          {has("browse") && desk("browse", "pane-grow pane-browse")}
        </div>
      );
    case "lrn":
      return (
        <div className="ws ws-lrn" data-layout="lrn">
          {desk("learn", "pane-grow pane-learn", { above: <AutoSwitch desk="learn" api={p.api} /> })}
        </div>
      );
    case "lane": {
      const lane = find(p.tab.lane);
      if (!lane) return <div className="ws muted">Lane {p.tab.lane} is no longer listed.</div>;
      // Keyed by lane, so undo or an open IME never carries text from one lane's box into the next (#992).
      const key = laneKey(lane);
      return (
        <div className="ws ws-lane" data-layout="lane">
          <Pane lane={lane} api={p.api} className="pane-grow" />
          {canInput && <Composer key={"input:" + key} draftKey={key} lane={lane.name} api={p.api} disabled={lane.status !== "live"} />}
          {canTell && <TellRoute key={"tell:" + key} draftKey={key} lane={lane.name} api={p.api} />}
        </div>
      );
    }
  }
}
