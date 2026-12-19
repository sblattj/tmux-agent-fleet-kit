// The right column: the four panels in every state, from made-up data (refs #989).
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import type { JSX } from "react";
import type { BurnState, BurnWindow, DecisionRow, DecisionsState, DraftRow, OutboxState, PanelProps, RelayRow, RelayState } from "../../api/types";
import { oneLine, recWord, sendText, shortDate, span, tokens } from "./format";
import { OLD_S } from "./RightPanel";
import { Decisions } from "./Decisions";
import { Drafts } from "./Drafts";
import { Tokens } from "./Tokens";
import { Wire } from "./Wire";

afterEach(cleanup);

const read = { rev: "r1", at: "2026-12-17T12:00:00Z", ageSec: 1, loading: false, stale: false, error: null };
const none = { data: null, error: null, unsupported: false, ageS: null };
const ok = <T,>(data: T): PanelProps<T> => ({ ...none, data, ageS: 1 });
const win = (total: number): BurnWindow => ({ in: 0, cacheWrite: 0, cacheRead: 0, out: 0, total });
const burn: BurnState = { ...read, h1: win(184_000), h24: win(2_900_000), d3: win(0), d7: null };
const outbox = (drafts: DraftRow[] | null): OutboxState => ({ ...read, drafts });
const recent = (decisions: DecisionRow[] | null): DecisionsState => ({ ...read, decisions });
const relay = (messages: RelayRow[] | null): RelayState => ({ ...read, messages });
const draft = (n: number, o: Partial<DraftRow> = {}): DraftRow => ({
  id: `demo-${n}`, number: String(n), topic: "Garden shed", chat: "Robin", line: `paint order ${n}`, rec: "ready: the human's send N", state: "verified", ...o,
});
const call = (n: number, o: Partial<DecisionRow> = {}): DecisionRow => ({
  id: `Q${n}`, at: "2026-12-17T12:00:00Z", pick: "a", kind: "pick", question: `Use the blue door ${n}?`, answer: "a", date: "2026-12-17", asker: "demo-docs", ...o,
});
const msg = (n: number, o: Partial<RelayRow> = {}): RelayRow => ({
  id: `m${n}`, at: "2026-12-17T12:00:00Z", dir: "in", peer: "demo-box", status: "delivered", line: `seed list ${n}`, from_lane: "ROUTE", to_lane: "demo-docs", ...o,
});
const many = <T,>(n: number, f: (i: number) => T) => Array.from({ length: n }, (_, i) => f(i + 1));
const noFill = () => {};

type Over = Partial<Pick<PanelProps<unknown>, "error" | "unsupported" | "ageS">>;
type On = "none" | "first read" | "empty" | "full" | "stale";
type Case = { title: string; verb: string; empty: string | null; seen: string; el: (on: On, over?: Over) => JSX.Element };

/** The props for each situation: no answer yet, the hub's first read still running, an empty list, rows. */
function given<T>(on: On, full: T, empty: T, unread: T, over: Over = {}): PanelProps<T> {
  if (on === "none") return { ...none, ...over };
  if (on === "first read") return { ...ok({ ...unread, loading: true }), ageS: null, ...over };
  return { ...ok(on === "empty" ? empty : on === "stale" ? { ...full, stale: true } : full), ...over };
}
const noBurn: BurnState = { ...read, h1: null, h24: null, d3: null, d7: null };
const CASES: Case[] = [
  { title: "Tokens", verb: "fleet burn", empty: null, seen: "184k", el: (on, o) => <Tokens {...given(on, burn, noBurn, noBurn, o)} /> },
  {
    title: "Drafts", verb: "fleet outbox ll", empty: "No drafts waiting", seen: "→ Robin: paint order 1",
    el: (on, o) => <Drafts {...given(on, outbox([draft(1)]), outbox([]), outbox(null), o)} onFill={noFill} />,
  },
  {
    title: "Decisions", verb: "fleet decisions recent", empty: "No answered calls yet", seen: "Use the blue door 1?",
    el: (on, o) => <Decisions {...given(on, recent([call(1)]), recent([]), recent(null), o)} />,
  },
  {
    title: "Wire", verb: "fleet relay messages", empty: "No messages with other fleets", seen: "seed list 1",
    el: (on, o) => <Wire {...given(on, relay([msg(1)]), relay([]), relay(null), o)} />,
  },
];

for (const c of CASES) {
  describe(`${c.title}: states`, () => {
    const region = () => screen.getByRole("region", { name: c.title });
    const line = () => region().querySelector(".panel-note")?.textContent ?? null;
    const seen = () => within(region()).queryByText(c.seen) !== null;

    test("data, with its real verb as the label and no state line", () => {
      render(c.el("full"));
      expect(within(region()).getByText(c.verb)).toBeTruthy();
      expect(seen()).toBe(true);
      expect(line()).toBeNull();
    });
    test("loading: before the first answer, and while the hub's first read runs", () => {
      for (const on of ["none", "first read"] as const) {
        render(c.el(on));
        expect(line()).toBe("Loading...");
        expect(within(region()).queryByRole("term")).toBeNull();
        cleanup();
      }
    });
    test("an older hub", () => {
      render(c.el("none", { unsupported: true }));
      expect(line()).toContain("hub is too old");
    });
    test("an error with no data", () => {
      render(c.el("none", { error: "the demo file is damaged" }));
      expect(line()).toBe("Can't read it: the demo file is damaged");
    });
    test("an error after a good read keeps the data and says how old it is", () => {
      render(c.el("full", { error: "no answer", ageS: 720 }));
      expect(seen()).toBe(true);
      expect(line()).toBe("Last read failed: no answer (as of 12m ago)");
    });
    test("old or stale data says its age, fresh data does not", () => {
      const r = render(c.el("full", { ageS: OLD_S - 1 }));
      expect(line()).toBeNull();
      r.rerender(c.el("full", { ageS: 7200 }));
      expect(line()).toBe("as of 2h ago");
      r.rerender(c.el("stale", { ageS: 120 }));
      expect(line()).toBe("as of 2m ago");
      expect(seen()).toBe(true);
    });
    if (c.empty)
      test("empty", () => {
        render(c.el("empty"));
        expect(line()).toBe(c.empty);
        expect(within(region()).queryByRole("list")).toBeNull();
      });
  });
}

describe("Tokens", () => {
  test("four tiles; null is unknown and 0 is 0", () => {
    render(<Tokens {...ok(burn)} />);
    expect(screen.getAllByRole("definition").map((d) => d.textContent)).toEqual(["184k", "2.9M", "0", "unknown"]);
    expect(screen.getAllByRole("term").map((d) => d.textContent)).toEqual(["1h", "24h", "3d", "7d"]);
  });
  test("windows that stay null after a good read are unknown, not loading", () => {
    render(<Tokens {...ok(noBurn)} />);
    expect(screen.getAllByRole("definition").map((d) => d.textContent)).toEqual(many(4, () => "unknown"));
  });
  test("never money", () => {
    const { container } = render(<Tokens {...ok(burn)} />);
    expect(container.textContent).not.toMatch(/[$€£]|usd|cost/i);
  });
});

describe("Drafts", () => {
  test("grouped by topic, one rec word each, the whole rec for a screen reader", () => {
    render(
      <Drafts
        {...ok(outbox([draft(1), draft(2, { topic: "Bike club", rec: "hold: the route moved" }), draft(3)]))}
        onFill={noFill}
      />,
    );
    expect(screen.getAllByRole("group").map((g) => g.getAttribute("aria-label"))).toEqual(["Garden shed", "Bike club"]);
    expect(within(screen.getByRole("group", { name: "Garden shed" })).getAllByRole("listitem")).toHaveLength(2);
    const hold = screen.getByTitle("hold: the route moved");
    expect(hold.firstChild!.textContent).toBe("hold");
    expect(hold.textContent).toBe("hold: the route moved");
    expect(screen.getByRole("heading", { level: 2 }).textContent).toBe("Drafts · 3");
  });
  test("a draft with no rec or topic shows no rec word", () => {
    render(<Drafts {...ok(outbox([draft(1, { rec: null, topic: null, chat: null })]))} onFill={noFill} />);
    expect(screen.getByRole("listitem").textContent).toBe("paint order 1");
  });
  test("a draft with no line or topic still shows", () => {
    render(<Drafts {...ok(outbox([draft(1, { line: "", topic: "" })]))} onFill={noFill} />);
    expect(screen.getByRole("group", { name: "No topic" }).textContent).toContain("→ Robin");
  });
  test("a click hands exactly send N to onFill", () => {
    const got: string[] = [];
    render(<Drafts {...ok(outbox([draft(1), draft(2, { number: "3b" })]))} onFill={(t) => got.push(t)} />);
    for (const b of screen.getAllByRole("button")) fireEvent.click(b);
    expect(got).toEqual(["send 1", "send 3b"]);
  });
  test("no live card, or a number that is not a card label: nothing to click", () => {
    for (const number of [null, "", "0", "3\nsend 4", "3 send 4", "3b\n", "three"]) {
      render(<Drafts {...ok(outbox([draft(1, { number })]))} onFill={noFill} />);
      expect(screen.queryByRole("button")).toBeNull();
      cleanup();
    }
  });
  test("nothing in the panel sends: every click and key on every element only fills", async () => {
    const real = globalThis.fetch;
    const net: unknown[] = [];
    const got: string[] = [];
    let submits = 0;
    const onSubmit = () => submits++;
    document.addEventListener("submit", onSubmit, true);
    globalThis.fetch = ((...a: unknown[]) => (net.push(a), Promise.reject(new Error("no network")))) as unknown as typeof fetch;
    try {
      const { container } = render(
        <Drafts {...ok(outbox(many(8, (i) => draft(i, { rec: i % 2 ? "send" : "ready: send it" }))))} onFill={(t) => got.push(t)} />,
      );
      fireEvent.click(screen.getByRole("button", { name: "Show all 8 drafts" }));
      for (const el of [...container.querySelectorAll("*")]) {
        if (el.classList.contains("right-more")) continue;
        fireEvent.click(el);
        fireEvent.doubleClick(el);
        for (const key of ["Enter", " ", "s", "y"]) {
          fireEvent.keyDown(el, { key, metaKey: key === "Enter" });
          fireEvent.keyUp(el, { key });
        }
      }
      await new Promise((r) => setTimeout(r, 0));
      expect(got).toEqual(many(8, (i) => `send ${i}`)); // the row texts only: one fill each, no line break
      expect(net).toEqual([]);
      expect(submits).toBe(0);
      for (const b of container.querySelectorAll("button")) expect(b.type).toBe("button");
      expect(container.querySelectorAll("form, a, input").length).toBe(0);
      for (const w of container.querySelectorAll("[title^='send'], [title^='ready']")) expect(w.closest("button, [tabindex], [role=button]")).toBeNull();
    } finally {
      globalThis.fetch = real;
      document.removeEventListener("submit", onSubmit, true);
    }
  });
});

describe("Decisions", () => {
  test("date, question on one line, the pick", () => {
    render(<Decisions {...ok(recent([call(1, { question: "Blue\n  door?" }), call(2, { pick: null, kind: "own", at: "" })]))} />);
    const rows = screen.getAllByRole("listitem");
    expect(rows[0]!.textContent).toBe("Dec 17Blue door?picked a");
    expect(rows[1]!.textContent).toBe("?Use the blue door 2?picked own");
  });
});

describe("Wire", () => {
  test("arrow, peer, line and state; missing fields read as unknown", () => {
    render(<Wire {...ok(relay([msg(1), msg(2, { dir: "out", status: "pending" }), msg(3, { id: null, peer: "", at: "", from_lane: null, line: "", status: "odd" })]))} />);
    expect(screen.getAllByRole("listitem").map((r) => r.textContent)).toEqual([
      "↓from demo-boxseed list 1✓delivered",
      "↑to demo-boxseed list 2pending",
      "↓from unknown(no text)odd",
    ]);
  });
});

describe("shared", () => {
  test("a long list is short until asked", () => {
    render(<Wire {...ok(relay(many(12, (i) => msg(i))))} />);
    expect(screen.getAllByRole("listitem")).toHaveLength(5);
    const more = screen.getByRole("button", { name: "Show all 12 messages" });
    expect(more.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(more);
    expect(screen.getAllByRole("listitem")).toHaveLength(12);
    fireEvent.click(screen.getByRole("button", { name: "Show fewer messages" }));
    expect(screen.getAllByRole("listitem")).toHaveLength(5);
  });
  test("untrusted text stays text", () => {
    const bad = '<img src=x onerror="alert(1)"><a href="javascript:1">x</a>';
    const { container } = render(
      <>
        <Wire {...ok(relay([msg(1, { line: bad, peer: bad })]))} />
        <Decisions {...ok(recent([call(1, { question: bad, pick: bad })]))} />
        <Drafts {...ok(outbox([draft(1, { line: bad, topic: bad, rec: bad })]))} onFill={noFill} />
      </>,
    );
    expect(container.querySelectorAll("img, a").length).toBe(0);
    expect(container.textContent).toContain(bad);
  });
  test("formats", () => {
    expect([0, 999, 1000, 15_100_000, 999_950, 123_456, 1_200_000_000].map(tokens)).toEqual(["0", "999", "1k", "15.1M", "1M", "123k", "1.2B"]);
    // a tile has room for about five characters, so nothing gets longer than that
    expect([999e12, 999.6e12, 1e15, Number.MAX_VALUE].map(tokens)).toEqual(["999T", "999T+", "999T+", "999T+"]);
    expect([null, undefined, -1, Number.NaN].map(tokens)).toEqual(["unknown", "unknown", "unknown", "unknown"]);
    expect([30, 720, 7200, 200_000].map(span)).toEqual(["1m", "12m", "2h", "2d"]);
    expect(oneLine("a\u202eb\n c\u0000")).toBe("ab c");
    expect(recWord("wait: for the desk")).toBe("wait");
    expect(sendText("3b2")).toBe("send 3b2");
    expect(shortDate("nope")).toBe("?");
  });
});
