import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { ApiError, type InputResult } from "../../api/types";
import { DecideComposer } from "./DecideComposer";
import { fillDraft } from "./fill";
import { resetSends } from "./sends";

beforeEach(resetSends);
afterEach(cleanup);

const box = () => screen.getByRole("textbox", { name: "Message DECIDE" }) as HTMLTextAreaElement;
const type = (v: string) => fireEvent.change(box(), { target: { value: v } });
const enter = (o: object = {}) => fireEvent.keyDown(box(), { key: "Enter", ...o });

/** Home's part: it holds the text above the tabs. Each send is recorded and answered by `reply`. */
function setup(reply: () => Promise<InputResult> = () => Promise.resolve({ ok: true })) {
  const sent: string[] = [];
  let setText: (t: string) => void = () => {};
  let show: (what: { open?: boolean; disabled?: boolean }) => void = () => {};
  function Home() {
    const [text, set] = useState("");
    const [s, setS] = useState<{ open?: boolean; disabled?: boolean }>({ open: true });
    setText = set;
    show = (w) => act(() => setS((o) => ({ ...o, ...w })));
    if (!s.open) return null;
    return <DecideComposer desk="DECIDE" text={text} onText={set} disabled={s.disabled} onSend={(t) => (sent.push(t), reply())} />;
  }
  render(<Home />);
  return { sent, fill: (t: string) => act(() => setText(t)), show: (w: { open?: boolean; disabled?: boolean }) => show(w) };
}
const deferred = () => {
  let resolve: (r: InputResult) => void = () => {};
  let reject: (e: unknown) => void = () => {};
  const promise = new Promise<InputResult>((a, b) => ((resolve = a), (reject = b)));
  return { promise, resolve, reject };
};

describe("DecideComposer", () => {
  test("Enter sends the text to DECIDE and clears the box", async () => {
    const { sent } = setup();
    expect(box().placeholder).toBe("Message DECIDE, or type a fleet command");
    type("fleet ls");
    enter();
    await waitFor(() => expect(box().value).toBe(""));
    expect(sent).toEqual(["fleet ls"]);
  });

  test("Shift+Enter, an IME Enter, a held Enter, a blank box and a closed desk send nothing", () => {
    const { sent, show } = setup();
    type("   ");
    enter();
    type("words");
    expect(enter({ shiftKey: true })).toBe(true);
    enter({ isComposing: true });
    expect(enter({ repeat: true })).toBe(false);
    show({ disabled: true });
    enter();
    expect(sent).toEqual([]);
    expect(box().value).toBe("words");
  });

  test("a refused send keeps the text, says why, and Enter tries again", async () => {
    let fail = true;
    const { sent } = setup(() => (fail ? Promise.reject(new ApiError(409, "busy", "the input box holds text")) : Promise.resolve({ ok: true })));
    type("hello");
    enter();
    await screen.findByText("Not sent. the input box holds text. Your text is still here.");
    expect(box().value).toBe("hello");
    fail = false;
    enter();
    await waitFor(() => expect(box().value).toBe(""));
    expect(sent.length).toBe(2);
  });

  test("the text survives a tab change", () => {
    const { show } = setup();
    type("half a thought");
    show({ open: false });
    show({ open: true });
    expect(box().value).toBe("half a thought");
  });

  test("a second Enter while sending does nothing, even after a tab change", async () => {
    const d = deferred();
    const { sent, show } = setup(() => d.promise);
    type("once");
    enter();
    enter();
    show({ open: false });
    show({ open: true });
    enter();
    expect(sent).toEqual(["once"]);
    await act(async () => d.resolve({ ok: true }));
    expect(box().value).toBe("");
  });

  test("words typed while a message is on its way are kept", async () => {
    const d = deferred();
    setup(() => d.promise);
    type("first");
    enter();
    type("first and more");
    await act(async () => d.resolve({ ok: true }));
    expect(box().value).toBe("first and more");
  });

  test("a message that arrived while another tab was open is cleared on return, a new text is not", async () => {
    const d = deferred();
    const { show, fill } = setup(() => d.promise);
    type("first");
    enter();
    show({ open: false });
    await act(async () => d.resolve({ ok: true }));
    show({ open: true });
    expect(box().value).toBe("");
    fill("first");
    expect(box().value).toBe("first");
  });

  for (const [name, err] of [["no reply", new TypeError("Load failed")], ["a 502", new ApiError(502, "tmux_failed", "typed, but Enter failed")],
    ["no reaction to Enter", new ApiError(409, "unsure", "DECIDE did not react to Enter, so this may or may not have been sent.")]] as const) {
    test(`after ${name} the message may have arrived, so only Send again repeats it`, async () => {
      let fail = true;
      const { sent } = setup(() => (fail ? Promise.reject(err) : Promise.resolve({ ok: true })));
      type("deploy note");
      enter();
      const again = await screen.findByRole("button", { name: "Send again" });
      expect(screen.getByRole("status").textContent).toContain("may or may not have been sent");
      enter();
      enter();
      expect(sent.length).toBe(1);
      expect(box().value).toBe("deploy note");
      fail = false;
      fireEvent.click(again);
      await waitFor(() => expect(box().value).toBe(""));
      expect(sent.length).toBe(2);
    });
  }
});

describe("a filled 'send N'", () => {
  test("lands in the box with the focus and never submits itself", async () => {
    const { sent, fill } = setup();
    fill("send 4");
    expect(box().value).toBe("send 4");
    expect(document.activeElement).toBe(box());
    await new Promise((r) => setTimeout(r, 20));
    expect(sent).toEqual([]);
    enter();
    await waitFor(() => expect(box().value).toBe(""));
    expect(sent).toEqual(["send 4"]);
  });

  test("fillDraft replaces an empty box or an earlier fill, never the human's own words", () => {
    expect(fillDraft("", "send 4")).toBe("send 4");
    expect(fillDraft("send 4", "send 3b\n")).toBe("send 3b");
    expect(fillDraft("a note I am writing", "send 4")).toBeNull();
  });

  test("a refused send says where to type it", async () => {
    const { fill } = setup(() => Promise.reject(new ApiError(403, "send_refused", "a send needs the human's own keys")));
    fill("send 4");
    enter();
    const s = await screen.findByRole("status");
    expect(s.textContent).toContain("a send needs the human's own keys");
    expect(s.textContent).toContain("Type it in the DECIDE pane itself");
    expect(box().value).toBe("send 4");
  });
});
