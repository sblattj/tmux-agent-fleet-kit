// Desktop notifications for new calls (#985). Notification is always a stub here: no test shows a real one.
import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { App } from "../App";
import { createMockApi } from "../api/mock";
import type { Call, CallsState } from "../api/types";
import callsJson from "../../../test/fixtures/ui/api/calls.json";

type Shown = { title: string; body?: string; tag?: string; closed: boolean; onclick: (() => void) | null };
let shown: Shown[] = [];
let asked = 0;
let answer: string | Error = "granted";

class FakeNotification {
  static permission = "granted";
  static requestPermission = async () => {
    asked++;
    if (answer instanceof Error) throw answer;
    return answer;
  };
  onclick: (() => void) | null = null;
  closed = false;
  title: string;
  body?: string;
  tag?: string;
  constructor(title: string, o: { body?: string; tag?: string } = {}) {
    this.title = title;
    this.body = o.body;
    this.tag = o.tag;
    shown.push(this);
  }
  close() {
    this.closed = true;
  }
}

const w = window as unknown as Record<string, unknown>;
const g = globalThis as unknown as Record<string, unknown>;
const real = g.Notification;
const realW = w.Notification;

beforeEach(() => {
  shown = [];
  asked = 0;
  answer = "granted";
  FakeNotification.permission = "granted";
  g.Notification = FakeNotification;
  w.Notification = FakeNotification;
});
afterEach(() => {
  cleanup();
  delete w.__TAURI_INTERNALS__;
  if (real === undefined) delete g.Notification;
  else g.Notification = real;
  if (realW === undefined) delete w.Notification;
  else w.Notification = realW;
});

const fixture = callsJson as unknown as CallsState;
const fresh: Call = { ...fixture.calls[0]!, id: "Q910", num: "910", from: "demo-api", question: "x".repeat(300) };

/** The app on a hub whose call list the test can change; next() waits until the app has polled the new one. */
async function app(over: Partial<CallsState> = {}) {
  let state: CallsState = { ...fixture, ...over };
  let polls = 0;
  render(<App api={{ ...createMockApi(), calls: async () => (polls++, structuredClone(state)) }} />);
  await screen.findByText(/Call tools/);
  return async (calls: Call[]) => {
    state = { ...state, rev: "next", calls };
    const from = polls;
    const end = Date.now() + 20_000;
    while (polls < from + 1 && Date.now() < end) await act(() => new Promise((r) => setTimeout(r, 20)));
    await act(() => new Promise((r) => setTimeout(r, 0)));
  };
}

describe("a new call", () => {
  test("notifies once, never for the calls of the first load; a click opens it in full on HOME", async () => {
    const next = await app();
    expect(shown).toEqual([]);
    fireEvent.click(await screen.findByRole("button", { name: "Desks" }));
    fireEvent.click(await screen.findByRole("tab", { name: "demo-api" }));
    await next([...fixture.calls, fresh]);
    expect(shown.map((n) => [n.title, n.body, n.tag])).toEqual([["DECISIONS: Q910 from demo-api", "x".repeat(180), "Q910"]]);
    act(() => shown[0]!.onclick!());
    const full = document.querySelector<HTMLElement>('[data-layout="home"] .item')!;
    expect(full.dataset.kept).toBe("true");
    expect(within(full).getByRole("heading", { name: "Q910" })).toBeTruthy();
    expect(full.textContent).toContain("x".repeat(300));
    expect(shown[0]!.closed).toBe(true);
    await next([...fixture.calls, fresh]);
    expect(shown.length).toBe(1);
  }, 45_000);

  test("stays quiet without permission, with notify off, and in the desktop app, which notifies itself", async () => {
    FakeNotification.permission = "default";
    await (await app())([fresh]);
    cleanup();
    FakeNotification.permission = "granted";
    await (await app({ notify: false }))([fresh]);
    cleanup();
    w.__TAURI_INTERNALS__ = {};
    await (await app())([fresh]);
    expect(shown).toEqual([]);
  }, 60_000);
});

describe("the Notify button", () => {
  const press = async (over: Partial<CallsState> = {}) => {
    await app(over);
    fireEvent.click(screen.getByText(/Call tools/));
    const row = screen.getByRole("group", { name: "call tools" });
    fireEvent.click(within(row).getByRole("button", { name: "Notify" }));
    return (await within(row).findByRole("status")).textContent;
  };

  test("asks the browser and says how it went", async () => {
    expect(await press()).toBe("Notifications are on for new calls.");
    expect(asked).toBe(1);
    cleanup();
    answer = "denied";
    expect(await press()).toContain("blocked");
    cleanup();
    answer = new Error("no");
    expect(await press()).toContain("refused");
    cleanup();
    answer = "granted";
    expect(await press({ notify: false })).toContain("none are sent");
  });

  test("in the desktop app it asks nothing", async () => {
    w.__TAURI_INTERNALS__ = {};
    expect(await press()).toBe("The Fleet UI app already notifies you about new calls.");
    expect(asked).toBe(0);
  });
});
