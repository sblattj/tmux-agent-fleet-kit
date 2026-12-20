// #992: half-typed text belongs to its lane or its call, through the whole page.
import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { CallCards } from "../calls/CallCards";
import { createMockApi } from "../api/mock";
import { ApiError, type Call, type InputResult, type LanesState, type TabSpec } from "../api/types";
import { FeaturesContext } from "../api/features";
import { Workspace } from "../shell/Workspace";
import { recordingApi } from "./fakeApi";

afterEach(cleanup);

const lanes = await createMockApi().lanes();
const calls = await createMockApi().calls();
const on = new Set(["input", "tell", "answer"]);
const CMD: TabSpec = { id: "cmd", kind: "cmd", label: "CMD" };
const laneTab = (lane: string): TabSpec => ({ id: "lane:" + lane, kind: "lane", label: lane, lane });
const withId = (name: string, laneId: string): LanesState => ({
  ...lanes,
  lanes: lanes.lanes.map((l) => (l.name === name ? { ...l, laneId } : l)),
});

function page(over: Parameters<typeof recordingApi>[0] = {}) {
  const { api, seen } = recordingApi(over);
  let state = { tab: laneTab("demo-api"), lanes, calls };
  const el = () => (
    <FeaturesContext.Provider value={on}>
      <Workspace {...state} api={api} />
    </FeaturesContext.Provider>
  );
  const view = render(el());
  return {
    sent: (fn: string) => seen.filter((s) => s.fn === fn).map((s) => s.args),
    show: (next: Partial<typeof state>) => {
      state = { ...state, ...next };
      view.rerender(el());
    },
  };
}

const box = (lane: string) => screen.getByRole("textbox", { name: `message to ${lane}` }) as HTMLTextAreaElement;
const tell = () => screen.getByRole("textbox", { name: "tell ROUTE" }) as HTMLInputElement;
const answerBox = (id: string) => screen.getByRole("textbox", { name: `free-form answer to ${id}` }) as HTMLInputElement;
const type = (el: HTMLElement, value: string) => fireEvent.change(el, { target: { value } });
const enter = (el: HTMLElement) => fireEvent.keyDown(el, { key: "Enter" });
const submit = (el: HTMLInputElement) => fireEvent.submit(el.form!);

/** A write that waits until the test lets it finish. */
function held() {
  let ok = () => {};
  let fail = (_e: Error) => {};
  const run = () =>
    new Promise<InputResult>((res, rej) => {
      ok = () => res({ ok: true, detail: "typed" });
      fail = rej;
    });
  return { run, ok: () => act(async () => ok()), fail: (e: Error) => act(async () => fail(e)) };
}

describe("a lane's box", () => {
  test("text typed to one lane never shows in or sends to the next, and is there on return", () => {
    const p = page();
    type(box("demo-api"), "for demo-api");
    p.show({ tab: laneTab("demo-docs") });
    expect(box("demo-docs").value).toBe("");
    enter(box("demo-docs"));
    expect(p.sent("input")).toEqual([]);
    type(box("demo-docs"), "for demo-docs");
    p.show({ tab: CMD });
    p.show({ tab: laneTab("demo-api") });
    expect(box("demo-api").value).toBe("for demo-api");
    p.show({ tab: laneTab("demo-docs") });
    enter(box("demo-docs"));
    expect(p.sent("input")).toEqual([["demo-docs", "for demo-docs", true]]);
  });

  test("a switch gives the next lane a new box, so undo or an open IME can't carry text over", () => {
    const p = page();
    const first = box("demo-api");
    const firstTell = tell();
    p.show({ tab: laneTab("demo-docs") });
    expect(box("demo-docs") === first).toBe(false);
    expect(tell() === firstTell).toBe(false);
  });

  test("a send in flight and its error stay with their lane", async () => {
    const h = held();
    const p = page({ input: h.run });
    type(box("demo-api"), "stop");
    enter(box("demo-api"));
    p.show({ tab: laneTab("demo-docs") });
    expect(box("demo-docs").getAttribute("aria-busy")).toBe("false");
    type(box("demo-docs"), "mine");
    await h.fail(new ApiError(409, "busy", "the input box holds text"));
    expect(screen.queryByText(/Not sent/)).toBeNull();
    expect(box("demo-docs").value).toBe("mine");
    p.show({ tab: laneTab("demo-api") });
    expect(screen.getByText("Not sent. the input box holds text. Your text is still here.")).toBeTruthy();
    expect(box("demo-api").value).toBe("stop");
  });

  test("back while the send is still in flight: still busy, sent once, then empty", async () => {
    const h = held();
    const p = page({ input: h.run });
    type(box("demo-api"), "once");
    enter(box("demo-api"));
    p.show({ tab: CMD });
    p.show({ tab: laneTab("demo-api") });
    expect(box("demo-api").getAttribute("aria-busy")).toBe("true");
    enter(box("demo-api"));
    expect(p.sent("input").length).toBe(1);
    await h.ok();
    expect(box("demo-api").value).toBe("");
  });

  test("what you type while a send is in flight is kept", async () => {
    const h = held();
    page({ input: h.run });
    type(box("demo-api"), "first");
    enter(box("demo-api"));
    type(box("demo-api"), "second");
    await h.ok();
    expect(box("demo-api").value).toBe("second");
  });

  test("a new lane with the same name starts empty; the same lane back from a park keeps its text", () => {
    const p = page();
    p.show({ lanes: withId("demo-api", "run-1") });
    type(box("demo-api"), "for the first one");
    type(tell(), "about the first one");
    p.show({ lanes: { ...lanes, lanes: lanes.lanes.filter((l) => l.name !== "demo-api") } });
    expect(screen.getByText(/no longer listed/)).toBeTruthy();
    p.show({ lanes: withId("demo-api", "run-1") });
    expect(box("demo-api").value).toBe("for the first one");
    p.show({ lanes: withId("demo-api", "run-2") });
    expect(box("demo-api").value).toBe("");
    expect(tell().value).toBe("");
  });
});

describe("tell ROUTE", () => {
  test("the text stays with the lane it is about", () => {
    const p = page();
    type(tell(), "park this one");
    p.show({ tab: laneTab("demo-docs") });
    expect(tell().value).toBe("");
    submit(tell());
    expect(p.sent("tell")).toEqual([]);
    p.show({ tab: laneTab("demo-api") });
    expect(tell().value).toBe("park this one");
    submit(tell());
    expect(p.sent("tell")).toEqual([["demo-api", "park this one"]]);
  });

  test("a note in flight reports on its own lane's tab", async () => {
    const h = held();
    const p = page({ tell: h.run });
    type(tell(), "park this one");
    submit(tell());
    p.show({ tab: laneTab("demo-docs") });
    await h.fail(new ApiError(500, "deliver_failed", "no ROUTE desk"));
    expect(screen.queryByText("no ROUTE desk")).toBeNull();
    p.show({ tab: laneTab("demo-api") });
    expect(screen.getByText("no ROUTE desk")).toBeTruthy();
    expect(tell().value).toBe("park this one");
  });
});

describe("a call's answer box", () => {
  const changed = (over: Partial<Call>) => ({ ...calls, calls: calls.calls.map((c) => (c.id === "Q901" ? { ...c, ...over } : c)) });
  const version = calls.calls.find((c) => c.id === "Q901")!.version!;
  const button = (name: string) => within(screen.getByRole("article", { name: "call Q901" })).getByRole("button", { name }) as HTMLButtonElement;

  test("a half-typed answer is still on its own card after a look at a lane", () => {
    const p = page();
    p.show({ tab: CMD });
    type(answerBox("Q901"), "ship, but");
    p.show({ tab: laneTab("demo-api") });
    expect(box("demo-api").value).toBe("");
    p.show({ tab: CMD });
    expect(answerBox("Q901").value).toBe("ship, but");
    expect(answerBox("Q902").value).toBe("");
  });

  test("an answer in flight and its error are there on return", async () => {
    const h = held();
    const p = page({ answer: h.run });
    p.show({ tab: CMD });
    type(answerBox("Q901"), "late");
    submit(answerBox("Q901"));
    p.show({ tab: laneTab("demo-api") });
    p.show({ tab: CMD });
    expect(button("a) yes, today (rec)").disabled).toBe(true);
    await h.fail(new ApiError(404, "no_call", "Q901 is not open"));
    expect(screen.getByText("Not sent. Q901 is not open. Your text is still here.")).toBeTruthy();
    expect(answerBox("Q901").value).toBe("late");
  });

  for (const [what, over] of [
    ["question", { question: "Ship the docs page to everyone?" }],
    ["options", { options: [{ letter: "a", text: "delete it", rec: true, downside: null }] }],
    ["subject", { subject: "acme/widget#12 @ def5678 (open)" }],
  ] as [string, Partial<Call>][]) {
    test(`a revised ${what} holds the old answer back until the human says it still fits`, () => {
      const p = page();
      p.show({ tab: CMD });
      type(answerBox("Q901"), "yes to all");
      p.show({ tab: laneTab("demo-api") });
      p.show({ tab: CMD, calls: changed(over) });
      expect(answerBox("Q901").value).toBe("yes to all");
      expect(screen.getByText(/changed after you wrote this answer/)).toBeTruthy();
      expect(button("Answer").disabled).toBe(true);
      submit(answerBox("Q901"));
      type(answerBox("Q901"), "yes to all of it"); // a key pressed as the card changed is not a yes
      submit(answerBox("Q901"));
      expect(p.sent("answer")).toEqual([]);
      fireEvent.click(button("It still fits"));
      expect(screen.queryByText(/changed after you wrote this answer/)).toBeNull();
      submit(answerBox("Q901"));
      expect(p.sent("answer")).toEqual([["Q901", { text: "yes to all of it", version }]]);
    });
  }

  test("emptying the box starts over; a new age or rest of the card holds nothing back", async () => {
    const p = page();
    p.show({ tab: CMD });
    type(answerBox("Q901"), "yes");
    p.show({ calls: changed({ ageText: "asked 22h ago, not refreshed", stale: true, refreshedAt: "2026-12-01T00:00:00Z" }) });
    expect(button("Answer").disabled).toBe(false);
    p.show({ calls: changed({ question: "Other?" }) });
    expect(button("Answer").disabled).toBe(true);
    type(answerBox("Q901"), "");
    type(answerBox("Q901"), "new words");
    submit(answerBox("Q901"));
    await waitFor(() => expect(p.sent("answer")).toEqual([["Q901", { text: "new words", version }]]));
  });

  test("a call that is gone takes its text with it; a snoozed one comes back unlocked", async () => {
    const { api } = recordingApi();
    const { rerender } = render(<CallCards calls={calls.calls} api={api} />);
    type(answerBox("Q901"), "half");
    fireEvent.click(button("Snooze Q901 for 1 day"));
    await screen.findByText(/snoozed until/);
    rerender(<CallCards calls={calls.calls.filter((c) => c.id !== "Q901")} api={api} />);
    expect(screen.queryByDisplayValue("half")).toBeNull();
    rerender(<CallCards calls={calls.calls} api={api} />);
    expect(answerBox("Q901").value).toBe("half");
    expect(button("Answer").disabled).toBe(false);
    expect(screen.queryByText(/snoozed until/)).toBeNull();
  });
});

test("nothing half-typed goes into storage or the address", () => {
  const before = location.href;
  const p = page();
  type(box("demo-api"), "a secret thought");
  type(tell(), "a secret thought");
  p.show({ tab: CMD });
  type(answerBox("Q901"), "a secret thought");
  expect([localStorage.length, sessionStorage.length, location.href]).toEqual([0, 0, before]);
});
