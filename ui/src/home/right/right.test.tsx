// The right column: the four panels in every state, from made-up data (refs #989).
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import type { JSX } from "react";
import type { BurnState, BurnWindow, DraftRow, OutboxState, PanelProps, RelayRow, RelayState } from "../../api/types";
import { oneLine, recWord, sendText, shortDate, span, tokens } from "./format";
import { OLD_S } from "./RightPanel";
import { Drafts } from "./Drafts";
import { Tokens } from "./Tokens";
import { Wire, repeated } from "./Wire";

afterEach(cleanup);

const read = { rev: "r1", at: "2026-12-17T12:00:00Z", ageSec: 1, loading: false, stale: false, error: null };
const none = { data: null, error: null, unsupported: false, ageS: null };
const ok = <T,>(data: T): PanelProps<T> => ({ ...none, data, ageS: 1 });
const win = (total: number): BurnWindow => ({ in: 0, cacheWrite: 0, cacheRead: 0, out: 0, total });
const burn: BurnState = { ...read, h1: win(184_000), h24: win(2_900_000), d3: win(0), d7: null };
const outbox = (drafts: DraftRow[] | null): OutboxState => ({ ...read, drafts });
const relay = (messages: RelayRow[] | null): RelayState => ({ ...read, messages });
const draft = (n: number, o: Partial<DraftRow> = {}): DraftRow => ({
  id: `demo-${n}`, number: String(n), topic: "Garden shed", chat: "Robin", line: `paint order ${n}`, rec: "ready: the human's send N", state: "verified", ...o,
});
const msg = (n: number, o: Partial<RelayRow> = {}): RelayRow => ({
  id: `m${n}`, at: "2026-12-17T12:00:00Z", dir: "in", peer: "demo-box", status: "delivered", line: `seed list ${n}`, from_lane: "ROUTE", to_lane: "demo-docs", ...o,
});
const many = <T,>(n: number, f: (i: number) => T) => Array.from({ length: n }, (_, i) => f(i + 1));
const noOpen = () => {};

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
    title: "Drafts", verb: "fleet outbox ll", empty: "No drafts waiting", seen: "Garden shed",
    el: (on, o) => <Drafts {...given(on, outbox([draft(1)]), outbox([]), outbox(null), o)} onOpen={noOpen} />,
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
  test("#1054: snoozed drafts are only counted, also when nothing else waits", () => {
    const { rerender } = render(<Drafts {...ok({ ...outbox([draft(1)]), snoozed: 2 })} onOpen={noOpen} />);
    expect(screen.getByText("2 snoozed")).toBeTruthy();
    rerender(<Drafts {...ok({ ...outbox([]), snoozed: 1 })} onOpen={noOpen} />);
    expect(screen.getByText("No drafts waiting, 1 snoozed")).toBeTruthy();
    rerender(<Drafts {...ok({ ...outbox([draft(1)]), snoozed: 0 })} onOpen={noOpen} />);
    expect(screen.queryByText(/snoozed/)).toBeNull();
  });

  test("topic, then the words and who it is for; drafts about one thing stay together", () => {
    render(
      <Drafts
        {...ok(outbox([draft(1), draft(2, { topic: "Bike club", rec: "hold: the route moved" }), draft(3)]))}
        onOpen={noOpen}
      />,
    );
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
      "1Garden shed → Robin: paint order 1", "3Garden shed → Robin: paint order 3", "2Bike club → Robin: paint order 2",
    ]);
    const hold = screen.getByTitle("hold: the route moved");
    expect(hold.firstChild!.textContent).toBe("hold");
    expect(hold.textContent).toBe("hold: the route moved");
    expect(screen.getByRole("heading", { level: 2 }).textContent).toBe("Drafts · 3");
  });
  test("a draft with no rec, topic, words or chat shows what there is", () => {
    const row = (o: Partial<DraftRow>) => {
      render(<Drafts {...ok(outbox([draft(1, o)]))} onOpen={noOpen} />);
      const text = screen.getByRole("listitem").textContent;
      cleanup();
      return text;
    };
    expect(row({ rec: null, topic: null, chat: null })).toBe("1paint order 1");
    expect(row({ rec: null, line: "" })).toBe("1Garden shed → Robin");
    expect(row({ rec: null, line: "", topic: "", chat: null })).toBe("1demo-1");
    expect(row({ rec: null, number: null, line: "" })).toBe("Garden shed → Robin"); // no number, so no send N
  });
  test("the number in front of a title is the hub's own for that draft, whatever its place, also after the list changes", () => {
    const el = (rows: DraftRow[]) => <Drafts {...ok(outbox(rows))} onOpen={noOpen} />;
    const shown = () => Object.fromEntries([...document.querySelectorAll<HTMLElement>(".right-draft")].map((r) => [r.dataset.item, r.querySelector(".right-num")?.textContent ?? null]));
    const [a, b, c, d] = [draft(1, { number: "7" }), draft(2, { number: "3b", topic: "Bike club" }), draft(3, { number: null }), draft(4, { number: "12", topic: "Pond" })] as const;
    const r = render(el([a, b, c, d]));
    expect(shown()).toEqual({ "draft:demo-1": "7", "draft:demo-2": "3b", "draft:demo-3": null, "draft:demo-4": "12" });
    r.rerender(el([d, c, { ...b, number: "3b2" }])); // one gone, the others moved, one with a new card
    expect(shown()).toEqual({ "draft:demo-4": "12", "draft:demo-3": null, "draft:demo-2": "3b2" });
    expect(sendText("3b2")).toBe("send 3b2");
    r.rerender(el([{ ...b, number: "not one" }])); // nothing the human could type
    expect(shown()).toEqual({ "draft:demo-2": null });
  });
  test("a draft without a number says why on hover; one with a number does not", () => {
    const why = (o: Partial<DraftRow>) => {
      render(<Drafts {...ok(outbox([draft(1, o)]))} onOpen={noOpen} />);
      const title = screen.getByRole("button").getAttribute("title");
      cleanup();
      return title;
    };
    expect(why({ number: "5b" })).toBeNull();
    expect(why({ number: null, rec: "hold: waits on DECIDE's card number" })).toBe(`No number to type after "send" yet: waits on DECIDE's card number`);
    for (const rec of [null, "ready: the human's send N"])
      expect(why({ number: null, rec })).toBe('No number to type after "send" yet: DECIDE has not shown a card for this text');
  });
  test("a copy draft goes out by hand: its hover says what to do, and the list does not ask for send N", () => {
    const copy = draft(1, { number: "5c", rec: "copy: the human pastes it, then sent 5 in DECIDE" });
    const r = render(<Drafts {...ok(outbox([copy]))} onOpen={noOpen} />);
    expect(screen.getByRole("button").getAttribute("title")).toBe('Copy it, then paste it into a message to send it. Then type "sent 5c" in DECIDE.');
    expect(screen.getByText("copy").textContent).toBe("copy"); // and nothing about a card, not even for a screen reader
    expect(document.querySelector(".right-hint")).toBeNull();
    r.rerender(<Drafts {...ok(outbox([copy, draft(2, { number: "6", rec: "ready: the human's send N" })]))} onOpen={noOpen} />);
    expect(document.querySelector(".right-hint")?.textContent).toBe("type send N in DECIDE's own terminal to send");
  });
  test("a copy draft without a number says where to paste it, never that it waits for a card", () => {
    const words = (o: Partial<DraftRow>) => {
      const { container } = render(<Drafts {...ok(outbox([draft(1, { number: null, rec: "copy: waits on DECIDE's card", ...o })]))} onOpen={noOpen} />);
      const said = container.querySelector("button")!.getAttribute("title");
      expect(container.innerHTML).not.toContain("waits on");
      cleanup();
      return said;
    };
    expect(words({ app: "email", flags: ["copied"] })).toBe("Copied. Paste it into an email to send it.");
    expect(words({ app: "outlook", flags: [] })).toBe("Copy it, then paste it into an email to send it.");
    expect(words({ app: "teams", flags: ["copied"] })).toBe("Copied. Paste it into a Teams chat to send it.");
    expect(words({ app: "messages" })).toBe("Copy it, then paste it into a text message to send it.");
    expect(words({ app: null })).toBe("Copy it, then paste it into a message to send it.");
  });
  test("a click opens the draft, with or without a live card", () => {
    const got: string[] = [];
    render(<Drafts {...ok(outbox([draft(1), draft(2, { number: null })]))} onOpen={(k) => got.push(k)} />);
    for (const b of screen.getAllByRole("button")) fireEvent.click(b);
    expect(got).toEqual(["draft:demo-1", "draft:demo-2"]);
  });
  test("nothing in the panel sends: every click and key on every element only opens", async () => {
    const real = globalThis.fetch;
    const net: unknown[] = [];
    const got: string[] = [];
    let submits = 0;
    const onSubmit = () => submits++;
    document.addEventListener("submit", onSubmit, true);
    globalThis.fetch = ((...a: unknown[]) => (net.push(a), Promise.reject(new Error("no network")))) as unknown as typeof fetch;
    try {
      const { container } = render(
        <Drafts {...ok(outbox(many(8, (i) => draft(i, { rec: i % 2 ? "send" : "ready: send it" }))))} onOpen={(k) => got.push(k)} />,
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
      expect(got).toEqual(expect.arrayContaining(many(8, (i) => `draft:demo-${i}`)));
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

describe("Wire", () => {
  test("a word that two or more rows start with is left out of the rows and kept for hover; a word of one row stays", () => {
    const lines = ["PEER-NOTE: seeds are in", "PEER-NOTE: the pump is fixed", "POND-PLAN: a first try", "PLAIN words"];
    expect([...repeated(lines)]).toHaveLength(1);
    render(<Wire {...ok(relay(lines.map((line, i) => msg(i, { line }))))} />);
    const rows = screen.getAllByRole("listitem");
    expect(rows.map((r) => /PEER-NOTE/.test(r.textContent!))).toEqual([false, false, false, false]);
    expect(rows[0]!.textContent).toContain("seeds are in");
    expect(rows[2]!.textContent).toContain("POND-PLAN: a first try");
    expect(rows[0]!.querySelector('[title*="PEER-NOTE: seeds are in"]') ?? rows[0]!.closest('[title*="PEER-NOTE: seeds are in"]')).toBeTruthy();
  });
  test("a refused row says what was refused in plain words; the code and the reason are on hover", () => {
    const id = "0f1e2d3c4b5a69788796a5b4c3d2e1f0";
    const why = "INBOX is not on fleet demo-home's allowlist for fleet demo-box";
    const of = (line: string, o: Partial<RelayRow> = {}) => {
      render(<Wire {...ok(relay([msg(1, { status: "refused", detail: why, line, ...o })]))} />);
      const li = screen.getByRole("listitem");
      const got = [li.querySelector(".grow")!.textContent, li.querySelector(".grow")!.getAttribute("title")!];
      expect(li.textContent).not.toContain(id);
      cleanup();
      return got as [string, string];
    };
    const line = `CAL-EVENT ${id} cal-events.jsonl from demo-box: 9 records (8 upsert, 1 cancel)`;
    const [words, hover] = of(line);
    expect(words).toBe("9 calendar events");
    expect(hover).toContain(line);
    expect(hover).toContain(`refused: ${why}`);
    expect(of(`CAL-EVENT ${id} cal-events.jsonl from demo-box: 1 records (1 upsert, 0 cancel)`)[0]).toBe("1 calendar event");
    for (const bare of [id, `SEED-FILE ${id}`, ""]) expect(of(bare)[0]).toBe("no details recorded");
    expect(of(`the seed list ${id} is too long`)[0]).toBe("the seed list is too long");
    expect(of(why)).toEqual([why, expect.not.stringContaining("refused:") as never]); // an old record has only the reason
  });
  test("refused is grey, like the other states that need nothing from you", () => {
    render(<Wire {...ok(relay([msg(1, { status: "refused" })]))} />);
    expect(screen.getByText("refused").className).toBe("right-dim");
  });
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
        <Drafts {...ok(outbox([draft(1, { line: bad, topic: bad, rec: bad })]))} onOpen={noOpen} />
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
