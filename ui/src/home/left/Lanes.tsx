// Left column, under the desks: every lane, and only lanes, with a dot for its state, what it waits on, and a click
// that opens it (#989).
// Waiting lanes first, then working, idle and parked; a long tail of parked lanes folds behind its count. Owner: left.
import { useEffect, useId, useState, type JSX } from "react";
import type { CallsState, Lane, LanesState } from "../../api/types";
import { MiddleCut } from "../../shell/MiddleCut";
import { dotState, type DotState } from "../../shell/status";
import { Panel } from "../Panel";
import "./left.css";

/** Up to this many parked lanes are simply listed; more fold behind a button. */
const PARKED_SHOWN = 3;
const TICK_MS = 30_000;
const ORDER: DotState[] = ["waiting", "working", "idle", "parked"];

export interface LanesProps {
  lanes: LanesState | null;
  calls: CallsState | null;
  /** the lane open now */
  active?: string | null;
  onOpenLane(name: string): void;
  /** tests set the clock */
  now?: () => number;
}

/** "just now", "22m", "1h", "2d" since an ISO time; "" when there is no valid time. */
export function idleFor(at: string | null, now: number): string {
  const ms = at ? now - Date.parse(at) : NaN;
  if (Number.isNaN(ms)) return "";
  const m = Math.floor(ms / 60_000);
  if (m < 1) return "just now";
  if (m < 60) return `${m}m`;
  return m < 1440 ? `${Math.floor(m / 60)}h` : `${Math.floor(m / 1440)}d`;
}

interface Row {
  lane: Lane;
  state: DotState;
  text: string;
  asks: boolean;
}

/** An open call makes an idle lane a waiting one. A working or parked lane keeps its state and names the call. */
function toRow(lane: Lane, ids: string[], now: number): Row {
  const base = dotState(lane);
  const state = base === "idle" && ids.length ? "waiting" : base;
  const on = ids.length > 1 ? `${ids[0]} +${ids.length - 1}` : (ids[0] ?? "");
  const idle = lane.activity === "unknown" ? "state unknown" : `idle ${idleFor(lane.lastAt, now)}`.trim();
  const text = {
    waiting: on ? `waiting on you: ${on}` : "waiting on you",
    working: on ? `working, asked ${on}` : "working",
    idle,
    parked: (lane.status === "gone" ? "gone" : "parked") + (on ? `, waits on ${on}` : ""),
  }[state];
  return { lane, state, text, asks: ids.length > 0 };
}

export function Lanes(p: LanesProps): JSX.Element {
  const uid = useId();
  const [open, setOpen] = useState(false);
  // An unchanged poll does not render, so idle times need their own slow tick. It reads nothing from the hub.
  const [, tick] = useState(0);
  useEffect(() => {
    const t = setInterval(() => tick((n) => n + 1), TICK_MS);
    return () => clearInterval(t);
  }, []);

  const now = (p.now ?? Date.now)();
  const asks = new Map<string, string[]>();
  for (const c of p.calls?.calls ?? []) asks.set(c.from, [...(asks.get(c.from) ?? []), c.id]);
  const desks = new Set(Object.keys(p.lanes?.desks ?? {})); // by role, as App.buildTabs does
  const all = (p.lanes?.lanes ?? []).filter((l) => !desks.has(l.role)).map((l) => toRow(l, asks.get(l.name) ?? [], now));
  const rows = ORDER.flatMap((s) => all.filter((r) => r.state === s));
  const parked = rows.filter((r) => r.state === "parked");
  const kept = parked.length <= PARKED_SHOWN ? parked : parked.filter((r) => r.asks || r.lane.name === p.active);
  const folded = parked.filter((r) => !kept.includes(r));

  const item = (r: Row) => (
    <li key={r.lane.name}>
      <button
        type="button"
        className="sess-row"
        data-lane={r.lane.name}
        data-state={r.state}
        aria-label={`Open ${r.lane.name}, ${r.text}`}
        aria-current={p.active === r.lane.name ? "true" : undefined}
        title={`${r.lane.name}: ${r.text}`}
        onClick={() => p.onOpenLane(r.lane.name)}
      >
        <span className="sess-dot" aria-hidden="true" />
        <MiddleCut text={r.lane.name} />
        <span className="sess-text">{r.text}</span>
      </button>
    </li>
  );

  return (
    <Panel
      label="Lanes"
      count={p.lanes ? rows.length : null}
      cmd="fleet lane-view"
      className="left-lanes"
      note={!p.lanes ? "Loading lanes..." : rows.length === 0 ? "No lanes are running." : null}
    >
      <div className="left-scroll">
      <ul className="left-list">{rows.filter((r) => r.state !== "parked").concat(kept).map(item)}</ul>
      {folded.length > 0 && (
        <>
          <button
            type="button"
            className="sess-fold"
            aria-expanded={open}
            aria-controls={`${uid}-parked`}
            onClick={() => setOpen(!open)}
          >
            {folded.length} {kept.length ? "more parked" : "parked"}
          </button>
          <ul className="left-list sess-parked" id={`${uid}-parked`} hidden={!open}>
            {open && folded.map(item)}
          </ul>
        </>
      )}
      </div>
    </Panel>
  );
}
