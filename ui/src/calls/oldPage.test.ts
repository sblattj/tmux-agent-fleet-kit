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
let more: object; // what the hub says besides the open calls (#1069)
const stateOf = (open: C[]) => ({ open, called: [], openCount: open.length, calledCount: 0, desk: "d", snoozed: 0, ...more });

let screen: ReturnType<typeof fakeScreen>;
let posts: { path: string; body: { calls?: { id: string; version: string }[] } }[];
let push: (open: C[]) => void;
let refreshRows: unknown[];
let replies: Record<string, () => Response>;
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
      if (replies[path]) return replies[path]!();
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
  replies = {};
  more = {};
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

describe("#1069: snoozed calls", () => {
  const $ = (id: string) => document.getElementById(id)!;
  const away = (id: string, over: object = {}) => ({
    id, question: `Question of ${id}? ${NASTY}`, summary: null, from: "lane-a", topic: "demo", kind: "time", until: "2026-12-02T14:02:00Z",
    back: "back Wed 2026-12-02 09:02 EST", token: "t-" + id, canReturn: true, ...over,
  });
  const has = (...rows: object[]) => (more = { snoozed: rows.length, snoozedCalls: rows, snoozePresets: ["3h", "mon 9am"] });
  const json = (body: object, status = 200) => () => new Response(JSON.stringify(body), { status });
  const sent = (path: string) => posts.filter((p) => p.path === path).map((p) => p.body as object);
  const rows = () => [...document.querySelectorAll("#snoozed .away b")].map((b) => b.textContent);
  const key = (el: HTMLElement, k: string) => el.dispatchEvent(new window.KeyboardEvent("keydown", { key: k, bubbles: true, cancelable: true }));
  const type = (el: HTMLElement, text: string) => {
    (el as HTMLInputElement).value = text;
    el.dispatchEvent(new window.Event("input", { bubbles: true }));
  };

  test("the count opens the list; a bring-back keeps the row in its place and leaves the focus on it", async () => {
    has(away("Q1"), away("Q2"));
    replies["/api/unsnooze"] = json({ ok: true, id: "Q1", text: "Q1 is back in the open calls." });
    await start([card("Q9")]);
    expect($("btn-snoozed").textContent).toBe("+2 snoozed");
    expect($("snoozed").hidden).toBe(true);
    $("btn-snoozed").click();
    expect(rows()).toEqual(["Q1", "Q2"]);
    expect($("snoozed").textContent).toContain("back Wed 2026-12-02 09:02 EST");
    expect($("snoozed").querySelector("img")).toBeNull();
    $("back-Q1").focus();
    $("back-Q1").click();
    await wait(5);
    has(away("Q2"));
    push([card("Q9"), card("Q1")]);
    expect(rows()).toEqual(["Q1", "Q2"]);
    expect($("btn-snoozed").textContent).toBe("+1 snoozed");
    expect($("snoozed").textContent).toContain("Q1 is back in the open calls.");
    expect(document.activeElement!.id).toBe("back-Q1");
    $("back-Q1").click();
    expect(sent("/api/unsnooze")).toEqual([{ id: "Q1", token: "t-Q1" }]);
  });

  test("answered elsewhere: it says so; refused: the hub's words", async () => {
    has(away("Q1"), away("Q2"));
    replies["/api/unsnooze"] = json({ error: "Q2 was already answered." }, 409);
    await start([]);
    $("btn-snoozed").click();
    $("back-Q2").click();
    await wait(5);
    expect($("snoozed").textContent).toContain("Q2 was already answered.");
    has();
    push([]);
    expect(rows()).toEqual(["Q1", "Q2"]);
    expect($("snoozed").textContent).toContain("No longer snoozed");
  });

  test("a hub that only counts them: one plain line, and no picker", async () => {
    more = { snoozed: 2 };
    await start([card("Q1", { allow: ["pick", "snooze"] })]);
    $("btn-snoozed").click();
    expect($("snoozed").textContent).toBe("This hub can't list its snoozed calls. Update the fleet kit and restart fleet ui.");
    expect(document.getElementById("until-Q1")).toBeNull();
  });

  test("typed words and the focus live through a push; a bad time is said; Enter snoozes and says when", async () => {
    has();
    const open = [card("Q1", { allow: ["pick", "own", "snooze"] })];
    await start(open);
    $("until-Q1").click();
    expect(document.activeElement!.id).toBe("when-Q1");
    type($("when-Q1"), "soon");
    push(open);
    expect(($("when-Q1") as HTMLInputElement).value).toBe("soon");
    expect(document.activeElement!.id).toBe("when-Q1");
    replies["/api/snooze"] = json({ error: "I can't read the time 'soon'." }, 400);
    key($("when-Q1"), "Enter");
    await wait(5);
    expect($("Q1").querySelector("[role=alert]")!.textContent).toBe("I can't read the time 'soon'.");
    type($("when-Q1"), "17:30");
    replies["/api/snooze"] = json({ ok: true, id: "Q1", text: "Q1 snoozed until Wed 2026-12-02 17:30 EST." });
    key($("when-Q1"), "Enter");
    await wait(5);
    push([]);
    expect($("said").textContent).toContain("Q1 snoozed until Wed 2026-12-02 17:30 EST.");
    expect(sent("/api/snooze")).toEqual([{ id: "Q1", when: "soon" }, { id: "Q1", when: "17:30" }]);
    expect(posts.some((p) => p.path === "/api/answer")).toBe(false);
  });

  test("a redraw keeps another card's half-typed answer and what it said, until that call changes", async () => {
    has();
    const own = (id: string, over = {}) => card(id, { allow: ["pick", "own", "edit", "snooze"], ...over });
    await start([own("Q1"), own("Q2")]);
    const box = () => $("own-Q2") as HTMLInputElement;
    replies["/api/snooze"] = json({ error: "made-up refusal" }, 400);
    const one = [...$("Q2").querySelectorAll("button")].find((b) => b.textContent === "Snooze 1d")!;
    one.click();
    await wait(5);
    type(box(), "half an ans");
    $("until-Q1").click();
    expect(box().value).toBe("half an ans");
    expect($("Q2").querySelector(".status")!.textContent).toBe("made-up refusal");
    box().focus();
    push([own("Q1"), own("Q2")]);
    expect([box().value, document.activeElement!.id]).toEqual(["half an ans", "own-Q2"]);
    push([own("Q1"), own("Q2", { pickVersion: "v2" })]);
    expect(box().value).toBe("");
  });

  test("a rec being edited is still sent as an edit after a redraw", async () => {
    has();
    await start([card("Q1", { allow: ["pick", "own", "edit", "snooze"] }), card("Q2", { allow: ["snooze"] })]);
    [...$("Q1").querySelectorAll("button")].find((b) => b.textContent === "Edit rec")!.click();
    $("until-Q2").click();
    key($("own-Q1"), "Enter");
    await wait(5);
    expect(sent("/api/pick")).toEqual([{ id: "Q1", pickVersion: "v1-Q1", text: "yes", kind: "edit" }]);
  });

  for (const [name, id] of [["the picker", "preset-Q1-0"], ["Snooze 1d", null]] as const)
    test(`refused as the call was answered: ${name}'s words outlive the card`, async () => {
      has();
      await start([card("Q1", { allow: ["snooze"] })]);
      replies["/api/snooze"] = json({ error: "already answered" }, 409);
      if (id) $("until-Q1").click();
      (id ? $(id) : [...$("Q1").querySelectorAll("button")].find((b) => b.textContent === "Snooze 1d")!).click();
      await wait(5);
      expect($("Q1").textContent).toContain("already answered");
      push([]);
      expect($("said").textContent).toContain("Q1 was not snoozed: already answered");
    });

  test("a topic: only the calls on the page that can be snoozed", async () => {
    has();
    replies["/api/snooze"] = json({ ok: true, text: "topic Docs: Q1 Q2 snoozed until later." });
    await start([card("Q1", { allow: ["snooze"], topic: "Docs" }), card("Q2", { allow: ["snooze"], topic: "docs" }), card("Q3", { topic: "docs" })]);
    $("until-Q1").click();
    $("all-Q1").click();
    $("preset-Q1-1").click();
    await wait(5);
    expect(sent("/api/snooze")).toEqual([{ topic: "Docs", ids: ["Q1", "Q2"], when: "mon 9am" }]);
  });
});
