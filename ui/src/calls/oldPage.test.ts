// #1052 on the older decisions page (lib/decisions-ui.html), which has no build and no test runner of its own: its body
// and script run here as they are, with a fake hub and a fake screen.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { fakeScreen } from "../../test/onScreen";

const html = readFileSync(join(import.meta.dir, "../../../lib/decisions-ui.html"), "utf8");
const script = /<script>([\s\S]*)<\/script>/.exec(html)![1]!;
const body = /<body>([\s\S]*?)<script>/.exec(html)![1]!;
const NASTY = "<img src=x onerror=alert(1)>";
const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));
const DWELL = 1100;

const LABELS = [
  ["back", "BACK", "BACK", "You answered this before: a: " + NASTY],
  ["changed", "CHANGED (3rd version)", "CHANGED", "Was: another question"],
  ["seen", "SEEN BEFORE", "SEEN", "You saw it before"],
  ["follow-up", "FOLLOW-UP to Q3", "FOLLOW-UP", "You answered Q3"],
  ["unknown", "OPEN SINCE Dec 1", "OPEN", "It may have been shown"],
  ["new", "NEW", "NEW", null],
] as const;
const card = (id: string, over: object = {}) => ({
  id, from: "lane-a", ago: "1h ago", question: "Question of " + id + "?", options: [{ letter: "a", text: "yes", rec: true }], allow: ["pick"],
  alsoAskedBy: [], dupIds: [], pickVersion: "v1-" + id, ...over,
});
type C = ReturnType<typeof card>;
const stateOf = (open: C[]) => ({ open, called: [], openCount: open.length, calledCount: 0, desk: "d", snoozed: 0 });

let screen: ReturnType<typeof fakeScreen>;
let posts: { path: string; body: { calls?: { id: string; version: string }[] } }[];
let push: (open: C[]) => void;
let refreshRows: unknown[];
let realFetch: typeof fetch;
let answerShown: () => Promise<Response>;

async function start(open: C[]) {
  document.body.innerHTML = body;
  let listener: (ev: { data: string }) => void = () => {};
  class FakeEvents {
    addEventListener(_: string, fn: typeof listener) {
      listener = fn;
    }
  }
  Object.defineProperty(window, "EventSource", { configurable: true, writable: true, value: FakeEvents });
  Object.defineProperty(globalThis, "EventSource", { configurable: true, writable: true, value: FakeEvents });
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    const path = String(url).split("?")[0]!;
    if (init?.method === "POST") {
      posts.push({ path, body: JSON.parse(String(init.body)) });
      if (path === "/api/shown") return answerShown();
      return new Response("{}");
    }
    return new Response(JSON.stringify(path === "/api/refresh" ? { at: "now", rows: refreshRows, ungrounded: 0 } : stateOf(open)));
  }) as typeof fetch;
  new Function(script)();
  push = (cards) => listener({ data: JSON.stringify(stateOf(cards)) });
  await wait(5);
}
const shown = () => posts.filter((p) => p.path === "/api/shown").flatMap((p) => p.body.calls!.map((c) => c.id + " " + c.version));

beforeEach(() => {
  realFetch = globalThis.fetch;
  posts = [];
  refreshRows = [];
  answerShown = async () => new Response('{"ok":true}');
  screen = fakeScreen((el) => el.id);
});
afterEach(() => {
  push([]); // no card left, so no timer of this page outlives its test
  screen.restore();
  globalThis.fetch = realFetch;
  document.body.innerHTML = "";
});

describe("labels", () => {
  for (const [kind, label, short, line] of LABELS)
    test(`${label}: before the call, its line under it, as text`, async () => {
      await start([card("Q1", { callLabel: { kind, label, short, line } })]);
      const node = document.getElementById("Q1")!;
      expect(node.textContent!.startsWith(label + "Q1")).toBe(true);
      expect(node.querySelector(".lab")!.className).toBe("lab lab-" + kind);
      expect(node.querySelector(".top")!.nextElementSibling!.textContent === line).toBe(line !== null);
      expect(node.querySelector("img")).toBeNull();
    });

  test("an older hub sends no label: the card is drawn without one", async () => {
    await start([card("Q1")]);
    expect(document.getElementById("Q1")!.textContent!.startsWith("Q1")).toBe(true);
  });

  test("a call in the refresh results has its label too", async () => {
    refreshRows = [{ id: "Q1", from: "lane-a", question: "Question of Q1?", state: "pending", b: { kind: "x", source: "y", quote: "z" } }];
    await start([card("Q1", { callLabel: { kind: "back", label: "BACK", short: "BACK", line: "You answered this before" } })]);
    document.getElementById("nav-refresh")!.click();
    await wait(5);
    expect(document.querySelector("#refresh-rows .card")!.textContent!.startsWith("BACKQ1from lane-aYou answered this before")).toBe(true);
  });
});

describe("what counts as shown", () => {
  test("a call that stays on screen is reported once, however often the page redraws; one below the fold never", async () => {
    screen.ratio.set("Q1", 1);
    await start([card("Q1"), card("Q2")]);
    for (let i = 0; i < 6; i++) {
      push([card("Q1"), card("Q2")]);
      await wait(DWELL / 4);
    }
    expect(shown()).toEqual(["Q1 v1-Q1"]);
    push([card("Q1"), card("Q2")]);
    await wait(DWELL);
    expect(shown()).toEqual(["Q1 v1-Q1"]);
  });

  test("a hidden tab reports nothing; the call counts once the tab is looked at", async () => {
    screen.ratio.set("Q1", 1);
    screen.tab("hidden");
    await start([card("Q1")]);
    push([card("Q1")]);
    await wait(DWELL);
    expect(shown()).toEqual([]);
    screen.tab("visible");
    await wait(DWELL);
    expect(shown()).toEqual(["Q1 v1-Q1"]);
  });

  test("scrolling past is not a look, and coming back is one more", async () => {
    screen.ratio.set("Q1", 1);
    await start([card("Q1")]);
    await wait(200);
    screen.ratio.set("Q1", 0.2);
    screen.move();
    await wait(DWELL);
    expect(shown()).toEqual([]);
    for (const r of [1, 0, 1]) {
      screen.ratio.set("Q1", r);
      screen.move();
      await wait(DWELL);
    }
    expect(shown()).toEqual(["Q1 v1-Q1", "Q1 v1-Q1"]);
  });

  test("a call taller than the window counts when it fills half of it", async () => {
    screen.ratio.set("Q1", 0.2);
    screen.heights.set("Q1", window.innerHeight * 4);
    await start([card("Q1")]);
    await wait(DWELL);
    expect(shown()).toEqual(["Q1 v1-Q1"]);
  });

  test("a changed call is another thing to look at", async () => {
    screen.ratio.set("Q1", 1);
    await start([card("Q1")]);
    await wait(DWELL);
    push([card("Q1", { pickVersion: "v2-Q1" })]);
    await wait(DWELL);
    expect(shown()).toEqual(["Q1 v1-Q1", "Q1 v2-Q1"]);
  });

  test("a call that can't be recorded is still drawn, and says nothing", async () => {
    answerShown = () => Promise.reject(new Error("no hub"));
    screen.ratio.set("Q1", 1);
    await start([card("Q1")]);
    await wait(DWELL);
    expect(shown()).toEqual(["Q1 v1-Q1"]);
    expect(document.getElementById("Q1")!.querySelector(".err")).toBeNull();
  });
});
