// The rules and the small parts of the side list (#1078): what one click or a batch may answer, rows that stand still, the
// batch review, the bar at the foot, the snooze window. Every name, question and number here is made up.
import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { AnswerEntry, Call, CallFacts, SnoozedCall } from "../api/types";
import { BottomBar, NO_WAIT } from "./BottomBar";
import { areaName, cantUndo, matches, NO_FILTER, oneClick, sections, splitBatch } from "./callFacts";
import { askBatch, Batch } from "./centre/Batch";
import { wordsFor } from "./centre/DecideComposer";
import { changeWords, entryLine } from "./entryWords";
import { useKeys } from "./Keys";
import { byTime } from "./left/Decisions";
import { dayOf, SnoozedPanel } from "./right/SnoozedPanel";
import { SnoozeDialog } from "./SnoozeDialog";
import { useSteady } from "./useSteady";

afterEach(cleanup);

const facts = (over: Partial<CallFacts> = {}): CallFacts => ({
  now: null, alone: null, send: false, posts: [], unchecked: [], lanes: [], askerRec: "b", deskRec: null, deskWhy: null, joinedWith: [], ...over,
});
const call = (n: number, over: Partial<Call> = {}, f: Partial<CallFacts> = {}): Call => ({
  id: `Q${n}`, num: String(n), from: "demo-docs", at: "2026-11-30T19:10:00Z", question: `Ship page ${n} now?`, topic: "garden-shop",
  options: [
    { letter: "a", text: "wait", rec: false, downside: null },
    { letter: "b", text: "yes, today", rec: true, downside: null },
  ],
  stale: false, ageText: "", allow: ["pick", "snooze"], version: `v${n}`, facts: facts(f), ...over,
});
const entry = (over: Partial<AnswerEntry> = {}): AnswerEntry => ({
  id: "e1", state: "waiting", typed: "1b", leavesIn: 8, at: 0, stateAt: null, ago: 1, reason: null, unrecorded: false,
  items: [{ id: "Q1", letter: "b", text: null, says: "yes, today", version: "v1", summary: "Ship page 1 now?", recorded: null }], ...over,
});

describe("one click and a batch", () => {
  const cases: [string, Call, boolean, boolean][] = [
    ["a plain call", call(1), true, true],
    ["an urgent call with a plain pick", call(1, {}, { now: "marked urgent by its asker", alone: "needs a look of its own now" }), true, false],
    ["an urgent call that can post", call(1, {}, { now: "marked urgent by its asker", alone: "can post outside the fleet", posts: ["b"] }), false, false],
    ["a call that can post", call(1, {}, { alone: "can post outside the fleet", posts: ["b"] }), false, false],
    ["a call with unchecked claims", call(1, {}, { alone: "has claims nobody checked", unchecked: ["b"] }), false, false],
    ["a call out of date", call(1, { stale: true }, { alone: "is out of date" }), false, false],
    ["a call with two picks", call(1, {}, { alone: "has two different picks", deskRec: "a" }), false, false],
    ["a draft", call(1, {}, { alone: "sends a draft, which only send NUMBER in DECIDE does", send: true }), false, false],
    ["a call without a version", call(1, { version: undefined }), false, false],
    ["a call that can't be picked", call(1, { allow: ["snooze"] }), false, false],
    ["an older hub's call", call(1, { facts: undefined }), true, true],
    ["an older hub's call out of date", call(1, { facts: undefined, stale: true }), false, false],
  ];
  for (const [name, c, one, many] of cases)
    test(name, () => expect([oneClick(c) !== null, splitBatch(["Q1"], [c]).go.length === 1]).toEqual([one, many]));

  test("a batch leaves out, with the reason, what changed, closed or is answered by another one of it", () => {
    const calls = [call(1, {}, { joinedWith: ["Q2"] }), call(2, {}, { joinedWith: ["Q1"] }), call(3, { version: "new" })];
    const ids = ["Q1", "Q2", "Q3", "Q4"];
    const seen = new Map(ids.map((id) => [id, { version: "v" + id.slice(1), title: id }]));
    const { go, out } = splitBatch(ids, calls, seen);
    expect(go.map((g) => g.call.id + g.pick.letter)).toEqual(["Q1b"]);
    expect(out.map((o) => `${o.id} ${o.why}`)).toEqual(["Q2 is answered together with Q1", "Q3 changed while this was open", "Q4 is no longer open"]);
  });

  test("only an option that posts is marked as one that can't be undone", () => {
    const c = call(1, {}, { posts: ["b"] });
    expect([cantUndo(c, "a"), cantUndo(c, "b")]).toEqual([false, true]);
  });
});

test("sections: what needs an answer now on top, then the areas by the alphabet, calls without one last", () => {
  const list = [call(1, { topic: undefined }), call(2, { topic: "zoo" }), call(3), call(4, { topic: "zoo" }, { now: "a sign-in waits on it" })];
  expect(sections(list).map((s) => [s.title, s.calls.map((c) => c.id)])).toEqual([
    ["Needs you now", ["Q4"]], ["Garden shop", ["Q3"]], ["Zoo", ["Q2"]], ["Other", ["Q1"]],
  ]);
  expect(areaName("garden_shop")).toBe("Garden shop");
});

test("the filter: words in any place, one area, and each kind", () => {
  const soon = new Date(Date.now() + 3_600_000).toISOString();
  const week = new Date(Date.now() + 7 * 86_400_000).toISOString();
  const f = (over: object) => ({ ...NO_FILTER, ...over });
  expect(matches(call(1), f({ q: "page garden" }))).toBe(true);
  expect(matches(call(1), f({ q: "page zoo" }))).toBe(false);
  expect(matches(call(1), f({ area: "zoo" }))).toBe(false);
  expect([matches(call(1, { dueAt: soon }), f({ kind: "due" })), matches(call(1, { dueAt: week }), f({ kind: "due" }))]).toEqual([true, false]);
  expect([matches(call(1, {}, { alone: "has two different picks" }), f({ kind: "look" })), matches(call(1), f({ kind: "look" }))]).toEqual([true, false]);
  expect([matches(call(1, {}, { lanes: ["demo-api"] }), f({ kind: "waits" })), matches(call(1), f({ kind: "waits" }))]).toEqual([true, false]);
});

test("a due time says the hour today, the weekday this week, and the date after that", () => {
  const now = new Date(2026, 11, 2, 10, 0);
  const at = (d: number, h: number) => new Date(2026, 11, d, h, 30).toISOString();
  expect(byTime(at(2, 14), now)).toBe("by 14:30");
  expect(byTime(at(4, 9), now)).toMatch(/^by Fri 09:30$/);
  expect(byTime(at(9, 10), now)).toMatch(/9/); // the same weekday a week later
  expect(byTime(at(9, 10), now)).not.toContain("Wed");
});

test("rows stand still while frozen: one that left stays greyed, a new one waits, and an act draws the list anew", () => {
  const at = (...ids: string[]) => ids.map((id) => ({ id, group: "g", item: id }));
  const h = renderHook((p: { live: ReturnType<typeof at>; over: boolean; acted: number }) => useSteady(p.live, p.over, p.acted), { initialProps: { live: at("1", "2"), over: false, acted: 0 } });
  const seen = () => [h.result.current.rows.map((r) => r.id + (r.gone ? " gone" : "")), h.result.current.news.map((n) => n.id)];
  h.rerender({ live: at("0", "2"), over: true, acted: 0 });
  expect(seen()).toEqual([["1 gone", "2"], ["0"]]);
  h.rerender({ live: at("0", "2"), over: true, acted: 1 });
  expect(seen()).toEqual([["0", "2"], []]);
  h.rerender({ live: at("0"), over: false, acted: 1 });
  expect(seen()).toEqual([["0"], []]);
});

describe("the batch review", () => {
  const setup = (calls: Call[], onAnswer: (go: { call: Call; letter: string }[]) => Promise<unknown> = async () => {}) => {
    const sent: string[][] = [];
    const ask = askBatch("Take the recs", calls.map((c) => c.id), calls);
    const el = (now: Call[]) => (
      <Batch ask={ask} calls={now} onAnswer={(go) => (sent.push(go.map((g) => g.call.id + g.letter + " " + g.call.version)), onAnswer(go))} onClose={() => {}} onOpen={() => {}} />
    );
    const r = render(el(calls));
    return { sent, show: (now: Call[]) => r.rerender(el(now)) };
  };
  const go = () => screen.getByRole("button", { name: /^(Answer \d+|Sending)/ }) as HTMLButtonElement;
  const ready = () => act(() => Bun.sleep(620));

  test("the Enter that opened it sends nothing; later one press sends once, only what is ticked", async () => {
    const t = setup([call(1), call(2), call(3, {}, { alone: "can post outside the fleet", posts: ["b"] })]);
    expect(screen.getByText("can post outside the fleet")).toBeTruthy();
    fireEvent.click(go());
    expect(t.sent).toEqual([]);
    await ready();
    fireEvent.click(screen.getAllByRole("checkbox")[1]!);
    expect(go().textContent).toBe("Answer 1");
    fireEvent.click(go());
    fireEvent.click(go());
    expect(t.sent).toEqual([["Q1b v1"]]);
  });

  test("each pick shows its downside, as the open call does", () => {
    const c = call(1);
    setup([{ ...c, options: c.options.map((o) => ({ ...o, downside: `${o.text} costs a day` })) }, call(2)]);
    expect(screen.getAllByText(/^Downside: /).map((e) => e.textContent)).toEqual(["Downside: yes, today costs a day"]);
  });

  test("a call that changes or closes while it is open stays in its place, unticked, and is not sent", async () => {
    const t = setup([call(1), call(2), call(3)]);
    t.show([call(1, { version: "v1x" }), call(3)]);
    expect(screen.getAllByRole("checkbox").map((c) => (c as HTMLInputElement).checked)).toEqual([false, false, true]);
    expect(screen.getByText("Left out: it changed while this was open")).toBeTruthy();
    expect(screen.getByText("Left out: it is no longer open")).toBeTruthy();
    await ready();
    fireEvent.click(go());
    expect(t.sent).toEqual([["Q3b v3"]]);
  });

  test("no reply from the hub: it claims nothing and can't be sent a second time", async () => {
    const t = setup([call(1)], () => Promise.reject(new TypeError("Failed to fetch")));
    await ready();
    fireEvent.click(go());
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("may or may not be on their way"));
    fireEvent.click(go());
    expect([go().disabled, t.sent.length]).toEqual([true, 1]);
  });
});

describe("the bar at the foot", () => {
  const bar = (over: Partial<Parameters<typeof BottomBar>[0]> = {}) => {
    const undone: string[] = [];
    render(<BottomBar entry={null} leavesAt={null} more={0} local={null} noWait={false} trouble={null} onUndo={(id) => undone.push(id)} onChange={() => {}} {...over} />);
    return undone;
  };
  const undo = () => screen.queryByRole("button", { name: /^Undo/ });

  test("an answer that waits counts down and can be taken back", () => {
    const undone = bar({ entry: entry(), leavesAt: performance.now() + 7500 });
    expect(screen.getByRole("status").textContent).toBe("Q1, b: yes, today. Goes to DECIDE");
    expect(document.querySelector(".countdown")!.textContent).toBe("in 8 s");
    fireEvent.click(undo()!);
    expect(undone).toEqual(["e1"]);
  });
  for (const state of ["sending", "typed", "recorded", "unsure", "not-sent"] as const)
    test(`${state}: no Undo is offered`, () => {
      bar({ entry: entry({ state, leavesIn: null }) });
      expect(undo()).toBeNull();
      expect(screen.queryByRole("button", { name: "Change it" }) !== null).toBe(state === "typed" || state === "recorded");
    });
  test("a hub without the wait says so in one line", () => {
    bar({ noWait: true });
    expect(screen.getByText(NO_WAIT)).toBeTruthy();
  });
});

test("the words on an answer never call one recorded that is not", () => {
  expect(entryLine(entry({ state: "typed" }))).toContain("DECIDE has it");
  expect(entryLine(entry({ state: "typed", unrecorded: true }))).toContain("has not recorded it yet");
  expect(entryLine(entry({ state: "unsure", reason: "The hub restarted." }))).toContain("may not have arrived");
  expect(entryLine(entry({ state: "undone" }))).toStartWith("Undone, nothing was sent");
  expect(changeWords({ id: "Q1", letter: "b" })).toBe("Q1: change my answer from b to ");
});

test("own words are an answer to the open call only when they name no other one", () => {
  expect(wordsFor("Q12", "not before Friday")).toBe("not before Friday");
  expect(wordsFor("Q12", "Q12: not before Friday")).toBe("not before Friday");
  expect(wordsFor("Q12", "12: no")).toBe("no");
  for (const own of ["2 days is too long", "snooze it, we wait for the review", "a"]) expect(wordsFor("Q12", own)).toBe(own);
  for (const other of ["Q13: no", "13a", "Q12:", "send 4", "draft x: shorter", "  ", "13a 14b", "Q13a, 14b", "12a 13b", "snooze Q12 2d", "ll"]) expect(wordsFor("Q12", other)).toBeNull();
});

describe("snoozed calls", () => {
  const row = (n: number, over: Partial<SnoozedCall> = {}): SnoozedCall => ({
    id: `Q${n}`, question: `Paint fence ${n}?`, summary: null, from: "demo", topic: "zoo", kind: "time", until: new Date(2026, 11, n, 9, 0).toISOString(), back: "", token: "t" + n, canReturn: true, ...over,
  });
  test("they stand under the day they come back; one that waits on something else stands last", () => {
    const now = new Date(2026, 11, 2, 10, 0);
    expect([1, 2, 3, 4].map((n) => dayOf(row(n), now).title)).toEqual(["Today", "Today", "Tomorrow, Dec 3", "Fri, Dec 4"]);
    expect(dayOf(row(5, { kind: "event", until: null }), now)).toEqual({ key: Infinity, title: "When something happens" });
  });
  test("what was written while a call waited stands under it; a plain snooze or an older hub adds nothing", () => {
    const tabled = { reason: "Wait for the prices", note: "", next: "Read the list", files: [], notes: [{ at: "", by: "DECIDE", text: "Got cheaper" }] };
    render(<SnoozedPanel count={3} rows={[row(20, { tabled }), row(21, { tabled: null }), row(22)]} acted={0} onBack={() => {}} />);
    expect([...document.querySelectorAll(".tabled")].map((e) => [...e.children].map((d) => d.textContent))).toEqual([
      ["Why it waited: Wait for the prices", "Next step: Read the list", "Note by DECIDE: Got cheaper"],
    ]);
  });
  test("under the mouse a row that left stays in its place and its buttons do nothing", () => {
    const back: string[] = [];
    const el = (rows: SnoozedCall[], acted = 0) => <SnoozedPanel count={rows.length} rows={rows} acted={acted} onBack={(r) => back.push(r.id)} onNewTime={() => {}} />;
    const r = render(el([row(20), row(21)]));
    fireEvent.pointerEnter(document.querySelector(".snz-list")!, { pointerType: "mouse" });
    r.rerender(el([row(21)]));
    fireEvent.click(document.querySelectorAll('button[aria-label^="Bring back"]')[0]!);
    expect([back, document.querySelectorAll(".snz-row").length]).toEqual([[], 2]);
    fireEvent.click(document.querySelectorAll('button[aria-label^="Bring back"]')[1]!);
    expect(back).toEqual(["Q21"]);
  });
  test("an older hub that can't list them says so in one line, and one that sends no count shows nothing", () => {
    const r = render(<SnoozedPanel count={3} rows={null} acted={0} onBack={() => {}} />);
    expect(document.querySelectorAll(".panel-note").length).toBe(1);
    r.rerender(<SnoozedPanel rows={null} acted={0} onBack={() => {}} />);
    expect(document.querySelector(".panel")).toBeNull();
  });
  test("the window: a number takes that time, typed digits do not, and a refusal stays on screen", async () => {
    const ran: [string[], string][] = [];
    let no: string | null = "That time has passed.";
    let closed = 0;
    render(<SnoozeDialog ids={["Q1"]} group={{ area: "Zoo", ids: ["Q1", "Q2"] }} presets={["3h", "2d"]} run={async (ids, when) => (ran.push([ids, when]), no)} onClose={() => closed++} />);
    const box = screen.getByRole("textbox");
    fireEvent.keyDown(box, { key: "2" });
    expect(ran).toEqual([]);
    fireEvent.change(box, { target: { value: "09:00" } });
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe("That time has passed."));
    expect(closed).toBe(0);
    no = null;
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "2" });
    await waitFor(() => expect(closed).toBe(1));
    expect(ran).toEqual([[["Q1"], "09:00"], [["Q1", "Q2"], "2d"]]);
  });
});

test("keys: none works in a box or under a dialog, with Ctrl or Cmd, and a held letter works once", () => {
  const got: string[] = [];
  const Page = () => (useKeys((k) => (got.push(k), true)), (<><input aria-label="box" /><button>go</button><p>text</p></>));
  const r = render(<Page />);
  const text = screen.getByText("text");
  fireEvent.keyDown(screen.getByRole("textbox"), { key: "a" });
  fireEvent.keyDown(text, { key: "a", metaKey: true });
  fireEvent.keyDown(text, { key: "a", ctrlKey: true });
  fireEvent.keyDown(text, { key: "a", repeat: true });
  fireEvent.keyDown(screen.getByRole("button"), { key: "Enter" });
  expect(got).toEqual([]);
  fireEvent.keyDown(text, { key: "a" });
  fireEvent.keyDown(text, { key: "j", repeat: true });
  expect(got).toEqual(["a", "j"]);
  r.rerender(<><Page /><div role="dialog" /></>);
  got.length = 0;
  fireEvent.keyDown(text, { key: "a" });
  expect(got).toEqual([]);
});
