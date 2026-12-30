// Clicks, keys and replies that were meant for something else (#1078): each of them may do nothing, or say so, and never
// answer a call. Every name, question and number here is made up.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useRef } from "react";
import { App } from "../App";
import type { Api } from "../api/client";
import { createMockApi } from "../api/mock";
import { ApiError, type AnswerEntry, type AnswersState, type Call, type CallFacts, type CallsState, type PutAnswers } from "../api/types";
import { recordingApi } from "../compose/fakeApi";
import { resetAnswers } from "./answers";
import { CHANGED_MS } from "./centre/OpenCall";
import { resetSends } from "./centre/sends";
import { STILL_MS, useStillClicks } from "./stillClicks";

/** What the hub says about typing into DECIDE: off (the default), on, or nothing at all, as an older hub does. */
let typing: boolean | undefined;
beforeEach(() => {
  typing = false;
  resetAnswers();
  resetSends();
});
afterEach(cleanup);

const wait = (ms: number) => act(() => Bun.sleep(ms));
const facts = (over: Partial<CallFacts> = {}): CallFacts => ({
  now: null, alone: null, send: false, posts: [], unchecked: [], lanes: [], askerRec: "a", deskRec: null, deskWhy: null, joinedWith: [], ...over,
});
const opener = (id: string) => document.querySelector<HTMLButtonElement>(`[data-item="call:${id}"] [data-open]`)!;
const view = () => document.querySelector<HTMLElement>(".item");
const title = () => view()?.querySelector(".oc-id")?.textContent ?? null;
const option = (name: RegExp) => within(view()!).getByRole("button", { name }) as HTMLButtonElement;
const box = () => screen.getByRole("textbox", { name: "Message DECIDE" }) as HTMLTextAreaElement;
const type = (text: string) => fireEvent.change(box(), { target: { value: text } });
const bar = () => document.querySelector<HTMLElement>(".bottombar")!;
const note = () => document.querySelector<HTMLElement>(".dc-note");
const key = (k: string) => fireEvent.keyDown(document.body, { key: k });

/** The app on a made-up hub that holds answers. `edit` changes the first call, Q901. */
async function start(edit: Partial<Call> = {}, more: Partial<Api> = {}, plain = false) {
  const first: CallsState = { ...(await createMockApi().calls()), decideTyping: typing };
  const fence = (n: number): Call => ({
    ...first.calls[0]!, id: `Q${n}`, num: String(n), version: `v${n}`, topic: "zoo", question: `Paint fence ${n}?`, summary: `Paint fence ${n}?`,
    callLabel: undefined, policy: undefined, subject: undefined, stale: false, allow: ["pick", "snooze", "own"], facts: facts(),
  });
  let calls: CallsState = plain ? { ...first, calls: [901, 902, 903].map(fence) } : { ...first, calls: first.calls.map((c, i) => (i ? c : { ...c, facts: facts(), ...edit })) };
  const h = { entries: [] as AnswerEntry[] };
  const { api, seen } = recordingApi({
    calls: async () => calls,
    answers: async (): Promise<AnswersState> => ({ wait: 10, entries: h.entries }),
    putAnswer: async (b: PutAnswers) => {
      const e: AnswerEntry = {
        id: "e" + (h.entries.length + 1), state: "waiting", typed: "x", leavesIn: 10, at: 0, stateAt: null, ago: 0, reason: null, unrecorded: false,
        items: b.items.map((i) => ({ id: i.id, letter: i.letter ?? null, text: i.text ?? null, says: null, version: i.version, summary: null, recorded: null })),
      };
      h.entries = [e, ...h.entries];
      return { entry: e };
    },
    undoAnswer: async (id: string) => {
      h.entries = h.entries.map((e) => (e.id === id ? { ...e, state: "undone" as const, leavesIn: null } : e));
      return { ok: true, undone: true, state: "undone" as const };
    },
    ...more,
  });
  render(<App api={api} />);
  await waitFor(() => expect(opener("Q901") !== null).toBe(true));
  const wrote = (fn: string) => seen.filter((s) => s.fn === fn).map((s) => s.args);
  const urgent = (ids: string[]) =>
    void (calls = { ...calls, rev: calls.rev + "u", calls: calls.calls.map((c) => (ids.includes(c.id) ? { ...c, facts: facts({ now: "urgent" }) } : c)) });
  return { h, urgent, wrote, set: (c: Partial<Call>) => void (calls = { ...calls, rev: calls.rev + "+", calls: calls.calls.map((x, i) => (i ? x : { ...x, ...c })) }) };
}
const openIt = async () => {
  fireEvent.click(opener("Q901"), { detail: 1 });
  await wait(CHANGED_MS + 20);
};

describe("the open call", () => {
  test("a call that was snoozed and is back says what was written meanwhile", async () => {
    await start({ tabled: { reason: "Wait for the prices", note: "", next: "", files: [], notes: [{ at: "", by: "DECIDE", text: "Got cheaper" }] } });
    await openIt();
    const at = view()!.querySelector(".tabled")!;
    expect([...at.children].map((e) => e.textContent)).toEqual(["This call was snoozed and is back.", "Why it waited: Wait for the prices", "Note by DECIDE: Got cheaper"]);
  });
  test("a recheck nobody did and an answer that was not recorded are said on the call", async () => {
    await start({ notRechecked: ["demo-docs"], refusedAnswer: { answer: "a: yes", at: "" } });
    await openIt();
    expect([...view()!.querySelectorAll(".recheck")].map((e) => e.textContent)).toEqual([
      "Not rechecked: demo-docs is parked.",
      'Your answer "a: yes" was not recorded: the call was out of date.',
    ]);
  });
  test("the second half of the double-click that opened it answers nothing", async () => {
    const t = await start();
    fireEvent.click(opener("Q901"), { detail: 1 });
    fireEvent.click(option(/yes, today/), { detail: 2 });
    expect(view()!.textContent).toContain("Nothing was sent");
    await wait(CHANGED_MS + 20);
    expect(t.wrote("putAnswer")).toEqual([]);
    fireEvent.click(option(/yes, today/), { detail: 1 });
    await waitFor(() => expect(t.wrote("putAnswer").length).toBe(1));
  });

  test("a pick that can't be undone needs a second press of its own, not the end of a double-click", async () => {
    const t = await start({ facts: facts({ posts: ["a"], alone: "can post outside the fleet" }) });
    await openIt();
    fireEvent.click(option(/yes, today/), { detail: 1 });
    fireEvent.click(option(/yes, today/), { detail: 2 });
    expect(view()!.textContent).toContain("can't be undone once it goes out");
    expect(t.wrote("putAnswer")).toEqual([]);
    await wait(CHANGED_MS + 20);
    fireEvent.click(option(/yes, today/), { detail: 1 });
    await waitFor(() => expect(t.wrote("putAnswer").length).toBe(1));
  });

  test("a pick that starts to post under the same text is no longer taken in one press", async () => {
    const t = await start();
    await openIt();
    t.set({ facts: facts({ posts: ["a"], alone: "can post outside the fleet" }) });
    await waitFor(() => expect(view()!.textContent).toContain("can't be undone"), { timeout: 4000 });
    fireEvent.click(option(/yes, today/), { detail: 1 });
    await wait(CHANGED_MS + 20);
    fireEvent.click(option(/yes, today/), { detail: 1 });
    expect(t.wrote("putAnswer")).toEqual([]);
  });
});

describe("own words", () => {
  test("they go once, however often the button is pressed", async () => {
    const t = await start();
    await openIt();
    type("not before Friday");
    const go = screen.getByRole("button", { name: "Answer Q901" });
    fireEvent.click(go);
    fireEvent.click(go);
    await waitFor(() => expect(box().value).toBe(""));
    expect(t.wrote("putAnswer").map(([b]) => (b as PutAnswers).items.map((i) => i.text))).toEqual([["not before Friday"]]);
  });

  test("what was typed while they were on their way stays in the box", async () => {
    let done: (e: unknown) => void = () => {};
    const t = await start({}, { putAnswer: () => new Promise((_ok, no) => (done = no)) });
    await openIt();
    type("not before Friday");
    fireEvent.click(screen.getByRole("button", { name: "Answer Q901" }));
    type("and one more thing");
    await act(async () => done(new ApiError(409, "stale_version", "Q901 changed")));
    expect(box().value).toBe("and one more thing");
    expect(t.wrote("putAnswer").length).toBe(1);
    expect(note()?.textContent).toContain("Not sent");
    act(() => opener("Q902").click()); // the refusal was about the other call
    await waitFor(() => expect(title()).toBe("Q902"));
    expect(note()).toBeNull();
  });

  test("a call that changed a moment ago is not answered in words either", async () => {
    const t = await start();
    await openIt();
    type("not before Friday");
    t.set({ version: "v-new" });
    await waitFor(() => expect(view()!.textContent).toContain("This call changed while it was open"), { timeout: 4000 });
    fireEvent.click(screen.getByRole("button", { name: "Answer Q901" }));
    await waitFor(() => expect(note()?.textContent).toContain("Nothing was sent"));
    expect(t.wrote("putAnswer")).toEqual([]);
    expect(box().value).toBe("not before Friday");
  });
});

describe("undo", () => {
  test("u takes back what the line names; an older answer is named first and taken back by the next press", async () => {
    const t = await start();
    const other: AnswerEntry = {
      id: "old", state: "waiting", typed: "777a", leavesIn: 9, at: 0, stateAt: null, ago: 1, reason: null, unrecorded: false,
      items: [{ id: "Q777", letter: "a", text: null, says: null, version: "v", summary: null, recorded: null }],
    };
    t.h.entries = [other];
    await waitFor(() => expect(bar().textContent).toContain("Q777"), { timeout: 4000 });
    await openIt();
    key("a");
    await waitFor(() => expect(bar().textContent).toContain("Q901"));
    key("u");
    await waitFor(() => expect(bar().textContent).toContain("Undone"));
    expect(t.wrote("undoAnswer")).toEqual([["e2"]]);
    key("u");
    await waitFor(() => expect(bar().textContent).toContain("Q777"));
    expect(t.wrote("undoAnswer")).toEqual([["e2"]]);
    key("u");
    await waitFor(() => expect(t.wrote("undoAnswer")).toEqual([["e2"], ["old"]]));
  });

  test("an undo that came too late leaves the words typed meanwhile alone", async () => {
    let done: (r: { ok: true; undone: boolean; state: "typed" }) => void = () => {};
    await start({}, { undoAnswer: () => new Promise((ok) => (done = ok)) });
    await openIt();
    key("a");
    await waitFor(() => expect(bar().textContent).toContain("Q901"));
    key("u");
    type("my own words");
    await act(async () => done({ ok: true, undone: false, state: "typed" }));
    await waitFor(() => expect(bar().textContent).toContain("can't be taken back"));
    expect(box().value).toBe("my own words");
  });

  test("a lost reply to Undo is not called a refusal", async () => {
    await start({}, { undoAnswer: () => Promise.reject(new TypeError("Failed to fetch")) });
    await openIt();
    key("a");
    await waitFor(() => expect(bar().textContent).toContain("Q901"));
    key("u");
    await waitFor(() => expect(bar().textContent).toContain("may or may not be taken back"));
  });
});

describe("the review of a batch", () => {
  const real = Element.prototype.getBoundingClientRect;
  afterEach(() => void (Element.prototype.getBoundingClientRect = real));
  /** Everything stands on one spot; what `gone` names has no box, as with display: none. */
  const layout = (gone: (el: Element) => boolean) => {
    Element.prototype.getBoundingClientRect = function () {
      const n = gone(this) ? 0 : 1;
      return { x: 20 * n, y: 400 * n, left: 20 * n, top: 400 * n, width: 200 * n, height: 38 * n, right: 220 * n, bottom: 438 * n } as DOMRect;
    };
  };
  const review = () => {
    for (const id of ["Q901", "Q902", "Q903"]) fireEvent.click(screen.getByRole("checkbox", { name: `Tick ${id}` }));
    ask();
  };
  const ask = () => fireEvent.click(screen.getByRole("button", { name: "Take their recs" }), { detail: 1 });
  const send = () => document.querySelector<HTMLButtonElement>(".batch-foot .btn-main")!;
  const sent = (t: Awaited<ReturnType<typeof start>>) => t.wrote("putAnswer").map(([b]) => (b as PutAnswers).items.map((i) => `${i.id}${i.letter} ${i.version}`));

  test("a double-click on an option of a call read from it answers that call, not the batch that comes back", async () => {
    layout((el) => !!el.closest("[hidden]"));
    const t = await start({}, {}, true);
    await wait(STILL_MS + 200);
    review();
    await wait(STILL_MS + 200);
    fireEvent.click(screen.getByRole("button", { name: "Read Q901" }), { detail: 1 });
    await wait(STILL_MS + 200);
    fireEvent.click(document.querySelector<HTMLButtonElement>(".item-call .oc-option")!, { detail: 1 });
    await waitFor(() => expect(send().closest("[hidden]")).toBeNull());
    fireEvent.click(send(), { detail: 2 });
    await wait(50);
    expect(sent(t)).toEqual([["Q901a v901"]]);
  }, 15000);

  test("a double tap on Cancel on a phone does not answer the row that comes back under it", async () => {
    layout((el) => !!el.closest("[hidden]") || (!!el.closest(".home-left") && document.querySelector(".home")?.getAttribute("data-mid") === "true"));
    const t = await start({}, {}, true);
    await wait(STILL_MS + 200);
    review();
    await wait(STILL_MS + 200);
    fireEvent.click(screen.getByRole("button", { name: /^Cancel/ }), { detail: 1 });
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-waiting="Q902"] .wait-rec')!, { detail: 2 });
    await wait(50);
    expect(sent(t)).toEqual([]);
  }, 15000);

  test("asked for again after a call changed, it shows and sends the call as it is now", async () => {
    const t = await start({}, {}, true);
    review();
    t.set({ version: "new", question: "Burn fence 901?", summary: "Burn fence 901?" });
    const page = () => document.querySelector(".item-batch")!.textContent;
    await waitFor(() => expect(page()).toContain("Left out: it changed"), { timeout: 6000 });
    ask();
    expect(page()).toContain("Burn fence 901?");
    expect(page()).not.toContain("Paint fence 901?");
    await wait(STILL_MS + 200);
    fireEvent.click(send(), { detail: 1 });
    await waitFor(() => expect(sent(t)).toEqual([["Q901a new", "Q902a v902", "Q903a v903"]]));
  }, 15000);
});

test("words typed for DECIDE while a call covers the chat: the foot of the page says they went, and the call stays open", async () => {
  typing = true;
  const t = await start({}, { input: async () => ({ ok: true, typed: "x" }) });
  await openIt();
  type("What does it cost?");
  fireEvent.click(screen.getByRole("button", { name: "Ask DECIDE" }), { detail: 1 });
  await waitFor(() => expect(bar().textContent).toContain("Typed into DECIDE: What does it cost?"));
  expect(title()).toBe("Q901");
  expect(t.wrote("putAnswer")).toEqual([]);
});

test("after a call that needs an answer now comes the next of those, also when it stands above; from any other, the one below", async () => {
  const t = await start({}, {}, true);
  t.urgent(["Q901", "Q902"]);
  await waitFor(() => expect(screen.getByText(/Needs you now/)).toBeTruthy(), { timeout: 6000 });
  fireEvent.click(opener("Q902"), { detail: 1 });
  await wait(CHANGED_MS + 20);
  key("a");
  await waitFor(() => expect(title()).toBe("Q901"));
  await wait(CHANGED_MS + 20);
  key("a");
  await waitFor(() => expect(title()).toBe("Q903"));
}, 15000);

describe("a call of the chat that another view covers", () => {
  const real = Element.prototype.getBoundingClientRect;
  afterEach(() => void (Element.prototype.getBoundingClientRect = real));
  /** Every button on one spot. What is covered keeps its size, as visibility: hidden does in a browser. */
  const chat = async () => {
    Element.prototype.getBoundingClientRect = function () {
      const n = this.closest("[hidden]") ? 0 : 1;
      return { x: 20 * n, y: 400 * n, left: 20 * n, top: 400 * n, width: 200 * n, height: 38 * n, right: 220 * n, bottom: 438 * n } as DOMRect;
    };
    const card = {
      id: "k1", at: "2026-12-24T00:00:00Z", type: "call", call: "Q903", num: "903", live: true, version: "v903", question: "Paint fence 903?",
      options: [{ letter: "a", text: "yes", rec: true, downside: null }, { letter: "b", text: "no", rec: false, downside: null }],
      from: "demo-docs", status: "open", answer: null, stale: false, ageText: null,
    };
    const t = await start({}, {
      decideChat: async () => ({ decide: "DECIDE", working: false, cursor: "s:1", older: null, reset: false, cards: [card], patches: [], rev: "1", sessionId: "s", source: null, asOf: null }) as never,
    }, true);
    await waitFor(() => expect(document.querySelector(".dc-option")).not.toBeNull());
    await wait(STILL_MS + 200);
    return { ...t, sent: () => t.wrote("putAnswer").map(([b]) => (b as PutAnswers).items.map((i) => i.id)) };
  };
  const under = () => document.querySelector(".home-chat")!.hasAttribute("inert");
  const second = async () => {
    await waitFor(() => expect(under()).toBe(false));
    fireEvent.click(document.querySelector(".dc-option")!, { detail: 2 });
    await wait(50);
  };

  test("nor does the second click on a dialog's Cancel answer the call under the dialog", async () => {
    const t = await chat();
    fireEvent.click(opener("Q901"), { detail: 1 });
    await wait(STILL_MS + 200);
    key("s");
    const cancel = await screen.findByRole("button", { name: /^Cancel/ });
    await wait(STILL_MS + 200);
    fireEvent.click(cancel, { detail: 1 });
    await waitFor(() => expect(document.querySelector("[aria-modal=true]")).toBeNull());
    fireEvent.click(document.querySelector(".oc-option")!, { detail: 2 });
    await wait(50);
    expect(t.sent()).toEqual([]);
    expect(bar().textContent).toContain("Click again");
    await wait(STILL_MS + 200);
    fireEvent.click(document.querySelector(".oc-option")!, { detail: 1 });
    await waitFor(() => expect(t.sent()).toEqual([["Q901"]]));
    // the next call is open by now: nothing may ask for one more click
    await waitFor(() => expect(bar().textContent).toContain("Goes to DECIDE"));
    expect(bar().textContent).not.toContain("Click again");
  }, 15000);

  test("the second click of a double-click on Cancel, on Answer 2 and on Close does not answer it; a click a moment later does", async () => {
    const t = await chat();
    const review = async () => {
      for (const id of ["Q901", "Q902"]) fireEvent.click(screen.getByRole("checkbox", { name: `Tick ${id}` }));
      fireEvent.click(screen.getByRole("button", { name: "Take their recs" }), { detail: 1 });
      await wait(STILL_MS + 200);
      expect(under()).toBe(true);
    };
    fireEvent.click(opener("Q901"), { detail: 1 });
    await wait(STILL_MS + 200);
    fireEvent.click(screen.getByRole("button", { name: /Close/ }), { detail: 1 });
    await second();
    expect(t.sent()).toEqual([]);
    await wait(STILL_MS + 200);
    await review();
    fireEvent.click(screen.getByRole("button", { name: /^Cancel/ }), { detail: 1 });
    await second();
    expect(t.sent()).toEqual([]);
    await wait(STILL_MS + 200);
    fireEvent.click(screen.getByRole("button", { name: "Take their recs" }), { detail: 1 });
    await wait(STILL_MS + 200);
    fireEvent.click(document.querySelector(".batch-foot .btn-main")!, { detail: 1 });
    await second();
    expect(t.sent()).toEqual([["Q901", "Q902"]]);
    await wait(STILL_MS + 200);
    fireEvent.click(document.querySelector(".dc-option")!, { detail: 1 });
    await waitFor(() => expect(t.sent()).toEqual([["Q901", "Q902"], ["Q903"]]));
  }, 20000);
});

test("words to DECIDE whose reply comes after an answer do not take its Undo off the foot: one u still takes it back", async () => {
  typing = true;
  let typed = () => {};
  const t = await start({}, { input: () => new Promise((ok) => (typed = () => ok({ ok: true, typed: "x" } as never))) });
  await openIt();
  fireEvent.change(box(), { target: { value: "What does it cost?" } });
  fireEvent.click(screen.getByRole("button", { name: /Ask DECIDE|Send/ }), { detail: 0 });
  await wait(50);
  box().blur();
  fireEvent.click(document.querySelector(".oc-option")!, { detail: 0 });
  await waitFor(() => expect(bar().textContent).toContain("Goes to DECIDE"));
  await act(async () => typed());
  await waitFor(() => expect(bar().textContent).toContain("Typed into DECIDE: What does it cost?"));
  expect(bar().textContent).toContain("Goes to DECIDE");
  key("u");
  await waitFor(() => expect(t.wrote("undoAnswer")).toEqual([["e1"]]));
});

test("Undo while the answer is being typed: never called gone, since it may still turn out as not sent", async () => {
  const t = await start({}, { undoAnswer: async () => ({ ok: true, undone: false, state: "sending" }) });
  await openIt();
  key("a");
  await waitFor(() => expect(bar().textContent).toContain("Q901"));
  key("u");
  await waitFor(() => expect(bar().textContent).toContain("being typed right now"));
  expect(bar().textContent).not.toContain("has gone");
  expect(box().value).toBe("");
  t.h.entries = t.h.entries.map((e) => ({ ...e, state: "not-sent" as const, leavesIn: null, reason: "DECIDE is busy." }));
  await waitFor(() => expect(bar().textContent).toContain("DECIDE is busy."), { timeout: 5000 });
  expect(bar().textContent).not.toContain("being typed right now");
}, 10000);

test("a review covered by a call while it is being sent: a refusal shows at the foot", async () => {
  let no = (_: unknown) => {};
  await start({}, { putAnswer: () => new Promise((_ok, bad) => (no = bad)) }, true);
  for (const id of ["Q901", "Q902"]) fireEvent.click(screen.getByRole("checkbox", { name: `Tick ${id}` }));
  fireEvent.click(screen.getByRole("button", { name: "Take their recs" }), { detail: 0 });
  await wait(700);
  fireEvent.click(document.querySelector(".batch-foot .btn-main")!, { detail: 0 });
  await waitFor(() => expect(document.querySelector(".batch-foot .btn-main")!.textContent).toBe("Sending..."));
  fireEvent.click(opener("Q903"), { detail: 0 });
  await waitFor(() => expect(document.querySelector(".oc-option")).not.toBeNull());
  await act(async () => no(new ApiError(409, "not_in_a_batch", "Nothing was sent. Q901 is out of date.")));
  await waitFor(() => expect(bar().textContent).toContain("Q901 is out of date"));
}, 10000);

test("a review closed while it is being sent: a refusal shows at the foot, and a review opened since then stays", async () => {
  let end = { ok: (_: { entry: AnswerEntry }) => {}, no: (_: unknown) => {} };
  await start({}, { putAnswer: () => new Promise((ok, no) => (end = { ok, no })) }, true);
  const ask = () => fireEvent.click(screen.getByRole("button", { name: "Take their recs" }), { detail: 0 });
  const go = async () => {
    await wait(700); // a review that just opened does not take its Enter yet
    fireEvent.click(document.querySelector(".batch-foot .btn-main")!, { detail: 0 });
    await waitFor(() => expect(document.querySelector(".batch-foot .btn-main")!.textContent).toBe("Sending..."));
  };
  for (const id of ["Q901", "Q902"]) fireEvent.click(screen.getByRole("checkbox", { name: `Tick ${id}` }));
  ask();
  await go();
  fireEvent.click(screen.getByRole("button", { name: /^Cancel/ }), { detail: 0 });
  await act(async () => end.no(new ApiError(409, "not_in_a_batch", "Nothing was sent. Q901 is out of date.")));
  await waitFor(() => expect(bar().textContent).toContain("Q901 is out of date"));
  ask();
  await go();
  ask();
  await act(async () => end.ok({ entry: { id: "e9", state: "waiting", typed: "x", leavesIn: 10, at: 0, stateAt: null, ago: 0, reason: null, unrecorded: false, items: [] } }));
  await wait(50);
  expect(document.querySelector(".item-batch")).not.toBeNull();
}, 10000);

test("Undo of an answer the hub had just refused to send does not say it has gone", async () => {
  await start({}, { undoAnswer: async () => ({ ok: true, undone: false, state: "not-sent" }) });
  await openIt();
  key("a");
  await waitFor(() => expect(bar().textContent).toContain("Q901"));
  key("u");
  await waitFor(() => expect(bar().textContent).toContain("nothing to undo"));
  expect(box().value).toBe("");
});

test("an answer that was taken back while its lost reply was asked for again leaves the call free", async () => {
  const back: AnswerEntry = {
    id: "e1", state: "undone", typed: "901a", leavesIn: null, at: 0, stateAt: null, ago: 0, reason: null, unrecorded: false,
    items: [{ id: "Q901", letter: "a", text: null, says: null, version: "v", summary: null, recorded: null }],
  };
  await start({}, { putAnswer: async () => ({ entry: back }) });
  await openIt();
  fireEvent.click(option(/yes, today/), { detail: 1 });
  await waitFor(() => expect(view()!.textContent).toContain("It was taken back"));
  expect(option(/yes, today/).disabled).toBe(false);
});

test("a hub that asks for a doubtful answer twice and gets the first one's end: it is not called on its way", async () => {
  const bad: AnswerEntry = {
    id: "e1", state: "not-sent", typed: "901a", leavesIn: null, at: 0, stateAt: null, ago: 0, reason: "DECIDE is not running.", unrecorded: false,
    items: [{ id: "Q901", letter: "a", text: null, says: null, version: "v", summary: null, recorded: null }],
  };
  await start({}, { putAnswer: async () => ({ entry: bad }) });
  await openIt();
  fireEvent.click(option(/yes, today/), { detail: 1 });
  await waitFor(() => expect(view()!.textContent).toContain("DECIDE is not running."));
  expect(title()).toBe("Q901");
  expect(option(/yes, today/).disabled).toBe(false);
});

test("in the chat, a card whose pick posts or is out of date opens the call and answers nothing", async () => {
  const t = await start({ facts: facts({ posts: ["a"], alone: "can post outside the fleet" }) });
  const card = await waitFor(() => screen.getByRole("region", { name: "Call Q901" }), { timeout: 4000 });
  fireEvent.click(within(card).getAllByRole("button")[0]!, { detail: 1 });
  await waitFor(() => expect(title()).toBe("Q901"));
  expect([t.wrote("putAnswer"), t.wrote("answer")]).toEqual([[], []]);
});

describe("the page moved under the mouse", () => {
  let y = 100;
  const Page = (p: { did: string[] }) => {
    const root = useRef<HTMLDivElement>(null);
    const on = useStillClicks(root, () => p.did.push("refused"));
    return (
      <div ref={root} {...on}>
        <button className="oc-option" onClick={() => p.did.push("sent")}>go</button>
        <button className="btn" onClick={() => p.did.push("undo")}>Undo</button>
      </div>
    );
  };
  const show = () => {
    const did: string[] = [];
    render(<Page did={did} />);
    for (const b of screen.getAllByRole("button")) b.getBoundingClientRect = () => ({ x: 10, y, left: 10, top: y, width: 80, height: 30, right: 90, bottom: y + 30 }) as DOMRect;
    return did;
  };
  const go = () => screen.getByText("go");
  beforeEach(() => void (y = 100));

  test("a click on a button that moved a moment ago does nothing and says so; later, by key, or on Undo it works", async () => {
    const did = show();
    await wait(STILL_MS + 200);
    fireEvent.click(go(), { detail: 1 });
    y = 196; // a banner came in above
    fireEvent.click(go(), { detail: 1 });
    fireEvent.click(screen.getByText("Undo"), { detail: 1 });
    fireEvent.click(go(), { detail: 0 });
    expect(did).toEqual(["sent", "refused", "undo", "sent"]);
    await wait(STILL_MS + 200);
    fireEvent.click(go(), { detail: 1 });
    expect(did.at(-1)).toBe("sent");
  });

  test("a list the human scrolled is no surprise", async () => {
    const did = show();
    await wait(STILL_MS + 200);
    const root = go().parentElement!;
    fireEvent.wheel(root);
    root.scrollTop = 60;
    y = 40;
    fireEvent.click(go(), { detail: 1 });
    expect(did).toEqual(["sent"]);
  });

  test("a flick that goes on after the finger left is the human's own scroll; one the page makes is not", async () => {
    const did = show();
    await wait(STILL_MS + 200);
    const root = go().parentElement!;
    const roll = async () => {
      for (let i = 0; i < 20; i++) {
        root.scrollTop += 20;
        y -= 20;
        fireEvent.scroll(root);
        await wait(50);
      }
    };
    fireEvent.mouseDown(root, { button: 2 }); // its menu takes the mouseup
    await roll();
    fireEvent.click(go(), { detail: 1 });
    await wait(STILL_MS + 200);
    fireEvent.touchMove(root);
    await roll();
    fireEvent.click(go(), { detail: 1 });
    await wait(STILL_MS + 200);
    await roll();
    fireEvent.click(go(), { detail: 1 });
    expect(did).toEqual(["refused", "sent", "refused"]);
  }, 10000);

  test("a held Enter presses a button once", () => {
    show();
    expect(fireEvent.keyDown(go(), { key: "Enter" })).toBe(true);
    expect(fireEvent.keyDown(go(), { key: "Enter", repeat: true })).toBe(false);
  });
});
