import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Composer } from "./Composer";
import { recordingApi } from "./fakeApi";
import { ApiError } from "../api/types";

afterEach(cleanup);

const box = () => screen.getByRole("textbox") as HTMLTextAreaElement;

describe("Composer", () => {
  test("Enter sends input(lane, text, true) and clears the box", async () => {
    const { api, seen } = recordingApi();
    render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: "status?" } });
    fireEvent.keyDown(box(), { key: "Enter" });
    await waitFor(() => expect(box().value).toBe(""));
    expect(seen).toEqual([{ fn: "input", args: ["ROUTE", "status?", true] }]);
  });

  test("Shift+Enter does not send (the textarea keeps the new line)", () => {
    const { api, seen } = recordingApi();
    render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: "line one" } });
    const notPrevented = fireEvent.keyDown(box(), { key: "Enter", shiftKey: true });
    expect(notPrevented).toBe(true);
    fireEvent.change(box(), { target: { value: "line one\nline two" } });
    expect(box().value).toBe("line one\nline two");
    expect(seen).toEqual([]);
  });

  test("Enter while an IME is composing does not send", () => {
    const { api, seen } = recordingApi();
    render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: "kana" } });
    fireEvent.keyDown(box(), { key: "Enter", isComposing: true });
    expect(seen).toEqual([]);
  });

  test("a 409 busy says it was not sent and why, and the text stays", async () => {
    const { api } = recordingApi({
      input: () => Promise.reject(new ApiError(409, "busy", "the input box holds text")),
    });
    render(<Composer lane="demo-docs" api={api} />);
    fireEvent.change(box(), { target: { value: "please stop" } });
    fireEvent.keyDown(box(), { key: "Enter" });
    const note = await screen.findByRole("status");
    expect(note.textContent).toBe("Not sent. the input box holds text. Your text is still here.");
    expect(box().value).toBe("please stop");
  });

  test("a failed long message stays whole, and a second try sends the same text", async () => {
    const long = ("The \u201cnorth\u201d bed needs water twice a day; it\u2019s the driest one. ".repeat(20) + "\n\n- hose\n- rake\n\n").repeat(2);
    let fail = true;
    const { api, seen } = recordingApi({
      input: () =>
        fail
          ? Promise.reject(new ApiError(409, "unsure", "ROUTE did not react to Enter, so this may or may not have been sent."))
          : Promise.resolve({ ok: true, detail: "typed" }),
    });
    render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: long } });
    fireEvent.keyDown(box(), { key: "Enter" });
    expect((await screen.findByRole("status")).textContent).toBe(
      "ROUTE did not react to Enter, so this may or may not have been sent. Your text is still here.",
    );
    expect(box().value).toBe(long);
    fail = false;
    fireEvent.keyDown(box(), { key: "Enter" });
    await waitFor(() => expect(box().value).toBe(""));
    expect(seen.map((s) => s.args[1])).toEqual([long, long]);
    expect(screen.queryByRole("status")).toBeNull();
  });

  test("a dropped connection keeps the text and does not claim it was not sent", async () => {
    const { api } = recordingApi({ input: () => Promise.reject(new TypeError("Failed to fetch")) });
    render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: "status?" } });
    fireEvent.keyDown(box(), { key: "Enter" });
    const note = await screen.findByRole("status");
    expect(note.textContent).toContain("may or may not have been sent");
    expect(note.textContent).toContain("Your text is still here.");
    expect(box().value).toBe("status?");
  });

  test("blank text and a disabled box send nothing", () => {
    const { api, seen } = recordingApi();
    const { rerender } = render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: "   " } });
    fireEvent.keyDown(box(), { key: "Enter" });
    rerender(<Composer lane="ROUTE" api={api} disabled />);
    expect(box().disabled).toBe(true);
    expect(box().placeholder).toBe("lane is not live");
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(seen).toEqual([]);
  });

  test("a second Enter while the first send is in flight sends once", async () => {
    let release: () => void = () => {};
    const { api, seen } = recordingApi({
      input: () => new Promise((r) => (release = () => r({ ok: true, detail: "typed" }))),
    });
    render(<Composer lane="ROUTE" api={api} />);
    fireEvent.change(box(), { target: { value: "once" } });
    fireEvent.keyDown(box(), { key: "Enter" });
    fireEvent.keyDown(box(), { key: "Enter" });
    release();
    await waitFor(() => expect(box().value).toBe(""));
    expect(seen.filter((s) => s.fn === "input").length).toBe(1);
  });
});
