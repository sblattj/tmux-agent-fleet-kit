// Left column, above the lanes: the fleet's desks, the ones with a problem first (#989). A healthy desk is one quiet
// row. Owner: left.
import type { JSX } from "react";
import type { LanesState } from "../../api/types";
import { Panel } from "../Panel";
import "./left.css";

export interface DeskRow {
  name: string;
  ok: boolean;
  /** "working", "idle", "not running" */
  state: string;
  text: string;
  /** the tab that shows it; null when no tab does */
  tab: string | null;
}

const TAB: Record<string, string> = { auth: "cmd", route: "cmd", decide: "cmd", watch: "mtr", browse: "mtr", learn: "lrn" };
/** A fleet can't work without these, so an empty slot is a problem. The others are optional. */
const NEEDED = ["route", "decide"];

/** The desks as GET /lanes knows them: which ones there are, and whether each one runs. */
export function desksOf(lanes: LanesState): DeskRow[] {
  const retired = new Set<string>(lanes.retired ?? []);
  return Object.entries(lanes.desks).flatMap(([slot, name]): DeskRow[] => {
    if (retired.has(slot)) return [];
    const tab = TAB[slot] ?? null;
    const lane = name ? lanes.lanes.find((l) => l.name === name) : undefined;
    if (!name) return NEEDED.includes(slot) ? [{ name: slot.toUpperCase(), ok: false, state: "bad", text: "not running", tab }] : [];
    if (!lane || lane.status !== "live") return [{ name, ok: false, state: "bad", text: lane?.status === "parked" ? "parked" : "not running", tab }];
    const unread = lane.unread > 0 ? `, ${lane.unread} unread` : "";
    const state = lane.activity === "unknown" ? "idle" : lane.activity;
    return [{ name, ok: true, state, text: (lane.activity === "unknown" ? "running" : lane.activity) + unread, tab }];
  });
}

export function Desks(p: { lanes: LanesState | null; onOpenTab(tab: string): void }): JSX.Element {
  const all = p.lanes ? desksOf(p.lanes) : [];
  const bad = all.filter((d) => !d.ok);
  const rows = [...bad, ...all.filter((d) => d.ok)];
  return (
    <Panel
      label="Desks"
      count={p.lanes ? rows.length : null}
      cmd="fleet ls"
      note={!p.lanes ? "Loading desks..." : rows.length === 0 ? "No desks are running." : null}
    >
      <ul className="left-list">
        {rows.map((d) => {
          const inside = (
            <>
              <span className="sess-dot" aria-hidden="true" />
              <span className="sess-name">{d.name}</span>
              <span className="sess-text">{d.text}</span>
            </>
          );
          return (
            <li key={d.name}>
              {d.tab ? (
                <button
                  type="button"
                  className="sess-row"
                  data-desk={d.name}
                  data-state={d.state}
                  aria-label={`Open ${d.name}, ${d.text}`}
                  title={`${d.name}: ${d.text}`}
                  onClick={() => p.onOpenTab(d.tab!)}
                >
                  {inside}
                </button>
              ) : (
                <div className="sess-row" data-desk={d.name} data-state={d.state} title={`${d.name}: ${d.text}`}>
                  {inside}
                </div>
              )}
            </li>
          );
        })}
      </ul>
    </Panel>
  );
}
