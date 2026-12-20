// Every name, question and number here is made up.
import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { recordingApi } from "../../compose/fakeApi";
import type { Api } from "../../api/client";
import { ApiError, type Call, type CallsState } from "../../api/types";
import type { DecisionRow } from "../../api/types";
import { withVersion } from "../../api/types";
import { resetAnswers } from "../answers";
import { Decisions, MOVED_MS } from "./Decisions";

afterEach(() => {
  cleanup();
  resetAnswers();
});

const call = (n: number, over: Partial<Call> = {}): Call => ({
  id: `Q${n}`, num: String(n), from: "demo-docs", at: "2026-11-30T19:10:00Z", question: `Ship page ${n} now?`,
  options: [
    { letter: "a", text: "wait", rec: false, downside: null },
    { letter: "b", text: "yes, today", rec: true, downside: "no review" },
  ],
  stale: false, ageText: "asked 4m ago, not refreshed", allow: ["pick", "snooze"], version: `v${n}`, ...over,
});
const state = (...calls: Call[]): CallsState => ({ rev: "r", decide: "DECIDE", calls });

const past = (n: number, over: Partial<DecisionRow> = {}): DecisionRow => ({
  id: `Q${n}`, at: "2026-11-29T10:00:00Z", date: "29 Nov", pick: "a", kind: "pick", question: `Use the blue door ${n}?`, answer: "a", asker: "demo-docs", ...over,
});
const answered = (rows: DecisionRow[] | null, error: string | null = null) => ({
  data: rows && { rev: "d", at: "2026-11-30T20:00:00Z", ageSec: 1, loading: false, stale: false, error: null, decisions: rows }, error, unsupported: false, ageS: 1,
});

function setup(calls: CallsState | null, over: Partial<Api> = {}, done = answered([])) {
  // What the hub types: the call's number and the letter.
  const answer: Api["answer"] = (id, body) =>
    Promise.resolve({ ok: true, typed: id.slice(1) + ("letter" in body ? body.letter : "") });
  const { api, seen } = recordingApi({ answer, ...over });
  const opened: string[] = [];
  const reloads: number[] = [];
  const el = (c: CallsState | null) => (
    <Decisions
      calls={c}
      answered={done}
      post={(call, body) => api.answer(call.id, withVersion(body, call.version))}
      onOpen={(key) => opened.push(key)}
      onStale={() => reloads.push(1)}
    />
  );
  const r = render(el(calls));
  return { seen, opened, reloads, show: (c: CallsState | null) => r.rerender(el(c)) };
}
const rec = (n: number) => document.querySelector<HTMLButtonElement>(`[data-waiting="Q${n}"] .wait-rec`)!;
const question = (n: number) => document.querySelector<HTMLButtonElement>(`[data-waiting="Q${n}"] .wait-q`)!;
const unfold = () => fireEvent.click(screen.getByRole("button", { name: /^Answered/ }));
const note = () => screen.getByRole("status").textContent;

describe("Decisions", () => {
  test("a row per call: its summary and its rec with an arrow, under the real verb", () => {
    setup(state(call(1), call(2)));
    expect(screen.getByRole("heading", { name: "Decisions · 2 open" })).toBeTruthy();
    expect(screen.getByText("fleet decisions lr")).toBeTruthy();
    expect(question(1).textContent).toBe("Ship page 1 now?");
    expect(rec(1).textContent).toBe("byes, today→");
    expect(rec(1).getAttribute("aria-label")).toBe("Answer Q1 with b: yes, today (recommended)");
    expect(question(1).getAttribute("aria-label")).toBe("Open Q1: Ship page 1 now?");
  });

  test("a rec click answers once, with the letter and the version shown, and says what was sent", async () => {
    const t = setup(state(call(1), call(2)));
    fireEvent.click(rec(2));
    fireEvent.click(rec(2)); // a double click
    await waitFor(() => expect(note()).toBe("Q2: sent 2b (yes, today) to DECIDE."));
    expect(t.seen).toEqual([{ fn: "answer", args: ["Q2", { letter: "b", version: "v2" }] }]);
    expect(t.opened).toEqual([]);
  });

  test("a sent row never answers again while the call is still listed; its button opens the card", async () => {
    const t = setup(state(call(1)));
    fireEvent.click(rec(1));
    await waitFor(() => expect(rec(1).textContent).toBe("sent 1b"));
    fireEvent.click(rec(1));
    expect(t.seen.length).toBe(1);
    expect(t.opened).toEqual(["call:Q1"]);
  });

  test("the sent line outlives the row", async () => {
    const t = setup(state(call(1)));
    fireEvent.click(rec(1));
    await waitFor(() => expect(note()).toMatch(/sent 1b/));
    t.show(state());
    expect(note()).toMatch(/sent 1b/);
    expect(screen.getByText("Nothing is waiting on you.")).toBeTruthy();
  });

  test("a call that changes after it was sent can be answered again, with its new version", async () => {
    const t = setup(state(call(1)));
    fireEvent.click(rec(1));
    await waitFor(() => expect(rec(1).textContent).toBe("sent 1b"));
    t.show(state(call(1, { version: "v1x" })));
    await act(() => Bun.sleep(MOVED_MS + 20));
    fireEvent.click(rec(1));
    await waitFor(() => expect(t.seen.length).toBe(2));
    expect(t.seen[1]!.args).toEqual(["Q1", { letter: "b", version: "v1x" }]);
  });

  test("a changed call: the hub refuses, the panel says nothing was sent and reloads", async () => {
    const t = setup(state(call(1)), { answer: () => Promise.reject(new ApiError(409, "stale_version", "Q1 changed")) });
    fireEvent.click(rec(1));
    await waitFor(() => expect(note()).toBe("Q1 changed or was answered since you saw it. Nothing was sent; read it again."));
    expect(t.reloads.length).toBe(1);
    expect(t.seen.length).toBe(1); // no retry
  });

  test("an already answered call says so and reloads", async () => {
    const t = setup(state(call(1)), { answer: () => Promise.reject(new ApiError(404, "no_call", "Q1 is not open")) });
    fireEvent.click(rec(1));
    await waitFor(() => expect(note()).toBe("Q1 is no longer open. Nothing was sent."));
    expect(t.reloads.length).toBe(1);
  });

  test("a refused answer shows the hub's reason and can be pressed again", async () => {
    const t = setup(state(call(1)), { answer: () => Promise.reject(new ApiError(409, "busy", "the human is typing")) });
    fireEvent.click(rec(1));
    await waitFor(() => expect(note()).toBe("Q1 was not sent. busy: the human is typing"));
    expect(rec(1).textContent).toBe("byes, today→");
    fireEvent.click(rec(1));
    await waitFor(() => expect(t.seen.length).toBe(2));
  });

  test("ok: false is a failure, not a send", async () => {
    setup(state(call(1)), { answer: () => Promise.resolve({ ok: false, detail: "no DECIDE pane" }) });
    fireEvent.click(rec(1));
    await waitFor(() => expect(note()).toBe("Q1 was not sent. no DECIDE pane"));
  });

  test("no reply from the hub: the panel does not claim either way, and the row stays locked", async () => {
    const t = setup(state(call(1)), { answer: () => Promise.reject(new TypeError("Failed to fetch")) });
    fireEvent.click(rec(1));
    await waitFor(() => expect(note()).toBe("Q1: the hub did not reply, so 1b may or may not have been sent. Check DECIDE."));
    fireEvent.click(rec(1));
    expect(t.seen.length).toBe(1);
    expect(t.opened).toEqual(["call:Q1"]);
  });

  test.each([
    ["past its TTL", { stale: true, ageText: "STALE: asked 5h ago" }, "out of date"],
    ["not open to a pick", { allow: ["snooze"] }, "needs a look"],
    ["from a hub that sends no version", { version: undefined }, "needs a look"],
  ] as const)("a call %s is not answered in one click: the rec opens its card", (_n, over, why) => {
    const t = setup(state(call(1, over as Partial<Call>)));
    expect(rec(1).textContent).toBe("byes, today");
    expect(rec(1).getAttribute("aria-label")).toBe(`Open Q1 to answer it, ${why}. Recommended b: yes, today`);
    fireEvent.click(rec(1));
    expect(t.seen).toEqual([]);
    expect(t.opened).toEqual(["call:Q1"]);
  });

  test("a call with no rec says so and opens its card", () => {
    const t = setup(state(call(1, { options: [{ letter: "a", text: "wait", rec: false, downside: null }] })));
    expect(rec(1).textContent).toBe("no rec");
    fireEvent.click(rec(1));
    expect(t.seen).toEqual([]);
    expect(t.opened).toEqual(["call:Q1"]);
  });

  test("clicking the question opens the card and answers nothing", () => {
    const t = setup(state(call(1)));
    fireEvent.click(question(1));
    expect(t.opened).toEqual(["call:Q1"]);
    expect(t.seen).toEqual([]);
  });

  test("a click right after the rows moved is held back, since it was aimed at another call", async () => {
    const t = setup(state(call(1), call(2)));
    t.show(state(call(2)));
    fireEvent.click(rec(2), { detail: 1 });
    expect(t.seen).toEqual([]);
    expect(note()).toBe("The list just moved. Nothing was sent; click again.");
    await act(() => Bun.sleep(MOVED_MS + 20));
    fireEvent.click(rec(2), { detail: 1 });
    await waitFor(() => expect(t.seen.length).toBe(1));
  });

  test("a call added at the end moves nothing, so a click goes through", async () => {
    const t = setup(state(call(1)));
    t.show(state(call(1), call(2)));
    fireEvent.click(rec(1), { detail: 1 });
    await waitFor(() => expect(t.seen.length).toBe(1));
  });

  test("every open call is listed, however many there are and whatever happens to the answered ones", () => {
    const many = Array.from({ length: 30 }, (_, i) => call(i + 1));
    setup(state(...many), {}, answered(null, "the demo file is damaged"));
    expect(document.querySelectorAll("[data-waiting]").length).toBe(30);
    expect(screen.getByText("Can't read it: the demo file is damaged")).toBeTruthy();
  });

  test("an answered call says what was picked, not only its letter", () => {
    const opt = (letter: string, text: string) => ({ letter, text, rec: false, downside: null });
    setup(state(), {}, answered([{ ...past(20), options: [opt("a", "the blue one"), opt("b", "the red one")] }]));
    unfold();
    expect(document.querySelector(".done-pick")!.textContent).toBe("a) the blue one");
    cleanup();
    setup(state(), {}, answered([{ ...past(20), options: [opt("a", "a: the blue one")] }])); // an older call's own letter
    unfold();
    expect(document.querySelector(".done-pick")!.textContent).toBe("a) the blue one");
  });

  test("answered calls are one line below, with their count; it opens and closes the list, without dates", () => {
    setup(state(call(1)), {}, answered([past(1), ...Array.from({ length: 7 }, (_, i) => past(i + 20))]));
    const rows = () => [...document.querySelectorAll<HTMLElement>(".done-row")];
    const fold = screen.getByRole("button", { name: "Answered · 7 Show" }); // Q1 is open: listed once
    expect([rows().length, fold.getAttribute("aria-expanded")]).toEqual([0, "false"]);
    fireEvent.click(fold);
    expect(rows().map((r) => r.dataset.item)).toEqual(Array.from({ length: 7 }, (_, i) => `call:Q${i + 20}`));
    expect(fold.getAttribute("aria-expanded")).toBe("true");
    expect(rows()[0]!.textContent).toBe("Use the blue door 20?picked a");
    expect(document.body.textContent).not.toMatch(/Nov|2026/);
    expect(screen.getByText("fleet decisions recent")).toBeTruthy();
    fireEvent.click(fold);
    expect(rows().length).toBe(0);
  });

  test("question text is shown as text, never as HTML", () => {
    setup(state(call(1, { question: "<img src=x onerror=alert(1)> ok?" })));
    expect(question(1).textContent).toBe("<img src=x onerror=alert(1)> ok?");
    expect(document.querySelector("img")).toBeNull();
  });

  test("when the focused row leaves, focus goes to a question, never to a rec", () => {
    const t = setup(state(call(1), call(2)));
    act(() => rec(1).focus());
    t.show(state(call(2)));
    expect(document.activeElement).toBe(question(2));
  });

  test("loading and empty each have one quiet line", () => {
    const t = setup(null);
    expect(screen.getByText("Loading calls...")).toBeTruthy();
    t.show(state());
    expect(screen.getByText("Nothing is waiting on you.")).toBeTruthy();
  });
});
