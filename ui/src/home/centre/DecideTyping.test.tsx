// The message box while the hub types nothing but answers into DECIDE, and while that is switched on. All made up.
import { afterEach, beforeEach, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { App } from "../../App";
import { createMockApi } from "../../api/mock";
import { ApiError, type CallsState } from "../../api/types";
import { recordingApi } from "../../compose/fakeApi";
import { resetAnswers } from "../answers";
import { DecideComposer } from "./DecideComposer";
import { resetSends } from "./sends";

beforeEach(() => {
  resetAnswers();
  resetSends();
});
afterEach(cleanup);

const box = () => screen.getByRole("textbox", { name: "Message DECIDE" }) as HTMLTextAreaElement;
const type = (v: string) => fireEvent.change(box(), { target: { value: v } });
const enter = () => fireEvent.keyDown(box(), { key: "Enter" });
const REFUSED = "Typing into DECIDE from this page is off, so nothing was typed. Type it in DECIDE's own terminal.";

function setup(typing: boolean | undefined, open: string | null) {
  const sent: string[] = [];
  const answered: string[] = [];
  function Home() {
    const [text, set] = useState("");
    return (
      <DecideComposer
        desk="DECIDE"
        text={text}
        onText={set}
        typing={typing}
        onSend={(t) => (sent.push(t), Promise.reject(new ApiError(403, "decide_typing_off", REFUSED)))}
        answer={open ? { id: open, run: async (t) => (answered.push(t), null) } : null}
      />
    );
  }
  render(<Home />);
  return { sent, answered };
}

test("off: a line under the box says so, and Enter answers the open call", async () => {
  const { sent, answered } = setup(false, "Q901");
  expect(document.body.textContent).toContain("Typing into DECIDE from this page is off; answers to its calls still go.");
  type("Q901: not yet");
  expect((screen.getByRole("button", { name: "Ask DECIDE" }) as HTMLButtonElement).disabled).toBe(true);
  enter();
  await waitFor(() => expect(answered).toEqual(["not yet"]));
  expect(sent).toEqual([]);
});

test("off: words that answer no call stay in the box, with the hub's reason once", async () => {
  const { answered } = setup(false, null);
  type("send 3");
  enter();
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain(REFUSED));
  expect(box().value).toBe("send 3");
  expect(screen.getByRole("status").textContent!.split("own terminal").length).toBe(2);
  expect(screen.getByRole("status").textContent).not.toContain("pane itself");
  expect(answered).toEqual([]);
});

test("on: a line says so and how to turn it off, and Enter types as before", async () => {
  const { sent, answered } = setup(true, "Q901");
  expect(document.body.textContent).toContain("fleet ui decide-typing off");
  type("hello");
  enter();
  await waitFor(() => expect(sent).toEqual(["hello"]));
  expect(answered).toEqual([]);
});

test("an older hub says nothing about it", () => {
  setup(undefined, null);
  expect(document.querySelector(".dc-typing")).toBeNull();
});

for (const typing of [true, false, undefined])
  test(`a draft offers its number for the box only on an older hub (${typing})`, async () => {
    const calls: CallsState = { ...(await createMockApi().calls()), decideTyping: typing };
    const { api } = recordingApi({ calls: async () => calls });
    render(<App api={api} />);
    const row = () => document.querySelector<HTMLElement>('[data-item="draft:draft-demo-1"] [data-open]');
    await waitFor(() => expect(row() === null).toBe(false));
    fireEvent.click(row()!, { detail: 1 });
    const text = () => document.querySelector(".item")?.textContent ?? "";
    await waitFor(() => expect(text()).toContain("Nothing here sends it."));
    expect(text().includes('Write "send')).toBe(typing === undefined);
    expect(text().includes("DECIDE's own terminal")).toBe(typing !== undefined);
    expect(text().includes("Write about this draft")).toBe(typing !== false);
  });
