// Every lane name here is made up.
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { Call, CallsState, Lane, LanesState } from "../../api/types";
import { TAIL } from "../../shell/MiddleCut";
import { Lanes, idleFor } from "./Lanes";

afterEach(cleanup);

const NOW = Date.parse("2026-12-01T12:00:00Z");
const lane = (name: string, over: Partial<Lane> = {}): Lane => ({
  name, role: "worker", cli: "claude", status: "live", activity: "working", unread: 0, pane: "%1", view: "chat",
  sessionId: null, dir: null, at: "2026-12-01T10:00:00Z", lastAt: "2026-12-01T11:38:00Z", ...over,
});
const lanes = (...l: Lane[]): LanesState =>
  ({ rev: "r", desks: { auth: null, route: null, decide: null, watch: null, browse: null, learn: null }, lanes: l });
const asks = (...pairs: [string, string][]): CallsState => ({
  rev: "r", decide: "DECIDE",
  calls: pairs.map(([id, from]) => ({ id, num: id.slice(1), from, at: "", question: "q?", options: [] }) as Call),
});
const show = (l: LanesState | null, c: CallsState | null = null, active: string | null = null) => {
  const opened: string[] = [];
  render(<Lanes lanes={l} calls={c} active={active} now={() => NOW} onOpenLane={(n) => opened.push(n)} />);
  return opened;
};
const rows = () => [...document.querySelectorAll<HTMLElement>(".sess-row")].map((r) => [r.dataset.lane, r.dataset.state]);
const parked = (n: number) => Array.from({ length: n }, (_, i) => lane(`old-${i}`, { status: "parked", activity: "unknown" }));

describe("Lanes", () => {
  test("all four states, waiting first and parked last, each with its words", () => {
    show(lanes(
      lane("demo-old", { status: "parked", activity: "unknown" }),
      lane("demo-writer", { activity: "idle" }),
      lane("demo-api"),
      lane("demo-qa", { activity: "waiting" }),
    ));
    expect(rows()).toEqual([["demo-qa", "waiting"], ["demo-api", "working"], ["demo-writer", "idle"], ["demo-old", "parked"]]);
    expect(screen.getByRole("heading", { name: "Lanes · 4" })).toBeTruthy();
    expect(screen.getByText("fleet lane-view")).toBeTruthy();
    for (const name of ["demo-qa, waiting on you", "demo-api, working", "demo-writer, idle 22m", "demo-old, parked"])
      expect(screen.getByRole("button", { name: `Open ${name}` })).toBeTruthy();
  });

  test("a long name keeps its end outside the part that is cut, and is still whole for a screen reader", () => {
    const long = "demo-seed-catalogue-cleanup-q1291";
    show(lanes(lane(long), lane("demo-api")));
    const parts = [...document.querySelectorAll(`[data-lane="${long}"] .sess-name > span`)].map((s) => s.textContent);
    expect(parts).toEqual([long.slice(0, -TAIL), "-q1291"]);
    expect(screen.getByRole("button", { name: `Open ${long}, working` })).toBeTruthy();
    expect(document.querySelector('[data-lane="demo-api"] .sess-name')!.children.length).toBe(0);
  });

  test("an idle lane with an open call waits on you and names the call", () => {
    show(lanes(lane("demo-qa", { activity: "idle" })), asks(["Q12", "demo-qa"], ["Q15", "demo-qa"], ["Q16", "other"]));
    expect(rows()).toEqual([["demo-qa", "waiting"]]);
    expect(screen.getByRole("button", { name: "Open demo-qa, waiting on you: Q12 +1" })).toBeTruthy();
  });

  test("a working lane with an open call stays working and names the call", () => {
    show(lanes(lane("demo-api")), asks(["Q12", "demo-api"]));
    expect(rows()).toEqual([["demo-api", "working"]]);
    expect(screen.getByRole("button", { name: "Open demo-api, working, asked Q12" })).toBeTruthy();
  });

  test("a gone lane says gone, and an unknown activity is not called idle for a time", () => {
    show(lanes(lane("demo-x", { status: "gone" }), lane("demo-y", { activity: "unknown" })));
    expect(screen.getByRole("button", { name: "Open demo-x, gone" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Open demo-y, state unknown" })).toBeTruthy();
  });

  test("many parked lanes fold behind a count and open on demand", () => {
    show(lanes(...parked(40), lane("demo-api")));
    expect(rows()).toEqual([["demo-api", "working"]]);
    const b = screen.getByRole("button", { name: "40 parked" });
    expect(b.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(b);
    expect(b.getAttribute("aria-expanded")).toBe("true");
    expect(rows().length).toBe(41);
    expect(rows()[0]).toEqual(["demo-api", "working"]);
  });

  test("a parked lane that waits on a call, and the open one, stay in view while the rest fold", () => {
    show(lanes(...parked(10)), asks(["Q12", "old-3"]), "old-5");
    expect(rows()).toEqual([["old-3", "parked"], ["old-5", "parked"]]);
    expect(screen.getByRole("button", { name: "Open old-3, parked, waits on Q12" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "8 more parked" })).toBeTruthy();
  });

  test("a click opens the lane, parked ones too; the open lane is marked", () => {
    const opened = show(lanes(lane("demo-api"), ...parked(1)), null, "demo-api");
    fireEvent.click(screen.getByRole("button", { name: "Open demo-api, working" }));
    fireEvent.click(screen.getByRole("button", { name: "Open old-0, parked" }));
    expect(opened).toEqual(["demo-api", "old-0"]);
    expect(screen.getByRole("button", { name: "Open demo-api, working" }).getAttribute("aria-current")).toBe("true");
  });

  test("a desk is not a lane, live or not", () => {
    show(lanes(lane("DECIDE", { role: "decide" }), lane("AUTH", { role: "auth", status: "gone" }), lane("demo-api")));
    expect(rows()).toEqual([["demo-api", "working"]]);
    expect(screen.getByRole("heading", { name: "Lanes · 1" })).toBeTruthy();
  });

  test("loading and empty each have one quiet line", () => {
    show(null);
    expect(screen.getByText("Loading lanes...")).toBeTruthy();
    cleanup();
    show(lanes());
    expect(screen.getByText("No lanes are running.")).toBeTruthy();
  });

  test("idleFor: minutes, hours, days; nothing without a valid past time", () => {
    const ago = (m: number) => idleFor(new Date(NOW - m * 60000).toISOString(), NOW);
    expect([ago(0), ago(22), ago(60), ago(150), ago(60 * 50)]).toEqual(["just now", "22m", "1h", "2h", "2d"]);
    expect([idleFor(null, NOW), idleFor("nope", NOW)]).toEqual(["", ""]);
  });
});
