// fe-shell acceptance (docs/ui/lanes.md, row fe-shell), on the mock api.
import { afterEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "../App";
import { createMockApi } from "../api/mock";
import type { Api } from "../api/client";
import type { AuthState, LanesState } from "../api/types";
import { AuthBanner } from "./AuthBanner";
import { dotState, tabIndexForKey } from "./status";

afterEach(cleanup);

function api(over: Partial<Api> = {}): Api {
  return { ...createMockApi(), ...over };
}

/** The bar is on every screen but HOME, so go to CMD first. */
async function bar(): Promise<HTMLElement> {
  await screen.findByRole("button", { name: "Desks" });
  act(() => void fireEvent.keyDown(window, { key: "2", metaKey: true }));
  const b = await screen.findByRole("tablist");
  await within(b).findByRole("tab", { name: "demo-api" });
  return b;
}

const tab = (b: HTMLElement, name: string) => within(b).getByRole("tab", { name });
const selected = (b: HTMLElement) =>
  within(b).getAllByRole("tab").filter((t) => t.getAttribute("aria-selected") === "true").map((t) => t.textContent);

describe("tab bar", () => {
  test("HOME, CMD, MTR and LRN first and set apart, then one tab per worker lane", async () => {
    render(<App api={api()} />);
    const b = await bar();
    const tabs = within(b).getAllByRole("tab");
    expect(tabs.map((t) => t.textContent)).toEqual(["HOME", "CMD", "MTR", "LRN", "demo-api", "demo-docs", "demo-codex"]);
    expect(tabs.slice(0, 4).every((t) => t.classList.contains("tab-fixed"))).toBe(true);
    expect(tabs.slice(4).every((t) => t.classList.contains("tab-lane"))).toBe(true);
  });

  test("each lane tab has a status dot coloured by activity, the fixed tabs have none", async () => {
    const lanes = (await createMockApi().lanes()) as LanesState;
    lanes.lanes.find((l) => l.name === "demo-codex")!.status = "gone";
    render(<App api={api({ lanes: async () => structuredClone(lanes) })} />);
    const b = await bar();
    const dot = (name: string) => tab(b, name).querySelector(".status-dot")?.getAttribute("data-state");
    expect(dot("demo-api")).toBe("working");
    expect(dot("demo-docs")).toBe("waiting");
    expect(dot("demo-codex")).toBe("parked");
    expect(tab(b, "CMD").querySelector(".status-dot")).toBeNull();
    expect(tab(b, "demo-api").querySelector(".dot-working")).not.toBeNull();
  });

  test("dotState covers working, idle, waiting and parked/gone", () => {
    expect(dotState({ status: "live", activity: "working" })).toBe("working");
    expect(dotState({ status: "live", activity: "idle" })).toBe("idle");
    expect(dotState({ status: "live", activity: "unknown" })).toBe("idle");
    expect(dotState({ status: "live", activity: "waiting" })).toBe("waiting");
    expect(dotState({ status: "parked", activity: "working" })).toBe("parked");
    expect(dotState({ status: "gone", activity: "idle" })).toBe("parked");
  });

  test("an unread pill only when unread > 0", async () => {
    render(<App api={api()} />);
    const b = await bar();
    const pill = tab(b, "demo-api").querySelector(".tab-unread");
    expect(pill?.getAttribute("data-count")).toBe("2");
    expect(tab(b, "demo-api").getAttribute("title")).toContain("2 unread");
    expect(tab(b, "demo-docs").querySelector(".tab-unread")).toBeNull();
    expect(tab(b, "demo-codex").querySelector(".tab-unread")).toBeNull();
  });

  test("a long lane name is cut in the middle, with the whole name on hover, and the open tab is scrolled to", async () => {
    const long = ["demo-seed-catalogue-cleanup-q1291", "demo-seed-catalogue-cleanup-q1304"];
    const lanes = (await createMockApi().lanes()) as LanesState;
    const one = lanes.lanes.find((l) => l.name === "demo-codex")!;
    lanes.lanes.push(...long.map((name) => ({ ...one, name })));
    const seen: (string | null)[] = [];
    const was = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = function (this: Element) { seen.push(this.getAttribute("data-tab")); };
    try {
      render(<App api={api({ lanes: async () => structuredClone(lanes) })} />);
      const b = await bar();
      const ends = long.map((n) => [...tab(b, n).querySelectorAll(".sess-mid > span")].map((s) => s.textContent));
      expect(ends).toEqual([["demo-seed-catalogue-cleanup", "-q1291"], ["demo-seed-catalogue-cleanup", "-q1304"]]);
      expect(tab(b, long[0]!).getAttribute("title")).toStartWith(long[0]!);
      expect(tab(b, "demo-api").querySelector(".sess-mid")).toBeNull();
      fireEvent.click(tab(b, long[1]!));
      expect(seen.at(-1)).toBe(tab(b, long[1]!).getAttribute("data-tab"));
    } finally {
      Element.prototype.scrollIntoView = was;
    }
  });

  test("every tab is at least 44 px tall", async () => {
    render(<App api={api()} />);
    const b = await bar();
    for (const t of within(b).getAllByRole("tab")) {
      expect(parseFloat(t.style.minHeight)).toBeGreaterThanOrEqual(44);
    }
  });

  test("Cmd/Ctrl+1..9 switch tabs, a bare digit does not", async () => {
    render(<App api={api()} />);
    const b = await bar();
    expect(selected(b)).toEqual(["CMD"]);
    act(() => void fireEvent.keyDown(window, { key: "3", metaKey: true }));
    expect(selected(b)).toEqual(["MTR"]);
    act(() => void fireEvent.keyDown(window, { key: "5", ctrlKey: true }));
    expect(selected(b)).toEqual(["demo-api"]);
    act(() => void fireEvent.keyDown(window, { key: "4" }));
    expect(selected(b)).toEqual(["demo-api"]);
    act(() => void fireEvent.keyDown(window, { key: "9", metaKey: true }));
    expect(selected(b)).toEqual(["demo-api"]);
    act(() => void fireEvent.keyDown(window, { key: "1", ctrlKey: true }));
    expect(screen.queryByRole("tablist")).toBeNull();
    expect(document.querySelector('[data-layout="home"]')).not.toBeNull();
  });

  test("a synthetic window keydown (the Tauri menu's forward) switches tabs", async () => {
    render(<App api={api()} />);
    const b = await bar();
    act(() => void window.dispatchEvent(new KeyboardEvent("keydown", { key: "3", ctrlKey: true })));
    expect(selected(b)).toEqual(["MTR"]);
    act(() => void window.dispatchEvent(new KeyboardEvent("keydown", { key: "4", metaKey: true })));
    expect(selected(b)).toEqual(["LRN"]);
  });

  test("tabIndexForKey", () => {
    const k = (key: string, m: Partial<KeyboardEvent> = {}) =>
      tabIndexForKey({ key, metaKey: false, ctrlKey: false, altKey: false, ...m });
    expect(k("1", { metaKey: true })).toBe(0);
    expect(k("9", { ctrlKey: true })).toBe(8);
    expect(k("0", { metaKey: true })).toBeNull();
    expect(k("5")).toBeNull();
    expect(k("5", { metaKey: true, altKey: true })).toBeNull();
    expect(k("a", { metaKey: true })).toBeNull();
  });
});

describe("layouts", () => {
  test("CMD: AUTH short over ROUTE on the left, DECIDE the full right column with call cards above its chat", async () => {
    const { container } = render(<App api={api()} />);
    await bar();
    await screen.findByText("Q902");
    const ws = container.querySelector('[data-layout="cmd"]')!;
    const [left, right] = Array.from(ws.children) as HTMLElement[];
    expect(ws.children.length).toBe(2);
    const leftPanes = Array.from(left!.children).map((e) => e.getAttribute("data-lane"));
    expect(leftPanes).toEqual(["AUTH", "ROUTE"]);
    const auth = left!.children[0] as HTMLElement;
    expect(auth.style.flex).toContain("25%");
    expect((left!.children[1] as HTMLElement).classList.contains("pane-grow")).toBe(true);
    expect(Array.from(right!.children).map((e) => e.getAttribute("data-lane"))).toEqual(["DECIDE"]);
    const decide = right!.children[0] as HTMLElement;
    expect(decide.classList.contains("pane-grow")).toBe(true);
    const parts = Array.from(decide.children).map((e) => e.className);
    expect(parts).toEqual(["pane-head", "pane-above", "pane-body pane-body-chat"]);
    expect(within(decide.querySelector(".pane-above") as HTMLElement).getByText("Q902")).toBeTruthy();
  });

  test("MTR shows WATCH and BROWSE side by side", async () => {
    const { container } = render(<App api={api()} />);
    const b = await bar();
    fireEvent.click(tab(b, "MTR"));
    const ws = container.querySelector('[data-layout="mtr"]')!;
    expect(Array.from(ws.children).map((e) => e.getAttribute("data-lane"))).toEqual(["WATCH", "BROWSE"]);
    expect(container.querySelector('[data-layout="cmd"]')).toBeNull();
  });

  test("MTR leaves out the pane of a retired desk (#984)", async () => {
    const lanes = (await createMockApi().lanes()) as LanesState;
    lanes.retired = ["watch"];
    const { container } = render(<App api={api({ lanes: async () => structuredClone(lanes) })} />);
    const b = await bar();
    fireEvent.click(tab(b, "MTR"));
    const ws = container.querySelector('[data-layout="mtr"]')!;
    expect(Array.from(ws.children).map((e) => e.getAttribute("data-lane"))).toEqual(["BROWSE"]);
  });

  test("LRN shows LEARN full", async () => {
    const { container } = render(<App api={api()} />);
    const b = await bar();
    fireEvent.click(tab(b, "LRN"));
    const ws = container.querySelector('[data-layout="lrn"]')!;
    expect(Array.from(ws.children).map((e) => e.getAttribute("data-lane"))).toEqual(["LEARN"]);
    expect((ws.children[0] as HTMLElement).classList.contains("pane-grow")).toBe(true);
  });

  test("an empty desk slot shows its slot name and 'not running'", async () => {
    const lanes = (await createMockApi().lanes()) as LanesState;
    lanes.desks.browse = null;
    lanes.lanes = lanes.lanes.filter((l) => l.name !== "BROWSE");
    const { container } = render(<App api={api({ lanes: async () => structuredClone(lanes) })} />);
    const b = await bar();
    fireEvent.click(tab(b, "MTR"));
    const empty = container.querySelector('[data-layout="mtr"] .pane-empty') as HTMLElement;
    expect(empty.textContent).toContain("BROWSE");
    expect(empty.textContent).toContain("not running");
  });
});

describe("pane header and view toggle", () => {
  test("the header shows name, role, CLI and activity", async () => {
    const { container } = render(<App api={api()} />);
    const b = await bar();
    fireEvent.click(tab(b, "demo-api"));
    const head = container.querySelector('[data-lane="demo-api"] .pane-head') as HTMLElement;
    expect(head.querySelector(".pane-name")?.textContent).toBe("demo-api");
    expect(head.querySelector(".pane-role")?.textContent).toBe("worker");
    expect(head.querySelector(".pane-cli")?.textContent).toBe("claude");
    expect(head.querySelector(".pane-activity")?.textContent).toBe("working");
  });

  test("the toggle starts at lane.view: chat for claude, terminal for codex, and switches", async () => {
    const { container } = render(<App api={api()} />);
    const b = await bar();
    fireEvent.click(tab(b, "demo-api"));
    const body = (lane: string) => container.querySelector(`[data-lane="${lane}"] .pane-body`)?.getAttribute("data-view");
    const btn = (lane: string, name: string) =>
      within(container.querySelector(`[data-lane="${lane}"] .pane-head`) as HTMLElement).getByRole("button", { name });
    expect(body("demo-api")).toBe("chat");
    expect(btn("demo-api", "Chat").getAttribute("aria-pressed")).toBe("true");
    expect(container.querySelector('[data-lane="demo-api"] .chat')).not.toBeNull();

    fireEvent.click(tab(b, "demo-codex"));
    expect(body("demo-codex")).toBe("terminal");
    expect(btn("demo-codex", "Terminal").getAttribute("aria-pressed")).toBe("true");
    expect(container.querySelector('[data-lane="demo-codex"] .terminal')).not.toBeNull();

    fireEvent.click(btn("demo-codex", "Chat"));
    expect(body("demo-codex")).toBe("chat");
    expect(btn("demo-codex", "Terminal").getAttribute("aria-pressed")).toBe("false");
    expect(container.querySelector('[data-lane="demo-codex"] .terminal')).toBeNull();
  });

  test("a lane tab has the composer and the tell-ROUTE box", async () => {
    const { container } = render(<App api={api()} />);
    const b = await bar();
    fireEvent.click(tab(b, "demo-docs"));
    const ws = container.querySelector('[data-layout="lane"]') as HTMLElement;
    expect(ws.querySelector(".composer textarea")).not.toBeNull();
    expect(within(ws).getByRole("button", { name: "Tell ROUTE" })).toBeTruthy();
  });
});

describe("auth banner", () => {
  test("covers every tab while banner is set, and goes when it turns null", async () => {
    let state = (await createMockApi().auth()) as AuthState;
    render(<App api={api({ auth: async () => structuredClone(state) })} />);
    const b = await bar();
    await screen.findByRole("alert");
    for (const t of within(b).getAllByRole("tab").reverse()) {
      fireEvent.click(t); // HOME last: it takes the bar away
      const alert = screen.getByRole("alert");
      expect(within(alert).getByText("54")).toBeTruthy();
      expect(alert.textContent).toContain("gh device login");
      expect(alert.textContent).toContain("for demo-api");
    }
    state = { ...state, banner: null };
    await waitFor(() => expect(screen.queryByRole("alert") === null).toBe(true), { timeout: 3000 });
  });

  test("the number is drawn about 96 px; no banner without one", () => {
    const auth: AuthState = {
      rev: "r", openAsks: 0, signin: null,
      banner: { id: "A1", match: "17", for: "ROUTE", what: "sso login", at: "2026-11-30T20:00:00Z" },
    };
    const { container, rerender } = render(<AuthBanner auth={auth} />);
    const n = container.querySelector(".auth-banner-match") as HTMLElement;
    expect(n.textContent).toBe("17");
    expect(n.style.fontSize).toContain("96px");
    rerender(<AuthBanner auth={{ ...auth, banner: null }} />);
    expect(container.querySelector(".auth-banner")).toBeNull();
    rerender(<AuthBanner auth={null} />);
    expect(container.querySelector(".auth-banner")).toBeNull();
  });
});
