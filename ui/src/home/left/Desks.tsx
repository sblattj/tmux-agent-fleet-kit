// Left column, above the lanes: the fleet's desks, one row each, always in the same order, so a desk is found by its place
// (#989). A desk with a problem, or one that can't be told, shows the whole reason. Owner: left.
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
  unread: number;
  /** the tab that shows it; null when no tab does */
  tab: string | null;
}

const TAB: Record<string, string> = { auth: "cmd", route: "cmd", decide: "cmd", watch: "mtr", browse: "mtr", learn: "lrn" };
/** A fleet can't work without these, so an empty slot is a problem. The others are optional. */
const NEEDED = ["route", "decide"];
/** The order on screen; a desk that is not here comes after them, in the hub's order. */
const ORDER = ["route", "decide", "auth", "outbox", "inbox"];
const place = (slot: string): number => (ORDER.indexOf(slot) + ORDER.length + 1) % (ORDER.length + 1);

/** The desks as `fleet desk-view` knows them, in the fixed order. */
export function desksFrom(view: NonNullable<DesksState["desks"]>, lanes: LanesState | null): DeskRow[] {
  const slotOf = new Map(Object.entries(lanes?.desks ?? {}).map(([slot, name]) => [name, slot]));
  const slot = (d: { name: string }) => slotOf.get(d.name) ?? d.name.toLowerCase();
  return [...view].sort((a, b) => place(slot(a)) - place(slot(b))).map((d) => {
    const tab = TAB[slot(d)] ?? null;
    const unread = Math.max(0, d.unread || 0);
    const reason = oneLine(d.reason);
    if (d.healthy === false) return { name: d.name, ok: false, state: "bad", text: [d.state, reason].filter(Boolean).join(": "), unread, tab };
    if (d.state !== "live") return { name: d.name, ok: d.healthy, state: "parked", text: d.healthy === null ? ["state unknown", reason].filter(Boolean).join(": ") : d.state, unread, tab };
    const doing = d.activity === null || d.activity === "unknown" ? "running" : d.activity;
    const state = doing === "working" || doing === "waiting" ? doing : "idle";
    return { name: d.name, ok: d.healthy, state, text: doing, unread, tab };
  });
}

/** The desks as GET /lanes knows them, for a hub without /desks: which ones there are, and whether each one runs. */
export function desksOf(lanes: LanesState): DeskRow[] {
  const retired = new Set<string>(lanes.retired ?? []);
  return Object.entries(lanes.desks).sort((a, b) => place(a[0]) - place(b[0])).flatMap(([slot, name]): DeskRow[] => {
    if (retired.has(slot)) return [];
    const tab = TAB[slot] ?? null;
    const lane = name ? lanes.lanes.find((l) => l.name === name) : undefined;
    if (!name) return NEEDED.includes(slot) ? [{ name: slot.toUpperCase(), ok: false, state: "bad", text: "not running", unread: 0, tab }] : [];
    if (!lane || lane.status !== "live") return [{ name, ok: false, state: "bad", text: lane?.status === "parked" ? "parked" : "not running", unread: lane?.unread ?? 0, tab }];
    const state = lane.activity === "unknown" ? "idle" : lane.activity;
    return [{ name, ok: true, state, text: lane.activity === "unknown" ? "running" : lane.activity, unread: lane.unread, tab }];
  });
}

export function Desks(p: { view: PanelProps<DesksState>; lanes: LanesState | null; onOpenTab(tab: string): void }): JSX.Element {
  const view = p.view.data?.desks ?? null;
  // Without an answer from desk-view (an older hub, a failed read, the first second) the lanes list still says who runs.
  const rows = view ? desksFrom(view, p.lanes) : p.lanes ? desksOf(p.lanes) : [];
  const desk = (d: DeskRow) => {
    const all = d.unread > 0 ? `${d.text}, ${d.unread} unread` : d.text;
    const inside = (
      <>
        <span className="sess-dot" aria-hidden="true" />
        <span className="sess-name">{d.name}</span>
        <span className="sess-text">{d.text}</span>
        {d.unread > 0 && <span className="unread">{d.unread}</span>}
      </>
    );
    const at = { className: d.ok ? "sess-row desk-row" : "sess-row desk-row desk-full", "data-desk": d.name, "data-state": d.state, title: `${d.name}: ${all}` };
    if (!d.tab) return <div {...at}>{inside}</div>;
    return (
      <button type="button" {...at} aria-label={`Open ${d.name}, ${all}`} onClick={() => p.onOpenTab(d.tab!)}>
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
      {rows.length > 0 && <ul className="left-list">{rows.map((d) => <li key={d.name}>{desk(d)}</li>)}</ul>}
    </Panel>
  );
}
