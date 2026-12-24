// The snoozed calls and the picker of a return time, on the cards (#1069). All made up.
import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { CallCards } from "./CallCards";
import { LEFT, OLD_HUB } from "./Snoozed";
import { recordingApi } from "../compose/fakeApi";
import { createMockApi } from "../api/mock";
import { ApiError, type Call, type CallTools, type SnoozedCall } from "../api/types";

afterEach(cleanup);

const { calls } = await createMockApi().calls();
const away = (id: string, over: Partial<SnoozedCall> = {}): SnoozedCall => ({
  id, question: `Question of ${id}?`, summary: null, from: "demo-docs", topic: "demo", kind: "time", until: "2026-12-02T14:02:00Z",
  back: "back Wed 2026-12-02 09:02 EST", token: "t-" + id, canReturn: true, ...over,
});
const tools = (rows: SnoozedCall[], over: CallTools = {}): CallTools => ({
  snoozed: rows.length, snoozedCalls: rows, snoozePresets: ["3h", "mon 9am"], notify: true, retries: [], ...over,
});
const button = (name: string | RegExp) => screen.getByRole("button", { name }) as HTMLButtonElement;
const row = (id: string) => screen.getByRole("listitem", { name: `snoozed call ${id}` });
const ids = () => within(screen.getByRole("list", { name: "snoozed calls" })).getAllByRole("listitem").map((r) => r.querySelector("strong")!.textContent);

describe("the snoozed calls", () => {
  test("the count opens a list of just as many: question, who asked, when it is back", () => {
    const { api } = recordingApi();
    render(<CallCards calls={[]} api={api} tools={tools([away("Q1"), away("Q2", { kind: "event", until: null, back: "back when PR 12 merges" })])} />);
    expect(screen.queryByRole("list", { name: "snoozed calls" })).toBeNull();
    fireEvent.click(button("+2 snoozed"));
    expect(ids()).toEqual(["Q1", "Q2"]);
    expect(row("Q1").textContent).toContain("Question of Q1?");
    expect(row("Q1").textContent).toContain("from demo-docs");
    expect(row("Q1").textContent).toContain("back Wed 2026-12-02 09:02 EST");
    expect(row("Q2").textContent).toContain("back when PR 12 merges");
  });

  test("what was written while a call waited shows in the list, and on its card once it is back", () => {
    const { api } = recordingApi();
    const tabled = { reason: "Wait for the prices", note: "", next: "", files: [], notes: [{ at: "", by: "DECIDE", text: "Got cheaper" }] };
    render(<CallCards calls={[{ ...calls[0]!, id: "Q901", tabled }]} api={api} tools={tools([away("Q1", { tabled }), away("Q2")])} />);
    fireEvent.click(button("+2 snoozed"));
    const said = "Why it waited: Wait for the pricesNote by DECIDE: Got cheaper";
    expect(row("Q1").querySelector(".tabled")!.textContent).toBe(said);
    expect(row("Q2").querySelector(".tabled")).toBeNull();
    expect(screen.getByRole("article", { name: "call Q901" }).querySelector(".tabled")!.textContent).toBe("This call was snoozed and is back." + said);
  });

  test("a card says a recheck nobody did and an answer that was not recorded; an older hub sends neither", () => {
    const { api } = recordingApi();
    const said = { ...calls[0]!, id: "Q901", notRechecked: ["demo-docs"], refusedAnswer: { answer: "a: yes", at: "" } };
    render(<CallCards calls={[said, { ...calls[0]!, id: "Q902" }]} api={api} tools={tools([])} />);
    const lines = (id: string) => [...screen.getByRole("article", { name: `call ${id}` }).querySelectorAll(".recheck")].map((e) => e.textContent);
    expect(lines("Q901")).toEqual(["Not rechecked: demo-docs is parked.", 'Your answer "a: yes" was not recorded: the call was out of date.']);
    expect(lines("Q902")).toEqual([]);
  });

  test("a long question is there in full, behind its short form", () => {
    const { api } = recordingApi();
    const question = "why ".repeat(100) + "END";
    render(<CallCards calls={[]} api={api} tools={tools([away("Q1", { question })])} />);
    fireEvent.click(button("+1 snoozed"));
    expect(row("Q1").querySelector("details")!.textContent).toContain(question);
  });

  test("bring back sends the snooze it saw; the row stays in its place, so a second click hits nothing", async () => {
    const { api, seen } = recordingApi();
    const rows = [away("Q1"), away("Q2")];
    const { rerender } = render(<CallCards calls={[]} api={api} tools={tools(rows)} />);
    fireEvent.click(button("+2 snoozed"));
    fireEvent.click(button("Bring back Q1"));
    await waitFor(() => expect(row("Q1").textContent).toContain("Q1 is back in the open calls."));
    rerender(<CallCards calls={[]} api={api} tools={tools(rows.slice(1))} />);
    expect(ids()).toEqual(["Q1", "Q2"]);
    expect(button("+1 snoozed")).toBeTruthy();
    fireEvent.click(button("Bring back Q1"));
    expect(seen).toEqual([{ fn: "unsnooze", args: ["Q1", "t-Q1"] }]);
    fireEvent.click(button("+1 snoozed"));
    fireEvent.click(button("+1 snoozed"));
    expect(ids()).toEqual(["Q2"]);
  });

  test("one that was answered or came back meanwhile says so instead of vanishing", () => {
    const { api, seen } = recordingApi();
    const { rerender } = render(<CallCards calls={[]} api={api} tools={tools([away("Q1")])} />);
    fireEvent.click(button("+1 snoozed"));
    rerender(<CallCards calls={[]} api={api} tools={tools([])} />);
    expect(row("Q1").textContent).toContain(LEFT);
    fireEvent.click(button("Bring back Q1"));
    expect(seen).toEqual([]);
  });

  test("a refusal is shown in the hub's words and the row stays usable", async () => {
    const { api } = recordingApi({ unsnooze: () => Promise.reject(new ApiError(409, "Q1 was moved to another time.")) });
    render(<CallCards calls={[]} api={api} tools={tools([away("Q1")])} />);
    fireEvent.click(button("+1 snoozed"));
    fireEvent.click(button("Bring back Q1"));
    await waitFor(() => expect(row("Q1").textContent).toContain("Q1 was moved to another time."));
    expect(row("Q1").textContent).toContain("back Wed 2026-12-02 09:02 EST");
    expect(button("Bring back Q1").getAttribute("aria-disabled")).toBe("false");
  });

  test("snoozed anew after a bring-back, it is a fresh row", async () => {
    const { api } = recordingApi();
    const { rerender } = render(<CallCards calls={[]} api={api} tools={tools([away("Q1")])} />);
    fireEvent.click(button("+1 snoozed"));
    fireEvent.click(button("Bring back Q1"));
    await waitFor(() => expect(row("Q1").textContent).toContain("is back"));
    rerender(<CallCards calls={[]} api={api} tools={tools([])} />);
    rerender(<CallCards calls={[]} api={api} tools={tools([away("Q1", { token: "t2", back: "back Thu 2026-12-03 09:00 EST" })])} />);
    expect(row("Q1").textContent).toContain("back Thu 2026-12-03 09:00 EST");
    expect(row("Q1").textContent).not.toContain("is back");
  });

  test("an older hub that only counts them: one plain line", () => {
    const { api } = recordingApi();
    render(<CallCards calls={[]} api={api} tools={{ snoozed: 2, notify: true, retries: [] }} />);
    fireEvent.click(button("+2 snoozed"));
    expect(screen.getByRole("status").textContent).toBe(OLD_HUB);
  });
});

describe("snooze until", () => {
  const same: Call[] = calls.map((c) => ({ ...c, topic: "docs" }));
  const open = (id = "Q901") => fireEvent.click(button(`Snooze ${id} until...`));
  const words = () => screen.getByRole("textbox", { name: "snooze Q901 until" }) as HTMLInputElement;

  test("a preset sends its words, locks the card, and the time said back outlives it", async () => {
    const { api, seen } = recordingApi();
    const { rerender } = render(<CallCards calls={calls} api={api} tools={tools([])} />);
    open();
    fireEvent.click(button("mon 9am"));
    await screen.findByText("Q901 snoozed until Wed 2026-12-02 14:02 UTC.");
    expect(seen).toEqual([{ fn: "snooze", args: ["Q901", "mon 9am"] }]);
    expect(button("a) yes, today (rec)").disabled).toBe(true);
    rerender(<CallCards calls={calls.slice(1)} api={api} tools={tools([away("Q901")])} />);
    expect(screen.getByText("Q901 snoozed until Wed 2026-12-02 14:02 UTC.")).toBeTruthy();
    fireEvent.click(button("Close this note"));
    expect(screen.queryByText(/snoozed until/)).toBeNull();
  });

  test("Enter in the box snoozes and never answers; an empty box does nothing", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={calls} api={api} tools={tools([])} />);
    fireEvent.change(screen.getByRole("textbox", { name: "free-form answer to Q901" }), { target: { value: "half an answer" } });
    open();
    expect(button("Snooze").disabled).toBe(true);
    fireEvent.keyDown(words(), { key: "Enter" });
    fireEvent.change(words(), { target: { value: " 17:30 " } });
    expect(fireEvent.keyDown(words(), { key: "Enter" })).toBe(false); // or the browser submits the answer's form
    await screen.findByText(/^Q901 snoozed until/);
    expect(seen).toEqual([{ fn: "snooze", args: ["Q901", "17:30"] }]);
  });

  test("a time the desk can't read is said, and the words stay to be mended", async () => {
    const { api } = recordingApi({ snooze: () => Promise.reject(new ApiError(400, "I can't read the time 'soon'.")) });
    render(<CallCards calls={calls} api={api} tools={tools([])} />);
    open();
    fireEvent.change(words(), { target: { value: "soon" } });
    fireEvent.click(button("Snooze"));
    expect((await screen.findByRole("alert")).textContent).toBe("I can't read the time 'soon'.");
    expect(words().value).toBe("soon");
    expect(button("a) yes, today (rec)").disabled).toBe(false);
  });

  test("the topic's calls that are on the page go together, and only those that can be snoozed", async () => {
    const { api, seen } = recordingApi();
    const third = { ...same[0]!, id: "Q903", allow: ["pick" as const] };
    render(<CallCards calls={[...same, third]} api={api} tools={tools([])} />);
    open();
    fireEvent.click(screen.getByRole("checkbox", { name: "all 2 open calls about docs" }));
    fireEvent.click(button("3h"));
    await screen.findByText(/^topic docs: Q901 Q902 snoozed until/);
    expect(seen).toEqual([{ fn: "snoozeTopic", args: ["docs", ["Q901", "Q902"], "3h"] }]);
  });

  test("not one of them snoozed: said as an error, the picker stays", async () => {
    const { api } = recordingApi({
      snoozeTopic: async (topic) => ({ ok: false, topic, snoozed: [], skipped: [{ id: "Q901", why: "was answered" }], snoozedUntil: "", text: "Nothing snoozed." }),
    });
    render(<CallCards calls={same} api={api} tools={tools([])} />);
    open();
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(button("3h"));
    expect((await screen.findByRole("alert")).textContent).toBe("Nothing snoozed.");
  });

  test("a second press while it is on its way sends nothing", async () => {
    let done = () => {};
    const { api, seen } = recordingApi({ snooze: (id) => new Promise((r) => (done = () => r({ ok: true, id, snoozedUntil: "2026-12-02T14:02:00Z", text: "ok then" }))) });
    render(<CallCards calls={calls} api={api} tools={tools([])} />);
    open();
    fireEvent.click(button("3h"));
    fireEvent.click(button("mon 9am"));
    expect(seen.length).toBe(1);
    await act(async () => done());
    expect(screen.getByText("ok then")).toBeTruthy();
  });

  test("Enter on the topic's tick box never sends the half-typed answer", () => {
    const { api } = recordingApi();
    render(<CallCards calls={same} api={api} tools={tools([])} />);
    open();
    expect(fireEvent.keyDown(screen.getByRole("checkbox"), { key: "Enter" })).toBe(false);
    expect(fireEvent.keyDown(button("3h"), { key: "Enter" })).toBe(true); // a button's own Enter still presses it
  });

  test("the second click of a double-click on the opener does nothing in the picker that came under it", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={same} api={api} tools={tools([])} />);
    open();
    fireEvent.click(button("3h"), { detail: 2 });
    fireEvent.click(screen.getByRole("checkbox"), { detail: 2 });
    expect((screen.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
    expect(seen).toEqual([]);
    fireEvent.click(button("3h"), { detail: 1 });
    await screen.findByText(/snoozed until/);
    expect(seen.length).toBe(1);
  });

  test("a call its topic's snooze skipped can still be answered", async () => {
    const text = "topic docs: Q902 snoozed until later.\n  skipped Q901: conflicting versions";
    const { api } = recordingApi({
      snoozeTopic: async (topic) => ({ ok: true, topic, snoozed: ["Q902"], skipped: [{ id: "Q901", why: "conflicting versions" }], snoozedUntil: "", text }),
    });
    render(<CallCards calls={same} api={api} tools={tools([])} />);
    open();
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(button("3h"));
    await screen.findByText(/skipped Q901/);
    expect(button("a) yes, today (rec)").disabled).toBe(false);
  });

  for (const late of [false, true])
    test(`refused as the call was answered: said also when its card ${late ? "went first" : "goes right after"}`, async () => {
      let fail = () => {};
      const { api } = recordingApi({ snooze: () => new Promise((_, no) => (fail = () => no(new ApiError(409, "already answered")))) });
      const { rerender } = render(<CallCards calls={calls} api={api} tools={tools([])} />);
      const leave = () => rerender(<CallCards calls={calls.slice(1)} api={api} tools={tools([])} />);
      open();
      fireEvent.click(button("3h"));
      if (late) leave();
      await act(async () => fail());
      if (!late) leave();
      expect(screen.getByRole("status").textContent).toContain("Q901 was not snoozed: already answered");
    });

  test("no picker for a call alone in its topic to widen, nor on a hub without presets", () => {
    const { api } = recordingApi();
    const { rerender } = render(<CallCards calls={calls} api={api} tools={tools([])} />);
    open();
    expect(screen.queryByRole("checkbox")).toBeNull();
    rerender(<CallCards calls={calls} api={api} tools={{ snoozed: 0, notify: true, retries: [] }} />);
    expect(screen.queryByRole("button", { name: /until/ })).toBeNull();
  });
});
