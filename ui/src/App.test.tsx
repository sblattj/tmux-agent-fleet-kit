import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, render, screen, within } from "@testing-library/react";
import { App, buildTabs } from "./App";
import { createMockApi } from "./api/mock";
import type { Lane, LanesState } from "./api/types";

afterEach(cleanup);

describe("App with the mock api", () => {
  test("shows CMD, MTR, LRN and one tab per worker lane, CMD active", async () => {
    render(<App api={createMockApi()} />);
    const bar = await screen.findByRole("tablist");
    await within(bar).findByRole("tab", { name: "demo-api" });
    const names = within(bar).getAllByRole("tab").map((t) => t.textContent);
    expect(names).toEqual(["CMD", "MTR", "LRN", "demo-api", "demo-docs", "demo-codex"]);
    expect(within(bar).getByRole("tab", { name: "CMD" }).getAttribute("aria-selected")).toBe("true");
  });

  test("draws the sign-in banner with the number to match", async () => {
    render(<App api={createMockApi()} />);
    const banner = await screen.findByRole("alert");
    expect(within(banner).getByText("54")).toBeTruthy();
    expect(banner.textContent).toContain("gh device login");
  });

  test("CMD shows the open call cards with the rec option marked", async () => {
    render(<App api={createMockApi()} />);
    expect(await screen.findByText(/yes, today \(rec\)/)).toBeTruthy();
    expect(await screen.findByText("Q902")).toBeTruthy();
  });

  test("buildTabs keeps desk lanes off the lane tabs, a parked second desk entry too", () => {
    expect(buildTabs(null).map((t) => t.id)).toEqual(["cmd", "mtr", "lrn"]);
    const lane = (name: string, role: string, status: Lane["status"] = "live"): Lane => ({
      name, role, cli: "claude", status, activity: "idle", unread: 0, pane: "%1", view: "chat", sessionId: null,
      dir: "~/code/kit", at: "2026-11-30T18:00:00Z", lastAt: null,
    });
    const state: LanesState = {
      rev: "r",
      desks: { auth: null, route: "ROUTE", decide: "DECIDE", watch: null, browse: null, learn: null },
      lanes: [lane("ROUTE", "route"), lane("DECIDE-old", "decide", "parked"), lane("DECIDE", "decide"), lane("w1", "worker")],
    };
    expect(buildTabs(state).filter((t) => t.kind === "lane").map((t) => t.lane)).toEqual(["w1"]);
  });
});
