// The main screen inside the app (#989): what moved off the first screen is one click or key away.
import { afterEach, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "../App";
import type { Api } from "../api/client";
import { createMockApi } from "../api/mock";
import { ApiError } from "../api/types";

afterEach(cleanup);
const key = (k: string) => act(() => void fireEvent.keyDown(window, { key: k, metaKey: true }));
const layout = () => document.querySelector("[data-layout]")?.getAttribute("data-layout");

test("the app opens on HOME, Cmd+2 shows AUTH, ROUTE and DECIDE, Cmd+1 comes back", async () => {
  const { container } = render(<App api={createMockApi()} />);
  await screen.findByRole("button", { name: "Desks" });
  expect(layout()).toBe("home");
  key("2");
  await waitFor(() => expect(container.querySelectorAll('[data-layout="cmd"] .pane[data-lane]').length).toBe(3));
  key("1");
  expect(layout()).toBe("home");
});

test("Refresh all and Notify are in Call tools, and a failed relay shows on its closed line", async () => {
  const calls = await createMockApi().calls();
  const retries = [{ id: "Q890", question: "q", verbatim: "a", relayedTo: ["demo-api"], badge: "failed" as const }];
  render(<App api={{ ...createMockApi(), calls: async () => ({ ...calls, retries }) }} />);
  const tools = (await screen.findByText(/Call tools/)).closest("details") as HTMLElement;
  expect(tools.querySelector("summary")!.textContent).toBe("Call tools · 1 not delivered");
  expect(within(tools).getByText(/Refresh all/)).toBeTruthy();
  expect(within(tools).getByText(/Notify/)).toBeTruthy();
});

test("an older hub: no tools, and DECIDE's plain chat in the centre", async () => {
  const gone = () => Promise.reject(new ApiError(404, "not_found"));
  const { rev, decide, calls } = await createMockApi().calls();
  const old: Partial<Api> = {
    calls: async () => ({ rev, decide, calls }),
    burn: gone, outbox: gone, decisionsRecent: gone, relayMessages: gone, decideChat: gone,
  };
  const { container } = render(<App api={{ ...createMockApi(), ...old }} />);
  await waitFor(() => expect(container.querySelector('.home-centre [data-lane="DECIDE"] .chat')).not.toBeNull());
  expect(screen.queryByText(/Call tools/)).toBeNull();
});
