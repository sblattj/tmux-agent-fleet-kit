// A call or draft over the chat (#989): the quick look, keeping it open, answering, and the box under it. All made up.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "../App";
import type { Api } from "../api/client";
import { createMockApi } from "../api/mock";
import { ApiError, type CallsState } from "../api/types";
import { recordingApi } from "../compose/fakeApi";
import { resetAnswers } from "./answers";
import { CHANGED_MS } from "./centre/ItemView";
import { resetSends } from "./centre/sends";
import { MOVED_MS } from "./left/Decisions";
import { LEAVE_MS, REST_MS } from "./usePeek";

beforeEach(() => {
  resetAnswers();
  resetSends();
});
afterEach(cleanup);

const wait = (ms: number) => act(() => Bun.sleep(ms));
const row = (key: string) => document.querySelector<HTMLElement>(`[data-item="${key}"]`)!;
const opener = (key: string) => row(key).querySelector<HTMLButtonElement>("[data-open]")!;
// Wait on `view() === null`: a failed expect on the element itself prints the whole page and takes seconds.
const view = () => document.querySelector<HTMLElement>(".item");
const title = () => view()?.querySelector("h2")?.textContent ?? null;
const chat = () => document.querySelector<HTMLElement>(".home-chat")!;
const box = () => screen.getByRole("textbox", { name: "Message DECIDE" }) as HTMLTextAreaElement;
const type = (text: string) => fireEvent.change(box(), { target: { value: text } });
const option = (name: RegExp) => within(view()!).getByRole("button", { name }) as HTMLButtonElement;
let x = 0;
const over = (el: Element) => fireEvent.mouseMove(el, { clientX: ++x, clientY: 5 });
const hover = async (key: string) => {
  over(opener(key));
  await wait(REST_MS + 30);
};
const away = async () => {
  over(document.querySelector(".home-centre")!);
  await wait(LEAVE_MS + 30);
};

async function start(more: Partial<Api> = {}) {
  let calls: CallsState = await createMockApi().calls();
  const { api, seen } = recordingApi({ calls: async () => calls, ...more });
  render(<App api={api} />);
  await waitFor(() => expect(row("call:Q901") && row("draft:draft-demo-1") && document.querySelector(".done-toggle")).toBeTruthy());
  fireEvent.click(document.querySelector(".done-toggle")!);
  expect(row("call:Q900")).toBeTruthy();
  const wrote = () => seen.filter((s) => ["answer", "input", "keys", "tell", "snooze", "snoozeDraft"].includes(s.fn));
  return { wrote, calls: () => calls, setCalls: (c: CallsState) => void (calls = c) };
}

describe("quick look", () => {
  for (const [key, name] of [["call:Q901", "Q901"], ["draft:draft-demo-1", "Draft 4"], ["call:Q900", "Q900"]] as const)
    test(`${key}: resting the mouse shows it, leaving brings the chat back, the box keeps its text`, async () => {
      const t = await start();
      type("half a thou");
      const textarea = box();
      await hover(key);
      expect(title()).toBe(name);
      expect(view()!.querySelector("button")).toBeNull(); // nothing to press in a quick look
      expect(chat().hasAttribute("inert")).toBe(true);
      expect(box()).toBe(textarea);
      expect(box().value).toBe("half a thou");
      expect(view()!.contains(box())).toBe(false);
      await away();
      expect(view()).toBeNull();
      expect(chat().hasAttribute("inert")).toBe(false);
      expect(box().value).toBe("half a thou");
      expect(t.wrote()).toEqual([]);
    });

  test("a mouse that only passes by shows nothing", async () => {
    await start();
    over(opener("call:Q901"));
    await wait(REST_MS / 3);
    over(document.querySelector(".home-centre")!);
    await wait(REST_MS + LEAVE_MS + 50);
    expect(view()).toBeNull();
  });

  test("from one row to the next the chat does not come back in between", async () => {
    await start();
    await hover("call:Q901");
    over(document.querySelector(".home-left")!);
    await wait(LEAVE_MS / 3);
    over(opener("call:Q902"));
    expect(title()).toBe("Q901");
    await wait(REST_MS + 30);
    expect(title()).toBe("Q902");
  });

  test("rows that move under a resting mouse show nothing", async () => {
    await start();
    fireEvent.mouseMove(document.querySelector(".home-centre")!, { clientX: 900, clientY: 900 });
    fireEvent.mouseMove(opener("call:Q901"), { clientX: 900, clientY: 900 });
    await wait(REST_MS + 30);
    expect(view()).toBeNull();
  });

  test("Tab and the arrow keys look, Enter keeps it and goes there, Escape comes back to the row", async () => {
    await start();
    fireEvent.keyDown(document.body, { key: "Tab" });
    act(() => opener("call:Q901").focus());
    await wait(REST_MS + 30);
    expect(title()).toBe("Q901");
    fireEvent.keyDown(opener("call:Q901"), { key: "ArrowDown" });
    expect(document.activeElement).toBe(opener("call:Q902"));
    await wait(REST_MS + 30);
    expect(title()).toBe("Q902");
    fireEvent.click(opener("call:Q902"), { detail: 0 }); // what Enter does on a button
    expect(view()!.dataset.kept).toBe("true");
    expect(document.activeElement).toBe(view());
    fireEvent.keyDown(view()!, { key: "Escape" });
    expect(view()).toBeNull();
    expect(document.activeElement).toBe(opener("call:Q902"));
    await wait(REST_MS + 30);
    expect(view()).toBeNull(); // focus that the app moved itself is no look
  });
});

describe("kept open", () => {
  test("a click keeps it: another row under the mouse does not replace it, a click on one does", async () => {
    await start();
    type("half a thou");
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    await hover("draft:draft-demo-1");
    expect(title()).toBe("Q901");
    await away();
    expect(title()).toBe("Q901");
    fireEvent.click(opener("draft:draft-demo-1"), { detail: 1 });
    expect(title()).toBe("Draft 4");
    fireEvent.click(screen.getByRole("button", { name: /^Close/ }));
    expect(view()).toBeNull();
    expect(box().value).toBe("half a thou");
  });

  test("Escape from the box closes it and keeps the words and the focus there", async () => {
    await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    type("half a thou");
    act(() => box().focus());
    fireEvent.keyDown(box(), { key: "Escape" });
    expect(view()).toBeNull();
    expect(document.activeElement).toBe(box());
    expect(box().value).toBe("half a thou");
  });

  test("an option answers the call on screen, once, with the version on screen", async () => {
    const t = await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    await hover("call:Q902");
    const wanted = option(/wait for review/);
    fireEvent.click(wanted);
    fireEvent.click(wanted);
    fireEvent.click(option(/yes, today/));
    await waitFor(() => expect(view()!.textContent).toContain("typed"));
    fireEvent.click(row("call:Q901").querySelector(".wait-rec")!, { detail: 1 }); // nor from the list
    const version = t.calls().calls[0]!.version!;
    expect(t.wrote()).toEqual([{ fn: "answer", args: ["Q901", { letter: "b", version }] }]);
  });

  test("a call that changes while open: a click on its way to the old text sends nothing, a later one sends the new version", async () => {
    const t = await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    const [a, ...rest] = t.calls().calls;
    t.setCalls({ ...t.calls(), rev: "x2", calls: [{ ...a!, version: "v-new", question: "Ship the new docs page now?" }, ...rest] });
    await waitFor(() => expect(view()!.textContent).toContain("This call changed while it was open"), { timeout: 4000 });
    fireEvent.click(option(/yes, today/));
    expect(view()!.textContent).toContain("Nothing was sent");
    expect(t.wrote()).toEqual([]);
    await wait(CHANGED_MS + 20);
    fireEvent.click(option(/yes, today/));
    await waitFor(() => expect(t.wrote()).toEqual([{ fn: "answer", args: ["Q901", { letter: "a", version: "v-new" }] }]));
  });

  test("the hub refuses a stale answer: it says so and the buttons work again", async () => {
    await start({ answer: () => Promise.reject(new ApiError(409, "stale_version", "Q901 changed")) });
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    fireEvent.click(option(/yes, today/));
    await waitFor(() => expect(view()!.textContent).toContain("Q901 changed"));
    expect(option(/yes, today/).disabled).toBe(false);
  });

  test("a call that is closed elsewhere stays readable with nothing to press, and no other call takes its place", async () => {
    const t = await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    t.setCalls({ ...t.calls(), rev: "x3", calls: t.calls().calls.slice(1) });
    await waitFor(() => expect(view()!.textContent).toContain("Q901 is no longer open"), { timeout: 4000 });
    expect(title()).toBe("Q901");
    expect(within(view()!).getAllByRole("button").map((b) => b.textContent)).toEqual(["Close esc"]);
  });

  test("what is typed goes to DECIDE as it reads, whatever is shown, and never as an answer", async () => {
    const t = await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    type("not yet");
    fireEvent.click(screen.getByRole("button", { name: "Answer Q901 in my own words" }));
    expect(box().value).toBe("Q901: not yet");
    fireEvent.click(opener("call:Q902"), { detail: 1 });
    expect(view()!.textContent).toContain("answers call 901, not this one");
    fireEvent.click(screen.getByRole("button", { name: "Answer Q902 in my own words" }));
    expect(box().value).toBe("Q901: not yet"); // never re-aimed at another call
    fireEvent.keyDown(box(), { key: "Enter" });
    await waitFor(() => expect(t.wrote()).toEqual([{ fn: "input", args: ["DECIDE", "Q901: not yet", true] }]));
  });

  test("snooze closes it", async () => {
    const t = await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    fireEvent.click(option(/^Snooze 1d$/));
    await waitFor(() => expect(view() === null).toBe(true));
    expect(t.wrote().map((w) => w.args)).toEqual([["Q901", "1d"]]);
  });

  // By selector, not by role: a role query over the whole page is slow, and this one takes many steps.
  const until = () => view()!.querySelector<HTMLInputElement>('input[aria-label="snooze Q901 until"]')!;
  const openPicker = () => {
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    fireEvent.click(view()!.querySelector('button[aria-label="Snooze Q901 until..."]')!);
  };

  test("#1069: snooze until typed words closes it and says when, after the view is gone", async () => {
    const t = await start({ snooze: async (id) => ({ ok: true, id, snoozedUntil: "2026-12-02T14:02:00Z", text: "Q901 snoozed until Wed 2026-12-02 14:02 UTC." }) });
    openPicker();
    fireEvent.change(until(), { target: { value: "mon 9am" } });
    fireEvent.keyDown(until(), { key: "Enter" });
    await waitFor(() => expect(view() === null).toBe(true));
    expect(document.querySelector(".snooze-said")!.textContent).toContain("Q901 snoozed until Wed 2026-12-02 14:02 UTC.");
    expect(t.wrote().map((w) => w.args)).toEqual([["Q901", "mon 9am"]]);
  });

  test("#1069: a time the desk can't read is said and leaves it open", async () => {
    await start({ snooze: () => Promise.reject(new ApiError(400, "I can't read the time 'whenever'.")) });
    openPicker();
    fireEvent.change(until(), { target: { value: "whenever" } });
    fireEvent.keyDown(until(), { key: "Enter" });
    await waitFor(() => expect(view()!.querySelector("[role=alert]")?.textContent).toBe("I can't read the time 'whenever'."));
    expect(until().value).toBe("whenever");
  });

  test("#1069: Escape in the picker closes only the picker, and the focus goes back to its button", async () => {
    await start();
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    fireEvent.click(option(/^Snooze Q901 until/));
    fireEvent.keyDown(within(view()!).getByRole("textbox", { name: "snooze Q901 until" }), { key: "Escape" });
    expect(title()).toBe("Q901");
    expect(within(view()!).queryByRole("textbox", { name: "snooze Q901 until" })).toBeNull();
    expect(document.activeElement).toBe(option(/^Snooze Q901 until/));
  });

  test("no click in a draft sends it: the button only writes send N, and not over the human's words", async () => {
    const t = await start();
    fireEvent.click(opener("draft:draft-demo-1"), { detail: 1 });
    type("my words");
    await waitFor(() => expect(option(/Write "send 4"/)).toBeTruthy());
    fireEvent.click(option(/Write "send 4"/));
    expect(box().value).toBe("my words");
    type("");
    for (const b of within(view()!).getAllByRole("button").filter((e) => !/^(Close|Snooze)/.test(e.textContent!))) {
      fireEvent.click(b);
      fireEvent.doubleClick(b);
    }
    fireEvent.click(option(/Write "send 4"/));
    expect(box().value).toBe("send 4");
    expect(t.wrote()).toEqual([]);
  });

  describe("#1054: Snooze 1d on a draft", () => {
    const openDraft = async (more: Partial<Api> = {}) => {
      const t = await start(more);
      fireEvent.click(opener("draft:draft-demo-1"), { detail: 1 });
      return t;
    };

    test("snoozes this draft for a day, closes it and sends nothing", async () => {
      const t = await openDraft();
      fireEvent.click(option(/^Snooze 1d$/));
      await waitFor(() => expect(view() === null).toBe(true));
      expect(t.wrote()).toEqual([{ fn: "snoozeDraft", args: ["draft-demo-1", "1d"] }]);
    });

    test("a refusal is shown and the button works again", async () => {
      await openDraft({ snoozeDraft: () => Promise.reject(new ApiError(409, "refused", "draft-demo-1 is being sent right now")) });
      fireEvent.click(option(/^Snooze 1d$/));
      await waitFor(() => expect(view()!.textContent).toContain("being sent right now"));
      expect(option(/^Snooze 1d$/).disabled).toBe(false);
    });

    test("a hub that can't do it shows no button", async () => {
      const { snoozed: _, ...older } = await createMockApi().outbox();
      await openDraft({ outbox: async () => older });
      expect(within(view()!).queryByRole("button", { name: /Snooze/ })).toBeNull();
    });
  });

  describe("the whole draft", () => {
    const text = (o: object) => ({ id: "draft-demo-1", state: "staged", text: "first line\n\nlast line", maskedCount: 0, number: "4", way: "send", cardWhy: null, withheld: null, ...o }) as never;
    const openDraft = async (draftText: Api["draftText"]) => {
      await start({ draftText });
      fireEvent.click(opener("draft:draft-demo-1"), { detail: 1 });
      await wait(20);
    };
    const sends = () => within(view()!).queryByRole("button", { name: /^Write "send/ })?.textContent ?? null;

    test("is shown in full, and send N is the number of the card with this text", async () => {
      await openDraft(async () => text({ number: "6b", maskedCount: 1 }));
      expect(view()!.querySelector(".item-words")!.textContent).toBe("first line\n\nlast line");
      expect(view()!.textContent).toContain("hidden in this text: 1");
      expect(sends()).toBe('Write "send 6b" in the box'); // the list still says 4
    });
    test("no card for this text, a card sent by hand, or a text that is withheld: no send N", async () => {
      await openDraft(async () => text({ number: null, way: null, cardWhy: "its last card is out of date" }));
      expect([sends(), view()!.textContent!.includes("Can't be sent yet: its last card is out of date.")]).toEqual([null, true]);
      cleanup();
      await openDraft(async () => text({ way: "copy" }));
      expect([sends(), view()!.textContent!.includes('paste it into a Teams chat to send it. Then type "sent 4" in DECIDE.')]).toEqual([null, true]);
      cleanup();
      const outbox = { ...(await createMockApi().outbox()) };
      outbox.drafts = [{ ...outbox.drafts![0]!, number: null, app: "email", rec: "copy: waits on DECIDE's card", flags: ["copied"] }];
      await start({ outbox: async () => outbox, draftText: async () => text({ number: null, way: null, cardWhy: "its card hasn't been shown yet" }) });
      fireEvent.click(opener("draft:draft-demo-1"), { detail: 1 });
      await wait(20);
      expect(view()!.textContent).toContain("Copied. Paste it into an email to send it.");
      expect(view()!.textContent).not.toMatch(/Can't be sent yet|waits on|card hasn't/);
      cleanup();
      const none = { state: null, text: null, maskedCount: null, number: null, way: null };
      await openDraft(async () => text({ ...none, withheld: { code: "caller", why: "only the person reads it here" } }));
      expect([sends(), view()!.textContent!.includes("The whole text can't be shown: only the person reads it here")]).toEqual([null, true]);
    });
    test("the part next to the box does not repeat the message shown in full above it", async () => {
      await openDraft(async () => text({ text: "the docs page is up, can you read the setup part? It is the one with the long list." }));
      const short = view()!.querySelector(".item-short")!;
      expect(view()!.querySelector(".item-full")!.textContent).toContain("the docs page is up");
      expect(short.textContent).not.toContain("the docs page is up");
      expect(short.textContent).toMatch(/To .*Write about this draft/);
    });
    test("an older hub: the first line and the number of the list", async () => {
      await openDraft(() => Promise.reject(new ApiError(404, "not_found", "no such route")));
      expect(view()!.querySelector(".item-words")!.textContent).toBe("the docs page is up, can you read the setup part?");
      expect(sends()).toBe('Write "send 4" in the box');
    });
  });

  test("text of a call is shown as text", async () => {
    const t = await start();
    const bad = '<img src=x onerror="alert(1)"> ship it?';
    t.setCalls({ ...t.calls(), rev: "x4", calls: [{ ...t.calls().calls[0]!, question: bad, version: "b" }] });
    await waitFor(() => expect(opener("call:Q901").textContent).toContain("<img"), { timeout: 4000 });
    fireEvent.click(opener("call:Q901"), { detail: 1 });
    expect(view()!.textContent).toContain(bad);
    expect(document.querySelector("img")).toBeNull();
  });
});

test("a mouse click on a desk or a lane right after the calls changed opens nothing: the rows just moved", async () => {
  const t = await start();
  const lane = () => document.querySelector<HTMLElement>("[data-lane]")!;
  const left = () => document.querySelector(".home-left") !== null && document.querySelector('[data-layout="home"]') !== null;
  const tab = () => document.querySelector("[role=tab][aria-selected=true]")?.getAttribute("data-tab");
  const was = tab();
  t.setCalls({ ...t.calls(), rev: "m1", calls: t.calls().calls.slice(1) });
  await waitFor(() => expect(row("call:Q901") === null).toBe(true), { timeout: 4000, interval: 20 });
  fireEvent.click(document.querySelector("button[data-desk]")!, { detail: 1 });
  fireEvent.click(lane(), { detail: 1 });
  expect([left(), tab()]).toEqual([true, was]);
  await wait(MOVED_MS + 50);
  fireEvent.click(lane(), { detail: 1 });
  await waitFor(() => expect(tab()).not.toBe(was));
});
