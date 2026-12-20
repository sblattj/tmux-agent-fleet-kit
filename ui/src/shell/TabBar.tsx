// The tab bar, on every screen but HOME: HOME, CMD, MTR and LRN first and set apart, then one big tab per worker lane with its status dot and an
// unread pill. Owner: fe-shell.
//
// The tab's text is only its label (the dot is drawn, the pill's number comes from CSS attr(data-count)), so the
// tab's accessible name stays the lane name; the status and unread count are in the tab's title and aria-description.
import type { JSX } from "react";
import type { Lane, TabSpec } from "../api/types";
import { StatusDot } from "./StatusDot";
import { DOT_LABEL, TAB_MIN_HEIGHT, dotState } from "./status";
import "./shell.css";

function describe(lane: Lane | undefined, i: number): string {
  const parts: string[] = [];
  if (lane) {
    parts.push(DOT_LABEL[dotState(lane)]);
    if (lane.unread > 0) parts.push(`${lane.unread} unread`);
  }
  if (i < 9) parts.push(`Cmd/Ctrl+${i + 1}`);
  return parts.join(", ");
}

export function TabBar(p: {
  tabs: TabSpec[];
  active: string;
  onPick: (id: string) => void;
  /** the listed lanes, for each lane tab's dot and unread pill (optional: without it the tabs are plain) */
  lanes?: Lane[];
}): JSX.Element {
  const byName = new Map((p.lanes ?? []).map((l) => [l.name, l]));
  return (
    <nav className="tabbar" role="tablist" aria-label="fleet tabs">
      {p.tabs.map((t, i) => {
        const lane = t.kind === "lane" && t.lane ? byName.get(t.lane) : undefined;
        const on = t.id === p.active;
        const desc = describe(lane, i);
        return (
          <button
            key={t.id}
            type="button"
            role="tab"
            aria-selected={on}
            aria-description={desc || undefined}
            data-tab={t.id}
            className={"tab" + (t.kind === "lane" ? " tab-lane" : " tab-fixed") + (on ? " active" : "")}
            style={{ minHeight: TAB_MIN_HEIGHT }}
            title={desc || undefined}
            onClick={() => p.onPick(t.id)}
          >
            {lane && <StatusDot lane={lane} />}
            <span className="tab-label">{t.label}</span>
            {lane && lane.unread > 0 && (
              <span className="tab-unread" data-count={lane.unread > 99 ? "99+" : String(lane.unread)} aria-hidden="true" />
            )}
          </button>
        );
      })}
    </nav>
  );
}
