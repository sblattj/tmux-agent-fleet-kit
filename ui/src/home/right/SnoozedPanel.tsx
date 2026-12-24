// The snoozed calls on the right (#1078), by the day they come back. While the mouse is over them a row that left stays in
// its place, greyed, so a second click never lands on the next call.
import { useState, type JSX } from "react";
import type { SnoozedCall } from "../../api/types";
import { OLD_HUB } from "../../calls/Snoozed";
import { callSummary } from "../item";
import { Panel } from "../Panel";
import { Tabled } from "../Tabled";
import { useSteady } from "../useSteady";

const day = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();

/** "Today", "Tomorrow, Dec 25", "Fri, Dec 26", or that it waits on something else. */
export function dayOf(r: SnoozedCall, now = new Date()): { key: number; title: string } {
  const at = r.kind === "time" && r.until ? new Date(r.until) : null;
  if (!at || Number.isNaN(at.getTime())) return { key: Infinity, title: r.kind === "event" ? "When something happens" : "No return time" };
  const away = Math.round((day(at) - day(now)) / 86_400_000);
  const date = at.toLocaleDateString("en", { month: "short", day: "numeric" });
  if (away <= 0) return { key: day(now), title: "Today" };
  return { key: day(at), title: away === 1 ? `Tomorrow, ${date}` : `${at.toLocaleDateString("en", { weekday: "short" })}, ${date}` };
}
const clock = (r: SnoozedCall): string =>
  r.kind === "time" && r.until ? new Date(r.until).toLocaleTimeString("en", { hour: "2-digit", minute: "2-digit", hour12: false }) : r.back;

export function SnoozedPanel(p: {
  /** the count; undefined on a hub that does not send it */
  count?: number;
  /** null: this hub can't list them */
  rows: SnoozedCall[] | null;
  filtered?: boolean;
  acted: number;
  onBack(r: SnoozedCall): void;
  onNewTime?(r: SnoozedCall): void;
}): JSX.Element | null {
  const [over, setOver] = useState(false);
  const sorted = [...(p.rows ?? [])].sort((a, b) => dayOf(a).key - dayOf(b).key || (a.until ?? "").localeCompare(b.until ?? ""));
  const { rows } = useSteady(
    sorted.map((r) => ({ id: r.id, group: dayOf(r).title, item: r })),
    over,
    p.acted,
  );
  if (p.count === undefined) return null;
  const old = !p.rows && p.count > 0;
  return (
    <Panel
      label="Snoozed"
      count={p.count || null}
      cmd="fleet table ls"
      className="right-snoozed"
      note={old ? OLD_HUB : rows.length ? null : p.filtered && p.count ? "No snoozed call fits this filter." : "Nothing is snoozed."}
    >
      <ul className="snz-list" onPointerEnter={(e) => e.pointerType !== "touch" && setOver(true)} onPointerLeave={() => setOver(false)}>
        {rows.flatMap(({ item: r, gone, group }, i) => [
          i === 0 || rows[i - 1]!.group !== group ? (
            <li key={"day " + group + i} className="snz-day">
              <h3>{group}</h3>
            </li>
          ) : null,
          <li key={r.id} className="snz-row" data-gone={gone || undefined} aria-label={`snoozed call ${r.id}`}>
            <div className="two-lines" title={r.question}>
              {callSummary(r)}
            </div>
            <Tabled words={r.tabled} />
            <div className="snz-foot">
              <b>{gone ? "no longer snoozed" : clock(r)}</b> <span className="wait-id">{r.id}</span>
              {r.canReturn ? (
                <>
                  <button type="button" className="btn-link" aria-disabled={gone || undefined} aria-label={`Bring back ${r.id}`} onClick={() => !gone && p.onBack(r)}>
                    Bring back
                  </button>
                  {p.onNewTime && r.kind === "time" && (
                    <button type="button" className="btn-link" aria-disabled={gone || undefined} aria-label={`New time for ${r.id}`} onClick={() => !gone && p.onNewTime!(r)}>
                      New time
                    </button>
                  )}
                </>
              ) : (
                <span className="muted">can't be brought back here</span>
              )}
            </div>
          </li>,
        ])}
      </ul>
    </Panel>
  );
}
