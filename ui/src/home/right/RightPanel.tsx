// What the four panels on the right share: the panel frame with one muted line for every state that is not plain
// data (loading, empty, old, failed, an older hub), and a short list that opens in full.
import { useState, type JSX, type ReactNode } from "react";
import type { PanelProps, PanelState } from "../../api/types";
import { Panel } from "../Panel";
import { oneLine, span } from "./format";
import "./right.css";

/** Data older than this says so; younger data only does when the hub calls it stale. */
export const OLD_S = 300;

/** The muted line under the rows, or null when there is nothing to say. `has` is whether there is data to show. */
export function stateLine(p: PanelProps<PanelState>, has: boolean, empty: string | null): string | null {
  if (p.unsupported) return "This hub is too old to show this. Update the kit and restart fleet ui.";
  const why = p.error === null ? "" : oneLine(p.error) || "no answer";
  if (!has) return why ? `Can't read it: ${why}` : "Loading...";
  const old = p.ageS !== null && (p.ageS >= OLD_S || p.data?.stale) ? `as of ${span(p.ageS)} ago` : "";
  if (why) return `Last read failed: ${why}${old && ` (${old})`}`;
  return [empty, old].filter(Boolean).join(", ") || null;
}

export function RightPanel(p: {
  label: string;
  cmd: string;
  state: PanelProps<PanelState>;
  has: boolean;
  count?: number;
  /** the line for a list with no rows; null when there are rows */
  empty?: string | null;
  children: ReactNode;
}): JSX.Element {
  const show = p.has && !p.state.unsupported;
  return (
    <Panel label={p.label} cmd={p.cmd} count={show && p.count ? p.count : null} note={stateLine(p.state, p.has, p.empty ?? null)}>
      {show && !p.empty ? p.children : null}
    </Panel>
  );
}

/** The first `first` rows, and a button that opens the rest. */
export function useShort<T>(rows: readonly T[], first: number, what: string): { rows: readonly T[]; more: JSX.Element | null } {
  const [open, setOpen] = useState(false);
  if (rows.length <= first) return { rows, more: null };
  return {
    rows: open ? rows : rows.slice(0, first),
    more: (
      <button
        type="button"
        className="right-more"
        aria-expanded={open}
        aria-label={open ? `Show fewer ${what}` : `Show all ${rows.length} ${what}`}
        onClick={() => setOpen(!open)}
      >
        {open ? "Show fewer" : `Show all ${rows.length}`}
      </button>
    ),
  };
}
