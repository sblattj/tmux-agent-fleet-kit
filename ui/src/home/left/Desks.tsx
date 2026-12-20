// Left column, above the lanes: the fleet's desks, the ones with a problem first (#989). A desk with a problem,
// or one that can't be told, has its own row with the whole reason; the healthy ones share a wrapped line, so the lanes
// stay on screen. Owner: left.
import type { JSX } from "react";
import type { DesksState, LanesState, PanelProps } from "../../api/types";
import { Panel } from "../Panel";
import { oneLine } from "../right/format";
import { stateLine } from "../right/RightPanel";
import "./left.css";

export interface DeskRow {
  name: string;
  /** null: it can't be told */
  ok: boolean | null;
  /** the dot: "working", "waiting", "idle", "parked" or "bad" */
  state: string;
  text: string;
  /** the tab that shows it; null when no tab does */
  tab: string | null;
}

const TAB: Record<string, string> = { auth: "cmd", route: "cmd", decide: "cmd", watch: "mtr", browse: "mtr", learn: "lrn" };
/** A fleet can't work without these, so an empty slot is a problem. The others are optional. */
const NEEDED = ["route", "decide"];

/** The desks as `fleet desk-view` knows them, in its own order. */
export function desksFrom(view: NonNullable<DesksState["desks"]>, lanes: LanesState | null): DeskRow[] {
  const slotOf = new Map(Object.entries(lanes?.desks ?? {}).map(([slot, name]) => [name, slot]));
  return view.map((d) => {
    const tab = TAB[slotOf.get(d.name) ?? d.name.toLowerCase()] ?? null;
    const reason = oneLine(d.reason);
    if (d.healthy === false) return { name: d.name, ok: false, state: "bad", text: [d.state, reason].filter(Boolean).join(": "), tab };
    if (d.state !== "live") return { name: d.name, ok: d.healthy, state: "parked", text: d.healthy === null ? ["state unknown", reason].filter(Boolean).join(": ") : d.state, tab };
    const doing = d.activity === null || d.activity === "unknown" ? "running" : d.activity;
    const state = doing === "working" || doing === "waiting" ? doing : "idle";
    return { name: d.name, ok: d.healthy, state, text: doing + (d.unread > 0 ? `, ${d.unread} unread` : ""), tab };
  });
}

/** The desks as GET /lanes knows them, for a hub without /desks: which ones there are, and whether each one runs. */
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

export function Desks(p: { view: PanelProps<DesksState>; lanes: LanesState | null; onOpenTab(tab: string): void }): JSX.Element {
  const view = p.view.data?.desks ?? null;
  // Without an answer from desk-view (an older hub, a failed read, the first second) the lanes list still says who runs.
  const all = view ? desksFrom(view, p.lanes) : p.lanes ? desksOf(p.lanes) : [];
  const rows = [false, null, true].flatMap((ok) => all.filter((d) => d.ok === ok));
  const healthy = rows.filter((d) => d.ok);
  const full = rows.filter((d) => !d.ok);
  const desk = (d: DeskRow, className: string) => {
    const inside = (
      <>
        <span className="sess-dot" aria-hidden="true" />
        <span className="sess-name">{d.name}</span>
        <span className="sess-text">{d.text}</span>
      </>
    );
    const at = { className, "data-desk": d.name, "data-state": d.state, title: `${d.name}: ${d.text}` };
    if (!d.tab) return <div {...at}>{inside}</div>;
    return (
      <button type="button" {...at} aria-label={`Open ${d.name}, ${d.text}`} onClick={() => p.onOpenTab(d.tab!)}>
        {inside}
      </button>
    );
  };
  const known = view !== null || p.lanes !== null;
  return (
    <Panel
      label="Desks"
      count={known ? rows.length : null}
      cmd={view ? "fleet desk-view" : "fleet ls"}
      note={view ? stateLine(p.view, true, rows.length ? null : "No desks are running.") : !known ? "Loading desks..." : rows.length ? null : "No desks are running."}
    >
      {full.length > 0 && <ul className="left-list">{full.map((d) => <li key={d.name}>{desk(d, "sess-row desk-full")}</li>)}</ul>}
      {healthy.length > 0 && <ul className="left-list desk-line">{healthy.map((d) => <li key={d.name}>{desk(d, "desk-chip")}</li>)}</ul>}
    </Panel>
  );
}
