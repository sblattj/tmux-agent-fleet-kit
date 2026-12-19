// The WATCH / LEARN automation switch (issue #142): the text line, the toggle, the duration choice, the feature gate.
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "../App";
import { FeaturesContext } from "../api/features";
import { recordingApi } from "../compose/fakeApi";
import type { AutoDesk, AutoState } from "../api/types";
import { AutoSwitch } from "./AutoSwitch";

afterEach(cleanup);

const on = (desk: "watch" | "learn"): AutoDesk => ({ desk, on: true, since: null, until: null, by: null, why: null, text: "auto: on" });
const off: AutoDesk = {
  desk: "watch", on: false, since: "2026-12-01T14:02:00Z", until: "2026-12-01T16:02:00Z", by: "ui", why: null,
  text: "auto: off (since 14:02, back on at 16:02)",
};

describe("AutoSwitch", () => {
  test("shows the off text for its own desk, and the toggle turns it back on", async () => {
    const { api, seen } = recordingApi({
      auto: async (): Promise<AutoState> => ({ desks: [off, on("learn")] }),
      setAuto: async (b) => ({ desks: [{ ...on("watch"), desk: b.desk as "watch" }] }),
    });
    render(<AutoSwitch desk="watch" api={api} />);
    const g = await screen.findByRole("group", { name: "watch automation" });
    expect(within(g).getByText("auto: off (since 14:02, back on at 16:02)")).toBeTruthy();
    expect(within(g).queryByRole("combobox")).toBeNull(); // the duration only matters when turning off
    fireEvent.click(within(g).getByRole("button", { name: "Turn on" }));
    await waitFor(() => expect(within(g).getByText("auto: on")).toBeTruthy());
    expect(seen.find((s) => s.fn === "setAuto")!.args).toEqual([{ desk: "watch", on: true }]);
  });

  test("turning off sends the chosen duration; none sends no for", async () => {
    const { api, seen } = recordingApi({
      auto: async () => ({ desks: [on("watch"), on("learn")] }),
      setAuto: async () => ({ desks: [{ ...off, desk: "learn" as const }] }),
    });
    render(<AutoSwitch desk="learn" api={api} />);
    const g = await screen.findByRole("group", { name: "learn automation" });
    const sel = within(g).getByRole("combobox") as HTMLSelectElement;
    expect([...sel.options].map((o) => o.textContent)).toEqual(["until I turn it on", "30m", "2h", "1d"]);
    fireEvent.change(sel, { target: { value: "2h" } });
    fireEvent.click(within(g).getByRole("button", { name: "Turn off" }));
    await waitFor(() => expect(seen.some((s) => s.fn === "setAuto")).toBe(true));
    expect(seen.find((s) => s.fn === "setAuto")!.args).toEqual([{ desk: "learn", on: false, for: "2h" }]);
    await waitFor(() => expect(within(g).getByRole("button", { name: "Turn on" })).toBeTruthy());
    cleanup();
  });

  test("a refused flip shows the hub's detail and keeps the state", async () => {
    const { ApiError } = await import("../api/types");
    const { api } = recordingApi({
      auto: async () => ({ desks: [on("watch")] }),
      setAuto: () => Promise.reject(new ApiError(400, "bad_body", "bad for 'soon'")),
    });
    render(<AutoSwitch desk="watch" api={api} />);
    const g = await screen.findByRole("group", { name: "watch automation" });
    fireEvent.click(within(g).getByRole("button", { name: "Turn off" }));
    expect((await within(g).findByRole("alert")).textContent).toBe("bad for 'soon'");
    expect(within(g).getByText("auto: on")).toBeTruthy();
  });

  test("hidden when the hub does not list the auto feature", async () => {
    const { api, seen } = recordingApi();
    render(
      <FeaturesContext.Provider value={new Set(["lanes"])}>
        <AutoSwitch desk="watch" api={api} />
      </FeaturesContext.Provider>,
    );
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.queryByRole("group")).toBeNull();
    expect(seen.some((s) => s.fn === "auto")).toBe(false);
  });
});

describe("on the MTR and LRN tabs", () => {
  test("MTR shows WATCH's switch, LRN shows LEARN's", async () => {
    const { api } = recordingApi();
    render(<App api={api} />);
    fireEvent.click(await screen.findByRole("button", { name: "Desks" }));
    fireEvent.click(await screen.findByRole("tab", { name: "MTR" }));
    expect(await screen.findByRole("group", { name: "watch automation" })).toBeTruthy();
    expect(screen.queryByRole("group", { name: "learn automation" })).toBeNull();
    fireEvent.click(screen.getByRole("tab", { name: "LRN" }));
    expect(await screen.findByRole("group", { name: "learn automation" })).toBeTruthy();
  });
});
