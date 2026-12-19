// The row of buttons above the call cards (#985).
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { CallCards } from "./CallCards";
import { recordingApi } from "../compose/fakeApi";
import { ApiError, type CallTools, type RefreshRow, type RetryRow } from "../api/types";

afterEach(cleanup);

const tools = (over: CallTools = {}): CallTools => ({ snoozed: 0, notify: true, retries: [], ...over });
const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const note = async () => (await screen.findByRole("status")).textContent;
const found = (over: Partial<RefreshRow> = {}): RefreshRow => ({
  id: "Q901", from: "demo-docs", question: "Ship the docs page now?", choice: null, state: "pending",
  b: { kind: "answer", quote: "yes, ship it", text: "yes, ship it", at: "2026-12-01T13:00:00Z", source: "decisions log" },
  ...over,
});

describe("CallToolbar", () => {
  test("shows with no open call, counts the snoozed ones, and hides on an older hub", () => {
    const { api } = recordingApi();
    const { rerender } = render(<CallCards calls={[]} api={api} tools={tools({ snoozed: 2 })} />);
    expect(screen.getByText("+2 snoozed")).toBeTruthy();
    expect(button("Refresh all")).toBeTruthy();
    expect(button("Notify")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /to retry/ })).toBeNull();
    rerender(<CallCards calls={[]} api={api} tools={{}} />);
    expect(screen.queryByRole("button", { name: "Refresh all" })).toBeNull();
  });

  test("Refresh all asks once, then shows what it found; B needs choosing before confirming", async () => {
    let row = found();
    const state = () => ({ at: "2026-12-01T14:02:00Z", rows: [row], ungrounded: 1, errors: [] });
    const { api, seen } = recordingApi({
      refreshAll: async () => state(),
      refreshResults: async () => state(),
      refreshChoose: async (_id, choice) => void (row = found({ choice })),
      refreshConfirm: async () => void (row = found({ choice: "B", state: "applied" })),
    });
    render(<CallCards calls={[]} api={api} tools={tools()} />);
    fireEvent.click(button("Refresh all"));
    expect(button("Refreshing...").disabled).toBe(true);
    const panel = await screen.findByRole("region", { name: "refresh results" });
    expect(within(panel).getByText("ran 2026-12-01T14:02:00Z, 1 found, ungrounded: 1")).toBeTruthy();
    expect(within(panel).getByText("yes, ship it")).toBeTruthy();
    expect(within(panel).getByText("unapproved: stays open")).toBeTruthy();
    expect(button("Confirm B").disabled).toBe(true);
    fireEvent.click(button("Use B: this answer"));
    await screen.findByText("chose B");
    expect(button("Confirm B").disabled).toBe(false);
    fireEvent.click(button("Confirm B"));
    await screen.findByText("applied");
    expect(button("Use B: this answer").disabled).toBe(true);
    expect(seen.filter((s) => s.fn !== "refreshResults")).toEqual([
      { fn: "refreshAll", args: [] },
      { fn: "refreshChoose", args: ["Q901", "B"] },
      { fn: "refreshConfirm", args: ["Q901"] },
    ]);
  });

  test("a failed refresh says why and can be pressed again", async () => {
    const { api } = recordingApi({ refreshAll: () => Promise.reject(new ApiError(500, "ROUTE is gone")) });
    render(<CallCards calls={[]} api={api} tools={tools()} />);
    fireEvent.click(button("Refresh all"));
    expect(await note()).toBe("ROUTE is gone");
    expect(button("Refresh all").disabled).toBe(false);
  });

  test("Results opens and closes the last refresh without starting one", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={[]} api={api} tools={tools()} />);
    fireEvent.click(button("Results"));
    expect(await screen.findByText("no refresh yet: press Refresh all")).toBeTruthy();
    expect(button("Results").getAttribute("aria-expanded")).toBe("true");
    fireEvent.click(button("Results"));
    expect(screen.queryByRole("region", { name: "refresh results" })).toBeNull();
    expect(seen).toEqual([{ fn: "refreshResults", args: [] }]);
  });

  test("Retry sends a failed relay again and says how it went", async () => {
    const row: RetryRow = { id: "Q900", question: "Old call", verbatim: "900a", relayedTo: ["ROUTE"], badge: "failed" };
    const { api, seen } = recordingApi();
    const { rerender } = render(<CallCards calls={[]} api={api} tools={tools({ retries: [row] })} />);
    fireEvent.click(button("1 to retry"));
    const list = screen.getByRole("list", { name: "relays to retry" });
    expect(within(list).getByText("relay FAILED")).toBeTruthy();
    fireEvent.click(button("Retry Q900"));
    expect(await note()).toBe("Q900: relayed");
    expect(seen).toEqual([{ fn: "retryRelay", args: ["Q900"] }]);
    rerender(<CallCards calls={[]} api={api} tools={tools()} />); // the next poll: nothing left to retry
    expect(screen.queryByRole("list", { name: "relays to retry" })).toBeNull();
  });

  test("a retry that fails again, or is refused, says so in red", async () => {
    const row: RetryRow = { id: "Q900", question: "Old call", verbatim: "900a", relayedTo: ["ROUTE"], badge: "failed" };
    let refuse = false;
    const { api } = recordingApi({
      retryRelay: async (id) => {
        if (refuse) throw new ApiError(404, "no UI relay recorded for Q900");
        return { ok: true, id, delivery: {}, status: "failed" };
      },
    });
    render(<CallCards calls={[]} api={api} tools={tools({ retries: [row] })} />);
    fireEvent.click(button("1 to retry"));
    fireEvent.click(button("Retry Q900"));
    const line = await screen.findByText("Q900: relay FAILED again");
    expect(line.classList.contains("call-note-error")).toBe(true);
    refuse = true;
    fireEvent.click(button("Retry Q900"));
    expect(await screen.findByText("Q900: no UI relay recorded for Q900")).toBeTruthy();
  });
});
