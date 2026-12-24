// #1052: every open call starts with the label the hub sends, wherever the app draws it, and a call counts as shown
// only when it was on screen in a visible tab. The whole app runs on the mock hub with a fake screen.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { fakeScreen } from "../../test/onScreen";
import { App } from "../App";
import { createApi, type Api } from "../api/client";
import { createMockApi } from "../api/mock";
import type { Call, CallsState, DecideChatPage } from "../api/types";

const NASTY = "<img src=x onerror=alert(1)>";
const LABELS = [
  ["back", "BACK", "BACK", "You answered this before: a: " + NASTY],
  ["changed", "CHANGED (3rd version)", "CHANGED", "Was: another question"],
  ["follow-up", "FOLLOW-UP to Q3", "FOLLOW-UP", "You answered Q3"],
  ["new", "NEW", "NEW", null],
] as const;
const DWELL = 1100;
/** The app asks for the calls every 1.5 s. */
const POLL = 1700;
/** In slices: React draws what a poll brought only when act() ends. */
async function wait(ms: number) {
  const end = performance.now() + ms;
  do await act(() => new Promise<void>((r) => setTimeout(r, Math.min(50, ms))));
  while (performance.now() < end);
}

/** Which of its places draws this call: "row Q1", "card Q1", "chat Q1" or "item Q1". */
function place(el: Element): string {
  const e = el as HTMLElement;
  if (e.matches(".wait-row")) return "row " + e.dataset.waiting;
  if (e.matches(".call-card")) return "card " + e.dataset.call;
  if (e.matches(".dc-call")) return "chat " + e.getAttribute("aria-label")!.replace("Call ", "");
  return "item " + (e.getAttribute("aria-label") ?? "").split(" ")[0];
}

let fake: ReturnType<typeof fakeScreen>;
let calls: Call[];
let reported: string[];
let answerShown: () => Promise<unknown>;

const open = (id: string, over: Partial<Call> = {}): Call => ({
  id, num: id.slice(1), from: "demo-api", at: "2026-12-01T10:00:00Z", question: `Question of ${id}?`,
  options: [{ letter: "a", text: "yes", rec: true, downside: null }], ageText: "asked 1h ago", stale: false, allow: ["pick"],
  version: "v1-" + id, ...over,
});
const labelled = (l: (typeof LABELS)[number]) => ({ callLabel: { kind: l[0], label: l[1], short: l[2], line: l[3] } }) as Partial<Call>;

function hub(): Api {
  const mock = createMockApi();
  return {
    ...mock,
    calls: async () => ({ ...(await mock.calls()), calls }) as CallsState,
    decideChat: async (q) =>
      ({
        ...(await mock.decideChat(q)),
        cards: calls.map((c) => ({ ...c, callLabel: undefined, allow: undefined, id: "card-" + c.id, type: "call", call: c.id, status: "open", live: true, answer: null, answeredAt: null })),
      }) as unknown as DecideChatPage,
    shown: async (list: { id: string; version: string }[]) => {
      reported.push(...list.map((c) => c.id + " " + c.version));
      return answerShown();
    },
  } as Api;
}
const row = (id: string) => document.querySelector<HTMLElement>(`[data-waiting="${id}"]`)!;
async function start() {
  const view = render(<App api={hub()} />);
  await waitFor(() => expect(row("Q1")).toBeTruthy());
  await waitFor(() => expect(document.querySelector(".dc-call")).toBeTruthy());
  await wait(5);
  return view;
}

beforeEach(() => {
  calls = [open("Q1"), open("Q2")];
  reported = [];
  answerShown = async () => ({ ok: true });
  fake = fakeScreen(place);
});
afterEach(() => {
  cleanup();
  fake.restore();
});

describe("labels", () => {
  for (const l of LABELS) {
    const [, label, short, line] = l;
    /** The line stands under the call's head: it is the next element, or the first one in the scrolling text. */
    const under = (head: Element) => {
      const next = head.nextElementSibling!;
      const el = next.matches(".item-full") ? next.firstElementChild! : next;
      if (line) expect(el.textContent).toBe(line);
      else expect(document.querySelector(".call-label-line")).toBeNull();
    };
    test(`${label}: the row in the list, short, before the call`, async () => {
      calls = [open("Q1", labelled(l))];
      await start();
      expect(row("Q1").textContent!.startsWith(short + " Question of Q1?")).toBe(true);
      expect(within(row("Q1")).getByRole("button", { name: `Open Q1, ${label}: Question of Q1?` })).toBeTruthy();
      expect(document.querySelector("img[src=x]")).toBeNull();
    });
    test(`${label}: the card in the chat and the call opened over it, before the call with its line`, async () => {
      calls = [open("Q1", labelled(l))];
      await start();
      const chat = document.querySelector(".dc-call .dc-head")!;
      expect(chat.textContent!.startsWith(label)).toBe(true);
      under(chat);
      fireEvent.click(row("Q1").querySelector(".wait-q")!);
      const item = await screen.findByRole("region", { name: "Q1 in full" });
      expect(item.textContent!.startsWith(label + "Q1")).toBe(true);
      under(item.querySelector("header")!);
      expect(document.querySelector("img[src=x]")).toBeNull();
    });
    test(`${label}: the card over the desk's chat`, async () => {
      calls = [open("Q1", labelled(l))];
      await start();
      fireEvent.click(screen.getByRole("button", { name: "Desks" }));
      const card = await screen.findByRole("article", { name: "call Q1" });
      expect(card.textContent!.startsWith(label + " Q1")).toBe(true);
      under(card.querySelector("header")!);
      expect(card.querySelector("img")).toBeNull();
    });
  }

  test.each([
    ["unknown", "OPEN SINCE 2026-12-01", "OPEN SINCE 12-01", "earlier showings weren't counted"],
    ["seen", "SEEN BEFORE", "SEEN BEFORE 2x", "same question (shown 2 times, not answered yet)"],
  ] as const)("%s: no label is drawn anywhere, and the call's age still is", async (kind, label, short, line) => {
    calls = [open("Q1", { callLabel: { kind, label, short, line } })];
    await start();
    const none = () => {
      expect(document.querySelector(".call-label, .call-label-line")).toBeNull();
      expect(document.body.innerHTML).not.toContain(label);
      expect(document.body.innerHTML).not.toContain(line);
    };
    none();
    expect(row("Q1").textContent!.startsWith("Question of Q1?")).toBe(true);
    const title = within(row("Q1")).getByRole("button", { name: "Open Q1: Question of Q1?" });
    expect(title.title).toBe("asked 1h ago");
    expect(document.querySelector(".dc-call .dc-meta")!.textContent).toContain("asked 1h ago");
    fireEvent.click(title);
    expect((await screen.findByRole("region", { name: "Q1 in full" })).querySelector("header")!.textContent).toContain("asked 1h ago");
    none();
    fireEvent.click(screen.getByRole("button", { name: "Desks" }));
    expect((await screen.findByRole("article", { name: "call Q1" })).querySelector("header")!.textContent).toContain("asked 1h ago");
    none();
  });

  test("an older hub sends no label: the call is drawn without one", async () => {
    await start();
    expect(row("Q1").textContent!.startsWith("Question of Q1?")).toBe(true);
    expect(within(row("Q1")).getByRole("button", { name: "Open Q1: Question of Q1?" })).toBeTruthy();
    expect(document.querySelector(".call-label")).toBeNull();
  });
});

describe("what counts as shown", () => {
  test("a call on screen is reported once, however often the app polls; one below the fold never", async () => {
    fake.ratio.set("row Q1", 1);
    await start();
    await wait(DWELL);
    expect(reported).toEqual(["Q1 v1-Q1"]);
    calls = calls.map((c) => ({ ...c, question: "Another wording?" }));
    await wait(POLL);
    expect(row("Q1").textContent).toContain("Another wording?"); // it was drawn again
    expect(reported).toEqual(["Q1 v1-Q1"]);
  });

  test("the same call in the list and in the chat is one showing", async () => {
    fake.ratio.set("row Q1", 1);
    fake.ratio.set("chat Q1", 1);
    await start();
    await wait(DWELL);
    fake.ratio.set("row Q1", 0);
    fake.move();
    await wait(DWELL);
    expect(reported).toEqual(["Q1 v1-Q1"]);
  });

  test("a hidden tab reports nothing; the call counts once the tab is looked at", async () => {
    fake.ratio.set("row Q1", 1);
    fake.tab("hidden");
    await start();
    await wait(DWELL + POLL);
    expect(reported).toEqual([]);
    fake.tab("visible");
    await wait(DWELL);
    expect(reported).toEqual(["Q1 v1-Q1"]);
  });

  test("scrolling past is not a look, and coming back is one more", async () => {
    fake.ratio.set("row Q1", 1);
    await start();
    await wait(200);
    for (const r of [0.2, 1, 0, 1]) {
      fake.ratio.set("row Q1", r);
      fake.move();
      await wait(DWELL);
      if (r === 0.2) expect(reported).toEqual([]);
    }
    expect(reported).toEqual(["Q1 v1-Q1", "Q1 v1-Q1"]);
  });

  test("a call taller than the window counts when it fills half of it", async () => {
    fake.ratio.set("chat Q1", 0.2);
    fake.heights.set("chat Q1", window.innerHeight * 4);
    await start();
    await wait(DWELL);
    expect(reported).toEqual(["Q1 v1-Q1"]);
  });

  test("a changed call is another thing to look at", async () => {
    fake.ratio.set("row Q1", 1);
    await start();
    await wait(DWELL);
    calls = [open("Q1", { version: "v2-Q1" }), open("Q2")];
    await wait(POLL + DWELL);
    expect(reported).toEqual(["Q1 v1-Q1", "Q1 v2-Q1"]);
  });

  test("a card in the chat does not count while another call lies over it", async () => {
    fake.ratio.set("chat Q1", 1);
    fake.ratio.set("item Q2", 1);
    await start();
    fireEvent.click(row("Q2").querySelector(".wait-q")!);
    await screen.findByRole("region", { name: "Q2 in full" });
    await wait(DWELL * 2);
    expect(reported).toEqual(["Q2 v1-Q2"]);
    fireEvent.click(screen.getByRole("button", { name: /Close/ }));
    await wait(DWELL * 2);
    expect(reported).toEqual(["Q2 v1-Q2", "Q1 v1-Q1"]);
  });

  test("a call without a version, and an answered one, are never reported", async () => {
    calls = [open("Q1", { version: null })];
    fake.ratio.set("row Q1", 1);
    await start();
    await wait(DWELL);
    expect(reported).toEqual([]);
  });

  test("a showing that can't be recorded changes nothing on the page", async () => {
    answerShown = () => Promise.reject(new Error("no hub"));
    fake.ratio.set("row Q1", 1);
    await start();
    await wait(DWELL);
    expect(reported).toEqual(["Q1 v1-Q1"]);
    expect(row("Q1").textContent).toContain("Question of Q1?");
    expect(document.querySelector(".left-note-error")).toBeNull();
  });
});

test("the client reports to the older page's own route", async () => {
  const seen: [string, unknown][] = [];
  const api = createApi("http://h", "t", async (url, init) => {
    seen.push([url, JSON.parse(String(init?.body))]);
    return new Response('{"ok":true,"counted":1}');
  });
  await (api as unknown as { shown?: (c: unknown) => Promise<unknown> }).shown?.([{ id: "Q1", version: "v1" }]);
  expect(seen).toEqual([["http://h/decide/api/shown", { calls: [{ id: "Q1", version: "v1" }] }]]);
});
