// Text the CLI or the fleet writes by itself, next to what people write. Every text here is made up.
import { afterEach, describe, expect, test } from "bun:test";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { Message } from "../api/types";
import { MessageRow } from "./MessageRow";
import { readNotice, typedText } from "./notice";

afterEach(cleanup);

const msg = (kind: "text" | "notice", text: string, more: Partial<Message> = {}): Message =>
  ({ id: "m1", at: "2026-11-30T20:00:00Z", role: "user", kind, text, ...more });
const show = (m: Message) => {
  render(<ol><MessageRow message={m} /></ol>);
  return document.querySelector("li");
};
const LONG = "Goal set: water the beans.\n" + "Another made-up line.\n".repeat(40);

describe("text the CLI wrote", () => {
  for (const [what, raw, title] of [
    ["slash-command output", `<local-command-stdout>${LONG}</local-command-stdout>`, "Goal set: water the beans."],
    ["a typed slash command", `<command-name>/goal</command-name>\n <command-message>goal</command-message>\n <command-args>${LONG}</command-args>`,
      "/goal Goal set: water the beans."],
    ["a hook's text", `A made-up stop hook is now active.\n${LONG}`, "A made-up stop hook is now active."],
    ["a system reminder", `<system-reminder>\nBe brief.\n${LONG}</system-reminder>`, "Be brief."],
    ["the summary after a compaction", `This session is being continued from a previous conversation that ran out.\n${LONG}`,
      "summary of the conversation so far"],
  ] as const) {
    test(`${what} is one line outside the human's bubble, opens on click, and shows no tag`, () => {
      const li = show(msg("notice", raw))!;
      expect(li.className).toBe("msg msg-notice");
      const head = screen.getByRole("button", { name: title });
      expect(li.textContent).not.toContain("made-up line");
      fireEvent.click(head);
      expect(li.textContent).toContain("Another made-up line.");
      expect(li.textContent).not.toMatch(/<\/?[a-z-]+>/);
      fireEvent.click(head);
      expect(li.textContent).not.toContain("Another made-up line.");
    });
  }

  test("a short one is plain text with no button, and an empty one is not shown", () => {
    expect(show(msg("notice", "<local-command-stdout>\u001b[1mBeans\u001b[22m are up</local-command-stdout>"))!.textContent).toBe("Beans are up");
    expect(screen.queryByRole("button")).toBeNull();
    cleanup();
    expect(show(msg("notice", "<local-command-stdout></local-command-stdout>"))).toBeNull();
  });

  test("a task notification loses its field tags, other text keeps tags that only look alike", () => {
    expect(readNotice("<task-notification>\n<summary>Build done</summary>\n</task-notification>")).toEqual({ as: "line", text: "Build done" });
    expect(readNotice("<system-reminder>use <summary> here</system-reminder>")).toEqual({ as: "line", text: "use <summary> here" });
  });
});

describe("what people and lanes wrote", () => {
  test("another lane's long message shows whole, under its name and not as the human's", () => {
    const li = show(msg("notice", `Another Claude session sent a message:\n<cross-session-message from="uds:/x" from-name="demo-docs" from-mode="m">\n${LONG}</cross-session-message>\n\nThis came from another session.`))!;
    expect(li.className).toBe("msg msg-lane");
    expect(li.textContent).toContain("from demo-docs");
    expect(li.textContent).toContain("Another made-up line.");
    expect(li.textContent).not.toContain("cross-session-message");
    expect(li.textContent).not.toContain("This came from");
  });

  test("one that the server cut still shows", () => {
    expect(readNotice('Another Claude session sent a message:\n<cross-session-message from-name="demo-docs">\nhalf a mess'))
      .toEqual({ as: "lane", from: "demo-docs", text: "half a mess" });
  });

  test("a human message that contains such a tag shows whole, tag too", () => {
    const li = show(msg("text", "<local-command-stdout> shows in the chat, and </system-reminder> too. Why?"))!;
    expect(li.className).toBe("msg msg-user msg-text");
    expect(li.textContent).toBe("<local-command-stdout> shows in the chat, and </system-reminder> too. Why?");
  });

  test("pasted text loses the pair of tags the CLI puts round it, and nothing else", () => {
    expect(typedText('look:\n<pasted_content id="a1">\nbeans\n</pasted_content id="a1">\nok?')).toBe("look:\n\nbeans\n\nok?");
    expect(typedText('what is <pasted_content id="a1"> for?')).toBe('what is <pasted_content id="a1"> for?');
    expect(typedText('look:\n<pasted_content id="a1">\nbea', true)).toBe("look:\n\nbea");
  });
});
