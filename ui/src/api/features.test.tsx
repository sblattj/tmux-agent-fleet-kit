// The api-v1 version handshake (docs/ui/api-v1.md): /health drives "hub too old" and hides controls whose feature
// the hub does not list.
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "../App";
import { createMockApi } from "./mock";
import type { Api } from "./client";
import type { Health } from "./types";

afterEach(cleanup);

const ALL = ["lanes", "transcript", "screen", "input", "keys", "calls", "answer", "auth", "tell"];

function hub(h: Partial<Health>, calls: string[] = []): Api {
  const base = createMockApi();
  const health: Health = { ok: true, api: 1, hub: "fleet-ui", kit: "0.29.0", features: ALL, ...h };
  return {
    ...base,
    health: async () => {
      calls.push("health");
      return structuredClone(health);
    },
  };
}

async function openLane(name: string): Promise<void> {
  fireEvent.click(await screen.findByRole("button", { name: "Desks" }));
  const bar = await screen.findByRole("tablist");
  fireEvent.click(await within(bar).findByRole("tab", { name }));
}

describe("health handshake", () => {
  test("the app asks /health", async () => {
    const calls: string[] = [];
    render(<App api={hub({}, calls)} />);
    await waitFor(() => expect(calls.length > 0).toBe(true));
  });

  test("an API version other than 1 shows hub too old", async () => {
    render(<App api={hub({ api: 2 })} />);
    const bar = (await screen.findByText(/Hub too old/)).closest('[role="status"]') as HTMLElement;
    expect(bar.textContent).toContain("Hub too old");
    expect(bar.textContent).toContain("v2");
  });

  test("a matching hub shows no hub-too-old bar", async () => {
    const calls: string[] = [];
    render(<App api={hub({}, calls)} />);
    await openLane("demo-api");
    await waitFor(() => expect(calls.length > 0).toBe(true));
    expect(screen.queryByText(/Hub too old/) === null).toBe(true);
  });

  test("every feature listed: composer, tell ROUTE and the toggle show", async () => {
    render(<App api={hub({})} />);
    await openLane("demo-api");
    expect(await screen.findByRole("button", { name: "Terminal" })).toBeTruthy();
    expect(document.querySelector(".composer") !== null).toBe(true);
    expect(document.querySelector(".tell-route") !== null).toBe(true);
  });

  test("input and tell missing: the composer and the tell-ROUTE box are hidden", async () => {
    const calls: string[] = [];
    render(<App api={hub({ features: ALL.filter((f) => f !== "input" && f !== "tell") }, calls)} />);
    await openLane("demo-api");
    await waitFor(() => expect(calls.length > 0).toBe(true));
    await waitFor(() => expect(document.querySelector(".composer") === null).toBe(true));
    expect(document.querySelector(".tell-route") === null).toBe(true);
  });

  test("screen missing: no toggle, and a codex lane falls back to chat", async () => {
    render(<App api={hub({ features: ALL.filter((f) => f !== "screen") })} />);
    await openLane("demo-codex");
    await waitFor(() => expect(document.querySelector('[data-lane="demo-codex"] .pane-body')?.getAttribute("data-view")).toBe("chat"));
    expect(screen.queryByRole("button", { name: "Terminal" }) === null).toBe(true);
  });

  test("answer missing: CMD shows no call cards", async () => {
    const calls: string[] = [];
    render(<App api={hub({ features: ALL.filter((f) => f !== "answer") }, calls)} />);
    fireEvent.click(await screen.findByRole("button", { name: "Desks" }));
    await screen.findByRole("tablist");
    await waitFor(() => expect(calls.length > 0).toBe(true));
    await waitFor(() => expect(screen.queryByText("Q902") === null).toBe(true));
  });
});
