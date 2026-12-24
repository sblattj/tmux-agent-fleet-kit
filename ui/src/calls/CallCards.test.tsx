import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { CallCards } from "./CallCards";
import { recordingApi } from "../compose/fakeApi";
import { ApiError, type Call, type CallsState } from "../api/types";
import callsJson from "../../../test/fixtures/ui/api/calls.json";
import { withVersion } from "../api/types";

afterEach(cleanup);

test("#1078: without hover the downsides stand on the card as text; with a mouse they stay in the button's title", () => {
  const call: Call = { ...calls[0]!, options: [{ letter: "a", text: "first", rec: true, downside: "slow" }, { letter: "b", text: "second", rec: false, downside: null }] };
  const { api } = recordingApi();
  const real = window.matchMedia;
  const show = (none: boolean) => {
    window.matchMedia = ((q: string) => ({ matches: q === "(hover: none)" && none, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia;
    render(<CallCards calls={[call]} api={api} />);
    const lines = within(card("Q901")).queryAllByText(/^downside of/).map((e) => e.textContent);
    cleanup();
    return lines;
  };
  try {
    expect(show(true)).toEqual(["downside of a: slow"]);
    expect(show(false)).toEqual([]);
  } finally {
    window.matchMedia = real;
  }
});

const calls = (callsJson as unknown as CallsState).calls;
const card = (id: string) => screen.getByRole("article", { name: `call ${id}` });

describe("CallCards on the contract fixture", () => {
  test("one button per option, (rec) only on the rec option", () => {
    const { api } = recordingApi();
    render(<CallCards calls={calls} api={api} />);
    const b901 = within(card("Q901")).getAllByRole("button").filter((b) => b.classList.contains("call-option"));
    expect(b901.map((b) => b.textContent)).toEqual(["a) yes, today (rec)", "b) wait for review"]);
    // Q902: the rec option is b, not the first one.
    const b902 = within(card("Q902")).getAllByRole("button").filter((b) => b.classList.contains("call-option"));
    expect(b902.map((b) => b.textContent)).toEqual(["a) green", "b) mint (rec)", "c) blue"]);
    expect(b902.map((b) => b.dataset.rec ?? "")).toEqual(["", "true", ""]);
  });

  test("#140: each card shows its age and last refresh; a stale one says STALE, with its pinned subject", () => {
    const { api } = recordingApi();
    const pr: Call = {
      ...calls[0], id: "Q12", num: "12", from: "pr-acme-widget-12",
      question: "Post the needs-work review on acme/widget#12 (draft attached)?",
      ageText: "STALE: asked 5h ago, not refreshed, ttl 2h", stale: true, ttl: "2h",
      subject: "acme/widget#12 @ abc1234 (open)",
    };
    render(<CallCards calls={[pr, ...calls]} api={api} />);
    const age = within(card("Q12")).getByText(/STALE: asked 5h ago, not refreshed/);
    expect(age.classList.contains("call-age-stale")).toBe(true);
    expect(within(card("Q12")).getByText("subject: acme/widget#12 @ abc1234 (open)")).toBeTruthy();
    expect(within(card("Q901")).getByText(/asked \d+h ago, not refreshed/).classList.contains("call-age-stale")).toBe(false);
    expect(within(card("Q902")).queryByText(/STALE/)).toBeNull();
  });

  test("Q385: a call's source tag shows next to its asker; an old row without one shows nothing new", () => {
    const { api } = recordingApi();
    const probe: Call = { ...calls[0], id: "Q20", num: "20", from: "DECIDE", sourceTag: "from probe" };
    const listen: Call = { ...calls[0], id: "Q21", num: "21", from: "LISTEN", sourceTag: "from listen" };
    render(<CallCards calls={[probe, listen, ...calls]} api={api} />);
    expect(within(card("Q20")).getByText(/\[from probe\]/)).toBeTruthy();
    expect(within(card("Q21")).getByText(/\[from listen\]/)).toBeTruthy();
    expect(card("Q901").querySelector(".call-source")).toBeNull();
  });

  test("#552: a policy-prefilled call names its row; a call without one shows nothing new", () => {
    const { api } = recordingApi();
    const pol: Call = {
      ...calls[0], id: "Q30", num: "30",
      policy: { row: "draft-default", action: "comment", letter: "b", rule: "ask=review draft=true -> comment", askerRec: "a" },
    };
    const none: Call = {
      ...calls[0], id: "Q31", num: "31",
      policy: { row: "merge-own", action: "merge", letter: null, rule: "ask=merge -> merge", askerRec: "a" },
    };
    render(<CallCards calls={[pol, none, ...calls]} api={api} />);
    expect(within(card("Q30")).getByText(/policy: row draft-default \(ask=review draft=true -> comment\), prefilled b; nothing posts until you pick/)).toBeTruthy();
    expect(within(card("Q31")).getByText(/no option offers merge/)).toBeTruthy();
    expect(card("Q901").querySelector(".call-policy")).toBeNull();
  });

  test("(rec) follows the flag, not the position", () => {
    const { api } = recordingApi();
    const c: Call = {
      id: "Q7", num: "7", from: "x", at: "2026-11-30T00:00:00Z", question: "pick",
      options: [
        { letter: "a", text: "first", rec: false, downside: null },
        { letter: "b", text: "second", rec: false, downside: "slow" },
        { letter: "c", text: "third", rec: true, downside: null },
      ],
    };
    render(<CallCards calls={[c]} api={api} />);
    expect(screen.getByRole("button", { name: "c) third (rec)" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "a) first" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "b) second" }).getAttribute("title")).toBe("downside: slow");
  });

  test("a click calls answer(id, {letter}) and shows what was typed", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={calls} api={api} />);
    fireEvent.click(within(card("Q902")).getByRole("button", { name: "b) mint (rec)" }));
    expect((await within(card("Q902")).findByRole("status")).textContent).toBe("typed 902b");
    expect(seen).toEqual([{ fn: "answer", args: ["Q902", withVersion({ letter: "b" }, calls[1]!.version)] }]);
  });

  test("#989: an answer carries the version the card was drawn from", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={[{ ...calls[0]!, version: "v1" }]} api={api} />);
    fireEvent.click(within(card("Q901")).getByRole("button", { name: /^a\)/ }));
    await within(card("Q901")).findByRole("status");
    expect(seen[0]!.args).toEqual(["Q901", { letter: "a", version: "v1" }]);
  });

  test("the free-form box calls answer(id, {text}) and clears", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={calls} api={api} />);
    const box = within(card("Q901")).getByRole("textbox") as HTMLInputElement;
    fireEvent.change(box, { target: { value: "ship tomorrow" } });
    fireEvent.click(within(card("Q901")).getByRole("button", { name: "Answer" }));
    expect((await within(card("Q901")).findByRole("status")).textContent).toBe("typed Q901: ship tomorrow");
    expect(box.value).toBe("");
    expect(seen).toEqual([{ fn: "answer", args: ["Q901", withVersion({ text: "ship tomorrow" }, calls[0]!.version)] }]);
  });

  test("an error shows the hub detail and keeps the free-form text", async () => {
    const { api } = recordingApi({ answer: () => Promise.reject(new ApiError(404, "no_call", "Q901 is not open")) });
    render(<CallCards calls={calls} api={api} />);
    const box = within(card("Q901")).getByRole("textbox") as HTMLInputElement;
    fireEvent.change(box, { target: { value: "late" } });
    fireEvent.submit(box.form!);
    expect((await within(card("Q901")).findByRole("status")).textContent).toBe("Not sent. Q901 is not open. Your text is still here.");
    expect(box.value).toBe("late");
  });

  test("a blank free-form answer sends nothing; no calls shows a quiet line", async () => {
    const { api, seen } = recordingApi();
    const { rerender } = render(<CallCards calls={calls} api={api} />);
    fireEvent.submit((within(card("Q901")).getByRole("textbox") as HTMLInputElement).form!);
    expect(seen).toEqual([]);
    rerender(<CallCards calls={[]} api={api} />);
    await waitFor(() => expect(screen.getByText("No open calls.")).toBeTruthy());
  });

  test("#985: Snooze 1d calls snooze(id, 1d), locks the card and says until when", async () => {
    const { api, seen } = recordingApi();
    render(<CallCards calls={calls} api={api} />);
    const b = within(card("Q901")).getByRole("button", { name: "Snooze Q901 for 1 day" }) as HTMLButtonElement;
    expect(b.textContent).toBe("Snooze 1d");
    expect(b.classList.contains("call-option")).toBe(false);
    fireEvent.click(b);
    expect((await within(card("Q901")).findByRole("status")).textContent).toMatch(/^snoozed until /);
    expect(seen).toEqual([{ fn: "snooze", args: ["Q901", "1d"] }]);
    expect(b.disabled).toBe(true);
    expect((within(card("Q901")).getByRole("button", { name: "a) yes, today (rec)" }) as HTMLButtonElement).disabled).toBe(true);
  });

  test("#985: a refused snooze shows why and can be pressed again", async () => {
    const { api } = recordingApi({ snooze: () => Promise.reject(new ApiError(409, "Q901 was answered")) });
    render(<CallCards calls={calls} api={api} />);
    const b = within(card("Q901")).getByRole("button", { name: "Snooze Q901 for 1 day" }) as HTMLButtonElement;
    fireEvent.click(b);
    expect((await within(card("Q901")).findByRole("status")).textContent).toBe("Q901 was answered");
    expect(b.disabled).toBe(false);
  });

  test("#985: no Snooze on a call that does not allow it, or on an older hub", () => {
    const { api } = recordingApi();
    const { allow: _old, ...older } = calls[1]!;
    render(<CallCards calls={[{ ...calls[0]!, allow: ["pick"] }, older]} api={api} />);
    expect(screen.queryByRole("button", { name: /Snooze/ })).toBeNull();
  });
});
