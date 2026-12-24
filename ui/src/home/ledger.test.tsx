// The answers that wait in the hub (#1078): what the page knows about them, in every case where the reply is late, lost or
// the hub is another one. A made-up hub in memory; every name and number is made up.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import type { Api } from "../api/client";
import { ApiError, type AnswerEntry, type AnswersState, type DecisionRow, type DecisionsState, type PutAnswers } from "../api/types";
import { answerOnce, answerState, resetAnswers, type ShownCall } from "./answers";
import { ANSWERS_MS, isLive, needsEye, useLedger } from "./ledger";
import { Answered, type AnsweredProps } from "./right/Answered";

beforeEach(resetAnswers);
afterEach(cleanup);

const item = (n: number, letter = "a") => ({ id: `Q${n}`, letter, text: null, says: "yes, today", summary: `Ship page ${n}?`, version: `v${n}`, recorded: null });
const entry = (id: string, over: Partial<AnswerEntry> = {}): AnswerEntry => ({
  id, state: "waiting", typed: "1a", leavesIn: 10, at: 0, stateAt: null, ago: 0, reason: null, unrecorded: false, items: [item(1)], ...over,
});
const call: ShownCall = { id: "Q1", num: "1", version: "v1" };

function hub(over: Partial<Api> = {}) {
  const h = { entries: [] as AnswerEntry[], keys: [] as string[], moved: 0 };
  const api = {
    answers: async (): Promise<AnswersState> => ({ wait: 10, entries: h.entries }),
    putAnswer: async (b: PutAnswers) => {
      h.keys.push(b.key);
      h.entries = [entry("e" + h.keys.length), ...h.entries];
      return { entry: h.entries[0]! };
    },
    undoAnswer: async (id: string) => {
      h.entries = h.entries.map((e) => (e.id === id ? { ...e, state: "undone" as const, leavesIn: null } : e));
      return { ok: true, undone: true, state: "undone" as const };
    },
    ...over,
  } as unknown as Api;
  const r = renderHook(() => useLedger(api, true, () => h.moved++));
  const now = () => r.result.current;
  /** as Home does it: one lock per version of a call, and the ledger behind it */
  const answer = () => act(() => answerOnce(call, "a", async (_c, b) => {
    const e = await now().put([{ id: "Q1", ...b, version: "v1", sawStale: false }]);
    return { ok: true, typed: e.typed, waits: true };
  }));
  return { h, now, answer };
}
const items = [{ id: "Q1", letter: "a", version: "v1", sawStale: false }];
const nextRead = () => act(() => Bun.sleep(ANSWERS_MS + 60));

describe("the ledger", () => {
  test("an answer put there holds its call at once; undone, the call is free to answer again", async () => {
    const t = hub();
    await waitFor(() => expect(t.now().on).toBe(true));
    await t.answer();
    expect([t.now().live.has("Q1"), answerState(call).phase]).toEqual([true, "sent"]);
    expect((await act(() => t.now().undo("e1"))).undone).toBe(true);
    await waitFor(() => expect([t.now().live.has("Q1"), answerState(call).phase]).toEqual([false, "free"]));
  });

  test("an undo that came too late says so, and the call stays held", async () => {
    const t = hub({ undoAnswer: async () => ({ ok: true, undone: false, state: "typed" }) });
    await waitFor(() => expect(t.now().on).toBe(true));
    await t.answer();
    t.h.entries = [entry("e1", { state: "typed", leavesIn: null })];
    expect((await act(() => t.now().undo("e1"))).undone).toBe(false);
    await waitFor(() => expect(t.now().entries[0]!.state).toBe("typed"));
    expect([t.now().live.has("Q1"), answerState(call).phase]).toEqual([true, "sent"]);
  });

  test("a reply that got lost: it asks once more with the same key, which the hub takes as the same answer", async () => {
    const keys: string[] = [];
    const t = hub({ putAnswer: async (b) => {
      keys.push(b.key);
      if (keys.length === 1) throw new TypeError("Failed to fetch");
      return { entry: entry("e1") };
    } });
    await waitFor(() => expect(t.now().on).toBe(true));
    await act(() => t.now().put(items));
    expect([keys.length, keys[0] === keys[1]]).toEqual([2, true]);
    await act(() => t.now().put(items));
    expect(keys[2] === keys[0]).toBe(false); // another click is another answer
  });

  test("a refusal is not asked again", async () => {
    let n = 0;
    const t = hub({ putAnswer: () => (n++, Promise.reject(new ApiError(409, "stale_version", "Q1 changed"))) });
    await waitFor(() => expect(t.now().on).toBe(true));
    let said = "";
    await act(async () => void (await t.now().put(items).catch((e: Error) => (said = e.message))));
    expect([said, n]).toEqual(["stale_version: Q1 changed", 1]);
  });

  test("a lost reply, then a restarted hub that does not know this page: the call stays locked, never called not sent", async () => {
    let n = 0;
    const t = hub({ putAnswer: () => Promise.reject(n++ ? new ApiError(403, "forbidden", "bad token") : new TypeError("Failed to fetch")) });
    await waitFor(() => expect(t.now().on).toBe(true));
    await t.answer();
    expect([n, answerState(call).phase]).toEqual([2, "unsure"]);
  });

  test("no reply twice: the call stays locked until the hub is read, and is free when the answer never got there", async () => {
    const t = hub({ putAnswer: () => Promise.reject(new TypeError("Failed to fetch")) });
    await waitFor(() => expect(t.now().on).toBe(true));
    await t.answer();
    expect(answerState(call).phase).toBe("unsure");
    await nextRead();
    await waitFor(() => expect(answerState(call).phase).toBe("free"));
  });

  test("no reply twice, but it did get there: the call stays held", async () => {
    const t = hub({ putAnswer: () => ((t.h.entries = [entry("e9")]), Promise.reject(new TypeError("Failed to fetch"))) });
    await waitFor(() => expect(t.now().on).toBe(true));
    await t.answer();
    await nextRead();
    await waitFor(() => expect(t.now().live.has("Q1")).toBe(true));
    await nextRead();
    expect(answerState(call).phase).not.toBe("free");
  });

  test("an answer from another page shows up here, and when its state moves the lists are read again", async () => {
    const t = hub();
    await waitFor(() => expect(t.now().on).toBe(true));
    t.h.entries = [entry("e7")];
    await waitFor(() => expect(t.now().live.get("Q1")?.id).toBe("e7"), { timeout: 3000 });
    const was = t.h.moved;
    t.h.entries = [entry("e7", { state: "recorded", leavesIn: null, ago: 1 })];
    await waitFor(() => expect(t.h.moved).toBeGreaterThan(was), { timeout: 3000 });
  });

  test("a hub without the route has no wait", async () => {
    const t = hub({ answers: () => Promise.reject(new ApiError(404, "not_found")) });
    await waitFor(() => expect(t.now().on).toBe(false));
  });

  test("which states hold a call, and which need a look", () => {
    const all = ["waiting", "sending", "typed", "recorded", "undone", "not-sent", "unsure", "settled"] as const;
    expect(all.filter((state) => isLive(entry("e", { state })))).toEqual(["waiting", "sending", "typed", "recorded", "unsure"]);
    expect(isLive(entry("e", { state: "recorded", ago: 60 }))).toBe(false);
    expect(all.filter((state) => needsEye(entry("e", { state })))).toEqual(["not-sent", "unsure"]);
    expect(needsEye(entry("e", { state: "typed", unrecorded: true }))).toBe(true);
  });
});

describe("Answered", () => {
  const past = (n: number, over: Partial<DecisionRow> = {}): DecisionRow => ({
    id: `Q${n}`, at: "2026-11-29T10:00:00Z", date: "29 Nov", pick: "a", kind: "pick", question: `Use the blue door ${n}?`, answer: "a", asker: "demo-docs", ...over,
  });
  const show = (over: Partial<AnsweredProps>, rows: DecisionRow[] = []) => {
    const did: string[] = [];
    const data = { rev: "d", at: null, loading: false, stale: false, error: null, decisions: rows } as unknown as DecisionsState;
    render(
      <Answered entries={[]} recorded={{ data, error: null, unsupported: false, ageS: 1 }} open={new Set()} onOpen={(k) => did.push("open " + k)}
        onUndo={(id) => did.push("undo " + id)} onSettle={async (id) => void did.push("settle " + id)} onChange={(w) => did.push(w)} leavesAt={() => performance.now() + 5000} {...over} />,
    );
    return did;
  };
  const press = (name: RegExp) => fireEvent.click(screen.getByRole("button", { name }));

  test("the pick is named, not only its letter; an open call is not listed as answered", () => {
    const opt = (letter: string, text: string) => ({ letter, text, rec: false, downside: null });
    show({ open: new Set(["Q21"]) }, [past(20, { options: [opt("a", "a: the blue one"), opt("b", "the red one")] }), past(21), past(22)]);
    expect([...document.querySelectorAll(".done-pick")].map((e) => e.textContent)).toEqual(["Q20, a) the blue one", "Q22, picked a"]);
    expect(document.body.textContent).not.toMatch(/Nov|2026/);
  });

  test("an answer just recorded stays listed until DECIDE's own list has it, and is there once", () => {
    const e = entry("e1", { state: "recorded", leavesIn: null, ago: 3 });
    const shown = () => [document.querySelectorAll("[data-answer]").length, document.querySelectorAll(".done-row").length];
    show({ entries: [e] }, [past(20)]);
    expect(shown()).toEqual([1, 1]);
    expect(document.body.textContent).toContain("DECIDE recorded it");
    cleanup();
    show({ entries: [e] }, [past(1), past(20)]);
    expect(shown()).toEqual([0, 2]);
    cleanup();
    show({ entries: [{ ...e, ago: 61 }] }, [past(20)]);
    expect(shown()).toEqual([0, 1]);
    cleanup();
    show({ entries: [e], open: new Set(["Q1"]) }, []);
    expect(shown()).toEqual([0, 0]);
  });

  test("an answer in own words shows those words, never the kind the hub sends as its pick", () => {
    const did = show({}, [past(23, { pick: "own", kind: "own", answer: "the green one" })]);
    expect(document.querySelector(".done-pick")!.textContent).toBe("Q23, the green one");
    press(/^Change the answer to Q23$/);
    expect(did[0]).not.toContain("own");
  });

  test("a waiting answer has Undo; one that has gone has only Change, which writes words and sends nothing", () => {
    const did = show({ entries: [entry("e2", { state: "typed", leavesIn: null, items: [item(2)] }), entry("e1")] });
    press(/^Undo the answer to Q1$/);
    expect(screen.queryByRole("button", { name: /^Undo the answer to Q2$/ })).toBeNull();
    press(/^Change the answer to Q2$/);
    expect(did).toEqual(["undo e1", "Q2: change my answer from a to "]);
  });

  test("a batch is one entry with one Undo, and every answer in it can be read", () => {
    const did = show({ entries: [entry("e1", { typed: "1a 2b", items: [item(1), item(2, "b")] })] });
    expect(screen.getByText("2 answers together")).toBeTruthy();
    press(/^Show Q1, Q2$/);
    expect([...document.querySelectorAll(".ans-items li")].map((e) => e.textContent)).toEqual(["Q1, a: yes, today", "Q2, b: yes, today"]);
    press(/^Undo/);
    expect(did).toEqual(["undo e1"]);
  });

  test("an answer that may not have arrived stays until the human says so", () => {
    const did = show({ entries: [entry("e1", { state: "unsure", leavesIn: null, reason: "The hub restarted." })] });
    expect(document.querySelector(".ans-bad")!.textContent).toContain("It may not have arrived");
    press(/^It did not arrive/);
    expect(did).toEqual(["settle e1"]);
  });
});
